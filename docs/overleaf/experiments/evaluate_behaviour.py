"""Taint, risk, token, access-control, evidence and worked-example experiments.

    cd apps/api
    python ../../docs/overleaf/experiments/evaluate_behaviour.py [name ...]

`TRACEX_API_ROOT` and `--out` work as in evaluate_detection.py.
"""

# ruff: noqa: I001
from __future__ import annotations

import asyncio
import json
import random
import statistics
import sys
import time
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

# common must be imported first: it puts the chosen apps/api on sys.path.
from common import T0, accepts, seeded, tx

from src.analytics import taint_engine
from src.analytics.clustering_engine import classify_wallet_role
from src.analytics.flow_engine import flow_weighted_path, max_flow_min_cut
from src.analytics.motif_engine import detect_fan_out_fan_in
from src.analytics.risk_engine import (
    RiskFactor,
    RiskFactorType,
    RiskSeverity,
    risk_scoring_engine,
)
from src.graph.models import GraphTransaction, GraphWallet
from src.reports import evidence_certificate as evidence


MODELS = {"haircut": taint_engine.propagate_haircut, "fifo": taint_engine.propagate_fifo}


# --- taint with an incomplete history --------------------------------------------------
def ledger(rng, wallets=60, earlier=250, later=150, stolen=50_000.0):
    """A closed ledger: nobody spends money that the data does not show arriving."""
    balance = {f"w{i}": 0.0 for i in range(wallets)}
    flows, clock = [], 0.0
    for i, name in enumerate(balance):
        amount = rng.uniform(5_000, 50_000)
        flows.append(tx(f"dep{i}", "external", name, amount, i))
        balance[name] = amount
    clock = 1_000.0

    def move(label, count):
        nonlocal clock
        for i in range(count):
            sender = rng.choice([w for w, held in balance.items() if held > 100])
            receiver = rng.choice([w for w in balance if w != sender])
            amount = balance[sender] * rng.uniform(0.1, 0.9)
            balance[sender] -= amount
            balance[receiver] += amount
            clock += rng.uniform(1, 60)
            flows.append(tx(f"{label}{i}", sender, receiver, amount, clock))

    move("early", earlier)
    theft_time = clock + 100.0
    clock = theft_time
    mule = rng.choice(list(balance))
    flows.append(tx("theft", "victim", mule, stolen, theft_time))
    balance[mule] += stolen
    move("late", later)
    return flows, theft_time, stolen


def taint_incomplete(trials=100):
    """Remove part of the history before the theft and compare with the full-history result."""
    has_range = hasattr(taint_engine, "taint_range")
    rows = []
    for removed in (0.25, 0.5, 0.75, 1.0):
        for model, run in MODELS.items():
            wallets = exact = covered = with_balances = 0
            errors, widths, truth_total = [], [], 0.0
            for trial in range(trials):
                flows, theft_time, stolen = ledger(seeded(500, trial))
                seeds = {"victim": stolen}
                # The victim sends the stolen sum and holds nothing else.
                history = [t for t in flows if t.timestamp < T0 + timedelta(seconds=theft_time)]
                cut = history[int(removed * (len(history) - 1))].timestamp
                partial = [
                    t
                    for t in flows
                    if t.timestamp > cut or t.timestamp >= T0 + timedelta(seconds=theft_time)
                ]
                options = {"max_hops": 50, "min_taint_usd": 0.0}
                truth = run(flows, seeds, **options)
                guess = run(partial, seeds, **options)
                spread = (
                    taint_engine.taint_range(partial, seeds, model=model, **options)
                    if has_range
                    else {}
                )
                if has_range:
                    held: dict[str, float] = {}
                    for t in flows:
                        if t not in partial:
                            held[t.to_address] = held.get(t.to_address, 0.0) + t.value_usd
                            held[t.from_address] = held.get(t.from_address, 0.0) - t.value_usd
                    held.pop("external", None)
                    informed = run(
                        partial, seeds, unobserved="opening", opening_balances=held, **options
                    )
                for address in set(truth) | set(guess) | set(spread):
                    if address == "victim":
                        continue
                    true = truth[address].tainted_value_usd if address in truth else 0.0
                    point = guess[address].tainted_value_usd if address in guess else 0.0
                    if max(true, point) < 1.0:
                        continue
                    wallets += 1
                    truth_total += true
                    errors.append(abs(point - true))
                    tolerance = 1.0 + 0.01 * true
                    exact += abs(point - true) <= tolerance
                    if has_range:
                        known = informed[address].tainted_value_usd if address in informed else 0.0
                        with_balances += abs(known - true) <= tolerance
                        band = spread.get(address)
                        low = band.low_usd if band else 0.0
                        high = band.high_usd if band else 0.0
                        covered += low - tolerance <= true <= high + tolerance
                        widths.append(high - low)
            row = {
                "history_removed": removed,
                "model": model,
                "wallets": wallets,
                "point_within_1pct": round(100 * exact / wallets, 1),
                "mean_abs_error_usd": round(statistics.mean(errors), 1),
                "mean_true_taint_usd": round(truth_total / wallets, 1),
            }
            if has_range:
                row["range_covers_pct"] = round(100 * covered / wallets, 1)
                row["mean_range_width_usd"] = round(statistics.mean(widths), 1)
                row["opening_balances_within_1pct"] = round(100 * with_balances / wallets, 1)
            rows.append(row)
    return rows


