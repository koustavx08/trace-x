"""Sender and recipient links are written per transfer, with the right direction.

The Neo4j client is replaced by a recorder, so these tests check the statements
and parameters that would be sent. They do not execute Cypher.
"""

from datetime import datetime
from unittest.mock import AsyncMock

import pytest

from src.graph.models import GraphTransaction
from src.graph.repository import GraphRepository, _node_amount

USDT = "0xdac17f958d2ee523a2206206994597c13d831ec7"


def _transfer(sender="0xAAA", recipient="0xBBB", token=None, value="1000000000000000000"):
    return GraphTransaction(
        tx_hash="0xHASH",
        chain="ethereum",
        block_number=1,
        timestamp=datetime(2026, 1, 1),
        from_address=sender,
        to_address=recipient,
        value=value,
        token_address=token,
    )


@pytest.fixture
def repository():
    repo = GraphRepository()
    repo._client = AsyncMock()
    return repo


def _writes(repo):
    return [(call.args[0], call.args[1]) for call in repo._client.execute_write.await_args_list]


async def test_each_end_is_linked_to_its_own_wallet(repository):
    await repository.upsert_transaction(_transfer())

    links = {
        params["address"]: query
        for query, params in _writes(repository)
        if "address" in params and "MERGE (w:Wallet" in query
    }
    assert "MERGE (w)-[r:SENT]->(t)" in links["0xaaa"]
    assert "MERGE (t)-[r:RECEIVED]->(w)" in links["0xbbb"]
    assert len(links) == 2


async def test_an_empty_endpoint_is_not_linked(repository):
    await repository.upsert_transaction(_transfer(recipient=""))

    linked = [p["address"] for q, p in _writes(repository) if "MERGE (w:Wallet" in q]
    assert linked == ["0xaaa"]


async def test_transfers_sharing_a_hash_stay_separate(repository):
    await repository.upsert_transaction(_transfer("0xAAA", "0xBBB"))
    await repository.upsert_transaction(_transfer("0xBBB", "0xCCC", token=USDT, value="5000000"))

    merges = [p for q, p in _writes(repository) if q.strip().startswith("MERGE (t:Transaction")]
    keys = {(p["from_address"], p["to_address"], p["token_key"]) for p in merges}
    assert keys == {("0xaaa", "0xbbb", ""), ("0xbbb", "0xccc", USDT)}
    assert [p["amount"] for p in merges] == [1.0, 5.0]


def test_older_nodes_get_an_amount_from_their_own_chain():
    assert _node_amount({"value": "150000000", "chain": "bitcoin"}) == 1.5
    assert _node_amount({"value": "5000000", "chain": "ethereum", "token_address": USDT}) == 5.0
    assert _node_amount({"amount": 2.5, "value": "1", "chain": "ethereum"}) == 2.5
    assert _node_amount({"value": "1", "chain": "ethereum", "token_address": "0xunknown"}) is None
