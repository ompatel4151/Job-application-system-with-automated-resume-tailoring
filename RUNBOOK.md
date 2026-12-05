# Runbook

What to do when the app breaks. These are the three failures most likely to
happen, two of which already have.

## Before anything: follow one request

Every response has an `X-Request-ID` header (open the browser's dev tools,
Network tab, click the failing call). The same id is in:

- the Vercel function logs, as a JSON line from the proxy:
  `{"request_id": "...", "route": "/api/applications", "status": 502, ...}`
- the backend logs on Render, as a JSON line from `app.request`, plus any
  error logged while handling that request

Search both for the id.

Metrics, if you need numbers (needs the backend `API_KEY`):

```bash
curl -s -H "X-API-Key: $API_KEY" https://<backend>/metrics | grep -E "http_errors_total|rate_limit|llm_call"
```

Nothing scrapes these on a schedule yet, so they only show totals since the
last restart.

## 1. Supabase is paused or unreachable

**Has happened:** three times (the last on 2026-11-03). The free tier pauses a project after about a week
with no activity.

**Symptoms.**

- The board shows "Could not load applications" and the API returns 500s. The
  backend log has `OperationalError` (connection refused or timed out).
- At startup: `Database not ready (attempt n/5)`, then the service crashes
  after the 5th attempt.
- Every request returns 401 "Your session is invalid or has expired". This
  happens when the backend can't fetch Supabase's signing keys (JWKS).

**Check.** Supabase dashboard: is the project status "Paused" or "Inactive"?

**Fix.**

1. Restore the project from the dashboard. It takes a few minutes.
2. Redeploy or restart the Render service, so startup runs again and the
   migrations are checked.
3. Nothing is lost while the project is paused.

**Prevent.** Any database request at least once a week keeps the project
awake. `.github/workflows/keepalive.yml` calls `/health/db` (one `SELECT 1`)
every Monday and Thursday. If it fails, GitHub emails the repo owner. Run it
by hand from the Actions tab ("Keep the database awake", Run workflow).
GitHub turns scheduled workflows off after 60 days without commits; re-enable
it there.

## 2. The LLM provider fails or is rate-limited

**Symptoms.** Tailor or resume upload returns 502 with code
`upstream_error`, and the message names the provider, for example
"Groq rate limit reached..." or "Anthropic API error (529): ...". On `/metrics`,
`llm_call_duration_seconds` is high, or its count stops rising while
`http_errors_total{status_class="5xx"}` rises.

**Check.**

1. The provider's status page.
2. On Groq's free tier, the per-minute token budget: one tailoring call can
   use most of it, so two in a row can fail.
3. The model name. Groq retires models, and a retired model fails every call.

**Fix.**

- If it's rate limiting: wait a minute and retry. The frontend reuses the
  same `Idempotency-Key`, so a retry never pays twice.
- If it's a retired model: set `GROQ_MODEL` to a current model that supports
  strict JSON schemas (the `gpt-oss` family), then redeploy.
- To switch providers: set `ANTHROPIC_API_KEY` and `LLM_PROVIDER=claude`.

Everything other than tailoring and upload keeps working throughout.

## 2a. Agent mode falls back to plain mode, or drops every bullet

Only matters with `TAILOR_MODE=agent`. Tailoring still works: every agent
failure falls back to plain mode, so users get a resume, just without
citations.

**Symptoms.** On `/metrics`, `agent_fallbacks_total` rises; its `reason`
label says why. The tailored result's `agent_trace.fallback` has the same
reason.

| Reason | Meaning | Fix |
|---|---|---|
| `vector_store` | Pinecone unreachable, or the index is missing | Check status.pinecone.io; check `PINECONE_API_KEY` and that `PINECONE_INDEX` exists (`eval/setup_pinecone.py`). `vector_store_errors_total` counts failures. |
| `no_vector_store` | `PINECONE_API_KEY` not set | Set it, or switch back to `TAILOR_MODE=plain`. |
| `no_facts` | The user has no fact sheet | Expected; they upload one on `/agent`. |
| `no_bullets` | Every drafted bullet failed the post-check, or the model never drafted any and the summary drafted for it failed too or had no facts to use | Look at `agent_postcheck_total{outcome="drop"}`. If many users hit it at once, the model is likely misbehaving: switch to `TAILOR_MODE=plain`. |
| `provider` | Provider is Claude | The agent uses Groq tool calling only. |
| `error` | Anything else (an LLM error mid-run) | The log line "agent run failed" has the traceback, under the request ID. |

**Step cap.** `agent_steps` at 6 means runs hit the 6-turn cap; they return
what they have. Draft calls stop after 20 model calls per run.

**Isolation alarm.** `vector_store_foreign_hits_total` must stay at 0. If it
ever rises, a search returned another user's record: switch to
`TAILOR_MODE=plain` and investigate before turning the agent back on.

## 3. A deploy crashes at startup

**Has happened:** once. In October 2026, SQLAlchemy 2.1 changed its default
Postgres driver, and startup failed with `ModuleNotFoundError: psycopg`.

**Symptoms.** Render shows the deploy failing or restarting in a loop, and
the old version keeps serving if it was healthy.

**Check.** The first error in the Render deploy log. Likely causes:

| Log says | Cause | Fix |
|---|---|---|
| `ModuleNotFoundError` | A dependency changed under an unpinned version | Reproduce locally with a fresh `pip install -r requirements.txt`; pin or fix |
| `... has N rows with no owner` | Migration 0002 found rows that existed before accounts | Assign each row a `user_id`, or delete them, then redeploy |
| `relation ... already exists` | A database that has tables but no `alembic_version`, and doesn't match the baseline | Compare it with the baseline schema before stamping anything |
| `Sign-in is not configured` on every call | `SUPABASE_URL` missing | Set it on Render and redeploy |

**Roll back.** In Render, open the service, then Events, and redeploy the
last good commit. Check first whether that commit understands the current
schema:

- Code from after migration 0002 (accounts) runs fine against the same or a
  newer schema.
- Code from **before** 0002 does not. It inserts rows without a `user_id`,
  which the schema now rejects. Fix forward instead. `alembic downgrade 0001`
  would let the old code run, but it drops every row's owner, so don't use it
  on real data.
