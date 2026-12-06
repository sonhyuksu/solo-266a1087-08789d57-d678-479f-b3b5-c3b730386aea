"""模拟入场 API 端到端测试：

覆盖：关键帧标记与 16 包实收缓存、本楼已开通频道校验、缓存关键帧回补、
预算不足失败、并发等待新关键帧（真实线程 + TestClient）、等待额度耗尽、
淘汰断点报告与关键帧恢复、无关键帧时挂起后恢复、同包只交付一次、
上联转发规则不变、会话查询/404/409 与重置。
"""
from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.state import AppState, state
import app.main as main_module


@pytest.fixture()
def client() -> TestClient:
    # 每个用例全新状态：种子订阅 + 空转发日志 + 空入场缓存/会话
    main_module.state = AppState()
    with TestClient(app) as c:
        yield c
    main_module.state = state


def _send(client: TestClient, channel: str, no: int, keyframe: bool = False):
    return client.post(
        "/forward/send",
        json={"channel": channel, "packet_no": no, "is_keyframe": keyframe},
    )


def _enter(client: TestClient, building: str, channel: str,
           max_wait: int, max_backfill: int):
    return client.post(
        "/playback/enter",
        json={
            "building": building,
            "channel": channel,
            "max_wait_packets": max_wait,
            "max_backfill_packets": max_backfill,
        },
    )


def _fetch(client: TestClient, sid: str, limit: int = 8):
    return client.post(
        f"/playback/sessions/{sid}/fetch", json={"max_packets": limit}
    )


def _wait_session_status(client: TestClient, building: str, channel: str,
                         statuses: set[str], timeout: float = 5.0) -> dict:
    """轮询会话列表，直到出现目标 (楼栋,频道) 且状态在 statuses 中。"""
    deadline = time.time() + timeout
    last: dict | None = None
    while time.time() < deadline:
        data = client.get("/playback/sessions").json()
        for s in data["sessions"]:
            if (s["building"] == building and s["channel"] == channel
                    and s["status"] in statuses):
                return s
            last = s
        time.sleep(0.02)
    raise AssertionError(f"未等到会话状态 {statuses}，最后看到: {last}")


def _enter_in_thread(client: TestClient, payload: dict):
    """在工作线程发起阻塞式入场，返回 (executor, future)。"""
    executor = ThreadPoolExecutor(max_workers=1)
    future = executor.submit(client.post, "/playback/enter", json=payload)
    return executor, future


# ---------- 关键帧标记与 16 包实收缓存 ----------
def test_send_marks_keyframe_and_populates_building_cache(client: TestClient) -> None:
    r = client.post(
        "/forward/send", json={"channel": "C1", "packet_no": 1, "keyframe": True}
    )
    assert r.status_code == 200
    data = r.json()
    assert data["is_keyframe"] is True
    assert data["delivered"] == {"B1": "U1", "B2": "U1"}

    cache_b1 = client.get("/playback/cache/B1/C1").json()
    assert cache_b1["cache_capacity"] == 16
    assert cache_b1["cached_count"] == 1
    assert cache_b1["packets"] == [
        {"seq": 1, "packet_no": 1, "is_keyframe": True, "via_uplink": "U1",
         "received_at": cache_b1["packets"][0]["received_at"]}
    ]
    assert cache_b1["keyframe_seqs"] == [1]

    cache_b2 = client.get("/playback/cache/B2/C1").json()
    assert cache_b2["packets"][0]["is_keyframe"] is True

    # 未订阅 C1 的楼栋（B3 订 C2）没有该频道缓存记录
    cache_b3 = client.get("/playback/cache/B3/C1").json()
    assert cache_b3["cached_count"] == 0

    # 不带标记时默认非关键帧（旧客户端兼容）
    _send(client, "C1", 2)
    assert client.get("/playback/cache/B1/C1").json()["packets"][1]["is_keyframe"] is False


def test_cache_retains_only_last_16_receipts(client: TestClient) -> None:
    for no in range(1, 21):
        _send(client, "C1", no)
    cache = client.get("/playback/cache/B1/C1").json()
    assert cache["cached_count"] == 16
    assert cache["oldest_seq"] == 5
    assert cache["latest_seq"] == 20
    assert [p["packet_no"] for p in cache["packets"]] == list(range(5, 21))
    assert [p["seq"] for p in cache["packets"]] == list(range(5, 21))


