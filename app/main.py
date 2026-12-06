"""校园直播组播开通服务 —— FastAPI 入口。"""
from __future__ import annotations

import asyncio

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from app.models import (
    CHANNEL_BITRATES_MBPS,
    MAX_TOTAL_SUBSCRIPTIONS,
    EnterPlaybackRequest,
    FetchPacketsRequest,
    ProvisionRequest,
    SendPacketRequest,
    UPLINK_CAPS_MBPS,
    validate_building,
)
from app.playback import CACHE_CAPACITY
from app.solver import solve
from app.state import state

app = FastAPI(
    title="校园直播组播开通服务",
    version="1.0.0",
    description=(
        "两路带上限上联 + 固定码率频道的组播开通/改线与本地模拟转发。"
        "同频道同上联只传一份、只计一份带宽；整批开通或整批保留。"
    ),
)


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


@app.get("/topology")
def topology() -> dict:
    """返回上联容量、频道码率与当前已生效分配、两路余量。"""
    snap = state.snapshot()
    return {
        "uplink_capacity_mbps": UPLINK_CAPS_MBPS,
        "channel_bitrate_mbps": CHANNEL_BITRATES_MBPS,
        "max_total_subscriptions": MAX_TOTAL_SUBSCRIPTIONS,
        "current": snap,
    }


@app.get("/subscriptions")
def get_subscriptions() -> dict:
    return state.snapshot()


@app.post("/subscriptions/provision")
async def provision(req: ProvisionRequest) -> dict:
    """网管批量提交楼栋频道订阅，求可行分配并整批开通；无解则保留原分配。"""
    async with state.lock:
        # 按 (楼栋, 频道) 排序，保证同一输入下输出确定
        items = sorted(
            (it.model_dump() for it in req.items),
            key=lambda d: (d["building"], d["channel"]),
        )
        before = state.snapshot()
        result = solve(state.subscriptions, items)

        if not result.feasible:
            return {
                "status": "no_solution",
                "reason": result.reason,
                "batch_size": len(items),
                "max_rewires": items[0]["max_rewires"],
                "rewires": [],
                "preserved_assignment": before,
            }

        rewired = result.rewires or []
        state.apply(result.subscriptions)  # type: ignore[arg-type]
        after = state.snapshot()
        return {
            "status": "activated",
            "reason": result.reason,
            "batch_size": len(items),
            "max_rewires": items[0]["max_rewires"],
            "rewire_count": len(rewired),
            "rewires": [
                {
                    "building": b,
                    "channel": c,
                    "from_uplink": old,
                    "to_uplink": new,
                }
                for b, c, old, new in rewired
            ],
            "after": after,
        }


@app.post("/forward/send")
async def send_packet(req: SendPacketRequest) -> dict:
    """模拟转发器按当前唯一一套已生效分配发送一个编号包。

    ``is_keyframe=true``（或 ``"keyframe": true``）标记该包为关键帧。
    转发规则与去重不变；转发后把每个楼栋的实收包（含关键帧标记）
    写入该 ``(楼栋, 频道)`` 的最近 16 包入场缓存，并唤醒等待新关键帧的入场。
    """
    async with state.lock:
        entry = state.forwarder.send(
            req.channel, req.packet_no, state.subscriptions, req.is_keyframe
        )
        # 实收缓存只记录“确实送到该楼栋”的包：entry["delivered"] 即楼栋 -> 上联
        for building, via_uplink in sorted(entry["delivered"].items()):
            state.playback.record_receipt(
                building=building,
                channel=req.channel,
                packet_no=req.packet_no,
                is_keyframe=req.is_keyframe,
                via_uplink=via_uplink,
            )
        return {
            "status": "sent",
            "channel": entry["channel"],
            "packet_no": entry["packet_no"],
            "is_keyframe": entry["is_keyframe"],
            # 两路各发的份数（同频道同上联只发一份）
            "uplink_copies": entry["uplink_copies"],
            # 楼栋实收：楼栋 -> 经由上联，仅订阅该频道的楼栋各一份
            "delivered": entry["delivered"],
            "delivered_buildings": sorted(entry["delivered"].keys()),
            "delivered_count": len(entry["delivered"]),
        }


