"""SQLite 数据层：版本化测量快照、调音单、试听与模拟机架。

测量以“整版快照”保存：每次成批更正都复制上一版并应用改动，
生成一个递增的新版本号；旧版本永不改写，签发与回溯都按版号取快照。

试听相关的占用与机架状态也在本库：
- rack_channels：模拟机架每路的实际开关与开关请求行为；
- channel_holds：等待中与已开测的试听对线路的占用（含首次占用前
  的开关基线与占用计数），末位释放后据此恢复开关；
- auditions / audition_channels：试听证与每路的要求/回执明细。

本模块新增的写函数都不自带事务边界，由调用方（编排层/端点）用
``with conn:`` 统一提交或回滚。
"""

from __future__ import annotations

import json
import os
import sqlite3
import uuid
from datetime import datetime, timezone
from typing import Any

SCHEMA = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS versions (
    version        INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at     TEXT NOT NULL,
    note           TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS channel_limits (
    version        INTEGER NOT NULL REFERENCES versions(version),
    channel_id     TEXT NOT NULL,
    delay_cap_ms   INTEGER NOT NULL CHECK (delay_cap_ms >= 0),
    PRIMARY KEY (version, channel_id)
);

CREATE TABLE IF NOT EXISTS area_measurements (
    version        INTEGER NOT NULL REFERENCES versions(version),
    area_id        TEXT NOT NULL,
    front_channel  TEXT NOT NULL,
    rear_channel   TEXT NOT NULL,
    diff_low_ms    INTEGER NOT NULL,
    diff_high_ms   INTEGER NOT NULL,
    tolerance_ms   INTEGER NOT NULL CHECK (tolerance_ms >= 0),
    PRIMARY KEY (version, area_id)
);

CREATE TABLE IF NOT EXISTS sheets (
    sheet_id           TEXT PRIMARY KEY,
    status             TEXT NOT NULL CHECK (status IN ('issued', 'infeasible', 'stale')),
    measured_version   INTEGER NOT NULL REFERENCES versions(version),
    max_delay_ms       INTEGER,
    infeasible_areas   TEXT NOT NULL DEFAULT '[]',
    created_at         TEXT NOT NULL,
    issued_at          TEXT
);

CREATE TABLE IF NOT EXISTS sheet_delays (
    sheet_id    TEXT NOT NULL REFERENCES sheets(sheet_id),
    channel_id  TEXT NOT NULL,
    delay_ms    INTEGER NOT NULL CHECK (delay_ms >= 0),
    PRIMARY KEY (sheet_id, channel_id)
);

CREATE TABLE IF NOT EXISTS rack_channels (
    channel_id  TEXT PRIMARY KEY,
    switch_on   INTEGER NOT NULL CHECK (switch_on IN (0, 1)),
    behavior    TEXT NOT NULL DEFAULT 'ack'
                CHECK (behavior IN ('ack', 'reject', 'delay'))
);

CREATE TABLE IF NOT EXISTS auditions (
    audition_id      TEXT PRIMARY KEY,
    sheet_id         TEXT NOT NULL REFERENCES sheets(sheet_id),
    area_id          TEXT NOT NULL,
    measured_version INTEGER NOT NULL,
    listen_channel   TEXT NOT NULL,
    mute_channel     TEXT NOT NULL,
    status           TEXT NOT NULL
                     CHECK (status IN ('waiting', 'started', 'failed', 'ended')),
    failed_channels  TEXT NOT NULL DEFAULT '[]',
    created_at       TEXT NOT NULL,
    started_at       TEXT,
    ended_at         TEXT
);

CREATE TABLE IF NOT EXISTS audition_channels (
    audition_id  TEXT NOT NULL REFERENCES auditions(audition_id),
    channel_id   TEXT NOT NULL,
    role         TEXT NOT NULL CHECK (role IN ('listen', 'mute')),
    required_on  INTEGER NOT NULL CHECK (required_on IN (0, 1)),
    acked        INTEGER NOT NULL DEFAULT 0 CHECK (acked IN (0, 1)),
    PRIMARY KEY (audition_id, channel_id)
);

CREATE TABLE IF NOT EXISTS channel_holds (
    channel_id   TEXT PRIMARY KEY,
    required_on  INTEGER NOT NULL CHECK (required_on IN (0, 1)),
    baseline_on  INTEGER NOT NULL CHECK (baseline_on IN (0, 1)),
    occupants    INTEGER NOT NULL CHECK (occupants > 0)
);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def connect(db_path: str) -> sqlite3.Connection:
    os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def init_db(db_path: str) -> None:
    conn = connect(db_path)
    try:
        conn.executescript(SCHEMA)
        conn.commit()
    finally:
        conn.close()


def latest_version(conn: sqlite3.Connection) -> int | None:
    row = conn.execute("SELECT MAX(version) AS v FROM versions").fetchone()
    return row["v"]


def get_snapshot(conn: sqlite3.Connection, version: int) -> dict[str, Any] | None:
    ver = conn.execute(
        "SELECT version, created_at, note FROM versions WHERE version=?",
        (version,),
    ).fetchone()
    if ver is None:
        return None
    channels = [
        {"channel_id": r["channel_id"], "delay_cap_ms": r["delay_cap_ms"]}
        for r in conn.execute(
            "SELECT channel_id, delay_cap_ms FROM channel_limits "
            "WHERE version=? ORDER BY rowid",
            (version,),
        )
    ]
    areas = [
        {
            "area_id": r["area_id"],
            "front_channel": r["front_channel"],
            "rear_channel": r["rear_channel"],
            "diff_low_ms": r["diff_low_ms"],
            "diff_high_ms": r["diff_high_ms"],
            "tolerance_ms": r["tolerance_ms"],
        }
        for r in conn.execute(
            "SELECT * FROM area_measurements WHERE version=? ORDER BY rowid",
            (version,),
        )
    ]
    return {
        "version": ver["version"],
        "created_at": ver["created_at"],
        "note": ver["note"],
        "channels": channels,
        "areas": areas,
    }


def create_version(
    conn: sqlite3.Connection,
    *,
    channel_upserts: list[dict[str, Any]],
    remove_channels: list[str],
    area_upserts: list[dict[str, Any]],
    remove_areas: list[str],
    note: str,
) -> dict[str, Any]:
    """在最新版快照上应用一批更正，写入并返回新版快照（单个事务）。"""
    base = latest_version(conn)
    if base is None:
        base_channels: list[dict[str, Any]] = []
        base_areas: list[dict[str, Any]] = []
    else:
        snap = get_snapshot(conn, base)
        assert snap is not None
        base_channels = snap["channels"]
        base_areas = snap["areas"]

    channels = {c["channel_id"]: c["delay_cap_ms"] for c in base_channels}
    for cid in remove_channels:
        channels.pop(cid, None)
    for item in channel_upserts:
        channels[item["channel_id"]] = item["delay_cap_ms"]

    areas = {a["area_id"]: dict(a) for a in base_areas}
    for aid in remove_areas:
        areas.pop(aid, None)
    for item in area_upserts:
        areas[item["area_id"]] = dict(item)

    if len(channels) > 8:
        raise ValueError("音箱路数至多 8 路")
    if channels and not areas:
        pass  # 只有音箱、没有座区是合法状态
    for aid, a in areas.items():
        if a["front_channel"] not in channels or a["rear_channel"] not in channels:
            raise ValueError(f"座区 {aid} 引用了不存在的音箱")
        if a["front_channel"] == a["rear_channel"]:
            raise ValueError(f"座区 {aid} 的两路音箱不能相同")
        if a["diff_low_ms"] > a["diff_high_ms"]:
            raise ValueError(f"座区 {aid} 的时差区间下界大于上界")

    with conn:  # 事务：版本与快照行一起落盘
        cur = conn.execute(
            "INSERT INTO versions(created_at, note) VALUES (?, ?)",
            (_now(), note),
        )
        new_version = int(cur.lastrowid)
        conn.executemany(
            "INSERT INTO channel_limits(version, channel_id, delay_cap_ms) "
            "VALUES (?, ?, ?)",
            [(new_version, cid, cap) for cid, cap in sorted(channels.items())],
        )
        conn.executemany(
            "INSERT INTO area_measurements(version, area_id, front_channel, "
            "rear_channel, diff_low_ms, diff_high_ms, tolerance_ms) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    new_version,
                    a["area_id"],
                    a["front_channel"],
                    a["rear_channel"],
                    a["diff_low_ms"],
                    a["diff_high_ms"],
                    a["tolerance_ms"],
                )
                for a in (areas[k] for k in sorted(areas))
            ],
        )
    snap = get_snapshot(conn, new_version)
    assert snap is not None
    return snap


