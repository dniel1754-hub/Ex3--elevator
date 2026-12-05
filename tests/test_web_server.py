import copy

from fastapi.testclient import TestClient

from pc.config_loader import output_rows_to_csv_text
from pc.generator import RequestGenerator
from pc.simulator import DESSimulator
from pc.web_server import create_app
from shared.allocator import SmartElevatorAllocator


def _client():
    return TestClient(create_app())


def test_index_and_health_and_datasets():
    client = _client()
    r = client.get("/")
    assert r.status_code == 200
    assert "Smart Elevator Control Center" in r.text

    h = client.get("/api/health").json()
    assert h["status"] == "ok"
    assert "morning_rush" in h["scenarios"]

    ds = client.get("/api/datasets").json()
    names = [c["name"] for c in ds["configs"]]
    assert "example.config.json" in names
    assert "ariel_legacy_flexible.json" in names


def test_validate_endpoint(ariel_dict):
    client = _client()
    ok = client.post("/api/validate", json={"config_json": ariel_dict, "strict": True}).json()
    assert ok["valid"] is True and ok["contract_strict_valid"] is True

    bad = copy.deepcopy(ariel_dict)
    bad["extra_param"] = 123
    res = client.post("/api/validate", json={"config_json": bad, "strict": True}).json()
    assert res["valid"] is False
    assert any("additional property" in e for e in res["errors"])


def test_replay_quick_generate_with_trace():
    client = _client()
    r = client.post(
        "/api/replay/load",
        json={
            "config_name": "example.config.json",
            "algorithm": "smart",
            "scenario": "morning_rush",
            "num_requests": 20,
            "duration_s": 90.0,
        },
    )
    assert r.status_code == 200
    body = r.json()
    assert body["has_trace"] is True
    assert body["metrics"]["num_served"] == 20
    assert body["contract_warnings"] == []
    assert set(body["intervals"].keys()) == {"E1", "E2", "E3", "E4"}


def test_replay_reconstruct_from_output_csv_only(ariel_config, ariel_dict):
    reqs = RequestGenerator(ariel_config).generate(num_requests=15, duration_s=80.0, scenario="uniform")
    sim_res = DESSimulator(ariel_config, SmartElevatorAllocator(), reqs).run()
    csv_text = output_rows_to_csv_text(sim_res.output_rows)

    client = _client()
    r = client.post(
        "/api/replay/load",
        json={"config_json": ariel_dict, "output_csv": csv_text, "strict": True},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["has_trace"] is False
    assert body["metrics"]["num_served"] == 15
    assert body["contract_warnings"] == []
    # Reconstructed kinematic motion legs exist
    total_moves = sum(
        1 for ivs in body["intervals"].values() for iv in ivs if iv["kind"] == "move" and iv.get("motion")
    )
    assert total_moves > 0


def test_benchmark_endpoint_single_and_multi():
    client = _client()
    r = client.post(
        "/api/benchmark",
        json={
            "config_name": "example.config.json",
            "scenario": "morning_rush",
            "num_requests": 35,
            "duration_s": 140.0,
        },
    )
    assert r.status_code == 200
    b = r.json()
    assert set(b["results"].keys()) == {"smart", "scan", "fcfs"}
    assert "markdown" in b and "SMART" in b["markdown"]
    assert b["results"]["smart"]["avg_total_time_s"] < b["results"]["fcfs"]["avg_total_time_s"]

    r2 = client.post(
        "/api/benchmark",
        json={
            "config_name": "example.config.json",
            "multi_scenario": True,
            "scenarios": ["morning_rush", "conference_hotspot"],
            "num_requests": 25,
            "duration_s": 120.0,
        },
    )
    assert r2.status_code == 200
    assert len(r2.json()["scenarios"]) == 2


def test_replay_saved_output_and_trace():
    client = _client()
    r = client.post(
        "/api/replay/load",
        json={
            "config_name": "example.config.json",
            "output_name": "output_smart.csv",
            "trace_name": "trace_smart.jsonl",
        },
    )
    assert r.status_code == 200
    body = r.json()
    assert body["has_trace"] is True
    assert body["metrics"]["num_served"] == 120
    assert body["contract_warnings"] == []


def test_path_traversal_blocked():
    client = _client()
    r = client.post("/api/replay/load", json={"config_name": "../pytest.ini"})
    assert r.status_code == 400


def test_live_websocket_step_block_door_and_inject():
    client = _client()
    with client.websocket_connect("/ws/live") as ws:
        ws.send_json(
            {
                "action": "start",
                "config_name": "example.config.json",
                "allocator": "smart",
                "scenario": "uniform",
                "num_requests": 4,
                "duration_s": 30.0,
                "start_paused": True,
            }
        )
        started = ws.receive_json()
        assert started["type"] == "started"
        assert started["building"]["name"] == "Ariel Tower"

        init_state = ws.receive_json()
        assert init_state["type"] == "state"

        # Manually block E1 door
        ws.send_json({"action": "block_door", "elevator_id": "E1", "duration_s": 8.0})
        blk_state = ws.receive_json()
        assert blk_state["type"] == "state"
        assert blk_state["snapshot"]["sync_counts"]["obstruction"] == 1
        e1 = next(e for e in blk_state["snapshot"]["elevators"] if e["id"] == "E1")
        assert e1["status"] == "BLOCKED"

        # Inject a live call at t=0
        ws.send_json({"action": "inject_call", "src": 0, "dst": 15})
        inj_state = ws.receive_json()
        assert inj_state["type"] == "state"
        assert inj_state["snapshot"]["metrics"]["num_requests"] == 5

        # Stop cleanly and verify output_csv exported
        ws.send_json({"action": "stop"})
        fin = ws.receive_json()
        assert fin["type"] == "finished"
        assert fin["output_csv"].startswith("request_id,time_s,src,dst,elevator_id,event,floor")
