"""Pydantic 请求/响应模型。"""
from __future__ import annotations

from typing import Literal

from pydantic import AliasChoices, BaseModel, Field, field_validator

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


def validate_building(v: str) -> str:
    """楼栋编号校验（开通批量与入场接口共用）。"""
    if v not in BUILDINGS:
        raise ValueError(f"未知楼栋 {v}，合法值: {', '.join(BUILDINGS)}")
    return v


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
        return validate_building(v)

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
    is_keyframe: bool = Field(
        default=False,
        validation_alias=AliasChoices("is_keyframe", "keyframe"),
        description="试发时标记该包是否为关键帧（也接受 keyframe 字段名）",
    )


class EnterPlaybackRequest(BaseModel):
    """楼栋播放器中途入场请求：选择本楼已开通频道并给出两类等待/补领预算。"""

    building: str = Field(..., description="入场楼栋编号，如 B1")
    channel: Literal["C1", "C2", "C3", "C4"] = Field(
        ..., description="本楼已开通的频道"
    )
    max_wait_packets: int = Field(
        ...,
        ge=0,
        description="最多愿意等待多少个入场后的后续实收包（等新关键帧的额度）",
    )
    max_backfill_packets: int = Field(
        ...,
        ge=0,
        description="最多愿意从楼栋缓存补领多少个入场前的包（含起播关键帧）",
    )

    @field_validator("building")
    @classmethod
    def _check_building(cls, v: str) -> str:
        return validate_building(v)


class FetchPacketsRequest(BaseModel):
    """播放器分批领包：单批最多领取的包数。"""

    max_packets: int = Field(
        default=8, ge=1, le=64, description="本批最多交付的包数（1..64）"
    )