def insert_sheet(
    conn: sqlite3.Connection,
    *,
    status: str,
    measured_version: int,
    delays: dict[str, int],
    max_delay_ms: int | None,
    infeasible_areas: list[str],
) -> dict[str, Any]:
    sheet_id = uuid.uuid4().hex
    ts = _now()
    with conn:
        conn.execute(
            "INSERT INTO sheets(sheet_id, status, measured_version, "
            "max_delay_ms, infeasible_areas, created_at, issued_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                sheet_id,
                status,
                measured_version,
                max_delay_ms,
                json.dumps(infeasible_areas),
                ts,
                ts if status == "issued" else None,
            ),
        )
        conn.executemany(
            "INSERT INTO sheet_delays(sheet_id, channel_id, delay_ms) "
            "VALUES (?, ?, ?)",
            [(sheet_id, cid, d) for cid, d in sorted(delays.items())],
        )
    return get_sheet(conn, sheet_id)  # type: ignore[return-value]


def get_sheet(conn: sqlite3.Connection, sheet_id: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM sheets WHERE sheet_id=?", (sheet_id,)
    ).fetchone()
    if row is None:
        return None
    delays = {
        r["channel_id"]: r["delay_ms"]
        for r in conn.execute(
            "SELECT channel_id, delay_ms FROM sheet_delays "
            "WHERE sheet_id=? ORDER BY rowid",
            (sheet_id,),
        )
    }
    return {
        "sheet_id": row["sheet_id"],
        "status": row["status"],
        "measured_version": row["measured_version"],
        "max_delay_ms": row["max_delay_ms"],
        "infeasible_areas": json.loads(row["infeasible_areas"]),
        "delays": delays,
        "created_at": row["created_at"],
        "issued_at": row["issued_at"],
    }


