"""Event-driven tailoring with a fake broker: no Kafka and no Kafka client
needed. The real broker is in test_streaming_kafka.py."""

import json
import subprocess
import sys

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

from app import models
from app.config import settings
from app.main import app
from app.services import tailoring
from app.streaming import broker, jobs, worker
from tests.tokens import USER_A, USER_B, auth_header


@pytest.fixture
def published(client, db, monkeypatch):
    """Turn the flag on for this test. Returns what gets published, in order."""
    sent = []
    monkeypatch.setattr(settings, "streaming_tailoring", True)
    monkeypatch.setattr(broker, "publish", lambda topic, key, value: sent.append((topic, key, json.loads(value))))
    engine = db.get_bind()
    jobs.StreamingBase.metadata.create_all(engine)
    routes = list(app.router.routes)
    app.include_router(jobs.router)
    yield sent
    app.router.routes[:] = routes
    jobs.StreamingBase.metadata.drop_all(engine)


@pytest.fixture
def tailor(client, make_application, make_resume, fake_tailoring):
    make_resume()
    application = make_application()

    def _post(**headers):
        return client.post(f"/api/applications/{application['id']}/tailor", json={}, headers=headers)

    _post.application = application
    return _post


def _count(db, model):
    db.rollback()  # end the last read, so this one sees new commits
    return db.scalar(select(func.count()).select_from(model))


# ---------- the API ----------


def test_tailor_queues_a_job_and_publishes_ids_only(published, tailor, client, db):
    request_id = "0b8f6f0e-6f0e-4b8f-8f6f-0e6f0e4b8f8f"
    resp = tailor(**{"Idempotency-Key": "k1", "X-Request-ID": request_id})

    assert resp.status_code == 202
    job_id = resp.json()["job_id"]
    [(topic, key, event)] = published
    assert (topic, key) == (broker.REQUESTED, job_id)
    assert event.pop("requested_at")
    assert event == {
        "event": "tailoring_requested", "job_id": job_id, "user_id": USER_A,
        "application_id": tailor.application["id"], "resume_id": 1,
        "idempotency_key": "k1", "request_id": request_id,
    }
    assert client.get(f"/api/tailoring-jobs/{job_id}").json()["status"] == "queued"
    assert _count(db, models.TailoredResume) == 0


def test_the_same_key_twice_is_one_job_and_one_event(published, tailor, db):
    first, second = (tailor(**{"Idempotency-Key": "k1"}) for _ in range(2))

    assert first.status_code == second.status_code == 202
    assert first.json() == second.json()
    assert second.headers["Idempotent-Replayed"] == "true"
    assert len(published) == _count(db, jobs.TailoringJob) == 1


def test_no_key_still_works_and_each_request_is_its_own_job(published, tailor):
    assert tailor().json()["job_id"] != tailor().json()["job_id"]
    assert len(published) == 2


def test_bad_requests_are_refused_before_anything_is_queued(published, client, make_application, db):
    application = make_application()  # no resume saved
    resp = client.post(f"/api/applications/{application['id']}/tailor", json={})

    assert resp.status_code == 400
    assert published == [] and _count(db, jobs.TailoringJob) == 0


def test_a_failed_publish_is_a_503_and_frees_the_key(published, tailor, monkeypatch, db):
    working = broker.publish

    def down(*_):
        raise broker.PublishError("no broker")

    monkeypatch.setattr(broker, "publish", down)
    assert tailor(**{"Idempotency-Key": "k1"}).status_code == 503
    assert _count(db, jobs.TailoringJob) == _count(db, models.IdempotencyKey) == 0

    monkeypatch.setattr(broker, "publish", working)
    assert tailor(**{"Idempotency-Key": "k1"}).status_code == 202


def test_a_job_is_private_to_its_user(published, tailor, client):
    job_id = tailor().json()["job_id"]

    assert client.get(f"/api/tailoring-jobs/{job_id}", headers=auth_header(USER_B)).status_code == 404
    assert client.get("/api/tailoring-jobs/not-a-uuid").status_code == 422


# ---------- the flag off ----------


def test_flag_off_loads_no_streaming_code_and_no_route():
    """In a fresh interpreter, because this one has the streaming modules loaded."""
    code = (
        "import sys, app.main as m\n"
        "assert not any(n.startswith(('app.streaming', 'confluent_kafka')) for n in sys.modules)\n"
        "assert not any('tailoring-jobs' in p for p in m.app.openapi()['paths'])\n"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                            env={"PATH": "", "STREAMING_TAILORING": "false"})
    assert result.returncode == 0, result.stderr


# ---------- the worker ----------


@pytest.fixture
def sessions(db):
    return sessionmaker(autoflush=False, bind=db.get_bind())


