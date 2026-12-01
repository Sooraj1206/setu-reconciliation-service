"""
Automated tests for the reconciliation service.

Run with:  pytest -v

Each test spins up a fresh in-memory-equivalent SQLite DB file so tests
don't interfere with each other or with any local dev DB.
"""
from concurrent.futures import ThreadPoolExecutor
import os
import uuid
from datetime import datetime, timedelta, timezone

os.environ["DATABASE_URL"] = "sqlite:///./test_reconciliation.db"

import pytest
from fastapi.testclient import TestClient

from app.database import Base, engine
from app.main import app

client = TestClient(app)


@pytest.fixture(autouse=True)
def fresh_db():
    """Recreate all tables before every test for isolation."""
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    yield
    Base.metadata.drop_all(bind=engine)


def make_event(**overrides):
    base = {
        "event_id": str(uuid.uuid4()),
        "event_type": "payment_initiated",
        "transaction_id": str(uuid.uuid4()),
        "merchant_id": "merchant_1",
        "merchant_name": "TestCo",
        "amount": 1000.0,
        "currency": "INR",
        "timestamp": "2026-01-01T00:00:00Z",
    }
    base.update(overrides)
    return base


def test_health():
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}


def test_ingest_creates_transaction():
    event = make_event()
    r = client.post("/events", json=event)
    assert r.status_code == 202
    body = r.json()
    assert body["status"] == "accepted"
    assert body["transaction_payment_status"] == "initiated"

    detail = client.get(f"/transactions/{event['transaction_id']}")
    assert detail.status_code == 200
    assert detail.json()["payment_status"] == "initiated"
    assert len(detail.json()["events"]) == 1


def test_duplicate_event_is_idempotent():
    event = make_event(event_id="dupe-1")
    r1 = client.post("/events", json=event)
    r2 = client.post("/events", json=event)  # exact resubmission
    assert r1.json()["status"] == "accepted"
    assert r2.json()["status"] == "duplicate_ignored"

    detail = client.get(f"/transactions/{event['transaction_id']}")
    # only ONE event should be recorded, not two
    assert len(detail.json()["events"]) == 1


def test_concurrent_exact_retries_are_accepted_once():
    event = make_event(event_id="concurrent-retry")
    with ThreadPoolExecutor(max_workers=2) as executor:
        responses = list(executor.map(lambda _: client.post("/events", json=event), range(2)))

    assert [response.status_code for response in responses] == [202, 202]
    assert {response.json()["status"] for response in responses} == {
        "accepted",
        "duplicate_ignored",
    }
    detail = client.get(f"/transactions/{event['transaction_id']}").json()
    assert len(detail["events"]) == 1


def test_concurrent_terminal_events_preserve_conflict_flag():
    transaction_id = str(uuid.uuid4())
    initial = make_event(transaction_id=transaction_id)
    assert client.post("/events", json=initial).status_code == 202

    terminal_events = [
        make_event(
            transaction_id=transaction_id,
            event_type=event_type,
            timestamp=timestamp,
        )
        for event_type, timestamp in [
            ("payment_processed", "2026-01-01T00:01:00Z"),
            ("payment_failed", "2026-01-01T00:02:00Z"),
        ]
    ]
    with ThreadPoolExecutor(max_workers=2) as executor:
        responses = list(executor.map(lambda event: client.post("/events", json=event), terminal_events))

    assert [response.status_code for response in responses] == [202, 202]
    detail = client.get(f"/transactions/{transaction_id}").json()
    assert len(detail["events"]) == 3
    response = client.get("/reconciliation/discrepancies?type=conflicting_events")
    assert response.json()["total"] == 1


def test_equivalent_timestamp_offsets_are_same_event_retry():
    original = make_event(event_id="timezone-retry")
    retry = {**original, "timestamp": "2026-01-01T05:30:00+05:30"}

    assert client.post("/events", json=original).status_code == 202
    response = client.post("/events", json=retry)

    assert response.status_code == 202
    assert response.json()["status"] == "duplicate_ignored"
    detail = client.get(f"/transactions/{original['transaction_id']}").json()
    assert len(detail["events"]) == 1


def test_duplicate_event_does_not_change_merchant_display_name():
    original = make_event(event_id="merchant-name-retry", merchant_name="Original Name")
    retry = {**original, "merchant_name": "Changed Name"}

    assert client.post("/events", json=original).status_code == 202
    response = client.post("/events", json=retry)

    assert response.status_code == 202
    assert response.json()["status"] == "duplicate_ignored"
    detail = client.get(f"/transactions/{original['transaction_id']}").json()
    assert detail["merchant_name"] == "Original Name"


def test_reused_event_id_for_different_transaction_is_conflict():
    original = make_event(event_id="reused-id")
    conflicting = make_event(event_id="reused-id")

    assert client.post("/events", json=original).status_code == 202
    response = client.post("/events", json=conflicting)

    assert response.status_code == 409
    assert client.get(f"/transactions/{original['transaction_id']}").status_code == 200
    assert client.get(f"/transactions/{conflicting['transaction_id']}").status_code == 404


