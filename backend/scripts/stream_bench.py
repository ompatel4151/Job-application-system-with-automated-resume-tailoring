"""Benchmarks for the streaming experiment (PLAN_STREAMING.md, sections 4 and 5).

Each command starts what it needs (API, workers, a stand-in for Supabase Auth),
runs one measurement against a fresh database and fresh topics, prints it and
stops everything. The LLM is a stub that sleeps for --llm seconds, unless --real.
Everything shares one machine, so the numbers only compare with each other.

WARNING: drops the public schema in DATABASE_URL and deletes the tailoring.*
topics. It refuses any host but localhost; use a throwaway database.

Setup, from the repo root:
  docker compose --profile streaming up -d --wait db redpanda
  docker compose exec db createdb -U app stream_bench

Usage (from backend/):
  export DATABASE_URL=postgresql://app:app@localhost:5432/stream_bench PYTHONPATH=.
  ../.venv/bin/python scripts/stream_bench.py api --flag off
  ../.venv/bin/python scripts/stream_bench.py api --flag on
  ../.venv/bin/python scripts/stream_bench.py e2e --flag on
  ../.venv/bin/python scripts/stream_bench.py duplicates
  ../.venv/bin/python scripts/stream_bench.py burst --workers 3
  ../.venv/bin/python scripts/stream_bench.py flink   # after a burst and the Flink job
"""

import argparse
import json
import math
import os
import re
import signal
import statistics
import subprocess
import sys
import tempfile
import time
import uuid
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

import httpx
from sqlalchemy import insert, text

from app import models
from app.config import settings
from app.database import engine, migrate
from app.streaming import broker, jobs, worker

PORT, JWKS_PORT = 8011, 8766
BASE = f"http://127.0.0.1:{PORT}"
USERS = [str(uuid.UUID(int=n)) for n in range(1, 6)]
POLL = 2.0  # what the frontend uses

# Synthetic, like the job descriptions in eval/jds.yaml.
RESUME = {
    "full_name": "Test User", "contact": "test@example.com",
    "summary": "Backend engineer with experience in Python services and SQL databases.",
    "skills": ["Python", "FastAPI", "PostgreSQL", "Docker", "React", "Git"],
    "experience": [{"company": "Example Corp", "title": "Software Engineer Intern", "dates": "2025", "bullets": [
        "Built REST endpoints in FastAPI for an internal inventory tool.",
        "Added indexes to slow PostgreSQL queries after reading their query plans.",
        "Wrote pytest suites and ran them in GitHub Actions on every pull request."]}],
    "projects": [{"name": "Recipe Box", "description": "Web app for saving recipes",
                  "technologies": ["React", "FastAPI"], "bullets": [
        "Designed the database schema and a paginated search API.",
        "Packaged the app with Docker for local development."]}],
    "education": [{"school": "State University", "degree": "BS Computer Science", "dates": "2022-2026", "details": []}],
}


# ---------- child processes: the real app, with the LLM call stubbed or timed ----------


def child(role: str, group: str) -> None:
    from app.schemas import MatchAnalysis, ResumeContent
    from app.services import tailoring

    delay, calls = os.environ["BENCH_LLM"], open(os.environ["BENCH_CALLS"], "a", buffering=1)

    def stub(resume_content, **_):
        time.sleep(float(delay))
        return tailoring.TailoringResult(
            tailored_resume=ResumeContent.model_validate(resume_content),
            match_analysis=MatchAnalysis(match_score=70, matched_keywords=["Python"], missing_keywords=[],
                                         recommendations=[], ats_keywords=["Python", "SQL"]))

    if delay == "real":
        # Without this the SDK retries a 429 silently, inside the timing.
        import openai

        init = openai.OpenAI.__init__
        openai.OpenAI.__init__ = lambda self, *a, **kw: init(self, *a, **{**kw, "max_retries": 0})
        stub = tailoring.tailor_resume

    def timed(**kwargs):
        start = time.perf_counter()
        try:
            return stub(**kwargs)
        finally:
            calls.write(f"{time.perf_counter() - start}\n")

    tailoring.tailor_resume = timed
    if role == "api":
        import uvicorn

        uvicorn.run("app.main:app", port=PORT, log_config=None)
    else:
        worker.main(group)


# ---------- the rig ----------


