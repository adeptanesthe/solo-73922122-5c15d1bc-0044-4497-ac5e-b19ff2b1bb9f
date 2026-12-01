"""FastAPI application exposing the matching-fund ledger."""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from . import service
from .db import connect, init_db

DB_PATH = os.environ.get("MATCHING_DB", "data/matching.sqlite3")


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class NameBody(StrictModel):
    name: str = Field(min_length=1, max_length=200)


class DonationBody(StrictModel):
    donor_id: int = Field(gt=0)
    project_id: int = Field(gt=0)
    amount: int = Field(gt=0)


class BudgetBody(StrictModel):
    amount: int = Field(ge=0)


class ClaimBody(StrictModel):
    version: int = Field(gt=0)


def _conn():
    return connect(DB_PATH)


def _handle(db_call):
    conn = _conn()
    try:
        return db_call(conn)
    finally:
        conn.close()


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db(DB_PATH)
    yield


app = FastAPI(title="DAO Matching Fund Ledger", version="1.0.0", lifespan=lifespan)


@app.exception_handler(service.DomainError)
async def domain_error_handler(request: Request, exc: service.DomainError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status, content={"error": exc.code, "detail": exc.message}
    )


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/finance")
def finance() -> dict[str, Any]:
    return _handle(service.finance_state)


@app.get("/donors")
def donors() -> list[dict[str, Any]]:
    return _handle(service.list_donors)


@app.post("/donors", status_code=201)
def add_donor(body: NameBody) -> dict[str, Any]:
    return _handle(lambda conn: service.create_donor(conn, body.name))


@app.get("/projects")
def projects() -> list[dict[str, Any]]:
    return _handle(service.list_projects)


@app.post("/projects", status_code=201)
def add_project(body: NameBody) -> dict[str, Any]:
    return _handle(lambda conn: service.create_project(conn, body.name))


@app.get("/projects/{project_id}")
def project(project_id: int) -> dict[str, Any]:
    return _handle(lambda conn: service.project_allocation(conn, project_id))


@app.post("/donations", status_code=201)
def donation(body: DonationBody) -> dict[str, Any]:
    return _handle(
        lambda conn: service.create_donation(
            conn, body.donor_id, body.project_id, body.amount
        )
    )


@app.post("/donations/{donation_id}/revoke")
def revoke(donation_id: int) -> dict[str, Any]:
    return _handle(lambda conn: service.revoke_donation(conn, donation_id))


@app.post("/budget", status_code=201)
def budget(body: BudgetBody) -> dict[str, Any]:
    return _handle(lambda conn: service.set_budget(conn, body.amount))


@app.post("/publications", status_code=201)
def publish() -> dict[str, Any]:
    return _handle(service.publish)


@app.get("/publications")
def publications() -> list[dict[str, Any]]:
    return _handle(service.list_publications)


@app.get("/publications/{version}")
def publication(version: int) -> dict[str, Any]:
    return _handle(lambda conn: service.get_publication(conn, version))


@app.get("/aggregation/stats")
def aggregation_stats() -> dict[str, Any]:
    """Incremental aggregation cache state, checkpoint and recent refresh runs."""
    return _handle(service.aggregation_stats)


@app.post("/projects/{project_id}/claim")
def claim(project_id: int, body: ClaimBody) -> JSONResponse:
    receipt, replayed = _handle(
        lambda conn: service.claim(conn, project_id, body.version)
    )
    return JSONResponse(
        status_code=200 if replayed else 201,
        content={**receipt, "replayed": replayed},
    )


@app.get("/receipts/{receipt_id}")
def receipt(receipt_id: str) -> dict[str, Any]:
    return _handle(lambda conn: service.get_receipt(conn, receipt_id))
