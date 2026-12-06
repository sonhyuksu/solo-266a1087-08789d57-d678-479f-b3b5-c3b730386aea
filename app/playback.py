"""楼栋播放器模拟入场：关键帧起播、最近 16 个实收包缓存、分批领包与断点恢复。

规则落地（对应需求）：

* 每栋楼、每个频道各自维护一个**最近 16 个实收包**的环形缓存
  （``CACHE_CAPACITY``），包按该 ``(楼栋, 频道)`` 的实际实收顺序编号
  （``seq`` 单调递增，被淘汰的包也占用序号，因此序号轴上能看出断点）。
* ``POST /playback/enter`` 让播放器选择本楼**已开通**的频道，并给出两个预算：
  ``max_backfill_packets``（最多补领多少个入场前的缓存包）与
  ``max_wait_packets``（最多等多少个后续实收包去碰新关键帧）。
* 起播关键帧二选一：
  1. 缓存中最新的、补领跨度不超过回补预算的关键帧（``cache_backfill``）；
  2. 缓存没有符合预算的关键帧时，在等待额度内等后续实收包中的新关键帧
     （``waited_keyframe``）；额度用完仍无关键帧则 ``entry_failed``。
* 领包统一走 ``POST /playback/sessions/{id}/fetch`` 分批拉取；回补段与直播段
  共用同一条 ``seq`` 实收顺序游标，同一 ``packet_no`` 在同一次入场中只交付一次。
* 若游标指向的包已被 16 包缓存淘汰，fetch 报告断点（缺失序号/包号），
  并从断点之后缓存内最早的关键帧恢复；缓存里暂时没有可用关键帧时，
  会话进入 ``awaiting_keyframe``，后续 fetch（或新试发关键帧后）自动恢复。
* 回补只读楼栋缓存，不触发任何上联发包；上联仍由 ``/forward/send``
  按原分配规则转发。
"""
from __future__ import annotations

import asyncio
import itertools
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any

#: 每栋楼每个频道为入场/追赶保留的最近实收包数
CACHE_CAPACITY = 16
#: 被淘汰包元数据的保留上限（仅用于断点报告，不是可回补的缓存包）
EVICTED_META_KEEP = 256

# 会话状态
SESSION_WAITING = "waiting"
SESSION_STARTED = "started"
SESSION_FAILED = "entry_failed"
SESSION_AWAIT_KF = "awaiting_keyframe"


@dataclass(frozen=True)
class PacketRecord:
    """一个楼栋在某频道上的一条实收记录。"""

    seq: int  # (楼栋,频道) 内单调递增的实收序号，从 1 开始，淘汰不回退
    packet_no: int  # 试发时的编号包号
    is_keyframe: bool
    via_uplink: str | None = None
    received_at: float = field(default_factory=time.monotonic)

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "packet_no": self.packet_no,
            "is_keyframe": self.is_keyframe,
            "via_uplink": self.via_uplink,
            "received_at": self.received_at,
        }


