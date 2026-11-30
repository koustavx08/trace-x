"""Token amounts are scaled by the asset's own decimals, never a fixed 18."""

from decimal import Decimal

import pytest

from src.core.units import (
    DECIMALS_KEY,
    UNIT_BASE,
    UNIT_DECIMAL,
    VALUE_UNIT_KEY,
    storage_metadata,
    token_amount,
)
from src.providers.base import BlockchainTransaction

USDT = "0xdAC17F958D2ee523a2206206994597C13D831ec7"


@pytest.mark.parametrize(
    ("value", "chain", "expected"),
    [
        ("1500000000000000000", "ethereum", "1.5"),
        ("150000000", "bitcoin", "1.5"),
        ("1500000", "tron", "1.5"),
        ("1500000000", "solana", "1.5"),
    ],
)
def test_native_coin_uses_the_chain_precision(value, chain, expected):
    assert token_amount(value, chain=chain) == Decimal(expected)


def test_six_decimal_token_is_not_read_as_dust():
    amount = token_amount("2500000000", chain="ethereum", token_address=USDT)
    assert amount == Decimal("2500")


def test_supplied_decimals_override_the_known_table():
    amount = token_amount("2500", chain="ethereum", token_address=USDT, token_decimals=2)
    assert amount == Decimal("25")


@pytest.mark.parametrize("decimals", [6, "6", "0x6"])
def test_decimals_from_metadata(decimals):
    amount = token_amount(
        "7000000",
        chain="ethereum",
        token_address="0xunknown",
        metadata={VALUE_UNIT_KEY: UNIT_BASE, DECIMALS_KEY: decimals},
    )
    assert amount == Decimal("7")


def test_unknown_token_has_no_amount():
    assert token_amount("1000", chain="ethereum", token_address="0xunknown") is None


def test_already_scaled_values_are_left_alone():
    marked = token_amount("3", chain="ethereum", metadata={VALUE_UNIT_KEY: UNIT_DECIMAL})
    assert marked == Decimal("3")
    assert token_amount("0.25", chain="ethereum") == Decimal("0.25")


@pytest.mark.parametrize("value", ["", "abc", "-1", "NaN", "Infinity", None])
def test_unusable_values_have_no_amount(value):
    assert token_amount(value, chain="ethereum") is None


def test_storage_metadata_keeps_the_decimals():
    tx = BlockchainTransaction(
        tx_hash="0x1",
        block_number=1,
        timestamp=None,
        from_address="0xa",
        to_address="0xb",
        value="1000000",
        token_decimals=6,
        metadata={"source": "test"},
    )
    assert storage_metadata(tx) == {"source": "test", DECIMALS_KEY: 6}
