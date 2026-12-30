"""Event-driven tailoring with a fake broker: no Kafka and no Kafka client
needed. The real broker is in test_streaming_kafka.py."""

import json
import subprocess
import sys

import pytest
from sqlalchemy import func, select

from app import models
from app.config import settings
from app.main import app
from app.streaming import broker, jobs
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
