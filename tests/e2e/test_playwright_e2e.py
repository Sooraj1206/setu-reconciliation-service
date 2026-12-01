import json
from datetime import datetime, timezone
from uuid import uuid4

from playwright.sync_api import Page, expect


def make_event(
    *,
    event_id: str | None = None,
    transaction_id: str | None = None,
    merchant_id: str | None = None,
    event_type: str = "payment_initiated",
    timestamp: str | None = None,
    amount: float = 1250.0,
) -> dict:
    return {
        "event_id": event_id or str(uuid4()),
        "event_type": event_type,
        "transaction_id": transaction_id or str(uuid4()),
        "merchant_id": merchant_id or f"playwright_{uuid4()}",
        "merchant_name": "Playwright Test Merchant",
        "amount": amount,
        "currency": "INR",
        "timestamp": timestamp or datetime.now(timezone.utc).isoformat(),
    }


def test_swagger_ui_shows_primary_operations(page: Page, base_url: str):
    response = page.goto(f"{base_url}/docs")

    assert response is not None and response.status == 200
    expect(page.locator(".opblock-post").filter(has_text="/events")).to_be_visible()
    expect(page.locator(".opblock-get").filter(has_text="/reconciliation/summary")).to_be_visible()
    expect(page.locator(".opblock-get").filter(has_text="/reconciliation/discrepancies")).to_be_visible()


def test_swagger_try_it_out_submits_event(page: Page, base_url: str):
    page.goto(f"{base_url}/docs")
    operation = page.locator(".opblock-post").filter(has_text="/events")
    operation.locator(".opblock-summary").click()
    operation.get_by_role("button", name="Try it out").click()
    operation.locator("textarea.body-param__text").fill(json.dumps(make_event()))
    operation.get_by_role("button", name="Execute").click()

    live_response = operation.locator(".live-responses-table")
    expect(live_response.locator("td.response-col_status").last).to_have_text("202")
    expect(live_response.locator("td.response-col_description").last).to_contain_text("accepted")


def test_event_ingestion_appears_in_summary_and_discrepancies(page: Page, base_url: str):
    transaction_id = str(uuid4())
    merchant_id = f"playwright_{uuid4()}"
    event_timestamp = datetime.now(timezone.utc).isoformat()

    initiated = page.request.post(
        f"{base_url}/events",
        data=make_event(
            transaction_id=transaction_id,
            merchant_id=merchant_id,
            timestamp=event_timestamp,
        ),
    )
    assert initiated.status == 202
    assert initiated.json()["status"] == "accepted"

    processed = page.request.post(
        f"{base_url}/events",
        data=make_event(
            transaction_id=transaction_id,
            merchant_id=merchant_id,
            event_type="payment_processed",
            timestamp=event_timestamp,
        ),
    )
    assert processed.status == 202
    assert processed.json()["transaction_payment_status"] == "processed"

    summary = page.request.get(
        f"{base_url}/reconciliation/summary",
        params={"group_by": "merchant", "merchant_id": merchant_id},
    )
    assert summary.status == 200
    merchant_summary = summary.json()["results"][0]
    assert merchant_summary["transaction_count"] == 1
    assert merchant_summary["total_amount"] == 1250.0

    discrepancies = page.request.get(
        f"{base_url}/reconciliation/discrepancies",
        params={
            "type": "unsettled_processed",
            "stale_hours": 0,
            "merchant_id": merchant_id,
        },
    )
    assert discrepancies.status == 200
    assert discrepancies.json()["total"] == 1
    assert discrepancies.json()["items"][0]["transaction_id"] == transaction_id


def test_event_id_reuse_with_changed_data_returns_conflict(page: Page, base_url: str):
    event_id = str(uuid4())
    original = make_event(event_id=event_id)
    conflicting = {**original, "transaction_id": str(uuid4())}

    first = page.request.post(f"{base_url}/events", data=original)
    retry = page.request.post(f"{base_url}/events", data=conflicting)

    assert first.status == 202
    assert retry.status == 409
    assert "different recorded event data" in retry.json()["detail"]