import json
import os

from conftest import DATA
from pc.cli import main
from pc.config_loader import OUTPUT_HEADER, read_output_csv, read_requests_csv


def test_cli_generate_simulate_validate_benchmark(tmp_path, capsys):
    cfg_path = os.path.join(DATA, "example.config.json")
    algo_path = os.path.join(DATA, "algo_config.json")
    req_path = str(tmp_path / "requests.csv")
    out_path = str(tmp_path / "output.csv")
    trace_path = str(tmp_path / "trace.jsonl")
    out_esp = str(tmp_path / "output_esp.csv")
    bench_json = str(tmp_path / "bench.json")

    assert main(["generate", "-c", cfg_path, "-o", req_path, "-n", "30", "-d", "120", "-s", "morning_rush"]) == 0
    reqs = read_requests_csv(req_path)
    assert len(reqs) == 30

    assert (
        main(
            [
                "simulate",
                "-c",
                cfg_path,
                "-r",
                req_path,
                "-o",
                out_path,
                "-t",
                trace_path,
                "-a",
                "smart",
                "--algo-config",
                algo_path,
                "--idle-parking",
            ]
        )
        == 0
    )
    hdr, rows_local = read_output_csv(out_path)
    assert hdr == OUTPUT_HEADER
    assert os.path.exists(trace_path)

    # Loopback ESP32 CLI mode must match local smart output exactly
    assert (
        main(
            [
                "simulate",
                "-c",
                cfg_path,
                "-r",
                req_path,
                "-o",
                out_esp,
                "-a",
                "esp32_loopback",
                "--algo-config",
                algo_path,
                "--idle-parking",
            ]
        )
        == 0
    )
    _, rows_esp = read_output_csv(out_esp)
    assert rows_esp == rows_local

    # Validate strict pass + legacy fail/pass
    assert main(["validate", "-c", cfg_path, "-r", req_path, "-o", out_path]) == 0
    legacy = os.path.join(DATA, "ariel_legacy_flexible.json")
    assert main(["validate", "-c", legacy]) == 1
    assert main(["validate", "-c", legacy, "--flexible"]) == 0

    # Benchmark
    assert main(["benchmark", "-c", cfg_path, "-r", req_path, "--json-out", bench_json]) == 0
    rep = json.loads(open(bench_json, encoding="utf-8").read())
    assert set(rep["results"].keys()) == {"smart", "scan", "fcfs"}
    captured = capsys.readouterr().out
    assert "Invariants   : OK" in captured
