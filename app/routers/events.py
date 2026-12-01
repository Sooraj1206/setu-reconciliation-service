from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from .. import crud, models, schemas
from ..database import get_db

router = APIRouter(prefix="/events", tags=["events"])

VALID_EVENT_TYPES = {e.value for e in models.EventType}


@router.post(
    "",
    response_model=schemas.IngestResponse,
    status_code=202,
    responses={
        202: {
            "description": "Accepted event",
            "content": {
                "application/json": {
                    "example": {
                        "status": "accepted",
                        "event_id": "b768e3a7-9eb3-4603-b21c-a54cc95661bc",
                        "transaction_id": "2f86e94c-239c-4302-9874-75f28e3474ee",
                        "transaction_payment_status": "processed",
                        "transaction_settlement_status": "unsettled",
                    }
                }
            },
        },
        409: {
            "description": "The event ID or transaction identity conflicts with previously accepted data.",
            "content": {
                "application/json": {
                    "example": {
                        "detail": "event_id 'evt-123' was already used with a different payload"
                    }
                }
            },
        },
    },
)
def ingest_event(event: schemas.EventIn, db: Session = Depends(get_db)):
    """
    Ingest a single payment lifecycle event.

    A retry with the same recorded event data returns status="duplicate_ignored".
    Reusing an event ID with changed recorded data, or changing a transaction's
    merchant, amount, or currency, returns HTTP 409.
    """
    if event.event_type not in VALID_EVENT_TYPES:
        raise HTTPException(
            status_code=422,
            detail=f"Unsupported event_type '{event.event_type}'. Must be one of {sorted(VALID_EVENT_TYPES)}",
        )

    try:
        status, txn = crud.ingest_event(db, event)
    except crud.EventConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    return schemas.IngestResponse(
        status=status,
        event_id=event.event_id,
        transaction_id=txn.transaction_id,
        transaction_payment_status=txn.payment_status.value,
        transaction_settlement_status=txn.settlement_status.value,
    )