@app.get("/forward/log")
def forward_log() -> dict:
    """查询模拟转发器的累计发送记录与各楼栋实收包号。"""
    return {
        "send_log": state.forwarder.log,
        "building_packets": {
            b: pkts for b, pkts in sorted(state.forwarder.building_packets.items())
        },
    }


@app.post("/forward/reset")
async def reset_forward_log() -> dict:
    """清空模拟转发器日志与楼栋实收记录，并联动清空入场缓存/会话。

    不影响已生效订阅分配。
    """
    async with state.lock:
        state.forwarder.reset()
        state.playback.reset()
        return {"status": "reset"}


# ===================== 模拟入场：关键帧起播 / 分批领包 / 断点恢复 =====================


@app.get("/playback")
def playback_overview() -> dict:
    """入场子系统概览：缓存容量、各 (楼栋,频道) 缓存与入场会话清单。"""
    return {
        "cache_capacity_per_building_channel": CACHE_CAPACITY,
        "rings": [
            {
                "building": b,
                "channel": c,
                "cached_count": len(ring),
                "oldest_seq": ring.oldest_seq,
                "latest_seq": ring.latest_seq,
                "keyframe_seqs": ring.keyframe_seqs(),
            }
            for (b, c), ring in sorted(state.playback.rings.items())
        ],
        "sessions": state.playback.list_sessions(),
    }


@app.get("/playback/cache/{building}/{channel}")
def playback_cache(building: str, channel: str) -> dict:
    """查看某栋楼某频道最近 16 个实收包（入场/补领的唯一数据来源）。"""
    try:
        validate_building(building)
    except ValueError as exc:
        return JSONResponse(status_code=422, content={"detail": str(exc)})
    if channel not in CHANNEL_BITRATES_MBPS:
        return JSONResponse(
            status_code=422,
            content={"detail": f"未知频道 {channel}，合法值: C1, C2, C3, C4"},
        )
    return state.playback.cache_view(building, channel)


@app.post("/playback/enter")
async def enter_playback(req: EnterPlaybackRequest) -> dict:
    """楼栋播放器中途入场：按预算决定从缓存关键帧补起还是等待新关键帧。

    * 本楼未开通该频道 -> 400 ``not_subscribed``；
    * 缓存中有满足 ``max_backfill_packets`` 的关键帧 -> 立即 ``started``
      （``start_source=cache_backfill``）；
    * 否则在 ``max_wait_packets`` 个后续实收包内等待关键帧，
      试发请求会并发推进本接口；等到 -> ``started``
      （``start_source=waited_keyframe``）；额度用尽 -> 200 ``entry_failed``。
    """
    manager = state.playback
    key = (req.building, req.channel)
    # 等待队列必须在状态锁内注册：与试发写缓存/唤醒互斥，保证不丢通知
    queue: asyncio.Queue = asyncio.Queue()

    async with state.lock:
        subscribed = any(
            s.building == req.building and s.channel == req.channel
            for s in state.subscriptions
        )
        if not subscribed:
            return JSONResponse(
                status_code=400,
                content={
                    "status": "rejected",
                    "reason": "not_subscribed",
                    "message": f"楼栋 {req.building} 尚未开通频道 {req.channel}，"
                    "播放器只能选择本楼已开通的频道",
                    "building": req.building,
                    "channel": req.channel,
                },
            )

        session = manager.create_session(
            req.building,
            req.channel,
            req.max_wait_packets,
            req.max_backfill_packets,
        )
        manager.register_waiter(key, queue)
        edge_seq = manager.latest_seq(key)

        cached = manager.pick_cached_start(key, req.max_backfill_packets)
        cache_candidates = [
            r.to_dict()
            for r in (manager.rings[key].records if key in manager.rings else [])
            if r.is_keyframe
        ]
        if cached is not None:
            kf, span = cached
            manager.unregister_waiter(key, queue)
            manager.mark_started(
                session,
                kf,
                source="cache_backfill",
                edge_seq=edge_seq,
                backfill_span=span,
            )
            return manager.enter_response(
                session, cache_candidates=cache_candidates, backfill_span=span
            )

        # 缓存没有符合回补预算的关键帧
        if req.max_wait_packets == 0:
            manager.unregister_waiter(key, queue)
            manager.mark_failed(
                session,
                reason="no_startable_keyframe",
                stage="cache",
                edge_seq=edge_seq,
                detail=(
                    "缓存中没有关键帧，或最新关键帧的补领跨度超过 "
                    f"max_backfill_packets={req.max_backfill_packets}；"
                    "且 max_wait_packets=0 不等待新关键帧"
                ),
            )
            return manager.enter_response(
                session,
                cache_candidates=cache_candidates,
                failure_detail="无符合预算的缓存关键帧且等待额度为 0",
            )

    # 锁外等待：期间 /forward/send 可正常获取锁、写缓存并向队列投递新包
    try:
        kf, observed = await manager.wait_for_keyframe(
            queue, edge_seq, req.max_wait_packets
        )
    finally:
        manager.unregister_waiter(key, queue)

    async with state.lock:
        if kf is not None:
            manager.mark_started(
                session,
                kf,
                source="waited_keyframe",
                edge_seq=edge_seq,
                wait_observed=observed,
            )
            return manager.enter_response(
                session,
                cache_candidates=cache_candidates,
                backfill_span=1,
            )
        manager.mark_failed(
            session,
            reason="wait_budget_exhausted",
            stage="wait",
            observed=observed,
            edge_seq=edge_seq,
            detail=(
                f"已等待 {observed} 个后续实收包（额度 "
                f"max_wait_packets={req.max_wait_packets}），仍未出现关键帧"
            ),
        )
        return manager.enter_response(
            session,
            cache_candidates=cache_candidates,
            failure_detail="等待额度用完仍无关键帧，入场失败",
        )