class Rig:
    def __init__(self, flag: bool, llm: str):
        self.dir = Path(tempfile.mkdtemp(prefix="stream-bench-"))
        self.calls_file, self.procs, self.logs = self.dir / "calls", [], []
        self.calls_file.touch()
        self.env = {
            **os.environ, "PYTHONPATH": ".", "STREAMING_TAILORING": str(flag).lower(), "BENCH_LLM": llm,
            "BENCH_CALLS": str(self.calls_file), "SUPABASE_URL": f"http://127.0.0.1:{JWKS_PORT}",
            "KAFKA_BOOTSTRAP": settings.kafka_bootstrap, "RATE_LIMIT_ENABLED": "false",
            "TAILOR_MODE": "plain", "API_KEY": "", "REDIS_URL": "",
        }

    def spawn(self, name: str, *args: str) -> Path:
        log = self.dir / f"{name}.log"
        self.procs.append(subprocess.Popen(
            [sys.executable, *args], env=self.env, stdout=log.open("w"), stderr=subprocess.STDOUT))
        self.logs.append(log)
        return log

    def start_workers(self, count: int, group: str = worker.GROUP) -> list[Path]:
        logs = [self.spawn(f"{group}-{i}", __file__, "_worker", "--group", group) for i in range(count)]

        def assigned():
            members = admin().describe_consumer_groups([group])[group].result(10).members
            return len(members) == count and all(m.assignment.topic_partitions for m in members)

        wait_for(assigned, 60)
        return logs

    def llm_times(self) -> list[float]:
        return [float(line) for line in self.calls_file.read_text().split()]

    def stop(self):
        for proc in self.procs:
            proc.send_signal(signal.SIGTERM)
        for proc in self.procs:
            try:
                proc.wait(20)
            except subprocess.TimeoutExpired:
                proc.kill()


@lru_cache  # its futures die with it, so it has to outlive each call
def admin():
    from confluent_kafka.admin import AdminClient

    return AdminClient({"bootstrap.servers": settings.kafka_bootstrap})


def wait_for(check, timeout: float):
    deadline = time.monotonic() + timeout
    while not (result := check()):
        if time.monotonic() > deadline:
            raise SystemExit("timed out waiting")
        time.sleep(0.1)
    return result


def group_deleted() -> bool:
    """False while a killed worker still counts as a member (up to its session timeout)."""
    from confluent_kafka import KafkaError, KafkaException

    try:
        admin().delete_consumer_groups([worker.GROUP])[worker.GROUP].result(10)
    except KafkaException as exc:
        return exc.args[0].code() == KafkaError.GROUP_ID_NOT_FOUND
    return True


def reset(applications: int, job_descriptions=("Python, SQL and FastAPI.",)) -> None:
    if engine.url.host not in ("localhost", "127.0.0.1"):
        raise SystemExit("Refusing to run: DATABASE_URL isn't on localhost.")
    with engine.begin() as conn:
        conn.execute(text("DROP SCHEMA public CASCADE; CREATE SCHEMA public"))
    migrate()
    now = datetime.now(timezone.utc)
    with engine.begin() as conn:
        for n, user in enumerate(USERS):
            conn.execute(insert(models.Resume).values(
                id=n + 1, user_id=user, name="Base", is_default=True, content=RESUME, created_at=now, updated_at=now))
        conn.execute(insert(models.Application), [
            {"id": i + 1, "user_id": USERS[i % len(USERS)], "company": f"Company {i}", "role": "Software Engineer",
             "status": models.ApplicationStatus.saved, "job_description": job_descriptions[i % len(job_descriptions)],
             "created_at": now, "updated_at": now} for i in range(applications)])
    existing = [t for t in (broker.REQUESTED, broker.COMPLETED, broker.DEAD_LETTER)
                if t in admin().list_topics(timeout=10).topics]
    for future in admin().delete_topics(existing).values() if existing else ():
        future.result(10)
    wait_for(lambda: not set(existing) & set(admin().list_topics(timeout=10).topics), 20)
    wait_for(group_deleted, 90)
    broker.ensure_topics()


