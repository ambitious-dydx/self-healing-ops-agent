# Self-Healing Distributed Systems Agent

An observability-driven remediation agent for distributed services. It ingests
spans and metrics, correlates them by service and time window, ranks likely root
causes, and proposes bounded remediation behind explicit safety gates.

The default planner is deterministic. An optional OpenAI-compatible planner can
propose or explain an action, but it can never approve or execute one.

## What it does

- Ingests spans and metrics over HTTP.
- Builds a caller -> callee dependency graph from parent spans.
- Computes error rate, p95 latency, saturation, and upstream/downstream
  propagation factors per service.
- Ranks root causes with a score, human-readable reasons, and structured evidence.
- Maps causes to `restart_service`, `scale_service`, `rollback_deployment`,
  `enable_circuit_breaker`, or `noop`.
- Assigns risk in code, gates high risk on human approval, and supports dry-run.
- Snapshots cluster state before mutation, audits the full lifecycle, and supports
  rollback of executed actions.
- Persists actions, approvals, and audit events in SQLite.
- Ships an in-memory demo cluster with four fault-injection scenarios.
- Includes a browser control room for fault injection, cause review, approvals,
  action history, rollback, and audit inspection.

## Architecture

```text
                 spans / metrics
  [services] ----------------------> POST /ingest/traces
                                     POST /ingest/metrics
                                              |
                                              v
                                  +-----------------------+
                                  | TelemetryStore        |
                                  | in-memory, time-bound |
                                  +-----------+-----------+
                                              |
                                              v
                                  +-----------------------+
                                  | CorrelationEngine     |
                                  | error / p95 / sat     |
                                  | caller -> callee graph|
                                  +-----------+-----------+
                                              |
                                              v
                                  +-----------------------+
                                  | Ranked RootCause     |
                                  | score, reasons,      |
                                  | evidence             |
                                  +-----------+-----------+
                                              |
                     +------------------------+-----------------------+
                     |                                                |
                     v                                                v
          +-----------------------+                       +-----------------------+
          | RuleBasedPlanner      |<--- optional fallback | OpenAI-compatible     |
          | deterministic default |                       | planner (propose /   |
          +-----------+-----------+                       | explain only)         |
                      |                                   +-----------------------+
                      v
          +-----------------------+
          | Risk policy in code   |------> low / medium / high
          +-----------+-----------+
                      |
          +-----------+-----------+
          |                       |
          v                       v
  auto-execute allowed?     human approval required?
  (config + risk ceiling)   (high risk: always)
          |                       |
          +-----------+-----------+
                      v
          +--------------------------------------+
          | RemediationExecutor                  |
          | dry-run gate                         |
          | snapshot -> mutate -> audit          |
          | rollback from snapshot               |
          +------------------+-------------------+
                             |
              +--------------+--------------+
              |                             |
              v                             v
   +-----------------------+      +-----------------------+
   | DemoCluster adapter   |      | SQLite                |
   | in-memory services    |      | actions / approvals / |
   | fault injection       |      | audit                |
   +-----------------------+      +-----------------------+
```

## Safety model

1. **Risk is assigned by code.** A planner or LLM cannot choose its own risk
   level. The mapping is: `noop` and `enable_circuit_breaker` = low,
   `restart_service` and `scale_service` = medium, `rollback_deployment` = high.
2. **High risk always needs a human.** Even with automatic execution enabled and
   a maximum risk of `high`, a rollback waits for an approved approval record.
3. **Low/medium auto-execution is opt-in.** It happens only when
   `AGENT_AUTO_EXECUTE=true` and the action's risk is at or below
   `AGENT_AUTO_EXECUTE_MAX_RISK`. Otherwise an approval is created.
4. **Dry-run is the default.** `AGENT_DRY_RUN=true` records a simulated result and
   never calls the cluster mutation adapter.
5. **Snapshot before mutation.** Every real action persists a full cluster snapshot
   before it is applied.
