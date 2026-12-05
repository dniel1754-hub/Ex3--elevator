import os

import pytest

from conftest import DATA, make_config_dict
from pc.config_loader import (
    ConfigLoader,
    ContractError,
    ContractValidator,
    OUTPUT_HEADER,
    read_output_csv,
    read_requests_csv,
)
from pc.generator import RequestGenerator, SCENARIOS
from pc.simulator import DESSimulator, read_trace_jsonl
from shared.allocator import FCFSAllocator, SCANAllocator, SmartElevatorAllocator
from shared.models import Request


# ---------------- RequestGenerator ----------------
@pytest.mark.parametrize("scenario", SCENARIOS)
def test_generator_all_scenarios_valid(ariel_config, scenario):
    gen = RequestGenerator(ariel_config)
    reqs = gen.generate(num_requests=80, duration_s=300.0, scenario=scenario)
    assert len(reqs) == 80
    assert ContractValidator.request_errors(reqs, ariel_config, check_sorted=True) == []
    assert all(0.0 <= r.time_s <= 300.0 for r in reqs)


def test_generator_deterministic_and_csv(ariel_config, tmp_path):
    p = tmp_path / "requests.csv"
    r1 = RequestGenerator(ariel_config).generate_to_csv(str(p), num_requests=50, duration_s=200.0)
    r2 = RequestGenerator(ariel_config).generate(num_requests=50, duration_s=200.0)
    assert [r.to_dict() for r in r1] == [r.to_dict() for r in r2]
    loaded = read_requests_csv(str(p))
    assert [r.to_dict() for r in loaded] == [r.to_dict() for r in r1]


def test_generator_auto_metadata_inference(config_factory):
    assert RequestGenerator(config_factory(building_type="office")).resolve_scenario("auto") == "morning_rush"
    assert RequestGenerator(config_factory(building_type="residential")).resolve_scenario("auto") == "evening_rush"
    assert RequestGenerator(config_factory(building_type="hotel")).resolve_scenario("auto") == "interfloor"
    assert RequestGenerator(config_factory(building_type="hospital")).resolve_scenario("auto") == "conference_hotspot"
    assert RequestGenerator(config_factory(building_type="mixed")).resolve_scenario("auto") == "uniform"


def test_generator_morning_and_hotspot_skew(ariel_config):
    gen = RequestGenerator(ariel_config, seed=123)
    morning = gen.generate(num_requests=200, duration_s=400.0, scenario="morning_rush")
    from_lobby_or_base = sum(1 for r in morning if r.src <= 0 and r.dst > r.src)
    assert from_lobby_or_base > 110  # strong up-peak skew

    hot_f = 12
    conf = gen.generate(num_requests=200, duration_s=400.0, scenario="conference_hotspot", hotspot_floor=hot_f)
    touching_hot = sum(1 for r in conf if r.src == hot_f or r.dst == hot_f)
    assert touching_hot > 100


def test_generator_respects_split_shaft_reachability():
    d = make_config_dict(m=2, lo=0, hi=10)
    d["building"]["elevators"][0]["floors"] = {"min": 0, "max": 5}
    d["building"]["elevators"][1]["floors"] = [0, 6, 7, 8, 9, 10]
    cfg = ConfigLoader.load(d)
    reqs = RequestGenerator(cfg).generate(num_requests=100, duration_s=300.0, scenario="uniform")
    assert ContractValidator.request_errors(reqs, cfg) == []
    for r in reqs:
        assert not (1 <= r.src <= 5 and 6 <= r.dst <= 10)
        assert not (6 <= r.src <= 10 and 1 <= r.dst <= 5)


def test_generator_zero_requests_and_bad_scenario(ariel_config):
    gen = RequestGenerator(ariel_config)
    assert gen.generate(num_requests=0) == []
    with pytest.raises(ValueError):
        gen.generate(10, scenario="mars_rush")
    with pytest.raises(ContractError):
        gen.generate(10, scenario="conference_hotspot", hotspot_floor=99)


