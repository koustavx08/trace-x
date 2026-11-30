"""Measure the engines on BybitML, labelled transactions from the 2025 Bybit theft.

    python evaluate_realdata.py taint  --data ../data --out realdata_taint_after.json
    python evaluate_realdata.py motifs --data ../data --out realdata_motifs_after.json
    python evaluate_realdata.py paths  --data ../data --out realdata_paths_after.json

Set TRACEX_API_ROOT to measure another version of apps/api. Needs pandas and
pyarrow, and the BybitML release (https://osf.io/nx7aj/) in the data folder.

Amounts are token units (ETH or BTC), not US dollars. On Ethereum only native
ETH transfers are used, because other assets cannot be added to them without
prices. Labels are the dataset's: `tx_label` 1 or 2 is laundering, 0 is normal;
an address is a laundering address when `from_label` or `to_label` is 1.
"""

# ruff: noqa: I001
from __future__ import annotations

import argparse
import json
import random
import time
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path

import pandas as pd
import structlog

from common import Transfer

from src.analytics import flow_engine, motif_engine, taint_engine

DAYS = (
    "first second third fourth fifth sixth seventh eighth ninth tenth "
    "eleventh twelveth thirteenth fourteenth"
).split()
VICTIM = "0x1db92e2eebc8e0c075a02bea49a2935bcd2dfcf4"  # Bybit cold wallet
THIEF = "0x47666fab8bd0ac7003bce3f5c3585383f09486e2"  # first receiving wallet
DETECTORS = {
    "fan": motif_engine.detect_fan_out_fan_in,
    "peel": motif_engine.detect_peel_chain,
    "cycle": motif_engine.detect_cycles,
}


def load_ethereum(data: Path, days=range(14)):
    frames = []
    for day in days:
        frame = pd.read_parquet(data / "Bybit_EC" / "each_day" / f"{DAYS[day]}_day_Tx.parquet")
        frame = frame[frame.contractAddress == "ETH"].copy()
        frame["day"] = day + 1
        frames.append(frame)
    rows = pd.concat(frames, ignore_index=True)
    rows["ml"] = rows.tx_label.isin([1, 2])
    return rows


