# RevenueGuard

RevenueGuard is a real-time payment monitoring backend. It accepts signed payment events, stores them in PostgreSQL, evaluates them asynchronously for unusual patterns, and provides an API for investigating and managing alerts.

Risk scores are explainable heuristic indicators. They are not calibrated fraud probabilities and should not be used alone to approve or reject payments.

## What it does

- Verifies webhook signatures using HMAC-SHA256 and a shared secret.
- Validates payment events and stores each provider event idempotently.
- Queues processing through Celery and Redis after the database transaction is committed.
- Detects large payments, gateway failure spikes, transaction volume spikes, and repeated failures.
- Calculates a 0–100 risk score, severity, and reasons for each triggered rule.
- Persists alerts with fingerprints to prevent duplicates and exposes alert query and status APIs.
- Generates reproducible synthetic payment scenarios for local demonstrations and evaluation.

## Technology stack

| Technology | Use |
| --- | --- |
| Python 3.13 | Application and tooling runtime |
| FastAPI and Uvicorn | HTTP API and ASGI server |
| Pydantic | Webhook validation and API schemas |
| SQLAlchemy | Database models, sessions, and queries |
| PostgreSQL | Durable transaction and alert storage |
| Alembic | Versioned database schema migrations |
| Celery | Asynchronous payment event processing |
| Redis | Celery task broker |
| Pytest | Unit, integration, API, and end-to-end tests |
| Docker Compose | Local PostgreSQL and Redis services |

Docker Compose starts PostgreSQL and Redis. The FastAPI application and Celery worker run as local Python processes during development.

## Architecture

```mermaid
flowchart LR
    P[Payment provider or mock generator] -->|Signed HTTP event| A[FastAPI webhook]
    A -->|Validate and commit| D[(PostgreSQL)]
    A -->|Queue event id| R[(Redis)]
    R --> C[Celery worker]
    C -->|Load history| D
    C --> E[Detection engine and risk scoring]
    E -->|Persist fingerprinted alerts| D
    U[Operator or client] -->|List, inspect, update| API[Alert API]
    API --> D
```

The webhook validates the signature against the exact request body, validates the event, and commits the transaction before submitting a task. Duplicate event ids do not create duplicate transaction rows. If queue submission fails after persistence, the endpoint responds with an error; a provider retry can enqueue the existing event again. The worker loads historical records, evaluates the rules, calculates a score, and stores any alerts. Fingerprints and a database uniqueness constraint protect alert persistence from concurrent duplicate task execution.

## Detection and scoring

The default rules are configured in `backend/app/detection/rules.py`:

| Rule | Default behavior |
| --- | --- |
| Large transaction | Currency-specific thresholds (USD 5,000; EUR 4,500; GBP 4,000; INR 400,000; fallback USD-equivalent 5,000) |
| Payment failure spike | At least 10 distinct transaction ids and a failure rate of 50% or higher per gateway over 15 minutes |
| Transaction volume spike | Current 15-minute gateway volume compared with the prior 24-hour rate, normalized to 15 minutes; requires 5 historical samples and at least 3x baseline |
| Repeated failures | At least 3 failed events associated with the same transaction id over 60 minutes |

Rules include observation values and human-readable reasons in their results. Triggered rule weights are added once per rule code and capped at 100. Severity is mapped from the resulting score as LOW (0–25), MEDIUM (over 25–50), HIGH (over 50–75), or CRITICAL (over 75). Thresholds and weights can be adjusted through `DetectionConfig` and `ScoringConfig` in code; they are not currently environment settings.

## Repository layout

```text
backend/app/api/routes/   Webhook and alert endpoints
backend/app/core/         Environment-backed application settings
backend/app/db/           SQLAlchemy base and database sessions
backend/app/detection/    Detection rules, engine, schemas, and scoring
backend/app/models/       Transaction and alert database models
backend/app/schemas/      Incoming event and API response schemas
backend/app/security/     Webhook signature verification
backend/app/services/     Transaction persistence and alert queries
backend/app/workers/      Celery configuration and processing task
migrations/               Alembic environment and schema revisions
mock/                     Scenario generator and synthetic benchmark
tests/                    Automated test suite
```

## Requirements

- Python 3.13
- Docker Desktop with Docker Compose
- Git

The API and worker run on the host; Docker Compose provides PostgreSQL and Redis. The API documentation is served by FastAPI at `/docs` and `/openapi.json`.

## Local setup on Windows PowerShell

Run from the repository directory:

```powershell
Copy-Item .env.example .env
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
```

Edit `.env` and set `WEBHOOK_SECRET` to a private random value. Keep `.env` out of version control. The example database credentials are for local development only. If you change the database password or port, update `DATABASE_URL` to match.

Start the infrastructure and confirm it is ready:

```powershell
docker compose up -d
docker compose ps
docker compose exec postgres pg_isready -U revenueguard -d revenueguard
docker compose exec redis redis-cli ping
```

Compose publishes PostgreSQL on port 5432 and Redis on port 6379 by default. If either host port is occupied, configure alternate ports in `.env` before starting Compose. For example, set `POSTGRES_PUBLISHED_PORT=5433` and `REDIS_PUBLISHED_PORT=6380`, then set the host ports in `DATABASE_URL` and `REDIS_URL` to 5433 and 6380 respectively.

Apply the schema and check its state:

```powershell
python -m alembic upgrade head
python -m alembic heads
python -m alembic current
```

