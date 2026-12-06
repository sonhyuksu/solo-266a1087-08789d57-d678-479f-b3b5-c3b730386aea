"""校园直播组播开通服务 —— FastAPI 入口。"""
from __future__ import annotations

from fastapi import FastAPI

from app.models import (
    CHANNEL_BITRATES_MBPS,
    MAX_TOTAL_SUBSCRIPTIONS,
    ProvisionRequest,
    SendPacketRequest,
    UPLINK_CAPS_MBPS,
)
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
    """模拟转发器按当前唯一一套已生效分配发送一个编号包。"""
    async with state.lock:
        entry = state.forwarder.send(
            req.channel, req.packet_no, state.subscriptions
        )
        return {
            "status": "sent",
            "channel": entry["channel"],
            "packet_no": entry["packet_no"],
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
    """清空模拟转发器日志（不影响已生效订阅分配）。"""
    async with state.lock:
        state.forwarder.reset()
        return {"status": "reset"}