def test_cache_endpoint_validates_building_and_channel(client: TestClient) -> None:
    assert client.get("/playback/cache/B99/C1").status_code == 422
    assert client.get("/playback/cache/B1/CX").status_code == 422


# ---------- 入场前置校验 ----------
def test_enter_requires_opened_channel(client: TestClient) -> None:
    # 种子中 B7 未开通任何频道
    r = _enter(client, "B7", "C1", max_wait=0, max_backfill=8)
    assert r.status_code == 400
    data = r.json()
    assert data["status"] == "rejected"
    assert data["reason"] == "not_subscribed"

    assert _enter(client, "B1", "CX", 0, 8).status_code == 422
    assert _enter(client, "B99", "C1", 0, 8).status_code == 422
    assert _enter(client, "B1", "C1", -1, 8).status_code == 422
    assert _enter(client, "B1", "C1", 0, -1).status_code == 422


# ---------- 回补：缓存关键帧起播 + 分批 + 同一实收顺序 ----------
def test_backfill_from_cached_keyframe_in_batches(client: TestClient) -> None:
    # 16 个 C1 实收包 101..116；关键帧 101 与 110（seq 1 与 10）
    for no in range(101, 117):
        _send(client, "C1", no, keyframe=no in (101, 110))

    r = _enter(client, "B1", "C1", max_wait=0, max_backfill=8)
    assert r.status_code == 200
    ent = r.json()
    assert ent["status"] == "started"
    assert ent["start_source"] == "cache_backfill"
    assert ent["start_keyframe"] == {"seq": 10, "packet_no": 110, "is_keyframe": True}
    assert ent["backfill_span"] == 7  # seq10..16 共 7 包（含关键帧）
    sid = ent["session_id"]

    # 第一批 4 包：从关键帧 110 按实收顺序
    b1 = _fetch(client, sid, 4).json()
    assert b1["status"] == "started"
    assert [p["packet_no"] for p in b1["batch"]] == [110, 111, 112, 113]
    assert [p["order_in_entry"] for p in b1["batch"]] == [1, 2, 3, 4]
    assert all(p["phase"] == "backfill" for p in b1["batch"])
    assert b1["breakpoint"] is None and b1["resync"] is None
    assert b1["caught_up"] is False

    # 第二批一次领完剩余回补 3 包
    b2 = _fetch(client, sid, 10).json()
    assert [p["packet_no"] for p in b2["batch"]] == [114, 115, 116]
    assert b2["caught_up"] is True

    # 已到边沿：再领为空，且不重复交付
    b3 = _fetch(client, sid, 5).json()
    assert b3["batch"] == []
    assert b3["caught_up"] is True

    detail = client.get(f"/playback/sessions/{sid}").json()
    assert detail["delivered_packet_nos"] == list(range(110, 117))
    assert detail["delivered_count"] == 7

    # 入场后新到的直播包按同一顺序续接
    _send(client, "C1", 117)
    _send(client, "C1", 118, keyframe=True)
    b4 = _fetch(client, sid, 10).json()
    assert [p["packet_no"] for p in b4["batch"]] == [117, 118]
    assert [p["phase"] for p in b4["batch"]] == ["live", "live"]
    assert b4["batch"][1]["is_keyframe"] is True
    detail = client.get(f"/playback/sessions/{sid}").json()
    assert detail["delivered_packet_nos"] == list(range(110, 119))


def test_backfill_budget_too_small_fails(client: TestClient) -> None:
    # B2/C1：5 个包，唯一关键帧在最老的 501，跨度 5 > 回补预算 2
    for no in range(501, 506):
        _send(client, "C1", no, keyframe=(no == 501))

    r = _enter(client, "B2", "C1", max_wait=0, max_backfill=2)
    assert r.status_code == 200
    data = r.json()
    assert data["status"] == "entry_failed"
    assert data["reason"] == "no_startable_keyframe"
    assert data["stage"] == "cache"
    sid = data["session_id"]

    # 失败会话不能领包
    fr = _fetch(client, sid, 4)
    assert fr.status_code == 409
    assert fr.json()["reason"] == "entry_failed 会话不能领包，请重新入场"

    # 对照：把预算放宽到 5 即可从 501 补起
    ok = _enter(client, "B2", "C1", max_wait=0, max_backfill=5).json()
    assert ok["status"] == "started"
    assert ok["start_keyframe"]["packet_no"] == 501


def test_enter_with_empty_cache_and_zero_wait_fails(client: TestClient) -> None:
    data = _enter(client, "B1", "C1", max_wait=0, max_backfill=16).json()
    assert data["status"] == "entry_failed"
    assert data["reason"] == "no_startable_keyframe"


