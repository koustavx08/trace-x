"""Temporal subgraph / laundering-motif mining (spec 2.4).

Launderers do not hide in the *values* they move -- those are trivially
randomised -- they hide in plain sight in the *shape* and *timing* of the
movement. Three shapes account for most of what an investigator actually
chases in a task-scam or investment-fraud case:

* **fan-out / fan-in (smurfing)** -- one source splits a seized amount across
  N mule wallets which each forward their slice into a single exchange
  deposit, so no individual hop trips a reporting threshold;
* **peel chain** -- value walks down a corridor of hops, each hop shaving a
  small slice off to a VASP (cash-out) while forwarding the bulk onward;
* **cycle / U-turn** -- funds return to an address they already visited,
  which is wash trading or an attempt to fabricate trading history.

Fans are matched with **VF2 subgraph isomorphism** and peel chains and cycles
with time-ordered walks, each with a temporal constraint layered on top:

    Delta t = t(tx_{i+1}) - t(tx_i) <= T_max

Structure alone is not evidence: a "source -> 4 mules -> exchange" shape that
plays out over eight months is an ordinary payroll fan-out. It is the shape
*plus* the clock that makes it a laundering motif, so every detector here
enforces both and reports the observed span it matched on.

This module is pure: it takes `Transfer` records and returns `MotifMatch`
records. No Neo4j, no Postgres, no network -- the caller normalises whatever
store it reads from into `Transfer` first (see `src.analytics.types`).
"""

from __future__ import annotations

import inspect
from bisect import bisect_left, bisect_right
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

import networkx as nx
import structlog
from networkx.algorithms import isomorphism as iso

from src.analytics.types import Transfer

logger = structlog.get_logger(__name__)

# ---------------------------------------------------------------------------
# Work caps.
#
# Every one of these bounds an otherwise exponential search so that a graph of
# a few thousand transfers still answers in a couple of seconds. They are
# deliberately generous relative to real case data (a traced case is hundreds
# of wallets, not millions) and every truncation is applied to a
# deterministically sorted list, so capping never makes the output flaky --
# only, in a pathological graph, incomplete. Truncation is logged.
# ---------------------------------------------------------------------------

#: Source/sink pairs carried into the VF2 stage, strongest (most shared mules)
#: first. Pair enumeration itself is cheap; VF2 is not.
_MAX_CANDIDATE_PAIRS = 500

#: Widest fan template we build. VF2's cost grows with template size, and a
#: 9-mule smurf is already proven at 8 -- past `min_mules` extra mules change
#: the confidence, not the verdict.
_MAX_TEMPLATE_MULES = 8

#: Per (source, mule, sink) leg, how many parallel transfers we pair up when
#: looking for a temporally coherent in/out hop. Repeat hops between the same
#: two wallets are common; combinatorially pairing all of them is not useful.
_MAX_TX_PER_EDGE = 8

#: How far a peel chain may be walked before we call it a corridor and stop.
_MAX_CHAIN_DEPTH = 64

#: Distinct wallet rings one cycle search will report.
_MAX_CYCLES = 5000

#: Partial paths the cycle search may extend before it gives up. The search is
#: exhaustive below this budget; hitting it is logged and flagged on every match.
_MAX_CYCLE_STEPS = 3_000_000

#: Incomparable transfers kept per next wallet while extending one partial path.
_MAX_CYCLE_BRANCHES = 8

#: Confidence ceiling. A motif match is corroborating evidence, never proof --
#: legitimate business produces every one of these shapes occasionally -- so no
#: detector is allowed to report certainty.
_CONFIDENCE_CEILING = 0.95


@dataclass(frozen=True)
class MotifMatch:
    """One laundering motif found in the transfer graph.

    `window_seconds` is the *observed* span of the match (last timestamp minus
    first), not the window it was searched with: an investigator writing this
    into a report needs to say how tight the timing actually was.
    """

    motif: str
    addresses: tuple[str, ...]
    tx_hashes: tuple[str, ...]
    value_usd: float
    confidence: float
    window_seconds: float
    detail: dict[str, Any] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Shared graph preparation
# ---------------------------------------------------------------------------


def _clean(transfers: Sequence[Transfer]) -> list[Transfer]:
    """Drop what cannot carry a laundering signal and impose a stable order.

    Zero/negative-value transfers are approval calls, failed sends and dust
    sprays -- they create edges that no money crossed, which is exactly how a
    motif detector hallucinates a mule network. Self-loops are internal
    accounting (a contract moving its own balance) and would make every
    address a one-node cycle.
    """
    return sorted(
        (t for t in transfers if t.value_usd > 0 and t.from_address != t.to_address),
        key=lambda t: (t.timestamp, t.tx_hash, t.from_address, t.to_address),
    )


