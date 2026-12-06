from __future__ import annotations

import json
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

from backend.db.connection import UTC_FMT, fetch_all, fetch_one, get_connection

UTC_FMT_LOCAL = UTC_FMT


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime(UTC_FMT_LOCAL)


def _new_token(slot_code: str, owner: str) -> str:
    # 每次正式发牌都有唯一令牌，避免过期旧牌台账行占用同一 UNIQUE token。
    return f"LK-{slot_code}-{owner}-{secrets.token_hex(6)}"


def _new_plate_code(slot_code: str, owner: str) -> str:
    return f"PLATE-{slot_code}-{owner}-{secrets.token_hex(6)}"


def _insert_event(
    conn: sqlite3.Connection,
    resource_key: str,
    winner: str,
    loser: str,
    event_type: str,
    payload: dict[str, Any],
) -> None:
    conn.execute(
        "INSERT INTO mutex_events (resource_key, winner, loser, event_type, payload_json, created_at)"
        " VALUES (?,?,?,?,?,?)",
        (resource_key, winner, loser, event_type, json.dumps(payload, ensure_ascii=False), _utc_now()),
    )


def try_acquire_slot_lock(slot_code: str, owner: str, ttl_seconds: int = 120) -> dict[str, Any]:
    """领取窑位 K3 这类窑位的唯一占用牌（glassdraw-07 · 甲写法唯一写路径）。

    正确性口径：占用牌发放与窑位落行锁在同一个数据库事务里，并用
    ``BEGIN IMMEDIATE`` 在事务起点取得 SQLite 写锁，把东/西两路并发
    串行化。判断-落行不再有检查执行间隙：

    * 窑位持有他人有效牌 -> 本路只提交一条 ``slot_denied`` 抢占留痕，
      不写 ``kiln_slots`` 牌列、不写 ``slot_plates`` 正式牌（正式第二块
      牌零改），返回 ``ok=False``（路由层映射 409）；
    * 同一操作员重入 -> 续期同一块牌，不发新牌、不留 acquired；
    * 窑位空闲或旧牌过期 -> 同一事务内关闭过期牌、条件更新窑位落行、
      插入唯一 active 正式牌（库层部分唯一索引兜底）、写 ``slot_acquired``
      留痕后提交；条件落行影响行数不为 1 时整体回滚，本路提交失败。
    """
    conn = get_connection()
    # 显式事务模式：BEGIN IMMEDIATE / COMMIT / ROLLBACK 全部由本函数掌控。
    conn.isolation_level = None
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = fetch_one(conn, "SELECT * FROM kiln_slots WHERE slot_code = ?", (slot_code,))
        if not row:
            conn.execute("ROLLBACK")
            return {"ok": False, "reason": "窑位不存在"}

        now = _utc_now()
        expires = (datetime.now(timezone.utc) + timedelta(seconds=ttl_seconds)).strftime(UTC_FMT_LOCAL)
        resource_key = f"slot:{slot_code}"
        locked_valid = bool(row.get("lock_token")) and row.get("lock_expires_at", "") > now

        # 同一名操作员重复领取：续期既有牌，幂等返回同一 token。
        if locked_valid and row.get("lock_owner") == owner:
            conn.execute(
                "UPDATE kiln_slots SET lock_expires_at = ? WHERE slot_code = ?",
                (expires, slot_code),
            )
            conn.execute(
                "UPDATE slot_plates SET expires_at = ?"
                " WHERE slot_code = ? AND owner = ? AND status = 'active'",
                (expires, slot_code, owner),
            )
            conn.execute("COMMIT")
            return {
                "ok": True,
                "token": row["lock_token"],
                "renewed": True,
                "expires_at": expires,
            }

        # 他人持有有效牌：抢牌失败一路。只留抢占留痕，正式牌零改。
        if locked_valid:
            holder = row["lock_owner"]
            _insert_event(
                conn,
                resource_key,
                holder,
                owner,
                "slot_denied",
                {"slot": slot_code, "holder": holder, "loser": owner},
            )
            conn.execute("COMMIT")
            return {
                "ok": False,
                "reason": "窑位占用牌已被他人持有",
                "holder": holder,
                "denied": True,
            }

        # 窑位空闲或旧牌已过期：发正式牌与窑位落行在同一事务内完成。
        token = _new_token(slot_code, owner)
        plate_code = _new_plate_code(slot_code, owner)

        # 旧的 active 台账行（可能已过 TTL）先闭环为 expired，腾出部分唯一索引。
        conn.execute(
            "UPDATE slot_plates SET status = 'expired', closed_at = ?"
            " WHERE slot_code = ? AND status = 'active'",
            (now, slot_code),
        )

        # 条件落行：只有“仍无有效牌”时才改写牌列；rowcount 必须恰为 1。
        cur = conn.execute(
            "UPDATE kiln_slots"
            " SET lock_token = ?, lock_owner = ?, lock_expires_at = ?"
            " WHERE slot_code = ?"
            " AND (lock_token IS NULL OR lock_expires_at <= ? OR lock_owner = ?)",
            (token, owner, expires, slot_code, now, owner),
        )
        if cur.rowcount != 1:
            # 并发下条件落行失败：本路事务整体回滚，正式第二块牌零改。
            conn.execute("ROLLBACK")
            return {"ok": False, "reason": "窑位占用牌已被他人持有", "denied": True}

        conn.execute(
            "INSERT INTO slot_plates"
            " (plate_code, slot_code, owner, token, write_path, status, issued_at, expires_at)"
            " VALUES (?,?,?,?, 'jia', 'active', ?, ?)",
            (plate_code, slot_code, owner, token, now, expires),
        )
        _insert_event(
            conn,
            resource_key,
            owner,
            "",
            "slot_acquired",
            {"slot": slot_code, "token": token, "plate_code": plate_code, "write_path": "jia"},
        )
        conn.execute("COMMIT")
        return {
            "ok": True,
            "token": token,
            "plate_code": plate_code,
            "expires_at": expires,
        }
    except sqlite3.OperationalError as exc:
        # 写锁等待超时等：回滚并让调用方按争用失败处理（不产生半块牌）。
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        return {"ok": False, "reason": f"窑位抢牌冲突，请重试：{exc}", "retryable": True}
    finally:
        conn.close()