@contextmanager
def rig(flag: bool, llm: str, workers: int = 0):
    r = Rig(flag, llm)
    try:
        log = r.spawn("auth", "scripts/dev_jwks.py", "--port", str(JWKS_PORT), "--users", *USERS)
        wait_for(lambda: log.read_text().count("TOKEN=") == len(USERS), 20)
        r.tokens = re.findall(r"TOKEN=(\S+)", log.read_text())
        r.spawn("api", __file__, "_api")

        def up():
            try:
                return httpx.get(f"{BASE}/health").status_code == 200
            except httpx.HTTPError:
                return False

        wait_for(up, 60)
        if workers:
            r.start_workers(workers)
        with httpx.Client(base_url=BASE, timeout=120, limits=httpx.Limits(max_connections=50)) as r.http:
            yield r
    finally:
        r.stop()


def tailor(r: Rig, app_id: int, key: str | None = None) -> httpx.Response:
    return r.http.post(f"/api/applications/{app_id}/tailor", json={}, headers={
        "Authorization": f"Bearer {r.tokens[(app_id - 1) % len(USERS)]}", "Idempotency-Key": key or str(uuid.uuid4())})


def rank(values: list[float], q: float) -> float:
    """Nearest-rank percentile."""
    return sorted(values)[math.ceil(q * len(values)) - 1]


def spread(name: str, values: list[float], unit: str = "s", scale: float = 1, digits: int = 3) -> str:
    v = [x * scale for x in values]
    return (f"{name}: n={len(v)} p50={rank(v, .5):.{digits}f} p95={rank(v, .95):.{digits}f} "
            f"min={min(v):.{digits}f} max={max(v):.{digits}f} {unit}")


def scalar(sql: str, **params):
    with engine.connect() as conn:
        return conn.scalar(text(sql), params)


def by_status() -> dict:
    with engine.connect() as conn:
        return dict(conn.execute(text("SELECT status, count(*) FROM tailoring_jobs GROUP BY status")).tuples().all())


# ---------- measurements ----------


def bench_api(a) -> None:
    """How long the tailor request takes, one at a time."""
    reset(a.requests)
    with rig(a.flag == "on", a.llm, workers=1 if a.flag == "on" else 0) as r:
        times, codes = [], Counter()
        for i in range(1, a.requests + 1):
            start = time.perf_counter()
            codes[tailor(r, i).status_code] += 1
            times.append(time.perf_counter() - start)
    print(f"flag {a.flag}, stub LLM {a.llm} s, statuses {dict(codes)}")
    print(spread("API response time", times, "ms", 1000, 1))


def bench_e2e(a) -> None:
    """Request to finished tailoring, one at a time, polling like the frontend."""
    if a.real:
        import yaml

        jds = [j["text"] for j in yaml.safe_load(Path("../eval/jds.yaml").read_text())]
    reset(a.requests, jds if a.real else ("Python, SQL and FastAPI.",))
    streaming, saved, seen, statuses = a.flag == "on", [], [], Counter()
    with rig(streaming, "real" if a.real else a.llm, workers=1 if streaming else 0) as r:
        for i in range(1, a.requests + 1):
            if a.gap and i > 1:
                time.sleep(a.gap)
            sent_at, start = datetime.now(timezone.utc), time.perf_counter()
            resp = tailor(r, i)
            if not streaming:
                seen.append(time.perf_counter() - start)
                statuses[resp.status_code] += 1
                continue
            url, auth = f"/api/tailoring-jobs/{resp.json()['job_id']}", resp.request.headers["Authorization"]
            while True:
                time.sleep(POLL)
                job = r.http.get(url, headers={"Authorization": auth}).raise_for_status().json()
                if job["status"] != "queued":
                    break
            if job["status"] == "succeeded":
                r.http.get(f"/api/tailored/{job['tailored_resume_id']}", headers={"Authorization": auth})
            seen.append(time.perf_counter() - start)
            saved.append((datetime.fromisoformat(job["finished_at"]) - sent_at).total_seconds())
            statuses[job["status"]] += 1
        llm = r.llm_times()
    print(f"flag {a.flag}, {'real Groq' if a.real else f'stub LLM {a.llm} s'}, outcomes {dict(statuses)}, "
          f"{len(llm)} LLM calls")
    print(spread("LLM call", llm))
    print(spread("client has the resume" + (f" (polls every {POLL:.0f} s)" if streaming else ""), seen))
    if streaming:
        print(spread("resume saved", saved))
        # One at a time, so the n-th call belongs to the n-th request.
        print(spread("resume saved, minus its LLM call", [s - c for s, c in zip(saved, llm, strict=True)]))


