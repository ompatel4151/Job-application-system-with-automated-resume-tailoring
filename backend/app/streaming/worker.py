"""Runs queued tailorings: one event at a time, offset committed after the work.

Kafka can deliver an event more than once (a crash before the offset commit, a
rebalance, a replay), so the event's idempotency-key row is the lock: copies
wait on it, then see that the job is finished and skip it, with no LLM call.

Usage (from backend/): STREAMING_TAILORING=true python -m app.streaming.worker
"""

import json
import logging
import signal
import threading

from pydantic import ValidationError
from sqlalchemy.exc import InterfaceError, OperationalError

from app import idempotency, models, observability
from app.config import settings
from app.database import SessionLocal
from app.routers.tailoring import write_tailored
from app.schemas import MatchAnalysis, ResumeContent, TailoredResumeOut
from app.services import ats
from app.streaming import broker
from app.streaming.jobs import TailoringCompleted, TailoringJob, TailoringRequested

logger = logging.getLogger("app.streaming.worker")

GROUP = "tailoring-worker"


def dead_letter(raw: bytes, reason: str) -> None:
    broker.publish(broker.DEAD_LETTER, None, json.dumps(
        {"reason": reason, "event": raw.decode(errors="replace")}
    ).encode())


def handle(raw: bytes, sessions=SessionLocal) -> str:
    """Process one event and say what happened: succeeded, failed, duplicate or
    invalid. Raises only when the database or broker is down, so the caller
    leaves the offset alone and the event is read again."""
    try:
        event = TailoringRequested.model_validate_json(raw)
    except ValidationError as exc:
        dead_letter(raw, "invalid event: " + "; ".join(
            f"{'.'.join(map(str, e['loc'])) or 'body'}: {e['msg']}" for e in exc.errors()
        ))
        return "invalid"

    observability.REQUEST_ID.set(event.request_id)
    # As the event's user, so row-level security applies here too.
    with sessions(info={"user_id": event.user_id}) as db:
        key = db.get(
            models.IdempotencyKey, (event.user_id, event.idempotency_key), with_for_update=True
        )
        job = db.get(TailoringJob, event.job_id)
        if job is None:
            dead_letter(raw, "unknown job")
            return "invalid"
        if job.status != "queued":
            return "duplicate"
        try:
            # A savepoint: undoing the work must not release the key's lock.
            with db.begin_nested():
                application = db.get(models.Application, event.application_id)
                resume = db.get(models.Resume, event.resume_id)
                if application is None or resume is None or not application.job_description:
                    raise RuntimeError("The application or resume changed before the job ran.")
                tailored = write_tailored(db, event.user_id, application, resume)
        except (OperationalError, InterfaceError):
            raise
        except Exception as exc:
            logger.exception("Tailoring job %s failed", event.job_id)
            dead_letter(raw, f"{type(exc).__name__}: {exc}")
            job.status = "failed"
            # Like the API: LLM errors carry a message safe to show, others don't.
            job.error = str(exc) if isinstance(exc, RuntimeError) else "Internal error"
            job.finished_at = models.utcnow()
            if key is not None:
                db.delete(key)  # only successes are stored, so the user can retry
            db.commit()
            return "failed"

        out = TailoredResumeOut.model_validate(tailored)
        # The stored 202 becomes the finished 201, so a late retry gets the resume.
        idempotency.save(key, 201, out.model_dump(mode="json"))
        job.status, job.tailored_resume_id, job.finished_at = "succeeded", out.id, models.utcnow()
        latency = (job.finished_at - event.requested_at).total_seconds()
        finished_at, job_description = job.finished_at, application.job_description
        db.commit()

    try:
        report_completed(event, out, job_description, latency, finished_at)
    except Exception:  # the resume is saved; only the stats miss this one
        logger.exception("Couldn't publish the completed event for job %s", event.job_id)
    return "succeeded"


def report_completed(event, out, job_description, latency, finished_at) -> None:
    keywords = ats.job_keywords(MatchAnalysis.model_validate(out.match_analysis), job_description)
    completed = TailoringCompleted(
        job_id=event.job_id, user_id=event.user_id, latency_s=latency, completed_at=finished_at,
        ats_score=ats.ats_check(ResumeContent.model_validate(out.content), keywords).score,
    )
    broker.publish(broker.COMPLETED, str(event.user_id), completed.model_dump_json().encode())


def run(stop: threading.Event, sessions=SessionLocal, group: str = GROUP) -> None:
    """Consume until `stop` is set, finishing the event in hand first."""
    from confluent_kafka import Consumer, KafkaException

    consumer = Consumer({
        "bootstrap.servers": settings.kafka_bootstrap,
        "group.id": group,
        "enable.auto.commit": False,
        "auto.offset.reset": "earliest",
        # Longer than any LLM call, or Kafka would think this worker died and
        # give its events to another one.
        "max.poll.interval.ms": 1_800_000,
    })
    consumer.subscribe([broker.REQUESTED])
    logger.info("worker started")
    try:
        while not stop.is_set():
            message = consumer.poll(0.5)
            if message is None:
                continue
            if message.error():
                logger.warning("consumer: %s", message.error())
                continue
            outcome = handle(message.value() or b"", sessions)
            logger.info("event %s/%s: %s", message.partition(), message.offset(), outcome)
            try:
                consumer.commit(message=message, asynchronous=False)
            except KafkaException:
                # The partition moved to another worker, which will read this
                # event again and skip it.
                logger.warning("offset not committed", exc_info=True)
    finally:
        consumer.close()


def main(group: str = GROUP) -> None:
    observability.configure_logging()
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    broker.ensure_topics()
    run(stop, group=group)


if __name__ == "__main__":
    main()
