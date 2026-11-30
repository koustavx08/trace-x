from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core import NotFoundError, ValidationError, get_logger, get_session_context
from src.core.metrics import investigations_total, wallet_analysis_total
from src.core.units import storage_metadata, transaction_amount
from src.core.validation import (
    get_chain_id_by_name,
    get_chain_info,
    is_valid_evm_address,
    to_checksum,
)
from src.models import Case, InvestigationRun, InvestigationStatus, Transaction, Wallet
from src.schemas import InvestigationRunResponse, WalletResponse

from ..providers import ProviderFactory

logger = get_logger(__name__)


async def stored_transaction_hashes(session: AsyncSession, transactions: list) -> set[str]:
    """The hashes among `transactions` that already have a row."""
    hashes = list({tx.tx_hash for tx in transactions})
    if not hashes:
        return set()
    result = await session.execute(
        select(Transaction.tx_hash).where(Transaction.tx_hash.in_(hashes))
    )
    return set(result.scalars().all())


def native_total(transactions: list, chain: str) -> Decimal:
    """Total native-coin amount moved; token transfers are not added to it."""
    return sum(
        (
            transaction_amount(tx, chain) or Decimal(0)
            for tx in transactions
            if not tx.token_address
        ),
        Decimal(0),
    )


class WalletAnalysisService:
    def __init__(self):
        ProviderFactory.initialize()

    async def validate_and_create_wallet(
        self,
        case_id: UUID,
        address: str,
        chain_id: int | None = None,
        label: str | None = None,
    ) -> WalletResponse:
        async with get_session_context() as session:
            case = await session.get(Case, case_id)
            if not case:
                raise NotFoundError("Case", str(case_id))

            if not is_valid_evm_address(address):
                raise ValidationError(f"Invalid EVM address: {address}")

            checksum_addr = to_checksum(address)

            if chain_id is None:
                chain_id = 1

            chain_info = get_chain_info(chain_id)
            if not chain_info:
                raise ValidationError(f"Unsupported chain ID: {chain_id}")

            provider = ProviderFactory.get_provider(chain_id)
            if not provider:
                raise ValidationError(f"No provider configured for chain ID: {chain_id}")

            is_valid = await provider.validate_address(checksum_addr)
            if not is_valid:
                raise ValidationError(f"Address validation failed on chain: {chain_info['name']}")

            existing = await session.execute(
                select(Wallet).where(
                    Wallet.case_id == case_id,
                    Wallet.address == checksum_addr,
                    Wallet.chain == chain_info["name"],
                )
            )
            if existing.scalar_one_or_none():
                raise ValidationError(f"Wallet already tracked in this case: {checksum_addr}")

            balance = await provider.get_wallet_balance(checksum_addr)

            wallet = Wallet(
                case_id=case_id,
                address=checksum_addr,
                chain=chain_info["name"],
                label=label or "Suspect Wallet",
                attribution_status="unverified",
                risk_score=0.0,
                wallet_metadata={
                    "eth_balance": balance.eth_balance,
                    "token_count": len(balance.tokens),
                    "last_balance_check": balance.last_updated.isoformat()
                    if balance.last_updated
                    else None,
                },
            )
            session.add(wallet)
            await session.flush()
            await session.refresh(wallet)

            logger.info(
                "wallet_created",
                wallet_id=str(wallet.id),
                case_id=str(case_id),
                address=checksum_addr,
                chain=chain_info["name"],
            )

            return WalletResponse.model_validate(wallet)

    async def analyze_wallet(
        self,
        wallet_id: UUID,
        trace_depth: int = 5,
        max_transactions: int = 1000,
    ) -> InvestigationRunResponse:
        async with get_session_context() as session:
            wallet = await session.get(Wallet, wallet_id)
            if not wallet:
                raise NotFoundError("Wallet", str(wallet_id))

            case = await session.get(Case, wallet.case_id)
            if not case:
                raise NotFoundError("Case", str(wallet.case_id))

            chain_id = self._get_chain_id(wallet.chain)
            provider = ProviderFactory.get_provider(chain_id)
            if not provider:
                raise ValidationError(f"No provider for chain: {wallet.chain}")

            investigation = InvestigationRun(
                case_id=wallet.case_id,
                wallet_id=wallet_id,
                status=InvestigationStatus.RUNNING,
                config={
                    "trace_depth": trace_depth,
                    "max_transactions": max_transactions,
                    "started_at": datetime.utcnow().isoformat(),
                },
            )
            session.add(investigation)
            await session.flush()
            await session.refresh(investigation)

            try:
                transactions = await provider.get_transactions_by_address(
                    wallet.address,
                    start_block=0,
                    end_block=None,
                    page=1,
                    page_size=max_transactions,
                )

                stored = await stored_transaction_hashes(session, transactions)
                for tx in transactions:
                    if tx.tx_hash in stored:
                        continue
                    stored.add(tx.tx_hash)
                    db_tx = Transaction(
                        wallet_id=wallet_id,
                        tx_hash=tx.tx_hash,
                        block_number=tx.block_number,
                        timestamp=tx.timestamp,
                        from_address=tx.from_address,
                        to_address=tx.to_address,
                        value=tx.value,
                        value_usd=tx.value_usd,
                        token_address=tx.token_address,
                        token_symbol=tx.token_symbol,
                        method=tx.method,
                        is_suspicious=False,
                        transaction_metadata=storage_metadata(tx),
                    )
                    session.add(db_tx)

                investigation.status = InvestigationStatus.COMPLETED
                investigation.completed_at = datetime.utcnow()
                investigation.result_summary = {
                    "transactions_found": len(transactions),
                    "unique_addresses": len(
                        set(
                            [tx.from_address for tx in transactions]
                            + [tx.to_address for tx in transactions]
                        )
                    ),
                    "total_value_eth": str(native_total(transactions, wallet.chain)),
                    "chains_analyzed": [wallet.chain],
                }

                wallet.wallet_metadata = wallet.wallet_metadata or {}
                wallet.wallet_metadata["last_analysis"] = datetime.utcnow().isoformat()
                wallet.wallet_metadata["transactions_analyzed"] = len(transactions)

                await session.flush()
                await session.refresh(investigation)
                investigations_total.labels(status="completed").inc()
                wallet_analysis_total.labels(status="completed").inc()

                logger.info(
                    "wallet_analysis_completed",
                    investigation_id=str(investigation.id),
                    wallet_id=str(wallet_id),
                    transactions_found=len(transactions),
                )

                return InvestigationRunResponse.model_validate(investigation)

            except Exception as e:
                investigation.status = InvestigationStatus.FAILED
                investigation.error_message = str(e)
                investigation.completed_at = datetime.utcnow()
                await session.flush()
                await session.refresh(investigation)
                investigations_total.labels(status="failed").inc()
                wallet_analysis_total.labels(status="failed").inc()

                logger.error(
                    "wallet_analysis_failed",
                    investigation_id=str(investigation.id),
                    wallet_id=str(wallet_id),
                    error=str(e),
                )

                return InvestigationRunResponse.model_validate(investigation)

    async def trace_fund_flow(
        self,
        wallet_id: UUID,
        max_hops: int = 5,
        min_value_eth: float = 0.001,
    ) -> dict[str, Any]:
        async with get_session_context() as session:
            wallet = await session.get(Wallet, wallet_id)
            if not wallet:
                raise NotFoundError("Wallet", str(wallet_id))

            chain_id = self._get_chain_id(wallet.chain)
            provider = ProviderFactory.get_provider(chain_id)
            if not provider:
                raise ValidationError(f"No provider for chain: {wallet.chain}")

            visited: set[str] = set()
            queue: list[tuple[str, int, list]] = [(wallet.address, 0, [])]
            paths = []
            edges = []

            while queue and len(visited) < 1000:
                current_addr, hop, path = queue.pop(0)

                if current_addr in visited or hop >= max_hops:
                    continue

                visited.add(current_addr)

                txs = await provider.get_transactions_by_address(
                    current_addr,
                    page=1,
                    page_size=100,
                )

                for tx in txs:
                    # The threshold is in whole units of the transferred asset.
                    amount = transaction_amount(tx, wallet.chain)
                    if amount is None or float(amount) < min_value_eth:
                        continue

                    edges.append(
                        {
                            "from": tx.from_address,
                            "to": tx.to_address,
                            "value": tx.value,
                            "amount": float(amount),
                            "asset": tx.token_symbol,
                            "value_eth": None if tx.token_address else float(amount),
                            "tx_hash": tx.tx_hash,
                            "block": tx.block_number,
                            "timestamp": tx.timestamp.isoformat(),
                            "hop": hop,
                        }
                    )

                    if tx.to_address not in visited and hop + 1 < max_hops:
                        new_path = path + [tx.to_address]
                        queue.append((tx.to_address, hop + 1, new_path))
                        paths.append(
                            {
                                "path": new_path,
                                "length": len(new_path),
                                "total_value_eth": sum(
                                    e["value_eth"] or 0.0 for e in edges if e["to"] in new_path
                                ),
                            }
                        )

            return {
                "root_address": wallet.address,
                "wallets_traced": len(visited),
                "edges": edges,
                "paths": paths[:50],
                "max_hops_reached": max(e["hop"] for e in edges) if edges else 0,
            }

    def _get_chain_id(self, chain_name: str) -> int:
        return get_chain_id_by_name(chain_name) or 1


wallet_analysis_service = WalletAnalysisService()