class ReceiptRing:
    """单个 ``(楼栋, 频道)`` 的最近 16 个实收包缓存。

    底层用 list 手工维护前缀淘汰，以便在淘汰发生时留下被淘汰包的元数据，
    供断点报告使用。
    """

    def __init__(self, capacity: int = CACHE_CAPACITY) -> None:
        self.capacity = capacity
        self._records: list[PacketRecord] = []
        self._next_seq = 1
        #: 最近被淘汰包的元数据（仅用于报告断点，最多留 EVICTED_META_KEEP 条）
        self.evicted: deque[PacketRecord] = deque(maxlen=EVICTED_META_KEEP)

    @property
    def records(self) -> list[PacketRecord]:
        return list(self._records)

    @property
    def oldest_seq(self) -> int:
        return self._records[0].seq if self._records else 0

    @property
    def latest_seq(self) -> int:
        return self._records[-1].seq if self._records else 0

    def __len__(self) -> int:
        return len(self._records)

    def append(
        self,
        packet_no: int,
        is_keyframe: bool,
        via_uplink: str | None = None,
    ) -> PacketRecord:
        rec = PacketRecord(
            seq=self._next_seq,
            packet_no=packet_no,
            is_keyframe=is_keyframe,
            via_uplink=via_uplink,
        )
        self._next_seq += 1
        self._records.append(rec)
        if len(self._records) > self.capacity:
            self.evicted.append(self._records.pop(0))
        return rec

    def get(self, seq: int) -> PacketRecord | None:
        """按实收序号取仍在缓存中的记录；不存在（已淘汰或未到达）返回 None。"""
        if not self._records:
            return None
        oldest = self._records[0].seq
        if seq < oldest or seq > self._records[-1].seq:
            return None
        return self._records[seq - oldest]

    def slice_from(self, seq: int) -> list[PacketRecord]:
        """返回序号 >= seq 的缓存记录（按实收顺序，连续）。"""
        if not self._records or seq > self._records[-1].seq:
            return []
        start_idx = max(0, seq - self._records[0].seq)
        return self._records[start_idx:]

    def first_keyframe(self) -> PacketRecord | None:
        """缓存中最早的关键帧（断点恢复时取它，最早接上）。"""
        for rec in self._records:
            if rec.is_keyframe:
                return rec
        return None

    def newest_keyframe(self) -> PacketRecord | None:
        """缓存中最新的关键帧（回补起播时取它，回补跨度最小）。"""
        for rec in reversed(self._records):
            if rec.is_keyframe:
                return rec
        return None

    def evicted_in(self, lo: int, hi: int) -> list[PacketRecord]:
        """返回序号落在 [lo, hi] 内、仍保留元数据的被淘汰包。"""
        return [r for r in self.evicted if lo <= r.seq <= hi]

    def keyframe_seqs(self) -> list[int]:
        return [r.seq for r in self._records if r.is_keyframe]


@dataclass
class EntrySession:
    """一次楼栋入场会话及其分批领包游标。"""

    id: str
    building: str
    channel: str
    max_wait_packets: int
    max_backfill_packets: int
    created_at: float = field(default_factory=time.monotonic)

    status: str = SESSION_WAITING
    # 入场时刻缓存最新序号：seq <= entry_edge_seq 属于“入场前”，否则属于直播
    entry_edge_seq: int = 0
    # 起播关键帧
    start_source: str | None = None  # cache_backfill | waited_keyframe
    start_seq: int | None = None
    start_packet_no: int | None = None
    # 下一个待交付的实收序号
    cursor_seq: int = 0
    # 同一次入场已交付过的包号（去重）
    delivered_packet_nos: set[int] = field(default_factory=set)
    delivered_order: list[int] = field(default_factory=list)
    delivered_count: int = 0
    wait_observed: int = 0
    fail_reason: str | None = None
    fail_stage: str | None = None
    # 事件流水：起播、断点、恢复等
    events: list[dict[str, Any]] = field(default_factory=list)
    batch_summaries: list[dict[str, Any]] = field(default_factory=list)

    def public(self, *, detail: bool = False) -> dict[str, Any]:
        data: dict[str, Any] = {
            "session_id": self.id,
            "building": self.building,
            "channel": self.channel,
            "status": self.status,
            "budgets": {
                "max_wait_packets": self.max_wait_packets,
                "max_backfill_packets": self.max_backfill_packets,
            },
            "entry_edge_seq": self.entry_edge_seq,
            "start_source": self.start_source,
            "start_keyframe": (
                {"seq": self.start_seq, "packet_no": self.start_packet_no}
                if self.start_seq is not None
                else None
            ),
            "cursor_seq": self.cursor_seq,
            "delivered_count": self.delivered_count,
            "wait_packets_observed": self.wait_observed or None,
            "fail_reason": self.fail_reason,
            "fail_stage": self.fail_stage,
        }
        if detail:
            data["delivered_packet_nos"] = list(self.delivered_order)
            data["events"] = list(self.events)
            data["batches"] = list(self.batch_summaries)
        return data


