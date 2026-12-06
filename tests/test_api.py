"""端到端 API 测试：开通/改线、无解保留、12 笔上限、模拟转发。"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.state import AppState, state
import app.main as main_module


@pytest.fixture()
def client() -> TestClient:
    # 每个用例使用全新状态（重新装载种子订阅、清空转发日志）
    main_module.state = AppState()
    with TestClient(app) as c:
        yield c
    main_module.state = state


def _item(building: str, channel: str, uplinks: list[str], rewires: int) -> dict:
    return {
        "building": building,
        "channel": channel,
        "allowed_uplinks": uplinks,
        "max_rewires": rewires,
    }


# 种子: U1 承载 C1,C2 = 45/100 Mbps；U2 承载 C3,C4 = 80/80 Mbps（恰好打满）；
# 共 6 笔订阅。本批量最小改线数 = 2：
#   B9-C2 只能走 U2：U2 需新增 C2(25)，必须先腾出带宽；
#   B4-C3、B5-C3 被限定只能走 U1，两笔已有订阅都必须改线（2 次），
#   U2 上的 C3 整体下线腾出 45；同频道同上联去重，U1 的 C3 只计一份 45。
FEASIBLE_ITEMS = [
    _item("B9", "C2", ["U2"], 2),
    _item("B4", "C3", ["U1"], 2),
    _item("B5", "C3", ["U1"], 2),
]


# ---------- 初始拓扑 ----------
def test_seed_topology(client: TestClient) -> None:
    data = client.get("/topology").json()
    cur = data["current"]
    assert cur["total"] == 6
    assert cur["uplinks"]["U1"]["used_mbps"] == 45
    assert cur["uplinks"]["U1"]["remaining_mbps"] == 55
    assert cur["uplinks"]["U2"]["used_mbps"] == 80
    assert cur["uplinks"]["U2"]["remaining_mbps"] == 0
    assert cur["uplinks"]["U1"]["carried_channels"] == ["C1", "C2"]
    assert cur["uplinks"]["U2"]["carried_channels"] == ["C3", "C4"]


# ---------- 可行的整批改线开通 ----------
def test_feasible_batch_with_rewires(client: TestClient) -> None:
    r = client.post("/subscriptions/provision", json={"items": FEASIBLE_ITEMS})
    assert r.status_code == 200
    data = r.json()
    assert data["status"] == "activated"
    assert data["rewire_count"] == 2
    assert {
        (x["building"], x["channel"], x["from_uplink"], x["to_uplink"])
        for x in data["rewires"]
    } == {("B4", "C3", "U2", "U1"), ("B5", "C3", "U2", "U1")}

    after = data["after"]
    assert after["total"] == 7  # 6 笔已有 + 1 笔新增（B9-C2）
    u1, u2 = after["uplinks"]["U1"], after["uplinks"]["U2"]
    assert u1["within_capacity"] is True
    assert u2["within_capacity"] is True
    # U1: C1+C2+C3 = 20+25+45 = 90（C3 两份订阅只计一份带宽）
    # U2: C2+C4 = 25+35 = 60（C3 整体下线腾出 45，新增 C2 25）
    assert u1["used_mbps"] == 90
    assert u1["remaining_mbps"] == 10
    assert u2["used_mbps"] == 60
    assert u2["remaining_mbps"] == 20
    assert u1["carried_channels"] == ["C1", "C2", "C3"]
    assert u2["carried_channels"] == ["C2", "C4"]


def test_feasible_batch_chooses_minimum_rewires(client: TestClient) -> None:
    """放宽改线预算到 3，求解器仍返回最小改线解（2 笔）。"""
    items = [dict(it, max_rewires=3) for it in FEASIBLE_ITEMS]
    data = client.post("/subscriptions/provision", json={"items": items}).json()
    assert data["status"] == "activated"
    assert data["rewire_count"] == 2


# ---------- 改线预算不足 -> 无解，保留原分配 ----------
def test_infeasible_rewire_budget_preserves_assignment(client: TestClient) -> None:
    before = client.get("/subscriptions").json()
    items = [dict(it, max_rewires=1) for it in FEASIBLE_ITEMS]
    data = client.post("/subscriptions/provision", json={"items": items}).json()
    assert data["status"] == "no_solution"
    assert data["rewires"] == []
    after = client.get("/subscriptions").json()
    assert after == before  # 原分配原样保留
    assert after["total"] == 6


# ---------- 12 笔上限 ----------
def test_total_limit_12(client: TestClient) -> None:
    # 已有 6 笔；B7..B12 为 6 个新楼栋的新订阅 -> 12 笔，恰好可行
    ok = client.post(
        "/subscriptions/provision",
        json={"items": [
            _item(f"B{i}", "C1", ["U1", "U2"], 2) for i in range(7, 13)
        ]},
    ).json()
    assert ok["status"] == "activated"
    assert ok["after"]["total"] == 12

    # 第 13 笔：无空闲楼栋可新建订阅，用 B1 订阅一个它尚未订阅的频道
    over = client.post(
        "/subscriptions/provision",
        json={"items": [_item("B1", "C2", ["U1", "U2"], 0)]},
    ).json()
    assert over["status"] == "no_solution"
    assert "12" in over["reason"]
    assert client.get("/subscriptions").json()["total"] == 12


# ---------- 无需改线的直接开通：同频道同上联带宽只计一份 ----------
def test_provision_without_rewire(client: TestClient) -> None:
    payload = {
        "items": [
            _item("B7", "C1", ["U1"], 0),   # U1 已承载 C1，不增带宽
            _item("B8", "C4", ["U2"], 0),   # U2 已承载 C4，不增带宽
        ]
    }
    data = client.post("/subscriptions/provision", json=payload).json()
    assert data["status"] == "activated"
    assert data["rewire_count"] == 0
    after = data["after"]
    assert after["total"] == 8
    assert after["uplinks"]["U1"]["used_mbps"] == 45
    assert after["uplinks"]["U2"]["used_mbps"] == 80


# ---------- 带宽硬约束：允许上联放不下 ----------
def test_bandwidth_hard_constraint(client: TestClient) -> None:
    # U2 已打满(80/80)且未承载 C1，新增 C1(20) 且不允许改线 -> 100 > 80
    payload = {"items": [_item("B9", "C1", ["U2"], 0)]}
    data = client.post("/subscriptions/provision", json=payload).json()
    assert data["status"] == "no_solution"
    assert client.get("/subscriptions").json()["total"] == 6


def test_bandwidth_shared_channel_does_not_grow(client: TestClient) -> None:
    # 反例对照：U2 已承载 C3，再加一个 C3 订阅楼栋不增加带宽，可直接开通
    payload = {"items": [_item("B9", "C3", ["U2"], 0)]}
    data = client.post("/subscriptions/provision", json=payload).json()
    assert data["status"] == "activated"
    assert data["after"]["uplinks"]["U2"]["used_mbps"] == 80


# ---------- allowed_uplinks 强制改线 ----------
def test_forced_rewire_via_allowed_uplinks(client: TestClient) -> None:
    payload = {"items": [_item("B4", "C3", ["U1"], 1)]}  # 强制 U2->U1
    data = client.post("/subscriptions/provision", json=payload).json()
    assert data["status"] == "activated"
    assert data["rewires"] == [
        {"building": "B4", "channel": "C3", "from_uplink": "U2", "to_uplink": "U1"}
    ]
    # B4 改到 U1 后：U1 新增 C3 -> 45+45=90；
    # U2 仍由 B5 订阅 C3、B6 订阅 C4 -> 45+35=80（频道只在无订阅者时才下线）
    after = data["after"]
    assert after["uplinks"]["U1"]["used_mbps"] == 90
    assert after["uplinks"]["U2"]["used_mbps"] == 80
    assert after["uplinks"]["U1"]["carried_channels"] == ["C1", "C2", "C3"]
    assert after["uplinks"]["U2"]["carried_channels"] == ["C3", "C4"]


# ---------- 重复订阅 / 空批量 / 非法枚举的校验 ----------
def test_duplicate_batch_item_rejected(client: TestClient) -> None:
    payload = {
        "items": [
            _item("B7", "C1", ["U1"], 0),
            _item("B7", "C1", ["U2"], 0),
        ]
    }
    data = client.post("/subscriptions/provision", json=payload).json()
    assert data["status"] == "no_solution"


def test_empty_batch_rejected(client: TestClient) -> None:
    r = client.post("/subscriptions/provision", json={"items": []})
    assert r.status_code == 422


def test_bad_enum_rejected(client: TestClient) -> None:
    r = client.post(
        "/subscriptions/provision",
        json={"items": [{"building": "B1", "channel": "CX",
                         "allowed_uplinks": ["U1"], "max_rewires": 0}]},
    )
    assert r.status_code == 422


def test_unknown_building_rejected(client: TestClient) -> None:
    r = client.post(
        "/subscriptions/provision",
        json={"items": [{"building": "B99", "channel": "C1",
                         "allowed_uplinks": ["U1"], "max_rewires": 0}]},
    )
    assert r.status_code == 422


# ---------- 模拟转发：同频道同上联一份，订阅楼栋各收一份 ----------
def test_forward_seed_assignment(client: TestClient) -> None:
    data = client.post(
        "/forward/send", json={"channel": "C3", "packet_no": 7}
    ).json()
    assert data["status"] == "sent"
    assert data["uplink_copies"] == {"U1": 0, "U2": 1}
    assert data["delivered"] == {"B4": "U2", "B5": "U2"}
    assert data["delivered_buildings"] == ["B4", "B5"]
    assert data["delivered_count"] == 2


def test_forward_shared_uplink_single_copy(client: TestClient) -> None:
    # C1 在 U1 上有 B1、B2 两个订阅楼栋，但 U1 只发一份
    data = client.post(
        "/forward/send", json={"channel": "C1", "packet_no": 1}
    ).json()
    assert data["uplink_copies"] == {"U1": 1, "U2": 0}
    assert set(data["delivered"].keys()) == {"B1", "B2"}


def test_forward_after_rewire_uses_new_assignment(client: TestClient) -> None:
    # 先改线 B4: C3 U2->U1
    client.post(
        "/subscriptions/provision",
        json={"items": [_item("B4", "C3", ["U1"], 1)]},
    )
    data = client.post(
        "/forward/send", json={"channel": "C3", "packet_no": 9}
    ).json()
    # C3 现在经两条上联各承载一份（B4 走 U1，B5 仍走 U2）
    assert data["uplink_copies"] == {"U1": 1, "U2": 1}
    assert data["delivered"] == {"B4": "U1", "B5": "U2"}
    assert "B1" not in data["delivered"]  # 未订阅 C3 的楼栋不收

    log = client.get("/forward/log").json()
    assert len(log["send_log"]) == 1
    assert log["building_packets"]["B4"] == [
        {"channel": "C3", "packet_no": 9, "via_uplink": "U1"}
    ]
    assert log["building_packets"]["B5"] == [
        {"channel": "C3", "packet_no": 9, "via_uplink": "U2"}
    ]

    assert client.post("/forward/reset").json()["status"] == "reset"
    log = client.get("/forward/log").json()
    assert log["send_log"] == []
    assert log["building_packets"] == {}
    # 清空日志不影响已生效分配
    assert client.get("/subscriptions").json()["total"] == 6


def test_forward_single_subscriber_channel(client: TestClient) -> None:
    # C4 仅 B6 订阅
    data = client.post(
        "/forward/send", json={"channel": "C4", "packet_no": 0}
    ).json()
    assert data["uplink_copies"] == {"U1": 0, "U2": 1}
    assert data["delivered"] == {"B6": "U2"}
