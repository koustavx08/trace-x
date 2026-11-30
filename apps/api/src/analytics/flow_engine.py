"""Flow-weighted shortest path and max-flow / min-cut over a set of transfers.

Implements spec §2.2. The graph layer's Dijkstra runs with a uniform edge
weight of 1.0, so it optimises for the fewest wallet hops -- which is exactly
the wrong answer in a laundering case: a one-hop $10 decoy transfer outranks
the two-hop $1,000,000 pipeline the money actually took. Simply making large
edges cheap trades that fault for another: any large transfer, related or not,
then pulls the route towards itself. The path search therefore walks individual
transfers forward in time and charges each hop for how badly its amount matches
the amount being traced, so an unrelated payment is expensive whether it is too
small or too large.

Max-flow answers the second question an investigator asks: not "which route did
it take" but "how much could possibly have reached this exchange deposit, and
which handful of edges, if frozen, would stop all of it". The min-cut is that
freeze list -- the saturated edges whose combined capacity equals the whole
throughput of the network between the suspect and the sink.

The module is deliberately pure: it takes `Transfer` records and returns value
objects, with no Neo4j, Postgres or provider calls, so it is testable without
any infrastructure and can be fed from either store.
"""

from __future__ import annotations

import heapq
import math
from bisect import bisect_left, bisect_right
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import networkx as nx
import structlog

from src.analytics.types import Transfer, normalize_address

logger = structlog.get_logger(__name__)

#: Weight handed to an edge that moved (effectively) nothing. W(e) diverges as
#: the value approaches zero, and an infinite weight would make Dijkstra's
#: arithmetic undefined, so the curve is capped: a valueless hop stays the most
#: expensive edge in the graph without ever becoming untraversable. It is not
#: dropped, because a zero-value hop can still be the only link in a chain.
_MAX_WEIGHT = 1e6

#: The denominator at which the cap above takes over, kept in sync with it so
#: the function stays continuous instead of stepping at an arbitrary value.
_MIN_DENOMINATOR = 1.0 / _MAX_WEIGHT

#: Flows below a ten-billionth of a dollar are floating-point residue from the
#: max-flow solver, not money. Treating them as real would make the path
#: decomposition loop on edges carrying nothing.
_FLOW_EPSILON = 1e-9

#: How many routes the flow decomposition reports. An investigator needs the
#: principal corridors for a warrant, not an exhaustive enumeration of every
#: capillary carrying a dollar of the total.
_MAX_FLOW_PATHS = 5


def value_weight(value_usd: float) -> float:
    """W(e) = 1 / log10(value + 1) -- the inverse-log edge weight from §2.2.

    Returns a *distance*: high value means low cost, so Dijkstra follows the
    corridor that moved the money. The log keeps the scale sane -- a $1M hop is
    roughly four times cheaper than a $10 one, not a hundred thousand times,
    which stops a single whale transfer from making every other route
    unreachable.

    Always finite and strictly positive, including for 0, negative and
    non-finite inputs: provider data is not trusted to be clean, and an
    unpriced or corrupt transfer must not poison the whole search with NaN.
    """
    if not math.isfinite(value_usd) or value_usd <= 0.0:
        return _MAX_WEIGHT

    denominator = math.log10(value_usd + 1.0)
    if denominator <= _MIN_DENOMINATOR:
        return _MAX_WEIGHT
    return 1.0 / denominator


