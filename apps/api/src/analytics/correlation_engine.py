"""Correlation matchers that stitch a broken laundering trail back together.

Two distinct places where a cash-out chain stops being a single connected
graph are handled here, both from the algorithm spec:

* **Cross-chain bridges (spec 3.6).** The trail literally ends when funds are
  locked on chain A: they reappear as a mint on chain B under a different
  transaction hash, often to a different address. `match_bridge_transfers`
  re-links the deposit/lock leg to the mint/unlock leg.
* **P2P / OTC escrow (spec 3.4).** The trail leaves the chain entirely when a
  victim pays INR over UPI/IMPS into a mule account and a desk releases USDT
  in return. `correlate_fiat_to_chain` ties a 1930 / I4C complaint record to
  the on-chain escrow release it paid for.

Both are pure functions over the shared `Transfer` / `FiatPayment` records --
no database, no network -- so an investigator can replay them against evidence
exported from a case file and get an identical result, which is what makes the
output defensible in court.

Neither matcher asserts a link: it proposes one with a confidence, and the
investigator corroborates it with KYC or exchange records.
"""

from __future__ import annotations

import math
from bisect import bisect_left
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import Generic, TypeVar

import structlog

from .types import FiatPayment, Transfer, normalize_address

logger = structlog.get_logger(__name__)

# Confidence weighting. Value agreement outranks timing because any busy chain
# produces hundreds of transfers inside a given hour, but very few of them
# match a specific amount to within a couple of percent -- the amount is the
# discriminating evidence and the clock only corroborates it. Both terms decay
# linearly to zero at the edge of their tolerance, so confidence reaches 1.0
# only for a simultaneous, exact-value pair and degrades smoothly from there.
_TIME_WEIGHT = 0.4
_VALUE_WEIGHT = 0.6

#: Confidence for two legs that carry the same bridge-issued identifier. Not 1.0:
#: the identifier is only as sound as the decoding that supplied it.
_IDENTIFIER_CONFIDENCE = 0.99

#: How much of the remaining doubt is removed when the deposit's sender is also
#: the recipient on the far chain.
_SAME_ADDRESS_BOOST = 0.5

METHOD_IDENTIFIER = "identifier"
METHOD_SAME_ADDRESS = "same_address_time_value"
METHOD_TIME_VALUE = "time_value"

_T = TypeVar("_T")


@dataclass(frozen=True)
class BridgeMatch:
    """A proposed deposit-leg / mint-leg pairing across two chains."""

    source_chain: str
    source_tx: str
    source_address: str
    destination_chain: str
    destination_tx: str
    destination_address: str
    value_usd: float
    value_delta_pct: float
    elapsed_seconds: float
    confidence: float
    bridge_address: str | None
    #: Which evidence produced the pairing; see the METHOD_ constants.
    method: str = METHOD_TIME_VALUE
    bridge_protocol: str | None = None
    bridge_reference: str | None = None


@dataclass(frozen=True)
class FiatCorrelation:
    """A proposed bank-rail payment / on-chain escrow release pairing."""

    payment_reference: str
    payer_account: str
    payee_account: str
    chain_tx: str
    crypto_address: str
    amount_inr: float
    value_usd: float
    implied_rate: float
    elapsed_seconds: float
    confidence: float


@dataclass(frozen=True)
class _Candidate(Generic[_T]):
    """One scored pairing, plus what is needed to resolve it deterministically."""

    score: float
    tie_key: tuple[str, str]
    left: int
    right: int
    payload: _T


def _is_finite_positive(value: float) -> bool:
    """Zero, negative and NaN/inf amounts are corrupt rows, not evidence."""
    return isinstance(value, int | float) and math.isfinite(value) and value > 0


def _is_usable_transfer(transfer: Transfer) -> bool:
    """Drop rows that cannot carry a citation: no hash, no chain, no value."""
    return (
        bool(transfer.tx_hash and transfer.tx_hash.strip())
        and bool(transfer.chain and transfer.chain.strip())
        and _is_finite_positive(transfer.value_usd)
    )


