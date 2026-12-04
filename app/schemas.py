"""请求/响应模型，整数毫秒字段全部做范围校验。"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

# 系统支持的音箱路数上限
MAX_CHANNELS = 8
# 防御性上限：延时与测量值本身使用的整数范围
MS_LIMIT = 1_000_000


class ChannelUpsert(BaseModel):
    channel_id: str = Field(min_length=1, max_length=64, examples=["A"])
    delay_cap_ms: int = Field(ge=0, le=MS_LIMIT, examples=[120])


class AreaUpsert(BaseModel):
    area_id: str = Field(min_length=1, max_length=64, examples=["zone-1"])
    front_channel: str = Field(min_length=1, max_length=64, examples=["A"])
    rear_channel: str = Field(min_length=1, max_length=64, examples=["B"])
    diff_low_ms: int = Field(ge=-MS_LIMIT, le=MS_LIMIT, examples=[-5])
    diff_high_ms: int = Field(ge=-MS_LIMIT, le=MS_LIMIT, examples=[10])
    tolerance_ms: int = Field(ge=0, le=MS_LIMIT, examples=[5])


class CorrectionRequest(BaseModel):
    channels: list[ChannelUpsert] = Field(default_factory=list)
    remove_channels: list[str] = Field(default_factory=list)
    areas: list[AreaUpsert] = Field(default_factory=list)
    remove_areas: list[str] = Field(default_factory=list)
    note: str = Field(default="", max_length=200)


class ChannelOut(BaseModel):
    channel_id: str
    delay_cap_ms: int


class AreaOut(BaseModel):
    area_id: str
    front_channel: str
    rear_channel: str
    diff_low_ms: int
    diff_high_ms: int
    tolerance_ms: int


class SnapshotOut(BaseModel):
    version: int
    created_at: str
    note: str
    channels: list[ChannelOut]
    areas: list[AreaOut]


class IssueRequest(BaseModel):
    expected_version: int | None = Field(
        default=None,
        description="算单时基于的版号；省略则直接按最新版签发",
    )
    accept_newer_version: bool = Field(
        default=False,
        description="为 true 时若已换版则按最新版重算并签发；为 false 回报 stale",
    )


class SheetOut(BaseModel):
    sheet_id: str
    status: Literal["issued", "infeasible", "stale"]
    measured_version: int
    max_delay_ms: int | None
    infeasible_areas: list[str]
    delays: dict[str, int]
    created_at: str
    issued_at: str | None


class StaleSheetOut(BaseModel):
    sheet_id: str
    status: Literal["stale"]
    expected_version: int
    latest_version: int
    message: str


class SimpleError(BaseModel):
    detail: str
