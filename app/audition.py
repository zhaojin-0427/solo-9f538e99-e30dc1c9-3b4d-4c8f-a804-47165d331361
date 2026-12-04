"""试听编排：占用线路、向模拟机架发开关请求、失败回滚与结束释放。

规则
====
- 试听针对一张**已签发**调音单上的某个座区：要听的一路开、另一路
  （按签发时的测量确定）静音，两路都确认（机架回执）后才算开测。
- 等待回执与已开测的试听都占用线路；共用一路时开关要求相同可并行，
  相反则整笔退回（不产生任何记录）。
- 开测时机架可能拒绝某路：整笔记为 failed 并报出错线路，只释放本次
  占用；本路已切换的开关随释放恢复。
- 结束或失败都只释放本次占用；一路的最后一场释放后，恢复该路首次
  占用前的开关。
"""

from __future__ import annotations

import uuid
from sqlite3 import Connection
from typing import Any

from . import db, rack


class AuditionConflictError(Exception):
    """共用线路的开关要求相反，整笔退回。"""

    def __init__(self, channel_id: str) -> None:
        self.channel_id = channel_id
        super().__init__(
            f"音箱 {channel_id} 正被其他试听占用且开关要求相反，整笔退回"
        )


class AuditionStateError(Exception):
    """试听已处于终态（失败/已结束），不能再操作。"""


def start_audition(
    conn: Connection,
    *,
    sheet: dict[str, Any],
    area_id: str,
    listen_channel: str,
    mute_channel: str,
) -> dict[str, Any]:
    """开测一场试听。调用方已校验调音单、座区与要听的一路。

    要听的一路要求开、另一路要求静音；两路都回执则 status=started，
    有回执延后则 status=waiting，有机架拒绝则 status=failed 并在
    failed_channels 报出错线路。
    """
    requirements = [
        (listen_channel, "listen", True),
        (mute_channel, "mute", False),
    ]

    # 冲突预检：共用一路且开关要求相反 -> 整笔退回，不产生任何记录
    for channel_id, _role, required_on in requirements:
        hold = db.get_hold(conn, channel_id)
        if hold is not None and bool(hold["required_on"]) != required_on:
            raise AuditionConflictError(channel_id)

    audition_id = uuid.uuid4().hex
    rows: list[dict[str, Any]] = []
    failed: list[str] = []
    with conn:
        for channel_id, role, required_on in requirements:
            hold = db.get_hold(conn, channel_id)
            if hold is not None:
                # 开关要求相同：并行共用。物理开关已就位（delay 也是先
                # 切换再延后回执），本场直接确认，无需再发请求。
                db.share_hold(conn, channel_id)
                rows.append(
                    {
                        "channel_id": channel_id,
                        "role": role,
                        "required_on": required_on,
                        "acked": True,
                    }
                )
                continue
            ch = rack.ensure_channel(conn, channel_id)
            db.open_hold(
                conn,
                channel_id=channel_id,
                required_on=required_on,
                baseline_on=ch["switch_on"],
            )
            outcome = rack.request_switch(conn, channel_id, required_on)
            if outcome == "reject":
                failed.append(channel_id)
            rows.append(
                {
                    "channel_id": channel_id,
                    "role": role,
                    "required_on": required_on,
                    "acked": outcome == "ack",
                }
            )

        if failed:
            # 开测失败：只释放本次占用；末位释放的路恢复首次占用前的开关
            for channel_id, _role, _required_on in requirements:
                baseline = db.release_hold(conn, channel_id)
                if baseline is not None:
                    rack.apply_switch(conn, channel_id, baseline)
            status = "failed"
        else:
            status = (
                "started" if all(r["acked"] for r in rows) else "waiting"
            )

        return db.insert_audition(
            conn,
            audition_id=audition_id,
            sheet_id=sheet["sheet_id"],
            area_id=area_id,
            measured_version=sheet["measured_version"],
            listen_channel=listen_channel,
            mute_channel=mute_channel,
            status=status,
            failed_channels=failed,
            channels=rows,
        )


def end_audition(conn: Connection, audition_id: str) -> dict[str, Any]:
    """结束试听：只释放本次占用，末位释放的路恢复占用前的开关。"""
    audition = db.get_audition(conn, audition_id)
    if audition is None:
        raise LookupError(audition_id)
    if audition["status"] not in ("waiting", "started"):
        raise AuditionStateError(
            f"试听 {audition_id} 已处于终态（{audition['status']}），不能结束"
        )
    with conn:
        for row in audition["channels"]:
            baseline = db.release_hold(conn, row["channel_id"])
            if baseline is not None:
                rack.apply_switch(conn, row["channel_id"], baseline)
        db.set_audition_ended(conn, audition_id)
    result = db.get_audition(conn, audition_id)
    assert result is not None
    return result


def deliver_receipt(conn: Connection, channel_id: str) -> dict[str, Any] | None:
    """模拟机架延后回执送达：确认该线路上等待中的那场试听。

    两路都确认后试听转为 started；没有等待中的回执时返回 None
    （试听已结束或失败的迟到回执直接丢弃）。
    """
    with conn:
        pending = db.find_waiting_audition_on_channel(conn, channel_id)
        if pending is None:
            return None
        db.set_audition_channel_acked(conn, pending["audition_id"], channel_id)
        fresh = db.get_audition(conn, pending["audition_id"])
        assert fresh is not None
        if all(c["acked"] for c in fresh["channels"]):
            db.set_audition_started(conn, pending["audition_id"])
            fresh = db.get_audition(conn, pending["audition_id"])
            assert fresh is not None
        return fresh
