"""Token amounts.

The `value` string on a transaction does not have one unit. JSON-RPC nodes
report base units (wei, or a token's smallest unit); Alchemy, TronGrid and the
Bitcoin provider report amounts that are already scaled. Assets also differ in
precision: USDT on Ethereum has 6 decimals, WBTC has 8, ether has 18. Providers
record the unit in `metadata["value_unit"]`, and everything that needs an amount
asks `token_amount`, which returns None instead of guessing.
"""

from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from typing import Any

VALUE_UNIT_KEY = "value_unit"
DECIMALS_KEY = "token_decimals"
UNIT_BASE = "base"
UNIT_DECIMAL = "decimal"

#: Decimals of each chain's native coin.
NATIVE_DECIMALS: dict[str, int] = {
    "ethereum": 18,
    "polygon": 18,
    "bsc": 18,
    "arbitrum": 18,
    "optimism": 18,
    "base": 18,
    "avalanche": 18,
    "tron": 6,
    "bitcoin": 8,
    "solana": 9,
}

#: Chains whose native coin is ether, where ether-denominated thresholds apply.
ETHER_CHAINS = frozenset({"ethereum", "arbitrum", "optimism", "base"})

#: Widely used token contracts, for sources that do not report decimals.
KNOWN_TOKEN_DECIMALS: dict[tuple[str, str], int] = {
    ("ethereum", "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48"): 6,  # USDC
    ("ethereum", "0xdac17f958d2ee523a2206206994597c13d831ec7"): 6,  # USDT
    ("ethereum", "0x2260fac5e5542a773aa44fbcfedf7c193bc2c599"): 8,  # WBTC
    ("ethereum", "0x6b175474e89094c44da98b954eedeac495271d0f"): 18,  # DAI
    ("ethereum", "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2"): 18,  # WETH
    ("polygon", "0x2791bca1f2de4661ed88a30c99a7a9449aa84174"): 6,  # USDC.e
    ("polygon", "0x3c499c542cef5e3811e1192ce70d8cc03d5c3359"): 6,  # USDC
    ("polygon", "0xc2132d05d31c914a87c6611c10748aeb04b58e8f"): 6,  # USDT
    ("polygon", "0x7ceb23fd6bc0add59e62ac25578270cff1b9f619"): 18,  # WETH
    ("arbitrum", "0xaf88d065e77c8cc2239327c5edb3a432268e5831"): 6,  # USDC
    ("arbitrum", "0xfd086bc7cd5c481dcc9c85ebe478a1c0b69fcbb9"): 6,  # USDT
    ("optimism", "0x0b2c639c533813f4aa9d7837caf62653d097ff85"): 6,  # USDC
    ("optimism", "0x94b008aa00579c1307b0ef2c499ad98a8ce58e58"): 6,  # USDT
    ("base", "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913"): 6,  # USDC
    ("bsc", "0x55d398326f99059ff775485246999027b3197955"): 18,  # USDT
    ("bsc", "0x8ac76a51cc950d9822d68b83fe1ad97b32cd580d"): 18,  # USDC
    ("tron", "tr7nhqjekqxgtci8q8zy4pl8otszgjlj6t"): 6,  # USDT
}

_MAX_DECIMALS = 36


def _as_decimals(candidate: Any) -> int | None:
    """Parse a decimals field given as an int, a digit string or a hex string."""
    if candidate is None or isinstance(candidate, bool):
        return None
    try:
        if isinstance(candidate, str) and candidate.lower().startswith("0x"):
            parsed = int(candidate, 16)
        else:
            parsed = int(candidate)
    except (TypeError, ValueError):
        return None
    return parsed if 0 <= parsed <= _MAX_DECIMALS else None


def token_amount(
    value: Any,
    *,
    chain: str | None,
    token_address: str | None = None,
    token_decimals: Any = None,
    metadata: Mapping[str, Any] | None = None,
) -> Decimal | None:
    """The transferred amount in whole units of the asset, or None if unknown.

    A value marked as decimal, or written with a fraction or exponent, is
    already scaled. Otherwise it is a count of base units and is divided by the
    asset's decimals: those supplied with the transfer, then the known-token
    table, or the chain's native precision when there is no token contract.
    """
    text = str(value).strip()
    try:
        number = Decimal(text)
    except InvalidOperation:
        return None
    if not number.is_finite() or number < 0:
        return None

    details = metadata or {}
    if details.get(VALUE_UNIT_KEY) == UNIT_DECIMAL or any(mark in text for mark in ".eE"):
        return number

    decimals = _as_decimals(token_decimals)
    if decimals is None:
        decimals = _as_decimals(details.get(DECIMALS_KEY))
    if decimals is None:
        network = (chain or "").lower()
        if token_address:
            decimals = KNOWN_TOKEN_DECIMALS.get((network, token_address.lower()))
        else:
            decimals = NATIVE_DECIMALS.get(network)
    if decimals is None:
        return None
    return number.scaleb(-decimals)


def transaction_amount(tx: Any, chain: str | None) -> Decimal | None:
    """`token_amount` for any transaction-like object (provider, graph or ORM)."""
    metadata = getattr(tx, "transaction_metadata", None) or getattr(tx, "metadata", None)
    return token_amount(
        tx.value,
        chain=chain,
        token_address=getattr(tx, "token_address", None),
        token_decimals=getattr(tx, "token_decimals", None),
        metadata=metadata if isinstance(metadata, Mapping) else None,
    )


def storage_metadata(tx: Any) -> dict[str, Any]:
    """Provider metadata plus the decimals, so a stored row stays interpretable."""
    metadata = dict(getattr(tx, "metadata", None) or {})
    decimals = _as_decimals(getattr(tx, "token_decimals", None))
    if decimals is not None:
        metadata[DECIMALS_KEY] = decimals
    return metadata
