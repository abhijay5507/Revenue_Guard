# RevenueGuard

RevenueGuard is a real-time payment monitoring backend. It validates signed payment webhooks, stores events in PostgreSQL, evaluates transactions with a trained Isolation Forest in a Celery worker, and exposes persistent alerts through a REST API.

The unsupervised model flags transactions that differ from its synthetic normal training data. Scores and benchmark results are not calibrated fraud probabilities or evidence of production fraud accuracy.

## Features

- HMAC-SHA256 webhook verification and idempotent event persistence.
- Asynchronous event processing through Celery with Redis as the broker.
- Offline Isolation Forest training with a reproducible synthetic normal dataset and persisted feature baselines.
- Shared deterministic feature extraction at training and inference time.
- Single-pass `score_samples` inference with held-out reference-score calibration.
- Per-alert feature-level explainability (`top_contributors` and robust z-score deviation summaries).
- Deduplicated persistent alerts with human-in-the-loop feedback labeling (`true_positive`, `false_positive`, `unsure`).
- Multi-model experiment suite comparing `ZScoreBaseline`, `IsolationForest`, `LocalOutlierFactor`, `OneClassSVM`, and an IF+LOF ensemble.
- PSI and two-sample Kolmogorov–Smirnov drift monitoring for features and anomaly scores.
- Synthetic scenario generation and a benchmark with confusion matrix, precision, recall, F1, false-positive rate, ROC-AUC, PR-AUC, per-scenario breakdown, latency percentiles (`p50`/`p95`/`p99`), and throughput.

## Technology stack

| Technology | Use |
| --- | --- |
| Python 3.13 | Application and tooling runtime |
| FastAPI and Uvicorn | HTTP API and ASGI server |
| Pydantic | Webhook validation and API schemas |
| SQLAlchemy and Alembic | PostgreSQL ORM, sessions, and schema history |
| PostgreSQL | Durable transaction and alert storage |
| Celery and Redis | Asynchronous processing and task broker |
| scikit-learn | Isolation Forest and feature preprocessing |
| NumPy, SciPy, and joblib | Model arrays, scientific routines, and trusted local artifact persistence |
| Pytest and Ruff | Automated tests and linting |
| Docker Compose | Local PostgreSQL and Redis services |

Docker Compose starts PostgreSQL and Redis. FastAPI and Celery run as local Python processes during development.

## Architecture

```mermaid
flowchart LR
    P[Payment provider or mock sender] -->|Signed event| A[FastAPI webhook]
    A -->|Validate and commit| D[(PostgreSQL)]
    A -->|Queue event id| R[(Redis)]
    R --> C[Celery worker]
    C -->|Load transaction and prior history| D
    C --> F[Shared feature extraction]
    F --> I[Cached Isolation Forest inference]
    I --> S[Calibrated score and severity]
    S -->|Anomalies only| D
    U[Operator or client] --> API[Alert management API]
    API --> D
```

The webhook validates the signature against the exact request body, validates the payment event, and commits the transaction before queuing the event id. If queue submission fails, a provider retry can enqueue the already-persisted event without creating another transaction. The worker reads only historical records with an `occurred_at` earlier than the target event, computes features, evaluates the loaded model, and persists an alert when `IsolationForest.predict` returns `-1`. Database uniqueness and event-based fingerprints preserve alert idempotency. Model training never occurs in an API request or Celery task.

## Model and features

RevenueGuard uses scikit-learn's `IsolationForest` as its primary detector. The model is trained offline on synthetic normal events. It is unsupervised: training does not use fraud labels or the event's scenario label. `event_id`, `transaction_id`, and scenario labels are excluded from model input.

The shared feature extractor produces:

- Log-scaled amount and amount relative to the historical median for its currency.
- Cyclical hour and weekday values.
- Recent gateway transaction count, failure rate, and amount volume.
- Current 15-minute gateway volume relative to its preceding 24-hour baseline.
- Repeated failure count for the transaction identifier.
- Current failure and pending status indicators.
- Payment gateway, one-hot encoded with safe handling for unseen gateway names.

Browser, country, and provider error code are not currently model features. Currency affects the historical amount normalization and fallback baseline. The feature names and order are stored in the artifact and checked at load time.

The model's decision is computed from a single `score_samples` tree-traversal pass: `decision_score = raw_score - offset_`, flagging anomalies when `decision_score < 0` (mathematically identical to `IsolationForest.predict` and `decision_function`, ~3× faster than calling all three separately). `score_samples` returns a raw ranking score where lower values are more abnormal. A 0–100 risk score is derived from the empirical lower-tail rank against a separate held-out normal reference set; it is not a probability. Alert decisions are clamped to scores of at least 75, while non-alert decisions are capped at 74. Existing LOW, MEDIUM, HIGH, and CRITICAL severity mapping is retained.

Training also persists robust per-feature baseline statistics (`median`, `IQR`, `MAD`, `p05`/`p95`/`p99`, and quantile histogram edges) and held-out `reference_features` inside the artifact. At inference time, each anomaly alert includes `top_contributors` and a human-readable `explanation_summary` ranking numeric features by robust z-score deviation (near-constant baseline features are skipped to avoid noisy scores).