@pytest.fixture
def queued(published, tailor):
    """One queued job's event, as the worker reads it off the topic."""
    resp = tailor(**{"Idempotency-Key": "k1"})
    event = published.pop()[2]
    assert resp.json()["job_id"] == event["job_id"]
    return json.dumps(event).encode()


def _job(client, raw):
    return client.get(f"/api/tailoring-jobs/{json.loads(raw)['job_id']}").json()


def test_worker_saves_the_resume_and_reports_it(queued, published, sessions, client, tailor):
    assert worker.handle(queued, sessions) == "succeeded"

    job = _job(client, queued)
    assert job["status"] == "succeeded" and job["finished_at"]
    tailored = client.get(f"/api/tailored/{job['tailored_resume_id']}").json()
    assert "Backend Engineer at Globex" in tailored["content"]["summary"]

    [(topic, key, completed)] = published
    assert (topic, key) == (broker.COMPLETED, USER_A)
    assert completed["job_id"] == job["id"] and completed["latency_s"] > 0
    assert completed["ats_score"] == client.get(f"/api/tailored/{tailored['id']}/ats").json()["score"]

    # A late retry of the original request gets the finished resume.
    retry = tailor(**{"Idempotency-Key": "k1"})
    assert retry.status_code == 201
    # SQLite drops the timezone when it reads created_at back; Postgres doesn't.
    assert {**retry.json(), "created_at": None} == {**tailored, "created_at": None}


def test_a_duplicate_event_is_skipped_without_calling_the_model(
    queued, published, sessions, monkeypatch, db
):
    calls = []
    fake = tailoring.tailor_resume
    monkeypatch.setattr(tailoring, "tailor_resume", lambda **kw: calls.append(1) or fake(**kw))

    assert [worker.handle(queued, sessions) for _ in range(20)] == ["succeeded"] + ["duplicate"] * 19
    assert len(calls) == _count(db, models.TailoredResume) == len(published) == 1


def test_a_failed_tailoring_is_dead_lettered_and_can_be_retried(
    queued, published, sessions, client, tailor, monkeypatch, db
):
    def boom(**_):
        raise RuntimeError("model unavailable")

    with monkeypatch.context() as m:
        m.setattr(tailoring, "tailor_resume", boom)
        assert worker.handle(queued, sessions) == "failed"

    [(topic, _, letter)] = published
    assert topic == broker.DEAD_LETTER
    assert letter == {"reason": "RuntimeError: model unavailable", "event": queued.decode()}
    assert _job(client, queued)["error"] == "model unavailable"
    assert _count(db, models.TailoredResume) == 0

    # The event replayed does nothing; the user's own retry makes a new job.
    assert worker.handle(queued, sessions) == "duplicate"
    assert tailor(**{"Idempotency-Key": "k1"}).json()["job_id"] != json.loads(queued)["job_id"]


def test_an_unexpected_error_is_not_shown_to_the_user(queued, sessions, client, monkeypatch):
    def boom(**_):
        raise ValueError("secret detail")

    monkeypatch.setattr(tailoring, "tailor_resume", boom)
    assert worker.handle(queued, sessions) == "failed"
    assert _job(client, queued)["error"] == "Internal error"


@pytest.mark.parametrize("change, reason", [
    (lambda e: b"not json", "invalid event: body: Invalid JSON"),
    (lambda e: json.dumps({k: v for k, v in e.items() if k != "resume_id"}).encode(),
     "invalid event: resume_id: Field required"),
    (lambda e: json.dumps({**e, "job_id": "0b8f6f0e-6f0e-4b8f-8f6f-0e6f0e4b8f8f"}).encode(), "unknown job"),
])
def test_a_bad_event_is_dead_lettered_with_its_reason(queued, published, sessions, change, reason, db):
    raw = change(json.loads(queued))

    assert worker.handle(raw, sessions) == "invalid"
    [(topic, _, letter)] = published
    assert topic == broker.DEAD_LETTER
    assert letter["reason"].startswith(reason) and letter["event"] == raw.decode()
    assert _count(db, models.TailoredResume) == 0


def test_a_database_outage_is_raised_not_dead_lettered(queued, published, sessions, client, monkeypatch):
    def down(**_):
        raise OperationalError("select 1", {}, Exception("connection lost"))

    monkeypatch.setattr(tailoring, "tailor_resume", down)
    with pytest.raises(OperationalError):
        worker.handle(queued, sessions)
    assert published == [] and _job(client, queued)["status"] == "queued"


def test_a_lost_completed_event_does_not_lose_the_resume(queued, sessions, client, monkeypatch):
    def down(*_):
        raise broker.PublishError("no broker")

    monkeypatch.setattr(broker, "publish", down)
    assert worker.handle(queued, sessions) == "succeeded"
    assert _job(client, queued)["status"] == "succeeded"
