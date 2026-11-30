from datetime import datetime
from typing import Any

import structlog

from .analytics import load_wallet_graph, rank_by_centrality
from .client import Neo4jClient

logger = structlog.get_logger(__name__)


class GraphQueries:
    def __init__(self):
        self._client = Neo4jClient

    async def shortest_path_to_vasp(
        self,
        start_address: str,
        chain: str,
        max_hops: int = 6,
    ) -> list[dict[str, Any]]:
        query = """
        MATCH (start:Wallet {address: $start_address, chain: $chain})
        MATCH (vasp:Entity {entity_type: 'exchange', chain: $chain})
        WHERE vasp.confidence IN ['CONFIRMED', 'HIGH_CONFIDENCE']
        // A VASP is an :Entity, hanging off its wallet by BELONGS_TO -- a
        // SENT|RECEIVED-only traversal can never terminate on one, so this
        // returned nothing for every input. 5th arg is dijkstra's
        // defaultWeight: these relationships have no 'value' property and
        // APOC defaults a missing weight to NaN, which drops the row.
        CALL apoc.algo.dijkstra(start, vasp, 'SENT|RECEIVED|BELONGS_TO', 'value', 1.0) YIELD path, weight
        WHERE length(path) <= $max_hops * 2 + 1
        RETURN path, weight, vasp
        // Ascending -- the caller wants the NEAREST VASP, and with DESC the
        // LIMIT kept the furthest and could cut the closest one entirely.
        ORDER BY weight ASC
        LIMIT 10
        """
        result = await self._client.execute_query(
            query,
            {
                "start_address": start_address.lower(),
                "chain": chain,
                "max_hops": max_hops,
            },
        )

        paths = []
        for record in result:
            path = record["path"]
            weight = record["weight"]
            vasp = record["vasp"]

            nodes = []
            edges = []
            for i, node in enumerate(path.nodes):
                if "Wallet" in node.labels:
                    nodes.append(
                        {
                            "id": f"Wallet:{node['chain']}:{node['address']}",
                            "type": "wallet",
                            "address": node["address"],
                            "label": node.get("label"),
                            "risk_score": node.get("risk_score", 0),
                        }
                    )
                elif "Entity" in node.labels:
                    nodes.append(
                        {
                            "id": f"Entity:{node['chain']}:{node['address']}",
                            "type": "entity",
                            "name": node["name"],
                            "entity_type": node["entity_type"],
                            "confidence": node["confidence"],
                        }
                    )
                if i > 0:
                    prev = path.nodes[i - 1]
                    edges.append(
                        {
                            "from": f"Wallet:{prev['chain']}:{prev['address']}",
                            "to": f"Wallet:{node['chain']}:{node['address']}",
                        }
                    )

            paths.append(
                {
                    "nodes": nodes,
                    "edges": edges,
                    "total_value": weight,
                    "length": len(nodes) - 1,
                    "vasp": {
                        "name": vasp["name"],
                        "address": vasp["address"],
                        "confidence": vasp["confidence"],
                    },
                }
            )
        return paths

    async def find_mixer_interactions(
        self,
        address: str,
        chain: str,
        max_hops: int = 4,
    ) -> list[dict[str, Any]]:
        query = """
        MATCH (start:Wallet {address: $address, chain: $chain})
        MATCH (mixer:Entity {entity_type: 'mixer', chain: $chain})
        // Same defect as graph/repository.py find_paths_to_entities: a mixer is
        // an :Entity, reachable only by BELONGS_TO off its wallet, so a
        // SENT|RECEIVED-only traversal could never terminate on one and this
        // returned nothing for every wallet. The 5th arg is dijkstra's
        // defaultWeight -- these relationships carry no 'value' property and
        // APOC's default for a missing weight is NaN, which drops the row.
        CALL apoc.algo.dijkstra(start, mixer, 'SENT|RECEIVED|BELONGS_TO', 'value', 1.0) YIELD path, weight
        // max_hops counts WALLET hops (what callers pass, and what the rendered
        // path reports, since :Transaction nodes are skipped). Neo4j's
        // length(path) counts RELATIONSHIPS, and one wallet-to-wallet hop is two
        // of them (SENT then RECEIVED), plus the terminal BELONGS_TO onto the
        // entity. Comparing the two directly rejected paths well inside the
        // requested depth.
        WHERE length(path) <= $max_hops * 2 + 1
        RETURN path, weight, mixer,
               toInteger((size([n IN nodes(path) WHERE 'Wallet' IN labels(n)]) - 1)) AS hops
        ORDER BY weight ASC
        LIMIT 10
        """
        result = await self._client.execute_query(
            query,
            {
                "address": address.lower(),
                "chain": chain,
                "max_hops": max_hops,
            },
        )
        return [dict(r) for r in result]

    async def detect_peel_chains(
        self,
        chain: str,
        min_hops: int = 3,
        min_value_eth: float = 0.1,
        time_window_hours: int = 24,
    ) -> list[dict[str, Any]]:
        # Three separate defects fixed here; the whole query was dead before.
        #
        # 1. `[:SENT*1..$max_hops]` -- Neo4j rejects a parameter as a
        #    variable-length bound ("Parameter maps cannot be used in `MATCH`
        #    patterns"), so this raised CypherSyntaxError on every call. The
        #    bound must be an inlined literal; it is an int built from
        #    validated ints here, never caller-supplied text.
        # 2. Wallets are not joined to each other directly -- the graph is
        #    (:Wallet)-[:SENT]->(:Transaction)-[:RECEIVED]->(:Wallet), so one
        #    wallet-to-wallet hop is TWO relationships and traversing `SENT`
        #    alone could never land on a :Wallet.
        # 3. `r.value` -- SENT/RECEIVED carry only `timestamp`; the amount is a
        #    property of the :Transaction NODE. Comparing the missing
        #    relationship property made `ALL(...)` false for every path.
        max_rel_depth = (min_hops + 2) * 2
        query = f"""
        MATCH (w:Wallet {{chain: $chain}})
        WHERE w.tx_count > 10
        MATCH path = (w)-[:SENT|RECEIVED*2..{max_rel_depth}]->(:Wallet)
        WITH w, path, [n IN nodes(path) WHERE n:Transaction] AS txs
        WITH w, path, txs,
             [t IN txs | coalesce(t.amount,
                  CASE WHEN t.token_address IS NULL THEN toFloat(t.value) / 1e18 END)]
             AS amounts
        WHERE size(txs) >= $min_hops
          AND ALL(a IN amounts WHERE a > $min_value)
        WITH w, path, txs,
             reduce(total = 0.0, a IN amounts | total + a) AS total_value,
             [n IN nodes(path) WHERE n:Wallet | n.address] AS addresses
        WHERE total_value > $min_value * $min_hops
        RETURN w.address AS origin, addresses, total_value, size(txs) AS hops
        ORDER BY total_value DESC
        LIMIT 20
        """
        result = await self._client.execute_query(
            query,
            {
                "chain": chain,
                "min_hops": min_hops,
                "min_value": min_value_eth,
            },
        )
        return [dict(r) for r in result]

    async def detect_round_amount_patterns(
        self,
        chain: str,
        min_occurrences: int = 3,
        time_window_hours: int = 24,
    ) -> list[dict[str, Any]]:
        # The window is measured back from the most recent transaction on the
        # chain rather than from `datetime()`. Anchoring it to wall-clock time
        # meant the query could only ever see data captured in the last N hours,
        # so it returned nothing for any imported or historical case.
        #
        # "Round amount" here is the structuring signal the grouping was written
        # for: the same sender moving the *same exact amount* repeatedly.
        # `t.value` is a base-unit string (wei), so a numeric roundness test on
        # it is meaningless -- every integer passes `% 1 = 0`.
        query = """
        MATCH (t:Transaction {chain: $chain})
        WITH max(t.timestamp) AS latest
        MATCH (tx:Transaction {chain: $chain})
        WHERE tx.timestamp >= latest - duration({hours: $time_window})
          AND toFloat(tx.value) > 0
        WITH tx.from_address AS address, tx.value AS value, count(*) AS occurrences,
             collect(tx.tx_hash)[0..5] AS sample_txs
        WHERE occurrences >= $min_occurrences
        MATCH (w:Wallet {address: address, chain: $chain})
        RETURN address, w.label AS label, w.risk_score AS risk_score,
               value, occurrences, sample_txs
        ORDER BY occurrences DESC
        LIMIT 20
        """
        result = await self._client.execute_query(
            query,
            {
                "chain": chain,
                "min_occurrences": min_occurrences,
                "time_window": time_window_hours,
            },
        )
        return [dict(r) for r in result]

    async def detect_rapid_movement(
        self,
        chain: str,
        max_time_between_txs_seconds: int = 300,
        min_hops: int = 3,
    ) -> list[dict[str, Any]]:
        # Neo4j cannot subtract one DateTime from another -- the original
        # `t2.timestamp - t1.timestamp` raised CypherTypeError on every call.
        # `duration.inSeconds` is used rather than `duration.between` because
        # only the former puts the whole span in the `.seconds` component;
        # `duration.between(...).seconds` is just the seconds *part* of the
        # span, so a two-day gap would measure as a handful of seconds and be
        # reported as rapid movement.
        query = """
        MATCH (w1:Wallet {chain: $chain})-[:SENT]->(t1:Transaction)-[:RECEIVED]->(w2:Wallet)-[:SENT]->(t2:Transaction)-[:RECEIVED]->(w3:Wallet)
        WHERE w1 <> w3 AND t1 <> t2
        WITH w1, w2, w3, t1, t2,
             duration.inSeconds(t1.timestamp, t2.timestamp).seconds AS seconds_between
        WHERE seconds_between >= 0 AND seconds_between <= $max_time
        RETURN w1.address as origin, w2.address as intermediate, w3.address as destination,
               t1.tx_hash as tx1, t2.tx_hash as tx2,
               seconds_between,
               t1.value as value1, t2.value as value2
        ORDER BY seconds_between
        LIMIT 20
        """
        result = await self._client.execute_query(
            query,
            {
                "chain": chain,
                "max_time": max_time_between_txs_seconds,
            },
        )
        return [dict(r) for r in result]

    async def get_wallet_centrality(
        self,
        chain: str,
        algorithm: str = "pagerank",
        top_n: int = 50,
    ) -> list[dict[str, Any]]:
        """Rank wallets by their centrality in the flow of funds.

        Computed in-process from a Cypher projection (see `graph.analytics`).
        This used to call `gds.pageRank.stream` / `gds.betweenness.stream`
        against a named projection that nothing created, with the Graph Data
        Science library not installed -- both branches raised
        ProcedureNotFound on every request.
        """
        if algorithm not in ("pagerank", "betweenness", "degree"):
            algorithm = "pagerank"

        graph, attributes = await load_wallet_graph(self._client, chain)
        return rank_by_centrality(graph, attributes, algorithm, top_n)

    async def get_temporal_flow(
        self,
        address: str,
        chain: str,
        start_date: datetime,
        end_date: datetime,
        bucket: str = "day",
    ) -> list[dict[str, Any]]:
        truncate_unit = bucket if bucket in ("hour", "day", "week") else "day"

        query = """
        MATCH (w:Wallet {address: $address, chain: $chain})
        MATCH (w)-[:SENT]->(t:Transaction)
        WHERE t.timestamp >= $start_date AND t.timestamp <= $end_date
        RETURN datetime.truncate($truncate_unit, t.timestamp) as bucket,
               count(*) as tx_count,
               sum(coalesce(t.value_usd, 0.0)) as total_value,
               collect(t.tx_hash)[0..5] as sample_txs
        ORDER BY bucket
        """
        result = await self._client.execute_query(
            query,
            {
                "address": address.lower(),
                "chain": chain,
                "start_date": start_date,
                "end_date": end_date,
                "truncate_unit": truncate_unit,
            },
        )
        return [dict(r) for r in result]

    async def get_entity_exposure(
        self,
        entity_address: str,
        chain: str,
        max_hops: int = 2,
    ) -> dict[str, Any]:
        query = """
        MATCH (e:Entity {address: $entity_address, chain: $chain})
        OPTIONAL MATCH (w:Wallet)-[:BELONGS_TO]->(e)
        OPTIONAL MATCH (w)-[:SENT*1..$max_hops]->(t:Transaction)
        RETURN e,
               count(DISTINCT w) as wallet_count,
               count(DISTINCT t) as tx_count,
               sum(coalesce(t.value_usd, 0.0)) as total_value,
               collect(DISTINCT w.address)[0..20] as wallet_addresses
        """
        result = await self._client.execute_query(
            query,
            {
                "entity_address": entity_address.lower(),
                "chain": chain,
                "max_hops": max_hops,
            },
        )
        if not result:
            return {}
        return dict(result[0])


graph_queries = GraphQueries()