Model parameters currently use a fixed seed and 7% contamination by default. Adjust the contamination setting only after evaluating the trade-off between false positives and missed anomalies on data relevant to the intended deployment.

## Repository layout

```text
backend/app/api/routes/       Webhook, alert, and ML observability endpoints
backend/app/detection/        Features, model loading/inference, explainability, drift, experiments, schemas, and training
backend/app/models/           Transaction and alert SQLAlchemy models
backend/app/services/         Transaction persistence, alert queries, and feedback labeling
backend/app/workers/          Celery configuration and event processing task
migrations/                   Alembic environment and schema history
mock/                         Synthetic event generator and upgraded benchmark
tests/                        Unit, integration, model, ML upgrade, and end-to-end tests
artifacts/                    Locally trained model, metadata, and experiment reports (ignored by Git)
```

## Requirements and setup

- Python 3.13
- Docker Desktop with Docker Compose
- Git

In Windows PowerShell, run these commands from the repository directory:

```powershell
Copy-Item .env.example .env
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
```

Set `WEBHOOK_SECRET` in `.env` to a private random value. Do not commit `.env`. The sample database credentials are for local development; keep the Compose settings and `DATABASE_URL` consistent if you change the password or port.

Start PostgreSQL and Redis and confirm their status:

```powershell
docker compose up -d
docker compose ps
docker compose exec postgres pg_isready -U revenueguard -d revenueguard
docker compose exec redis redis-cli ping
```

Compose publishes PostgreSQL on host port 5432 and Redis on 6379 by default. If those ports are occupied, set `POSTGRES_PUBLISHED_PORT` and `REDIS_PUBLISHED_PORT` in `.env` and update the corresponding host ports in `DATABASE_URL` and `REDIS_URL`.

Apply the schema:

```powershell
python -m alembic upgrade head
python -m alembic heads
python -m alembic current
```

The current schema head is `0002_alerts`. The ML upgrade does not add a table or migration.

## Train and evaluate the model

Training is an explicit offline step. Run it after installing dependencies and before starting a worker that will process events:

```powershell
python -m backend.app.detection.train --records 3000 --seed 42 --contamination 0.07
```

This creates `artifacts/isolation_forest.joblib` and `artifacts/isolation_forest.json`. The binary artifact contains the fitted preprocessing pipeline, model, feature schema, and held-out calibration scores. The JSON sidecar records model/version, scikit-learn version, training time, record counts, seed, feature names, contamination, threshold, and calibration method. Artifacts are ignored by Git; train locally or provision a trusted artifact before worker startup. If the file is missing or incompatible, processing fails clearly and does not train a replacement.

Evaluate using a separate deterministic synthetic set and a different seed:

```powershell
python -m mock.benchmark
```

The benchmark includes normal, large payment, failure burst, volume spike, and repeated failure examples. It reports confusion matrix, precision, recall, F1, false-positive rate, ROC-AUC, PR-AUC (Average Precision), per-scenario breakdown, latency percentiles (`mean`, `p50`, `p95`, `p99`), throughput, and a sample feature explanation.

Run the multi-model experiment suite to compare `ZScoreBaseline`, `IsolationForest`, `LocalOutlierFactor`, `OneClassSVM`, and an IF+LOF ensemble on the same split:

```powershell
python -m backend.app.detection.experiments --train-records 1500 --eval-seed 2025
```

This saves a structured JSON report to `artifacts/experiments/latest_benchmark.json` (served by `GET /api/v1/ml/experiments`). Latest synthetic comparison:

| Model | Precision | Recall | F1 | FPR | ROC-AUC | PR-AUC | ms/evt |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `zscore_baseline` | 100.00% | 17.50% | 29.79% | 0.00% | 0.5875 | 0.6250 | 0.0044 |
| `isolation_forest` | 88.51% | 64.17% | 74.40% | 10.00% | 0.9315 | 0.8998 | 0.0493 |
| `local_outlier_factor` | 94.49% | 100.00% | 97.17% | 7.00% | 1.0000 | 1.0000 | 0.0500 |
| `one_class_svm` | 91.60% | 100.00% | 95.62% | 11.00% | 1.0000 | 1.0000 | 0.0131 |
| `ensemble_if_lof` | 91.60% | 100.00% | 95.62% | 11.00% | 0.9677 | 0.9592 | 0.0993 |

Metrics characterize only this synthetic dataset and are not production accuracy estimates.

## Run the API and Celery worker

Activate the virtual environment in each PowerShell terminal. Start the API:

```powershell
uvicorn backend.app.main:app --reload
```

In another terminal, start the worker after training the model:

```powershell
celery -A backend.app.workers.celery_app:celery_app worker --pool=solo --loglevel=info
```

The API listens at `http://127.0.0.1:8000`. Health endpoints are `/health` and `/health/db`; interactive documentation is at `/docs` and OpenAPI JSON is at `/openapi.json`.

## Send synthetic payment events

The mock generator reads `WEBHOOK_SECRET` from the process environment or `.env`, signs each request, and submits to the local webhook:

```powershell
python -m mock.stream_transactions --scenario normal --count 20 --seed 42 --rate 5
python -m mock.stream_transactions --scenario large_payment --count 10 --seed 42 --rate 5
python -m mock.stream_transactions --scenario failure_burst --count 18 --seed 42 --rate 5
python -m mock.stream_transactions --scenario volume_spike --count 25 --seed 42 --rate 5
python -m mock.stream_transactions --scenario repeated_failures --count 10 --seed 42 --rate 5
python -m mock.stream_transactions --scenario mixed --count 30 --seed 42 --rate 5
```

`--rate` sets target request pacing in events per second. `--seed` makes generated choices reproducible. The `normal` scenario also accepts `--anomaly-rate` to inject a fraction of large payments. Event IDs and labels help evaluation; scenario labels are never used in model feature extraction.

## Webhook contract

Send a JSON object to `POST /api/v1/webhooks/payment` with `X-RevenueGuard-Signature` set to the HMAC-SHA256 hex digest of the exact request body, using `WEBHOOK_SECRET`. A `sha256=` prefix is also accepted.

Required fields are `event_id`, `transaction_id`, `event_type`, timezone-aware `occurred_at`, decimal `amount`, three-letter `currency`, `status` (`succeeded`, `failed`, or `pending`), and `gateway`. Optional fields include `browser`, `country`, and `error_code`; additional provider fields are retained in the raw payload.

## Alert and ML observability API

| Method | Path | Behavior |
| --- | --- | --- |
| GET | `/api/v1/alerts` | List alerts with optional severity, status, and date filters; `offset` and `limit` pagination |
| GET | `/api/v1/alerts/{alert_id}` | Retrieve an alert (including `top_contributors` and `explanation_summary`) |
| PATCH | `/api/v1/alerts/{alert_id}` | Set `OPEN`, `ACKNOWLEDGED`, or `RESOLVED` status |
| POST | `/api/v1/alerts/{alert_id}/feedback` | Label an alert as `true_positive`, `false_positive`, or `unsure` with optional note |
| GET | `/api/v1/alerts/stats` | Counts by status, severity, and detection code |
| GET | `/api/v1/ml/model` | Active model metadata, feature schema, and baseline availability |
| GET | `/api/v1/ml/drift` | PSI and KS-test drift report for recent alert features and anomaly scores |
| GET | `/api/v1/ml/feedback/summary` | Operator feedback counts and empirical precision |
| GET | `/api/v1/ml/experiments` | Latest saved multi-model benchmark report |

PowerShell examples:

```powershell
Invoke-RestMethod "http://127.0.0.1:8000/api/v1/alerts?status=OPEN&limit=20"
Invoke-RestMethod "http://127.0.0.1:8000/api/v1/alerts/stats"
Invoke-RestMethod "http://127.0.0.1:8000/api/v1/ml/model"
Invoke-RestMethod "http://127.0.0.1:8000/api/v1/ml/drift"
Invoke-RestMethod "http://127.0.0.1:8000/api/v1/ml/feedback/summary"
$alert = (Invoke-RestMethod "http://127.0.0.1:8000/api/v1/alerts?limit=1").alerts[0]
Invoke-RestMethod -Method Patch -Uri "http://127.0.0.1:8000/api/v1/alerts/$($alert.id)" -ContentType "application/json" -Body '{"status":"ACKNOWLEDGED"}'
Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8000/api/v1/alerts/$($alert.id)/feedback" -ContentType "application/json" -Body '{"label":"true_positive","note":"Confirmed failure burst"}'
```

## Tests and code quality

```powershell
python -m pip check
python -m pytest tests -v
ruff check backend mock migrations tests
```

The test fixture trains a real deterministic Isolation Forest artifact in a temporary directory. It does not stub model predictions. Database and API tests use an isolated SQLite database; the production architecture still uses PostgreSQL, Redis, FastAPI, and Celery.

## Security and limitations

- Use a strong private webhook secret and protect `.env`.
- Only load locally trusted joblib artifacts. Joblib files can execute code when deserialized; do not load artifacts from untrusted sources.
- Alert management endpoints currently have no authentication or authorization. Restrict network access before exposing the API.
- Scores are heuristic anomaly rankings, not fraud probabilities. Synthetic results do not represent live transaction distributions.
- Model performance depends on representative normal training data, feature distributions, and contamination tuning. Current synthetic tests include false positives and missed anomaly examples.
- Currency normalization uses each currency's historical baseline and does not convert currencies.
- Repeated failure counts use `transaction_id`; no customer identifier is required or added.
- The service does not execute payments or automatically block transactions.

## Planned next steps

- Integrate a real-world public payment/fraud dataset alongside the synthetic generator for non-circular evaluation.
- Upgrade and retrain the active detector (e.g., supervised/hybrid LightGBM/XGBoost or tuned `LocalOutlierFactor`/ensemble) based on benchmark and operator-feedback results.
- Expand feature engineering to leverage `error_code`, `country`, and `browser` signals.
- Add authentication/authorization for alert and ML observability endpoints before any shared deployment.