def build_flow_graph(transfers: Sequence[Transfer]) -> nx.DiGraph:
    """Collapse transfers into a wallet-to-wallet flow network.

    Parallel transfers between the same pair aggregate into one edge. Keeping
    them separate would understate the corridor: a smurfing run of 200 x $5,000
    hops between the same two wallets is one $1,000,000 pipeline, and both the
    edge weight and the flow capacity have to see it that way. The individual
    hashes are kept on the edge so the aggregate stays auditable back to
    on-chain evidence.

    Self-transfers and zero-value transfers are dropped: neither moves money
    between wallets, and a self-loop only confuses the flow solver.
    """
    grouped: dict[tuple[str, str], list[Transfer]] = defaultdict(list)
    for transfer in transfers:
        if transfer.from_address == transfer.to_address:
            continue
        if not math.isfinite(transfer.value_usd) or transfer.value_usd <= 0.0:
            continue
        grouped[(transfer.from_address, transfer.to_address)].append(transfer)

    # Subscripted for networkx's stubs, which make DiGraph generic. Safe
    # unquoted: annotations on local variables are never evaluated (PEP 526).
    graph: nx.DiGraph[str] = nx.DiGraph()

    # Insertion is sorted so that node and edge iteration order -- and with it
    # every tie-break in the searches below -- depends only on the addresses
    # involved, never on the order the caller happened to read rows in.
    for pair in sorted(grouped):
        legs = sorted(grouped[pair], key=lambda leg: (leg.timestamp, leg.tx_hash))
        total = float(sum(leg.value_usd for leg in legs))
        graph.add_edge(
            pair[0],
            pair[1],
            # Same number under two names: `capacity_usd` is what the flow
            # solver is pointed at, `value_usd` is the forensic reading of it.
            capacity_usd=total,
            value_usd=total,
            weight=value_weight(total),
            tx_count=len(legs),
            tx_hashes=tuple(leg.tx_hash for leg in legs),
            first_seen=legs[0].timestamp,
            last_seen=legs[-1].timestamp,
        )

    logger.debug(
        "flow_graph_built",
        transfers=len(transfers),
        nodes=graph.number_of_nodes(),
        edges=graph.number_of_edges(),
    )
    return graph


#: Cost added per hop, so that between equally good matches the shorter wins.
_HOP_PENALTY = 0.05

#: Non-dominated ways of arriving over one transfer that the search keeps open.
_MAX_LABELS = 8


@dataclass(frozen=True, slots=True)
class PathResult:
    """One route through the flow network, ready to serialise into a report."""

    nodes: tuple[str, ...]
    edges: tuple[dict[str, Any], ...]
    #: The USD this route accounts for: the summed value of its aggregated
    #: edges for a discovered path, or the flow assigned to the route when it
    #: came out of a max-flow decomposition -- there the same dollar crossing
    #: three hops must be counted once, not three times.
    total_value_usd: float
    hops: int
    #: The distance the search minimised. For a discovered path it is the total
    #: amount mismatch plus the hop penalty (lower is a closer match); for a
    #: max-flow route it is the summed inverse-log edge weight.
    weight: float
    #: The amount that can have travelled the whole route.
    traced_value_usd: float = 0.0
    #: The amount each hop was compared against at the start of the route.
    anchor_value_usd: float = 0.0


@dataclass(frozen=True, slots=True)
class FlowResult:
    """Throughput between two wallets, plus the edges that would stop it."""

    source: str
    target: str
    max_flow_usd: float
    #: Saturated edges crossing the minimum cut -- the freeze list.
    min_cut_edges: tuple[tuple[str, str], ...]
    #: Capacity of the narrowest edge in that cut: the single choke point.
    bottleneck_usd: float
    flow_paths: tuple[PathResult, ...]


def flow_weighted_path(
    transfers: Sequence[Transfer],
    source: str,
    target: str,
    *,
    max_hops: int = 8,
    amount_usd: float | None = None,
    max_hop_gap_seconds: float | None = None,
) -> PathResult | None:
    """The time-ordered route from `source` to `target` that best matches an amount.

    Only transfers that could have carried the money are joined: each hop must be
    no earlier than the one before it (and, with `max_hop_gap_seconds`, no later
    than that after it). Each hop costs `-ln(min(c, x) / max(c, x))`, where `x`
    is the transfer's value and `c` the amount still being traced, plus a small
    penalty per hop; after the hop `c` becomes `min(c, x)`.

    `amount_usd` is the amount to follow, normally the sum reported stolen.
    Without it the search anchors on the largest amount that any admissible route
    can carry end to end.

    Returns None rather than raising when either wallet is absent, or when no
    time-ordered route of at most `max_hops` joins them. Both are ordinary
    answers in an investigation ("these two wallets are not linked in the data we
    hold"), not faults, and the API layer renders them the same way.
    """
    start = normalize_address(source)
    end = normalize_address(target)
    # A wallet is its own trivial path; reporting that as a laundering corridor
    # would be noise, so it is treated as "no route" like any other non-answer.
    if start == end or max_hops < 1:
        return None

    outgoing = _outgoing_by_time(transfers)
    if start not in outgoing:
        return None

    anchor = amount_usd
    if anchor is None or not math.isfinite(anchor) or anchor <= 0.0:
        anchor = _widest_temporal_amount(outgoing, start, end, max_hops, max_hop_gap_seconds)
        if anchor is None:
            return None

    found = _closest_match_route(outgoing, start, end, anchor, max_hops, max_hop_gap_seconds)
    if found is None:
        return None
    cost, carried, route, hop_costs = found

    edges = tuple(
        _edge_descriptor(
            leg.from_address,
            leg.to_address,
            {
                "value_usd": leg.value_usd,
                "capacity_usd": leg.value_usd,
                "weight": hop_cost,
                "tx_count": 1,
                "tx_hashes": (leg.tx_hash,),
                "first_seen": leg.timestamp,
                "last_seen": leg.timestamp,
            },
        )
        for leg, hop_cost in zip(route, hop_costs, strict=True)
    )
    return PathResult(
        nodes=(start, *(leg.to_address for leg in route)),
        edges=edges,
        total_value_usd=float(sum(leg.value_usd for leg in route)),
        hops=len(route),
        weight=float(cost),
        traced_value_usd=float(carried),
        anchor_value_usd=float(anchor),
    )


