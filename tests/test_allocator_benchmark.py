import ast
import os
import pathlib

import pytest

from conftest import DATA, ROOT, make_config_dict
from pc.benchmark import (
    format_benchmark_markdown,
    run_benchmark_on_requests,
    run_multi_scenario_benchmark,
)
from pc.config_loader import ConfigLoader, ContractValidator, load_algo_params
from pc.generator import RequestGenerator
from pc.simulator import DESSimulator
from shared.allocator import (
    AlgoParams,
    HotspotDetector,
    Pax,
    SmartElevatorAllocator,
)
from shared.models import ElevatorState, Request


# ---------------- MicroPython purity check ----------------
def test_shared_has_only_micropython_compatible_imports():
    allowed = {"math", "json", "shared"}
    shared_dir = pathlib.Path(ROOT) / "shared"
    py_files = sorted(shared_dir.glob("*.py"))
    assert len(py_files) >= 4
    for p in py_files:
        tree = ast.parse(p.read_text(encoding="utf-8"), filename=str(p))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    assert top in allowed, f"Forbidden import {alias.name!r} in {p.name}"
            elif isinstance(node, ast.ImportFrom):
                if node.module:
                    top = node.module.split(".")[0]
                    assert top in allowed, f"Forbidden from-import {node.module!r} in {p.name}"
            elif isinstance(node, ast.ClassDef):
                has_slots = any(
                    isinstance(st, ast.Assign)
                    and any(isinstance(t, ast.Name) and t.id == "__slots__" for t in st.targets)
                    for st in node.body
                )
                assert has_slots, f"Class {node.name} in shared/{p.name} must define __slots__ for ESP32 RAM"


# ---------------- AlgoParams ----------------
def test_algo_params_load_and_validation():
    p = load_algo_params(os.path.join(DATA, "algo_config.json"))
    assert p.alpha == pytest.approx(1.5)
    assert p.beta == pytest.approx(0.1)
    assert p.t_max_s == pytest.approx(60.0)
    assert p.m_sla == pytest.approx(1000.0)
    assert p.c_zone == pytest.approx(500.0)
    assert p.gamma_min == pytest.approx(0.0)
    assert p.gamma_max == pytest.approx(2.0)

    with pytest.raises(ValueError):
        AlgoParams(c_zone=1000.0, m_sla=1000.0)
    with pytest.raises(ValueError):
        AlgoParams(nonexistent_key=1)


# ---------------- Fleet sizes & bursts ----------------
@pytest.mark.parametrize("m", [1, 2, 10])
def test_smart_allocator_fleet_sizes(config_factory, m):
    cfg = config_factory(m=m, lo=-2, hi=18, seed=10 + m)
    reqs = RequestGenerator(cfg).generate(num_requests=45, duration_s=200.0, scenario="morning_rush")
    alloc = SmartElevatorAllocator()
    res = DESSimulator(cfg, alloc, reqs, enable_idle_parking=True).run()
    assert ContractValidator.output_errors(res.output_rows, reqs, cfg) == []
    assert res.metrics["num_served"] == 45
    if m == 1:
        assert alloc.dedication == {}


def test_smart_allocator_burst_50_simultaneous_requests(ariel_config):
    reqs = [Request(f"B{i}", 0.0, 0, 1 + (i % 20)) for i in range(1, 51)]
    res = DESSimulator(ariel_config, SmartElevatorAllocator(), reqs).run()
    assert ContractValidator.output_errors(res.output_rows, reqs, ariel_config) == []
    assert res.metrics["num_served"] == 50


def test_simultaneous_aging_order():
    alloc = SmartElevatorAllocator(AlgoParams(beta=0.1))
    # Simulate R1 originally arrived at t=0 (now retrying at t=30), R2 newly arrived at t=30
    alloc._orig_time["R1"] = 0.0
    r_new = Request("R2", 30.0, 0, 5)
    r_old = Request("R1_retry1", 30.0, 0, 5)
    ordered = alloc.order_requests([r_new, r_old], now=30.0)
    assert ordered[0].request_id == "R1_retry1"


