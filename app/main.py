from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from .database import Base, engine
from .routers import events, reconciliation, transactions

# For this take-home, tables are created on startup via SQLAlchemy metadata
# instead of a migration tool (see README "Assumptions & Tradeoffs" for why
# Alembic was skipped).
Base.metadata.create_all(bind=engine)

app = FastAPI(
    title="Setu Payment Reconciliation Service",
    description=(
        "Ingests payment lifecycle events, maintains transaction/settlement "
        "state, and surfaces reconciliation discrepancies for ops teams."
    ),
    version="1.0.0",
)


@app.exception_handler(RequestValidationError)
async def request_validation_error_handler(
    _request: Request,
    exc: RequestValidationError,
) -> JSONResponse:
    errors = exc.errors()
    for error in errors:
        error.pop("input", None)
    return JSONResponse(status_code=422, content={"detail": jsonable_encoder(errors)})


app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(events.router)
app.include_router(transactions.router)
app.include_router(reconciliation.router)


@app.get("/health", tags=["health"])
def health():
    return {"status": "ok"}


@app.get("/", tags=["health"])
def root():
    return {
        "service": "Setu Payment Reconciliation Service",
        "docs": "/docs",
        "health": "/health",
    }
