"""整批开通的可行性求解器。

规则（对应题目）：
1. 两路有带宽上限的上联（U1/U2），频道固定码率。
2. 同一频道经同一上联只传一份，带宽只计一份（按 (uplink, channel) 去重）。
3. 整批要么全部开通，要么全部不开通；无可行解时保留原分配。
4. 已有订阅必须保留；本次批量中出现的已有订阅可以改线，但整批改线数有上限。
5. 开通后订阅总数不超过 12。
"""
from __future__ import annotations

from dataclasses import dataclass

from app.models import (
    CHANNEL_BITRATES_MBPS,
    MAX_TOTAL_SUBSCRIPTIONS,
    UPLINK_CAPS_MBPS,
    UPLINKS,
)


@dataclass(frozen=True)
class Subscription:
    building: str
    channel: str
    uplink: str

    def key(self) -> tuple[str, str]:
        return (self.building, self.channel)


@dataclass
class SolveResult:
    feasible: bool
    reason: str
    # 求解后的完整订阅集合（可行时），否则为 None
    subscriptions: list[Subscription] | None = None
    # 改线清单：(building, channel, old_uplink, new_uplink)
    rewires: list[tuple[str, str, str, str]] | None = None
    uplink_view: dict[str, dict] | None = None


def _uplink_view(subscriptions: list[Subscription]) -> dict[str, dict]:
    """按上联汇总：承载频道（去重）、使用/上限带宽、余量、楼栋数。"""
    carriers: dict[str, set[str]] = {u: set() for u in UPLINKS}
    buildings: dict[str, set[str]] = {u: set() for u in UPLINKS}
    for s in subscriptions:
        carriers[s.uplink].add(s.channel)
        buildings[s.uplink].add(s.building)
    view: dict[str, dict] = {}
    for u in UPLINKS:
        used = sum(CHANNEL_BITRATES_MBPS[c] for c in sorted(carriers[u]))
        cap = UPLINK_CAPS_MBPS[u]
        view[u] = {
            "carried_channels": sorted(carriers[u]),
            "subscriber_buildings": sorted(buildings[u]),
            "used_mbps": used,
            "capacity_mbps": cap,
            "remaining_mbps": cap - used,
            "within_capacity": used <= cap,
        }
    return view


def solve(
    existing: list[Subscription],
    items: list[dict],
) -> SolveResult:
    """尝试为一批订阅请求求可行分配。

    items: [{"building", "channel", "allowed_uplinks", "max_rewires"}, ...]
    每个 item 都带 max_rewires；所有 item 的该值必须一致（同一批量提交）。
    """
    # ---------- 1. 批量自身校验 ----------
    rewire_limits = {it["max_rewires"] for it in items}
    if len(rewire_limits) != 1:
        return SolveResult(False, "同一批请求中 max_rewires 必须一致")
    max_rewires = rewire_limits.pop()

    keys = [(it["building"], it["channel"]) for it in items]
    if len(set(keys)) != len(keys):
        return SolveResult(False, "批量请求中存在重复的 (楼栋, 频道) 订阅")

    # ---------- 2. 合并已有订阅，校验 12 笔上限 ----------
    existing_map: dict[tuple[str, str], Subscription] = {
        s.key(): s for s in existing
    }
    new_count = sum(1 for k in keys if k not in existing_map)
    total_after = len(existing) + new_count
    if total_after > MAX_TOTAL_SUBSCRIPTIONS:
        return SolveResult(
            False,
            f"开通后合计 {total_after} 笔订阅，超过上限 {MAX_TOTAL_SUBSCRIPTIONS} 笔",
        )

    # ---------- 3. 不动的已有订阅（未出现在本批中）先占带宽 ----------
    # 出现在本批中的已有订阅不属于固定集合：其上联由本批重新决策，
    # 频道在旧上联上的带宽可被释放、在新上联上按去重规则计一份。
    batch_keys = set(keys)
    fixed = [s for s in existing if s.key() not in batch_keys]
    base_used = {u: 0 for u in UPLINKS}
    base_carriers: dict[str, set[str]] = {u: set() for u in UPLINKS}
    for s in fixed:
        if s.channel not in base_carriers[s.uplink]:
            base_carriers[s.uplink].add(s.channel)
            base_used[s.uplink] += CHANNEL_BITRATES_MBPS[s.channel]
    for u in UPLINKS:
        if base_used[u] > UPLINK_CAPS_MBPS[u]:
            return SolveResult(
                False, f"保留不动的已有订阅已使上联 {u} 带宽超限"
            )

    # ---------- 4. DFS 枚举本批每笔的上联选择 ----------
    # 已有订阅的当前分配（用于判断是否改线）
    current_uplink = {s.key(): s.uplink for s in existing}

    best: dict | None = None  # {"assign": [...uplink per item], "rewires": n}

    def dfs(idx: int, used: dict[str, int], carriers: dict[str, set[str]],
            rewires: int, assign: list[str]) -> None:
        nonlocal best
        if rewires > max_rewires:
            return
        if idx == len(items):
            # 完整解：优先改线最少；同改线数时先找到的字典序更优
            # （items 已按 building,channel 排序，allowed_uplinks 顺序固定）
            if best is None or rewires < best["rewires"]:
                best = {"assign": assign.copy(), "rewires": rewires}
            return

        it = items[idx]
        key = (it["building"], it["channel"])
        old = current_uplink.get(key)
        for u in it["allowed_uplinks"]:
            add = 0 if it["channel"] in carriers[u] else CHANNEL_BITRATES_MBPS[it["channel"]]
            if used[u] + add > UPLINK_CAPS_MBPS[u]:
                continue  # 带宽超限
            new_rewires = rewires + (1 if old is not None and u != old else 0)
            if new_rewires > max_rewires:
                continue
            newly_carried = it["channel"] not in carriers[u]
            if newly_carried:
                carriers[u].add(it["channel"])
            used[u] += add
            assign.append(u)

            dfs(idx + 1, used, carriers, new_rewires, assign)

            assign.pop()
            used[u] -= add
            if newly_carried:
                carriers[u].discard(it["channel"])

    dfs(0, base_used.copy(), {u: set(base_carriers[u]) for u in UPLINKS}, 0, [])

    if best is None:
        return SolveResult(
            False,
            "在带宽上限、允许上联和最多改线数约束下不存在可行分配，保留原分配",
        )

    # ---------- 5. 组装完整结果 ----------
    result_subs: list[Subscription] = list(fixed)
    rewires_detail: list[tuple[str, str, str, str]] = []
    for it, u in zip(items, best["assign"]):
        key = (it["building"], it["channel"])
        old = current_uplink.get(key)
        result_subs.append(Subscription(it["building"], it["channel"], u))
        if old is not None and u != old:
            rewires_detail.append((it["building"], it["channel"], old, u))

    result_subs.sort(key=lambda s: (s.building, s.channel))
    rewires_detail.sort()
    return SolveResult(
        feasible=True,
        reason="ok",
        subscriptions=result_subs,
        rewires=rewires_detail,
        uplink_view=_uplink_view(result_subs),
    )