def same_block(trials=200, hops=4):
    """A whole chain mined with one timestamp; transaction hashes are random."""
    out = {}
    for model, run in MODELS.items():
        followed = 0
        for trial in range(trials):
            rng = seeded(700, trial)
            flows = [
                tx(f"{rng.getrandbits(64):016x}", f"c{i}", f"c{i + 1}", 10_000, 60)
                for i in range(hops)
            ]
            result = run(flows, {"c0": 10_000})
            end = result.get(f"c{hops}")
            followed += end is not None and end.tainted_value_usd >= 9_999
        out[model] = {"trials": trials, "followed_pct": round(100 * followed / trials, 1)}
    return out


def taint_dilution():
    """USD 50,000 stolen; the mule also receives clean funds, then forwards 50,000."""
    rows = []
    for clean in (0, 50_000, 500_000, 10_000_000):
        for order in ("clean_first", "stolen_first"):
            t_clean, t_stolen = (10, 20) if order == "clean_first" else (20, 10)
            flows = [
                tx("a", "thief", "mule", 50_000, t_stolen),
                tx("c", "mule", "exit", 50_000, 30),
            ]
            if clean:
                flows.append(tx("b", "clean", "mule", clean, t_clean))
            row = {"clean_usd": clean, "order": order}
            for name, run in MODELS.items():
                result = run(flows, {"thief": 50_000})
                row[name] = round(result["exit"].tainted_value_usd, 2) if "exit" in result else 0.0
            rows.append(row)
    return rows


# --- worked example --------------------------------------------------------------------
def worked_example():
    flows = [
        tx("t1", "V", "S", 10_000, 0),
        tx("t2", "C", "M2", 7_000, 60),
        tx("t3", "S", "M1", 3_000, 300),
        tx("t4", "S", "M2", 3_500, 360),
        tx("t5", "S", "M3", 3_500, 420),
        tx("t6", "M1", "K", 2_900, 900),
        tx("t7", "M2", "K", 3_400, 960),
        tx("t8", "M3", "K", 3_400, 1020),
        tx("t9", "K", "X", 9_500, 1500),
    ]
    results = {name: run(flows, {"V": 10_000}) for name, run in MODELS.items()}
    path_options = {"amount_usd": 10_000} if accepts(flow_weighted_path, "amount_usd") else {}
    path = flow_weighted_path(flows, "V", "X", **path_options)

    def row(address):
        out = {"role": classify_wallet_role(flows, address).role}
        for name, result in results.items():
            found = result.get(address)
            out[f"{name}_usd"] = round(found.tainted_value_usd, 2) if found else 0.0
            out[f"{name}_ratio"] = round(found.taint_ratio, 4) if found else 0.0
        return out

    return {
        "wallets": {a: row(a) for a in ("S", "M1", "M2", "M3", "K", "X")},
        "fan_matches": [
            {
                "source": m.detail["source"],
                "sink": m.detail["sink"],
                "mules": list(m.detail["mules"]),
                "confidence": m.confidence,
                "mean_deviation": m.detail["mean_value_deviation"],
                "coverage": m.detail.get("recipient_coverage"),
            }
            for m in detect_fan_out_fan_in(flows)
        ],
        "path": None
        if path is None
        else {"nodes": list(path.nodes), "traced_usd": getattr(path, "traced_value_usd", None)},
        "max_flow_usd": max_flow_min_cut(flows, "V", "X").max_flow_usd,
    }


