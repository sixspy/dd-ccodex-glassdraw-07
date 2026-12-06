"""glassdraw-07「同窑位双路抢占用牌」测试共享夹具与并发工具。

口径：窑位 K3 是东侧（op01）与西侧（op02）两路同时挂牌的唯一争用资源。
本模块只负责搭库、造两名操作员与 K3、跑并发，不包含断言；断言写在
``tests/gd_f07_plate_jia.py`` / ``tests/gd_f07_slot_yi.py`` /
``tests/gd_f07_plate_race.py`` 三个打红文件里。
"""

from __future__ import annotations

import hashlib
import threading
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent

K3 = "K3"
EAST_USER = "op01"
WEST_USER = "op02"
EAST_PASS = "op01"
WEST_PASS = "op02"

EAST_LABEL = "东侧·拉管一线甲班"
WEST_LABEL = "西侧·拉管二线乙班"


def password_hash(raw: str) -> str:
    return hashlib.sha256(f"glassdraw::{raw}".encode("utf-8")).hexdigest()


class K3World:
    """每个用例一个 tmp 库；monkeypatch 把连接模块的 DB_PATH 指过去。"""

    def __init__(self, db_path: Path, monkeypatch: Any) -> None:
        self.db_path = Path(db_path)
        self._mp = monkeypatch

    # -- 生命周期 -------------------------------------------------------
    def setup(self) -> "K3World":
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(self.db_path) + suffix)
            if p.exists():
                p.unlink()

        # 先改 config 再导入 connection，保证 connection 绑到的就是 tmp 库；
        # 随后再显式 patch connection 模块里的全局 DB_PATH（get_connection 实际引用它）。
        self._mp.setattr("backend.config.DB_PATH", str(self.db_path))
        self._mp.setattr("backend.db.connection.DB_PATH", str(self.db_path))

        from backend.db.connection import get_connection, init_database

        init_database(force_seed=True)

        conn = get_connection()
        try:
            now = "2026-12-06T08:00:00Z"
            # 身份鉴权服务里的两名操作员：op01 来自种子，这里确保 op02 西侧操作员存在。
            conn.execute(
                "INSERT OR IGNORE INTO users (id, username, password_hash, display_name,"
                " role, active, created_at) VALUES (3, ?, ?, ?, 'operator', 1, ?)",
                (WEST_USER, password_hash(WEST_PASS), WEST_LABEL, now),
            )
            # 双路争用的窑位 K3（种子若已带 K3 则忽略冲突）。
            conn.execute(
                "INSERT OR IGNORE INTO kiln_slots (id, slot_code, zone, capacity_tubes,"
                " occupied_count, cooling_lane) VALUES (3, ?, ?, 120, 0, 0)",
                (K3, "双路抢牌窑位（东/西）"),
            )
            conn.commit()
        finally:
            conn.close()
        return self

    # -- 只读查询 -------------------------------------------------------
    def conn(self):
        from backend.db.connection import get_connection

        return get_connection()

    def k3(self) -> dict[str, Any] | None:
        from backend.db.connection import fetch_one

        conn = self.conn()
        try:
            return fetch_one(conn, "SELECT * FROM kiln_slots WHERE slot_code = ?", (K3,))
        finally:
            conn.close()

    def table_exists(self, name: str) -> bool:
        conn = self.conn()
        try:
            row = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name = ?", (name,)
            ).fetchone()
            return row is not None
        finally:
            conn.close()

    def active_plates(self, slot_code: str = K3) -> list[dict[str, Any]]:
        """正式占用牌台账中当前 active 的牌（未修复版本无此表 -> []）。"""
        if not self.table_exists("slot_plates"):
            return []
        conn = self.conn()
        try:
            rows = conn.execute(
                "SELECT * FROM slot_plates WHERE slot_code = ? AND status = 'active' ORDER BY id",
                (slot_code,),
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def all_plates(self, slot_code: str = K3) -> list[dict[str, Any]]:
        if not self.table_exists("slot_plates"):
            return []
        conn = self.conn()
        try:
            rows = conn.execute(
                "SELECT * FROM slot_plates WHERE slot_code = ? ORDER BY id", (slot_code,)
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def events(self, resource_key: str = f"slot:{K3}") -> list[dict[str, Any]]:
        conn = self.conn()
        try:
            rows = conn.execute(
                "SELECT * FROM mutex_events WHERE resource_key = ? ORDER BY id", (resource_key,)
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def reset_k3(self) -> None:
        """把 K3 恢复成无牌状态（多轮压测用），审计与牌台账一并清掉本轮痕迹。"""
        conn = self.conn()
        try:
            conn.execute(
                "UPDATE kiln_slots SET lock_token = NULL, lock_owner = NULL,"
                " lock_expires_at = NULL WHERE slot_code = ?",
                (K3,),
            )
            if self.table_exists("slot_plates"):
                conn.execute("DELETE FROM slot_plates WHERE slot_code = ?", (K3,))
            conn.execute("DELETE FROM mutex_events WHERE resource_key = ?", (f"slot:{K3}",))
            conn.commit()
        finally:
            conn.close()

    # -- 并发：锁服务层 -------------------------------------------------
    def race_service(
        self,
        owners: tuple[str, ...] = (EAST_USER, WEST_USER),
        ttl_seconds: int = 120,
    ) -> dict[str, dict[str, Any]]:
        """Barrier 放行的双线程同时调用窑位锁服务挂牌 K3。"""
        from backend.mutex.locks import try_acquire_slot_lock

        barrier = threading.Barrier(len(owners))
        results: dict[str, dict[str, Any]] = {}

        def worker(owner: str) -> None:
            barrier.wait(timeout=15)
            results[owner] = try_acquire_slot_lock(K3, owner, ttl_seconds)

        threads = [
            threading.Thread(target=worker, args=(owner,), name=f"gd-f07-race-{owner}")
            for owner in owners
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        return results

    # -- 并发：HTTP 全链路 ----------------------------------------------
    def make_client(self):
        from fastapi.testclient import TestClient

        from backend.main import app

        return TestClient(app)

    def login(self, client, username: str, password: str) -> str:
        resp = client.post(
            "/api/v1/auth/login", json={"username": username, "password": password}
        )
        assert resp.status_code == 200, f"登录 {username} 失败: {resp.status_code} {resp.text}"
        return resp.json()["token"]

    def race_http(
        self,
        tokens: dict[str, str],
        ttl_seconds: int = 180,
    ) -> tuple[dict[str, tuple[int, Any]], Any]:
        """两名操作员持各自会话令牌，Barrier 同步后并发 POST 抢 K3。

        返回 ({tag: (status_code, body)}, client)。tag 为 east / west。
        """
        client = self.make_client()
        barrier = threading.Barrier(2)
        results: dict[str, tuple[int, Any]] = {}

        def worker(tag: str, token: str) -> None:
            barrier.wait(timeout=15)
            resp = client.post(
                "/api/v1/mutex/slot/acquire",
                headers={"Authorization": f"Bearer {token}"},
                json={"slot_code": K3, "ttl_seconds": ttl_seconds},
            )
            try:
                body: Any = resp.json()
            except Exception:  # noqa: BLE001 - 非 JSON 时保留原文便于断言
                body = resp.text
            results[tag] = (resp.status_code, body)

        threads = [
            threading.Thread(target=worker, args=("east", tokens[EAST_USER]), name="gd-f07-http-east"),
            threading.Thread(target=worker, args=("west", tokens[WEST_USER]), name="gd-f07-http-west"),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=40)
        return results, client


def winner_of(results: dict[str, dict[str, Any]]) -> str | None:
    """从 service 层并发结果里取唯一挂牌成功的 owner。"""
    winners = [owner for owner, result in results.items() if result.get("ok")]
    return winners[0] if len(winners) == 1 else None


def summarize_race(results: dict[str, tuple[int, Any]]) -> tuple[list[int], str | None]:
    """从 HTTP 并发结果里取状态码列表与唯一 200 的 tag。"""
    statuses = sorted(status for status, _ in results.values())
    ok_tags = [tag for tag, (status, _) in results.items() if status == 200]
    return statuses, ok_tags[0] if len(ok_tags) == 1 else None