# ---------- 等待新关键帧（真实并发） ----------
def test_wait_for_new_keyframe_within_budget(client: TestClient) -> None:
    # B3 已开通 C2（种子 U1）；先试发 4 个非关键包，缓存里没有关键帧
    for no in range(201, 205):
        _send(client, "C2", no)

    executor, fut = _enter_in_thread(
        client,
        {"building": "B3", "channel": "C2",
         "max_wait_packets": 5, "max_backfill_packets": 2},
    )
    try:
        waiting = _wait_session_status(client, "B3", "C2", {"waiting"})
        assert waiting["status"] == "waiting"

        # 入场后的第 1、2 个实收包仍非关键帧，第 3 个是关键帧 -> 额度内起播
        _send(client, "C2", 205)
        _send(client, "C2", 206)
        _send(client, "C2", 207, keyframe=True)

        r = fut.result(timeout=10)
    finally:
        executor.shutdown(wait=True)

    assert r.status_code == 200
    ent = r.json()
    assert ent["status"] == "started"
    assert ent["start_source"] == "waited_keyframe"
    assert ent["start_keyframe"] == {"seq": 7, "packet_no": 207, "is_keyframe": True}
    assert ent["wait_packets_observed"] == 3
    sid = ent["session_id"]

    # 起播关键帧本身在第一次分批领取中交付；201..206 属于入场前且无符合预算的
    # 缓存关键帧，不会作为本次入场的交付内容
    b1 = _fetch(client, sid, 2).json()
    assert [p["packet_no"] for p in b1["batch"]] == [207]
    assert b1["batch"][0]["phase"] == "live"
    assert b1["caught_up"] is True

    # 后续直播包按实收顺序续交
    _send(client, "C2", 208)
    _send(client, "C2", 209, keyframe=True)
    b2 = _fetch(client, sid, 4).json()
    assert [p["packet_no"] for p in b2["batch"]] == [208, 209]

    detail = client.get(f"/playback/sessions/{sid}").json()
    assert detail["delivered_packet_nos"] == [207, 208, 209]


def test_wait_budget_exhausted_reports_entry_failure(client: TestClient) -> None:
    # B6 已开通 C4（种子 U2）；3 个非关键包打底
    for no in range(401, 404):
        _send(client, "C4", no)

    executor, fut = _enter_in_thread(
        client,
        {"building": "B6", "channel": "C4",
         "max_wait_packets": 2, "max_backfill_packets": 0},
    )
    try:
        _wait_session_status(client, "B6", "C4", {"waiting"})
        _send(client, "C4", 404)  # 后续第 1 包，非关键帧
        _send(client, "C4", 405)  # 后续第 2 包，非关键帧 -> 额度用完
        r = fut.result(timeout=10)
    finally:
        executor.shutdown(wait=True)

    data = r.json()
    assert r.status_code == 200
    assert data["status"] == "entry_failed"
    assert data["reason"] == "wait_budget_exhausted"
    assert data["stage"] == "wait"
    assert data["wait_packets_observed"] == 2

    # 失败后再来关键帧也不会复活该会话
    _send(client, "C4", 406, keyframe=True)
    fr = _fetch(client, data["session_id"], 4)
    assert fr.status_code == 409


def test_wait_keyframe_count_only_counts_post_entry_packets(client: TestClient) -> None:
    """注册与快照之间到达的包计入缓存边沿，不占用等待额度（边界一致性）。"""
    for no in range(601, 604):
        _send(client, "C1", no)
    # max_wait=1：先发一个入场后的非关键包耗尽额度；用线程时序保证等待已建立
    executor, fut = _enter_in_thread(
        client,
        {"building": "B1", "channel": "C1",
         "max_wait_packets": 1, "max_backfill_packets": 0},
    )
    try:
        _wait_session_status(client, "B1", "C1", {"waiting"})
        _send(client, "C1", 604)  # 第 1 个后续包非关键帧 -> 立即失败
        r = fut.result(timeout=10)
    finally:
        executor.shutdown(wait=True)
    assert r.json()["reason"] == "wait_budget_exhausted"