def list_sheets(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT sheet_id FROM sheets ORDER BY created_at DESC"
    ).fetchall()
    return [s for r in rows if (s := get_sheet(conn, r["sheet_id"]))]


# ---------------------------------------------------------------------------
# 模拟机架（原始读写；行为语义在 app/rack.py）
# ---------------------------------------------------------------------------


def rack_channel_get(
    conn: sqlite3.Connection, channel_id: str
) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM rack_channels WHERE channel_id=?", (channel_id,)
    ).fetchone()


def rack_channel_insert(
    conn: sqlite3.Connection, channel_id: str, switch_on: bool, behavior: str
) -> None:
    conn.execute(
        "INSERT INTO rack_channels(channel_id, switch_on, behavior) "
        "VALUES (?, ?, ?)",
        (channel_id, int(switch_on), behavior),
    )


def rack_channel_update(
    conn: sqlite3.Connection, channel_id: str, switch_on: bool, behavior: str
) -> None:
    conn.execute(
        "UPDATE rack_channels SET switch_on=?, behavior=? WHERE channel_id=?",
        (int(switch_on), behavior, channel_id),
    )


def rack_switch_set(conn: sqlite3.Connection, channel_id: str, on: bool) -> None:
    conn.execute(
        "UPDATE rack_channels SET switch_on=? WHERE channel_id=?",
        (int(on), channel_id),
    )


def rack_channels_list(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT rc.channel_id, rc.switch_on, rc.behavior, "
        "h.required_on AS hold_required_on, h.baseline_on AS hold_baseline_on, "
        "h.occupants AS hold_occupants "
        "FROM rack_channels rc "
        "LEFT JOIN channel_holds h ON h.channel_id = rc.channel_id "
        "ORDER BY rc.channel_id"
    ).fetchall()


def rack_is_empty(conn: sqlite3.Connection) -> bool:
    row = conn.execute("SELECT COUNT(*) AS n FROM rack_channels").fetchone()
    return row["n"] == 0


# ---------------------------------------------------------------------------
# 线路占用（等待中与已开测的试听都占用线路）
# ---------------------------------------------------------------------------


def get_hold(conn: sqlite3.Connection, channel_id: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM channel_holds WHERE channel_id=?", (channel_id,)
    ).fetchone()
    return dict(row) if row is not None else None


def open_hold(
    conn: sqlite3.Connection,
    *,
    channel_id: str,
    required_on: bool,
    baseline_on: bool,
) -> None:
    """首次占用某路：记下占用前的开关基线，占用计数从 1 开始。"""
    conn.execute(
        "INSERT INTO channel_holds(channel_id, required_on, baseline_on, "
        "occupants) VALUES (?, ?, ?, 1)",
        (channel_id, int(required_on), int(baseline_on)),
    )


def share_hold(conn: sqlite3.Connection, channel_id: str) -> None:
    """开关要求相同的试听并行共用一路（调用方已校验要求一致）。"""
    conn.execute(
        "UPDATE channel_holds SET occupants=occupants+1 WHERE channel_id=?",
        (channel_id,),
    )


