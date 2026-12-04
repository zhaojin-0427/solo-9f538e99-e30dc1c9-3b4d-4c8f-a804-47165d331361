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


class RackChannelUpsert(BaseModel):
    channel_id: str = Field(min_length=1, max_length=64, examples=["A"])
    switch_on: bool = Field(description="初始开关：true=响，false=静音")
    behavior: Literal["ack", "reject", "delay"] = Field(
        default="ack",
        description=(
            "机架对开关请求的处置：ack 立即切换并回执；"
            "delay 先切换再延后回执；reject 拒绝本次请求"
        ),
    )


class RackConfigRequest(BaseModel):
    channels: list[RackChannelUpsert] = Field(min_length=1)


class RackChannelOut(BaseModel):
    channel_id: str
    switch_on: bool = Field(description="机架实际开关")
    behavior: Literal["ack", "reject", "delay"]
    held: bool = Field(description="是否正被试听占用")
    required_on: bool | None = Field(description="占用方要求的开关")
    baseline_on: bool | None = Field(description="首次占用前的开关（释放后恢复目标）")
    occupants: int = Field(description="当前占用该路的试听场数")


class AuditionRequest(BaseModel):
    sheet_id: str = Field(min_length=1, max_length=64, description="已签发调音单号")
    area_id: str = Field(min_length=1, max_length=64, examples=["zone-1"])
    listen_channel: str = Field(
        min_length=1, max_length=64, description="要听的那一路", examples=["A"]
    )


class AuditionChannelOut(BaseModel):
    channel_id: str
    role: Literal["listen", "mute"]
    required_on: bool
    acked: bool = Field(description="机架是否已回执")


class AuditionOut(BaseModel):
    audition_id: str
    sheet_id: str
    area_id: str
    measured_version: int
    listen_channel: str
    mute_channel: str
    status: Literal["waiting", "started", "failed", "ended"]
    channels: list[AuditionChannelOut]
    failed_channels: list[str] = Field(description="开测失败时报出错的线路")
    created_at: str
    started_at: str | None
    ended_at: str | None


class SimpleError(BaseModel):
    detail: str