def lag() -> int:
    from confluent_kafka import Consumer, ConsumerGroupTopicPartitions, TopicPartition

    parts = [TopicPartition(broker.REQUESTED, p) for p in range(broker.PARTITIONS)]
    request = ConsumerGroupTopicPartitions(worker.GROUP, parts)
    committed = admin().list_consumer_group_offsets([request])[worker.GROUP].result(10).topic_partitions
    if not hasattr(lag, "consumer"):
        lag.consumer = Consumer({"bootstrap.servers": settings.kafka_bootstrap, "group.id": "bench-lag"})
    ends = [lag.consumer.get_watermark_offsets(p, timeout=5)[1] for p in parts]
    return sum(end - max(c.offset, 0) for end, c in zip(ends, committed, strict=True))


def bench_burst(a) -> None:
    """Many requests at once: how far behind the workers get, and for how long."""
    reset(a.events)
    with rig(True, a.llm, workers=a.workers) as r:
        start, samples = time.perf_counter(), []
        with ThreadPoolExecutor(20) as pool:
            sends = [pool.submit(tailor, r, i) for i in range(1, a.events + 1)]
            accepted = None
            while True:
                samples.append((time.perf_counter() - start, lag()))
                if accepted is None and all(s.done() for s in sends):
                    accepted = time.perf_counter() - start
                if accepted and samples[-1][1] == 0:
                    break
                time.sleep(0.5)
        codes = Counter(s.result().status_code for s in sends)
        partitions = Counter()
        for log in r.logs:
            partitions[log.stem] = len(re.findall(r"event \d+/\d+: succeeded", log.read_text()))
    print(f"{a.events} events, {a.workers} worker(s), stub LLM {a.llm} s, statuses {dict(codes)}")
    print(f"all accepted within {accepted:.1f} s (seen at the next lag sample)")
    print(f"peak lag {max(n for _, n in samples)} events; lag back at 0 after {samples[-1][0]:.1f} s "
          f"(sampled every ~0.5 s)")
    print("lag over time:", " ".join(f"{t:.0f}s:{n}" for t, n in samples[:: max(1, len(samples) // 12)]))
    print(f"jobs by status {by_status()}, tailored resumes {scalar('SELECT count(*) FROM tailored_resumes')}, "
          f"handled per worker { {k: v for k, v in partitions.items() if v} }")


def bench_duplicates(a) -> None:
    """The three ways a duplicate can arrive."""
    def records():
        return (f"{scalar('SELECT count(*) FROM tailored_resumes')} record(s), {len(r.llm_times())} LLM call(s), "
                f"jobs {by_status()}")

    def outcomes(logs):
        return [Counter(re.findall(r"event \d+/\d+: (\w+)", log.read_text())) for log in logs]

    def handled(logs, n):
        wait_for(lambda: sum(sum(c.values()) for c in outcomes(logs)) >= n, 120)
        time.sleep(1)
        return [dict(c) for c in outcomes(logs)]

    reset(1)
    with rig(True, a.llm) as r:
        logs = r.start_workers(2)
        tailor(r, 1, "dup")
        raw = read_topic(broker.REQUESTED)[0]
        # Range assignment: partitions 0 and 1 go to one worker, 2 to the other.
        for i in range(20):
            broker._producer().produce(broker.REQUESTED, value=raw, partition=0 if i % 2 else 2)
        broker._producer().flush(10)
        in_time = not r.llm_times()
        split = handled(logs, 21)
        print("A. 1 event + 20 copies on partitions 0 and 2, 2 workers:", split, "->", records())
        if not (in_time and all(split)):
            raise SystemExit("not a race: a worker sat out, or the copies came after the LLM call")
        logs = r.start_workers(1, group="replay-" + uuid.uuid4().hex[:6])
        print("B. whole topic replayed from the start by a new group:", handled(logs, 21), "->", records())

    reset(1)
    with rig(True, a.llm, workers=2) as r:
        with ThreadPoolExecutor(20) as pool:
            codes = Counter(f.result().status_code for f in [pool.submit(tailor, r, 1, "dup") for _ in range(20)])
        print("C. 20 concurrent requests, 1 key:", dict(codes), handled(r.logs[2:], 1), "->", records(),
              f", {len(read_topic(broker.REQUESTED))} event(s) published")


def read_topic(topic: str) -> list[bytes]:
    from confluent_kafka import Consumer, TopicPartition

    consumer = Consumer({"bootstrap.servers": settings.kafka_bootstrap, "group.id": "bench-read"})
    ends = {p: consumer.get_watermark_offsets(TopicPartition(topic, p), timeout=5)[1] for p in range(broker.PARTITIONS)}
    consumer.assign([TopicPartition(topic, p, 0) for p in ends])
    values = []
    while len(values) < sum(ends.values()):
        message = consumer.poll(5)
        if message is None or message.error():
            raise SystemExit("couldn't read the topic")
        values.append(message.value())
    consumer.close()
    return values


def check_flink(_) -> None:
    """Recompute the Flink job's windows here, from the same topic, and compare."""
    events = [json.loads(raw) for raw in read_topic(broker.COMPLETED)]
    groups = defaultdict(list)
    for e in events:
        minute = datetime.fromisoformat(e["completed_at"]).replace(second=0, microsecond=0)
        for user in (e["user_id"], "all"):
            groups[minute, user].append(e)

    def p95(values):  # interpolated, like Flink's PERCENTILE
        return values[0] if len(values) == 1 else statistics.quantiles(values, n=100, method="inclusive")[94]

    expected = {k: (len(v), p95([e["latency_s"] for e in v]), statistics.mean(e["ats_score"] for e in v))
                for k, v in groups.items()}
    with engine.connect() as conn:
        rows = conn.execute(text("SELECT * FROM tailoring_window_stats ORDER BY 1, 2")).all()
    actual = {(r.window_start.astimezone(timezone.utc), r.user_id): (r.tailorings, r.p95_latency_s, r.avg_ats_score)
              for r in rows}
    same = actual.keys() == expected.keys() and all(
        all(math.isclose(x, y, rel_tol=1e-9) for x, y in zip(actual[k], expected[k], strict=True)) for k in expected)
    for (minute, user), row in sorted(actual.items(), key=str):
        if user == "all":
            print(f"{minute:%H:%M} all users: {row[0]} tailorings, p95 {row[1]:.3f} s, mean ATS {row[2]:.1f}")
    total = sum(v[0] for (_, u), v in actual.items() if u == "all")
    print(f"{len(rows)} rows; total {total}, completed events {len(events)}, succeeded jobs "
          f"{by_status().get('succeeded', 0)}; every row matches the Python calculation: {same}")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    for name, fn, llm in (("api", bench_api, "5.78"), ("e2e", bench_e2e, "5.78"),
                          ("burst", bench_burst, "1.0"), ("duplicates", bench_duplicates, "1.0")):
        c = sub.add_parser(name)
        c.set_defaults(fn=fn)
        c.add_argument("--llm", default=llm, help="seconds the stub LLM takes")
        if name in ("api", "e2e"):
            c.add_argument("--flag", choices=["on", "off"], required=True)
            c.add_argument("--requests", type=int, default=100 if name == "api" else 50)
        if name == "e2e":
            c.add_argument("--real", action="store_true", help="call Groq: spends tokens")
            c.add_argument("--gap", type=float, default=0, help="seconds between requests")
        if name == "burst":
            c.add_argument("--events", type=int, default=100)
            c.add_argument("--workers", type=int, default=1)
    sub.add_parser("flink").set_defaults(fn=check_flink)
    for name in ("_api", "_worker"):
        c = sub.add_parser(name)
        c.set_defaults(fn=lambda a: child(a.cmd[1:], getattr(a, "group", "")))
        c.add_argument("--group", default="")
    a = p.parse_args()
    wall, awake = time.time(), time.perf_counter()
    a.fn(a)
    # On macOS perf_counter stops while the machine sleeps, so a run that slept
    # can still look clean.
    asleep = (time.time() - wall) - (time.perf_counter() - awake)
    if asleep > 1 and not a.cmd.startswith("_"):
        raise SystemExit(f"INVALID: the machine slept for {asleep:.0f} s during this run. Discard it.")


if __name__ == "__main__":
    main()
