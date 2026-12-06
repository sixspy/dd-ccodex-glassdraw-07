"""glassdraw-07 · 失败测乙：窑位占用页不得把东/西两路都画成占用成功。

乙镜头盯的是读模型与页面：前端 ``frontend/js/views/slots.js`` 的数据全部来自
``GET /api/v1/shipping/slots``（外加 ``GET /api/v1/mutex/slot/chronicle``
抢占留痕）。双路抢 K3 之后，页面口径必须是：

* K3 只有一个 ``plate`` 正式牌位 / ``active_plate_count == 1``，持有人为唯一胜者；
* ``race_traces`` 里胜路是 ``slot_acquired``、落选路是 ``slot_denied``，
  落选路在页面上被标成“抢牌失败 / 未挂牌”，绝不能画成第二块占用牌；
* 静态资源 ``/assets/js/views/slots.js`` 确实由后端送出，且源码包含这套
  正式牌 / 留痕分流渲染契约（本环境无浏览器，用资产契约测试锁页面行为）。

正确性口径只择甲一条写路径（事务排他发牌，见 gd_f07_plate_jia）：
系统里不存在“正式牌 + 影子候补同时算占用”的第二口径，页面只读正式牌台账，
落选路只进审计留痕。未修复时 slots 接口没有 plate/race_traces 契约、
slots.js 只显示单个 lock_owner 且挂牌后不刷新，本文件先打红。
"""

from __future__ import annotations

from pathlib import Path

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

SLOTS_JS = ROOT / "frontend" / "js" / "views" / "slots.js"


@pytest.fixture
def world(tmp_path, monkeypatch) -> K3World:
    return K3World(tmp_path / "gd_f07_slot_yi.db", monkeypatch).setup()


def _find_k3(items: list[dict]) -> dict:
    matches = [item for item in items if item.get("slot_code") == K3]
    assert len(matches) == 1, f"窑位占用页必须恰好列出一个 K3 行：{[i.get('slot_code') for i in items]}"
    return matches[0]


def test_yi_01_slot_page_payload_has_one_official_plate_and_split_traces(world: K3World) -> None:
    """双路并发抢 K3 后，窑位占用页数据契约：一正式牌 + 一分流留痕。"""
    client = world.make_client()
    token_east = world.login(client, EAST_USER, EAST_PASS)
    token_west = world.login(client, WEST_USER, WEST_PASS)

    results, race_client = world.race_http({EAST_USER: token_east, WEST_USER: token_west})
    statuses, ok_tag = summarize_race(results)
    # 争用口径：恰好一路 200，另一路 409（修复前 K3 还会被 min_length=3 拦成 422）。
    assert statuses == [200, 409], f"双路抢 K3 的 HTTP 结果不符合一胜一败：{results}"
    assert ok_tag in ("east", "west")
    winner_user = EAST_USER if ok_tag == "east" else WEST_USER
    loser_user = WEST_USER if winner_user == EAST_USER else EAST_USER
    win_body = results[ok_tag][1]
    assert win_body.get("ok", True) is not False
    win_token = win_body.get("token")
    assert win_token

    # —— 窑位占用页主数据 ——
    resp = race_client.get(
        "/api/v1/shipping/slots", headers={"Authorization": f"Bearer {token_east}"}
    )
    assert resp.status_code == 200, resp.text
    k3_page = _find_k3(resp.json()["items"])

    # 页面行上的牌列必须与唯一胜者一致
    assert k3_page["lock_owner"] == winner_user
    assert k3_page["lock_token"] == win_token

    # 正式牌位契约：恰好一块 active 正式牌
    assert k3_page.get("active_plate_count") == 1, f"页面 K3 正式牌数应为 1：{k3_page}"
    plate = k3_page.get("plate")
    assert isinstance(plate, dict), f"页面 K3 必须携带正式占用牌 plate 对象：{k3_page}"
    assert plate["status"] == "active"
    assert plate["owner"] == winner_user
    assert plate["token"] == win_token

    occupancy = k3_page.get("occupancy") or {}
    assert occupancy.get("plate_occupied") is True
    assert occupancy.get("official_plates") == 1
    # 甲口径下没有影子占用计数；任何把落选路算成占用的字段都不允许出现
    assert occupancy.get("shadow_occupied", 0) in (0, None)

    # —— 页面使用的抢占留痕：acquired / denied 各一条，输赢分明 ——
    traces = k3_page.get("race_traces")
    assert isinstance(traces, list) and traces, "窑位页必须携带 K3 双路抢占留痕"
    acquired = [t for t in traces if t.get("event_type") == "slot_acquired"]
    denied = [t for t in traces if t.get("event_type") == "slot_denied"]
    assert len(acquired) == 1 and acquired[0]["winner"] == winner_user
    assert len(denied) == 1 and denied[0]["loser"] == loser_user
    assert denied[0]["winner"] == winner_user

    # —— 编年审计只读接口（页面/审计页可直接查 K3 留痕）——
    chron = race_client.get(
        "/api/v1/mutex/slot/chronicle",
        params={"slot_code": K3},
        headers={"Authorization": f"Bearer {token_east}"},
    )
    assert chron.status_code == 200, chron.text
    chron_items = chron.json()["items"]
    chron_types = {e.get("event_type") for e in chron_items}
    assert "slot_acquired" in chron_types and "slot_denied" in chron_types


def test_yi_02_slots_view_source_and_asset_render_official_vs_denied(world: K3World) -> None:
    """窑位占用页前端必须把正式牌与落选留痕分开画，且静态资产可被服务送出。"""
    source = SLOTS_JS.read_text(encoding="utf-8")

    # 消费后端分流契约
    assert "race_traces" in source, "slots.js 必须渲染 race_traces 抢占留痕"
    assert "slot_denied" in source, "slots.js 必须识别 slot_denied 落选事件"
    assert "未挂牌" in source or "抢牌失败" in source, (
        "slots.js 必须把落选路标成“抢牌失败/未挂牌”，不得显示为占用成功"
    )
    assert "plate" in source, "slots.js 必须渲染正式占用牌 plate 信息"
    # 挂牌/释放操作后必须重新拉取页面，避免本地提示与表格不一致
    assert "await load()" in source or "load()" in source

    client = world.make_client()
    token = world.login(client, EAST_USER, EAST_PASS)
    asset = client.get(
        "/assets/js/views/slots.js",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert asset.status_code == 200, f"窑位占用页脚本资产应可访问：{asset.status_code}"
    assert "race_traces" in asset.text
    assert "slot_denied" in asset.text
