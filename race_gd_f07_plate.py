#!/usr/bin/env python3
"""glassdraw-07 · race_gd_f07_plate.py

东侧（op01）与西侧（op02）两路操作员并发双请求抢占窑位 K3 的占用牌。

默认行为（自包含复现）：
  1. 在 data/gd_f07_race.db 重建夹具（schema + 两名操作员 + K3）；
  2. 用 uvicorn 拉起真实后端（127.0.0.1:<port>）；
  3. 两名操作员分别登录，Barrier 同步后用线程池同时 POST
     /api/v1/mutex/slot/acquire {slot_code: "K3"}；
  4. 对照 HTTP 结果、kiln_slots 落行、slot_plates 正式牌台账与
     mutex_events 抢占留痕、/api/v1/shipping/stats 看板占用数给出裁决。

也可对已运行的服务复跑（服务需已具备 op01/op02 与 K3）：
  python race_gd_f07_plate.py --base-url http://127.0.0.1:13411

终态口径：同一窑位 K3 最终只留一块占用牌；另一路必须被拒（409）且不能
也算挂上。满足打印 "RACE VERDICT: PASS" 并以 0 退出，否则 1。
"""

from __future__ import annotations

import argparse
import hashlib
import os
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
K3 = "K3"
EAST = ("op01", "op01", "东侧·拉管一线甲班")
WEST = ("op02", "op02", "西侧·拉管二线乙班")


def _hash(raw: str) -> str:
    return hashlib.sha256(f"glassdraw::{raw}".encode("utf-8")).hexdigest()


def build_fixture(db_path: Path) -> None:
    """重建双路挂牌夹具：K3 + 两名操作员（op01 种子自带，op02  here 补齐）。"""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(db_path) + suffix)
        if p.exists():
            p.unlink()

    os.environ["GLASSDRAW_DB"] = str(db_path)
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))

    from backend.db.connection import get_connection, init_database

    init_database(force_seed=True)
    conn = get_connection()
    try:
        now = "2026-12-06T08:00:00Z"
        conn.execute(
            "INSERT OR IGNORE INTO users (id, username, password_hash, display_name,"
            " role, active, created_at) VALUES (3, ?, ?, ?, 'operator', 1, ?)",
            (WEST[0], _hash(WEST[1]), WEST[2], now),
        )
        conn.execute(
            "INSERT OR IGNORE INTO kiln_slots (id, slot_code, zone, capacity_tubes,"
            " occupied_count, cooling_lane) VALUES (3, ?, '双路抢牌窑位（东/西）', 120, 0, 0)",
            (K3,),
        )
        conn.commit()
    finally:
        conn.close()


def start_server(db_path: Path, port: int) -> subprocess.Popen:
    env = dict(os.environ)
    env["GLASSDRAW_DB"] = str(db_path)
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "backend.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--log-level",
            "warning",
        ],
        cwd=str(ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    return proc


def wait_health(base_url: str, proc: subprocess.Popen, timeout: float = 40.0) -> None:
    import httpx

    deadline = time.time() + timeout
    last_err = ""
    while time.time() < deadline:
        if proc.poll() is not None:
            tail = proc.stdout.read()[-3000:] if proc.stdout else ""
            raise RuntimeError(f"后端进程提前退出 code={proc.returncode}\n{tail}")
        try:
            resp = httpx.get(base_url + "/api/health", timeout=2.0)
            if resp.status_code == 200:
                return
        except Exception as exc:  # noqa: BLE001
            last_err = str(exc)
        time.sleep(0.3)
    raise RuntimeError(f"等待后端健康检查超时：{last_err}")


def login(client, username: str, password: str) -> str:
    resp = client.post("/api/v1/auth/login", json={"username": username, "password": password})
    resp.raise_for_status()
    return resp.json()["token"]


def fire_race(base_url: str) -> dict[str, dict[str, Any]]:
    """Barrier 同步的并发双请求抢 K3。"""
    import httpx

    with httpx.Client(base_url=base_url, timeout=20.0) as bootstrap:
        token_east = login(bootstrap, EAST[0], EAST[1])
        token_west = login(bootstrap, WEST[0], WEST[1])

    barrier = threading.Barrier(2)
    results: dict[str, dict[str, Any]] = {}

    def fire(tag: str, token: str) -> None:
        with httpx.Client(base_url=base_url, timeout=25.0) as client:
            barrier.wait(timeout=20)
            resp = client.post(
                "/api/v1/mutex/slot/acquire",
                headers={"Authorization": f"Bearer {token}"},
                json={"slot_code": K3, "ttl_seconds": 180},
            )
            try:
                body: Any = resp.json()
            except Exception:  # noqa: BLE001
                body = resp.text
            results[tag] = {"status": resp.status_code, "body": body}

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(fire, "east", token_east),
            pool.submit(fire, "west", token_west),
        ]
        for future in futures:
            future.result()
    return results


