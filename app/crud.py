"""
Business logic for turning raw events into derived transaction state.

Idempotency strategy
---------------------
1. `payment_events.event_id` has a DB-level UNIQUE constraint. That's the
   actual source of truth for "have we seen this event before" - not an
   in-memory cache or a pre-check that could race.
2. We still do a cheap SELECT first (fast path, uses the unique index) to
   avoid an unnecessary INSERT + rollback on the common case of a client
   retrying a request it already saw succeed.
3. If concurrent requests race, the DB's UNIQUE constraints remain the
    source of truth. Exact event retries are ignored; conflicting reuse is
    rejected after reloading the winning event.
4. Applying an event to the derived `transactions` row is monotonic on
   event timestamp (`last_payment_event_at` / `last_settlement_event_at`),
   so replays and out-of-order delivery can't move state backwards.
"""
from datetime import datetime, timezone
from typing import Tuple

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from . import models, schemas


class EventConflictError(Exception):
    """Raised when an event ID or transaction ID is reused inconsistently."""


def _naive_utc(value: datetime) -> datetime:
    if value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


PAYMENT_EVENT_TO_STATUS = {
    models.EventType.payment_initiated: models.PaymentStatus.initiated,
    models.EventType.payment_processed: models.PaymentStatus.processed,
    models.EventType.payment_failed: models.PaymentStatus.failed,
}

TERMINAL_PAYMENT_STATUSES = {models.PaymentStatus.processed, models.PaymentStatus.failed}


def get_or_create_merchant(db: Session, merchant_id: str, merchant_name: str | None) -> models.Merchant:
    merchant = db.get(models.Merchant, merchant_id)
    if merchant is None:
        merchant = models.Merchant(merchant_id=merchant_id, merchant_name=merchant_name or merchant_id)
        db.add(merchant)
    elif merchant_name and merchant.merchant_name != merchant_name:
        merchant.merchant_name = merchant_name
    return merchant


def _get_or_create_transaction(db: Session, event_in: schemas.EventIn) -> models.Transaction:
    txn = db.get(models.Transaction, event_in.transaction_id)
    if txn is None:
        txn = models.Transaction(
            transaction_id=event_in.transaction_id,
            merchant_id=event_in.merchant_id,
            amount=event_in.amount,
            currency=event_in.currency,
            payment_status=models.PaymentStatus.initiated,
            settlement_status=models.SettlementStatus.unsettled,
        )
        db.add(txn)
    return txn


def _validate_event_retry(
    existing: models.PaymentEvent,
    event_in: schemas.EventIn,
    event_type: models.EventType,
) -> None:
    payload_matches = (
        existing.event_type == event_type
        and existing.transaction_id == event_in.transaction_id
        and existing.merchant_id == event_in.merchant_id
        and existing.amount == event_in.amount
        and existing.currency == event_in.currency
        and _naive_utc(existing.timestamp) == event_in.timestamp
    )
    if not payload_matches:
        raise EventConflictError(
            f"event_id '{event_in.event_id}' was already used with different recorded event data"
        )


def _validate_transaction_identity(
    txn: models.Transaction,
    event_in: schemas.EventIn,
) -> None:
    identity_matches = (
        txn.merchant_id == event_in.merchant_id
        and txn.amount == event_in.amount
        and txn.currency == event_in.currency
    )
    if not identity_matches:
        raise EventConflictError(
            f"transaction_id '{event_in.transaction_id}' already exists with different "
            "merchant_id, amount, or currency"
        )


def _mark_terminal_event_conflict(db: Session, txn: models.Transaction) -> None:
    terminal_events = set(
        db.scalars(
            select(models.PaymentEvent.event_type).where(
                models.PaymentEvent.transaction_id == txn.transaction_id,
                models.PaymentEvent.event_type.in_(
                    [models.EventType.payment_processed, models.EventType.payment_failed]
                ),
            )
        ).all()
    )
    if {
        models.EventType.payment_processed,
        models.EventType.payment_failed,
    }.issubset(terminal_events):
        txn.has_conflicting_events = 1


def _apply_event_to_transaction(txn: models.Transaction, event_type: models.EventType, event_in: schemas.EventIn) -> None:
    if event_type in PAYMENT_EVENT_TO_STATUS:
        last_payment_event_at = (
            _naive_utc(txn.last_payment_event_at)
            if txn.last_payment_event_at is not None
            else None
        )
        if last_payment_event_at is None or event_in.timestamp >= last_payment_event_at:
            new_status = PAYMENT_EVENT_TO_STATUS[event_type]
            if (
                txn.payment_status in TERMINAL_PAYMENT_STATUSES
                and new_status in TERMINAL_PAYMENT_STATUSES
                and new_status != txn.payment_status
            ):
                txn.has_conflicting_events = 1
            txn.payment_status = new_status
            txn.last_payment_event_at = event_in.timestamp
    elif event_type == models.EventType.settled:
        last_settlement_event_at = (
            _naive_utc(txn.last_settlement_event_at)
            if txn.last_settlement_event_at is not None
            else None
        )
        if last_settlement_event_at is None or event_in.timestamp >= last_settlement_event_at:
            txn.settlement_status = models.SettlementStatus.settled
            txn.last_settlement_event_at = event_in.timestamp


def ingest_event(db: Session, event_in: schemas.EventIn) -> Tuple[str, models.Transaction]:
    return _ingest_event(db, event_in, retry_integrity_error=True)


def _ingest_event(
    db: Session,
    event_in: schemas.EventIn,
    retry_integrity_error: bool,
) -> Tuple[str, models.Transaction]:
    """Ingest one event idempotently. Returns (status, transaction)."""
    event_type = models.EventType(event_in.event_type)

    existing = db.scalar(select(models.PaymentEvent).where(models.PaymentEvent.event_id == event_in.event_id))
    if existing is not None:
        _validate_event_retry(existing, event_in, event_type)
        existing_txn = db.get(models.Transaction, existing.transaction_id)
        if existing_txn is None:
            raise EventConflictError(
                f"event_id '{event_in.event_id}' refers to a missing transaction"
            )
        return "duplicate_ignored", existing_txn

    txn = db.scalar(
        select(models.Transaction)
        .where(models.Transaction.transaction_id == event_in.transaction_id)
        .with_for_update()
    )
    if txn is not None:
        _validate_transaction_identity(txn, event_in)

    get_or_create_merchant(db, event_in.merchant_id, event_in.merchant_name)
    if txn is None:
        txn = _get_or_create_transaction(db, event_in)

    event_row = models.PaymentEvent(
        event_id=event_in.event_id,
        event_type=event_type,
        transaction_id=event_in.transaction_id,
        merchant_id=event_in.merchant_id,
        amount=event_in.amount,
        currency=event_in.currency,
        timestamp=event_in.timestamp,
    )
    db.add(event_row)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        existing = db.scalar(select(models.PaymentEvent).where(models.PaymentEvent.event_id == event_in.event_id))
        if existing is None:
            if retry_integrity_error:
                return _ingest_event(db, event_in, retry_integrity_error=False)
            raise
        _validate_event_retry(existing, event_in, event_type)
        existing_txn = db.get(models.Transaction, existing.transaction_id)
        if existing_txn is None:
            raise EventConflictError(
                f"event_id '{event_in.event_id}' refers to a missing transaction"
            )
        return "duplicate_ignored", existing_txn

    _mark_terminal_event_conflict(db, txn)
    _apply_event_to_transaction(txn, event_type, event_in)

    db.commit()
    db.refresh(txn)
    return "accepted", txn
