# Event-driven tailoring: plan and decision rules

**Status: built and measured on 2026-12-31. All five rules passed; the flag stays
off. Results and their limits: RESUME_FACTS.md, "Streaming experiment".** This
plan was written on 2026-12-29 on `experiment/streaming` (from
`experiment/grounded-agent` at `a760763`), before any streaming code existed.
Sections 1 to 8 are as committed then; section 9 lists what changed.
The rules in section 4 are committed before any
measurement. If one has to change later, the change is logged here with its
date and reason, and the original stays.

## 1. How tailoring runs today

`POST /api/applications/{id}/tailor` does everything inside the web request:

1. Middleware checks the token, then spends one token from the caller's LLM
   bucket (5 per minute, in Redis or in memory).
2. `idempotency.claim` inserts the `Idempotency-Key` row. A retry gets the
   stored response back.
3. It loads the application and resume, then calls the LLM.
4. It inserts the tailored resume, saves the response on the key row, and
   commits once. Any failure rolls everything back, so the key can be reused.

The browser waits the whole time, and a database transaction stays open during
the LLM call (AUDIT.md, finding 2).

**Measured latency (RESUME_FACTS.md, agent experiment, Step 1): p50 5.78 s,
p95 9.45 s.** 90 tailorings, my Mac, free-tier Groq, 2026-10-26 to 2026-10-27.
That timed the tailoring function called directly. It excludes HTTP and the
database. **The endpoint's own p95 has not been measured.** This experiment
will measure it.

## 2. What this can and can't show

- It can make the API answer quickly. It can't make a tailoring finish sooner:
  the same LLM call still runs, plus a queue. The user sees the result slightly
  later than today, because of the queue and polling.
- It moves the open transaction out of the web process. The worker still holds
  one during the LLM call.
- It's local only. Going live would need a hosted broker and an always-on
  worker, and neither is part of this.

## 3. Design

```
browser -> API -> Postgres: claim key + insert job "queued" (one commit)
              \-> tailoring.requested -> worker -> LLM -> Postgres (one commit)
              <- 202 {job_id}              |-> tailoring.completed -> Flink -> Postgres
browser polls GET /api/tailoring-jobs/{id} \-> tailoring.dlq
```

**Flag.** `STREAMING_TAILORING`, off by default.

**With the flag off, the live app must not change.** Three choices follow:

- **No Alembic migration.** Render runs migrations on every deploy, so one
  would add tables to the live database with the flag off. The two new tables
  are created at startup only when the flag is on, with the same row-level
  security and grants as the other tables.
- **No new package in the production image.** The Kafka client goes in
  `backend/requirements-streaming.txt` and is imported only when the flag is on.
- **The status route is registered only when the flag is on,** so the OpenAPI
  schema stays the same.

**Compose.** Redpanda joins `docker-compose.yml` under a `streaming` profile, so
a plain `docker compose up` starts what it does today. The API and worker run
on the host, as in the earlier load tests.

**API, flag on.** Same checks, same order, same 400 and 404 responses. Then:

1. In one commit: claim the key, insert the job as `queued`, save the 202
   response on the key row. A request with no key gets the job ID as its key.
2. Publish `tailoring_requested` and wait for the broker's acknowledgement. The
   event holds IDs only: job, user, application, resume, idempotency key,
   request ID. No resume text goes to Kafka.
3. Return 202 with the job ID. If publishing fails, delete the job and key and
   return 503, so the same key can be retried.

**Worker** (`python -m app.streaming.worker`). One event at a time, offsets
committed only after the work is saved:

1. Lock the event's idempotency row (`SELECT ... FOR UPDATE`). If it already
   holds a 201, this is a duplicate: skip it, with no LLM call.
2. Run the existing tailoring code, moved into a function that the endpoint
   and the worker share.
3. In one commit: insert the tailored resume, mark the job `succeeded`, and
   overwrite the key's stored 202 with the 201 and the resume. A late HTTP
   retry then gets the finished result, as it does today.
4. Publish `tailoring_completed` with the latency and ATS score.

The worker acts as the event's user, so row-level security applies to it too.
It logs the original request ID.

**Failures.** A tailoring that fails, or an event that can't be parsed or names
an unknown job, goes to `tailoring.dlq` with the reason. The job becomes
`failed`, and its key is released so the user can retry, as today. No automatic
retry is added beyond the ones the LLM SDK already does. If Postgres is down,
the worker stops without committing the offset, and the event is read again.

**Frontend.** On a 202, the tailor page polls every 2 seconds. That's 30 requests
a minute, under the 60 a minute the API allows. A 201 behaves as it does now.

**Flink.** One file, `streaming/window_stats.py`: 1-minute tumbling windows
giving tailorings per user, plus p95 latency and mean ATS score per user and
overall. Results are upserted into Postgres. A user is limited to 5 tailorings
a minute, so a per-user p95 is close to a maximum. The overall row is the
meaningful one.

### Where this differs from the brief

- **Flink reads `tailoring.completed`, not the request topic.** A request event
  is published before the work happens, so it has no latency or ATS score. Both
  could share one topic, but every finished job would then add a message to it,
  and consumer lag would stay flat through a burst instead of falling.
- **Flink runs on the host, not in Docker.** PyFlink publishes no Linux ARM
  build (PyPI, checked 2026-12-29), and this Mac is ARM. The macOS build needs
  Java, which isn't installed. Planned versions: Flink 2.2.2, Kafka connector
  5.1.0-2.2, JDBC connector 4.1.0-2.2. All are published; I haven't run them
  together.

