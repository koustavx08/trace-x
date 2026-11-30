"""Precision, recall, F1 and false-positive rate of the detection engines.

    cd apps/api
    python ../../docs/overleaf/experiments/evaluate_detection.py [name ...]

To measure another version of the code:

    TRACEX_API_ROOT=/path/to/old/apps/api python .../evaluate_detection.py \
        --out detection_before.json

The motif experiments are scored per scenario. A positive scenario holds one
planted structure and counts as found only if a match covers that structure. A
negative scenario holds no planted structure and counts as a false positive if
the detector reports anything at all.
"""

# ruff: noqa: I001
from __future__ import annotations

import json
import sys
import time
from dataclasses import replace
from pathlib import Path

# common must be imported first: it puts the chosen apps/api on sys.path.
from common import accepts, background, log_uniform, scores, seeded, tx

from src.analytics.clustering_engine import build_clusters
from src.analytics.correlation_engine import match_bridge_transfers
from src.analytics.flow_engine import flow_weighted_path
from src.analytics.motif_engine import (
    detect_cycles,
    detect_fan_out_fan_in,
    detect_peel_chain,
)


TRIALS = 200


def motif_table(positive, negatives, detect, found):
    """Score one detector over equal numbers of positive and negative scenarios."""
    per_kind = TRIALS
    total_positive = per_kind * len(negatives)
    tp = 0
    for trial in range(total_positive):
        flows, truth = positive(seeded(1000, trial))
        tp += any(found(match, truth) for match in detect(flows))
    flagged = {}
    for index, (name, build) in enumerate(negatives.items()):
        flagged[name] = sum(
            bool(detect(build(seeded(100_000 * (index + 1), trial)))) for trial in range(per_kind)
        )
    fp = sum(flagged.values())
    out = scores(tp, fp, total_positive - tp, per_kind * len(negatives) - fp)
    out["flagged_pct_by_negative"] = {k: round(100 * v / per_kind, 1) for k, v in flagged.items()}
    return out


def random_traffic(rng):
    return background(rng, 1000, 500)


