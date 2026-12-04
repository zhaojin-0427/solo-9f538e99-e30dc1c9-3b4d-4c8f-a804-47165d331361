"""API 端到端测试：共用音箱、算单时更正、无解、旧版回溯。"""

from __future__ import annotations

import os
import tempfile

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    tmp_dir = tempfile.mkdtemp()
    db_path = os.path.join(tmp_dir, "test.db")
    monkeypatch.setenv("DELAY_DB_PATH", db_path)

    # 在导入应用前指好库路径，避免与开发库串数据
    from app import db as db_mod
    from app import main as main_mod

    monkeypatch.setattr(main_mod, "DB_PATH", db_path)
    db_mod.init_db(db_path)
    with TestClient(main_mod.app) as c:
        yield c


def _seed(client: TestClient) -> int:
    resp = client.post(
        "/api/v1/corrections",
        json={
            # 清掉应用内置种子（zone-1/zone-2 与 A/B/C）
            "remove_channels": ["A", "B", "C"],
            "remove_areas": ["zone-1", "zone-2"],
            "channels": [
                {"channel_id": "A", "delay_cap_ms": 100},
                {"channel_id": "B", "delay_cap_ms": 100},
                {"channel_id": "C", "delay_cap_ms": 100},
            ],
            "areas": [
                {
                    "area_id": "z1",
                    "front_channel": "A",
                    "rear_channel": "B",
                    "diff_low_ms": -5,
                    "diff_high_ms": 3,
                    "tolerance_ms": 5,
                },
                {
                    "area_id": "z2",
                    "front_channel": "B",
                    "rear_channel": "C",
                    "diff_low_ms": -2,
                    "diff_high_ms": 4,
                    "tolerance_ms": 4,
                },
            ],
            "note": "首版",
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["version"]


def test_full_flow_shared_speaker(client: TestClient) -> None:
    version = _seed(client)

    resp = client.post("/api/v1/sheets/issue", json={"expected_version": version})
    assert resp.status_code == 201, resp.text
    sheet = resp.json()
    assert sheet["status"] == "issued"
    assert sheet["measured_version"] == version
    assert set(sheet["delays"]) == {"A", "B", "C"}
    assert sheet["max_delay_ms"] == max(sheet["delays"].values())

    # 按单号与按版号都能查阅
    sid = sheet["sheet_id"]
    assert client.get(f"/api/v1/sheets/{sid}").json()["status"] == "issued"
    listed = client.get(f"/api/v1/sheets/by-version/{version}").json()
    assert any(s["sheet_id"] == sid for s in listed)


def test_correction_during_compute_creates_new_version_and_stale(client: TestClient) -> None:
    v1 = _seed(client)

    # 先在 v1 签发一张，验证换版后旧版调音单仍可查
    first = client.post(
        "/api/v1/sheets/issue", json={"expected_version": v1}
    ).json()
    assert first["status"] == "issued"

    # 算单依据 v1（请求体里记下 expected_version=v1）；
    # 此时场务成批更正，产生 v2
    resp = client.post(
        "/api/v1/corrections",
        json={
            "areas": [
                {
                    "area_id": "z1",
                    "front_channel": "A",
                    "rear_channel": "B",
                    "diff_low_ms": -2,
                    "diff_high_ms": 3,
                    "tolerance_ms": 3,
                }
            ],
            "note": "场务更正 z1",
        },
    )
    v2 = resp.json()["version"]
    assert v2 == v1 + 1
    # 旧版快照不可变，仍能查阅
    old = client.get(f"/api/v1/versions/{v1}").json()
    assert old["areas"][0]["diff_low_ms"] == -5
    assert client.get("/api/v1/versions/latest").json()["version"] == v2

    # 拒绝换版：409 stale，回单带新版号
    resp = client.post(
        "/api/v1/sheets/issue", json={"expected_version": v1}
    )
    assert resp.status_code == 409, resp.text
    body = resp.json()
    assert body["status"] == "stale"
    assert body["latest_version"] == v2
    stale_id = body["sheet_id"]
    assert client.get(f"/api/v1/sheets/{stale_id}").json()["status"] == "stale"

    # 用回报的新版号重试：签发成功
    resp = client.post(
        "/api/v1/sheets/issue", json={"expected_version": v2}
    )
    assert resp.status_code == 201
    assert resp.json()["measured_version"] == v2

    # 也可以直接选择接受新版自动重算
    resp = client.post(
        "/api/v1/sheets/issue",
        json={"expected_version": v1, "accept_newer_version": True},
    )
    assert resp.status_code == 201
    assert resp.json()["measured_version"] == v2

    # v1 上此前已签发的调音单仍按原版号可查
    v1_sheets = client.get(f"/api/v1/sheets/by-version/{v1}").json()
    assert all(s["measured_version"] == v1 for s in v1_sheets)
    assert any(s["status"] == "issued" for s in v1_sheets)


def test_infeasible_sheet_lists_areas_and_keeps_previous(client: TestClient) -> None:
    v1 = _seed(client)
    first = client.post(
        "/api/v1/sheets/issue", json={"expected_version": v1}
    ).json()
    assert first["status"] == "issued"

    # 第二版加入一个在 5ms 上限内不可能达标的座区（需要 d_A-d_B >= 30）
    v2 = client.post(
        "/api/v1/corrections",
        json={
            "channels": [
                {"channel_id": "A", "delay_cap_ms": 5},
                {"channel_id": "B", "delay_cap_ms": 5},
                {"channel_id": "C", "delay_cap_ms": 5},
            ],
            "areas": [
                {
                    "area_id": "z-impossible",
                    "front_channel": "A",
                    "rear_channel": "B",
                    "diff_low_ms": 40,
                    "diff_high_ms": 50,
                    "tolerance_ms": 5,
                }
            ],
            "note": "压低上限并加入无解座区",
        },
    ).json()["version"]

    resp = client.post("/api/v1/sheets/issue", json={"expected_version": v2})
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "infeasible"
    assert body["infeasible_areas"]  # 列出无法同时达标的座区
    assert body["delays"] == {}
    assert body["max_delay_ms"] is None

    # 上一张已签发调音单仍可按原版号查阅
    old = client.get(f"/api/v1/sheets/{first['sheet_id']}").json()
    assert old["status"] == "issued"
    assert old["measured_version"] == v1
    by_ver = client.get(f"/api/v1/sheets/by-version/{v1}").json()
    assert any(s["sheet_id"] == first["sheet_id"] for s in by_ver)


def test_channel_limit_eight_and_validation(client: TestClient) -> None:
    _seed(client)  # 预置 A/B/C 三路
    payload_channels = [
        {"channel_id": f"S{i}", "delay_cap_ms": 50} for i in range(8)
    ]
    resp = client.post(
        "/api/v1/corrections",
        json={
            "channels": payload_channels,
            "remove_channels": ["A", "B", "C"],
            "areas": [],
            "remove_areas": ["z1", "z2"],
            "note": "8 路",
        },
    )
    assert resp.status_code == 201
    assert len(resp.json()["channels"]) == 8

    resp = client.post(
        "/api/v1/corrections",
        json={
            "channels": [{"channel_id": "S8", "delay_cap_ms": 50}],
            "note": "第 9 路",
        },
    )
    assert resp.status_code == 400

    # 负整数、区间倒挂在请求层被拒
    resp = client.post(
        "/api/v1/corrections",
        json={"channels": [{"channel_id": "X", "delay_cap_ms": -1}]},
    )
    assert resp.status_code == 422
    resp = client.post(
        "/api/v1/corrections",
        json={
            "areas": [
                {
                    "area_id": "bad",
                    "front_channel": "S0",
                    "rear_channel": "S1",
                    "diff_low_ms": 9,
                    "diff_high_ms": 1,
                    "tolerance_ms": 2,
                }
            ]
        },
    )
    assert resp.status_code == 400


def test_issue_latest_without_expected_version(client: TestClient) -> None:
    _seed(client)
    resp = client.post("/api/v1/sheets/issue", json={})
    assert resp.status_code == 201
    assert resp.json()["status"] == "issued"
    assert client.get("/health").json() == {"status": "ok"}


def test_cannot_leave_area_referencing_missing_channel(client: TestClient) -> None:
    _seed(client)
    # z1 引用 A/B，删除 A 而不处理 z1，必须被拒且不产生新版
    resp = client.post(
        "/api/v1/corrections",
        json={"remove_channels": ["A"], "note": "误删共用音箱"},
    )
    assert resp.status_code == 400
    # 连带删除座区后即可成功
    resp = client.post(
        "/api/v1/corrections",
        json={
            "remove_channels": ["A"],
            "remove_areas": ["z1", "z2"],
            "note": "连同座区一起删",
        },
    )
    assert resp.status_code == 201
    assert client.get("/api/v1/versions/latest").json()["channels"] == [
        {"channel_id": "B", "delay_cap_ms": 100},
        {"channel_id": "C", "delay_cap_ms": 100},
    ]