def _build_graph(cleaned: Sequence[Transfer]) -> nx.DiGraph:
    """Collapse transfers onto a wallet-to-wallet DiGraph.

    VF2 needs a simple digraph, so parallel transfers between the same pair
    live on one edge under `transfers` (kept in the timestamp order `_clean`
    established). Insertion order follows that same sorted order, which is
    what makes `nx.simple_cycles` enumerate deterministically below.
    """
    graph: nx.DiGraph[str] = nx.DiGraph()
    for transfer in cleaned:
        edge = graph.get_edge_data(transfer.from_address, transfer.to_address)
        if edge is None:
            graph.add_edge(transfer.from_address, transfer.to_address, transfers=[transfer])
        else:
            edge["transfers"].append(transfer)
    return graph


def _span_seconds(moments: Sequence[datetime]) -> float:
    return (max(moments) - min(moments)).total_seconds() if moments else 0.0


def _clamp(value: float) -> float:
    return max(0.0, min(1.0, value))


def _tx_hashes(transfers: Sequence[Transfer]) -> tuple[str, ...]:
    ordered = sorted(transfers, key=lambda t: (t.timestamp, t.tx_hash))
    return tuple(t.tx_hash for t in ordered)


# ---------------------------------------------------------------------------
# 1. Fan-out / fan-in (smurfing) -- VF2
# ---------------------------------------------------------------------------


def _fan_template(mule_count: int) -> nx.DiGraph:
    """The smurfing template: one source -> N mules -> one sink."""
    template: nx.DiGraph[str] = nx.DiGraph()
    for index in range(mule_count):
        mule = f"m{index}"
        template.add_edge("source", mule)
        template.add_edge(mule, "sink")
    return template


def _fan_candidates(graph: nx.DiGraph, min_mules: int) -> list[tuple[tuple[str, str], set[str]]]:
    """Shortlist (source, sink) pairs that could possibly host a fan template.

    VF2 is exponential in the general case, so it must never see the whole
    case graph: on a few thousand wallets the matcher would still be
    backtracking when the investigation is over. Degree is a cheap necessary
    condition -- a source needs `min_mules` out-edges and a sink needs
    `min_mules` in-edges -- and walking source -> mule -> sink directly yields
    the shared-mule set for each pair in roughly O(E * avg out-degree). VF2
    then runs only on the handful of nodes induced by a surviving pair, where
    it is cheap and where its answer is the one we actually want.
    """
    shared: dict[tuple[str, str], set[str]] = {}
    for source in graph:
        if graph.out_degree(source) < min_mules:
            continue
        for mule in graph.successors(source):
            for sink in graph.successors(mule):
                if sink == source:
                    continue
                if graph.in_degree(sink) < min_mules:
                    continue
                shared.setdefault((source, sink), set()).add(mule)

    candidates = [(pair, mules) for pair, mules in shared.items() if len(mules) >= min_mules]
    # Strongest fans first, address-ordered for ties, so the cap below is
    # deterministic and keeps the most incriminating pairs.
    candidates.sort(key=lambda item: (-len(item[1]), item[0]))
    if len(candidates) > _MAX_CANDIDATE_PAIRS:
        logger.info(
            "motif_fan_candidates_truncated",
            found=len(candidates),
            kept=_MAX_CANDIDATE_PAIRS,
        )
        candidates = candidates[:_MAX_CANDIDATE_PAIRS]
    return candidates


def _confirm_fan_template(
    graph: nx.DiGraph,
    source: str,
    sink: str,
    mules: set[str],
    min_mules: int,
) -> int:
    """Widest fan template VF2 can embed in this pair's induced subgraph.

    Templates are built from `min_mules` upward and the search stops at the
    first width that fails: a source cannot feed k+1 mules into a sink if it
    cannot feed k, so anything wider is unreachable. Monomorphism rather than
    induced isomorphism is the right relation here -- mules that also pay each
    other are still mules, and an induced match would reject the whole fan
    because of one such extra edge.
    """
    ordered = sorted(mules)[:_MAX_TEMPLATE_MULES]
    induced = graph.subgraph([source, sink, *ordered])
    confirmed = 0
    for width in range(min_mules, len(ordered) + 1):
        matcher = iso.DiGraphMatcher(induced, _fan_template(width))
        if not matcher.subgraph_is_monomorphic():
            break
        confirmed = width
    return confirmed


def _allowed_deviation(
    gap: float,
    *,
    base_window: int,
    max_window: int,
    loose: float,
    strict: float,
) -> float:
    """Value deviation a leg may show, given how long the mule held the funds.

    Inside the base window the loose tolerance applies. Beyond it the tolerance
    tightens linearly, reaching `strict` at `max_window`: the slower a forward
    is, the more closely its amount has to match before it counts as a leg.
    """
    if gap <= base_window or max_window <= base_window:
        return loose
    share = (gap - base_window) / (max_window - base_window)
    return loose - (loose - min(strict, loose)) * _clamp(share)