6. **Everything is audited.** Proposal, approval request, approval/rejection,
   dry-run, snapshot, execution, failure, and rollback are written to SQLite.
7. **Rollback is explicit.** Only an executed action with a snapshot can be rolled
   back; the snapshot is restored and the rollback is audited.
8. **The LLM has no execution path.** It receives a cause and service state, and
   returns at most an action type plus rationale. Mutation parameters are derived
   by trusted code from cluster state, and LLM-sourced proposals always require
   human approval, even when auto-execution is enabled. The result still passes
   through the risk policy, approval, dry-run, and snapshot gates.
9. **Protected endpoints can require an API key.** Set `AGENT_API_KEY` and send
   `X-API-Key` for `/agent`, `/approvals`, `/actions`, `/audit`, `/ingest`, and
   `/demo` routes. The dashboard has a key field. Docker Compose binds the service
   to loopback by default.
10. **Rollback is scoped.** Restoring an action snapshot only restores the service
    that action changed, so unrelated later changes are not clobbered.
11. **Ingestion is bounded.** Span/metric batches, string fields, attribute maps,
    and the in-memory telemetry buffers all have maximum sizes. Protected routes
    are rate-limited per client, oversized request bodies are rejected, and
    snapshots are excluded from API responses.

## Quick start

Requires Python 3.11+.

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e '.[dev]'
cp .env.example .env
uvicorn self_healing_agent.main:app --reload
```

Open <http://localhost:8000/> for the control room, or
<http://localhost:8000/docs> for the generated OpenAPI UI. If
`AGENT_API_KEY` is set, enter it in the dashboard's API key field.

The dashboard provides:

- cluster/service health cards
- fault injection for latency, errors, CPU saturation, and bad deploys
- one-click agent cycle or analysis-only runs
- ranked root causes with evidence
- pending approvals with approve/reject controls
- executed actions with rollback
- SQLite-backed audit log

Default safety posture is conservative: dry-run on, automatic execution off,
LLM planner off.

## Configuration

The app reads environment variables and an optional `.env` file.

| Variable | Default | Purpose |
| --- | --- | --- |
| `AGENT_ENVIRONMENT` | `development` | Label shown in configuration summaries. |
| `AGENT_DATABASE_PATH` | `data/self_healing.db` | SQLite file for actions, approvals, audit. |
| `AGENT_HOST` | `127.0.0.1` | Bind address for the console runner. |
| `AGENT_PORT` | `8000` | Bind port for the console runner. |
| `AGENT_API_KEY` | unset | When set, protected routes require `X-API-Key`. |
| `AGENT_RATE_LIMIT_PER_MINUTE` | `120` | Per-client limit on protected routes; `0` disables. |
| `AGENT_MAX_BODY_BYTES` | `10000000` | Maximum declared request body size. |
| `AGENT_CORRELATION_WINDOW_SECONDS` | `300` | Default correlation window. |
| `AGENT_DRY_RUN` | `true` | Simulate without mutating the cluster. |
| `AGENT_AUTO_EXECUTE` | `false` | Permit configured low/medium-risk auto execution. |
| `AGENT_AUTO_EXECUTE_MAX_RISK` | `low` | Ceiling for auto execution; high is never auto. |
| `AGENT_LLM_ENABLED` | `false` | Enable the optional LLM proposal path. |
| `OPENAI_API_KEY` | unset | Required with LLM enabled; never logged. |
| `OPENAI_BASE_URL` | `https://api.openai.com/v1` | Any OpenAI-compatible endpoint. |
| `OPENAI_MODEL` | `gpt-4o-mini` | Model name sent to that endpoint. |
| `AGENT_LLM_TIMEOUT_SECONDS` | `10` | LLM request timeout. |

Ready-made profiles live in [`config/`](config/). `.env.example` is the safe
starting point; the demo profile turns dry-run off so approval and rollback can be
observed.