def read_verdict_state(db_path: Path | None, base_url: str | None) -> dict[str, Any]:
    state: dict[str, Any] = {"k3": None, "events": [], "plates": [], "stats": None, "db_trusted": db_path is not None}
    if db_path is not None and db_path.exists():
        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute(
                "SELECT slot_code, lock_token, lock_owner, lock_expires_at"
                " FROM kiln_slots WHERE slot_code = ?",
                (K3,),
            ).fetchone()
            state["k3"] = dict(row) if row else None
            state["events"] = [
                dict(r)
                for r in conn.execute(
                    "SELECT event_type, winner, loser FROM mutex_events"
                    " WHERE resource_key = ? ORDER BY id",
                    (f"slot:{K3}",),
                ).fetchall()
            ]
            if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='slot_plates'"
            ).fetchone():
                state["plates"] = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT plate_code, owner, token, status FROM slot_plates"
                        " WHERE slot_code = ? ORDER BY id",
                        (K3,),
                    ).fetchall()
                ]
        finally:
            conn.close()
    if base_url:
        try:
            import httpx

            # 看板统计需要鉴权；用 op01 登录一次。
            with httpx.Client(base_url=base_url, timeout=10.0) as client:
                token = login(client, EAST[0], EAST[1])
                stats = client.get(
                    "/api/v1/shipping/stats",
                    headers={"Authorization": f"Bearer {token}"},
                )
                if stats.status_code == 200:
                    state["stats"] = stats.json()
                slots = client.get(
                    "/api/v1/shipping/slots",
                    headers={"Authorization": f"Bearer {token}"},
                )
                if slots.status_code == 200:
                    state["page_k3"] = next(
                        (i for i in slots.json().get("items", []) if i.get("slot_code") == K3),
                        None,
                    )
        except Exception as exc:  # noqa: BLE001
            state["stats_error"] = str(exc)
    return state


