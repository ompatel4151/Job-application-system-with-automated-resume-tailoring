"""Event-driven tailoring against a real broker and a real Postgres.

Needs TEST_KAFKA_BOOTSTRAP and TEST_POSTGRES_URL, and confluent-kafka from
requirements-streaming.txt; skipped otherwise. From the repo root:

  docker compose --profile streaming up -d --wait db redpanda
  docker compose exec db createdb -U app streaming_test
  cd backend && TEST_KAFKA_BOOTSTRAP=localhost:19092 \
    TEST_POSTGRES_URL=postgresql://app:app@localhost:5432/streaming_test \
    ../.venv/bin/python -m pytest tests/test_streaming_kafka.py

WARNING: like the RLS tests, this drops the public schema in the database it's
given, so use a throwaway one, as above.
"""

import json
import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi import Request
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from app.config import settings
from app.database import _normalize, get_db, migrate
from app.main import app
from app.services import tailoring
from app.streaming import broker, jobs, worker
from tests.test_migrations import _wipe
from tests.tokens import USER_A, USER_B, auth_header

BOOTSTRAP = os.environ.get("TEST_KAFKA_BOOTSTRAP")
PG_URL = os.environ.get("TEST_POSTGRES_URL")
pytestmark = pytest.mark.skipif(
    not (BOOTSTRAP and PG_URL), reason="TEST_KAFKA_BOOTSTRAP and TEST_POSTGRES_URL not set"
)


def wait_for(check, timeout=30):
    deadline = time.monotonic() + timeout
    while not (result := check()):
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.05)
    return result


@pytest.fixture
def pg():
    _wipe(PG_URL)
    migrate(PG_URL)
    engine = create_engine(_normalize(PG_URL), pool_size=30)
    jobs.create_tables(engine)
    yield engine
    engine.dispose()
    _wipe(PG_URL)


@pytest.fixture
def topics(monkeypatch):
    """This test's own empty topics."""
    monkeypatch.setattr(settings, "kafka_bootstrap", BOOTSTRAP)
    run = uuid.uuid4().hex[:8]
    for name in ("REQUESTED", "COMPLETED", "DEAD_LETTER"):
        monkeypatch.setattr(broker, name, f"test-{run}-{name.lower()}")
    broker._producer.cache_clear()
    broker.ensure_topics()
    yield
    broker._producer.cache_clear()


@pytest.fixture
def api(pg, topics, monkeypatch, fake_tailoring, sample_resume_content):
    """The app with the flag on, on Postgres. `api.model_calls` counts LLM calls."""
    monkeypatch.setattr(settings, "rate_limit_enabled", False)
    sessions = sessionmaker(autoflush=False, bind=pg)

    def override(request: Request):
        with sessions(info={"user_id": request.state.user_id}) as db:
            yield db

    calls, fake = [], tailoring.tailor_resume

    def slow_fake(**kwargs):
        calls.append(1)
        time.sleep(0.5)  # long enough for a second worker to be waiting
        if kwargs["company"] == "Poison Inc":
            raise RuntimeError("model unavailable")
        return fake(**kwargs)

    monkeypatch.setattr(tailoring, "tailor_resume", slow_fake)
    routes = list(app.router.routes)
    app.include_router(jobs.router)
    app.dependency_overrides[get_db] = override
    with TestClient(app, headers=auth_header(USER_A)) as client:
        # After startup: app.main read the flag, still off, when it was imported.
        monkeypatch.setattr(settings, "streaming_tailoring", True)
        client.sessions, client.model_calls = sessions, calls
        client.post("/api/resumes", json={
            "name": "Base", "is_default": True, "content": sample_resume_content,
        }).raise_for_status()

        def tailor(company="Globex", **headers):
            application = client.post("/api/applications", json={
                "company": company, "role": "Backend Engineer", "job_description": "Python",
            }).json()
            return client.post(f"/api/applications/{application['id']}/tailor", json={}, headers=headers)

        client.tailor = tailor
        yield client
    app.dependency_overrides.clear()
    app.router.routes[:] = routes


@pytest.fixture
def start_workers(api, monkeypatch):
    """Start workers in one group and wait until each holds a partition.
    Returns the (worker, outcome) list they append to."""
    from confluent_kafka.admin import AdminClient

    outcomes, stop, threads, handle = [], threading.Event(), [], worker.handle

    def recording(raw, sessions):
        outcome = handle(raw, sessions)
        outcomes.append((threading.current_thread().name, outcome))
        return outcome

    monkeypatch.setattr(worker, "handle", recording)
    admin = AdminClient({"bootstrap.servers": BOOTSTRAP})

    def start(count):
        group = f"test-{uuid.uuid4().hex[:8]}"
        for i in range(count):
            threads.append(threading.Thread(
                target=worker.run, args=(stop, api.sessions, group), name=f"{group}-{i}"))
            threads[-1].start()

        def assigned():
            members = admin.describe_consumer_groups([group])[group].result(10).members
            return len(members) == count and all(m.assignment.topic_partitions for m in members)

        wait_for(assigned)
        return outcomes

    yield start
    stop.set()
    for thread in threads:
        thread.join(timeout=15)