def _pair_hops(
    graph: nx.DiGraph,
    source: str,
    mule: str,
    sink: str,
    *,
    base_window: int,
    max_window: int,
    value_tolerance: float,
    strict_tolerance: float,
) -> tuple[Transfer, Transfer, float] | None:
    """Best in/out hop pair for one mule, or None if it never behaved like one.

    A mule holds funds briefly and forwards substantially what it received;
    an address that received 10 USD from the source and sent 40 000 USD to the
    exchange a month later is a coincidence of topology, not a leg of the fan.
    """
    inbound = graph[source][mule]["transfers"][:_MAX_TX_PER_EDGE]
    outbound = graph[mule][sink]["transfers"][:_MAX_TX_PER_EDGE]

    best: tuple[tuple[float, float, str], Transfer, Transfer, float] | None = None
    for received in inbound:
        for forwarded in outbound:
            gap = (forwarded.timestamp - received.timestamp).total_seconds()
            # Funds cannot be forwarded before they arrive.
            if gap < 0 or gap > max_window:
                continue
            deviation = abs(forwarded.value_usd - received.value_usd) / received.value_usd
            if deviation > _allowed_deviation(
                gap,
                base_window=base_window,
                max_window=max_window,
                loose=value_tolerance,
                strict=strict_tolerance,
            ):
                continue
            key = (gap, deviation, forwarded.tx_hash)
            if best is None or key < best[0]:
                best = (key, received, forwarded, deviation)
    if best is None:
        return None
    return best[1], best[2], best[3]


def _temporal_runs(
    legs: dict[str, tuple[Transfer, Transfer, float]],
    window_seconds: int,
) -> list[list[str]]:
    """Split a fan's legs into bursts separated by more than the window.

    This is where `Delta t <= T_max` bites. All the transfers of all the legs
    are laid on one timeline and cut wherever consecutive events are further
    apart than the window; a mule counts towards a burst only if *both* of its
    hops fall inside it. The classic failure this catches: the fan-out happens
    in one minute and the fan-in a week later, which is two bursts holding one
    orphaned hop each and therefore no complete mule in either.
    """
    events: list[tuple[datetime, str, str]] = []
    for mule, (received, forwarded, _) in legs.items():
        events.append((received.timestamp, received.tx_hash, mule))
        events.append((forwarded.timestamp, forwarded.tx_hash, mule))
    events.sort()

    runs: list[list[tuple[datetime, str, str]]] = []
    current: list[tuple[datetime, str, str]] = []
    for event in events:
        if current and (event[0] - current[-1][0]).total_seconds() > window_seconds:
            runs.append(current)
            current = []
        current.append(event)
    if current:
        runs.append(current)

    complete: list[list[str]] = []
    for run in runs:
        counts: dict[str, int] = {}
        for _, _, mule in run:
            counts[mule] = counts.get(mule, 0) + 1
        complete.append(sorted(mule for mule, count in counts.items() if count == 2))
    return complete


