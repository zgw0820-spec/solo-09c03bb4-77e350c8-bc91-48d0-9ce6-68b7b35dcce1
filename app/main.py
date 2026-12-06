"""FastAPI surface for the waveform-rescue service."""

from __future__ import annotations

import os
from typing import List, Optional

from fastapi import Body, FastAPI, HTTPException, Query, Response
from pydantic import BaseModel, Field

from .volume import (
    DEFAULT_MAX_REDO_SLOTS,
    DEFAULT_VOLUME_DIR,
    VOLUME_DIR_ENV,
    JobNotFound,
    QuotaExceeded,
    VolumeError,
    VolumeStore,
)

app = FastAPI(
    title="Waveform Rescue API",
    version="1.0.0",
    description=(
        "Preserve the retired disk's post-disconnect records on a quota-limited "
        "volume, verify them by read-back, and issue a retirement permit."
    ),
)


def volume_root() -> str:
    return os.environ.get(VOLUME_DIR_ENV, DEFAULT_VOLUME_DIR)


def store() -> VolumeStore:
    # Stateless construction; all state lives on the volume.
    return VolumeStore(volume_root())


class CreateJobRequest(BaseModel):
    job_id: str = Field(min_length=1, max_length=128)
    snapshot_path: str
    retired_path: str
    kept_path: str
    quota_bytes: int = Field(ge=0)


class JobSummary(BaseModel):
    job_id: str
    quota_bytes: int
    slots: List[int]
    stored_slots: List[int]
    pending_slots: List[int]
    quota_used: int
    quota_remaining: int
    complete: bool
    permit: Optional[dict] = None


class PreserveRequest(BaseModel):
    max_redo_slots: Optional[int] = Field(
        default=None,
        ge=1,
        description="N, positive integer; defaults to 32.",
    )


class PreserveResponse(BaseModel):
    job_id: str
    stored_now: List[int]
    errors: List[dict]
    stored_total: List[int]
    pending_slots: List[int]
    quota_used: int
    quota_remaining: int
    complete: bool
    max_redo_slots: int
    manifest_writes: int


@app.get("/health")
def health() -> dict:
    return {"status": "ok", "volume": volume_root()}


@app.post("/jobs", response_model=JobSummary, status_code=201)
def create_job(request: CreateJobRequest) -> JobSummary:
    try:
        volume = store()
        volume.create_job(
            request.job_id,
            request.snapshot_path,
            request.retired_path,
            request.kept_path,
            request.quota_bytes,
        )
    except VolumeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return _summary(request.job_id, missing_status=409)


@app.get("/jobs/{job_id}", response_model=JobSummary)
def get_job(job_id: str) -> JobSummary:
    return _summary(job_id, missing_status=404)


@app.post("/jobs/{job_id}/preserve", response_model=PreserveResponse)
def preserve(
    job_id: str,
    max_redo_slots: int = Query(
        DEFAULT_MAX_REDO_SLOTS,
        ge=1,
        description=(
            "N: at most this many newly committed slots may need to be redone "
            "after a service interruption.  The manifest is rewritten at most "
            "ceil(M/N) times for M freshly committed slots."
        ),
    ),
    body: Optional[PreserveRequest] = Body(default=None),
) -> PreserveResponse:
    # A JSON body, when present, overrides the query parameter; both are
    # optional so ``POST .../preserve`` with no arguments uses the default.
    if body is not None and body.max_redo_slots is not None:
        max_redo_slots = body.max_redo_slots
    try:
        result = store().store_all(job_id, max_redo_slots=max_redo_slots)
    except JobNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except VolumeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return PreserveResponse(job_id=job_id, **result)


@app.post("/jobs/{job_id}/slots/{index}/preserve")
def preserve_one(job_id: str, index: int) -> dict:
    try:
        record = store().store_slot(job_id, index)
        volume = store()
        progress = volume.progress(job_id)
        return {
            "job_id": job_id,
            "index": record.index,
            "sha256": record.sha256,
            "size": record.size,
            "stored_total": progress["stored_slots"],
            "pending_slots": progress["pending_slots"],
            "quota_used": progress["quota_used"],
            "quota_remaining": progress["quota_remaining"],
            "complete": progress["complete"],
        }
    except JobNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except QuotaExceeded as exc:
        try:
            stored_total = store().stored_slots(job_id)
        except JobNotFound:  # pragma: no cover - already checked above
            stored_total = []
        raise HTTPException(
            status_code=409,
            detail={
                "error": "quota_exceeded",
                "needed": exc.needed,
                "remaining": exc.remaining,
                "stored_total": stored_total,
            },
        ) from exc
    except VolumeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/jobs/{job_id}/verify")
def verify(job_id: str) -> dict:
    try:
        checks = store().verify_all(job_id)
    except JobNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {
        "job_id": job_id,
        "verified": all(c["verified"] for c in checks),
        "checks": checks,
    }


@app.post("/jobs/{job_id}/permit")
def permit(job_id: str) -> dict:
    try:
        return store().issue_permit(job_id)
    except JobNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except VolumeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.get("/jobs/{job_id}/slots/{index}")
def fetch_slot(job_id: str, index: int) -> Response:
    try:
        data = store().read_stored_slot(job_id, index)
    except JobNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except VolumeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return Response(
        content=data,
        media_type="application/octet-stream",
        headers={"X-Slot-Index": str(index), "X-Slot-Bytes": str(len(data))},
    )


@app.post("/jobs/{job_id}/move-sources")
def move_sources(job_id: str) -> dict:
    try:
        moved = store().move_sources(job_id)
    except JobNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"job_id": job_id, "moved": moved}


def _summary(job_id: str, missing_status: int = 404) -> JobSummary:
    try:
        volume = store()
        job = volume.get_job(job_id)
        progress = volume.progress(job_id)
    except JobNotFound as exc:
        raise HTTPException(status_code=missing_status, detail=str(exc)) from exc
    return JobSummary(
        job_id=job_id,
        quota_bytes=job.quota_bytes,
        slots=[r.index for r in job.slots],
        stored_slots=progress["stored_slots"],
        pending_slots=progress["pending_slots"],
        quota_used=progress["quota_used"],
        quota_remaining=progress["quota_remaining"],
        complete=progress["complete"],
        permit=volume.get_permit(job_id),
    )