## API

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/` | Redirects to the dashboard. |
| `GET` | `/dashboard` | Browser control room. |
| `GET` | `/healthz` | Liveness and current safety configuration. |
| `POST` | `/ingest/traces` | Ingest spans as `{"spans": [...]}` or a bare list. |
| `POST` | `/ingest/metrics` | Ingest metrics as `{"metrics": [...]}` or a bare list. |
| `POST` | `/agent/analyze` | Correlate and rank causes; no action is proposed. |
| `POST` | `/agent/cycle` | Analyze, plan, and either execute or request approval. |
| `GET` | `/approvals` | List approvals, optionally `?status=pending`. |
| `POST` | `/approvals/{id}/approve` | Approve and execute the linked action. |
| `POST` | `/approvals/{id}/reject` | Reject the linked action. |
| `GET` | `/actions` | List actions, optionally `?status=executed`. |
| `POST` | `/actions/{id}/rollback` | Restore the snapshot for an executed action. |
| `GET` | `/audit` | Newest-first audit records (`limit`, `offset`). |
| `POST` | `/demo/fault` | Inject a demo fault and optionally seed evidence. |
| `GET` | `/demo/services` | Inspect demo cluster state. |

### Ingest examples

```bash
curl -s -X POST http://localhost:8000/ingest/traces \
  -H 'content-type: application/json' \
  -d '{
    "spans": [{
      "trace_id": "trace-demo-1",
      "span_id": "span-root",
      "parent_span_id": null,
      "service": "api-gateway",
      "operation": "GET /checkout",
      "start_time": "2026-12-07T00:00:00Z",
      "duration_ms": 42.5,
      "status": "ok",
      "error": null
    }]
  }'

curl -s -X POST http://localhost:8000/ingest/metrics \
  -H 'content-type: application/json' \
  -d '[{
    "service": "api-gateway",
    "name": "cpu_utilization",
    "value": 0.31,
    "timestamp": "2026-12-07T00:00:00Z",
    "labels": {"env": "demo"}
  }]'
```

### Analyze

```bash
curl -s -X POST http://localhost:8000/agent/analyze | jq
```

The result contains `root_causes` ordered by score. Each cause includes
`cause_type`, `score`, `reasons`, `evidence`, and a `metrics` object with
`upstream_propagation_factor` and `downstream_propagation_factor`.

### Cycle

```bash
curl -s -X POST http://localhost:8000/agent/cycle | jq
```

A cycle returns the analysis, selected cause, planner proposal, action record, and
(if needed) a pending approval.

### Approvals and rollback

```bash
# Approve a pending action.
curl -s -X POST http://localhost:8000/approvals/apr-REPLACE/approve \
  -H 'content-type: application/json' \
  -d '{"decided_by": "on-call", "note": "verified in dashboard"}' | jq

# Restore the snapshot recorded before the action.
curl -s -X POST http://localhost:8000/actions/act-REPLACE/rollback \
  -H 'content-type: application/json' \
  -d '{"actor": "on-call", "note": "rollback after validation"}' | jq

# Inspect the durable safety trail.
curl -s 'http://localhost:8000/audit?limit=50' | jq
```

## Fault-injection demo

Each scenario mutates the in-memory demo cluster and, by default, seeds matching
spans and metrics so the correlation engine has real evidence to rank.

| Scenario | Default service | Expected planner action | Risk |
| --- | --- | --- | --- |
| `latency_spike` | `payment-service` | `enable_circuit_breaker` | low |
| `error_burst` | `inventory-service` | `restart_service` | medium |
| `cpu_saturation` | `search-service` | `scale_service` | medium |
| `bad_deploy` | `notification-service` | `rollback_deployment` | high |

Run the full high-risk flow against a disposable local instance:

```bash
cp config/agent.demo.env.example .env
uvicorn self_healing_agent.main:app --port 8000
```

In another terminal:

```bash
# 1. Inject a bad deployment and reset old demo telemetry.
curl -s -X POST http://localhost:8000/demo/fault \
  -H 'content-type: application/json' \
  -d '{"scenario": "bad_deploy", "reset_telemetry": true}' | jq