def _outgoing_by_time(transfers: Sequence[Transfer]) -> dict[str, list[Transfer]]:
    """Each wallet's usable outgoing transfers, oldest first."""
    outgoing: dict[str, list[Transfer]] = defaultdict(list)
    for leg in sorted(transfers, key=lambda t: (t.timestamp, t.tx_hash, t.to_address)):
        if leg.from_address == leg.to_address:
            continue
        if not math.isfinite(leg.value_usd) or leg.value_usd <= 0.0:
            continue
        outgoing[leg.from_address].append(leg)
    return outgoing


def _next_legs(
    outgoing: dict[str, list[Transfer]],
    arrived: Transfer,
    max_gap: float | None,
) -> list[Transfer]:
    legs = outgoing.get(arrived.to_address, [])
    first = bisect_left(legs, arrived.timestamp, key=lambda t: t.timestamp)
    if max_gap is None:
        return legs[first:]
    deadline = arrived.timestamp + timedelta(seconds=max_gap)
    return legs[first : bisect_right(legs, deadline, key=lambda t: t.timestamp)]


def _widest_temporal_amount(
    outgoing: dict[str, list[Transfer]],
    start: str,
    end: str,
    max_hops: int,
    max_gap: float | None,
) -> float | None:
    """Largest amount any time-ordered route within the hop limit can carry."""
    heap: list[tuple[float, int, int, Transfer, frozenset[str]]] = []
    order = 0
    for leg in outgoing.get(start, []):
        heap.append((-leg.value_usd, 1, order, leg, frozenset((start, leg.to_address))))
        order += 1
    heapq.heapify(heap)
    fewest: dict[Transfer, int] = {}

    while heap:
        negative, hops, _, leg, visited = heapq.heappop(heap)
        if leg.to_address == end:
            return -negative
        if hops >= max_hops or fewest.get(leg, max_hops + 1) <= hops:
            continue
        fewest[leg] = hops
        for following in _next_legs(outgoing, leg, max_gap):
            if following.to_address in visited:
                continue
            order += 1
            heapq.heappush(
                heap,
                (
                    max(negative, -following.value_usd),
                    hops + 1,
                    order,
                    following,
                    visited | {following.to_address},
                ),
            )
    return None


def _mismatch(carried: float, value: float) -> float:
    return -math.log(min(carried, value) / max(carried, value))