def detect_fan_out_fan_in(
    transfers: Sequence[Transfer],
    *,
    window_seconds: int = 1800,
    min_mules: int = 3,
    value_tolerance: float = 0.25,
    adaptive: bool = True,
    max_window_seconds: int = 21600,
    strict_tolerance: float = 0.05,
    min_coverage: float = 0.5,
) -> list[MotifMatch]:
    """Find smurfing fans: source -> N mules -> one collection point.

    Structural matching is VF2 (`DiGraphMatcher`) against a generated
    source -> N mules -> sink template; the temporal and value constraints are
    then applied to the matched pair to decide which mules genuinely
    participated in one burst.

    With `adaptive` set, two thresholds follow the evidence instead of being
    fixed:

    * a leg may take up to `max_window_seconds`, but the value tolerance
      tightens from `value_tolerance` to `strict_tolerance` as the delay grows
      past `window_seconds`;
    * the participating mules must be at least `min_coverage` of everyone the
      source paid around the same time. A payroll run in which a few of many
      recipients happen to pay the same exchange fails this test.

    `adaptive=False` applies the single fixed window and tolerance.
    """
    cleaned = _clean(transfers)
    if not cleaned:
        return []

    graph = _build_graph(cleaned)
    horizon = max(window_seconds, max_window_seconds) if adaptive else window_seconds
    paid_by: dict[str, list[Transfer]] = {}
    for transfer in cleaned:
        paid_by.setdefault(transfer.from_address, []).append(transfer)
    matches: list[MotifMatch] = []

    for (source, sink), mules in _fan_candidates(graph, min_mules):
        if _confirm_fan_template(graph, source, sink, mules, min_mules) < min_mules:
            continue

        legs: dict[str, tuple[Transfer, Transfer, float]] = {}
        for mule in sorted(mules):
            hops = _pair_hops(
                graph,
                source,
                mule,
                sink,
                base_window=window_seconds,
                max_window=horizon,
                value_tolerance=value_tolerance,
                strict_tolerance=strict_tolerance if adaptive else value_tolerance,
            )
            if hops is not None:
                legs[mule] = hops
        if len(legs) < min_mules:
            continue

        for participants in _temporal_runs(legs, horizon):
            if len(participants) < min_mules:
                continue

            burst = {mule: legs[mule] for mule in participants}
            coverage = _fan_coverage(paid_by[source], burst, window_seconds)
            if adaptive and coverage < min_coverage:
                continue
            matched = [t for leg in burst.values() for t in leg[:2]]
            fan_out = sum(leg[0].value_usd for leg in burst.values())
            fan_in = sum(leg[1].value_usd for leg in burst.values())
            deviations = [leg[2] for leg in burst.values()]
            gaps = [(leg[1].timestamp - leg[0].timestamp).total_seconds() for leg in burst.values()]
            span = _span_seconds([t.timestamp for t in matched])

            # More mules is a stronger smurf; tighter value pass-through and a
            # tighter burst both push towards deliberate layering rather than
            # an ordinary payout that happens to converge.
            breadth = _clamp(len(participants) / (min_mules * 2))
            fidelity = _clamp(
                1.0 - (sum(deviations) / len(deviations)) / value_tolerance
                if value_tolerance > 0
                else 1.0
            )
            tightness = _clamp(1.0 - span / horizon) if horizon > 0 else 0.0

            matches.append(
                MotifMatch(
                    motif="fan_out_fan_in",
                    addresses=(source, *participants, sink),
                    tx_hashes=_tx_hashes(matched),
                    value_usd=round(fan_out, 2),
                    confidence=round(
                        _CONFIDENCE_CEILING * (0.45 * breadth + 0.35 * fidelity + 0.20 * tightness),
                        3,
                    ),
                    window_seconds=span,
                    detail={
                        "source": source,
                        "sink": sink,
                        "mule_count": len(participants),
                        "mules": participants,
                        "fan_out_usd": round(fan_out, 2),
                        "fan_in_usd": round(fan_in, 2),
                        "max_hop_seconds": max(gaps),
                        "mean_value_deviation": round(sum(deviations) / len(deviations), 4),
                        "recipient_coverage": round(coverage, 4),
                    },
                )
            )

    return matches


def _fan_coverage(
    source_payments: Sequence[Transfer],
    burst: dict[str, tuple[Transfer, Transfer, float]],
    window_seconds: int,
) -> float:
    """Share of the source's recipients around this burst that completed a leg."""
    sent = [leg[0].timestamp for leg in burst.values()]
    margin = timedelta(seconds=window_seconds)
    first, last = min(sent) - margin, max(sent) + margin
    recipients = {t.to_address for t in source_payments if first <= t.timestamp <= last}
    return len(burst) / len(recipients) if recipients else 0.0


# ---------------------------------------------------------------------------
# 2. Peel chain
# ---------------------------------------------------------------------------


@dataclass
class _PeelWalk:
    """One corridor: every forwarding hop, and the slices shaved off along it."""

    forwards: list[Transfer]
    peels: list[Transfer]
    path: list[str]
    #: Fraction of the held amount peeled, one entry per hop that peeled.
    ratios: list[float]


#: Money is summed in whole units of this size, so that a difference of two
#: running totals is exact however large the totals grow.
_AMOUNT_SCALE = 10**8


class _Ledger:
    """One wallet's transfers in one direction, searchable by time.

    A busy wallet has thousands of them. Slicing by time and keeping running
    totals avoids re-reading the whole list at every step of every walk.
    """

    __slots__ = ("transfers", "times", "totals")

    def __init__(self) -> None:
        self.transfers: list[Transfer] = []
        self.times: list[datetime] = []
        self.totals: list[int] = [0]

    def add(self, transfer: Transfer) -> None:
        """Append a transfer no earlier than any already held."""
        self.transfers.append(transfer)
        self.times.append(transfer.timestamp)
        self.totals.append(self.totals[-1] + round(transfer.value_usd * _AMOUNT_SCALE))

    def between(self, start: datetime, end: datetime) -> list[Transfer]:
        return self.transfers[bisect_left(self.times, start) : bisect_right(self.times, end)]

    def total_between(self, start: datetime, end: datetime) -> float:
        low, high = bisect_left(self.times, start), bisect_right(self.times, end)
        return (self.totals[high] - self.totals[low]) / _AMOUNT_SCALE if high > low else 0.0


