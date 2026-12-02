# RevenueGuard

RevenueGuard receives signed payment webhooks, stores payment events in PostgreSQL, analyzes them asynchronously with Celery and Redis, and exposes persistent anomaly alerts through a REST API.

Risk scores are configurable heuristic indicators. They are not calibrated probabilities of fraud.

## Features

- HMAC-SHA256 webhook validation and idempotent event persistence.
- Asynchronous transaction processing through Celery with Redis as the broker.
- Currency-specific large transaction detection.
- Gateway failure-rate spikes over a 15-minute window.
- Transaction volume spikes against the preceding 24-hour average, normalized to a 15-minute interval.
- Repeated failures for the same transaction identifier over a 60-minute window.
- Explainable scores from 0 to 100 with LOW, MEDIUM, HIGH, and CRITICAL severity.
- Deduplicated alerts and APIs for filtering, status updates, and statistics.
- A seeded mock transaction generator and a synthetic benchmark.

## Processing flow

```mermaid
flowchart TD
    A[Payment provider or mock sender] --> B[Signed FastAPI webhook]
    B --> C[Validate and persist event]
    C --> D[Queue event ID in Redis]
    D --> E[Celery worker]
    E --> F[Detection rules and heuristic score]
    F --> G[Persist deduplicated alert in PostgreSQL]
    G --> H[Alert management API]
```

The webhook commits the transaction before it queues work. If the broker is unavailable, the endpoint returns HTTP 503. A provider retry can enqueue the already-persisted event without creating another transaction.

## Technology

Python 3.13, FastAPI, Pydantic, SQLAlchemy, Alembic, PostgreSQL, Redis, Celery, and Pytest.

## Repository layout

| Path | Purpose |
| --- | --- |
| `backend/app/api/routes` | Webhook and alert endpoints |
| `backend/app/detection` | Independent detection rules, engine, and scoring |
| `backend/app/models` | SQLAlchemy transaction and alert models |
| `backend/app/services` | Persistence and alert queries |
| `backend/app/workers` | Celery app and payment-event task |
| `migrations/versions` | Alembic schema history |
| `mock` | Synthetic event generator and benchmark |
| `tests` | Unit, API, SQLite integration, and webhook-to-alert tests |

## Windows setup

Run these commands from the repository directory in PowerShell:

```powershell
Copy-Item .env.example .env
notepad .env
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
```

Set a private random `WEBHOOK_SECRET` in `.env` before sending mock events. Keep `.env` out of Git. For local development, the example PostgreSQL credentials match the Compose defaults. If you change the database password, update both `POSTGRES_PASSWORD` and `DATABASE_URL` in `.env`.

Start PostgreSQL and Redis:

```powershell
docker compose up -d
docker compose ps
docker compose exec postgres pg_isready -U revenueguard -d revenueguard
docker compose exec redis redis-cli ping
```

If ports 5432 or 6379 are already in use, choose alternate published ports before starting Compose:

```powershell
$env:POSTGRES_PUBLISHED_PORT = "5433"
$env:REDIS_PUBLISHED_PORT = "6380"
docker compose up -d
```

Update `DATABASE_URL` and `REDIS_URL` in `.env` to use those alternate host ports. The optional port variables can also be set in `.env` for repeatable use.

Apply and inspect migrations:

```powershell
python -m alembic upgrade head
python -m alembic heads
python -m alembic current
```

## Start the API and worker

Use separate PowerShell terminals, with the virtual environment activated in each.

API:

```powershell
uvicorn backend.app.main:app --reload
```

Celery worker:

```powershell
celery -A backend.app.workers.celery_app:celery_app worker --pool=solo --loglevel=info
```

The API health endpoints are `/health` and `/health/db`. Interactive API docs are at `http://127.0.0.1:8000/docs`; the OpenAPI document is at `/openapi.json`.

## Generate mock payments

The generator reads `WEBHOOK_SECRET` from the process environment or the repository `.env` file. It signs every event using the webhook protocol and sends to `http://127.0.0.1:8000/api/v1/webhooks/payment` by default.

Normal succeeded, failed, and pending traffic:

```powershell
python -m mock.stream_transactions --scenario normal --count 20 --seed 42 --rate 5
```

Normal traffic with 5% large payments:

```powershell
python -m mock.stream_transactions --scenario normal --count 100 --seed 42 --anomaly-rate 0.05 --rate 5
```

Trigger individual detection scenarios:

```powershell
python -m mock.stream_transactions --scenario large_payment --count 10 --seed 42 --rate 5
python -m mock.stream_transactions --scenario failure_burst --count 18 --seed 42 --rate 5
python -m mock.stream_transactions --scenario volume_spike --count 25 --seed 42 --rate 5
python -m mock.stream_transactions --scenario repeated_failures --count 10 --seed 42 --rate 5
python -m mock.stream_transactions --scenario mixed --count 30 --seed 42 --rate 5
```

Generated events include a `scenario` label. The seeded random choices and generated IDs are reproducible for a fixed seed and base timestamp. `--rate` sets the target request pacing in events per second; actual throughput also depends on HTTP and worker latency. `--anomaly-rate` applies to the `normal` scenario and controls only the share of large-payment events.

## Alert APIs

| Method | Endpoint | Notes |
| --- | --- | --- |
| `GET` | `/api/v1/alerts` | Filter with `severity`, `status`, `date_from`, `date_to`; paginate with `offset` and `limit` |
| `GET` | `/api/v1/alerts/{alert_id}` | Retrieve alert details |
| `PATCH` | `/api/v1/alerts/{alert_id}` | Set `OPEN`, `ACKNOWLEDGED`, or `RESOLVED` |
| `GET` | `/api/v1/alerts/stats` | Aggregate counts by status, severity, and rule |

Example PowerShell requests:

```powershell
Invoke-RestMethod "http://127.0.0.1:8000/api/v1/alerts?severity=CRITICAL&status=OPEN&limit=20"
Invoke-RestMethod "http://127.0.0.1:8000/api/v1/alerts/stats"
$alert = (Invoke-RestMethod "http://127.0.0.1:8000/api/v1/alerts?limit=1").alerts[0]
Invoke-RestMethod -Method Patch -Uri "http://127.0.0.1:8000/api/v1/alerts/$($alert.id)" -ContentType "application/json" -Body '{"status":"ACKNOWLEDGED"}'
```

## Tests and benchmark

```powershell
python -m pip check
python -m pytest tests -v
python -m mock.benchmark
```

The automated suite uses an isolated SQLite database and executes Celery tasks inline for deterministic end-to-end tests. The release verification also runs the API, PostgreSQL, Redis, and a Celery worker together; those live checks are recorded in `PHASE2_PROGRESS.md`.

The included synthetic benchmark evaluates 1,000 rule-engine calls and a labeled set of 100 normal plus 50 large-payment examples. Its precision, recall, and false-positive rate only describe that constructed dataset. They do not establish real-world fraud-detection accuracy. Detection latency excludes database, queue, and network time.

## Limitations

- Currency thresholds are rule-based defaults and do not convert between currencies.
- Volume detection uses a 24-hour historical rate normalized to the configured 15-minute observation window and requires at least five historical samples.
- Repeated-failure grouping uses the existing `transaction_id` as the stable payment identifier; the schema has no customer identifier.
- Detection weights and windows are configurable in `DetectionConfig` in code. There is no dashboard or production payment-provider integration.
- Synthetic evaluation is not representative of real fraud distributions.
