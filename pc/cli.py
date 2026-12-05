"""Unified CLI entrypoint for the Smart Elevator Allocation System.

Subcommands:
  generate   - Generate a seeded, contract-valid requests.csv workload
  simulate   - Run the DES simulator (local allocator or remote ESP32 WiFi/BLE/loopback)
  benchmark  - Compare Smart vs SCAN vs FCFS across one or multiple scenarios
  serve-ui   - Launch the Hybrid Local Web UI (FastAPI + HTML5 Canvas)
  validate   - Validate config.json (strict/flexible) + optional requests.csv / output.csv
  esp-mock   - Run a local mock ESP32 HTTP server for testing WiFiHttpTransport
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Optional

from pc.benchmark import (
    DEFAULT_ALGORITHMS,
    DEFAULT_SCENARIOS,
    format_benchmark_markdown,
    run_benchmark_on_requests,
    run_multi_scenario_benchmark,
    save_benchmark_json,
)
from pc.config_loader import (
    ConfigLoader,
    ContractError,
    ContractValidator,
    load_algo_params,
    read_output_csv,
    read_requests_csv,
)
from pc.generator import RequestGenerator, SCENARIOS
from pc.simulator import DESSimulator
from shared.allocator import make_allocator


def _load_cfg(path: str, flexible: bool):
    return ConfigLoader.load(path, strict=not flexible)


def cmd_generate(args: argparse.Namespace) -> int:
    cfg = _load_cfg(args.config, args.flexible)
    gen = RequestGenerator(cfg, seed=args.seed)
    resolved = gen.resolve_scenario(args.scenario)
    reqs = gen.generate_to_csv(
        args.output,
        num_requests=args.num_requests,
        duration_s=args.duration,
        scenario=args.scenario,
        hotspot_floor=args.hotspot_floor,
        id_prefix=args.prefix,
    )
    print(
        f"Generated {len(reqs)} contract-valid requests -> {args.output} "
        f"(building='{cfg.building.name}', scenario={resolved}, seed={gen.seed}, duration={args.duration}s)"
    )
    return 0


def cmd_simulate(args: argparse.Namespace) -> int:
    cfg = _load_cfg(args.config, args.flexible)
    params = load_algo_params(args.algo_config) if args.algo_config else load_algo_params(None)

    if args.requests:
        reqs = read_requests_csv(args.requests)
    else:
        reqs = RequestGenerator(cfg, seed=args.seed).generate(
            num_requests=args.num_requests,
            duration_s=args.duration,
            scenario=args.scenario,
        )

    transport = None
    alg = args.allocator.lower()
    if alg in ("esp32_wifi", "esp32_ble", "esp32_loopback"):
        from pc.transport import (
            BLETransport,
            ESP32ProxyAllocator,
            LoopbackTransport,
            WiFiHttpTransport,
        )

        if alg == "esp32_wifi":
            transport = WiFiHttpTransport(args.esp32_url, timeout_s=args.timeout)
        elif alg == "esp32_ble":
            transport = BLETransport(
                address=args.ble_address,
                device_name=args.ble_name,
                chunk_size=args.ble_chunk_size,
                timeout_s=args.timeout,
            )
        else:
            transport = LoopbackTransport(chunk_size=args.ble_chunk_size)
        transport.connect()
        allocator = ESP32ProxyAllocator(transport, params=params)
    else:
        allocator = make_allocator(alg, params=params)

    try:
        sim = DESSimulator(
            cfg,
            allocator,
            reqs,
            drift_threshold_s=args.drift_threshold,
            enable_idle_parking=args.idle_parking,
            enable_door_sensor=args.door_sensor,
            record_trace=bool(args.trace),
            routing_mode=args.routing_mode,
        )
        res = sim.run(output_csv_path=args.output, trace_jsonl_path=args.trace)
    finally:
        if transport is not None:
            transport.disconnect()

    errs = ContractValidator.output_errors(res.output_rows, reqs, cfg)
    m = res.metrics
    print(f"Building     : {cfg.building.name} (M={len(cfg.building.elevators)}, seed={cfg.seed})")
    print(f"Allocator    : {alg.upper()} (routing={sim.routing_mode})")
    print(f"Served       : {m['num_served']} / {m['num_requests']} (retries={m['num_retries']})")
    print(f"Avg Total    : {m['avg_total_time_s']:.2f} s (P95={m['p95_total_time_s']:.2f} s, Max={m['max_total_time_s']:.2f} s)")
    print(f"Avg Wait     : {m['avg_wait_time_s']:.2f} s (P95={m['p95_wait_time_s']:.2f} s, Max={m['max_wait_time_s']:.2f} s)")
    print(f"Avg Excess   : {m['avg_excess_delay_s']:.2f} s | SLA>{m['sla_threshold_s']:.0f}s: {m['sla_violations']}")
    print(f"Total Stops  : {m['total_stops']} | Makespan: {m['makespan_s']:.2f} s")
    print(f"Alloc Latency: avg={m['avg_alloc_ms']:.3f} ms, max={m['max_alloc_ms']:.3f} ms (wall={res.wall_time_s:.3f} s)")
    print(f"State Syncs  : {res.sync_counts}")
    if transport is not None:
        print(f"ESP32 Stats  : {transport.stats()}")
    if args.output:
        print(f"Output CSV   : {args.output}")
    if args.trace:
        print(f"Trace JSONL  : {args.trace}")
    if errs:
        print(f"WARNING — {len(errs)} invariant error(s): {errs[:5]}", file=sys.stderr)
        return 2
    print("Invariants   : OK (all contract checks passed)")
    return 0


def cmd_benchmark(args: argparse.Namespace) -> int:
    cfg = _load_cfg(args.config, args.flexible)
    params = load_algo_params(args.algo_config) if args.algo_config else load_algo_params(None)
    algs = [a.strip() for a in args.algorithms.split(",") if a.strip()]

    if args.requests:
        reqs = read_requests_csv(args.requests)
        report = run_benchmark_on_requests(
            cfg,
            reqs,
            algorithms=algs,
            algo_params=params,
            enable_idle_parking=args.idle_parking,
            enable_door_sensor=args.door_sensor,
            routing_mode=args.routing_mode,
            scenario_label=args.requests,
        )
    elif args.all_scenarios or (args.scenarios and "," in args.scenarios):
        scs = (
            list(DEFAULT_SCENARIOS)
            if args.all_scenarios
            else [s.strip() for s in args.scenarios.split(",") if s.strip()]
        )
        report = run_multi_scenario_benchmark(
            cfg,
            scenarios=scs,
            num_requests=args.num_requests,
            duration_s=args.duration,
            algorithms=algs,
            algo_params=params,
            enable_idle_parking=args.idle_parking,
            enable_door_sensor=args.door_sensor,
            routing_mode=args.routing_mode,
        )
    else:
        sc = args.scenarios or args.scenario
        reqs = RequestGenerator(cfg).generate(
            num_requests=args.num_requests, duration_s=args.duration, scenario=sc
        )
        report = run_benchmark_on_requests(
            cfg,
            reqs,
            algorithms=algs,
            algo_params=params,
            enable_idle_parking=args.idle_parking,
            enable_door_sensor=args.door_sensor,
            routing_mode=args.routing_mode,
            scenario_label=sc,
        )

    print(format_benchmark_markdown(report))
    if args.json_out:
        save_benchmark_json(args.json_out, report)
        print(f"\nSaved JSON report -> {args.json_out}")
    return 0


def cmd_validate(args: argparse.Namespace) -> int:
    raw = ConfigLoader.read_json(args.config)
    strict_errs = ContractValidator.config_errors(raw)
    if strict_errs and not args.flexible:
        print(f"INVALID (strict) — {len(strict_errs)} error(s):", file=sys.stderr)
        for e in strict_errs:
            print("  -", e, file=sys.stderr)
        return 1
    cfg = ConfigLoader.load(raw, strict=not args.flexible)
    mode = "strict contract" if not strict_errs else "flexible fallback"
    print(f"Config OK ({mode}): '{cfg.building.name}', floors={cfg.building.floors}, M={len(cfg.building.elevators)}")

    reqs = []
    if args.requests:
        reqs = read_requests_csv(args.requests)
        r_errs = ContractValidator.request_errors(reqs, cfg)
        if r_errs:
            print(f"INVALID requests.csv — {len(r_errs)} error(s):", file=sys.stderr)
            for e in r_errs[:10]:
                print("  -", e, file=sys.stderr)
            return 1
        print(f"Requests OK: {len(reqs)} requests in {args.requests}")

    if args.output:
        hdr, rows = read_output_csv(args.output)
        if not reqs:
            print("Note: pass --requests alongside --output to verify 100% request coverage.")
        else:
            o_errs = ContractValidator.output_errors(rows, reqs, cfg, header=hdr)
            if o_errs:
                print(f"INVALID output.csv — {len(o_errs)} error(s):", file=sys.stderr)
                for e in o_errs[:10]:
                    print("  -", e, file=sys.stderr)
                return 1
            print(f"Output OK: {len(rows)} rows in {args.output}")
    return 0


def cmd_serve_ui(args: argparse.Namespace) -> int:
    import uvicorn

    print(f"Starting Smart Elevator Web UI on http://{args.host}:{args.port}")
    uvicorn.run("pc.web_server:app", host=args.host, port=args.port, reload=args.reload)
    return 0


def cmd_esp_mock(args: argparse.Namespace) -> int:
    from pc.transport import ESP32MockHttpServer

    srv = ESP32MockHttpServer(host=args.host, port=args.port)
    print(f"Mock ESP32 WiFi HTTP server listening on {srv.base_url}")
    print("Press Ctrl+C to stop.")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping mock ESP32 server...")
    finally:
        srv.stop()
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="smart-elevator",
        description="End-to-End Smart Elevator Allocation System CLI",
    )
    sub = p.add_subparsers(dest="command", required=True)

    # generate
    g = sub.add_parser("generate", help="Generate seeded contract-valid requests.csv")
    g.add_argument("-c", "--config", default="data/example.config.json", help="Path to config.json")
    g.add_argument("-o", "--output", default="data/requests.csv", help="Output requests.csv path")
    g.add_argument("-n", "--num-requests", type=int, default=100, help="Number of passenger calls")
    g.add_argument("-d", "--duration", type=float, default=360.0, help="Arrival window in seconds")
    g.add_argument("-s", "--scenario", choices=SCENARIOS, default="auto", help="Traffic profile")
    g.add_argument("--hotspot-floor", type=int, default=None, help="Override floor for conference_hotspot")
    g.add_argument("--seed", type=int, default=None, help="Override RNG seed (default: config.seed)")
    g.add_argument("--prefix", default="R", help="Request ID prefix")
    g.add_argument("--flexible", action="store_true", help="Allow non-contract JSON (fallback mode)")
    g.set_defaults(func=cmd_generate)

    # simulate
    s = sub.add_parser("simulate", help="Run DES elevator simulation")
    s.add_argument("-c", "--config", default="data/example.config.json", help="Path to config.json")
    s.add_argument("-r", "--requests", default=None, help="Input requests.csv (omit to auto-generate)")
    s.add_argument("-o", "--output", default="data/output.csv", help="Output output.csv path")
    s.add_argument("-t", "--trace", default=None, help="Optional trace.jsonl output path")
    s.add_argument(
        "-a",
        "--allocator",
        choices=("smart", "scan", "fcfs", "esp32_wifi", "esp32_ble", "esp32_loopback"),
        default="smart",
        help="Allocation algorithm or ESP32 proxy mode",
    )
    s.add_argument("--algo-config", default=None, help="Optional separate algo_config.json")
    s.add_argument("--routing-mode", choices=("auto", "look", "fcfs"), default="auto")
    s.add_argument("--drift-threshold", type=float, default=0.25, help="State sync drift threshold (s)")
    s.add_argument("--idle-parking", action="store_true", help="Enable smart idle parking")
    s.add_argument("--door-sensor", action="store_true", help="Enable stochastic door obstruction sensor")
    s.add_argument("--flexible", action="store_true", help="Allow non-contract JSON")
    # auto-gen fallback options
    s.add_argument("-n", "--num-requests", type=int, default=100)
    s.add_argument("-d", "--duration", type=float, default=360.0)
    s.add_argument("-s", "--scenario", choices=SCENARIOS, default="auto")
    s.add_argument("--seed", type=int, default=None)
    # ESP32 options
    s.add_argument("--esp32-url", default="http://192.168.4.1:8080", help="ESP32 WiFi HTTP base URL")
    s.add_argument("--ble-address", default=None, help="ESP32 BLE MAC address")
    s.add_argument("--ble-name", default="SmartElevatorESP32", help="ESP32 BLE advertised name")
    s.add_argument("--ble-chunk-size", type=int, default=180, help="BLE write chunk size (bytes)")
    s.add_argument("--timeout", type=float, default=8.0, help="ESP32 request timeout (s)")
    s.set_defaults(func=cmd_simulate)

    # benchmark
    b = sub.add_parser("benchmark", help="Compare Smart vs SCAN vs FCFS")
    b.add_argument("-c", "--config", default="data/example.config.json")
    b.add_argument("-r", "--requests", default=None, help="Benchmark on a specific requests.csv")
    b.add_argument("-s", "--scenario", choices=SCENARIOS, default="morning_rush")
    b.add_argument("--scenarios", default=None, help="Comma-separated list of scenarios")
    b.add_argument("--all-scenarios", action="store_true", help="Run all 5 standard scenarios")
    b.add_argument("-n", "--num-requests", type=int, default=120)
    b.add_argument("-d", "--duration", type=float, default=360.0)
    b.add_argument("--algorithms", default=",".join(DEFAULT_ALGORITHMS))
    b.add_argument("--algo-config", default=None)
    b.add_argument("--routing-mode", choices=("auto", "look", "fcfs"), default="auto")
    b.add_argument("--idle-parking", action="store_true")
    b.add_argument("--door-sensor", action="store_true")
    b.add_argument("--flexible", action="store_true")
    b.add_argument("--json-out", default=None, help="Save full JSON report")
    b.set_defaults(func=cmd_benchmark)

    # validate
    v = sub.add_parser("validate", help="Validate contract config.json / CSV files")
    v.add_argument("-c", "--config", required=True)
    v.add_argument("-r", "--requests", default=None)
    v.add_argument("-o", "--output", default=None)
    v.add_argument("--flexible", action="store_true")
    v.set_defaults(func=cmd_validate)

    # serve-ui
    u = sub.add_parser("serve-ui", help="Launch local FastAPI Web UI")
    u.add_argument("--host", default="127.0.0.1")
    u.add_argument("--port", type=int, default=8000)
    u.add_argument("--reload", action="store_true")
    u.set_defaults(func=cmd_serve_ui)

    # esp-mock
    em = sub.add_parser("esp-mock", help="Start local mock ESP32 WiFi HTTP server")
    em.add_argument("--host", default="127.0.0.1")
    em.add_argument("--port", type=int, default=8080)
    em.set_defaults(func=cmd_esp_mock)

    return p


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (ContractError, ValueError, FileNotFoundError, json.JSONDecodeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