def _is_usable_payment(payment: FiatPayment) -> bool:
    return bool(payment.reference_id and payment.reference_id.strip()) and _is_finite_positive(
        payment.amount_inr
    )


def _proximity(deviation: float, limit: float) -> float:
    """Linear closeness score: 1.0 at zero deviation, 0.0 at the limit."""
    if limit <= 0:
        # A zero tolerance means "exact or nothing" rather than a crash.
        return 1.0 if deviation <= 0 else 0.0
    return max(0.0, 1.0 - deviation / limit)


def _confidence(
    elapsed_seconds: float,
    window_seconds: float,
    deviation_pct: float,
    tolerance_pct: float,
) -> float:
    score = _TIME_WEIGHT * _proximity(abs(elapsed_seconds), window_seconds) + (
        _VALUE_WEIGHT * _proximity(deviation_pct, tolerance_pct)
    )
    return round(min(1.0, max(0.0, score)), 4)


def _greedy_assign(candidates: list[_Candidate[_T]]) -> list[_T]:
    """Best-first assignment in which each leg is consumed at most once.

    A globally optimal assignment (Hungarian) would also be defensible, but
    greedy is what an analyst can explain on the stand -- "the strongest
    pairing was taken first, then the strongest of what remained" -- and it
    still guarantees one deposit is never claimed by two mints. Ties break on
    the transaction hashes / reference ids so two runs over the same evidence
    produce the same report.
    """
    candidates.sort(key=lambda c: (-c.score, c.tie_key))
    used_left: set[int] = set()
    used_right: set[int] = set()
    chosen: list[_T] = []
    for candidate in candidates:
        if candidate.left in used_left or candidate.right in used_right:
            continue
        used_left.add(candidate.left)
        used_right.add(candidate.right)
        chosen.append(candidate.payload)
    return chosen


def _bridge_key(transfer: Transfer) -> tuple[str, str] | None:
    """(protocol, reference) when the leg carries a usable bridge identifier."""
    protocol = (transfer.bridge_protocol or "").strip().lower()
    reference = (transfer.bridge_reference or "").strip().lower()
    return (protocol, reference) if protocol and reference else None


def _crosses_chains(source: Transfer, destination: Transfer) -> bool:
    # A hop that lands on the chain it started from is not a bridge.
    return source.chain.strip().lower() != destination.chain.strip().lower()


def _bridge_match(
    source: Transfer,
    destination: Transfer,
    *,
    confidence: float,
    method: str,
    bridge_address: str | None,
) -> BridgeMatch:
    key = _bridge_key(source) if method == METHOD_IDENTIFIER else None
    return BridgeMatch(
        source_chain=source.chain,
        source_tx=source.tx_hash,
        source_address=source.from_address,
        destination_chain=destination.chain,
        destination_tx=destination.tx_hash,
        destination_address=destination.to_address,
        value_usd=source.value_usd,
        # Fees come out of the deposit, so the deposit is the baseline.
        value_delta_pct=round(
            abs(destination.value_usd - source.value_usd) / source.value_usd * 100.0, 4
        ),
        elapsed_seconds=(destination.timestamp - source.timestamp).total_seconds(),
        confidence=confidence,
        bridge_address=bridge_address,
        method=method,
        bridge_protocol=key[0] if key else None,
        bridge_reference=key[1] if key else None,
    )


def _match_by_identifier(
    sources: Sequence[Transfer],
    destinations: Sequence[Transfer],
    window_seconds: int,
) -> list[_Candidate[BridgeMatch]]:
    by_key: dict[tuple[str, str], list[int]] = {}
    for j, destination in enumerate(destinations):
        key = _bridge_key(destination)
        if key is not None:
            by_key.setdefault(key, []).append(j)

    candidates: list[_Candidate[BridgeMatch]] = []
    for i, source in enumerate(sources):
        key = _bridge_key(source)
        if key is None:
            continue
        for j in by_key.get(key, ()):
            destination = destinations[j]
            elapsed = (destination.timestamp - source.timestamp).total_seconds()
            if not _crosses_chains(source, destination) or not 0 <= elapsed <= window_seconds:
                continue
            candidates.append(
                _Candidate(
                    # Earliest arrival first should a reference ever repeat.
                    score=-elapsed,
                    tie_key=(source.tx_hash, destination.tx_hash),
                    left=i,
                    right=j,
                    payload=_bridge_match(
                        source,
                        destination,
                        confidence=_IDENTIFIER_CONFIDENCE,
                        method=METHOD_IDENTIFIER,
                        bridge_address=None,
                    ),
                )
            )
    return candidates