# 2. Rank the cause and create an approval-gated rollback.
curl -s -X POST http://localhost:8000/agent/cycle | jq

# 3. Approve the pending ID returned above.
curl -s -X POST http://localhost:8000/approvals/apr-REPLACE/approve \
  -H 'content-type: application/json' \
  -d '{"decided_by": "on-call"}' | jq

# 4. Roll back the executed action to its pre-action snapshot.
curl -s -X POST http://localhost:8000/actions/act-REPLACE/rollback \
  -H 'content-type: application/json' \
  -d '{"actor": "on-call"}' | jq
```

The demo cluster is intentionally in-memory and resets when the process restarts.
SQLite records survive restarts at `AGENT_DATABASE_PATH`.

## Root-cause ranking

Signals are grouped by service in the most recent window:

- **Error rate:** error spans (status or error text) blended with an `error_rate`
  metric when present.
- **p95 latency:** 95th percentile span duration, blended with a latency metric.
- **Saturation:** latest CPU, memory, load, queue, or utilization metric,
  normalised to `[0, 1]`.
- **Deployment signal:** non-zero deployment-change metric.

Dependency edges point caller -> callee. A service's local anomaly is a weighted
combination of its own signals. Caller pressure adds a small blast-radius bonus;
callee pressure subtracts a larger victim penalty. That is why a failing leaf
dependency outranks its noisy callers.

## Testing

Tests use in-memory SQLite and in-memory telemetry. No network or real cluster is
required.

```bash
source .venv/bin/activate
pytest -q
ruff check .
# Optional coverage report:
pytest -q --cov=self_healing_agent --cov-report=term-missing
```

Current result in this repository:

```text
43 passed
All checks passed!
92% statement coverage (pytest-cov)
```

Coverage includes root-cause ranking for all four fault scenarios, high-risk
approval gating, dry-run non-mutation, snapshot rollback, audit persistence, LLM
proposal boundaries, and API smoke tests.

## Docker

```bash
docker compose build
docker compose up
```

Then open <http://localhost:8000/docs>. The compose file defaults to dry-run and
no automatic execution. To run the approval demo in Docker:

```bash
AGENT_DRY_RUN=false docker compose up --build
docker compose down -v   # also removes the persisted demo volume
```

The SQLite database lives in the `agent-data` volume.

## Project layout

```text
self-healing-ops-agent/
├── Dockerfile
├── docker-compose.yml
├── pyproject.toml
├── .env.example
├── config/
│   ├── agent.demo.env.example
│   └── agent.guarded-auto.env.example
├── src/self_healing_agent/
│   ├── api.py            FastAPI routes
│   ├── cluster.py        in-memory cluster adapter + fault injection
│   ├── config.py         environment settings
│   ├── correlation.py    root-cause ranking
│   ├── demo.py           synthetic fault evidence
│   ├── executor.py       approvals, dry-run, snapshots, rollback, audit
│   ├── llm.py            optional OpenAI-compatible planner
│   ├── main.py           ASGI entry point
│   ├── models.py         domain models
│   ├── orchestrator.py   wiring for analyze/cycle
│   ├── planner.py        deterministic planner
│   ├── policy.py         risk and auto-execution policy
│   ├── storage.py        SQLite persistence
│   └── telemetry.py      in-memory telemetry buffer
└── tests/
```

## Limitations and next steps

- The demo adapter is in-memory. A production adapter would call Kubernetes,
  ECS, or a service mesh with idempotency and stronger concurrency controls.
- Telemetry is in-memory and single-process; a production deployment would use
  Kafka/OTLP plus a time-series store.
- SQLite is appropriate for a single agent instance. Use Postgres and row-level
  locking for multiple concurrent agents.
- Approval authentication is intentionally out of scope; put this API behind an
  authenticated control plane before using it on real infrastructure.
- The LLM path is optional and untrusted by design. Tests never call a live model.

No secrets or private user data belong in this repository. Use `.env` locally and
a secret manager in deployment.