_NO_TRANSFERS = _Ledger()


def _walk_peel_chain(
    outgoing: dict[str, _Ledger],
    incoming: dict[str, _Ledger],
    entry: Transfer,
    *,
    min_length: int,
    peel_ratio_max: float,
    window_seconds: int,
    min_peel_ratio: float,
    max_relay_hops: int,
    conservation_tolerance: float,
) -> _PeelWalk | None:
    """Walk one corridor forward from `entry`, peeling as we go.

    At each hop the wallet forwards the bulk of what it just received
    (>= 1 - peel_ratio_max of it) and shaves one or more small slices off to
    side addresses, together at most `peel_ratio_max`. Amounts and timing may
    be irregular:

    * the delay limit applies hop by hop, so a slow chain is not cut off by a
      limit on its total duration;
    * a peel may be split over several transfers;
    * money the wallet received from elsewhere meanwhile may be forwarded too;
    * up to `max_relay_hops` consecutive hops may forward (practically all of
      the held amount) without peeling.

    What must always hold is conservation: the forward plus the peels cannot
    exceed what the wallet is seen to have received, within a small tolerance.
    """
    walk = _PeelWalk([entry], [], [entry.from_address, entry.to_address], [])
    visited = set(walk.path)
    node = entry.to_address
    held = entry.value_usd
    clock = entry.timestamp
    relays = 0
    # State at the last hop that peeled; trailing relays are cut back to it.
    last_peeled = (1, 2)

    for _ in range(_MAX_CHAIN_DEPTH):
        deadline = clock + timedelta(seconds=window_seconds)
        options = [
            candidate
            for candidate in outgoing.get(node, _NO_TRANSFERS).between(clock, deadline)
            if candidate.to_address not in visited
        ]
        if not options:
            break

        # Everything received from `clock` on, which includes the transfer
        # being followed; `held` already counts that one.
        def available(
            until: datetime,
            held: float = held,
            since: datetime = clock,
            receipts: _Ledger = incoming[node],
        ) -> float:
            extra = max(0.0, receipts.total_between(since, until) - held)
            return (held + extra) * (1.0 + conservation_tolerance)

        onward = [
            candidate
            for candidate in options
            if candidate.value_usd >= (1.0 - peel_ratio_max) * held
            and candidate.value_usd <= available(candidate.timestamp)
        ]
        if not onward:
            break
        forward = max(onward, key=lambda t: (t.value_usd, t.tx_hash))

        slices: list[Transfer] = []
        taken = 0.0
        for candidate in options:
            if candidate is forward or candidate.to_address == forward.to_address:
                continue
            if not min_peel_ratio <= candidate.value_usd / held <= peel_ratio_max:
                continue
            total = taken + candidate.value_usd
            if total > peel_ratio_max * held:
                continue
            if total + forward.value_usd > available(max(candidate.timestamp, forward.timestamp)):
                continue
            slices.append(candidate)
            taken = total

        if slices:
            relays = 0
        else:
            relays += 1
            if relays > max_relay_hops or forward.value_usd < (1.0 - conservation_tolerance) * held:
                break

        walk.forwards.append(forward)
        walk.path.append(forward.to_address)
        visited.add(forward.to_address)
        if slices:
            walk.peels.extend(slices)
            walk.ratios.append(taken / held)
            visited.update(t.to_address for t in slices)
            last_peeled = (len(walk.forwards), len(walk.path))
        node = forward.to_address
        held = forward.value_usd
        clock = forward.timestamp

    if len(walk.ratios) < min_length:
        return None
    del walk.forwards[last_peeled[0] :]
    del walk.path[last_peeled[1] :]
    return walk