The current migration head is `0002_alerts`. Migrations are additive version history; avoid deleting or resetting the local database if it contains data you need.

## Run the application

Activate the virtual environment in each terminal. Start the API in one PowerShell window:

```powershell
uvicorn backend.app.main:app --reload
```

Start a Celery worker in another window:

```powershell
celery -A backend.app.workers.celery_app:celery_app worker --pool=solo --loglevel=info
```

The `solo` pool works well for local Windows development. The API listens at `http://127.0.0.1:8000`. Health checks are `GET /health` and `GET /health/db`. Interactive documentation is at `http://127.0.0.1:8000/docs`.

## Webhook contract

Send a JSON object to `POST /api/v1/webhooks/payment` with the signature in `X-RevenueGuard-Signature`. The signature is the lowercase hexadecimal HMAC-SHA256 of the exact raw request body using `WEBHOOK_SECRET`; it may be sent as the hex digest or as `sha256=<hex digest>`.

Required event fields:

| Field | Meaning |
| --- | --- |
| `event_id` | Unique provider event identifier used for idempotency |
| `transaction_id` | Payment identifier used to group repeated failures |
| `event_type` | Provider event type |
| `occurred_at` | Timezone-aware ISO 8601 timestamp |
| `amount` | Non-negative decimal amount with up to 4 decimal places |
| `currency` | Three-letter alphabetic currency code |
| `status` | `succeeded`, `failed`, or `pending` |
| `gateway` | Payment gateway name |

Optional fields include `browser`, `country`, and `error_code`. Additional provider properties are accepted and retained in the raw payload. The mock generator signs requests correctly; see below for sample commands.

## Generate synthetic payments

The generator loads `WEBHOOK_SECRET` from the process environment or `.env`, signs each request, and submits to the local API. Examples:

```powershell
python -m mock.stream_transactions --scenario normal --count 20 --seed 42 --rate 5
python -m mock.stream_transactions --scenario large_payment --count 10 --seed 42 --rate 5
python -m mock.stream_transactions --scenario failure_burst --count 18 --seed 42 --rate 5
python -m mock.stream_transactions --scenario volume_spike --count 25 --seed 42 --rate 5
python -m mock.stream_transactions --scenario repeated_failures --count 10 --seed 42 --rate 5
python -m mock.stream_transactions --scenario mixed --count 30 --seed 42 --rate 5
```

`--rate` controls target event pacing in events per second. `--seed` makes random choices reproducible. The `normal` scenario supports `--anomaly-rate` to inject a chosen fraction of large-payment examples. Scenario labels are included in generated events for evaluation. The volume-spike scenario includes normal history before its burst.

## Alert API

All endpoints are under `/api/v1/alerts`:

| Method | Path | Behavior |
| --- | --- | --- |
| GET | `/api/v1/alerts` | List alerts; optional `severity`, `status`, `date_from`, and `date_to` filters; `offset` and `limit` pagination |
| GET | `/api/v1/alerts/{alert_id}` | Return one alert |
| PATCH | `/api/v1/alerts/{alert_id}` | Set status to `OPEN`, `ACKNOWLEDGED`, or `RESOLVED` |
| GET | `/api/v1/alerts/stats` | Counts grouped by alert status, severity, and rule |

PowerShell examples:

```powershell
Invoke-RestMethod "http://127.0.0.1:8000/api/v1/alerts?status=OPEN&limit=20"
Invoke-RestMethod "http://127.0.0.1:8000/api/v1/alerts/stats"
$alert = (Invoke-RestMethod "http://127.0.0.1:8000/api/v1/alerts?limit=1").alerts[0]
Invoke-RestMethod -Method Patch -Uri "http://127.0.0.1:8000/api/v1/alerts/$($alert.id)" -ContentType "application/json" -Body '{"status":"ACKNOWLEDGED"}'
```

## Tests and synthetic evaluation

```powershell
python -m pip check
python -m pytest tests -v
python -m mock.benchmark
```

The tests use an isolated SQLite database and run the Celery task inline for deterministic coverage. They include detection rules, scoring, webhook signature and duplicate handling, alert APIs and persistence, migrations, and end-to-end event-to-alert flows. For local infrastructure verification, run the Compose services, apply migrations, start the API and worker, and send events with the mock generator.

The benchmark measures rule-engine execution time and evaluates a small labeled synthetic set. Its precision, recall, and false-positive rate describe only that constructed data. Detection execution time excludes database, task-queue, and network latency; benchmark results do not predict production performance or fraud accuracy.

## Security and operational notes

- Use a strong private webhook secret and protect `.env`.
- Webhook signatures use constant-time comparison and are checked before payload validation or persistence.
- The alert management API currently has no authentication or authorization. Keep it on a trusted development network; add an access-control layer before exposing it publicly.
- This backend does not call payment gateways, execute payments, or automatically block transactions.
- Keep database credentials and port settings consistent between Compose and `DATABASE_URL`.
- Persistent Compose volumes retain local database and Redis data. `docker compose down -v` deletes those volumes and should only be used when that data is disposable.

## Current limitations

- Detection thresholds and risk weights are code-configured, not loaded from a dashboard or runtime policy service.
- Large-payment thresholds are currency-specific but amounts are not converted between currencies.
- Repeated-failure detection uses `transaction_id` because the event schema has no customer identifier.
- The volume rule compares the current observation window with a normalized prior 24-hour count, and requires at least five historical transaction samples.
- Synthetic data is useful for demonstrations and regression checks, but does not represent live payment distributions.