# ---------------- DESSimulator ----------------
@pytest.mark.parametrize("alloc_cls", [FCFSAllocator, SCANAllocator, SmartElevatorAllocator])
def test_simulator_invariants_and_csv_trace(ariel_config, alloc_cls, tmp_path):
    reqs = RequestGenerator(ariel_config).generate(num_requests=60, duration_s=240.0, scenario="morning_rush")
    out_csv = tmp_path / "output.csv"
    trace_path = tmp_path / "trace.jsonl"
    sim = DESSimulator(ariel_config, alloc_cls(), reqs, record_trace=True)
    res = sim.run(output_csv_path=str(out_csv), trace_jsonl_path=str(trace_path))

    header, rows = read_output_csv(str(out_csv))
    assert header == OUTPUT_HEADER
    assert ContractValidator.output_errors(rows, reqs, ariel_config, header=header) == []
    assert res.metrics["num_served"] == 60
    assert res.metrics["avg_total_time_s"] >= res.metrics["avg_wait_time_s"] >= 0

    trace = read_trace_jsonl(str(trace_path))
    assert trace[0]["type"] == "META"
    assert any(ev["type"] == "MOVE" for ev in trace)
    assert any(ev["type"] == "ASSIGN" for ev in trace)


def test_simulator_reproducible_with_same_seed(ariel_config):
    reqs = RequestGenerator(ariel_config).generate(num_requests=40, duration_s=180.0, scenario="uniform")
    r1 = DESSimulator(ariel_config, SCANAllocator(), reqs).run()
    r2 = DESSimulator(ariel_config, SCANAllocator(), reqs).run()
    assert r1.output_rows == r2.output_rows
    assert r1.sync_counts == r2.sync_counts


def test_simulator_zero_requests(ariel_config):
    res = DESSimulator(ariel_config, SmartElevatorAllocator(), []).run()
    assert res.output_rows == []
    assert res.metrics["num_served"] == 0
    assert res.metrics["total_stops"] == 0


def test_simulator_full_elevator_retry_and_sync(config_factory):
    # Tiny single elevator holding only 2 persons; 7 simultaneous calls at floor 0 -> must trigger retries.
    cfg = config_factory(m=1, lo=0, hi=10, persons=2, seed=9)
    reqs = [Request(f"R{i}", 0.0, 0, 5 + (i % 4)) for i in range(1, 8)]
    sim = DESSimulator(cfg, SmartElevatorAllocator(), reqs)
    res = sim.run()

    assert res.retries >= 1
    assert res.sync_counts["full_car"] >= 1
    assert any("_retry" in r["request_id"] for r in res.output_rows)
    assert ContractValidator.output_errors(res.output_rows, reqs, cfg) == []
    assert res.metrics["num_served"] == 7


def test_simulator_smart_event_driven_sync_drift_and_idle(ariel_config):
    reqs = RequestGenerator(ariel_config).generate(num_requests=35, duration_s=200.0, scenario="uniform")
    sim_tight = DESSimulator(ariel_config, SmartElevatorAllocator(), reqs, drift_threshold_s=0.05)
    sim_loose = DESSimulator(ariel_config, SmartElevatorAllocator(), reqs, drift_threshold_s=100.0)
    r_tight = sim_tight.run()
    r_loose = sim_loose.run()
    assert r_tight.sync_counts["idle"] >= 1
    assert r_loose.sync_counts["drift"] == 0
    assert r_tight.sync_counts["drift"] >= r_loose.sync_counts["drift"]