def detect_peel_chain(
    transfers: Sequence[Transfer],
    *,
    min_length: int = 3,
    peel_ratio_max: float = 0.4,
    window_seconds: int = 259200,
    min_peel_ratio: float = 0.005,
    max_relay_hops: int = 1,
    conservation_tolerance: float = 0.02,
) -> list[MotifMatch]:
    """Find peel chains: a corridor of hops each shaving a slice to a VASP.

    `window_seconds` is the longest delay allowed between consecutive hops.
    `min_length` counts the hops that actually peel.

    The walk is greedy (largest admissible onward transfer is the forward)
    rather than exhaustive: a peel chain is by construction a single dominant
    path, and enumerating every branch of a hub-heavy graph is what makes this
    kind of search blow up.
    """
    cleaned = _clean(transfers)
    if not cleaned:
        return []

    outgoing: dict[str, _Ledger] = {}
    incoming: dict[str, _Ledger] = {}
    for transfer in cleaned:  # already in time order
        outgoing.setdefault(transfer.from_address, _Ledger()).add(transfer)
        incoming.setdefault(transfer.to_address, _Ledger()).add(transfer)

    chains: list[_PeelWalk] = []
    for entry in cleaned:
        # Only a wallet that forwards something can continue a chain.
        if entry.to_address not in outgoing:
            continue
        walked = _walk_peel_chain(
            outgoing,
            incoming,
            entry,
            min_length=min_length,
            peel_ratio_max=peel_ratio_max,
            window_seconds=window_seconds,
            min_peel_ratio=min_peel_ratio,
            max_relay_hops=max_relay_hops,
            conservation_tolerance=conservation_tolerance,
        )
        if walked is not None:
            chains.append(walked)

    # Every hop of a chain is itself a valid entry, so the same corridor is
    # walked once per hop, each walk a suffix of the last. Keep only maximal
    # corridors: longest first, dropping any whose hops are already covered.
    chains.sort(
        key=lambda c: (
            -len(c.ratios),
            -len(c.forwards),
            -sum(t.value_usd for t in c.forwards),
            c.path,
        )
    )
    kept: list[_PeelWalk] = []
    # For each hop already reported, the hop sets of the corridors holding it.
    covered: dict[str, list[set[str]]] = {}
    for chain in chains:
        hashes = {t.tx_hash for t in chain.forwards}
        if any(hashes <= seen for seen in covered.get(chain.forwards[0].tx_hash, ())):
            continue
        kept.append(chain)
        for tx_hash in hashes:
            covered.setdefault(tx_hash, []).append(hashes)

    matches: list[MotifMatch] = []
    for chain in kept:
        forwards, peels, path, ratios = chain.forwards, chain.peels, chain.path, chain.ratios
        matched = [*forwards, *peels]
        span = _span_seconds([t.timestamp for t in matched])
        peel_addresses = sorted({t.to_address for t in peels})

        # A longer corridor with consistently thin peels is the signature; a
        # chain that only just clears the ratio ceiling is closer to an
        # ordinary split payment.
        length_score = _clamp(len(ratios) / (min_length * 2))
        thinness = _clamp(
            1.0 - (sum(ratios) / len(ratios)) / peel_ratio_max if peel_ratio_max > 0 else 1.0
        )
        allowance = window_seconds * max(1, len(forwards) - 1)
        tightness = _clamp(1.0 - span / allowance) if allowance > 0 else 0.0

        matches.append(
            MotifMatch(
                motif="peel_chain",
                # Corridor in flow order first, then the side addresses that
                # took the peels -- the chain is the story, the VASPs are the
                # exits an investigator has to subpoena.
                addresses=(*path, *peel_addresses),
                tx_hashes=_tx_hashes(matched),
                value_usd=round(forwards[0].value_usd, 2),
                confidence=round(
                    _CONFIDENCE_CEILING
                    * (0.45 * length_score + 0.35 * thinness + 0.20 * tightness),
                    3,
                ),
                window_seconds=span,
                detail={
                    "links": len(ratios),
                    "relay_hops": len(forwards) - 1 - len(ratios),
                    "path": list(path),
                    "peel_addresses": peel_addresses,
                    "peel_ratios": [round(ratio, 4) for ratio in ratios],
                    "mean_peel_ratio": round(sum(ratios) / len(ratios), 4),
                    "entry_usd": round(forwards[0].value_usd, 2),
                    "residual_usd": round(forwards[-1].value_usd, 2),
                    "peeled_usd": round(sum(t.value_usd for t in peels), 2),
                },
            )
        )

    return matches


# ---------------------------------------------------------------------------
# 3. Cycles / U-turns
# ---------------------------------------------------------------------------


def _hops_back_to(predecessors: dict[str, set[str]], target: str, max_hops: int) -> dict[str, int]:
    """Fewest static hops from each wallet back to `target`, up to `max_hops`."""
    distance = {target: 0}
    frontier = [target]
    for depth in range(1, max_hops + 1):
        following: list[str] = []
        for node in frontier:
            for previous in predecessors.get(node, ()):
                if previous not in distance:
                    distance[previous] = depth
                    following.append(previous)
        frontier = following
    return distance