@app.post("/playback/sessions/{session_id}/fetch")
async def fetch_playback_batch(
    session_id: str, req: FetchPacketsRequest
) -> dict:
    """播放器分批领包：按同一条实收顺序游标交付回补+直播包。

    若待领包已被 16 包缓存淘汰，响应带 ``breakpoint`` 并自动跳到
    断点后缓存内最早的关键帧 ``resync``；无可用关键帧时返回
    ``status=awaiting_keyframe``，可再次调用本接口恢复。
    """
    async with state.lock:
        try:
            result = state.playback.fetch_batch(session_id, req.max_packets)
        except KeyError:
            return JSONResponse(
                status_code=404,
                content={"status": "not_found", "reason": "unknown_session",
                         "session_id": session_id},
            )
        except RuntimeError:
            session = state.playback.get_session(session_id)
            if session is not None and session.status == "waiting":
                return JSONResponse(
                    status_code=409,
                    content={
                        "status": "session_in_progress",
                        "session_id": session_id,
                        "session_status": "waiting",
                        "reason": "入场仍在等待关键帧，起播后再分批领包",
                    },
                )
            return JSONResponse(
                status_code=409,
                content={
                    "status": "session_not_fetchable",
                    "session_id": session_id,
                    "session_status": session.status if session else None,
                    "reason": "entry_failed 会话不能领包，请重新入场",
                },
            )
        http_status = result.pop("http_status", 200)
        return JSONResponse(status_code=http_status, content=result)


@app.get("/playback/sessions")
def list_playback_sessions() -> dict:
    """列出全部入场会话及其游标/交付计数。"""
    return {"sessions": state.playback.list_sessions()}


@app.get("/playback/sessions/{session_id}")
def get_playback_session(session_id: str) -> dict:
    """查询单个入场会话详情（含已交付包号顺序与断点/恢复事件流水）。"""
    session = state.playback.get_session(session_id)
    if session is None:
        return JSONResponse(
            status_code=404,
            content={"status": "not_found", "reason": "unknown_session",
                     "session_id": session_id},
        )
    return session.public(detail=True)


@app.post("/playback/reset")
async def reset_playback() -> dict:
    """只清空入场缓存与会话（不影响转发日志和订阅分配）。"""
    async with state.lock:
        state.playback.reset()
        return {"status": "reset", "cache_capacity": CACHE_CAPACITY}