def test_simulator_stochastic_door_sensor(ariel_config):
    reqs = RequestGenerator(ariel_config).generate(num_requests=30, duration_s=180.0, scenario="uniform")
    base = DESSimulator(ariel_config, SmartElevatorAllocator(), reqs, enable_door_sensor=False).run()
    blocked = DESSimulator(
        ariel_config,
        SmartElevatorAllocator(),
        reqs,
        enable_door_sensor=True,
        door_obstruction_prob=0.5,
        door_obstruction_min_s=4.0,
        door_obstruction_max_s=6.0,
    ).run()
    assert base.sync_counts["obstruction"] == 0
    assert blocked.sync_counts["obstruction"] >= 1
    assert blocked.sync_counts["obstruction_cleared"] == blocked.sync_counts["obstruction"]
    assert ContractValidator.output_errors(blocked.output_rows, reqs, ariel_config) == []
    assert blocked.metrics["avg_total_time_s"] > base.metrics["avg_total_time_s"]


def test_simulator_manual_block_door_and_step(config_factory):
    cfg = config_factory(m=2, lo=0, hi=10, seed=5)
    reqs = [Request("R1", 0.0, 0, 6), Request("R2", 1.0, 0, 7)]
    sim = DESSimulator(cfg, SmartElevatorAllocator(), reqs)
    # Block E1 while idle at t=0 -> should push obstruction sync & divert calls to E2
    info = sim.block_door("E1", duration_s=15.0)
    assert info["mode"] == "immediate_idle"
    assert sim.sync_counts["obstruction"] == 1

    while sim.has_pending_events():
        sim.step()
    assert sim.sync_counts["obstruction_cleared"] == 1
    assert ContractValidator.output_errors(sim.output_rows, reqs, cfg) == []
    r1_assign = next(r for r in sim.output_rows if r["request_id"] == "R1" and r["event"] == "ASSIGN")
    assert r1_assign["elevator_id"] == "E2"


def test_simulator_flexible_legacy_config():
    cfg = ConfigLoader.load(os.path.join(DATA, "ariel_legacy_flexible.json"), strict=False)
    reqs = RequestGenerator(cfg, seed=11).generate(num_requests=25, duration_s=180.0, scenario="uniform")
    res = DESSimulator(cfg, SmartElevatorAllocator(), reqs).run()
    assert ContractValidator.output_errors(res.output_rows, reqs, cfg) == []
    assert res.metrics["num_served"] == 25


def test_simulator_weight_limit_enforced_with_retries():
    cfg = ConfigLoader.load(
        {
            "seed": 3,
            "building": {
                "name": "Weight Tower",
                "floors": {"min": -2, "max": 10},
                "elevators": [
                    {
                        "id": "W1",
                        "floors": {"min": -2, "max": 10},
                        "initial_floor": 0,
                        "max_weight_kg": 160.0,  # fits at most 2 x 75kg pax despite max_persons=10
                        "max_persons": 10,
                        "door_open_s": 1.5,
                        "door_close_s": 1.5,
                        "max_speed_floors_per_s": 2.0,
                        "acceleration_floors_per_s2": 1.0,
                        "boarding_time_s": {"mean": 1.0, "std": 0.2, "min": 0.3},
                    }
                ],
            },
        }
    )
    reqs = [Request(f"W{i}", 0.0, 0, 4 + (i % 5)) for i in range(1, 9)]
    res = DESSimulator(cfg, SmartElevatorAllocator(), reqs, record_trace=True).run()
    assert res.retries >= 1
    assert all(ev.get("persons", 0) <= 2 for ev in res.trace)
    assert ContractValidator.output_errors(res.output_rows, reqs, cfg) == []


def test_simulator_manual_block_door_while_moving(config_factory):
    cfg = config_factory(m=1, lo=0, hi=15, seed=1)
    reqs = [Request("M1", 0.0, 10, 0)]
    sim = DESSimulator(cfg, SmartElevatorAllocator(), reqs)
    sim.advance_to(1.0)  # E1 is mid-flight toward floor 10
    assert sim.elevators["E1"].status == "MOVING"
    info = sim.block_door("E1", duration_s=6.0)
    assert info["mode"] == "armed_next_stop"
    res = sim.run()
    assert res.sync_counts["obstruction"] == 1
    assert res.sync_counts["obstruction_cleared"] == 1
    assert ContractValidator.output_errors(res.output_rows, reqs, cfg) == []
