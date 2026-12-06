"""内存状态、种子数据与本地模拟转发器。"""
from __future__ import annotations

import asyncio

from app.models import UPLINKS
from app.playback import PlaybackManager
from app.solver import Subscription, _uplink_view


# ---------- 种子数据：6 笔已生效订阅 ----------
# U1 承载 C1,C2 = 20+25 = 45 Mbps（上限 100）；
# U2 承载 C3,C4 = 45+35 = 80 Mbps（上限 80，恰好打满）
SEED_SUBSCRIPTIONS = [
    Subscription("B1", "C1", "U1"),
    Subscription("B2", "C1", "U1"),
    Subscription("B3", "C2", "U1"),
    Subscription("B4", "C3", "U2"),
    Subscription("B5", "C3", "U2"),
    Subscription("B6", "C4", "U2"),
]


class Forwarder:
    """本地模拟转发器：按当前唯一一份已生效分配转发编号包。

    同一频道经同一上联只发一份；只有订阅该频道的楼栋各收一份。
    转发记录保存在内存日志中，可查询、可清空。
    """

    def __init__(self) -> None:
        # log: [{channel, packet_no, uplink_copies, delivered: {building: uplink}}]
        self.log: list[dict] = []
        # 每个楼栋累计收到的包号（按收到顺序）
        self.building_packets: dict[str, list[dict]] = {}

    def send(
        self,
        channel: str,
        packet_no: int,
        subscriptions: list[Subscription],
        is_keyframe: bool = False,
    ) -> dict:
        # is_keyframe 仅标记关键帧，不改变转发/去重规则
        subs = [s for s in subscriptions if s.channel == channel]
        # 每路上联实际发出的份数：该上联承载此频道即 1 份，否则 0
        uplink_copies = {u: 0 for u in UPLINKS}
        delivered: dict[str, str] = {}
        for s in sorted(subs, key=lambda x: (x.uplink, x.building)):
            uplink_copies[s.uplink] = 1
            delivered[s.building] = s.uplink
            self.building_packets.setdefault(s.building, []).append(
                {"channel": channel, "packet_no": packet_no, "via_uplink": s.uplink}
            )
        entry = {
            "channel": channel,
            "packet_no": packet_no,
            "is_keyframe": is_keyframe,
            "uplink_copies": uplink_copies,
            "delivered": delivered,
        }
        self.log.append(entry)
        return entry

    def reset(self) -> None:
        self.log.clear()
        self.building_packets.clear()


class AppState:
    def __init__(self) -> None:
        self._subscriptions: list[Subscription] = [
            Subscription(s.building, s.channel, s.uplink) for s in SEED_SUBSCRIPTIONS
        ]
        self.forwarder = Forwarder()
        # 楼栋按频道的最近 16 个实收包缓存 + 入场会话（模拟入场/追赶/断点恢复）
        self.playback = PlaybackManager()
        # 串行化写操作（开通/转发/清空/入场决策与领包），保证只有一套已生效分配被使用
        self.lock = asyncio.Lock()

    @property
    def subscriptions(self) -> list[Subscription]:
        return [Subscription(s.building, s.channel, s.uplink) for s in self._subscriptions]

    def snapshot(self) -> dict:
        return {
            "subscriptions": [
                {"building": s.building, "channel": s.channel, "uplink": s.uplink}
                for s in sorted(self._subscriptions, key=lambda x: (x.building, x.channel))
            ],
            "total": len(self._subscriptions),
            "uplinks": _uplink_view(self._subscriptions),
        }

    def apply(self, subscriptions: list[Subscription]) -> None:
        self._subscriptions = [
            Subscription(s.building, s.channel, s.uplink) for s in subscriptions
        ]


state = AppState()