def _closest_match_route(
    outgoing: dict[str, list[Transfer]],
    start: str,
    end: str,
    anchor: float,
    max_hops: int,
    max_gap: float | None,
) -> tuple[float, float, tuple[Transfer, ...], tuple[float, ...]] | None:
    """Label-setting search for the cheapest route; see `flow_weighted_path`."""
    heap: list[
        tuple[float, int, int, float, tuple[Transfer, ...], tuple[float, ...], frozenset[str]]
    ] = []
    order = 0

    def push(
        cost: float,
        carried: float,
        leg: Transfer,
        route: tuple[Transfer, ...],
        costs: tuple[float, ...],
        visited: frozenset[str],
    ) -> None:
        nonlocal order
        hop_cost = _mismatch(carried, leg.value_usd) + _HOP_PENALTY
        order += 1
        heapq.heappush(
            heap,
            (
                cost + hop_cost,
                len(route) + 1,
                order,
                min(carried, leg.value_usd),
                (*route, leg),
                (*costs, hop_cost),
                visited | {leg.to_address},
            ),
        )

    for leg in outgoing.get(start, []):
        push(0.0, anchor, leg, (), (), frozenset((start,)))

    # Labels leave the heap cheapest first, so one that carries no more and has
    # used no fewer hops than an earlier arrival over the same transfer is moot.
    expanded: dict[Transfer, list[tuple[int, float]]] = defaultdict(list)
    while heap:
        cost, hops, _, carried, route, costs, visited = heapq.heappop(heap)
        leg = route[-1]
        if leg.to_address == end:
            return cost, carried, route, costs
        if hops >= max_hops:
            continue
        labels = expanded[leg]
        if len(labels) >= _MAX_LABELS or any(h <= hops and c >= carried for h, c in labels):
            continue
        labels.append((hops, carried))
        for following in _next_legs(outgoing, leg, max_gap):
            if following.to_address not in visited:
                push(cost, carried, following, route, costs, visited)
    return None


def max_flow_min_cut(transfers: Sequence[Transfer], source: str, target: str) -> FlowResult:
    """Maximum USD throughput from `source` to `target`, and the cut that ends it.

    The answer is an upper bound on what *could* have reached the sink given
    the observed transfers, which is the number that justifies a freeze
    requisition: the min-cut edges are exactly the set whose seizure drops that
    bound to zero, so they are the addresses to name in the notice.

    Never raises. A wallet that is not in the data, or is not connected to the
    other, yields a zeroed result -- the honest reading of "no traceable
    capacity between these two", which callers render without special-casing.
    """
    start = normalize_address(source)
    end = normalize_address(target)
    empty = FlowResult(
        source=start,
        target=end,
        max_flow_usd=0.0,
        min_cut_edges=(),
        bottleneck_usd=0.0,
        flow_paths=(),
    )

    graph = build_flow_graph(transfers)
    if start == end or start not in graph or end not in graph:
        return empty

    # Solved in whole cents. With floating-point capacities the preflow-push
    # solver can leave rounding residue that makes it raise on large graphs.
    for _, _, data in graph.edges(data=True):
        data["capacity_cents"] = round(data["capacity_usd"] * 100)

    try:
        flow_cents, cent_dict = nx.maximum_flow(graph, start, end, capacity="capacity_cents")
        _, (reachable, _unreachable) = nx.minimum_cut(graph, start, end, capacity="capacity_cents")
    except (nx.NetworkXError, nx.NetworkXUnbounded):
        # Disconnected endpoints and degenerate networks are answers, not bugs.
        return empty

    flow_value = flow_cents / 100
    if flow_value <= _FLOW_EPSILON:
        return empty
    flow_dict = {
        tail: {head: cents / 100 for head, cents in heads.items()}
        for tail, heads in cent_dict.items()
    }

    # The cut is the frontier of the source-side partition: every edge leaving
    # it is saturated, and together they carry the entire max flow.
    cut_edges = tuple(
        sorted(
            (tail, head)
            for tail in reachable
            for head in graph.successors(tail)
            if head not in reachable
        )
    )
    bottleneck = (
        min(graph[tail][head]["capacity_usd"] for tail, head in cut_edges) if cut_edges else 0.0
    )

    result = FlowResult(
        source=start,
        target=end,
        max_flow_usd=float(flow_value),
        min_cut_edges=cut_edges,
        bottleneck_usd=float(bottleneck),
        flow_paths=_decompose_flow(graph, flow_dict, start, end),
    )
    logger.debug(
        "max_flow_computed",
        source=start,
        target=end,
        max_flow_usd=result.max_flow_usd,
        cut_edges=len(cut_edges),
        flow_paths=len(result.flow_paths),
    )
    return result


