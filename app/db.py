"""SQLite 数据层：版本化测量快照与调音单。

测量以“整版快照”保存：每次成批更正都复制上一版并应用改动，
生成一个递增的新版本号；旧版本永不改写，签发与回溯都按版号取快照。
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