def load_bitcoin(data: Path):
    rows = pd.read_csv(data / "Bybit_BC" / "Tx_info_Bitcoin.csv")
    rows["ml"] = rows.label == 1
    rows["day"] = ((rows.time - rows.time.min()) // 86_400 + 1).astype(int)
    return rows.rename(
        columns={
            "txhash": "hash",
            "fromaddress": "from",
            "toaddress": "to",
            "amount": "value",
            "time": "timeStamp",
        }
    )


def transfers(rows, chain, asset):
    """One engine record per data row. The row number keeps each identifier unique."""
    return [
        Transfer(
            f"{h}#{i:07d}",
            a,
            b,
            float(v),
            datetime.fromtimestamp(int(t), UTC),
            chain=chain,
            asset=asset,
        )
        for i, (h, a, b, v, t) in enumerate(
            zip(
                rows["hash"],
                rows["from"],
                rows["to"],
                rows["value"],
                rows["timeStamp"],
                strict=True,
            )
        )
    ]


def laundering_addresses(rows):
    return set(rows["from"][rows.from_label == 1]) | set(rows["to"][rows.to_label == 1])


def scores(tp, fp, fn, tn):
    precision = tp / (tp + fp) if tp + fp else 0.0
    recall = tp / (tp + fn) if tp + fn else 0.0
    both = precision + recall
    return {
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "tn": tn,
        "precision_pct": round(100 * precision, 2),
        "recall_pct": round(100 * recall, 2),
        "f1_pct": round(200 * precision * recall / both, 2) if both else 0.0,
        "fpr_pct": round(100 * fp / (fp + tn), 3) if fp + tn else 0.0,
    }


def classify(flagged, positive, everyone):
    tp = len(flagged & positive)
    fp = len((flagged & everyone) - positive)
    fn = len(positive) - tp
    return scores(tp, fp, fn, len(everyone) - tp - fp - fn)


# ---------------------------------------------------------------------------
# Taint from the theft
# ---------------------------------------------------------------------------


def evaluate_taint(data: Path):
    rows = load_ethereum(data)
    theft = rows[(rows["from"] == VICTIM) & (rows["to"] == THIEF)]
    stolen = float(theft.value.sum())
    # Both versions get the same input: the theft row is removed and the first
    # receiving wallet is seeded with its amount.
    ledger = rows.drop(theft.index)
    records = transfers(ledger, "ethereum", "ETH")

    everyone = (set(ledger["from"]) | set(ledger["to"])) - {THIEF, VICTIM}
    positive = laundering_addresses(rows) & everyone
    counterparties = (
        set(rows["from"][rows.from_label == 0]) | set(rows["to"][rows.to_label == 0])
    ) & everyone

    out = {
        "eth_rows": len(rows),
        "theft_rows": len(theft),
        "stolen_eth": round(stolen, 2),
        "addresses": len(everyone),
        "laundering_addresses": len(positive),
        "labelled_other_addresses": len(counterparties),
        "propagation": [],
        "static_reachability": [],
    }

    for model in ("haircut", "fifo"):
        engine = getattr(taint_engine, f"propagate_{model}")
        for hops in (1, 2, 3, 4, 6, 8, 10, 15, 25):
            started = time.perf_counter()
            result = engine(records, {THIEF: stolen}, max_hops=hops, min_taint_usd=0.0)
            elapsed = time.perf_counter() - started
            for threshold in (1e-6, 0.1, 1.0, 10.0, 100.0):
                flagged = {a for a, r in result.items() if r.tainted_value_usd >= threshold}
                entry = classify(flagged, positive, everyone)
                entry.update(
                    model=model,
                    max_hops=hops,
                    min_taint_eth=threshold,
                    seconds=round(elapsed, 2),
                    other_flagged=len(flagged & counterparties),
                )
                out["propagation"].append(entry)
            print(model, hops, round(elapsed, 1), "s", flush=True)

    outgoing = defaultdict(set)
    for a, b in zip(ledger["from"], ledger["to"], strict=True):
        outgoing[a].add(b)
    seen, frontier = {THIEF}, [THIEF]
    for hops in range(1, 26):
        frontier = sorted({b for a in frontier for b in outgoing.get(a, ()) if b not in seen})
        seen.update(frontier)
        if hops in (1, 2, 3, 4, 6, 8, 10, 15, 25):
            entry = classify(seen - {THIEF, VICTIM}, positive, everyone)
            entry["max_hops"] = hops
            out["static_reachability"].append(entry)
    return out


# ---------------------------------------------------------------------------
# Motif coverage, one graph per day
# ---------------------------------------------------------------------------


def evaluate_motifs(data: Path, cache: Path | None = None, only: str | None = None):
    events = []

    def keep(_, __, event):
        events.append(event["event"])
        raise structlog.DropEvent

    structlog.configure(processors=[keep], wrapper_class=structlog.make_filtering_bound_logger(20))

    out = {}
    for chain, asset, rows in (
        ("ethereum", "ETH", load_ethereum(data)),
        ("bitcoin", "BTC", load_bitcoin(data)),
    ):
        per_detector = {name: [] for name in DETECTORS}
        for day, day_rows in rows.groupby("day"):
            day_rows = day_rows[day_rows["from"] != day_rows["to"]].reset_index(drop=True)
            records = transfers(day_rows, chain, asset)
            laundering = {r.tx_hash for r, ml in zip(records, day_rows.ml, strict=True) if ml}
            for name, detector in DETECTORS.items():
                if only and name != only:
                    continue
                saved = cache / f"{chain}-{int(day):02d}-{name}.json" if cache else None
                if saved and saved.exists():
                    entry = json.loads(saved.read_text())
                else:
                    events.clear()
                    started = time.perf_counter()
                    matches = detector(records)
                    elapsed = time.perf_counter() - started
                    flagged = {h for m in matches for h in m.tx_hashes}
                    capped = {e for e in events if "truncated" in e}
                    entry = {
                        "day": int(day),
                        "rows": len(records),
                        "laundering_rows": len(laundering),
                        "flagged": len(flagged),
                        "flagged_laundering": len(flagged & laundering),
                        "matches": len(matches),
                        "matches_all_laundering": sum(
                            set(m.tx_hashes) <= laundering for m in matches
                        ),
                        "matches_no_laundering": sum(
                            not set(m.tx_hashes) & laundering for m in matches
                        ),
                        "capped": sorted(capped),
                        "seconds": round(elapsed, 2),
                        "_flagged": sorted(flagged),
                    }
                    if saved:
                        saved.parent.mkdir(parents=True, exist_ok=True)
                        saved.write_text(json.dumps(entry))
                    print(chain, day, name, len(matches), round(elapsed, 1), "s", flush=True)
                entry["_flagged"] = set(entry["_flagged"])
                entry["_laundering"] = laundering
                per_detector[name].append(entry)
        if only:
            continue

        summary = {}
        union = defaultdict(set)
        for name, days in per_detector.items():
            for d in days:
                union[d["day"]] |= d["_flagged"]
            total = sum(d["rows"] for d in days)
            positive = sum(d["laundering_rows"] for d in days)
            tp = sum(d["flagged_laundering"] for d in days)
            fp = sum(d["flagged"] for d in days) - tp
            entry = scores(tp, fp, positive - tp, total - positive - fp)
            for key in ("matches", "matches_all_laundering", "matches_no_laundering"):
                entry[key] = sum(d[key] for d in days)
            entry["days_capped"] = sum(bool(d["capped"]) for d in days)
            entry["seconds"] = round(sum(d["seconds"] for d in days), 1)
            summary[name] = entry
        first = per_detector["fan"]
        total = sum(d["rows"] for d in first)
        positive = sum(d["laundering_rows"] for d in first)
        tp = sum(len(union[d["day"]] & d["_laundering"]) for d in first)
        fp = sum(len(union[d["day"]]) for d in first) - tp
        summary["any"] = scores(tp, fp, positive - tp, total - positive - fp)
        for days in per_detector.values():
            for d in days:
                del d["_flagged"], d["_laundering"]
        out[chain] = {
            "rows": total,
            "laundering_rows": positive,
            "summary": summary,
            "days": per_detector,
        }
    return out


# ---------------------------------------------------------------------------
# Routes from the first receiving wallet
# ---------------------------------------------------------------------------


def time_ordered(nodes, times):
    clock = None
    for a, b in zip(nodes, nodes[1:], strict=False):
        later = [t for t in times[a, b] if clock is None or t >= clock]
        if not later:
            return False
        clock = min(later)
    return True


def evaluate_paths(data: Path, targets: int = 200):
    rows = load_ethereum(data, days=(0, 1))
    rows = rows[rows["from"] != rows["to"]]
    records = transfers(rows, "ethereum", "ETH")
    positive = laundering_addresses(rows)
    receivers = sorted(set(rows["to"]) & positive - {THIEF, VICTIM})
    chosen = random.Random(7).sample(receivers, targets)
    times = defaultdict(list)
    for r in records:
        times[r.from_address, r.to_address].append(r.timestamp)

    found, seconds = [], []
    for target in chosen:
        started = time.perf_counter()
        path = flow_engine.flow_weighted_path(records, THIEF, target)
        seconds.append(time.perf_counter() - started)
        if path is not None:
            inner = path.nodes[1:-1]
            found.append(
                {
                    "hops": path.hops,
                    "intermediates": len(inner),
                    "laundering_intermediates": sum(n in positive for n in inner),
                    "time_ordered": time_ordered(path.nodes, times),
                }
            )
        if len(seconds) % 25 == 0:
            print(len(seconds), "targets", len(found), "found", flush=True)

    with_inner = [f for f in found if f["intermediates"]]
    inner = sum(f["intermediates"] for f in with_inner)
    addresses = set(rows["from"]) | set(rows["to"])
    return {
        "rows": len(records),
        "targets": targets,
        "found": len(found),
        "mean_hops": round(sum(f["hops"] for f in found) / max(len(found), 1), 2),
        "paths_with_intermediates": len(with_inner),
        "intermediates": inner,
        "laundering_intermediate_pct": round(
            100 * sum(f["laundering_intermediates"] for f in with_inner) / max(inner, 1), 1
        ),
        "paths_all_laundering_pct": round(
            100
            * sum(f["laundering_intermediates"] == f["intermediates"] for f in with_inner)
            / max(len(with_inner), 1),
            1,
        ),
        "time_ordered_pct": round(
            100 * sum(f["time_ordered"] for f in found) / max(len(found), 1), 1
        ),
        "laundering_share_of_addresses_pct": round(
            100 * len(positive & addresses) / len(addresses), 1
        ),
        "median_seconds": round(sorted(seconds)[len(seconds) // 2], 3),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("task", choices=("taint", "motifs", "paths"))
    parser.add_argument("--data", type=Path, default=Path(__file__).resolve().parents[1] / "data")
    parser.add_argument("--out")
    parser.add_argument("--cache", type=Path, help="motifs: folder to keep finished days in")
    parser.add_argument("--only", choices=tuple(DETECTORS), help="motifs: fill the cache for one")
    args = parser.parse_args()
    task = {"taint": evaluate_taint, "motifs": evaluate_motifs, "paths": evaluate_paths}
    options = {"cache": args.cache, "only": args.only} if args.task == "motifs" else {}
    result = task[args.task](args.data, **options)
    text = json.dumps(result, indent=1)
    if args.out:
        Path(__file__).with_name(args.out).write_text(text + "\n")
    print(text if len(text) < 4000 else text[:4000])
