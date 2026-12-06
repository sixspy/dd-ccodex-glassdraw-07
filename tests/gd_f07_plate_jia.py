"""glassdraw-07 · 失败测甲：窑位锁服务不得让两块占用牌同时挂上 K3。

主链路：同窑位双路抢占用牌（编号 glassdraw-07）。

甲写法的正确性口径（本文件锁定，且全系统只走这一条写路径）：
1. 占用牌发放与窑位落行锁在同一个数据库事务里，以 ``BEGIN IMMEDIATE``
   把东侧/西侧两路并发串行化；
2. 抢牌失败的一路得到 ``ok=False``（HTTP 层 409），其正式第二块牌零改：
   ``kiln_slots`` 的牌列不被它改写、``slot_plates`` 不产生它的 active 牌、
   审计里不出现第二条 ``slot_acquired``；
3. 同一窑位 K3 最终只有一块 active 正式占用牌；落选一路只留下
   ``slot_denied`` 抢占留痕。

未修复的 ``backend/mutex/locks.py`` 是“先 SELECT 判空、再 UPDATE 落牌”的
检查-执行分离，两个线程会同时读到空牌并各自提交成功 —— 本文件在修复前
应当打红（双成功 / 两条 acquired / 台账缺表或多牌）。
"""

from __future__ import annotations

import pytest

from gd_f07_kit import (
    EAST_USER,
    K3,
    WEST_USER,
    K3World,
    winner_of,
)


@pytest.fixture
def world(tmp_path, monkeypatch) -> K3World:
    return K3World(tmp_path / "gd_f07_plate_jia.db", monkeypatch).setup()


def _count(events: list[dict], event_type: str) -> int:
    return sum(1 for e in events if e.get("event_type") == event_type)


def test_jia_01_dual_route_fixture_k3_two_plates_cannot_both_win(world: K3World) -> None:
    """复现双路挂牌夹具：东/西两路同时挂 K3，断言只有一块牌挂成。"""
    results = world.race_service()

    # —— 夹具复现后的第一性断言：两路不能都 ok ——
    ok_owners = [owner for owner, r in results.items() if r.get("ok")]
    assert len(ok_owners) == 1, (
        f"窑位锁服务让 {len(ok_owners)} 路同时挂上 K3：{results}"
    )
    winner = ok_owners[0]
    loser = WEST_USER if winner == EAST_USER else EAST_USER

    win_result = results[winner]
    lose_result = results[loser]
    assert win_result["token"], "胜出一路必须拿到占用牌 token"
    assert lose_result.get("ok") is False, f"落选一路必须提交失败：{lose_result}"
    assert not lose_result.get("token"), "落选一路不得拿到正式牌 token"
    assert "持有" in lose_result.get("reason", "") or "占用" in lose_result.get("reason", "")

    # —— 窑位落行：K3 牌列只指向胜出者 ——
    k3 = world.k3()
    assert k3 is not None
    assert k3["slot_code"] == K3
    assert k3["lock_owner"] == winner
    assert k3["lock_token"] == win_result["token"]
    assert k3["lock_expires_at"], "占用牌必须带过期时间"

    # —— 正式牌台账：K3 恰好一块 active 牌，且属于胜出者 ——
    plates = world.active_plates()
    assert len(plates) == 1, f"K3 active 正式占用牌必须恰好 1 块，实际 {plates}"
    assert plates[0]["owner"] == winner
    assert plates[0]["token"] == win_result["token"]
    assert plates[0]["status"] == "active"

    # —— 编年审计（mutex_events）抢占留痕：一条 acquired + 一条 denied ——
    events = world.events()
    assert _count(events, "slot_acquired") == 1, f"正式发牌留痕必须只有 1 条：{events}"
    assert _count(events, "slot_denied") == 1, f"落选抢牌必须留 1 条 denied：{events}"
    acquired = [e for e in events if e["event_type"] == "slot_acquired"][0]
    denied = [e for e in events if e["event_type"] == "slot_denied"][0]
    assert acquired["winner"] == winner
    assert denied["winner"] == winner and denied["loser"] == loser