def release_hold(conn: sqlite3.Connection, channel_id: str) -> bool | None:
    """释放一路的一次占用。

    占用计数减一；减到 0（最后一场释放）时删除占用记录并返回
    首次占用前的开关基线，由调用方恢复机架开关；否则返回 None。
    """
    row = conn.execute(
        "SELECT baseline_on, occupants FROM channel_holds WHERE channel_id=?",
        (channel_id,),
    ).fetchone()
    if row is None:
        return None
    if row["occupants"] > 1:
        conn.execute(
            "UPDATE channel_holds SET occupants=occupants-1 WHERE channel_id=?",
            (channel_id,),
        )
        return None
    conn.execute(
        "DELETE FROM channel_holds WHERE channel_id=?", (channel_id,)
    )
    return bool(row["baseline_on"])


# ---------------------------------------------------------------------------
# 试听
# ---------------------------------------------------------------------------


def insert_audition(
    conn: sqlite3.Connection,
    *,
    audition_id: str,
    sheet_id: str,
    area_id: str,
    measured_version: int,
    listen_channel: str,
    mute_channel: str,
    status: str,
    failed_channels: list[str],
    channels: list[dict[str, Any]],
) -> dict[str, Any]:
    ts = _now()
    conn.execute(
        "INSERT INTO auditions(audition_id, sheet_id, area_id, "
        "measured_version, listen_channel, mute_channel, status, "
        "failed_channels, created_at, started_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            audition_id,
            sheet_id,
            area_id,
            measured_version,
            listen_channel,
            mute_channel,
            status,
            json.dumps(failed_channels),
            ts,
            ts if status == "started" else None,
        ),
    )
    conn.executemany(
        "INSERT INTO audition_channels(audition_id, channel_id, role, "
        "required_on, acked) VALUES (?, ?, ?, ?, ?)",
        [
            (
                audition_id,
                c["channel_id"],
                c["role"],
                int(c["required_on"]),
                int(c["acked"]),
            )
            for c in channels
        ],
    )
    result = get_audition(conn, audition_id)
    assert result is not None
    return result


def get_audition(
    conn: sqlite3.Connection, audition_id: str
) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM auditions WHERE audition_id=?", (audition_id,)
    ).fetchone()
    if row is None:
        return None
    channels = [
        {
            "channel_id": r["channel_id"],
            "role": r["role"],
            "required_on": bool(r["required_on"]),
            "acked": bool(r["acked"]),
        }
        for r in conn.execute(
            "SELECT * FROM audition_channels WHERE audition_id=? "
            "ORDER BY rowid",
            (audition_id,),
        )
    ]
    return {
        "audition_id": row["audition_id"],
        "sheet_id": row["sheet_id"],
        "area_id": row["area_id"],
        "measured_version": row["measured_version"],
        "listen_channel": row["listen_channel"],
        "mute_channel": row["mute_channel"],
        "status": row["status"],
        "channels": channels,
        "failed_channels": json.loads(row["failed_channels"]),
        "created_at": row["created_at"],
        "started_at": row["started_at"],
        "ended_at": row["ended_at"],
    }


def list_auditions(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT audition_id FROM auditions ORDER BY created_at DESC"
    ).fetchall()
    return [a for r in rows if (a := get_audition(conn, r["audition_id"]))]


def set_audition_started(conn: sqlite3.Connection, audition_id: str) -> None:
    conn.execute(
        "UPDATE auditions SET status='started', started_at=? "
        "WHERE audition_id=?",
        (_now(), audition_id),
    )


def set_audition_ended(conn: sqlite3.Connection, audition_id: str) -> None:
    conn.execute(
        "UPDATE auditions SET status='ended', ended_at=? WHERE audition_id=?",
        (_now(), audition_id),
    )


def set_audition_channel_acked(
    conn: sqlite3.Connection, audition_id: str, channel_id: str
) -> None:
    conn.execute(
        "UPDATE audition_channels SET acked=1 "
        "WHERE audition_id=? AND channel_id=?",
        (audition_id, channel_id),
    )


def find_waiting_audition_on_channel(
    conn: sqlite3.Connection, channel_id: str
) -> dict[str, Any] | None:
    """找该线路上仍在等回执的试听（每路至多一场）。"""
    row = conn.execute(
        "SELECT a.audition_id FROM auditions a "
        "JOIN audition_channels ac ON ac.audition_id = a.audition_id "
        "WHERE ac.channel_id=? AND ac.acked=0 AND a.status='waiting' "
        "ORDER BY a.created_at LIMIT 1",
        (channel_id,),
    ).fetchone()
    if row is None:
        return None
    return get_audition(conn, row["audition_id"])