### Known limits, accepted

- **A crash between the commit and the publish leaves a job `queued` forever.**
  The proper fix is a transactional outbox. Not built.
- **One record, not one LLM call.** A worker that dies after the LLM answers but
  before the commit pays for a second call when the event is read again.
- A crash after the commit but before `tailoring_completed` loses that job from
  the Flink stats. The resume itself is safe.
- Agent mode goes through the same shared function but won't be measured here.

## 4. Decision rules, fixed before any measurement

| # | Rule | Passes only if |
|---|---|---|
| 1 | The API answers fast | Flag on, 100 sequential requests: p95 under 300 ms, broker acknowledgement included |
| 2 | Duplicates create one record | All three give exactly 1 record and 1 LLM call: 20 copies of one event split across 2 partitions so 2 workers race; 20 concurrent HTTP requests with one key; the topic replayed from the start |
| 3 | Nothing is lost | Each of 3 bad events (not JSON, a missing field, a failing tailoring) reaches the dead-letter topic with its reason, and the next good job still finishes. A burst of 100 events gives 100 records, 0 jobs left queued, and lag back at 0 |
| 4 | Flag off changes nothing | Every existing test passes with its expectations unedited. The OpenAPI schema is identical to `a760763`. No streaming table is created and the Kafka client is never imported |
| 5 | The queue adds little delay | 50 jobs, one at a time, idle worker: time from request to saved result, minus the LLM time, has a p95 of at most 1.0 s. Polling delay is left out here and reported separately |

A failed rule is reported as failed. The flag stays off whatever the result.

## 5. How it gets measured

**Most runs use a stub in place of the LLM.** The free tier allows 200,000
tokens a day and a tailoring uses about 4,900, so about 40 a day. A burst of 100
isn't possible with the real model. A benchmark script swaps in a function that
sleeps for a fixed time; the app code isn't touched.

- **API time, flag off against on:** 100 requests each, stub at 5.78 s (the
  measured p50). The flag-off figure is then the stub plus the app's overhead,
  and will be labeled that way. It isn't a measurement of Groq.
- **End to end:** the same stub runs, plus **10 real Groq tailorings per mode**
  with a synthetic resume, about 98,000 tokens in total. That's too few for a
  p95, so I'll report the median and the range.
- **Burst:** 100 events, stub at 1.0 s, with 1 worker and with 3. Lag sampled
  every 0.5 s: the peak, and the time back to 0.
- **Percentiles:** nearest rank. Rate limiting is off for the load runs, as in
  the earlier load tests.
- **Flink check:** window totals must equal the number of finished jobs, and
  its p95 must match one computed separately in Python.

Client, API, worker, Postgres and Redpanda share one Mac, so the numbers only
compare with each other. Each goes in RESUME_FACTS.md with its command.

## 6. Tests

- **Unit** (existing CI job, fake broker, no Kafka client needed): what the
  producer sends, publish failure gives 503 and frees the key, worker success,
  duplicate, failure and bad event, and the status endpoint, including another
  user's job returning 404.
- **Integration** (new, separate CI job with Redpanda and Postgres): rules 2 and
  3 at small scale.
- **Flag off:** the OpenAPI comparison, and no Kafka import.
- The full suite. Before this work: 258 backend passed and 2 skipped, 13 eval,
  20 frontend.

## 7. Order of work, one small commit each

1. Move the tailoring work into a shared function. No behavior change.
2. Flag, tables, events, producer, 202 path, status endpoint, unit tests.
3. Worker and dead-letter topic, unit tests.
4. Redpanda in compose, integration test, CI job.
5. Frontend polling.
6. The Flink job.
7. Benchmark scripts, then the measurements.
8. The results in RESUME_FACTS.md, rule by rule.

## 8. Decisions needed

| # | Question | Recommendation |
|---|---|---|
| D1 | A separate `tailoring.completed` topic for Flink? | Yes, so lag means "jobs waiting" |
| D2 | Which branch to build on? | This one, from the agent branch. It has the recorded p95 and the current endpoint. The cost: it can't merge before the agent branch does |
| D3 | Install Java 17 on this Mac for Flink? | Yes. The other option is an emulated x86 container, which is slower |
| D4 | Spend about 98,000 free-tier Groq tokens on 20 real tailorings? | Yes. Without them, no end-to-end number uses a real model |

## 9. What changed while building it

No rule or threshold was changed. D1 to D4 were approved as recommended.

- **2026-12-30, the duplicate benchmark.** In a trial, one worker took all 21
  events before the second had joined, so nothing raced. Fixed before the
  measurements: both workers start first, the copies are sent during the LLM
  call, and the script fails if a worker sits out.
- **2026-12-30, a run thrown out.** The laptop slept partway through the first
  full run. All of it was discarded, including the three steps that had
  finished, and rerun on 2026-12-31. The script now rejects a run that slept.
- **Flink needed two more JARs** (OpenLineage 1.32.0), which the JDBC connector
  uses but doesn't bundle. Its `PERCENTILE` interpolates between values, so the
  Python check does too. The other percentiles are nearest rank.
- **The newest window waits.** Flink writes a window only once a later event
  arrives, so the last minute is missing until the next tailoring. The
  measurement used `--bounded`, which writes every window and exits.
- **Polling stops after 5 minutes** and tells the user to try again. The same
  idempotency key then picks up the same job.