def match_bridge_transfers(
    outbound: Sequence[Transfer],
    inbound: Sequence[Transfer],
    *,
    window_seconds: int = 3600,
    value_tolerance_pct: float = 2.0,
    bridge_addresses: Collection[str] | None = None,
    identifier_window_seconds: int = 691200,
    strict_identifiers: bool = True,
) -> list[BridgeMatch]:
    """Pair a lock/deposit leg on one chain with its mint/unlock leg on another.

    `outbound` holds the legs that enter the bridge, `inbound` the legs that
    leave it on the far side. Two passes are made.

    1. Legs carrying the same bridge protocol and reference are paired on that
       identifier alone. The value difference is reported, not filtered, and the
       arrival may be up to `identifier_window_seconds` later (eight days, which
       covers a seven-day challenge period).
    2. The remaining legs are paired on evidence that is only circumstantial:
       the arrival follows within `window_seconds`, the USD values agree within
       `value_tolerance_pct` and, when an allowlist is supplied, the deposit's
       counterparty is a known bridge contract. A pair whose destination is the
       sender's own address ranks above any pair without that link. Two legs
       that both carry identifiers, and different ones, are never paired. With
       `strict_identifiers` (the default) a deposit that carries an identifier
       is paired on it or not at all: when no arrival bears the same identifier,
       reporting nothing is safer than guessing from time and value.

    Identifier matches are returned first, then the rest strongest-first.
    """
    known_bridges: set[str] | None = None
    if bridge_addresses is not None:
        known_bridges = {
            normalize_address(address)
            for address in bridge_addresses
            if address and address.strip()
        }

    sources = [t for t in outbound if _is_usable_transfer(t)]
    destinations = [t for t in inbound if _is_usable_transfer(t)]
    if not sources or not destinations:
        return []

    identified = _greedy_assign(
        _match_by_identifier(sources, destinations, identifier_window_seconds)
    )
    used_sources = {(m.source_chain, m.source_tx) for m in identified}
    used_destinations = {(m.destination_chain, m.destination_tx) for m in identified}

    # Arrivals in time order, so that each deposit is compared only with the
    # releases inside its window instead of with every release in the case.
    by_time = sorted(range(len(destinations)), key=lambda j: destinations[j].timestamp)
    arrival_times = [destinations[j].timestamp for j in by_time]

    candidates: list[_Candidate[BridgeMatch]] = []
    for i, source in enumerate(sources if window_seconds > 0 else ()):
        if (source.chain, source.tx_hash) in used_sources:
            continue
        source_key = _bridge_key(source)
        if strict_identifiers and source_key:
            continue
        # The deposit leg's counterparty IS the bridge contract; anything else
        # is an ordinary transfer that merely happens to look like a hop.
        if known_bridges is not None and source.to_address not in known_bridges:
            continue
        for position in range(bisect_left(arrival_times, source.timestamp), len(by_time)):
            destination = destinations[by_time[position]]
            elapsed = (destination.timestamp - source.timestamp).total_seconds()
            if elapsed > window_seconds:
                break
            if not _crosses_chains(source, destination):
                continue
            j = by_time[position]
            delta_pct = abs(destination.value_usd - source.value_usd) / source.value_usd * 100.0
            if delta_pct > value_tolerance_pct:
                continue
            if (destination.chain, destination.tx_hash) in used_destinations:
                continue
            destination_key = _bridge_key(destination)
            if source_key and destination_key and source_key != destination_key:
                continue

            confidence = _confidence(elapsed, window_seconds, delta_pct, value_tolerance_pct)
            same_address = source.from_address == destination.to_address
            if same_address:
                confidence = round(confidence + (1.0 - confidence) * _SAME_ADDRESS_BOOST, 4)
            match = _bridge_match(
                source,
                destination,
                confidence=confidence,
                method=METHOD_SAME_ADDRESS if same_address else METHOD_TIME_VALUE,
                # Named only when an allowlist confirmed it: otherwise the
                # counterparty is an unverified guess and must not be reported
                # as an identified bridge contract.
                bridge_address=source.to_address if known_bridges is not None else None,
            )
            candidates.append(
                _Candidate(
                    score=match.confidence + (1.0 if same_address else 0.0),
                    tie_key=(source.tx_hash, destination.tx_hash),
                    left=i,
                    right=j,
                    payload=match,
                )
            )

    matches = [*identified, *_greedy_assign(candidates)]
    logger.debug(
        "bridge_matching_complete",
        outbound_legs=len(sources),
        inbound_legs=len(destinations),
        identified=len(identified),
        candidates=len(candidates),
        matches=len(matches),
        window_seconds=window_seconds,
    )
    return matches


