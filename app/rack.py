"""本地模拟机架：各路音箱的开关与开关请求行为。

每路可配置一种行为（behavior）：

- ``ack``    立即切换并回执；
- ``delay``  先切换、回执延后送达（由 ``POST .../receipt`` 模拟送达）；
- ``reject`` 拒绝本次开关请求（开关保持不动）。

机架状态与线路占用存在同一个 SQLite 库里，因此查询接口看到的就是
机架的实际开关。恢复占用前开关等内部清理由 :func:`apply_switch`
直接落开关，不经过行为模拟（真实机架接入时应换成带重试的上报）。
"""

from __future__ import annotations

from sqlite3 import Connection
from typing import Any

from . import db


class RackHeldError(Exception):
    """线路正被试听占用，机架开关不允许从配置接口改动。"""


def ensure_channel(conn: Connection, channel_id: str) -> dict[str, Any]:
    """取机架一路；未配置过的路按默认（关、ack）建档。"""
    row = db.rack_channel_get(conn, channel_id)
    if row is None:
        db.rack_channel_insert(conn, channel_id, False, "ack")
        row = db.rack_channel_get(conn, channel_id)
    assert row is not None
    return {
        "channel_id": row["channel_id"],
        "switch_on": bool(row["switch_on"]),
        "behavior": row["behavior"],
    }


def configure_channel(
    conn: Connection, channel_id: str, switch_on: bool, behavior: str
) -> None:
    """设置一路的初始开关与行为；被占用线路的开关不允许外部改动。"""
    hold = db.get_hold(conn, channel_id)
    existing = db.rack_channel_get(conn, channel_id)
    if hold is not None and (
        existing is None or bool(existing["switch_on"]) != switch_on
    ):
        raise RackHeldError(
            f"音箱 {channel_id} 正被试听占用，不能从机架配置改动开关"
        )
    if existing is None:
        db.rack_channel_insert(conn, channel_id, switch_on, behavior)
    else:
        db.rack_channel_update(conn, channel_id, switch_on, behavior)


def request_switch(conn: Connection, channel_id: str, required_on: bool) -> str:
    """向机架发一次开关请求，返回处置结果：ack / delay / reject。

    ``ack`` 与 ``delay`` 都会立即切换实际开关（delay 的回执延后），
    ``reject`` 不碰开关。
    """
    ch = ensure_channel(conn, channel_id)
    if ch["behavior"] == "reject":
        return "reject"
    db.rack_switch_set(conn, channel_id, required_on)
    return ch["behavior"]


def apply_switch(conn: Connection, channel_id: str, on: bool) -> None:
    """直接落开关（释放占用后的基线恢复等内部清理路径）。"""
    ensure_channel(conn, channel_id)
    db.rack_switch_set(conn, channel_id, on)


def list_channels(conn: Connection) -> list[dict[str, Any]]:
    """机架各路的实际开关、行为与当前占用情况。"""
    out: list[dict[str, Any]] = []
    for r in db.rack_channels_list(conn):
        out.append(
            {
                "channel_id": r["channel_id"],
                "switch_on": bool(r["switch_on"]),
                "behavior": r["behavior"],
                "held": r["hold_occupants"] is not None,
                "required_on": (
                    None
                    if r["hold_required_on"] is None
                    else bool(r["hold_required_on"])
                ),
                "baseline_on": (
                    None
                    if r["hold_baseline_on"] is None
                    else bool(r["hold_baseline_on"])
                ),
                "occupants": r["hold_occupants"] or 0,
            }
        )
    return out