# --- risk ------------------------------------------------------------------------------
def risk_monotonicity(trials=20_000):
    """Add one more adverse factor to a random set; count how often the score falls."""
    weights = [0.30, 0.25, 0.20, 0.15, 0.10, 0.08, 0.07, 0.05, 0.05, 0.03, 0.02, 0.02]
    rng = random.Random(99)
    kinds = list(RiskFactorType)[: len(weights)]

    def factor(index):
        return RiskFactor(
            factor_type=kinds[index],
            severity=RiskSeverity.LOW,
            score=rng.uniform(10, 99),
            weight=weights[index],
            description="evaluation",
        )

    fell, drops = 0, []
    score = risk_scoring_engine._calculate_overall_score
    for _ in range(trials):
        chosen = rng.sample(range(len(weights)), rng.randint(2, 7))
        factors = [factor(i) for i in chosen[:-1]]
        before = score(factors)
        after = score([*factors, factor(chosen[-1])])
        if after < before - 1e-9:
            fell += 1
            drops.append(before - after)
    return {
        "trials": trials,
        "score_fell_pct": round(100 * fell / trials, 2),
        "mean_drop": round(statistics.mean(drops), 2) if drops else 0.0,
        "largest_drop": round(max(drops), 2) if drops else 0.0,
    }


def gtx(i, value, seconds, method="transfer", symbol="ETH", token=None, chain="Ethereum", usd=None):
    return GraphTransaction(
        tx_hash=f"0x{i:064x}",
        chain=chain,
        block_number=1,
        timestamp=T0 + timedelta(seconds=seconds),
        from_address="0xaaa",
        to_address=f"0x{i:040x}",
        value=value,
        value_usd=usd,
        token_symbol=symbol,
        token_address=token,
        method=method,
    )


async def _assess(wallet, transactions, context=None):
    result = await risk_scoring_engine.assess_wallet(wallet, transactions, graph_context=context)
    return {
        "score": round(result.overall_score, 2),
        "level": getattr(result.risk_level, "value", str(result.risk_level)),
        "active": {f.factor_type.value: f.score for f in result.factors if f.score > 0},
    }


def risk_scenarios():
    wallet = GraphWallet(address="0xsuspect", chain="Ethereum")

    def mixer(hops):
        return {
            "mixer_interactions": [
                {"mixer": {"name": "Mixer", "address": "0xmix"}, "hops": hops, "weight": 1.0}
            ]
        }

    def eth(i, amount, seconds, method="transfer"):
        return gtx(i, str(int(amount * 10**18)), seconds, method=method)

    rounds = [eth(i, 5, i * 3600) for i in range(5)]
    dust = [gtx(i, str(10**13), i * 3600) for i in range(4)]
    calls = [eth(i, 1.37, i * 3600, "swap") for i in range(11)]
    cases = [
        ("Mixer, 1 hop", [], mixer(1)),
        ("Mixer, 2 hops", [], mixer(2)),
        ("Mixer, 1 hop + contract calls", calls, mixer(1)),
        ("Mixer, 1 hop + round amounts", rounds, mixer(1)),
        ("Mixer, 1 hop + dusting", dust, mixer(1)),
        ("Round amounts", rounds, None),
        ("Large transfer", [eth(0, 150.5, 0)], None),
        ("Dusting", dust, None),
    ]

    async def run():
        return [
            {"scenario": name, **(await _assess(wallet, txs, context))}
            for name, txs, context in cases
        ]

    return asyncio.run(run())


def token_decimals():
    """Assets that do not use 18 decimals, written in base units."""
    usdt = "0xdac17f958d2ee523a2206206994597c13d831ec7"
    wbtc = "0x2260fac5e5542a773aa44fbcfedf7c193bc2c599"
    cases = {
        "USDT, four transfers of 1,000,000": (
            "Ethereum",
            [
                gtx(i, str(1_000_000 * 10**6), i * 3600, symbol="USDT", token=usdt, usd=1_000_000)
                for i in range(4)
            ],
        ),
        "WBTC, four transfers of 5": (
            "Ethereum",
            [
                gtx(i, str(5 * 10**8), i * 3600, symbol="WBTC", token=wbtc, usd=300_000)
                for i in range(4)
            ],
        ),
        "TRX, four transfers of 5,000,000": (
            "Tron",
            [
                gtx(i, str(5_000_000 * 10**6), i * 3600, symbol="TRX", chain="Tron", usd=500_000)
                for i in range(4)
            ],
        ),
        "BTC, four transfers of 5": (
            "Bitcoin",
            [
                gtx(i, str(5 * 10**8), i * 3600, symbol="BTC", chain="Bitcoin", usd=300_000)
                for i in range(4)
            ],
        ),
    }

    async def run():
        return {
            name: (await _assess(GraphWallet(address="0xsuspect", chain=chain), txs))["active"]
            for name, (chain, txs) in cases.items()
        }

    return asyncio.run(run())