def main() -> int:
    parser = argparse.ArgumentParser(description="glassdraw-07 并发双请求抢 K3")
    parser.add_argument("--port", type=int, default=int(os.environ.get("GD_F07_RACE_PORT", "13419")))
    parser.add_argument(
        "--db",
        type=Path,
        default=Path(os.environ["GD_F07_RACE_DB"]) if os.environ.get("GD_F07_RACE_DB") else None,
        help="自管服务时的夹具库；--base-url 模式下可不传（跳过直查）",
    )
    parser.add_argument("--base-url", default=os.environ.get("GD_F07_BASE_URL"), help="复用已运行服务时提供")
    args = parser.parse_args()

    own_server: subprocess.Popen | None = None
    base_url = args.base_url
    db_path: Path | None = args.db
    try:
        if base_url:
            print(f"[race-f07] 复用已运行服务 {base_url}（跳过夹具重建与起服）")
        else:
            if db_path is None:
                db_path = ROOT / "data" / "gd_f07_race.db"
            print(f"[race-f07] 重建夹具 DB={db_path}，启动 uvicorn 端口={args.port}")
            build_fixture(db_path)
            base_url = f"http://127.0.0.1:{args.port}"
            own_server = start_server(db_path, args.port)
            wait_health(base_url, own_server)
            print("[race-f07] 后端健康检查通过")

        print("[race-f07] 东/西两路 Barrier 同步，并发 POST /api/v1/mutex/slot/acquire K3 ...")
        results = fire_race(base_url)

        print("\n=== 双路响应 ===")
        winner_tag: str | None = None
        for tag in ("east", "west"):
            item = results[tag]
            who = EAST[0] if tag == "east" else WEST[0]
            body = item["body"]
            detail = body.get("detail") if isinstance(body, dict) else body
            token = body.get("token") if isinstance(body, dict) else None
            print(f"  {tag:4s} ({who}) -> HTTP {item['status']} | token={token} | detail={detail}")
            if item["status"] == 200:
                winner_tag = tag

        state = read_verdict_state(db_path, base_url)

        print("\n=== K3 落库 / 台账 / 留痕 ===")
        print("  kiln_slots.K3:", state["k3"])
        print("  slot_plates :", state["plates"])
        for ev in state["events"]:
            print(f"  event {ev['event_type']:14s} winner={ev['winner']!r:10} loser={ev['loser']!r}")
        if state.get("stats") is not None:
            print(
                "  dashboard stats: occupied_plate_count="
                f"{state['stats'].get('occupied_plate_count')} "
                f"occupied_slot_count={state['stats'].get('occupied_slot_count')}"
            )
        if state.get("page_k3") is not None:
            page = state["page_k3"]
            print(
                "  slots page K3: lock_owner="
                f"{page.get('lock_owner')} active_plate_count={page.get('active_plate_count')}"
            )

        # —— 裁决 ——
        checks: list[tuple[str, bool, str]] = []
        statuses = sorted(r["status"] for r in results.values())
        checks.append(("HTTP 恰好一胜(200)一败(409)", statuses == [200, 409], f"statuses={statuses}"))

        win_user = EAST[0] if winner_tag == "east" else WEST[0] if winner_tag == "west" else None
        win_body = results[winner_tag]["body"] if winner_tag else {}
        win_token = win_body.get("token") if isinstance(win_body, dict) else None

        acquired = [e for e in state["events"] if e["event_type"] == "slot_acquired"]
        denied = [e for e in state["events"] if e["event_type"] == "slot_denied"]
        if state["db_trusted"]:
            checks.append(("审计恰好一条 slot_acquired", len(acquired) == 1, f"acquired={len(acquired)}"))
            checks.append(("审计恰好一条 slot_denied", len(denied) == 1, f"denied={len(denied)}"))
            k3 = state["k3"] or {}
            checks.append((
                "kiln_slots.K3 唯一持有人=HTTP 胜者",
                bool(win_user) and k3.get("lock_owner") == win_user and k3.get("lock_token") == win_token,
                f"row_owner={k3.get('lock_owner')} win_user={win_user}",
            ))
            active_plates = [p for p in state["plates"] if p.get("status") == "active"]
            if state["plates"]:
                checks.append(("slot_plates 恰好一块 active 正式牌", len(active_plates) == 1, f"active={len(active_plates)}"))
            else:
                checks.append(("slot_plates 台账存在且 K3 一块 active 牌", False, "slot_plates 表/记录缺失（未修复版本）"))
        if state.get("stats") is not None:
            checks.append((
                "总览看板占用牌数把 K3 计为 1",
                state["stats"].get("occupied_plate_count") == 1,
                f"occupied_plate_count={state['stats'].get('occupied_plate_count')}",
            ))
        if state.get("page_k3") is not None:
            checks.append((
                "窑位占用页 K3 正式牌数=1 且持有人=胜者",
                state["page_k3"].get("active_plate_count") == 1
                and state["page_k3"].get("lock_owner") == win_user,
                f"page={state['page_k3'].get('active_plate_count')}/{state['page_k3'].get('lock_owner')}",
            ))

        print("\n=== 裁决明细 ===")
        all_pass = True
        for name, ok, detail in checks:
            print(f"  [{'PASS' if ok else 'FAIL'}] {name} ({detail})")
            all_pass = all_pass and ok

        if all_pass:
            print("\nRACE VERDICT: PASS —— K3 最终只留一块占用牌，另一路被拒且未计占用。")
            return 0
        print("\nRACE VERDICT: FAIL —— 双路抢 K3 未收敛到唯一占用牌。")
        return 1
    finally:
        if own_server is not None:
            own_server.terminate()
            try:
                own_server.wait(timeout=15)
            except subprocess.TimeoutExpired:
                own_server.kill()
                own_server.wait(timeout=10)


if __name__ == "__main__":
    raise SystemExit(main())
