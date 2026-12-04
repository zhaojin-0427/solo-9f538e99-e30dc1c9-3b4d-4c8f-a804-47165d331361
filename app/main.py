"""FastAPI 入口：延时单调音服务。

版号语义
--------
- 测量（各路加时上限 + 各座区时差区间/容差）按整版快照保存，
  每次成批更正生成递增新版号，旧版不可变。
- 算单与签发都基于某个确定版号的快照；快照不可变，所以算单期间
  场务更正测量只会产生新版，不影响正在进行的计算。
- 签发前复查最新版号：若已换版，可按新版重算（accept_newer_version=true），
  也可回报 stale 并给出最新版号供重试。
"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.responses import JSONResponse
from sqlite3 import Connection

from . import db
from .schemas import (
    CorrectionRequest,
    IssueRequest,
    SheetOut,
    SimpleError,
    SnapshotOut,
    StaleSheetOut,
)
from .solver import AreaInput, ChannelInput, solve

DB_PATH = os.environ.get("DELAY_DB_PATH", "/data/delay_tuning.db")


def get_conn() -> Connection:
    conn = db.connect(DB_PATH)
    try:
        yield conn
    finally:
        conn.close()


def _seed_if_empty() -> None:
    conn = db.connect(DB_PATH)
    try:
        if db.latest_version(conn) is None:
            db.create_version(
                conn,
                channel_upserts=[
                    {"channel_id": "A", "delay_cap_ms": 100},
                    {"channel_id": "B", "delay_cap_ms": 100},
                    {"channel_id": "C", "delay_cap_ms": 100},
                ],
                remove_channels=[],
                area_upserts=[
                    {
                        "area_id": "zone-1",
                        "front_channel": "A",
                        "rear_channel": "B",
                        "diff_low_ms": -5,
                        "diff_high_ms": 3,
                        "tolerance_ms": 5,
                    },
                    {
                        "area_id": "zone-2",
                        "front_channel": "B",
                        "rear_channel": "C",
                        "diff_low_ms": -2,
                        "diff_high_ms": 4,
                        "tolerance_ms": 4,
                    },
                ],
                remove_areas=[],
                note="初始示例测量（A/B/C 三路，B 为共用音箱）",
            )
    finally:
        conn.close()


@asynccontextmanager
async def lifespan(app: FastAPI) -> Any:
    db.init_db(DB_PATH)
    _seed_if_empty()
    yield


app = FastAPI(
    title="音箱延时单调音服务",
    description=(
        "为至多 8 路音箱计算非负整数延时，使每个座区调整后的整个实测"
        "时差区间都落在允许误差内，并最小化单路最大延时。"
    ),
    version="1.0.0",
    lifespan=lifespan,
)


def _validate_correction(payload: CorrectionRequest) -> None:
    chan_ids = [c.channel_id for c in payload.channels]
    if len(set(chan_ids)) != len(chan_ids):
        raise HTTPException(400, "本次更正中音箱编号重复")
    area_ids = [a.area_id for a in payload.areas]
    if len(set(area_ids)) != len(area_ids):
        raise HTTPException(400, "本次更正中座区编号重复")
    for a in payload.areas:
        if a.diff_low_ms > a.diff_high_ms:
            raise HTTPException(400, f"座区 {a.area_id} 的时差区间下界大于上界")
        if a.front_channel == a.rear_channel:
            raise HTTPException(400, f"座区 {a.area_id} 的两路音箱不能相同")


def _build_inputs(snapshot: dict[str, Any]) -> tuple[list[ChannelInput], list[AreaInput]]:
    channels = [
        ChannelInput(c["channel_id"], c["delay_cap_ms"])
        for c in snapshot["channels"]
    ]
    areas = [
        AreaInput(
            a["area_id"],
            a["front_channel"],
            a["rear_channel"],
            a["diff_low_ms"],
            a["diff_high_ms"],
            a["tolerance_ms"],
        )
        for a in snapshot["areas"]
    ]
    return channels, areas


def _compute_sheet(conn: Connection, version: int) -> dict[str, Any]:
    snapshot = db.get_snapshot(conn, version)
    if snapshot is None:
        raise HTTPException(404, f"版号 {version} 不存在")
    channels, areas = _build_inputs(snapshot)
    try:
        result = solve(channels, areas)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    if result.feasible:
        return db.insert_sheet(
            conn,
            status="issued",
            measured_version=version,
            delays=result.delays,
            max_delay_ms=result.max_delay_ms,
            infeasible_areas=[],
        )
    return db.insert_sheet(
        conn,
        status="infeasible",
        measured_version=version,
        delays={},
        max_delay_ms=None,
        infeasible_areas=list(result.infeasible_areas),
    )


@app.get("/health", tags=["运维"])
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post(
    "/api/v1/corrections",
    response_model=SnapshotOut,
    status_code=201,
    tags=["测量版本"],
    responses={400: {"model": SimpleError}},
    summary="成批更正测量，生成新版号",
)
def correct_measurements(
    payload: CorrectionRequest, conn: Connection = Depends(get_conn)
) -> dict[str, Any]:
    _validate_correction(payload)
    try:
        return db.create_version(
            conn,
            channel_upserts=[c.model_dump() for c in payload.channels],
            remove_channels=payload.remove_channels,
            area_upserts=[a.model_dump() for a in payload.areas],
            remove_areas=payload.remove_areas,
            note=payload.note,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.get(
    "/api/v1/versions/latest",
    response_model=SnapshotOut,
    tags=["测量版本"],
    summary="查看最新整版测量",
)
def latest_snapshot(conn: Connection = Depends(get_conn)) -> dict[str, Any]:
    version = db.latest_version(conn)
    if version is None:
        raise HTTPException(404, "尚无测量版本，请先提交更正")
    snap = db.get_snapshot(conn, version)
    assert snap is not None
    return snap


@app.get(
    "/api/v1/versions/{version}",
    response_model=SnapshotOut,
    tags=["测量版本"],
    responses={404: {"model": SimpleError}},
    summary="按版号查阅整版测量（旧版不可变）",
)
def snapshot_by_version(version: int, conn: Connection = Depends(get_conn)) -> dict[str, Any]:
    snap = db.get_snapshot(conn, version)
    if snap is None:
        raise HTTPException(404, f"版号 {version} 不存在")
    return snap


@app.post(
    "/api/v1/sheets/issue",
    response_model=SheetOut,
    status_code=201,
    tags=["调音单"],
    responses={
        200: {"model": SheetOut, "description": "无解调音单（status=infeasible）"},
        409: {"model": StaleSheetOut, "description": "测量已换版，未签发"},
        404: {"model": SimpleError},
    },
    summary="算单并签发调音单",
)
def issue_sheet(
    payload: IssueRequest, conn: Connection = Depends(get_conn)
) -> JSONResponse:
    latest = db.latest_version(conn)
    if latest is None:
        raise HTTPException(404, "尚无测量版本，请先提交更正")
    target = payload.expected_version if payload.expected_version is not None else latest

    snapshot = db.get_snapshot(conn, target)
    if snapshot is None:
        raise HTTPException(404, f"版号 {target} 不存在")

    # 算单在写事务之外进行：场务随时可以成批更正并拿到新版号
    channels, areas = _build_inputs(snapshot)
    try:
        result = solve(channels, areas)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc

    # 临签发前复查版号
    current_latest = db.latest_version(conn)
    if target != current_latest and not payload.accept_newer_version:
        record = db.insert_sheet(
            conn,
            status="stale",
            measured_version=target,
            delays={},
            max_delay_ms=None,
            infeasible_areas=[],
        )
        return JSONResponse(
            status_code=409,
            content=StaleSheetOut(
                sheet_id=record["sheet_id"],
                status="stale",
                expected_version=target,
                latest_version=current_latest,
                message=(
                    f"测量已从版号 {target} 换版到 {current_latest}，"
                    "本次未签发；可用最新版号重试，或置 accept_newer_version=true"
                ),
            ).model_dump(),
        )

    if target != current_latest and payload.accept_newer_version:
        # 按新版继续算
        target = current_latest
        snapshot = db.get_snapshot(conn, target)
        assert snapshot is not None
        channels, areas = _build_inputs(snapshot)
        try:
            result = solve(channels, areas)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    if result.feasible:
        sheet = db.insert_sheet(
            conn,
            status="issued",
            measured_version=target,
            delays=result.delays,
            max_delay_ms=result.max_delay_ms,
            infeasible_areas=[],
        )
        return JSONResponse(status_code=201, content=sheet)

    sheet = db.insert_sheet(
        conn,
        status="infeasible",
        measured_version=target,
        delays={},
        max_delay_ms=None,
        infeasible_areas=list(result.infeasible_areas),
    )
    return JSONResponse(status_code=200, content=sheet)


@app.get(
    "/api/v1/sheets",
    response_model=list[SheetOut],
    tags=["调音单"],
    summary="列出全部调音单（含无解与未签发记录）",
)
def list_sheets(
    status: str | None = Query(default=None, pattern="^(issued|infeasible|stale)$"),
    conn: Connection = Depends(get_conn),
) -> list[dict[str, Any]]:
    sheets = db.list_sheets(conn)
    if status:
        sheets = [s for s in sheets if s["status"] == status]
    return sheets


@app.get(
    "/api/v1/sheets/by-version/{version}",
    response_model=list[SheetOut],
    tags=["调音单"],
    summary="按测量版号查阅该版下的调音单（旧版已签发单仍可查）",
)
def sheets_by_version(version: int, conn: Connection = Depends(get_conn)) -> list[dict[str, Any]]:
    if db.get_snapshot(conn, version) is None:
        raise HTTPException(404, f"版号 {version} 不存在")
    return [s for s in db.list_sheets(conn) if s["measured_version"] == version]


@app.get(
    "/api/v1/sheets/{sheet_id}",
    response_model=SheetOut,
    tags=["调音单"],
    responses={404: {"model": SimpleError}},
    summary="按调音单号查阅",
)
def sheet_by_id(sheet_id: str, conn: Connection = Depends(get_conn)) -> dict[str, Any]:
    sheet = db.get_sheet(conn, sheet_id)
    if sheet is None:
        raise HTTPException(404, f"调音单 {sheet_id} 不存在")
    return sheet