class PlaybackManager:
    """管理所有 ``(楼栋, 频道)`` 实收缓存与入场会话。

    所有状态变更都由 API 层在 ``AppState.lock`` 内调用本类同步方法完成；
    只有“等待新关键帧”这一步在锁外 await 队列，队列在锁内注册，
    因此试发包与等待者之间不会丢通知。
    """

    def __init__(self) -> None:
        self.rings: dict[tuple[str, str], ReceiptRing] = {}
        self.sessions: dict[str, EntrySession] = {}
        # key -> 正在等待新包的入场队列
        self._waiters: dict[tuple[str, str], set[asyncio.Queue[PacketRecord]]] = {}
        self._id_counter = itertools.count(1)

    # ---------- 缓存 ----------
    def ring(self, building: str, channel: str) -> ReceiptRing:
        key = (building, channel)
        ring = self.rings.get(key)
        if ring is None:
            ring = ReceiptRing()
            self.rings[key] = ring
        return ring

    def latest_seq(self, key: tuple[str, str]) -> int:
        ring = self.rings.get(key)
        return ring.latest_seq if ring else 0

    def record_receipt(
        self,
        building: str,
        channel: str,
        packet_no: int,
        is_keyframe: bool,
        via_uplink: str | None,
    ) -> PacketRecord:
        """记录一次楼栋实收（由转发路由在同一把状态锁内调用），并唤醒等待者。"""
        key = (building, channel)
        rec = self.ring(building, channel).append(packet_no, is_keyframe, via_uplink)
        for queue in list(self._waiters.get(key, ())):
            queue.put_nowait(rec)
        return rec

    def cache_view(self, building: str, channel: str) -> dict[str, Any]:
        ring = self.ring(building, channel)
        return {
            "building": building,
            "channel": channel,
            "cache_capacity": CACHE_CAPACITY,
            "cached_count": len(ring),
            "oldest_seq": ring.oldest_seq,
            "latest_seq": ring.latest_seq,
            "keyframe_seqs": ring.keyframe_seqs(),
            "packets": [r.to_dict() for r in ring.records],
            "recent_evicted": [r.to_dict() for r in list(ring.evicted)[-16:]],
        }

    # ---------- 等待者队列 ----------
    def register_waiter(
        self, key: tuple[str, str], queue: asyncio.Queue[PacketRecord]
    ) -> None:
        self._waiters.setdefault(key, set()).add(queue)

    def unregister_waiter(
        self, key: tuple[str, str], queue: asyncio.Queue[PacketRecord]
    ) -> None:
        waiters = self._waiters.get(key)
        if waiters is not None:
            waiters.discard(queue)
            if not waiters:
                self._waiters.pop(key, None)

    async def wait_for_keyframe(
        self,
        queue: asyncio.Queue[PacketRecord],
        edge_seq: int,
        max_wait: int,
    ) -> tuple[PacketRecord | None, int]:
        """在等待额度内依次接收后续实收包，遇到关键帧即返回。

        返回 ``(关键帧记录或 None, 实际计数的后续包数)``。
        """
        observed = 0
        while observed < max_wait:
            rec = await queue.get()
            # 注册与入场快照之间可能有极短窗口，只统计入场边沿之后的包
            if rec.seq <= edge_seq:
                continue
            observed += 1
            if rec.is_keyframe:
                return rec, observed
        return None, observed

    # ---------- 入场决策 ----------
    def create_session(
        self,
        building: str,
        channel: str,
        max_wait_packets: int,
        max_backfill_packets: int,
    ) -> EntrySession:
        sid = f"ES-{next(self._id_counter):04d}"
        session = EntrySession(
            id=sid,
            building=building,
            channel=channel,
            max_wait_packets=max_wait_packets,
            max_backfill_packets=max_backfill_packets,
        )
        self.sessions[sid] = session
        return session

    def pick_cached_start(
        self, key: tuple[str, str], max_backfill: int
    ) -> tuple[PacketRecord, int] | None:
        """选择可从缓存补起的关键帧。

        取缓存中**最新**的关键帧：它到入场边沿的补领跨度最小；
        若它的跨度都超过回补预算，更老的关键帧跨度只会更大，故无解。

        跨度按 ``[关键帧 seq, 入场最新 seq]`` 内的实收包数（含关键帧本身）计。
        """
        ring = self.rings.get(key)
        if ring is None or len(ring) == 0:
            return None
        edge = ring.latest_seq
        kf = ring.newest_keyframe()
        if kf is None:
            return None
        span = edge - kf.seq + 1
        if span <= max_backfill:
            return kf, span
        return None

    def mark_started(
        self,
        session: EntrySession,
        rec: PacketRecord,
        *,
        source: str,
        edge_seq: int,
        wait_observed: int = 0,
        backfill_span: int | None = None,
    ) -> None:
        session.status = SESSION_STARTED
        session.entry_edge_seq = edge_seq
        session.start_source = source
        session.start_seq = rec.seq
        session.start_packet_no = rec.packet_no
        session.cursor_seq = rec.seq
        session.wait_observed = wait_observed
        session.fail_reason = None
        session.events.append(
            {
                "type": "start",
                "source": source,
                "keyframe": rec.to_dict(),
                "entry_edge_seq": edge_seq,
                "backfill_span": backfill_span,
                "wait_packets_observed": wait_observed or None,
                "at": time.monotonic(),
            }
        )

    def mark_failed(
        self,
        session: EntrySession,
        reason: str,
        stage: str,
        *,
        observed: int = 0,
        edge_seq: int = 0,
        detail: str = "",
    ) -> None:
        session.status = SESSION_FAILED
        session.fail_reason = reason
        session.fail_stage = stage
        session.entry_edge_seq = edge_seq
        session.wait_observed = observed
        session.events.append(
            {
                "type": "entry_failed",
                "reason": reason,
                "stage": stage,
                "wait_packets_observed": observed,
                "detail": detail,
                "at": time.monotonic(),
            }
        )

    def enter_response(
        self,
        session: EntrySession,
        *,
        cache_candidates: list[dict[str, Any]] | None = None,
        backfill_span: int | None = None,
        failure_detail: str = "",
    ) -> dict[str, Any]:
        if session.status == SESSION_STARTED:
            return {
                "status": "started",
                "session": session.public(detail=True),
                "session_id": session.id,
                "building": session.building,
                "channel": session.channel,
                "start_source": session.start_source,
                "start_keyframe": {
                    "seq": session.start_seq,
                    "packet_no": session.start_packet_no,
                    "is_keyframe": True,
                },
                "entry_edge_seq": session.entry_edge_seq,
                "backfill_span": backfill_span,
                "wait_packets_observed": session.wait_observed or None,
                "fetch": {
                    "method": "POST",
                    "path": f"/playback/sessions/{session.id}/fetch",
                    "body": {"max_packets": 8},
                },
                "cache_keyframe_seqs": (
                    self.rings[(session.building, session.channel)].keyframe_seqs()
                    if (session.building, session.channel) in self.rings
                    else []
                ),
                "cache_candidates": cache_candidates or [],
            }
        return {
            "status": "entry_failed",
            "session_id": session.id,
            "building": session.building,
            "channel": session.channel,
            "reason": session.fail_reason,
            "stage": session.fail_stage,
            "detail": failure_detail,
            "budgets": {
                "max_wait_packets": session.max_wait_packets,
                "max_backfill_packets": session.max_backfill_packets,
            },
            "wait_packets_observed": session.wait_observed,
            "cache_keyframe_seqs": (
                self.rings[(session.building, session.channel)].keyframe_seqs()
                if (session.building, session.channel) in self.rings
                else []
            ),
            "session": session.public(detail=True),
        }

    # ---------- 分批领包 / 断点恢复 ----------
    def get_session(self, session_id: str) -> EntrySession | None:
        return self.sessions.get(session_id)

    def list_sessions(self) -> list[dict[str, Any]]:
        return [s.public() for s in sorted(self.sessions.values(), key=lambda s: s.id)]

    def fetch_batch(self, session_id: str, limit: int) -> dict[str, Any]:
        """按会话游标分批交付；处理淘汰断点与关键帧恢复。

        必须在 ``AppState.lock`` 内调用（与试发淘汰互斥）。
        """
        session = self.sessions.get(session_id)
        if session is None:
            raise KeyError(session_id)
        if session.status == SESSION_FAILED:
            raise RuntimeError("session_entry_failed")
        if session.status == SESSION_WAITING:
            raise RuntimeError("session_entry_in_progress")

        key = (session.building, session.channel)
        ring = self.ring(session.building, session.channel)
        cursor = session.cursor_seq

        breakpoint_info: dict[str, Any] | None = None
        resync_info: dict[str, Any] | None = None
        batch: list[dict[str, Any]] = []

        at_cursor = ring.get(cursor)

        if at_cursor is None and cursor > ring.latest_seq:
            # 游标已越过缓存最新包：当前没有新包可领（追上直播边沿）
            pass
        elif at_cursor is None:
            # 游标指向的包已被 16 包缓存淘汰 -> 断点
            missing = ring.evicted_in(cursor, ring.oldest_seq - 1)
            breakpoint_info = {
                "type": "packets_evicted",
                "detected_at_cursor_seq": cursor,
                "oldest_cached_seq": ring.oldest_seq,
                "missing_seq_range": [cursor, ring.oldest_seq - 1],
                "missing_count": ring.oldest_seq - cursor,
                "missing_packets": [r.to_dict() for r in missing],
                "cache_capacity": CACHE_CAPACITY,
                "note": "待领包已超出最近 16 个实收包缓存，无法补领",
            }
            kf = ring.first_keyframe()
            if kf is None:
                # 断点之后的缓存里还没有关键帧：挂起，等后续试发关键帧
                session.status = SESSION_AWAIT_KF
                session.events.append(
                    {
                        "type": "breakpoint_wait_keyframe",
                        "breakpoint": breakpoint_info,
                        "at": time.monotonic(),
                    }
                )
                return self._fetch_result(
                    session,
                    batch,
                    breakpoint_info,
                    None,
                    http_status=200,
                    state_status=SESSION_AWAIT_KF,
                    message="断点后缓存中暂无关键帧，等待新的关键帧后恢复",
                )

            # 从断点之后缓存内最早的关键帧恢复（它之后的包连续可交）
            resync_info = {
                "type": "keyframe_resync",
                "from_cursor_seq": cursor,
                "recovery_keyframe": kf.to_dict(),
            }
            session.cursor_seq = kf.seq
            session.status = SESSION_STARTED
            session.events.append(
                {
                    "type": "breakpoint_resync",
                    "breakpoint": breakpoint_info,
                    "resync": resync_info,
                    "at": time.monotonic(),
                }
            )
        # else: 游标包仍在缓存，正常顺序交付

        # 沿统一实收顺序交付至多 limit 个**未在本入场交付过**的包
        order = session.delivered_count
        for rec in ring.slice_from(session.cursor_seq):
            if len(batch) >= limit:
                break
            if rec.packet_no in session.delivered_packet_nos:
                # 同一包号（重复试发）在同一次入场中只交付一次，游标照常前进
                session.cursor_seq = rec.seq + 1
                continue
            session.delivered_packet_nos.add(rec.packet_no)
            session.delivered_order.append(rec.packet_no)
            session.delivered_count += 1
            order += 1
            item = rec.to_dict()
            item["order_in_entry"] = order
            item["phase"] = (
                "backfill" if rec.seq <= session.entry_edge_seq else "live"
            )
            batch.append(item)
            session.cursor_seq = rec.seq + 1

        caught_up = session.cursor_seq > ring.latest_seq
        session.batch_summaries.append(
            {
                "requested_max_packets": limit,
                "delivered": len(batch),
                "cursor_seq": session.cursor_seq,
                "latest_seq": ring.latest_seq,
                "breakpoint": breakpoint_info is not None,
                "resynced": resync_info is not None,
                "at": time.monotonic(),
            }
        )
        return self._fetch_result(
            session,
            batch,
            breakpoint_info,
            resync_info,
            http_status=200,
            state_status=SESSION_STARTED,
            caught_up=caught_up,
        )

    def _fetch_result(
        self,
        session: EntrySession,
        batch: list[dict[str, Any]],
        breakpoint_info: dict[str, Any] | None,
        resync_info: dict[str, Any] | None,
        *,
        http_status: int,
        state_status: str,
        caught_up: bool = False,
        message: str | None = None,
    ) -> dict[str, Any]:
        ring = self.rings[(session.building, session.channel)]
        return {
            "status": state_status,
            "message": message,
            "session_id": session.id,
            "building": session.building,
            "channel": session.channel,
            "batch_size": len(batch),
            "batch": batch,
            "breakpoint": breakpoint_info,
            "resync": resync_info,
            "cursor_seq": session.cursor_seq,
            "latest_seq": ring.latest_seq,
            "cached_count": len(ring),
            "caught_up": caught_up,
            "delivered_total": session.delivered_count,
            "delivered_packet_nos": list(session.delivered_order),
            "http_status": http_status,
        }

    def reset(self) -> None:
        """清空全部缓存、会话与等待者（/forward/reset 联动调用）。"""
        self.rings.clear()
        self.sessions.clear()
        self._waiters.clear()
        self._id_counter = itertools.count(1)


# 模块级单例不再使用：管理器挂在 AppState 上，测试可整体替换 AppState。