def correlate_fiat_to_chain(
    payments: Sequence[FiatPayment],
    releases: Sequence[Transfer],
    *,
    window_seconds: int = 600,
    usd_inr_rate: float = 83.0,
    amount_tolerance_pct: float = 5.0,
) -> list[FiatCorrelation]:
    """Tie a victim's UPI/IMPS payment to the USDT escrow release it paid for.

    The window is two-sided (the spec's +/- 10 minutes): a P2P desk usually
    releases escrow just after the fiat lands, but an OTC desk fronting the
    crypto releases first and collects the transfer seconds later, and both
    are the same laundering pattern.

    `implied_rate` is deliberately reported rather than folded away. A trade
    struck far off the market rate is itself a red flag -- an inflated rate is
    how a mule gets paid for the use of the account -- so the number goes in
    front of the investigator instead of disappearing into a score.

    Results are returned strongest-first.
    """
    if window_seconds <= 0 or not _is_finite_positive(usd_inr_rate):
        return []

    usable_payments = [p for p in payments if _is_usable_payment(p)]
    usable_releases = [r for r in releases if _is_usable_transfer(r)]
    if not usable_payments or not usable_releases:
        return []

    candidates: list[_Candidate[FiatCorrelation]] = []
    for i, payment in enumerate(usable_payments):
        for j, release in enumerate(usable_releases):
            # Signed: positive means the release followed the payment (the
            # normal escrow direction), negative means the desk fronted it.
            gap = (release.timestamp - payment.timestamp).total_seconds()
            if abs(gap) > window_seconds:
                continue
            expected_inr = release.value_usd * usd_inr_rate
            delta_pct = abs(payment.amount_inr - expected_inr) / expected_inr * 100.0
            if delta_pct > amount_tolerance_pct:
                continue

            correlation = FiatCorrelation(
                payment_reference=payment.reference_id,
                payer_account=payment.payer_account,
                payee_account=payment.payee_account,
                chain_tx=release.tx_hash,
                crypto_address=release.to_address,
                amount_inr=payment.amount_inr,
                value_usd=release.value_usd,
                implied_rate=round(payment.amount_inr / release.value_usd, 4),
                elapsed_seconds=gap,
                confidence=_confidence(gap, window_seconds, delta_pct, amount_tolerance_pct),
            )
            candidates.append(
                _Candidate(
                    score=correlation.confidence,
                    tie_key=(payment.reference_id, release.tx_hash),
                    left=i,
                    right=j,
                    payload=correlation,
                )
            )

    correlations = _greedy_assign(candidates)
    logger.debug(
        "fiat_correlation_complete",
        payments=len(usable_payments),
        releases=len(usable_releases),
        candidates=len(candidates),
        correlations=len(correlations),
        window_seconds=window_seconds,
        usd_inr_rate=usd_inr_rate,
    )
    return correlations


__all__ = [
    "METHOD_IDENTIFIER",
    "METHOD_SAME_ADDRESS",
    "METHOD_TIME_VALUE",
    "BridgeMatch",
    "FiatCorrelation",
    "correlate_fiat_to_chain",
    "match_bridge_transfers",
]