# --- fan-out / fan-in ----------------------------------------------------------------
def fan_positive(rng):
    mules = rng.randint(3, 8)
    max_delay = rng.choice((10, 30, 60, 120, 240)) * 60
    max_fee = rng.choice((0.03, 0.10, 0.20))
    flows = background(rng, 500, 300)
    start = rng.uniform(3600, 40_000)
    for m in range(mules):
        amount = rng.uniform(8_000, 12_000)
        sent = start + rng.uniform(0, 120)
        flows.append(tx(f"o{m}", "src", f"mule{m}", amount, sent))
        kept = amount * (1 - rng.uniform(0, max_fee))
        flows.append(tx(f"i{m}", f"mule{m}", "sink", kept, sent + rng.uniform(0, max_delay)))
    return flows, {"delay_min": max_delay // 60}


def payroll(rng, employees=20):
    """Staff are paid together; each later moves part of the salary to one exchange."""
    flows = []
    for e in range(employees):
        salary = rng.uniform(8_000, 12_000)
        paid = 3600 + rng.uniform(0, 120)
        flows.append(tx(f"sal{e}", "employer", f"staff{e}", salary, paid))
        moved = salary * rng.uniform(0.2, 1.0)
        flows.append(tx(f"dep{e}", f"staff{e}", "exchange", moved, paid + rng.uniform(0, 86_400)))
    return flows


def pass_through_payroll(rng, employees=20):
    """As payroll, but 90 to 100 percent of each salary goes to the same account."""
    flows = []
    for e in range(employees):
        salary = rng.uniform(8_000, 12_000)
        paid = 3600 + rng.uniform(0, 120)
        flows.append(tx(f"sal{e}", "employer", f"staff{e}", salary, paid))
        moved = salary * rng.uniform(0.90, 1.0)
        flows.append(tx(f"dep{e}", f"staff{e}", "exchange", moved, paid + rng.uniform(0, 86_400)))
    return flows


def agent_remittance(rng):
    """Legitimate but shaped like layering: agents remit what they receive within hours."""
    flows = []
    for a in range(8):
        amount = rng.uniform(8_000, 12_000)
        paid = 3600 + rng.uniform(0, 120)
        flows.append(tx(f"adv{a}", "head_office", f"agent{a}", amount, paid))
        flows.append(
            tx(
                f"rem{a}",
                f"agent{a}",
                "settlement",
                amount * rng.uniform(0.95, 1.0),
                paid + rng.uniform(300, 7200),
            )
        )
    return flows


def fan():
    return motif_table(
        fan_positive,
        {
            "random": random_traffic,
            "payroll": payroll,
            "pass_through_payroll": pass_through_payroll,
            "agent_remittance": agent_remittance,
        },
        detect_fan_out_fan_in,
        lambda m, _: (
            m.detail["source"] == "src"
            and m.detail["sink"] == "sink"
            and m.detail["mule_count"] >= 3
        ),
    )


def fan_by_delay():
    rows = []
    for delay in (10, 30, 60, 120, 240, 360):
        found = 0
        for trial in range(TRIALS):
            rng = seeded(2000, trial)
            flows = background(rng, 500, 300)
            start = rng.uniform(3600, 40_000)
            for m in range(5):
                amount = rng.uniform(8_000, 12_000)
                sent = start + rng.uniform(0, 120)
                flows.append(tx(f"o{m}", "src", f"mule{m}", amount, sent))
                kept = amount * (1 - rng.uniform(0, 0.03))
                flows.append(
                    tx(
                        f"i{m}",
                        f"mule{m}",
                        "sink",
                        kept,
                        sent + rng.uniform(0, delay * 60),
                    )
                )
            found += any(
                m.detail["source"] == "src" and m.detail["sink"] == "sink"
                for m in detect_fan_out_fan_in(flows)
            )
        rows.append({"max_delay_min": delay, "detected_pct": round(100 * found / TRIALS, 1)})
    return rows


def fan_with_decoys():
    """The source also pays unrelated wallets in the same burst."""
    rows = []
    for decoys in (0, 3, 5, 6, 10):
        found = 0
        for trial in range(TRIALS):
            rng = seeded(2500, trial)
            flows = background(rng, 500, 300)
            start = rng.uniform(3600, 40_000)
            for m in range(5):
                amount = rng.uniform(8_000, 12_000)
                sent = start + rng.uniform(0, 120)
                flows.append(tx(f"o{m}", "src", f"mule{m}", amount, sent))
                flows.append(
                    tx(
                        f"i{m}",
                        f"mule{m}",
                        "sink",
                        amount * rng.uniform(0.97, 1.0),
                        sent + rng.uniform(0, 1200),
                    )
                )
            for d in range(decoys):
                flows.append(
                    tx(
                        f"d{d}",
                        "src",
                        f"decoy{d}",
                        rng.uniform(100, 2_000),
                        start + rng.uniform(0, 120),
                    )
                )
            found += any(
                m.detail["source"] == "src" and m.detail["sink"] == "sink"
                for m in detect_fan_out_fan_in(flows)
            )
        rows.append({"decoys": decoys, "detected_pct": round(100 * found / TRIALS, 1)})
    return rows


# --- peel chains -----------------------------------------------------------------------
def peel_positive(rng):
    """3 to 8 peeling hops with uneven shares and gaps, some split or followed by a relay."""
    flows = background(rng, 500, 300)
    clock = rng.uniform(1000, 20_000)
    held = 100_000.0
    flows.append(tx("p_entry", "p_src", "p0", held, clock))
    node = 0
    planted = set()
    peeling = rng.randint(3, 8)
    relayed = False
    done = 0
    while done < peeling:
        clock += log_uniform(rng, 300, 172_800)
        relay = done > 0 and not relayed and rng.random() < 0.15
        ratio = 0.0 if relay else rng.uniform(0.01, 0.5)
        forward = held * (1 - ratio)
        name = f"p_f{node}"
        flows.append(tx(name, f"p{node}", f"p{node + 1}", forward, clock))
        planted.add(name)
        if not relay:
            parts = rng.randint(2, 3) if rng.random() < 0.2 else 1
            for part in range(parts):
                side = f"p_s{node}_{part}"
                flows.append(
                    tx(
                        side,
                        f"p{node}",
                        f"p_side{node}_{part}",
                        held * ratio / parts,
                        clock + 1 + part,
                    )
                )
                planted.add(side)
            done += 1
        relayed = relay
        held = forward
        node += 1
    return flows, {"hashes": planted, "wallets": {f"p{i}" for i in range(node + 1)}}


def supply_chain(rng):
    """Legitimate: each business pays most of a receipt onward and spends the rest."""
    flows = background(rng, 500, 300)
    clock = rng.uniform(1000, 20_000)
    held = 100_000.0
    flows.append(tx("s_entry", "buyer", "firm0", held, clock))
    for hop in range(rng.randint(3, 6)):
        clock += rng.uniform(86_400, 5 * 86_400)
        spend = rng.uniform(0.15, 0.45)
        forward = held * (1 - spend)
        flows.append(tx(f"s_f{hop}", f"firm{hop}", f"firm{hop + 1}", forward, clock))
        flows.append(tx(f"s_s{hop}", f"firm{hop}", f"cost{hop}", held * spend, clock + 60))
        held = forward
    return flows


def household(rng):
    """Legitimate: a salary is spent in small purchases and the rest saved once."""
    flows = background(rng, 500, 300)
    flows.append(tx("h_pay", "employer", "person", 8_000, 3600))
    left, clock = 8_000.0, 3600.0
    for i in range(rng.randint(3, 8)):
        clock += rng.uniform(3600, 86_400)
        cost = left * rng.uniform(0.02, 0.15)
        flows.append(tx(f"h_buy{i}", "person", f"shop{i}", cost, clock))
        left -= cost
    flows.append(tx("h_save", "person", "savings", left * 0.9, clock + 3600))
    flows.append(tx("h_rent", "savings", "landlord", left * 0.3, clock + 7200))
    return flows


def peel():
    def found(match, truth):
        return (
            len(truth["wallets"] & set(match.addresses)) >= 3
            and len(truth["hashes"] & set(match.tx_hashes)) >= 3
        )

    return motif_table(
        peel_positive,
        {
            "random": random_traffic,
            "supply_chain": supply_chain,
            "household": household,
        },
        detect_peel_chain,
        found,
    )


# --- cycles -------------------------------------------------------------------------------
def cycle_positive(rng):
    density = rng.choice((500, 1000, 2000))
    k = rng.choice((2, 3, 4, 6))
    flows = background(rng, density, 500)
    ring = [f"bg_w{i}" for i in rng.sample(range(500), k)]
    clock = rng.uniform(1000, 40_000)
    for hop in range(k):
        flows.append(
            tx(
                f"c{hop}",
                ring[hop],
                ring[(hop + 1) % k],
                9_000 - hop * 50,
                clock + hop * 600,
            )
        )
    return flows, {
        "ring": set(ring),
        "hashes": {f"c{h}" for h in range(k)},
        "k": k,
        "n": density,
    }


def cycle_found(match, truth):
    return set(match.addresses) == truth["ring"] and bool(truth["hashes"] & set(match.tx_hashes))


def random_traffic_mixed(rng):
    return background(rng, rng.choice((500, 1000, 2000)), 500)


def refunds(rng):
    """Legitimate: customers pay merchants and are refunded within a day."""
    flows = []
    for i in range(10):
        paid = rng.uniform(1000, 40_000)
        value = rng.uniform(50, 500)
        flows.append(tx(f"buy{i}", f"cust{i}", f"merch{i}", value, paid))
        flows.append(
            tx(
                f"ref{i}",
                f"merch{i}",
                f"cust{i}",
                value * rng.uniform(0.9, 1.0),
                paid + rng.uniform(600, 40_000),
            )
        )
    return flows


def cycle():
    return motif_table(
        cycle_positive,
        {"random": random_traffic_mixed, "refunds": refunds},
        detect_cycles,
        cycle_found,
    )


def random_cycle_matches():
    """How many loops are reported on random traffic alone."""
    rows = []
    for density in (500, 1000, 2000):
        matches = flagged = 0
        for trial in range(100):
            found = detect_cycles(background(seeded(3000 + density, trial), density, 500))
            matches += len(found)
            flagged += bool(found)
        rows.append(
            {
                "transfers": density,
                "graphs": 100,
                "matches": matches,
                "graphs_flagged_pct": flagged,
            }
        )
    return rows


def cycle_by_length():
    rows = []
    for density in (500, 1000, 2000):
        row = {"transfers": density, "detected_pct": {}}
        for k in (2, 3, 4, 6):
            found = 0
            for trial in range(100):
                rng = seeded(8000, trial)
                flows = background(rng, density, 500)
                ring = [f"bg_w{i}" for i in rng.sample(range(500), k)]
                clock = rng.uniform(1000, 40_000)
                for hop in range(k):
                    flows.append(
                        tx(
                            f"c{hop}",
                            ring[hop],
                            ring[(hop + 1) % k],
                            9_000 - hop * 50,
                            clock + hop * 600,
                        )
                    )
                truth = {"ring": set(ring), "hashes": {f"c{h}" for h in range(k)}}
                found += any(cycle_found(m, truth) for m in detect_cycles(flows))
            row["detected_pct"][str(k)] = found
        rows.append(row)
    return rows


# --- gas-funding clustering -------------------------------------------------------------------
def clustering_trial(rng, shared_with_others):
    """A controller and a paying service both seed new wallets.

    Burners that have moved mostly pay one collector. The service's customers
    pay an exchange, one of 30 small merchants or an address nobody else uses.
    `shared_with_others` controls whether the merchants are also paid by
    unrelated established wallets.
    """
    flows = []
    spread = rng.choice((30, 60, 120, 240)) * 60
    burners = [f"burner{i}" for i in range(12)]
    for i, burner in enumerate(burners):
        flows.append(
            tx(
                f"g{i}",
                "controller",
                burner,
                rng.uniform(5, 40),
                rng.uniform(0, spread),
            )
        )
    moved_share = rng.uniform(0.5, 1.0)
    for i, burner in enumerate(burners):
        if rng.random() < moved_share:
            flows.append(
                tx(
                    f"m{i}",
                    burner,
                    "collector",
                    rng.uniform(2_000, 9_000),
                    spread + rng.uniform(60, 86_400),
                )
            )
    rate = rng.choice((1, 2, 4, 8))
    customers = [f"customer{i}" for i in range(rate * 24)]
    for i, customer in enumerate(customers):
        joined = rng.uniform(0, 86_400)
        flows.append(tx(f"w{i}", "service", customer, rng.uniform(5, 50), joined))
        if rng.random() < 0.6:
            roll = rng.random()
            if roll < 0.3:
                payee = "exchange_hot_wallet"
            elif roll < 0.7:
                payee = f"merchant{rng.randrange(30)}"
            else:
                payee = f"private{i}"
            flows.append(
                tx(
                    f"cs{i}",
                    customer,
                    payee,
                    rng.uniform(5, 40),
                    joined + rng.uniform(60, 86_400),
                )
            )
    if shared_with_others:
        for m in range(30):
            for j in range(20):
                flows.append(
                    tx(
                        f"est{m}_{j}",
                        f"old{m}_{j}",
                        f"merchant{m}",
                        rng.uniform(10, 500) + 60,
                        rng.uniform(0, 172_800),
                    )
                )
    return flows, ["controller", *burners], ["service", *customers]


def clustering(shared_with_others=True):
    tp = fp = fn = tn = 0
    for trial in range(TRIALS):
        flows, owned, others = clustering_trial(seeded(9000, trial), shared_with_others)
        options = {"cospend": False}
        if accepts(build_clusters, "known_services"):
            options["known_services"] = ("exchange_hot_wallet",)
        label = {}
        for number, cluster in enumerate(build_clusters(flows, **options)):
            for member in cluster.members:
                label[member] = number
        nodes = owned + others
        truth = set(owned)
        # Pair counts over every pair of funders and funded wallets.
        positives = len(owned) * (len(owned) - 1) // 2
        pairs = len(nodes) * (len(nodes) - 1) // 2
        grouped = {}
        for node in nodes:
            if node in label:
                total, same = grouped.get(label[node], (0, 0))
                grouped[label[node]] = (total + 1, same + (node in truth))
        predicted = sum(total * (total - 1) // 2 for total, _ in grouped.values())
        correct = sum(same * (same - 1) // 2 for _, same in grouped.values())
        tp += correct
        fp += predicted - correct
        fn += positives - correct
        tn += pairs - positives - (predicted - correct)
    return scores(tp, fp, fn, tn)


# --- cross-chain bridge matching -----------------------------------------------------------------
def bridge_trial(rng, noise, identified_share):
    """100 deposits with a release in the data, 100 without, and unrelated arrivals."""
    outbound, inbound, truth, unmatched = [], [], set(), set()
    has_identifier = accepts(match_bridge_transfers, "identifier_window_seconds")
    for i in range(200):
        value = rng.lognormvariate(6, 1.5)
        sent = rng.uniform(0, 82_000)
        # Each leg is decoded independently, so some pairs have one identifier.
        # Both draws are always made, so every code version sees the same data.
        reference = {"bridge_protocol": "demo", "bridge_reference": f"ref{i}"}
        deposit_decoded = rng.random() < identified_share
        release_decoded = rng.random() < identified_share
        extra = reference if has_identifier and deposit_decoded else {}
        release_extra = reference if has_identifier and release_decoded else {}
        user = f"user{i}"
        out = replace(tx(f"dep{i}", user, "bridge", value, sent, **extra), chain="ethereum")
        outbound.append(out)
        fee = rng.uniform(0.0005, 0.01)
        arrive = sent + rng.uniform(60, 1800)
        recipient = user if rng.random() < 0.7 else f"fresh{i}"
        if i < 100:
            release = tx(
                f"rel{i}",
                "bridge_out",
                recipient,
                value * (1 - fee),
                arrive,
                **release_extra,
            )
            inbound.append(replace(release, chain="polygon"))
            truth.add((f"dep{i}", f"rel{i}"))
        else:
            unmatched.add(f"dep{i}")
    for j in range(noise):
        other = tx(
            f"n{j}",
            f"x{j}",
            f"y{j}",
            rng.lognormvariate(6, 1.5),
            rng.uniform(0, 86_400),
        )
        inbound.append(replace(other, chain="polygon"))
    return outbound, inbound, truth, unmatched


def bridge_row(noise, identified_share, strict=True, trials=20):
    tp = fp = fn = 0
    wrong_unmatched = total_unmatched = 0
    for trial in range(trials):
        outbound, inbound, truth, unmatched = bridge_trial(
            seeded(11_000, trial), noise, identified_share
        )
        options = {}
        if accepts(match_bridge_transfers, "strict_identifiers"):
            options["strict_identifiers"] = strict
        matches = match_bridge_transfers(outbound, inbound, **options)
        correct = sum((m.source_tx, m.destination_tx) in truth for m in matches)
        tp += correct
        fp += len(matches) - correct
        fn += len(truth) - correct
        wrong_unmatched += len({m.source_tx for m in matches} & unmatched)
        total_unmatched += len(unmatched)
    out = scores(tp, fp, fn)
    out["fpr_pct"] = round(100 * wrong_unmatched / total_unmatched, 2)
    return out


def bridge():
    if accepts(match_bridge_transfers, "identifier_window_seconds"):
        modes = ((0.0, True), (0.5, True), (0.5, False), (1.0, True), (1.0, False))
    else:
        modes = ((0.0, True),)
    return [
        {
            "noise_transfers": noise,
            "identified_share": share,
            "strict": strict,
            **bridge_row(noise, share, strict),
        }
        for noise in (1_000, 5_000, 20_000)
        for share, strict in modes
    ]


# --- path selection among high-value unrelated transfers ------------------------------------
def path_trial(rng):
    """A time-ordered corridor carrying the stolen sum, among larger unrelated transfers."""
    hops = rng.randint(2, 6)
    stolen = rng.uniform(20_000, 80_000)
    nodes = ["victim", *[f"n{i}" for i in range(hops - 1)], "cashout"]
    flows = background(rng, 500, 300)
    held, clock = stolen, 10_000.0
    for i in range(hops):
        flows.append(tx(f"h{i}", nodes[i], nodes[i + 1], held, clock))
        held *= 1 - rng.uniform(0, 0.02)
        clock += rng.uniform(60, 3600)
    # An unrelated high-value route between the same two ends.
    whale = stolen * rng.uniform(10, 100)
    detour = ["victim", *[f"whale{i}" for i in range(rng.randint(1, 3))], "cashout"]
    for i in range(len(detour) - 1):
        flows.append(
            tx(
                f"wh{i}",
                detour[i],
                detour[i + 1],
                whale * rng.uniform(0.95, 1.05),
                rng.uniform(0, 40_000),
            )
        )
    # Unrelated large payments between wallets on the corridor.
    for j in range(4):
        a, b = sorted(rng.sample(range(len(nodes)), 2))
        flows.append(
            tx(
                f"big{j}",
                nodes[a],
                nodes[b],
                stolen * rng.uniform(5, 50),
                rng.uniform(0, 40_000),
            )
        )
    return flows, nodes, stolen


def path():
    variants = {"no_amount": False}
    if accepts(flow_weighted_path, "amount_usd"):
        variants["with_amount"] = True
    out = {}
    for name, use_amount in variants.items():
        right = answered = 0
        for trial in range(TRIALS * 2):
            flows, nodes, stolen = path_trial(seeded(13_000, trial))
            options = {"amount_usd": stolen} if use_amount else {}
            result = flow_weighted_path(flows, "victim", "cashout", max_hops=8, **options)
            if result is not None:
                answered += 1
                right += list(result.nodes) == nodes
        out[name] = {
            "trials": TRIALS * 2,
            "exact_path_pct": round(100 * right / (TRIALS * 2), 1),
            "precision_pct": round(100 * right / answered, 1) if answered else 0.0,
        }
    return out


JOBS = {
    "fan": fan,
    "fan_by_delay": fan_by_delay,
    "fan_with_decoys": fan_with_decoys,
    "peel": peel,
    "cycle": cycle,
    "cycle_by_length": cycle_by_length,
    "random_cycle_matches": random_cycle_matches,
    "clustering": clustering,
    "clustering_isolated_merchants": lambda: clustering(shared_with_others=False),
    "bridge": bridge,
    "path": path,
}


def main():
    args = sys.argv[1:]
    out = Path(__file__).with_name("detection_after.json")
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
        print(
            name,
            f"{time.perf_counter() - start:.1f}s",
            json.dumps(results[name]),
            flush=True,
        )


if __name__ == "__main__":
    main()
