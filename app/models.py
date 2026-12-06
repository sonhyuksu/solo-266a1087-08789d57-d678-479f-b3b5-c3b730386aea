"""Pydantic 请求/响应模型。"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, field_validator

# ---------- 基础常量 ----------
UPLINKS = ("U1", "U2")
CHANNELS = ("C1", "C2", "C3", "C4")
MAX_TOTAL_SUBSCRIPTIONS = 12

# 上联带宽上限（Mbps）
UPLINK_CAPS_MBPS: dict[str, int] = {"U1": 100, "U2": 80}
# 固定码率频道（Mbps）
CHANNEL_BITRATES_MBPS: dict[str, int] = {
    "C1": 20,
    "C2": 25,
    "C3": 45,
    "C4": 35,
}
BUILDINGS = [f"B{i}" for i in range(1, 13)]  # B1 .. B12


# ---------- 请求模型 ----------
class BatchItem(BaseModel):
    building: str = Field(..., description="楼栋编号，如 B1")
    channel: Literal["C1", "C2", "C3", "C4"]
    allowed_uplinks: list[Literal["U1", "U2"]] = Field(
        ..., description="本笔订阅允许使用的上联"
    )
    max_rewires: int = Field(
        ..., ge=0, description="整批最多允许改线的已有订阅数"
    )

    @field_validator("building")
    @classmethod
    def _check_building(cls, v: str) -> str:
        if v not in BUILDINGS:
            raise ValueError(f"未知楼栋 {v}，合法值: {', '.join(BUILDINGS)}")
        return v

    @field_validator("allowed_uplinks")
    @classmethod
    def _check_uplinks(cls, v: list[str]) -> list[str]:
        if not v:
            raise ValueError("allowed_uplinks 不能为空")
        # 去重并保持稳定顺序
        seen: list[str] = []
        for u in v:
            if u not in seen:
                seen.append(u)
        return seen


class ProvisionRequest(BaseModel):
    items: list[BatchItem] = Field(..., min_length=1)


class SendPacketRequest(BaseModel):
    channel: Literal["C1", "C2", "C3", "C4"]
    packet_no: int = Field(..., ge=0, description="编号包号（非负整数）")