def release_slot_lock(slot_code: str, owner: str) -> dict[str, Any]:
    conn = get_connection()
    conn.isolation_level = None
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = fetch_one(conn, "SELECT * FROM kiln_slots WHERE slot_code = ?", (slot_code,))
        if not row:
            conn.execute("ROLLBACK")
            return {"ok": False, "reason": "窑位不存在"}
        if row.get("lock_owner") not in (owner, None, ""):
            conn.execute("ROLLBACK")
            return {"ok": False, "reason": "无权释放他人占用牌"}

        had_plate = bool(row.get("lock_owner"))
        conn.execute(
            "UPDATE kiln_slots SET lock_token = NULL, lock_owner = NULL, lock_expires_at = NULL"
            " WHERE slot_code = ?",
            (slot_code,),
        )
        conn.execute(
            "UPDATE slot_plates SET status = 'released', closed_at = ?"
            " WHERE slot_code = ? AND status = 'active'",
            (_utc_now(), slot_code),
        )
        if had_plate:
            _insert_event(
                conn,
                f"slot:{slot_code}",
                owner,
                "",
                "slot_released",
                {"slot": slot_code},
            )
        conn.execute("COMMIT")
        return {"ok": True}
    except sqlite3.OperationalError as exc:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        return {"ok": False, "reason": f"释放占用牌冲突，请重试：{exc}"}
    finally:
        conn.close()


def list_slot_chronicle(slot_code: str, limit: int = 50) -> list[dict[str, Any]]:
    """编年审计：某窑位的挂牌/拒牌/释放抢占留痕（最新在前）。"""
    conn = get_connection()
    try:
        return fetch_all(
            conn,
            "SELECT id, resource_key, winner, loser, event_type, payload_json, created_at"
            " FROM mutex_events WHERE resource_key = ? ORDER BY id DESC LIMIT ?",
            (f"slot:{slot_code}", int(limit)),
        )
    finally:
        conn.close()


def record_race(resource_key: str, winner: str, loser: str, event_type: str, payload: dict[str, Any]) -> None:
    conn = get_connection()
    try:
        conn.execute(
            "INSERT INTO mutex_events (resource_key, winner, loser, event_type, payload_json, created_at)"
            " VALUES (?,?,?,?,?,?)",
            (resource_key, winner, loser, event_type, json.dumps(payload, ensure_ascii=False), _utc_now()),
        )
        conn.commit()
    finally:
        conn.close()
