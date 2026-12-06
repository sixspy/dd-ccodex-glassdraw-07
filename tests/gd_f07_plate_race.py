"""glassdraw-07 · 争用失败测：两名操作员并发双请求抢窑位 K3。

与 gd_f07_plate_jia（锁服务层）、gd_f07_slot_yi（窑位占用页层）互补，
本文件走完整 HTTP 链路：两名已鉴权操作员（op01 东侧 / op02 西侧）在
Barrier 同步后同时 ``POST /api/v1/mutex/slot/acquire`` 抢 K3，然后对照
总览看板数据源、窑位占用数据、出窑批次列表与前端看板脚本。

终态不变量（任务口径）：同一窑位 K3 最终只留一块占用牌，另一路不能也算挂上；
总览看板的占用数把 K3 计一次；``race_gd_f07_plate.py`` 并发脚本自身也必须
以退出码 0 给出同一结论。

修复前本文件应当打红：K3 被 ``min_length=3`` 拦成 422，且锁服务无事务
串行化，并发下两路都可能返回 200 并各留一条 acquired。
"""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

from gd_f07_kit import (
    EAST_PASS,
    EAST_USER,
    K3,
    ROOT,
    WEST_PASS,
    WEST_USER,
    K3World,
    summarize_race,
)

RACE_SCRIPT = ROOT / "race_gd_f07_plate.py"
DASHBOARD_JS = ROOT / "frontend" / "js" / "views" / "dashboard.js"


@pytest.fixture
def world(tmp_path, monkeypatch) -> K3World:
    return K3World(tmp_path / "gd_f07_plate_race.db", monkeypatch).setup()


def test_race_01_two_operators_concurrent_claim_k3_leaves_one_plate(world: K3World) -> None:
    client = world.make_client()
    token_east = world.login(client, EAST_USER, EAST_PASS)
    token_west = world.login(client, WEST_USER, WEST_PASS)

    results, race_client = world.race_http({EAST_USER: token_east, WEST_USER: token_west})
    statuses, ok_tag = summarize_race(results)

    # —— 争用主断言：两名操作员同时抢，只有一人挂上牌 ——
    assert statuses == [200, 409], f"两名操作员抢 K3 结果应为一胜一败：{results}"
    assert ok_tag in ("east", "west")
    winner_user = EAST_USER if ok_tag == "east" else WEST_USER
    loser_user = WEST_USER if winner_user == EAST_USER else EAST_USER

    win_status, win_body = results[ok_tag]
    lose_status, lose_body = results["west" if ok_tag == "east" else "east"]
    assert win_status == 200 and win_body.get("token")
    assert lose_status == 409
    assert "持有" in str(lose_body.get("detail", "")) or "占用" in str(lose_body.get("detail", ""))

    # —— 落库终态：K3 一块正式牌 + 一 acquired 一 denied ——
    k3 = world.k3()
    assert k3 is not None and k3["lock_owner"] == winner_user
    plates = world.active_plates()
    assert len(plates) == 1
    assert plates[0]["owner"] == winner_user and plates[0]["token"] == win_body["token"]
    events = world.events()
    assert sum(1 for e in events if e["event_type"] == "slot_acquired") == 1
    denied = [e for e in events if e["event_type"] == "slot_denied"]
    assert len(denied) == 1 and denied[0]["loser"] == loser_user

    # —— 窑位占用页数据源（与 slot_yi 同契约，这里从争用侧复核）——
    slots_resp = race_client.get(
        "/api/v1/shipping/slots", headers={"Authorization": f"Bearer {token_east}"}
    )
    assert slots_resp.status_code == 200
    k3_page = next(item for item in slots_resp.json()["items"] if item["slot_code"] == K3)
    assert k3_page["active_plate_count"] == 1
    assert k3_page["plate"]["owner"] == winner_user

    # —— 总览看板：占用数只能把 K3 计一次（禁把双路/影子都算占用）——
    stats_resp = race_client.get(
        "/api/v1/shipping/stats", headers={"Authorization": f"Bearer {token_east}"}
    )
    assert stats_resp.status_code == 200, stats_resp.text
    stats = stats_resp.json()
    assert stats.get("occupied_plate_count") == 1, f"看板占用牌数应为 1：{stats}"
    assert stats.get("occupied_slot_count") == 1, f"看板挂牌窑位数应为 1：{stats}"
    board_plates = stats.get("slot_plates") or []
    k3_board = [p for p in board_plates if p.get("slot_code") == K3]
    assert len(k3_board) == 1 and k3_board[0]["owner"] == winner_user
    # 既有的在窑批/已盖章等指标仍在，五页口径未被破坏
    assert "in_kiln_lots" in stats and "stamped_lots" in stats and "slots" in stats

    dashboard_source = DASHBOARD_JS.read_text(encoding="utf-8")
    assert "occupied_plate_count" in dashboard_source, "总览看板必须展示占用牌数"
    assert "occupied_slot_count" in dashboard_source, "总览看板必须展示挂牌窑位数"

    # —— 出窑合格侧对照：给 K3 建批次不产生牌，盖章/批次读模型仍按同一窑位对账 ——
    lot_resp = race_client.post(
        "/api/v1/shipping/lots",
        headers={"Authorization": f"Bearer {token_east}"},
        json={"slot_id": k3["id"], "in_tube_count": 48, "trial_batch": 0},
    )
    assert lot_resp.status_code == 200, lot_resp.text
    lot_code = lot_resp.json()["lot"]["lot_code"]
    lots_resp = race_client.get(
        "/api/v1/shipping/lots", headers={"Authorization": f"Bearer {token_east}"}
    )
    assert lots_resp.status_code == 200
    k3_lots = [
        lot for lot in lots_resp.json()["items"]
        if lot.get("lot_code") == lot_code and lot.get("slot_code") == K3
    ]
    assert len(k3_lots) == 1, "出窑批次必须能按 K3 窑位对齐"
    # 建批次 / 查批次全程不得多发占用牌
    assert len(world.active_plates()) == 1


def test_race_02_standalone_script_race_gd_f07_plate_passes(tmp_path) -> None:
    """race_gd_f07_plate.py 以并发双请求抢 K3，终态一牌时退出码必须为 0。"""
    assert RACE_SCRIPT.exists(), "仓库根目录必须提供 race_gd_f07_plate.py"
    script_source = RACE_SCRIPT.read_text(encoding="utf-8")
    assert "ThreadPoolExecutor" in script_source or "threading" in script_source
    assert K3 in script_source

    env = dict(os.environ)
    env["GD_F07_RACE_PORT"] = "13431"
    env["GD_F07_RACE_DB"] = str(tmp_path / "race_gd_f07.db")
    proc = subprocess.run(
        [sys.executable, str(RACE_SCRIPT)],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )
    output = proc.stdout + "\n" + proc.stderr
    assert proc.returncode == 0, (
        f"race_gd_f07_plate.py 退出码 {proc.returncode}，并发抢 K3 终态不满足一牌：\n{output}"
    )
    assert "RACE VERDICT: PASS" in proc.stdout, f"脚本必须打印 PASS 结论：\n{output}"
