"""Tailoring jobs: the table, the event that starts one, and its status endpoint."""

import uuid
from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from pydantic import AwareDatetime, BaseModel, ConfigDict
from sqlalchemy import DateTime, Float, Integer, String, Text, Uuid, text
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column

from app import idempotency, models, observability
from app.auth import CurrentUser
from app.database import get_db, get_owned
from app.streaming import broker

router = APIRouter(prefix="/api", tags=["tailoring"])


class StreamingBase(DeclarativeBase):
    """Its own metadata, not app.database.Base: Alembic runs on every deploy, so
    a migration would add these tables to the live database with the flag off."""


class TailoringJob(StreamingBase):
    __tablename__ = "tailoring_jobs"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False)  # queued, succeeded, failed
    tailored_resume_id: Mapped[int | None] = mapped_column(Integer)
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class WindowStats(StreamingBase):
    """Written by the Flink job (streaming/window_stats.py). user_id is "all"
    for the row that covers every user."""

    __tablename__ = "tailoring_window_stats"

    window_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    tailorings: Mapped[int] = mapped_column(Integer, nullable=False)
    p95_latency_s: Mapped[float] = mapped_column(Float, nullable=False)
    avg_ats_score: Mapped[float] = mapped_column(Float, nullable=False)


def create_tables(engine) -> None:
    """Run at startup when the flag is on. Same access rules as the other
    tables; the stats are for the operator, so API roles get nothing there."""
    StreamingBase.metadata.create_all(engine)
    if engine.dialect.name != "postgresql":
        return
    with engine.begin() as conn:
        for table in StreamingBase.metadata.tables:
            conn.execute(text(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY"))
            conn.execute(text(f"REVOKE ALL ON {table} FROM authenticated"))
            conn.execute(text(
                "DO $$ BEGIN IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'anon') "
                f"THEN REVOKE ALL ON {table} FROM anon; END IF; END $$"
            ))
        conn.execute(text("GRANT SELECT, INSERT, UPDATE, DELETE ON tailoring_jobs TO authenticated"))
        conn.execute(text("DROP POLICY IF EXISTS own_rows ON tailoring_jobs"))
        conn.execute(text(
            "CREATE POLICY own_rows ON tailoring_jobs FOR ALL TO authenticated "
            "USING (user_id = auth.uid()) WITH CHECK (user_id = auth.uid())"
        ))


class TailoringRequested(BaseModel):
    """IDs only: no resume or job description text goes through Kafka."""

    event: Literal["tailoring_requested"] = "tailoring_requested"
    job_id: uuid.UUID
    user_id: uuid.UUID
    application_id: int
    resume_id: int
    idempotency_key: str
    request_id: str | None
    requested_at: AwareDatetime


class TailoringCompleted(BaseModel):
    event: Literal["tailoring_completed"] = "tailoring_completed"
    job_id: uuid.UUID
    user_id: uuid.UUID
    latency_s: float  # from the request to the saved resume
    ats_score: int
    completed_at: AwareDatetime


class JobOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    status: Literal["queued", "succeeded", "failed"]
    tailored_resume_id: int | None
    error: str | None
    created_at: datetime
    finished_at: datetime | None


def enqueue(
    db: Session, user, key_row: models.IdempotencyKey, application_id: int, resume_id: int
) -> JSONResponse:
    """Save the job and its 202 in one commit, then publish the event.

    A crash between the two leaves the job queued with no event.
    ponytail: a transactional outbox fixes that; add one if this ever goes live.
    """
    job = TailoringJob(id=uuid.uuid4(), user_id=user, status="queued", created_at=models.utcnow())
    event = TailoringRequested(
        job_id=job.id, user_id=user, application_id=application_id, resume_id=resume_id,
        idempotency_key=key_row.key, request_id=observability.REQUEST_ID.get(),
        requested_at=job.created_at,
    )
    body = {"job_id": str(job.id), "status": "queued"}
    db.add(job)
    idempotency.save(key_row, 202, body)
    db.commit()
    try:
        broker.publish(broker.REQUESTED, str(event.job_id), event.model_dump_json().encode())
    except broker.PublishError as exc:
        # Nothing will ever run this job, so free the key for a retry.
        db.delete(job)
        db.delete(key_row)
        db.commit()
        raise HTTPException(503, "Tailoring is unavailable right now. Try again shortly.") from exc
    return JSONResponse(body, status_code=202)


@router.get("/tailoring-jobs/{job_id}", response_model=JobOut)
def get_job(job_id: uuid.UUID, user: CurrentUser, db: Session = Depends(get_db)):
    return get_owned(db, TailoringJob, job_id, user, "Tailoring job")