def read(topic, count):
    from confluent_kafka import Consumer

    consumer = Consumer({"bootstrap.servers": BOOTSTRAP, "group.id": uuid.uuid4().hex,
                         "auto.offset.reset": "earliest"})
    consumer.subscribe([topic])
    values = []
    try:
        def enough():
            message = consumer.poll(0.2)
            if message is not None and not message.error():
                values.append(json.loads(message.value()))
            return len(values) >= count

        wait_for(enough)
    finally:
        consumer.close()
    return values


def send(raw, partition):
    broker._producer().produce(broker.REQUESTED, value=raw, partition=partition)


def count(pg, table):
    with pg.connect() as conn:
        return conn.scalar(text(f"SELECT count(*) FROM {table}"))


def test_twenty_copies_raced_by_two_workers_make_one_record(api, pg, start_workers):
    job_id = api.tailor(**{"Idempotency-Key": "k1"}).json()["job_id"]
    [event] = read(broker.REQUESTED, 1)
    raw = json.dumps(event).encode()

    outcomes = start_workers(2)
    # Range assignment gives partitions 0 and 1 to one worker, 2 to the other.
    for i in range(20):
        send(raw, partition=0 if i % 2 else 2)
    broker._producer().flush(10)
    wait_for(lambda: len(outcomes) == 21)  # the original, plus 20 copies

    assert len({name for name, _ in outcomes}) == 2, "only one worker took part"
    assert sorted(o for _, o in outcomes) == ["duplicate"] * 20 + ["succeeded"]
    assert count(pg, "tailored_resumes") == len(api.model_calls) == 1

    # A new group reads the whole topic again from the start.
    start_workers(1)
    wait_for(lambda: len(outcomes) == 42)
    assert {o for _, o in outcomes[21:]} == {"duplicate"}
    assert count(pg, "tailored_resumes") == len(api.model_calls) == 1

    job = api.get(f"/api/tailoring-jobs/{job_id}").json()
    tailored = api.get(f"/api/tailored/{job['tailored_resume_id']}").json()
    assert job["status"] == "succeeded"
    [completed] = read(broker.COMPLETED, 1)
    assert completed["job_id"] == job_id and completed["latency_s"] >= 0.5
    # The finished resume replaced the stored 202, byte for byte.
    with pg.connect() as conn:
        assert conn.execute(text(
            "SELECT status_code, response_body FROM idempotency_keys WHERE key = 'k1'"
        )).one() == (201, tailored)


def test_twenty_requests_with_one_key_make_one_record(api, pg, start_workers):
    application = api.post("/api/applications", json={
        "company": "Globex", "role": "Backend Engineer", "job_description": "Python"}).json()
    outcomes = start_workers(2)

    def post(_):
        return api.post(f"/api/applications/{application['id']}/tailor", json={},
                        headers={"Idempotency-Key": "k1"})

    with ThreadPoolExecutor(20) as pool:
        responses = list(pool.map(post, range(20)))

    assert {r.status_code for r in responses} <= {201, 202}
    wait_for(lambda: outcomes)
    time.sleep(1)  # room for a second event, if one was wrongly sent
    assert [o for _, o in outcomes] == ["succeeded"]
    assert count(pg, "tailoring_jobs") == count(pg, "tailored_resumes") == 1


def test_poisoned_events_are_dead_lettered_and_the_next_job_runs(api, pg, start_workers):
    send(b"not json", 0)
    send(b'{"event": "tailoring_requested"}', 0)
    broker._producer().flush(10)
    poisoned = api.tailor("Poison Inc").json()["job_id"]
    good = api.tailor().json()["job_id"]

    outcomes = start_workers(1)
    wait_for(lambda: len(outcomes) == 4)

    reasons = sorted(letter["reason"] for letter in read(broker.DEAD_LETTER, 3))
    assert reasons[0] == "RuntimeError: model unavailable"
    assert any(r.startswith("invalid event: body: Invalid JSON") for r in reasons)
    assert any("job_id: Field required" in r for r in reasons)
    assert api.get(f"/api/tailoring-jobs/{poisoned}").json()["status"] == "failed"
    assert api.get(f"/api/tailoring-jobs/{good}").json()["status"] == "succeeded"


def test_postgres_keeps_jobs_and_stats_from_other_users(api, pg):
    api.tailor().raise_for_status()

    def seen_by(user):
        with api.sessions(info={"user_id": user}) as db:
            return db.scalar(text("SELECT count(*) FROM tailoring_jobs"))

    assert (seen_by(USER_A), seen_by(USER_B)) == (1, 0)
    with api.sessions(info={"user_id": USER_A}) as db, pytest.raises(Exception, match="permission denied"):
        db.execute(text("SELECT * FROM tailoring_window_stats"))
