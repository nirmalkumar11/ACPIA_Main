"""ACPIA API server — powers two separate dashboards:

  1. public_dashboard.html    — anyone can submit a complaint with structured
                                 fields (concern type, child details, location,
                                 reporter info). They get back ONLY a reference
                                 number and a confirmation message. No risk
                                 score, evidence, suspect names, or anything
                                 else is ever sent to this client, even though
                                 the full pipeline runs server-side.

  2. investigator_dashboard.html — requires an access code (X-Investigator-Token
                                 header). Returns full case data, sorted with
                                 URGENT cases first, with filtering, search,
                                 sorting, and case status/notes management.

Run with:
    pip install fastapi "uvicorn[standard]"
    export INVESTIGATOR_TOKEN=some-long-random-string
    uvicorn api_server:app --reload --port 8000

Endpoints:
    POST  /api/complaints         public submission -> {reference_id, status, message}
    GET   /api/cases               investigator-only, full case list (auth required)
    PATCH /api/cases/{case_number} investigator-only, update status/notes (auth required)
    GET   /                        public complaint dashboard
    GET   /investigator            investigator dashboard
    GET   /api/health               liveness check
"""

import os
import uuid
from datetime import datetime

from fastapi import FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel

from pipeline import run_pipeline

app = FastAPI(title="ACPIA API")

_BASE_DIR = os.path.dirname(__file__)
_PUBLIC_DASHBOARD_PATH = os.path.join(_BASE_DIR, "public_dashboard.html")
_INVESTIGATOR_DASHBOARD_PATH = os.path.join(_BASE_DIR, "investigator_dashboard.html")

# Simple shared-secret gate for the investigator dashboard. Set this to a long
# random string in your environment (locally via `export`, on Vercel via
# Project Settings -> Environment Variables). This is a bare-minimum gate for
# a hackathon demo, NOT proper auth — before handling real cases, replace this
# with real investigator accounts/login, since a shared token can't tell one
# officer's access from another's or be revoked for a single person.
_INVESTIGATOR_TOKEN = os.environ.get("INVESTIGATOR_TOKEN", "changeme-dev-only")

VALID_STATUSES = ["New", "Under Review", "Actioned", "Closed"]


def _require_investigator(x_investigator_token: str | None) -> None:
    if not x_investigator_token or x_investigator_token != _INVESTIGATOR_TOKEN:
        raise HTTPException(status_code=401, detail="Invalid or missing investigator access code.")


@app.get("/")
async def serve_public_dashboard():
    """Public complaint-submission page."""
    return FileResponse(_PUBLIC_DASHBOARD_PATH)


@app.get("/investigator")
async def serve_investigator_dashboard():
    """Investigator-only case console (still requires the access code to load data)."""
    return FileResponse(_INVESTIGATOR_DASHBOARD_PATH)


# Restrict this to your real domain(s) before going beyond a demo.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# In-memory case store for the demo. Swap for a real database (see
# database/postgres.py in the project brief) to persist across restarts and
# across serverless invocations if deploying to Vercel.
_cases_store: list[dict] = []


class ComplaintRequest(BaseModel):
    description: str                    # the main free-text account (required)
    concern_type: str | None = None     # e.g. "Missing Child", "Abuse", "Neglect", ...
    child_name: str | None = None
    child_age: str | None = None
    location: str | None = None
    incident_date: str | None = None    # when it happened / was last seen
    anonymous: bool = False
    reporter_name: str | None = None
    reporter_contact: str | None = None


class CaseUpdateRequest(BaseModel):
    status: str | None = None
    investigator_notes: str | None = None


def _compose_complaint_text(payload: ComplaintRequest) -> str:
    """Folds the structured fields into a single narrative for the Risk
    Assessment Agent, which expects free text as its input."""
    parts = []
    if payload.concern_type:
        parts.append(f"Type of concern reported: {payload.concern_type}.")
    if payload.child_name:
        parts.append(f"Child's name: {payload.child_name}.")
    if payload.child_age:
        parts.append(f"Child's approximate age: {payload.child_age}.")
    if payload.location:
        parts.append(f"Location: {payload.location}.")
    if payload.incident_date:
        parts.append(f"Date/time last seen or observed: {payload.incident_date}.")
    parts.append(payload.description.strip())
    return " ".join(parts)


@app.post("/api/complaints")
async def submit_complaint(payload: ComplaintRequest):
    """Public endpoint. Runs the full agent pipeline, but returns almost nothing
    to the caller — just enough for them to know their report was received."""
    composed_text = _compose_complaint_text(payload)
    result = await run_pipeline(composed_text)

    reference_id = str(uuid.uuid4())[:8].upper()
    result["reference_id"] = reference_id
    result["case_number"] = len(_cases_store) + 1
    result["status"] = "New"
    result["investigator_notes"] = ""
    result["structured_fields"] = {
        "concern_type": payload.concern_type,
        "child_name": payload.child_name,
        "child_age": payload.child_age,
        "location_reported": payload.location,
        "incident_date": payload.incident_date,
    }
    result["reporter_info"] = {
        "anonymous": payload.anonymous,
        "reporter_name": None if payload.anonymous else payload.reporter_name,
        "reporter_contact": None if payload.anonymous else payload.reporter_contact,
    }
    _cases_store.append(result)

    return {
        "reference_id": reference_id,
        "status": "received",
        "message": (
            "Your report has been received and is being reviewed. "
            "Keep this reference number for your records."
        ),
    }


@app.get("/api/cases")
async def list_cases(x_investigator_token: str | None = Header(default=None)):
    """Investigator-only endpoint. Returns full case detail, URGENT cases first,
    newest-first within each priority group. Filtering/search/sort happens
    client-side in the dashboard since case volume is small for this MVP."""
    _require_investigator(x_investigator_token)

    urgent = sorted(
        [c for c in _cases_store if c.get("priority") == "URGENT"],
        key=lambda c: c.get("timestamp", ""), reverse=True,
    )
    standard = sorted(
        [c for c in _cases_store if c.get("priority") != "URGENT"],
        key=lambda c: c.get("timestamp", ""), reverse=True,
    )
    return urgent + standard


@app.patch("/api/cases/{case_number}")
async def update_case(
    case_number: int,
    payload: CaseUpdateRequest,
    x_investigator_token: str | None = Header(default=None),
):
    """Investigator-only endpoint to update a case's status and/or notes."""
    _require_investigator(x_investigator_token)

    if payload.status is not None and payload.status not in VALID_STATUSES:
        raise HTTPException(status_code=400, detail=f"status must be one of {VALID_STATUSES}")

    for case in _cases_store:
        if case.get("case_number") == case_number:
            if payload.status is not None:
                case["status"] = payload.status
            if payload.investigator_notes is not None:
                case["investigator_notes"] = payload.investigator_notes
            case["last_updated"] = datetime.utcnow().isoformat() + "Z"
            return case

    raise HTTPException(status_code=404, detail="Case not found")


@app.get("/api/health")
async def health():
    return {"status": "ok"}