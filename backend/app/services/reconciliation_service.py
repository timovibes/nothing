"""
checks the books every night: each wallet against the ledger, each ledger transaction for
balance, and each payout against the money in transit. Every mismatch is emailed to the admins,
and a merchant whose live money doesn't add up gets no new payouts until an admin clears it.

Nothing is corrected automatically. A mismatch comes from a bug or a change made by hand, and
only a person can tell which of the two sides is right.
"""

import logging
import uuid
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from app.core.money import format_minor
from app.core.unit_of_work import unit_of_work
from app.models.merchant import Merchant
from app.models.reconciliation import ReconciliationRun
from app.repositories.merchant_repository import MerchantRepository
from app.repositories.pricing_repository import PricingRepository
from app.repositories.reconciliation_repository import ReconciliationRepository
from app.services.notification_service import NotificationService, build_ledger_mismatch_alert

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Mismatch:
    check: str  # "wallet", "transaction" or "payout"
    merchant_id: uuid.UUID | None
    livemode: bool
    currency: str
    reference_id: uuid.UUID | None  # the ledger transaction or payout; a wallet is known by the three fields above
    detail: str


class ReconciliationService:
    def __init__(self, db: Session):
        self.db = db
        self.repo = ReconciliationRepository(db)
        self.merchant_repo = MerchantRepository(db)
        self.pricing_repo = PricingRepository(db)
        self.notification_service = NotificationService(db)

    def run(self) -> ReconciliationRun:
        """
        Checks everything and stores the result. Only live mismatches freeze payouts: test money
        is never paid out, so a test mismatch has nothing to stop, but it comes from the same code
        and is reported all the same.
        """
        with unit_of_work(self.db):
            mismatches = self.find_mismatches()
            names = self.merchant_repo.get_business_names({m.merchant_id for m in mismatches if m.merchant_id})
            run = self.repo.create_run(
                wallets_checked=self.repo.count_wallets(),
                transactions_checked=self.repo.count_transactions(),
                mismatches=[_as_json(m, names) for m in mismatches],
            )
            if mismatches:
                frozen = self._freeze_payouts(mismatches)
                self._alert(mismatches, names, frozen)
        return run

    def find_mismatches(self) -> list[Mismatch]:
        """Only reads. Empty when everything adds up."""
        return [*self._check_wallets(), *self._check_transactions(), *self._check_payouts()]

    def list_runs(self, limit: int = 30) -> list[ReconciliationRun]:
        return self.repo.list_runs(limit)

    def unfreeze_payouts(self, merchant_id: uuid.UUID) -> Merchant:
        """Checks the merchant's live money again first: payouts stay frozen until it adds up."""
        with unit_of_work(self.db):
            merchant = self.merchant_repo.get_by_id(merchant_id)
            if merchant is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Merchant not found")
            still_off = [m for m in self.find_mismatches() if m.livemode and m.merchant_id == merchant_id]
            if still_off:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Payouts stay frozen: the books still don't add up. {_summary(still_off)}",
                )
            self.merchant_repo.unfreeze_payouts(merchant)
        return merchant

    # ---------- the checks ----------

    def _check_wallets(self) -> Iterator[Mismatch]:
        for row in self.repo.wallets_off_ledger():
            details = []
            if row.wallet_available != row.ledger_available:
                details.append(
                    f"The wallet's available balance is {self._money(row.wallet_available, row.currency)}, "
                    f"but the ledger says {self._money(row.ledger_available, row.currency)}."
                )
            if row.wallet_settled != row.ledger_settled:
                details.append(
                    f"The wallet says {self._money(row.wallet_settled, row.currency)} was paid out, "
                    f"but the ledger says {self._money(row.ledger_settled, row.currency)}."
                )
            for detail in details:
                yield Mismatch("wallet", row.merchant_id, row.livemode, row.currency, None, detail)

    def _check_transactions(self) -> Iterator[Mismatch]:
        for row in self.repo.broken_transactions():
            currency = "/".join(sorted(row.currencies))
            problems = []
            if row.debits != row.credits:
                problems.append(f"its debits are {self._money(row.debits, currency)} and its credits {self._money(row.credits, currency)}")
            if len(row.currencies) > 1:
                problems.append("it mixes currencies")
            if len(row.modes) > 1:
                problems.append("it mixes test and live money")
            if len(row.merchant_ids) > 1:
                problems.append("it mixes merchants")
            detail = f"Ledger transaction {row.transaction_group_id} is broken: {', and '.join(problems)}."
            for merchant_id in row.merchant_ids:
                yield Mismatch("transaction", merchant_id, any(row.modes), currency, row.transaction_group_id, detail)

    def _check_payouts(self) -> Iterator[Mismatch]:
        for row in self.repo.payouts_off_ledger():
            yield Mismatch(
                "payout", row.merchant_id, row.livemode, row.currency, row.payout_id,
                f"Payout {row.payout_id} should have {self._money(row.payout_amount, row.currency)} in transit, "
                f"but the ledger has {self._money(row.ledger_amount, row.currency)}.",
            )

    def _money(self, amount_minor: int, currency: str) -> str:
        known = self.pricing_repo.get_currency(currency)
        if known is None:  # an entry edited by hand can hold any code; show the raw number
            return f"{currency} {int(amount_minor)} (minor units)"
        return f"{currency} {format_minor(int(amount_minor), known.decimal_places)}"

    # ---------- what a mismatch leads to ----------

    def _freeze_payouts(self, mismatches: list[Mismatch]) -> set[uuid.UUID]:
        by_merchant = defaultdict(list)
        for m in mismatches:
            if m.livemode and m.merchant_id:
                by_merchant[m.merchant_id].append(m)
        for merchant_id in sorted(by_merchant):  # always the same order, so two runs at once can't deadlock
            self.merchant_repo.freeze_payouts(merchant_id, _summary(by_merchant[merchant_id]))
        return set(by_merchant)

    def _alert(self, mismatches: list[Mismatch], names: dict[uuid.UUID, str], frozen: set[uuid.UUID]) -> None:
        problems = [
            f"{names.get(m.merchant_id, 'Unknown merchant')} ({'live' if m.livemode else 'test'}): {m.detail}"
            for m in mismatches
        ]
        logger.error("reconciliation found %d mismatches:\n%s", len(problems), "\n".join(problems))
        subject, body = build_ledger_mismatch_alert(problems, sorted(names[merchant_id] for merchant_id in frozen))
        self.notification_service.alert_admins(subject, body)


def _summary(mismatches: list[Mismatch]) -> str:
    more = f" And {len(mismatches) - 1} more." if len(mismatches) > 1 else ""
    return mismatches[0].detail + more


def _as_json(m: Mismatch, names: dict[uuid.UUID, str]) -> dict:
    return {
        "check": m.check,
        "merchant_id": str(m.merchant_id) if m.merchant_id else None,
        "business_name": names.get(m.merchant_id),
        "livemode": m.livemode,
        "currency": m.currency,
        "reference_id": str(m.reference_id) if m.reference_id else None,
        "detail": m.detail,
    }