# ---------------- Fairness, Grouping & Anti-Starvation ----------------
def test_group_consolidation_same_destination(config_factory):
    # Two idle cars at floor 0. Send group going to 12 to E1; another going to 12
    # while traffic is active should naturally group onto the same car rather than
    # duplicating the exact stop when load rises, while a distant floor splits.
    cfg = config_factory(m=2, lo=0, hi=20, seed=1)
    alloc = SmartElevatorAllocator(AlgoParams(gamma_min=1.0, gamma_max=2.0))
    alloc.init(cfg)
    r1 = alloc.allocate(Request("R1", 0.0, 0, 12))
    r2 = alloc.allocate(Request("R2", 0.1, 0, 12))
    assert r1.elevator_id == r2.elevator_id


def test_convex_penalty_and_sla_anti_starvation():
    alloc = SmartElevatorAllocator(AlgoParams(alpha=1.5, t_max_s=60.0, m_sla=1000.0))
    # Excess delay removes direct trip duration bias: short & long trips with equal
    # excess delay receive identical cost.
    short_cost = alloc._j(t_orig=0.0, t_pick=10.0, t_drop=15.0, t_direct=5.0)
    long_cost = alloc._j(t_orig=0.0, t_pick=10.0, t_drop=45.0, t_direct=35.0)
    assert short_cost == pytest.approx(long_cost)

    # Convexity: adding +5s to a passenger delayed by 40s hurts much more than +5s to a fresh one
    delta_fresh = alloc._j(0, 5, 10, 0) - alloc._j(0, 5, 5, 0)
    delta_waiting = alloc._j(0, 40, 45, 0) - alloc._j(0, 40, 40, 0)
    assert delta_waiting > delta_fresh * 2.0

    # SLA threshold triggers huge penalty once wait > t_max_s
    before_sla = alloc._j(0, 60.0, 65.0, 5.0)
    after_sla = alloc._j(0, 62.0, 67.0, 5.0)
    assert after_sla - before_sla > 2000.0


def test_load_adaptive_gamma(config_factory):
    cfg = config_factory(m=4, lo=0, hi=10)
    alloc = SmartElevatorAllocator(AlgoParams(gamma_min=0.0, gamma_max=2.0))
    alloc.init(cfg)
    assert alloc.rho() == pytest.approx(0.0)
    assert alloc.gamma(alloc.rho()) == pytest.approx(0.0)
    alloc.allocate(Request("R1", 0.0, 0, 8))
    assert alloc.rho() == pytest.approx(0.25)
    assert alloc.gamma(alloc.rho()) == pytest.approx(0.5)


# ---------------- Hotspot Soft Dedication & SLA Override ----------------
def test_hotspot_detector_rolling_window():
    hd = HotspotDetector(window_s=60.0, ratio=0.4, min_calls=5)
    for i in range(4):
        hd.record(float(i), 0, 5 + i)
    assert hd.hotspots() == []  # count < 5
    hd.record(4.0, 0, 9)
    hs = hd.hotspots()
    assert hs and hs[0][0] == 0 and hs[0][1] == 5
    # After window expires, old events are pruned
    hd.record(100.0, 3, 7)
    assert hd.hotspots() == []


def test_hotspot_dedication_never_starves_exclusive_floors():
    # E1 serves 0..10, E2 serves ONLY 0..5. Floors 6..10 are exclusive to E1!
    # Therefore E1 MUST NEVER be dedicated to hotspot floor 0; only E2 may be dedicated.
    d = make_config_dict(m=2, lo=0, hi=10)
    d["building"]["elevators"][0]["floors"] = {"min": 0, "max": 10}
    d["building"]["elevators"][1]["floors"] = {"min": 0, "max": 5}
    cfg = ConfigLoader.load(d)
    alloc = SmartElevatorAllocator()
    alloc.init(cfg)
    for i in range(8):
        alloc.allocate(Request(f"H{i}", float(i), 0, 3))
    assert "E1" not in alloc.dedication
    assert alloc.dedication.get("E2") == 0