class _Outgoing:
    """One wallet's outgoing transfers, searchable by time, value and recipient.

    Each query returns positions in time order, and may return more than the
    search will accept: it narrows the candidates, the search still checks them.
    """

    __slots__ = ("legs", "times", "values", "by_value", "to")

    def __init__(self, legs: list[Transfer]) -> None:
        self.legs = legs
        self.times = [leg.timestamp for leg in legs]
        order = sorted(range(len(legs)), key=lambda i: legs[i].value_usd)
        self.values = [legs[i].value_usd for i in order]
        self.by_value = order
        self.to: dict[str, list[int]] = {}
        for position, leg in enumerate(legs):
            self.to.setdefault(leg.to_address, []).append(position)

    def paying(self, recipient: str, low: int, high: int) -> Sequence[int]:
        """Positions in `[low, high)` that pay `recipient`."""
        positions = self.to.get(recipient, [])
        return positions[bisect_left(positions, low) : bisect_left(positions, high)]

    def valued(self, smallest: float, largest: float, low: int, high: int) -> Sequence[int]:
        """Positions in `[low, high)`, narrowed by value when that is cheaper."""
        first = bisect_left(self.values, smallest)
        last = bisect_right(self.values, largest)
        if (last - first) * 4 >= high - low:
            return range(low, high)
        return sorted(i for i in self.by_value[first:last] if low <= i < high)


def _search_cycles(
    cleaned: Sequence[Transfer],
    *,
    max_length: int,
    window_seconds: int,
    min_retention: float,
) -> tuple[dict[tuple[str, ...], tuple[Transfer, ...]], bool]:
    """Every wallet ring that has a time-ordered instance inside the window.

    Each transfer is tried as the first hop, so a ring is found whichever of its
    wallets the money left first. From there a depth-first search follows only
    transfers that are no earlier than the previous hop, end inside the window,
    keep `min(value) / max(value)` at or above `min_retention`, and lead to a
    wallet from which the start is still reachable in the hops remaining.

    Returns the best instance of each ring (hops in time order) and whether a
    work cap cut the search short.
    """
    outgoing: dict[str, list[Transfer]] = {}
    predecessors: dict[str, set[str]] = {}
    for transfer in cleaned:
        outgoing.setdefault(transfer.from_address, []).append(transfer)
        predecessors.setdefault(transfer.to_address, set()).add(transfer.from_address)
    indexes = {node: _Outgoing(legs) for node, legs in outgoing.items()}
    # Widens the value band slightly, so rounding never excludes a transfer
    # that the exact retention test would accept.
    slack = 1e-9

    reach: dict[str, dict[str, int]] = {}
    found: dict[tuple[str, ...], tuple[tuple[float, float], tuple[Transfer, ...]]] = {}
    steps = 0
    truncated = False
    window = timedelta(seconds=window_seconds)

    for first in cleaned:
        start = first.from_address
        if start not in reach:
            reach[start] = _hops_back_to(predecessors, start, max_length - 1)
        back = reach[start]
        if back.get(first.to_address, max_length) > max_length - 1:
            continue
        deadline = first.timestamp + window
        stack: list[tuple[tuple[Transfer, ...], frozenset[str], float, float]] = [
            ((first,), frozenset((start, first.to_address)), first.value_usd, first.value_usd)
        ]

        while stack:
            path, visited, low, high = stack.pop()
            node = path[-1].to_address
            index = indexes.get(node)
            if index is None:
                continue
            begin = bisect_left(index.times, path[-1].timestamp)
            end = bisect_right(index.times, deadline)
            if len(path) == max_length - 1:
                # Only a transfer that closes the ring can follow.
                candidates = index.paying(start, begin, end)
            else:
                candidates = index.valued(
                    min_retention * high * (1 - slack),
                    low / min_retention * (1 + slack) if min_retention > 0 else float("inf"),
                    begin,
                    end,
                )
            kept: dict[str, list[tuple[float, float]]] = {}
            for position in candidates:
                leg = index.legs[position]
                new_low, new_high = min(low, leg.value_usd), max(high, leg.value_usd)
                if new_low < min_retention * new_high:
                    continue
                neighbour = leg.to_address
                if neighbour == start:
                    hops = (*path, leg)
                    ring = [t.from_address for t in hops]
                    pivot = ring.index(min(ring))
                    key = tuple(ring[pivot:] + ring[:pivot])
                    span = (leg.timestamp - first.timestamp).total_seconds()
                    rank = (-new_low / new_high, span)
                    if key in found:
                        if rank < found[key][0]:
                            found[key] = (rank, hops)
                    elif len(found) < _MAX_CYCLES:
                        found[key] = (rank, hops)
                    else:
                        truncated = True
                    continue
                if neighbour in visited:
                    continue
                if back.get(neighbour, max_length) > max_length - len(path) - 1:
                    continue
                # Legs arrive in time order, so an earlier one with a value range
                # no wider than this one can do everything this one can.
                ranges = kept.setdefault(neighbour, [])
                if len(ranges) >= _MAX_CYCLE_BRANCHES or any(
                    a >= new_low and b <= new_high for a, b in ranges
                ):
                    continue
                ranges.append((new_low, new_high))
                steps += 1
                stack.append(((*path, leg), visited | {neighbour}, new_low, new_high))
            if steps > _MAX_CYCLE_STEPS:
                truncated = True
                break
        if steps > _MAX_CYCLE_STEPS:
            break

    if truncated:
        logger.info("motif_cycle_search_truncated", rings=len(found), steps=steps)
    return {key: hops for key, (_, hops) in found.items()}, truncated