def test_jia_02_loser_retry_still_zero_second_official_plate(world: K3World) -> None:
    """胜出者持牌期间，落选路再次抢 K3 仍失败，且正式第二块牌始终零改。"""
    first = world.race_service()
    winner = winner_of(first)
    assert winner is not None
    loser = WEST_USER if winner == EAST_USER else EAST_USER

    k3_before = world.k3()
    plates_before = world.active_plates()
    acquired_before = _count(world.events(), "slot_acquired")

    retry = world.race_service(owners=(loser,))  # 单路重抢
    assert retry[loser].get("ok") is False
    assert not retry[loser].get("token")

    k3_after = world.k3()
    plates_after = world.active_plates()
    assert k3_after["lock_owner"] == k3_before["lock_owner"] == winner
    assert k3_after["lock_token"] == k3_before["lock_token"]
    assert plates_after == plates_before
    assert len(plates_after) == 1
    assert _count(world.events(), "slot_acquired") == acquired_before
    assert _count(world.events(), "slot_denied") >= 1


def test_jia_03_same_operator_renew_is_idempotent_single_plate(world: K3World) -> None:
    """同一名操作员重复挂牌走续期，不发第二块牌、不新增 acquired 留痕。"""
    first = world.race_service(owners=(EAST_USER,))
    assert first[EAST_USER]["ok"] is True
    token1 = first[EAST_USER]["token"]

    renew = world.race_service(owners=(EAST_USER,))
    assert renew[EAST_USER]["ok"] is True
    assert renew[EAST_USER].get("renewed") is True
    assert renew[EAST_USER]["token"] == token1

    assert len(world.active_plates()) == 1
    assert _count(world.events(), "slot_acquired") == 1


def test_jia_04_repeated_barrier_storms_never_produce_two_plates(world: K3World) -> None:
    """多轮 Barrier 风暴：每一轮 K3 都只能有一块正式牌（压测防时序偶发）。"""
    for round_no in range(3):
        world.reset_k3()
        results = world.race_service()
        ok_owners = [o for o, r in results.items() if r.get("ok")]
        assert len(ok_owners) == 1, f"第 {round_no} 轮出现双牌：{results}"
        assert len(world.active_plates()) == 1, f"第 {round_no} 轮正式牌数不为 1"
        events = world.events()
        assert _count(events, "slot_acquired") == 1, f"第 {round_no} 轮 acquired 异常：{events}"
        assert _count(events, "slot_denied") == 1, f"第 {round_no} 轮 denied 异常：{events}"


def test_jia_05_winner_release_closes_plate_and_other_route_can_reclaim(world: K3World) -> None:
    """胜出者释放：牌台账闭环 released、窑位清空；落选路随后可原子升正领取。"""
    from backend.mutex.locks import release_slot_lock

    results = world.race_service()
    winner = winner_of(results)
    assert winner is not None
    loser = WEST_USER if winner == EAST_USER else EAST_USER
    win_token = results[winner]["token"]

    # 持牌期间，落选路无权释放他人占用牌（路由层映射 403）。
    forbidden = release_slot_lock(K3, loser)
    assert forbidden.get("ok") is False, forbidden
    assert world.k3()["lock_owner"] == winner  # 拒绝释放不得改牌

    released = release_slot_lock(K3, winner)
    assert released.get("ok") is True, released

    k3 = world.k3()
    assert k3["lock_owner"] is None and k3["lock_token"] is None
    assert world.active_plates() == []  # 旧牌已闭环，不再有 active
    plates = world.all_plates()
    assert len(plates) == 1 and plates[0]["status"] == "released" and plates[0]["token"] == win_token
    assert _count(world.events(), "slot_released") == 1

    # 落选路（或任一路）重新抢 K3：旧 released 行不挡部分唯一索引，新牌唯一 active
    reclaim = world.race_service(owners=(loser,))
    assert reclaim[loser].get("ok") is True, reclaim
    assert len(world.active_plates()) == 1
    assert world.active_plates()[0]["owner"] == loser
    assert world.k3()["lock_owner"] == loser