# ---------- 掉队：淘汰断点 + 关键帧恢复 ----------
def test_breakpoint_eviction_then_keyframe_recovery(client: TestClient) -> None:
    # B4 已开通 C3（种子 U2）。先发 18 包，关键帧 301/317；缓存留 seq3..18
    for no in range(301, 319):
        _send(client, "C3", no, keyframe=no in (301, 317))

    ent = _enter(client, "B4", "C3", max_wait=0, max_backfill=5).json()
    assert ent["status"] == "started"
    assert ent["start_keyframe"]["packet_no"] == 317  # seq17，跨度 2
    sid = ent["session_id"]

    # 只领 1 包：游标停在 seq18（318 待领）
    b0 = _fetch(client, sid, 1).json()
    assert [p["packet_no"] for p in b0["batch"]] == [317]

    # 不领包继续试发 22 个包（319..340，关键帧 325/333）：
    # 缓存被淘汰到只剩 seq25..40（包 325..340），待领的 seq18..24（318..324）被淘汰
    for no in range(319, 341):
        _send(client, "C3", no, keyframe=no in (325, 333))

    b1 = _fetch(client, sid, 10).json()
    assert b1["status"] == "started"
    bp = b1["breakpoint"]
    assert bp is not None
    assert bp["type"] == "packets_evicted"
    assert bp["missing_seq_range"] == [18, 24]
    assert bp["missing_count"] == 7
    assert [p["packet_no"] for p in bp["missing_packets"]] == list(range(318, 325))
    # 从断点后缓存内最早的关键帧 325（seq25）恢复
    assert b1["resync"]["recovery_keyframe"]["packet_no"] == 325
    assert b1["resync"]["recovery_keyframe"]["seq"] == 25
    # 同一次 fetch 内即从恢复关键帧开始按实收顺序交付 10 包
    assert [p["packet_no"] for p in b1["batch"]] == list(range(325, 335))
    assert b1["caught_up"] is False

    # 再领一批追上缓存边沿
    b2 = _fetch(client, sid, 10).json()
    assert [p["packet_no"] for p in b2["batch"]] == list(range(335, 341))
    assert b2["caught_up"] is True

    # 直播继续：新包按同一顺序交付
    _send(client, "C3", 341)
    _send(client, "C3", 342, keyframe=True)
    b3 = _fetch(client, sid, 10).json()
    assert [p["packet_no"] for p in b3["batch"]] == [341, 342]

    detail = client.get(f"/playback/sessions/{sid}").json()
    # 实际交付：317，跳过被淘汰的 318..324，从 325 连续到 342
    assert detail["delivered_packet_nos"] == [317] + list(range(325, 343))
    assert 318 not in detail["delivered_packet_nos"]
    assert any(e["type"] == "breakpoint_resync" for e in detail["events"])
    assert detail["delivered_count"] == 1 + (342 - 325 + 1)


def test_breakpoint_without_keyframe_awaits_then_recovers(client: TestClient) -> None:
    # B6/C4：5 包，仅第 5 包是关键帧；入场后领走关键帧，游标停在 seq6
    for no in range(1, 6):
        _send(client, "C4", no, keyframe=(no == 5))
    ent = _enter(client, "B6", "C4", max_wait=0, max_backfill=1).json()
    sid = ent["session_id"]
    assert [p["packet_no"] for p in _fetch(client, sid, 1).json()["batch"]] == [5]

    # 连续 20 个非关键包 6..25，缓存只剩 seq10..25；待领 seq6..9 被淘汰，
    # 且缓存中已无任何关键帧
    for no in range(6, 26):
        _send(client, "C4", no)

    b1 = _fetch(client, sid, 10).json()
    assert b1["status"] == "awaiting_keyframe"
    assert b1["batch"] == []
    assert b1["breakpoint"]["missing_seq_range"] == [6, 9]
    assert [p["packet_no"] for p in b1["breakpoint"]["missing_packets"]] == [6, 7, 8, 9]
    assert b1["resync"] is None

    # 新试发一个关键帧 26 -> 再次领包时报告更大的断点并从 26 恢复
    _send(client, "C4", 26, keyframe=True)
    b2 = _fetch(client, sid, 10).json()
    assert b2["status"] == "started"
    assert b2["breakpoint"]["missing_seq_range"] == [6, 10]
    assert b2["resync"]["recovery_keyframe"]["packet_no"] == 26
    assert [p["packet_no"] for p in b2["batch"]] == [26]
    assert b2["caught_up"] is True