def _edge_descriptor(
    tail: str,
    head: str,
    data: dict[str, Any],
    flow_usd: float | None = None,
) -> dict[str, Any]:
    """JSON-ready view of one aggregated edge.

    Timestamps go out as ISO-8601 strings and hashes as a list because these
    descriptors are embedded verbatim in API responses and in the evidence
    export, which cannot carry datetimes or tuples.
    """
    descriptor: dict[str, Any] = {
        "from_address": tail,
        "to_address": head,
        "value_usd": float(data["value_usd"]),
        "capacity_usd": float(data["capacity_usd"]),
        "weight": float(data["weight"]),
        "tx_count": int(data["tx_count"]),
        "tx_hashes": list(data["tx_hashes"]),
        "first_seen": _isoformat(data["first_seen"]),
        "last_seen": _isoformat(data["last_seen"]),
    }
    if flow_usd is not None:
        # How much of the max flow this edge carries on this particular route,
        # which is what the report shows next to the observed total.
        descriptor["flow_usd"] = float(flow_usd)
    return descriptor


def _isoformat(moment: datetime | None) -> str | None:
    return moment.isoformat() if moment is not None else None


def _decompose_flow(
    graph: nx.DiGraph,
    flow_dict: dict[str, dict[str, float]],
    source: str,
    target: str,
) -> tuple[PathResult, ...]:
    """Split the max-flow solution into the routes that carry it, widest first.

    A flow value alone is not evidence; an investigator has to be able to point
    at the wallets it travelled through. Peeling off the widest route each time
    surfaces the principal laundering corridors first and leaves the dust for
    last, which is the order a report wants them in.
    """
    residual: dict[str, dict[str, float]] = defaultdict(dict)
    for tail, heads in flow_dict.items():
        for head, amount in heads.items():
            if not graph.has_edge(tail, head):
                continue
            # Net off any flow the solver routed back the other way: a pair of
            # antiparallel edges both "carrying" money is bookkeeping, not a
            # real round trip, and would show up as a phantom corridor.
            net = float(amount) - float(flow_dict.get(head, {}).get(tail, 0.0))
            if net > _FLOW_EPSILON:
                residual[tail][head] = net

    paths: list[PathResult] = []
    for _ in range(_MAX_FLOW_PATHS):
        nodes = _widest_path(residual, source, target)
        if nodes is None:
            break

        carried = min(residual[nodes[index]][nodes[index + 1]] for index in range(len(nodes) - 1))
        if carried <= _FLOW_EPSILON:
            break

        edges: list[dict[str, Any]] = []
        for index in range(len(nodes) - 1):
            tail, head = nodes[index], nodes[index + 1]
            residual[tail][head] -= carried
            if residual[tail][head] <= _FLOW_EPSILON:
                del residual[tail][head]
            edges.append(_edge_descriptor(tail, head, graph[tail][head], flow_usd=carried))

        paths.append(
            PathResult(
                nodes=tuple(nodes),
                edges=tuple(edges),
                total_value_usd=float(carried),
                hops=len(nodes) - 1,
                weight=float(sum(edge["weight"] for edge in edges)),
                traced_value_usd=float(carried),
            )
        )

    return tuple(paths)


def _widest_path(
    residual: dict[str, dict[str, float]],
    source: str,
    target: str,
) -> list[str] | None:
    """Maximum-bottleneck path through the remaining flow, or None if drained.

    Dijkstra with `min` in place of `+` and a max-heap: the "distance" to a
    node is the largest amount that can still reach it. Neighbours are visited
    in address order and a node is only relaxed on a strictly wider candidate,
    so equal-capacity routes always resolve the same way -- the same case file
    must not produce a different corridor on a re-run.
    """
    best: dict[str, float] = {source: math.inf}
    previous: dict[str, str] = {}
    visited: set[str] = set()
    heap: list[tuple[float, str]] = [(-math.inf, source)]

    while heap:
        negative_width, node = heapq.heappop(heap)
        if node in visited:
            continue
        visited.add(node)
        if node == target:
            break

        width = -negative_width
        for neighbour, amount in sorted(residual.get(node, {}).items()):
            if neighbour in visited or amount <= _FLOW_EPSILON:
                continue
            candidate = min(width, amount)
            if candidate > best.get(neighbour, 0.0):
                best[neighbour] = candidate
                previous[neighbour] = node
                heapq.heappush(heap, (-candidate, neighbour))

    if target not in visited:
        return None

    nodes = [target]
    while nodes[-1] != source:
        nodes.append(previous[nodes[-1]])
    nodes.reverse()
    return nodes


__all__ = [
    "FlowResult",
    "PathResult",
    "build_flow_graph",
    "flow_weighted_path",
    "max_flow_min_cut",
    "value_weight",
]