def detect_cycles(
    transfers: Sequence[Transfer],
    *,
    max_length: int = 6,
    window_seconds: int = 86400,
    min_retention: float = 0.7,
) -> list[MotifMatch]:
    """Find U-turns and wash-trading loops that close inside the window.

    A ring counts when its hops can be ordered in time starting from any of its
    wallets, the whole loop fits in `window_seconds`, and the smallest hop is at
    least `min_retention` of the largest. One match is reported per ring.
    """
    cleaned = _clean(transfers)
    if not cleaned or max_length < 2:
        return []

    rings, truncated = _search_cycles(
        cleaned,
        max_length=max_length,
        window_seconds=window_seconds,
        min_retention=min_retention,
    )

    matches: list[MotifMatch] = []
    for nodes in sorted(rings):
        chosen = rings[nodes]
        by_sender = {t.from_address: t for t in chosen}
        values = [by_sender[node].value_usd for node in nodes]
        span = _span_seconds([t.timestamp for t in chosen])

        # How much of the value actually survived the loop, how quickly it
        # closed, and how short the ring is: a tight two- or three-hop loop
        # returning nearly the same amount is the textbook U-turn.
        retention = _clamp(min(values) / max(values))
        tightness = _clamp(1.0 - span / window_seconds) if window_seconds > 0 else 0.0
        shortness = _clamp(3.0 / len(nodes))

        matches.append(
            MotifMatch(
                motif="cycle",
                addresses=nodes,
                tx_hashes=_tx_hashes(chosen),
                # The loop only truly circulated its thinnest hop; the larger
                # hops were topped up from elsewhere.
                value_usd=round(min(values), 2),
                confidence=round(
                    _CONFIDENCE_CEILING * (0.40 * retention + 0.35 * tightness + 0.25 * shortness),
                    3,
                ),
                window_seconds=span,
                detail={
                    "length": len(nodes),
                    "path": [*nodes, nodes[0]],
                    "start_address": chosen[0].from_address,
                    "hop_values_usd": [round(value, 2) for value in values],
                    "min_hop_usd": round(min(values), 2),
                    "max_hop_usd": round(max(values), 2),
                    "retention": round(retention, 4),
                    "search_truncated": truncated,
                },
            )
        )

    return matches


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

_DETECTORS: tuple[Callable[..., list[MotifMatch]], ...] = (
    detect_fan_out_fan_in,
    detect_peel_chain,
    detect_cycles,
)


def _keyword_options(detector: Callable[..., list[MotifMatch]]) -> set[str]:
    return {
        name
        for name, parameter in inspect.signature(detector).parameters.items()
        if parameter.kind is inspect.Parameter.KEYWORD_ONLY
    }


def detect_motifs(
    transfers: Sequence[Transfer],
    *,
    peel_window_seconds: int | None = None,
    cycle_window_seconds: int | None = None,
    **kwargs: Any,
) -> list[MotifMatch]:
    """Run every motif detector and return the findings, most valuable first.

    Tuning arguments are routed to whichever detectors declare them, so
    `min_mules` reaches only the fan detector. `window_seconds` reaches all
    three; `peel_window_seconds` and `cycle_window_seconds` override it for
    those two, whose natural time scales are much longer than a fan's. Ordering
    is by value then motif name then addresses: a report regenerated from the
    same evidence must come out byte-identical.
    """
    accepted = {detector: _keyword_options(detector) for detector in _DETECTORS}
    unknown = sorted(set(kwargs) - set().union(*accepted.values()))
    if unknown:
        raise TypeError(f"detect_motifs() got unexpected keyword argument(s): {', '.join(unknown)}")

    overrides = {detect_peel_chain: peel_window_seconds, detect_cycles: cycle_window_seconds}
    matches: list[MotifMatch] = []
    for detector, options in accepted.items():
        routed = {key: value for key, value in kwargs.items() if key in options}
        window = overrides.get(detector)
        if window is not None:
            routed["window_seconds"] = window
        matches.extend(detector(transfers, **routed))

    matches.sort(key=lambda match: (-match.value_usd, match.motif, match.addresses))
    logger.debug("motifs_detected", transfers=len(transfers), matches=len(matches))
    return matches


__all__ = [
    "MotifMatch",
    "detect_cycles",
    "detect_fan_out_fan_in",
    "detect_motifs",
    "detect_peel_chain",
]