@pytest.mark.parametrize(
    ("field", "replacement"),
    [
        ("event_type", "payment_processed"),
        ("merchant_id", "merchant_other"),
        ("amount", 2000.0),
        ("currency", "USD"),
        ("timestamp", "2026-01-01T00:01:00Z"),
    ],
)
def test_reused_event_id_with_changed_payload_is_conflict(field, replacement):
    original = make_event(event_id="changed-payload")
    conflicting = {**original, field: replacement}

    assert client.post("/events", json=original).status_code == 202
    response = client.post("/events", json=conflicting)

    assert response.status_code == 409
    detail = client.get(f"/transactions/{original['transaction_id']}").json()
    assert len(detail["events"]) == 1
    assert detail["payment_status"] == "initiated"


@pytest.mark.parametrize(
    ("field", "replacement"),
    [("merchant_id", "merchant_other"), ("amount", 2000.0), ("currency", "USD")],
)
def test_transaction_identity_cannot_change_across_events(field, replacement):
    transaction_id = str(uuid.uuid4())
    original = make_event(transaction_id=transaction_id)
    conflicting = make_event(
        transaction_id=transaction_id,
        event_type="payment_processed",
        **{field: replacement},
    )

    assert client.post("/events", json=original).status_code == 202
    response = client.post("/events", json=conflicting)

    assert response.status_code == 409
    detail = client.get(f"/transactions/{transaction_id}").json()
    assert detail["merchant_id"] == original["merchant_id"]
    assert detail["amount"] == original["amount"]
    assert detail["currency"] == original["currency"]
    assert len(detail["events"]) == 1


def test_distinct_event_ids_for_same_transaction_are_accepted():
    transaction_id = str(uuid.uuid4())
    initiated = make_event(transaction_id=transaction_id)
    processed = make_event(
        transaction_id=transaction_id,
        event_type="payment_processed",
        timestamp="2026-01-01T00:01:00Z",
    )

    assert client.post("/events", json=initiated).status_code == 202
    response = client.post("/events", json=processed)

    assert response.status_code == 202
    detail = client.get(f"/transactions/{transaction_id}").json()
    assert detail["payment_status"] == "processed"
    assert len(detail["events"]) == 2


def test_same_event_data_with_different_event_ids_is_distinct():
    first = make_event(event_id="event-a")
    second = {**first, "event_id": "event-b"}

    assert client.post("/events", json=first).status_code == 202
    response = client.post("/events", json=second)

    assert response.status_code == 202
    assert response.json()["status"] == "accepted"
    detail = client.get(f"/transactions/{first['transaction_id']}").json()
    assert len(detail["events"]) == 2


def test_whitespace_padded_identifiers_are_normalized_for_retries():
    padded = make_event(
        event_id=" event-trim ",
        transaction_id=" txn-trim ",
        merchant_id=" merchant-trim ",
        currency=" INR ",
    )
    normalized = {key: value.strip() if isinstance(value, str) else value for key, value in padded.items()}

    first = client.post("/events", json=padded)
    retry = client.post("/events", json=normalized)

    assert first.status_code == 202
    assert first.json()["event_id"] == "event-trim"
    assert retry.status_code == 202
    assert retry.json()["status"] == "duplicate_ignored"
    detail = client.get("/transactions/txn-trim").json()
    assert detail["merchant_id"] == "merchant-trim"
    assert len(detail["events"]) == 1


@pytest.mark.parametrize("field", ["event_id", "transaction_id", "merchant_id", "currency"])
def test_blank_event_identifiers_and_currency_are_rejected(field):
    response = client.post("/events", json=make_event(**{field: "  "}))

    assert response.status_code == 422


def test_blank_merchant_name_falls_back_to_merchant_id():
    event = make_event(merchant_name="   ")

    response = client.post("/events", json=event)
    detail = client.get(f"/transactions/{event['transaction_id']}").json()

    assert response.status_code == 202
    assert detail["merchant_name"] == event["merchant_id"]


@pytest.mark.parametrize("amount", [-1, float("nan"), float("inf"), float("-inf")])
def test_negative_or_non_finite_amounts_are_rejected(amount):
    response = client.post("/events", json=make_event(amount=amount))

    assert response.status_code == 422


def test_duplicate_does_not_corrupt_state():
    txn_id = str(uuid.uuid4())
    e1 = make_event(transaction_id=txn_id, event_type="payment_initiated", timestamp="2026-01-01T00:00:00Z")
    e2 = make_event(transaction_id=txn_id, event_type="payment_processed", timestamp="2026-01-01T00:01:00Z")
    client.post("/events", json=e1)
    client.post("/events", json=e2)

    # Resubmit e1 (the stale/earlier event) again as a duplicate.
    r = client.post("/events", json=e1)
    assert r.json()["status"] == "duplicate_ignored"

    # Transaction should still show "processed", not regress to "initiated".
    detail = client.get(f"/transactions/{txn_id}")
    assert detail.json()["payment_status"] == "processed"