# ---------- 去重 / 会话查询 / 重置 / 上联规则 ----------
def test_same_packet_number_delivered_once_in_entry(client: TestClient) -> None:
    # 同一包号 100 试发两次（两条实收记录），第一次标记关键帧
    _send(client, "C1", 100, keyframe=True)
    _send(client, "C1", 100, keyframe=False)

    ent = _enter(client, "B1", "C1", max_wait=0, max_backfill=16).json()
    sid = ent["session_id"]
    assert ent["start_keyframe"]["packet_no"] == 100

    b = _fetch(client, sid, 10).json()
    assert [p["packet_no"] for p in b["batch"]] == [100]  # 重复实收不二次交付
    assert b["delivered_total"] == 1
    again = _fetch(client, sid, 10).json()
    assert again["batch"] == []


def test_fetch_unknown_session_404(client: TestClient) -> None:
    r = _fetch(client, "ES-9999", 4)
    assert r.status_code == 404
    assert r.json()["reason"] == "unknown_session"


def test_fetch_while_entry_still_waiting_returns_409(client: TestClient) -> None:
    _send(client, "C1", 701)  # 有缓存包但非关键帧；回补预算 0 -> 进入等待
    executor, fut = _enter_in_thread(
        client,
        {"building": "B1", "channel": "C1",
         "max_wait_packets": 5, "max_backfill_packets": 0},
    )
    try:
        waiting = _wait_session_status(client, "B1", "C1", {"waiting"})
        sid = waiting["session_id"]
        r = _fetch(client, sid, 4)
        assert r.status_code == 409
        assert r.json()["reason"] == "entry_in_progress" or \
            r.json()["status"] == "session_in_progress"
        # 放行一个关键帧让等待中的入场正常结束
        _send(client, "C1", 702, keyframe=True)
        ent = fut.result(timeout=10).json()
        assert ent["status"] == "started"
    finally:
        executor.shutdown(wait=True)


def test_playback_reset_clears_cache_and_sessions(client: TestClient) -> None:
    _send(client, "C1", 1)
    _enter(client, "B1", "C1", 0, 16)
    assert client.get("/playback").json()["sessions"] != []

    r = client.post("/playback/reset")
    assert r.status_code == 200
    assert r.json()["status"] == "reset"
    assert client.get("/playback/cache/B1/C1").json()["cached_count"] == 0
    assert client.get("/playback/sessions").json()["sessions"] == []

    # /forward/reset 联动清空入场状态，但订阅分配不受影响
    _send(client, "C1", 2)
    client.post("/forward/reset")
    assert client.get("/playback/cache/B1/C1").json()["cached_count"] == 0
    assert client.get("/subscriptions").json()["total"] == 6


def test_playback_does_not_change_uplink_forwarding_rules(client: TestClient) -> None:
    # B4 的 C3 强制改线 U2->U1 后，转发仍按唯一已生效分配执行
    pr = client.post(
        "/subscriptions/provision",
        json={"items": [{"building": "B4", "channel": "C3",
                         "allowed_uplinks": ["U1"], "max_rewires": 1}]},
    )
    assert pr.json()["status"] == "activated"

    s = _send(client, "C3", 77, keyframe=True).json()
    assert s["uplink_copies"] == {"U1": 1, "U2": 1}
    assert s["delivered"] == {"B4": "U1", "B5": "U2"}

    # 入场/领包只读缓存，不改动订阅
    ent = _enter(client, "B4", "C3", 0, 16).json()
    assert ent["status"] == "started"
    _fetch(client, ent["session_id"], 8)
    assert client.get("/subscriptions").json()["total"] == 6
    cache_b4 = client.get("/playback/cache/B4/C3").json()
    assert cache_b4["packets"][-1]["via_uplink"] == "U1"
    cache_b5 = client.get("/playback/cache/B5/C3").json()
    assert cache_b5["packets"][-1]["via_uplink"] == "U2"


def test_sessions_list_and_detail_shape(client: TestClient) -> None:
    _send(client, "C1", 1, keyframe=True)
    ent = _enter(client, "B1", "C1", max_wait=2, max_backfill=16).json()
    sid = ent["session_id"]

    listed = client.get("/playback/sessions").json()["sessions"]
    assert any(s["session_id"] == sid and s["status"] == "started" for s in listed)

    detail = client.get(f"/playback/sessions/{sid}").json()
    assert detail["building"] == "B1"
    assert detail["channel"] == "C1"
    assert detail["budgets"] == {"max_wait_packets": 2, "max_backfill_packets": 16}
    assert any(e["type"] == "start" for e in detail["events"])
    assert client.get("/playback/sessions/NOPE").status_code == 404
