"""Multi-scenario benchmark runner comparing Smart, SCAN, and FCFS allocators."""

from __future__ import annotations

import json
from typing import Any, Iterable, Optional

from pc.config_loader import ContractValidator
from pc.generator import RequestGenerator
from pc.simulator import DESSimulator
from shared.allocator import AlgoParams, make_allocator
from shared.models import Request, SimulationConfig

DEFAULT_ALGORITHMS = ("smart", "scan", "fcfs")
DEFAULT_SCENARIOS = (
    "morning_rush",
    "evening_rush",
    "interfloor",
    "conference_hotspot",
    "uniform",
)


def _pct_improvement(baseline: float, candidate: float) -> float:
    if baseline <= 1e-9:
        return 0.0
    return round((baseline - candidate) / baseline * 100.0, 2)


def run_benchmark_on_requests(
    config: SimulationConfig,
    requests: list[Request],
    *,
    algorithms: Iterable[str] = DEFAULT_ALGORITHMS,
    algo_params: Optional[AlgoParams] = None,
    enable_idle_parking: bool = False,
    enable_door_sensor: bool = False,
    routing_mode: str = "auto",
    drift_threshold_s: float = 0.25,
    validate_outputs: bool = True,
    scenario_label: str = "custom",
) -> dict[str, Any]:
    """Run multiple allocators side-by-side on the exact same config & requests."""
    alg_list = [a.lower() for a in algorithms]
    results: dict[str, Any] = {}
    for alg in alg_list:
        params = AlgoParams.from_dict(algo_params.to_dict()) if algo_params else AlgoParams()
        allocator = make_allocator(alg, params=params)
        sim = DESSimulator(
            config,
            allocator,
            requests,
            drift_threshold_s=drift_threshold_s,
            enable_idle_parking=enable_idle_parking,
            enable_door_sensor=enable_door_sensor,
            routing_mode=routing_mode,
        )
        res = sim.run()
        if validate_outputs:
            errs = ContractValidator.output_errors(res.output_rows, requests, config)
            if errs:
                raise AssertionError("Invariant failure for %s: %s" % (alg, errs[:5]))
        entry = dict(res.metrics)
        entry["algorithm"] = alg
        entry["routing_mode"] = sim.routing_mode
        entry["wall_time_s"] = res.wall_time_s
        entry["total_events"] = res.total_events
        results[alg] = entry

    comparisons: dict[str, Any] = {}
    if "smart" in results:
        sm = results["smart"]
        for ref in ("fcfs", "scan"):
            if ref in results:
                rf = results[ref]
                comparisons["smart_vs_" + ref] = {
                    "avg_total_time_reduction_pct": _pct_improvement(
                        rf["avg_total_time_s"], sm["avg_total_time_s"]
                    ),
                    "avg_wait_time_reduction_pct": _pct_improvement(
                        rf["avg_wait_time_s"], sm["avg_wait_time_s"]
                    ),
                    "p95_wait_time_reduction_pct": _pct_improvement(
                        rf["p95_wait_time_s"], sm["p95_wait_time_s"]
                    ),
                    "max_wait_time_reduction_pct": _pct_improvement(
                        rf["max_wait_time_s"], sm["max_wait_time_s"]
                    ),
                    "total_stops_reduction_pct": _pct_improvement(
                        float(rf["total_stops"]), float(sm["total_stops"])
                    ),
                }

    return {
        "scenario": scenario_label,
        "building": config.building.name,
        "elevators": len(config.building.elevators),
        "seed": config.seed,
        "num_requests": len(requests),
        "algorithms": alg_list,
        "results": results,
        "comparisons": comparisons,
    }


def run_multi_scenario_benchmark(
    config: SimulationConfig,
    *,
    scenarios: Iterable[str] = DEFAULT_SCENARIOS,
    num_requests: int = 120,
    duration_s: float = 360.0,
    algorithms: Iterable[str] = DEFAULT_ALGORITHMS,
    algo_params: Optional[AlgoParams] = None,
    enable_idle_parking: bool = False,
    enable_door_sensor: bool = False,
    routing_mode: str = "auto",
) -> dict[str, Any]:
    """Generate each scenario with ``config.seed`` and benchmark all allocators."""
    gen = RequestGenerator(config)
    runs: list[dict[str, Any]] = []
    for sc in scenarios:
        reqs = gen.generate(num_requests=num_requests, duration_s=duration_s, scenario=sc)
        runs.append(
            run_benchmark_on_requests(
                config,
                reqs,
                algorithms=algorithms,
                algo_params=algo_params,
                enable_idle_parking=enable_idle_parking,
                enable_door_sensor=enable_door_sensor,
                routing_mode=routing_mode,
                scenario_label=sc,
            )
        )
    return {
        "building": config.building.name,
        "elevators": len(config.building.elevators),
        "seed": config.seed,
        "num_requests": num_requests,
        "duration_s": duration_s,
        "enable_idle_parking": enable_idle_parking,
        "enable_door_sensor": enable_door_sensor,
        "routing_mode": routing_mode,
        "scenarios": runs,
    }


def format_benchmark_markdown(report: dict[str, Any]) -> str:
    """Render either a single-scenario or multi-scenario benchmark report as Markdown."""
    scenarios = report["scenarios"] if "scenarios" in report else [report]
    lines = [
        "### Benchmark — %s (M=%d, seed=%d)"
        % (report["building"], report["elevators"], report["seed"]),
        "",
        "| Scenario | Algorithm | Avg Total (s) | Avg Wait (s) | P95 Wait (s) | Max Wait (s) | Avg Excess (s) | Stops | SLA >60s | Avg Alloc (ms) |",
        "| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for sc in scenarios:
        for alg in sc["algorithms"]:
            m = sc["results"][alg]
            lines.append(
                "| %s | **%s** | %.2f | %.2f | %.2f | %.2f | %.2f | %d | %d | %.3f |"
                % (
                    sc["scenario"],
                    alg.upper(),
                    m["avg_total_time_s"],
                    m["avg_wait_time_s"],
                    m["p95_wait_time_s"],
                    m["max_wait_time_s"],
                    m["avg_excess_delay_s"],
                    m["total_stops"],
                    m["sla_violations"],
                    m["avg_alloc_ms"],
                )
            )
    lines.append("")
    for sc in scenarios:
        cmp_fcfs = sc["comparisons"].get("smart_vs_fcfs")
        cmp_scan = sc["comparisons"].get("smart_vs_scan")
        parts = []
        if cmp_fcfs:
            parts.append(
                "vs FCFS: total %+0.1f%%, wait %+0.1f%%, stops %+0.1f%%"
                % (
                    -cmp_fcfs["avg_total_time_reduction_pct"],
                    -cmp_fcfs["avg_wait_time_reduction_pct"],
                    -cmp_fcfs["total_stops_reduction_pct"],
                )
            )
        if cmp_scan:
            parts.append(
                "vs SCAN: total %+0.1f%%, wait %+0.1f%%, stops %+0.1f%%"
                % (
                    -cmp_scan["avg_total_time_reduction_pct"],
                    -cmp_scan["avg_wait_time_reduction_pct"],
                    -cmp_scan["total_stops_reduction_pct"],
                )
            )
        if parts:
            lines.append("- **%s** (Smart): %s" % (sc["scenario"], " | ".join(parts)))
    return "\n".join(lines)


def save_benchmark_json(path: str, report: dict[str, Any]) -> None:
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(report, fh, indent=2)