# --- access control --------------------------------------------------------------------
def access_control():
    """Operations whose dependencies include the signed-in user, from the route table."""
    from src.api.v1 import api_router
    from src.auth import get_current_user

    def requires_user(dependant):
        return any(d.call is get_current_user or requires_user(d) for d in dependant.dependencies)

    operations, open_routes = 0, []
    for included in api_router.routes:
        # FastAPI resolves included routers lazily; the context carries the
        # dependencies added at include time.
        contexts = (
            included.effective_route_contexts()
            if hasattr(included, "effective_route_contexts")
            else [included]
        )
        for route in contexts:
            for method in sorted(route.methods):
                operations += 1
                if not requires_user(route.dependant):
                    open_routes.append(f"{method} {route.path}")

    return {
        "operations": operations,
        "require_sign_in": operations - len(open_routes),
        "open": len(open_routes),
        "open_routes": open_routes,
    }


# --- evidence manifest -----------------------------------------------------------------
def _records(n):
    return [
        evidence.EvidenceRecord(
            record_id=f"0x{i:064x}",
            record_type="transaction",
            source="synthetic",
            payload={
                "tx_hash": f"0x{i:064x}",
                "block_number": i,
                "value": str(10**18 + i),
                "value_usd": i * 1.5,
            },
        )
        for i in range(n)
    ]


def _certify(items):
    return evidence.build_certificate(
        items, case_number="EVAL-1", investigating_officer="Evaluation", generated_at=T0
    )


def evidence_manifest(trials=200):
    base = _records(101)
    certificate = _certify(base)
    detected = {"modify": 0, "delete": 0, "swap": 0, "append": 0}
    for trial in range(trials):
        rng = seeded(12_000, trial)
        i, j = rng.sample(range(len(base)), 2)
        modified = list(base)
        modified[i] = replace(
            base[i], payload={**base[i].payload, "value": base[i].payload["value"] + "0"}
        )
        swapped = list(base)
        swapped[i], swapped[j] = swapped[j], swapped[i]
        variants = {
            "modify": modified,
            "delete": base[:i] + base[i + 1 :],
            "swap": swapped,
            "append": [*base, base[i]],
        }
        for name, items in variants.items():
            detected[name] += not evidence.verify_certificate(certificate, items)[0]
    out = {
        "trials_per_change": trials,
        "detected_pct": {k: round(100 * v / trials, 1) for k, v in detected.items()},
    }
    hashes = [evidence.sha256_of_record(r) for r in base]
    out["duplicate_last_record_root_unchanged"] = evidence.merkle_root(
        hashes
    ) == evidence.merkle_root([*hashes, hashes[-1]])
    if hasattr(evidence, "merkle_proof"):
        proofs = []
        for n in (100, 1_000, 10_000, 100_000):
            items = [evidence.sha256_of_record(r) for r in _records(n)]
            root = evidence.merkle_root(items)
            accepted = rejected = longest = 0
            for trial in range(100):
                index = seeded(n, trial).randrange(n)
                proof = evidence.merkle_proof(items, index)
                longest = max(longest, len(proof))
                accepted += evidence.verify_inclusion(items[index], proof, root)
                rejected += not evidence.verify_inclusion(items[(index + 1) % n], proof, root)
            proofs.append(
                {
                    "records": n,
                    "max_proof_steps": longest,
                    "valid_accepted": accepted,
                    "wrong_record_rejected": rejected,
                }
            )
        out["inclusion_proofs"] = proofs
    timings = []
    for n in (100, 1_000, 10_000):
        items = _records(n)
        build, check = [], []
        for _ in range(7):
            start = time.perf_counter()
            made = _certify(items)
            build.append((time.perf_counter() - start) * 1000)
            start = time.perf_counter()
            evidence.verify_certificate(made, items)
            check.append((time.perf_counter() - start) * 1000)
        timings.append(
            {
                "records": n,
                "build_ms": round(statistics.median(build), 2),
                "verify_ms": round(statistics.median(check), 2),
            }
        )
    out["timings"] = timings
    return out


JOBS = {
    "worked_example": worked_example,
    "taint_dilution": taint_dilution,
    "taint_incomplete": taint_incomplete,
    "same_block": same_block,
    "risk_monotonicity": risk_monotonicity,
    "risk_scenarios": risk_scenarios,
    "token_decimals": token_decimals,
    "access_control": access_control,
    "evidence_manifest": evidence_manifest,
}


def main():
    args = sys.argv[1:]
    out = Path(__file__).with_name("behaviour_after.json")
    if "--out" in args:
        index = args.index("--out")
        out = Path(__file__).with_name(args[index + 1])
        del args[index : index + 2]
    results = json.loads(out.read_text(encoding="utf-8")) if args and out.exists() else {}
    for name, job in JOBS.items():
        if args and name not in args:
            continue
        start = time.perf_counter()
        results[name] = job()
        out.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
        print(name, f"{time.perf_counter() - start:.1f}s", json.dumps(results[name]), flush=True)


if __name__ == "__main__":
    main()