def test_hotspot_soft_dedication_and_sla_override(config_factory):
    cfg = config_factory(m=2, lo=0, hi=20, seed=2)
    params = AlgoParams(t_max_s=20.0, m_sla=1000.0, c_zone=500.0, hotspot_min_calls=5)
    alloc = SmartElevatorAllocator(params)
    alloc.init(cfg)
    # Trigger hotspot at floor 0
    for i in range(6):
        alloc.hotspots.record(float(i), 0, 10)
    alloc._update_dedication()
    assert len(alloc.dedication) == 1
    ded_id = next(iter(alloc.dedication))
    gen_id = "E2" if ded_id == "E1" else "E1"

    # Normal external call (5 -> 8) when both cars are free: P_zone pushes it to non-dedicated car
    resp_normal = alloc.allocate(Request("N1", 6.0, 5, 8))
    assert resp_normal.elevator_id == gen_id

    # Now overload the non-dedicated car so taking a new call violates SLA by > 1s (> 1000 > c_zone=500)
    tr_gen = alloc.trackers[gen_id]
    for k in range(8):
        tr_gen.add(Pax(f"LOAD{k}", 6.0, 12 + (k % 8), 1, 75.0, 6.0, 6.0))
    # Fresh external request whose SLA will be breached if queued on overloaded gen_id,
    # while dedicated car ded_id is idle right nearby at floor 0!
    alloc.trackers[ded_id].s.waiting.clear()
    alloc.trackers[ded_id].s.onboard.clear()
    alloc.trackers[ded_id].s.persons = 0
    resp_rescue = alloc.allocate(Request("RESCUE", 7.0, 2, 4))
    assert resp_rescue.elevator_id == ded_id


# ---------------- Idle Parking ----------------
def test_idle_parking_spread_and_express_snap(ariel_config):
    alloc = SmartElevatorAllocator()
    alloc.init(ariel_config)
    # With no active hotspots, every parked floor must be valid for that car's FloorSet!
    targets = {}
    for e in ariel_config.building.elevators:
        pf = alloc.get_parking_floor(e.id, time_s=10.0)
        assert pf is not None
        assert e.serves(pf), f"Parking floor {pf} invalid for {e.id}"
        targets[e.id] = pf
    # Express car E4 only serves [0, 10..20], never 1..9
    assert targets["E4"] == 0 or 10 <= targets["E4"] <= 20

    # Evenly spaced formula check on homogeneous M=3 building [0, 12]
    d = make_config_dict(m=3, lo=0, hi=12)
    cfg3 = ConfigLoader.load(d)
    a3 = SmartElevatorAllocator()
    a3.init(cfg3)
    # Expected midpoints: round(0 + 1/6*12)=2, round(0 + 3/6*12)=6, round(0 + 5/6*12)=10
    p_set = {a3.get_parking_floor(f"E{i}", 10.0) for i in (1, 2, 3)}
    assert p_set == {2, 6, 10}


def test_idle_parking_hotspot_car_parks_at_hotspot(config_factory):
    cfg = config_factory(m=2, lo=0, hi=20)
    alloc = SmartElevatorAllocator()
    alloc.init(cfg)
    for i in range(6):
        alloc.hotspots.record(float(i), 12, 0 if i % 2 == 0 else 4)
    alloc._update_dedication()
    assert len(alloc.dedication) == 1
    ded_id = next(iter(alloc.dedication))
    assert alloc.dedication[ded_id] == 12
    assert alloc.get_parking_floor(ded_id, 10.0) == 12


# ---------------- Benchmarks ----------------
@pytest.mark.parametrize("scenario", ["morning_rush", "conference_hotspot"])
def test_smart_outperforms_fcfs_across_key_scenarios(ariel_config, scenario):
    reqs = RequestGenerator(ariel_config).generate(num_requests=100, duration_s=300.0, scenario=scenario)
    rep = run_benchmark_on_requests(ariel_config, reqs, scenario_label=scenario)
    smart = rep["results"]["smart"]
    fcfs = rep["results"]["fcfs"]
    assert smart["avg_total_time_s"] < fcfs["avg_total_time_s"]
    assert smart["avg_wait_time_s"] < fcfs["avg_wait_time_s"]
    assert rep["comparisons"]["smart_vs_fcfs"]["avg_total_time_reduction_pct"] > 20.0

    # Also verify under identical LOOK car controllers (apples-to-apples allocator brain test)
    rep_look = run_benchmark_on_requests(
        ariel_config, reqs, algorithms=("smart", "fcfs"), routing_mode="look", scenario_label=scenario
    )
    assert rep_look["results"]["smart"]["avg_total_time_s"] < rep_look["results"]["fcfs"]["avg_total_time_s"]


def test_multi_scenario_benchmark_and_markdown(ariel_config, tmp_path):
    report = run_multi_scenario_benchmark(
        ariel_config,
        scenarios=("morning_rush", "uniform", "conference_hotspot"),
        num_requests=50,
        duration_s=200.0,
    )
    assert len(report["scenarios"]) == 3
    md = format_benchmark_markdown(report)
    assert "Ariel Tower" in md and "SMART" in md and "FCFS" in md and "SCAN" in md
