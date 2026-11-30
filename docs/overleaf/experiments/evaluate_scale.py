"""Run time and memory of every engine as the number of transfers grows.

    cd apps/api
    python ../../docs/overleaf/experiments/evaluate_scale.py

Each engine and size runs in its own process (Linux or macOS). Time is the
median of three runs, or a single run once it exceeds ten seconds. A second
process repeats the call under `tracemalloc` to find the peak memory the engine
allocates beyond its input. A process that exceeds the time limit is recorded as
such. `TRACEX_API_ROOT` and `--out` work as in evaluate_detection.py.
"""

# ruff: noqa: I001
from __future__ import annotations

import json
import os
import platform
import resource
import statistics
import subprocess
import sys
import time
import tracemalloc
from dataclasses import replace
from pathlib import Path

# common must be imported first: it puts the chosen apps/api on sys.path.
from common import T0, background, seeded, tx

SIZES = (1_000, 5_000, 10_000, 20_000, 50_000, 100_000)
LIMIT_SECONDS = 300
ENGINES = (
    "haircut",
    "fifo",
    "fan",
    "peel",
    "cycle",
    "clustering",
    "path",
    "max_flow",
    "bridge",
    "evidence",
)


def build_job(engine, n):
    """The input for one engine and a function that runs it once."""
    from src.analytics.clustering_engine import build_clusters
    from src.analytics.correlation_engine import match_bridge_transfers
    from src.analytics.flow_engine import flow_weighted_path, max_flow_min_cut
    from src.analytics.motif_engine import detect_cycles, detect_fan_out_fan_in, detect_peel_chain
    from src.analytics.taint_engine import propagate_fifo, propagate_haircut
    from src.reports.evidence_certificate import EvidenceRecord, build_certificate

    if engine == "evidence":
        records = [
            EvidenceRecord(
                record_id=f"0x{i:064x}",
                record_type="transaction",
                source="synthetic",
                payload={"tx_hash": f"0x{i:064x}", "block_number": i, "value_usd": i * 1.5},
            )
            for i in range(n)
        ]
        return lambda: build_certificate(
            records, case_number="EVAL-1", investigating_officer="Evaluation", generated_at=T0
        )

    rng = seeded(n, 0)
    flows = background(rng, n, max(20, n // 2))
    if engine == "bridge":
        deposits = [replace(t, chain="ethereum") for t in flows[: n // 20]]
        arrivals = [
            replace(
                tx(f"in{i}", f"x{i}", f"y{i}", rng.lognormvariate(6, 1.5), rng.uniform(0, 86_400)),
                chain="polygon",
            )
            for i in range(n)
        ]
        return lambda: match_bridge_transfers(deposits, arrivals)
    sources = {flows[0].from_address: 100_000.0}
    start, end = flows[0].from_address, flows[-1].to_address
    return {
        "haircut": lambda: propagate_haircut(flows, sources),
        "fifo": lambda: propagate_fifo(flows, sources),
        "fan": lambda: detect_fan_out_fan_in(flows),
        "peel": lambda: detect_peel_chain(flows),
        "cycle": lambda: detect_cycles(flows),
        "clustering": lambda: build_clusters(flows),
        "path": lambda: flow_weighted_path(flows, start, end),
        "max_flow": lambda: max_flow_min_cut(flows, start, end),
    }[engine]


def child(engine, n, mode):
    if mode == "memory":
        tracemalloc.start()
    job = build_job(engine, n)
    if mode == "memory":
        before = tracemalloc.get_traced_memory()[0]
        tracemalloc.reset_peak()
        job()
        peak = tracemalloc.get_traced_memory()[1]
        out = {"input_mb": before / 1e6, "peak_extra_mb": (peak - before) / 1e6}
    else:
        samples = []
        while len(samples) < 3 and (not samples or samples[0] < 10):
            started = time.perf_counter()
            result = job()
            samples.append(time.perf_counter() - started)
        rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        rss_mb = rss / 1e6 if platform.system() == "Darwin" else rss / 1e3
        out = {"seconds": statistics.median(samples), "peak_rss_mb": rss_mb}
        if engine == "cycle":
            out["search_truncated"] = any(m.detail.get("search_truncated") for m in result)
    print("RESULT " + json.dumps(out))


def measure(engine, n, mode, limit):
    try:
        done = subprocess.run(
            [sys.executable, __file__, "--child", engine, str(n), mode],
            capture_output=True,
            text=True,
            timeout=limit,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {f"{mode}_status": "time limit"}
    for line in done.stdout.splitlines():
        if line.startswith("RESULT "):
            return json.loads(line[7:])
    return {f"{mode}_status": "failed", "error": done.stderr[-400:]}


def main():
    args = sys.argv[1:]
    if args[:1] == ["--child"]:
        child(args[1], int(args[2]), args[3])
        return
    out = Path(__file__).with_name("scale_after.json")
    if "--out" in args:
        index = args.index("--out")
        out = Path(__file__).with_name(args[index + 1])
        del args[index : index + 2]
    cpu = ""
    if Path("/proc/cpuinfo").exists():
        lines = Path("/proc/cpuinfo").read_text().splitlines()
        cpu = next((x.split(":", 1)[1].strip() for x in lines if x.startswith("model name")), "")
    results = {
        "environment": {
            "python": platform.python_version(),
            "cpu": cpu or platform.processor(),
            "logical_cpus": os.cpu_count(),
            "system": platform.system(),
        },
        "time_limit_seconds": LIMIT_SECONDS,
        "rows": [],
    }
    engines = [e for e in ENGINES if not args or e in args]
    for engine in engines:
        over = False
        for n in SIZES:
            row = {"engine": engine, "transfers": n}
            if over:
                row["time_status"] = "not run"
            else:
                row.update(measure(engine, n, "time", 3 * LIMIT_SECONDS))
                seconds = row.get("seconds")
                over = seconds is None or seconds > LIMIT_SECONDS / 3
                if seconds is not None:
                    row.update(measure(engine, n, "memory", LIMIT_SECONDS))
            results["rows"].append(row)
            out.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
            print(json.dumps(row), flush=True)


if __name__ == "__main__":
    main()