def test_full_lifecycle_settles_correctly():
    txn_id = str(uuid.uuid4())
    for etype, ts in [
        ("payment_initiated", "2026-01-01T00:00:00Z"),
        ("payment_processed", "2026-01-01T00:01:00Z"),
        ("settled", "2026-01-01T05:00:00Z"),
    ]:
        client.post("/events", json=make_event(transaction_id=txn_id, event_type=etype, timestamp=ts))

    detail = client.get(f"/transactions/{txn_id}").json()
    assert detail["payment_status"] == "processed"
    assert detail["settlement_status"] == "settled"
    assert len(detail["events"]) == 3


def test_unknown_event_type_rejected():
    event = make_event(event_type="something_bogus")
    r = client.post("/events", json=event)
    assert r.status_code == 422


def test_nonexistent_transaction_404():
    r = client.get("/transactions/does-not-exist")
    assert r.status_code == 404


def test_list_transactions_filters_by_merchant():
    client.post("/events", json=make_event(merchant_id="merchant_a"))
    client.post("/events", json=make_event(merchant_id="merchant_b"))

    r = client.get("/transactions?merchant_id=merchant_a")
    body = r.json()
    assert body["total"] == 1
    assert body["items"][0]["merchant_id"] == "merchant_a"


def test_list_transactions_pagination():
    for _ in range(5):
        client.post("/events", json=make_event())

    r = client.get("/transactions?page=1&page_size=2")
    body = r.json()
    assert body["total"] == 5
    assert len(body["items"]) == 2
    assert body["page"] == 1


def test_discrepancy_settled_despite_failed():
    txn_id = str(uuid.uuid4())
    client.post("/events", json=make_event(transaction_id=txn_id, event_type="payment_failed", timestamp="2026-01-01T00:00:00Z"))
    client.post("/events", json=make_event(transaction_id=txn_id, event_type="settled", timestamp="2026-01-01T01:00:00Z"))

    r = client.get("/reconciliation/discrepancies?type=settled_failed")
    body = r.json()
    assert body["total"] == 1
    assert body["items"][0]["transaction_id"] == txn_id
    assert "settled_despite_failed_payment" in body["items"][0]["reasons"]


def test_discrepancy_conflicting_terminal_events():
    txn_id = str(uuid.uuid4())
    client.post("/events", json=make_event(transaction_id=txn_id, event_type="payment_processed", timestamp="2026-01-01T00:00:00Z"))
    client.post("/events", json=make_event(transaction_id=txn_id, event_type="payment_failed", timestamp="2026-01-01T00:01:00Z"))

    r = client.get("/reconciliation/discrepancies?type=conflicting_events")
    body = r.json()
    assert body["total"] == 1
    assert "conflicting_terminal_events" in body["items"][0]["reasons"]


def test_discrepancy_conflict_detected_when_older_terminal_event_arrives_late():
    txn_id = str(uuid.uuid4())
    newer_processed = make_event(
        transaction_id=txn_id,
        event_type="payment_processed",
        timestamp="2026-01-01T00:02:00Z",
    )
    older_failed = make_event(
        transaction_id=txn_id,
        event_type="payment_failed",
        timestamp="2026-01-01T00:01:00Z",
    )

    assert client.post("/events", json=newer_processed).status_code == 202
    assert client.post("/events", json=older_failed).status_code == 202

    detail = client.get(f"/transactions/{txn_id}").json()
    assert detail["payment_status"] == "processed"
    assert len(detail["events"]) == 2
    response = client.get("/reconciliation/discrepancies?type=conflicting_events")
    assert response.json()["total"] == 1
    assert "conflicting_terminal_events" in response.json()["items"][0]["reasons"]


def test_discrepancy_unsettled_processed_respects_stale_hours():
    txn_id = str(uuid.uuid4())
    recent_timestamp = (datetime.now(timezone.utc) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")

    # processed "now" (recent) - should NOT show as stale with default 24h window
    client.post(
        "/events",
        json=make_event(transaction_id=txn_id, event_type="payment_processed", timestamp=recent_timestamp),
    )
    r = client.get("/reconciliation/discrepancies?type=unsettled_processed")
    assert r.json()["total"] == 0

    # with stale_hours=0, everything unsettled+processed counts immediately
    r2 = client.get("/reconciliation/discrepancies?type=unsettled_processed&stale_hours=0")
    assert r2.json()["total"] == 1


def test_reconciliation_summary_by_merchant():
    client.post("/events", json=make_event(merchant_id="merchant_x", amount=500))
    client.post("/events", json=make_event(merchant_id="merchant_x", amount=1500))

    r = client.get("/reconciliation/summary?group_by=merchant")
    results = {row["merchant_id"]: row for row in r.json()["results"]}
    assert results["merchant_x"]["transaction_count"] == 2
    assert results["merchant_x"]["total_amount"] == 2000
