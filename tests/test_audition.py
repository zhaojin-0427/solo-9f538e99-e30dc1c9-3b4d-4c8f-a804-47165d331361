"""试听 API 端到端测试：占用/共用、延后回执、机架拒绝与开关恢复。"""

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

    from app import db as db_mod
    from app import main as main_mod

    monkeypatch.setattr(main_mod, "DB_PATH", db_path)
    db_mod.init_db(db_path)
    with TestClient(main_mod.app) as c:
        yield c


def _seed(client: TestClient) -> int:
    """两对共用音箱的座区 + 一对不共用的座区，用于试听编排。"""
    resp = client.post(
        "/api/v1/corrections",
        json={
            "remove_channels": ["A", "B", "C"],
            "remove_areas": ["zone-1", "zone-2"],
            "channels": [
                {"channel_id": "A", "delay_cap_ms": 100},
                {"channel_id": "B", "delay_cap_ms": 100},
                {"channel_id": "C", "delay_cap_ms": 100},
                {"channel_id": "D", "delay_cap_ms": 100},
                {"channel_id": "E", "delay_cap_ms": 100},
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
                {
                    "area_id": "z3",
                    "front_channel": "D",
                    "rear_channel": "E",
                    "diff_low_ms": -1,
                    "diff_high_ms": 2,
                    "tolerance_ms": 3,
                },
            ],
            "note": "试听测试测量",
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["version"]


def _issue(client: TestClient) -> str:
    resp = client.post("/api/v1/sheets/issue", json={})
    assert resp.status_code == 201, resp.text
    return resp.json()["sheet_id"]


def _rack(client: TestClient, channels: list[dict]) -> list[dict]:
    resp = client.put("/api/v1/rack/channels", json={"channels": channels})
    assert resp.status_code == 200, resp.text
    return resp.json()


def _rack_state(client: TestClient) -> dict[str, dict]:
    return {c["channel_id"]: c for c in client.get("/api/v1/rack/channels").json()}


def _start(client: TestClient, sheet_id: str, area: str, listen: str) -> dict:
    resp = client.post(
        "/api/v1/auditions",
        json={"sheet_id": sheet_id, "area_id": area, "listen_channel": listen},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def test_full_flow_listen_one_mute_other_then_end_restores(
    client: TestClient,
) -> None:
    _seed(client)
    sheet_id = _issue(client)
    _rack(
        client,
        [
            {"channel_id": "A", "switch_on": True},
            {"channel_id": "B", "switch_on": True},
            {"channel_id": "C", "switch_on": True},
        ],
    )

    # 开测：听 A、B 静音，两路即时回执 -> started
    a = _start(client, sheet_id, "z1", "A")
    assert a["status"] == "started"
    assert a["listen_channel"] == "A"
    assert a["mute_channel"] == "B"  # 按签发时的测量找到该静音的另一路
    assert a["failed_channels"] == []
    chans = {c["channel_id"]: c for c in a["channels"]}
    assert chans["A"]["role"] == "listen" and chans["A"]["required_on"] is True
    assert chans["B"]["role"] == "mute" and chans["B"]["required_on"] is False
    assert all(c["acked"] for c in a["channels"])

    # 查询可见试听状态与机架实际开关
    state = _rack_state(client)
    assert state["A"]["switch_on"] is True and state["A"]["held"] is True
    assert state["B"]["switch_on"] is False and state["B"]["held"] is True
    assert state["B"]["baseline_on"] is True and state["B"]["occupants"] == 1
    got = client.get(f"/api/v1/auditions/{a['audition_id']}").json()
    assert got["status"] == "started"
    listed = client.get("/api/v1/auditions", params={"status": "started"}).json()
    assert any(x["audition_id"] == a["audition_id"] for x in listed)

    # 结束：两路都是末位释放，恢复首次占用前的开关
    resp = client.post(f"/api/v1/auditions/{a['audition_id']}/end")
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "ended"
    state = _rack_state(client)
    assert state["A"]["switch_on"] is True and state["A"]["held"] is False
    assert state["B"]["switch_on"] is True and state["B"]["held"] is False
    assert client.get(f"/api/v1/auditions/{a['audition_id']}").json()[
        "ended_at"
    ] is not None


def test_shared_mute_parallel_and_restore_after_last_release(
    client: TestClient,
) -> None:
    _seed(client)
    sheet_id = _issue(client)
    _rack(
        client,
        [
            {"channel_id": "A", "switch_on": True},
            {"channel_id": "B", "switch_on": True},
            {"channel_id": "C", "switch_on": True},
        ],
    )

    # z1 听 A 静音 B；z2 听 C 也静音 B：开关要求相同，并行共用
    a1 = _start(client, sheet_id, "z1", "A")
    a2 = _start(client, sheet_id, "z2", "C")
    assert a1["status"] == a2["status"] == "started"
    state = _rack_state(client)
    assert state["B"]["switch_on"] is False
    assert state["B"]["occupants"] == 2

    # 结束第一场：B 仍被第二场占用，不恢复
    client.post(f"/api/v1/auditions/{a1['audition_id']}/end")
    state = _rack_state(client)
    assert state["B"]["switch_on"] is False and state["B"]["occupants"] == 1
    # A 是第一场独有，已恢复且不再占用
    assert state["A"]["held"] is False and state["A"]["switch_on"] is True

    # 最后一场释放后，B 恢复首次占用前的开关
    client.post(f"/api/v1/auditions/{a2['audition_id']}/end")
    state = _rack_state(client)
    assert state["B"]["switch_on"] is True and state["B"]["held"] is False


def test_shared_opposite_requirement_wholesale_rejected(client: TestClient) -> None:
    _seed(client)
    sheet_id = _issue(client)
    _rack(
        client,
        [
            {"channel_id": "A", "switch_on": True},
            {"channel_id": "B", "switch_on": True},
        ],
    )
    a1 = _start(client, sheet_id, "z1", "A")  # B 被静音占用

    # 同座区改听 B：要求 B 开，与占用相反 -> 整笔退回
    resp = client.post(
        "/api/v1/auditions",
        json={"sheet_id": sheet_id, "area_id": "z1", "listen_channel": "B"},
    )
    assert resp.status_code == 409, resp.text
    assert "B" in resp.json()["detail"]

    # 整笔退回：不产生新记录，原试听与机架状态不受影响
    assert len(client.get("/api/v1/auditions").json()) == 1
    state = _rack_state(client)
    assert state["B"]["switch_on"] is False and state["B"]["occupants"] == 1
    assert client.get(f"/api/v1/auditions/{a1['audition_id']}").json()[
        "status"
    ] == "started"


def test_delayed_receipt_waiting_occupies_and_disjoint_can_start(
    client: TestClient,
) -> None:
    _seed(client)
    sheet_id = _issue(client)
    _rack(
        client,
        [
            {"channel_id": "A", "switch_on": True},
            {"channel_id": "B", "switch_on": True, "behavior": "delay"},
            {"channel_id": "C", "switch_on": True},
            {"channel_id": "D", "switch_on": True},
            {"channel_id": "E", "switch_on": True},
        ],
    )

    # B 先切换再延后回执：试听等待中，但机架实际开关已切
    a1 = _start(client, sheet_id, "z1", "A")
    assert a1["status"] == "waiting"
    chans = {c["channel_id"]: c for c in a1["channels"]}
    assert chans["A"]["acked"] is True and chans["B"]["acked"] is False
    assert _rack_state(client)["B"]["switch_on"] is False  # 先切换

    # 等回执时，不共用音箱的试听仍可开测
    a2 = _start(client, sheet_id, "z3", "D")
    assert a2["status"] == "started"

    # 等待中的试听也占用线路：要求相反被整笔退回
    resp = client.post(
        "/api/v1/auditions",
        json={"sheet_id": sheet_id, "area_id": "z1", "listen_channel": "B"},
    )
    assert resp.status_code == 409
    # 要求相同可并行（z2 听 C 同样静音 B），并直接确认
    a3 = _start(client, sheet_id, "z2", "C")
    assert a3["status"] == "started"
    assert _rack_state(client)["B"]["occupants"] == 2

    # 延后回执送达：a1 两路确认，转为已开测
    resp = client.post("/api/v1/rack/channels/B/receipt")
    assert resp.status_code == 200, resp.text
    assert resp.json()["audition_id"] == a1["audition_id"]
    assert resp.json()["status"] == "started"
    assert resp.json()["started_at"] is not None
    # 同一路没有更多等待中的回执
    assert client.post("/api/v1/rack/channels/B/receipt").status_code == 404

    # a1 结束后 B 仍被 a3 占用；a3 结束后才恢复
    client.post(f"/api/v1/auditions/{a1['audition_id']}/end")
    assert _rack_state(client)["B"]["switch_on"] is False
    client.post(f"/api/v1/auditions/{a3['audition_id']}/end")
    assert _rack_state(client)["B"]["switch_on"] is True


def test_rack_reject_reports_failed_channel_and_restores_switched_one(
    client: TestClient,
) -> None:
    _seed(client)
    sheet_id = _issue(client)
    # A 初始为关：开测要先切到开；B 配置为拒绝
    _rack(
        client,
        [
            {"channel_id": "A", "switch_on": False},
            {"channel_id": "B", "switch_on": True, "behavior": "reject"},
        ],
    )

    resp = client.post(
        "/api/v1/auditions",
        json={"sheet_id": sheet_id, "area_id": "z1", "listen_channel": "A"},
    )
    assert resp.status_code == 200, resp.text  # 开测失败以状态回报
    body = resp.json()
    assert body["status"] == "failed"
    assert body["failed_channels"] == ["B"]  # 报出错线路

    # 一路已切换、另一路失败：A 随本次占用释放恢复为占用前的关
    state = _rack_state(client)
    assert state["A"]["switch_on"] is False and state["A"]["held"] is False
    assert state["B"]["switch_on"] is True and state["B"]["held"] is False

    # 失败记录可查，且为终态不能再结束
    got = client.get(f"/api/v1/auditions/{body['audition_id']}").json()
    assert got["status"] == "failed" and got["failed_channels"] == ["B"]
    assert client.post(
        f"/api/v1/auditions/{body['audition_id']}/end"
    ).status_code == 409


def test_delay_then_other_reject_restores_and_discards_pending(
    client: TestClient,
) -> None:
    _seed(client)
    sheet_id = _issue(client)
    # A 初始关、先切换再延后回执；B 拒绝
    _rack(
        client,
        [
            {"channel_id": "A", "switch_on": False, "behavior": "delay"},
            {"channel_id": "B", "switch_on": True, "behavior": "reject"},
        ],
    )
    resp = client.post(
        "/api/v1/auditions",
        json={"sheet_id": sheet_id, "area_id": "z1", "listen_channel": "A"},
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "failed"
    assert resp.json()["failed_channels"] == ["B"]

    # A 已切换的开关被恢复；挂起的回执随失败作废
    assert _rack_state(client)["A"]["switch_on"] is False
    assert client.post("/api/v1/rack/channels/A/receipt").status_code == 404


def test_audition_requires_issued_sheet_and_area_in_issued_version(
    client: TestClient,
) -> None:
    v1 = _seed(client)

    # 未签发的 stale 单不能试听
    client.post("/api/v1/corrections", json={"note": "换版"})
    stale = client.post(
        "/api/v1/sheets/issue", json={"expected_version": v1}
    ).json()
    assert stale["status"] == "stale"
    resp = client.post(
        "/api/v1/auditions",
        json={
            "sheet_id": stale["sheet_id"],
            "area_id": "z1",
            "listen_channel": "A",
        },
    )
    assert resp.status_code == 409

    # 无解单也不能试听
    v3 = client.post(
        "/api/v1/corrections",
        json={
            "channels": [{"channel_id": "A", "delay_cap_ms": 5}],
            "areas": [
                {
                    "area_id": "z-bad",
                    "front_channel": "A",
                    "rear_channel": "B",
                    "diff_low_ms": 40,
                    "diff_high_ms": 50,
                    "tolerance_ms": 5,
                }
            ],
        },
    ).json()["version"]
    inf = client.post(
        "/api/v1/sheets/issue", json={"expected_version": v3}
    ).json()
    assert inf["status"] == "infeasible"
    resp = client.post(
        "/api/v1/auditions",
        json={
            "sheet_id": inf["sheet_id"],
            "area_id": "z1",
            "listen_channel": "A",
        },
    )
    assert resp.status_code == 409

    # 清掉无解座区后再签发一张可用的单
    client.post(
        "/api/v1/corrections",
        json={
            "channels": [{"channel_id": "A", "delay_cap_ms": 100}],
            "remove_areas": ["z-bad"],
        },
    )
    sheet_id = _issue(client)
    # 单号不存在 / 座区不在签发时的测量里 / 要听的路不在座区两路中
    assert (
        client.post(
            "/api/v1/auditions",
            json={"sheet_id": "nope", "area_id": "z1", "listen_channel": "A"},
        ).status_code
        == 404
    )
    assert (
        client.post(
            "/api/v1/auditions",
            json={
                "sheet_id": sheet_id,
                "area_id": "no-such-area",
                "listen_channel": "A",
            },
        ).status_code
        == 404
    )
    assert (
        client.post(
            "/api/v1/auditions",
            json={"sheet_id": sheet_id, "area_id": "z1", "listen_channel": "C"},
        ).status_code
        == 400
    )


def test_audition_uses_measurements_from_issuance_version(
    client: TestClient,
) -> None:
    v1 = _seed(client)
    sheet_id = _issue(client)  # 按 v1 签发，z1 = A/B

    # 之后测量换版：z1 改成 C/D 两路
    client.post(
        "/api/v1/corrections",
        json={
            "areas": [
                {
                    "area_id": "z1",
                    "front_channel": "C",
                    "rear_channel": "D",
                    "diff_low_ms": 0,
                    "diff_high_ms": 1,
                    "tolerance_ms": 2,
                }
            ],
            "note": "z1 改接线",
        },
    )

    # 试听仍按签发时的测量找另一路：听 A 则静音 B（而非新版的 D）
    a = _start(client, sheet_id, "z1", "A")
    assert a["mute_channel"] == "B"
    assert a["measured_version"] == v1


def test_rack_config_cannot_flip_held_channel(client: TestClient) -> None:
    _seed(client)
    sheet_id = _issue(client)
    _rack(
        client,
        [
            {"channel_id": "A", "switch_on": True},
            {"channel_id": "B", "switch_on": True},
        ],
    )
    _start(client, sheet_id, "z1", "A")  # B 被静音占用

    # 占用中的线路不允许从配置接口改动开关
    resp = client.put(
        "/api/v1/rack/channels",
        json={"channels": [{"channel_id": "B", "switch_on": True}]},
    )
    assert resp.status_code == 409

    # 开关不变仅改行为是允许的
    resp = client.put(
        "/api/v1/rack/channels",
        json={
            "channels": [
                {"channel_id": "B", "switch_on": False, "behavior": "delay"}
            ]
        },
    )
    assert resp.status_code == 200
    assert _rack_state(client)["B"]["behavior"] == "delay"


def test_end_unknown_audition_and_double_end(client: TestClient) -> None:
    _seed(client)
    sheet_id = _issue(client)
    a = _start(client, sheet_id, "z1", "A")
    assert client.post("/api/v1/auditions/nope/end").status_code == 404
    assert client.post(f"/api/v1/auditions/{a['audition_id']}/end").status_code == 200
    # 已结束是终态，不能重复结束
    assert (
        client.post(f"/api/v1/auditions/{a['audition_id']}/end").status_code
        == 409
    )
