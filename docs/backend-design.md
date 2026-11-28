# Carvet Backend Design

Status: agreed design, not yet implemented. Date: 2026-11-28.
This document is the plan of record. We do not use an issue tracker, so changes to the plan go here.

## 1. Intent

Carvet predicts a car's combined fuel consumption (L/100 km) and CO2 (g/km) from 7 specs, using the
XGBoost pipeline trained in the DATA440 notebook (`03-carvet-notebook`). The backend serves that
model to the React frontend (`carvet-frontend`, Cloudflare Workers), lets users find a real vehicle
by make and model even with typos, and records enough data to monitor the model. That monitoring,
and the security and privacy design, are evidence for the ARTI409 Phase 3 report (see section 13).

It is a SAIT team course project with a small team, so every choice below is the simplest option
that meets the constraints.

### Goals
- Serve exactly the DATA440 model, with the same predictions as the notebook.
- Reject bad input with a clear 422 instead of silently predicting.
- Typo-tolerant car search that prefills the 7 inputs with exact, valid values.
- Nothing publicly reachable except through the frontend's Worker.
- Prediction logging, metrics, and a small dashboard for monitoring and drift checks.
- Easy rollback to a previous model version.

### Non-goals
- Retraining, or any training code, in the backend.
- Predicting City or Highway consumption (the model predicts Combined only).
- User accounts, sessions, or user feedback collection.
- Alerting or uptime monitoring (nobody is paged; see section 10).
- Prometheus, Grafana, Kubernetes, a search engine, or a separate cache.

### Anti-goals (would be a failure even if it "works")
- `/predict` returns a number for an unknown or miscased category, or a year outside 1995 to 2026.
- Search auto-corrects silently, or `/predict` accepts fuzzy input.
- The API loads any model file that does not match its pinned SHA-256.
- Predictions drift from the notebook because of a library upgrade.
- Logs contain personal data (IP addresses, user agents, identifiers).

## 2. Hard constraints

1. Only load `.joblib` files produced by our notebook. Verify SHA-256 before `joblib.load`. Never accept a model from a request or upload.
2. Validate inputs against the fitted encoder's categories and the training numeric ranges before predicting. Unknown or miscased values get 422. Fuzzy matching only in `/search`.
3. Set XGBoost `n_jobs=1` after loading.
4. Same results as DATA440. Nothing is retrained.
5. Python 3.14, scikit-learn 1.9.1, XGBoost 3.4.1, pandas 3.1.1, numpy 2.5.5 (the notebook lock also has scipy 1.18.1 and joblib 1.6.0, which we pin too).

Reference check: `2026, Toyota, "Sport utility vehicle: Small", 2.5, 4, "AV", "X"` gives **5.83 L/100 km** and **134 g/km**.

## 3. Current state (reviewed 2026-11-27)

The repo is the bare `fastapi new` scaffold: `main.py` with `GET /` returning Hello World,
`pyproject.toml` with `fastapi[standard]>=0.165.0`, `requires-python >=3.11`, `uv.lock`, a README
that suggests FastAPI Cloud. No model loading, config, database, or tests.

Facts found during review that shaped this design:
- The notebook drops `Model` **before** deduplicating (cells 81 and 85): 29,215 raw rows become 25,822. So the "cleaned dataset" has no `Model` column, and the notebook never saves any dataset. Search needs a new export (section 6.3).
- The shipped model is `final_model`, refit on all 25,822 rows (cell 156). The published test metrics come from `best_model` (80% train). The model card must say so.
- Because `final_model` was fit on all rows, its fitted MinMaxScaler and OneHotEncoder hold the full training ranges and categories (Make 56, Vehicle class 17, Transmission 30, Fuel type 5 values).
- The current model file hash matches `f18867f9...9d65` (the DATA440 model), and the notebook's `uv.lock` matches the required library versions. The notebook will be re-run to produce the export files, so the pinned hash is the one recorded by that run, after an equivalence check against this file (section 15).
- The frontend does not call any backend yet. It uses bundled `cars.json` (mockup data, 2021 to 2026 only, 4,956 rows) and `stats.json`. It is a static-assets-only Worker (`ssr: false`, prerendered).
- The frontend's `Prediction` type expects `city` and `hwy`, which the model cannot provide.
- Per-fuel test MAE: D 0.39, X 0.43, Z 0.45, **E 0.57**, N 0.66 (5 test rows). E has 1,104 raw rows, so it is less accurate but not low-data.
- Time-based check (train ≤2023, test 2024 to 2026): RMSE 0.888, compared with 0.631 on the random split.

## 4. Approaches considered (per decision)

| Decision | Options considered | Picked | Why |
|---|---|---|---|
| Where model files live | A: in this repo, built into the image. B: mounted volume, hash pinned in repo | **A** | Git review protects file and hash together. Every image contains all versions, so rollback is an env var change. B saves little because a new hash still needs a commit. |
| Predict City/Highway | A: drop from frontend. B: estimate in frontend. C: train new models | **A** | Only show what the model predicts. C breaks "no retraining". |
| Who produces the search CSV | Notebook export cell, or backend script rebuilding from raw CSVs | **Notebook** | Cleaning stays in one place. The backend only loads files the notebook produced. |
| Where search data lives | Memory only, memory + MySQL copy, MySQL only | **Memory only** | MySQL cannot match typos, so rows would be loaded into memory anyway. Keeping data and model as a hashed pair means search keeps working when MySQL is down. A MySQL copy can be added later if analysis needs it. |
| Search flow | A: one call, flat list. B: names first, then exact variants | **B** | "rav4" matches hundreds of rows across 30 years. Name-level results are tidy, and fuzzy matching runs on ~4 to 5k names instead of ~29k rows. |
| How the browser reaches the API | A: browser calls the public API (CORS). B: Worker proxies `/api/*` with an Access service token | **B** | The API is not publicly reachable at all. No CORS. Free-plan limits (100k Worker requests/day, static assets unlimited) are far above our needs. |
| Low-data warnings | A: hand-written list. B: count rule. C: both | **C** | The count rule catches N, rare makes and rare transmissions. A hand note covers E85, which the count misses. |
| Deployment | Docker Compose on a VM, plain systemd service in a CT, Talos Kubernetes | **Docker on an Ubuntu VM** | Reproducible image with the model built in. Docker in LXC needs nesting tweaks. Kubernetes is overkill for one container. |
| Rate limiting | A: Workers rate-limit binding. B: A + a WAF rule in front of the Worker | **A** | A few lines of code, protects the homelab. Accepted risk: a bot could use up the 100k/day Worker quota. |
| Observability | A: Workers metrics + in-memory stats. B: A + MySQL history + dashboard page. C: B + Uptime Kuma | **B** | Live and historical numbers without Prometheus or Grafana. Gives real screenshots for ARTI409. |
| Migrations | Alembic, plain SQL files + small runner | **Plain SQL** (builder-level call) | Only 4 tables. Alembic is more machinery than we need. |
| CI | GitHub Actions, local only | **GitHub Actions** | A change that alters predictions can't be merged without failing CI. |

## 5. Architecture

```
Browser ──▶ carvet.<domain>/predict, /explore ...   static assets (free, unlimited)
Browser ──▶ carvet.<domain>/api/*                   frontend Worker script:
               route allowlist, rate limit per IP, 2 KB body limit,
               strips "/api", adds CF-Access-Client-Id / -Secret
                     │
                     ▼
            api.<domain>  (Cloudflare Access: service-token policy)
                     │  existing Cloudflare Tunnel (existing cloudflared host)
                     ▼
            Ubuntu VM: Docker Compose, container "api" (FastAPI, port 8000)
              firewall: 8000 only from the cloudflared host IP
                     │
                     ▼
            existing MySQL CT: database "carvet"
              firewall: 3306 only from the API VM

Team ──▶ carvet-admin.<domain> (Cloudflare Access: team email policy) ──▶ same tunnel ──▶ api /internal/*
```

The API keeps no state between requests except in-memory metrics counters. It runs as **one uvicorn process** (no multiple workers), so the in-memory metrics are simple and accurate.

## 6. Model, versioning and data files

### 6.1 Files

```
models/
  v1/
    carvet_fuel_v1.joblib      # renamed copy of the notebook's carvet_fuel_model.joblib (renaming keeps the hash)
    carvet_fuel_v1.json        # model card
    carvet_vehicles_v1.csv     # search dataset (section 6.3)
    golden_v1.csv              # ~200 test rows with notebook predictions (section 11)
```

All files are committed in plain git (no LFS) and built into the Docker image. Old versions are never deleted.

### 6.2 Model card (`carvet_fuel_v1.json`)

Generated by the notebook (section 15), committed, reviewed in PRs. Shape:

```json
{
  "version": "v1",
  "model_file": "carvet_fuel_v1.joblib",
  "sha256": "<sha256 recorded by the notebook run, section 15>",
  "equivalence_check": {"reference_sha256": "f18867f934473c3e598a9054683072e82acd0aa99c425de389bef4e99b059d65",
                        "rows": 25822, "allclose": true},
  "vehicles_file": "carvet_vehicles_v1.csv",  "vehicles_sha256": "<sha256>",
  "golden_file": "golden_v1.csv",             "golden_sha256": "<sha256>",
  "trained_at": "<date of the notebook run that produced the model file>",
  "python": "3.14",
  "libraries": {"scikit-learn": "1.9.1", "xgboost": "3.4.1", "pandas": "3.1.1",
                "numpy": "2.5.5", "scipy": "1.18.1", "joblib": "1.6.0"},
  "target": "Combined (L/100 km)",
  "features": ["Model year", "Make", "Vehicle class", "Engine size (L)",
               "Cylinders", "Transmission", "Fuel type"],
  "training_rows": 25822,
  "algorithm": "XGBRegressor (800 trees, lr 0.05, depth 10, min_child_weight 5, subsample 0.8, colsample_bytree 0.5)",
  "metrics": {
    "note": "cv and test are from the tuned model trained on the 80% split, before the final refit on all 25,822 rows. time_check trains on years <=2023 and tests on 2024-2026.",
    "cv":         {"rmse": 0.626, "mae": 0.449, "r2": 0.960},
    "test":       {"rmse": 0.631, "mae": 0.442, "r2": 0.960, "within_1_0": 0.907},
    "time_check": {"rmse": 0.888, "mae": 0.617, "r2": 0.900},
    "test_mae_by_fuel": {"D": 0.39, "E": 0.57, "N": 0.66, "X": 0.43, "Z": 0.45}
  },
  "co2_factors": {"D": 26.95, "E": 16.01, "N": 18.89, "X": 23.02, "Z": 23.03},
  "fuel_labels": {"D": "Diesel", "E": "E85", "N": "Natural gas", "X": "Regular gasoline", "Z": "Premium gasoline"},
  "category_counts": {"Make": {"Toyota": 0}, "Vehicle class": {}, "Transmission": {}, "Fuel type": {}},
  "low_data_threshold": 50,
  "notes": [
    {"field": "fuel_type", "value": "E",
     "msg": "E85 predictions are less accurate (average error 0.57 vs 0.43 L/100 km for regular gasoline)."}
  ],
  "reference": {
    "input": {"model_year": 2026, "make": "Toyota", "vehicle_class": "Sport utility vehicle: Small",
              "engine_size_l": 2.5, "cylinders": 4, "transmission": "AV", "fuel_type": "X"},
    "fuel_l_100km": 5.83, "co2_g_km": 134
  }
}
```

`category_counts` are training-row counts (from the 25,822 rows) for every value of the 4 categorical
features. The `0` above is a placeholder. The CO2 factors move from `carvet_co2_factors.json` into the card,
because they are part of the output and must be versioned with the model.

Trust model: the card is trusted because it is committed and reviewed in git, together with the model.
The hash is never read from anything outside the image.

### 6.3 Search dataset (`carvet_vehicles_v1.csv`)

Produced by the notebook from the same cleaned `df` used for training (all 29,215 rows that survive
cleaning, before `Model` is dropped). Columns:

`vehicle_id, Model year, Make, Model, Vehicle class, Engine size (L), Cylinders, Transmission, Fuel type, Combined (L/100 km), CO2 emissions (g/km)`

- Deduplicated on the 8 spec columns (7 inputs + `Model`). Where duplicates have different official values, keep the first row in a stable sort order. The notebook export documents which.
- `vehicle_id` is an integer assigned after a stable sort (year, make, model, then the other specs). It's stable within a version.
- The official Combined and CO2 let the frontend show "official vs predicted", and give monitoring free predicted-vs-actual pairs.

### 6.4 Startup sequence (fail closed)

On startup, in this order. Any failure raises, and the process exits non-zero:

1. Read `CARVET_MODEL_VERSION` (default `v1`) and load `models/<version>/carvet_fuel_<version>.json`.
2. Check that the running Python major.minor and installed library versions equal `card.libraries` exactly.
3. Compute the SHA-256 of the model file in chunks and compare to `card.sha256`. Only then call `joblib.load`. Do the same hash check for the vehicles and golden files.
4. Set `n_jobs=1` on the XGBoost step: `pipeline.named_steps["model"].set_params(n_jobs=1)`. The step names are `preprocess` and `model`, as in the notebook.
5. Extract the allowed values: categories from the fitted OneHotEncoder (`preprocess` → `cat`), and numeric min and max from the fitted MinMaxScaler (`preprocess` → `num`, `data_min_`/`data_max_`).
6. Run the reference input from the card and require it to round to 5.83 / 134.
7. Load the vehicles CSV, validate **every row** with the same validator `/predict` uses, and build the search index.
8. Connect to MySQL if `CARVET_DB_URL` is set. A failure here does **not** stop startup. It sets `db: "down"` and retries in the background.

### 6.5 Rollback and new versions

- Rollback: set `CARVET_MODEL_VERSION=<previous>` in `.env`, then run `docker compose up -d`. Every version is in the image.
- New version (e.g. v2): the notebook produces the 4 files. Add them under `models/v2/`, update the ML library pins only if the card says so, open a PR, CI passes (golden test for v2), merge, deploy, then switch the env var. **The ML libraries only change together with a new model version.**

## 7. API

All routes are listed without the `/api` prefix. The Worker strips `/api` before forwarding.
Field names are snake_case. They are mapped internally to the exact dataset column names.

### 7.1 Endpoints

| Method + path | Through Worker | Purpose |
|---|---|---|
| `GET /health` | yes | Status, model version, hash check result, DB status |
| `GET /meta` | yes | Allowed values, ranges, labels, accuracy, warnings rules |
| `POST /predict` | yes | One vehicle in, one prediction out |
| `GET /search` | yes | Fuzzy Make+Model name search |
| `GET /vehicles` | yes | Exact lookup of variants for a picked name and year |
| `GET /internal/stats` | **no** | In-memory counters (JSON) |
| `GET /internal/dashboard` | **no** | HTML monitoring page |

`/internal/*` returns 404 unless the request `Host` header equals `CARVET_ADMIN_HOST`
(`carvet-admin.<domain>`, which is only reachable through Cloudflare Access with the team email policy).
cloudflared forwards the original Host by default. Also, the Worker allowlist never forwards `/internal/*`.

FastAPI's `/docs`, `/redoc` and `/openapi.json` are disabled when `CARVET_ENV=prod`, and enabled in `dev`.

### 7.2 `POST /predict`

Request:
```json
{
  "model_year": 2026, "make": "Toyota", "vehicle_class": "Sport utility vehicle: Small",
  "engine_size_l": 2.5, "cylinders": 4, "transmission": "AV", "fuel_type": "X",
  "vehicle_id": 12345
}
```
`vehicle_id` is optional. The frontend sends it when the form was filled from a search pick. The backend
only records it in the log if the 7 inputs still exactly match that row (the user may have edited the form).
It never changes the prediction.

Response 200:
```json
{
  "fuel_l_100km": 5.83,
  "co2_g_km": 134,
  "model_version": "v1",
  "warnings": [
    {"field": "make", "code": "low_data", "msg": "Only 21 training vehicles with make 'Hummer'."},
    {"field": "fuel_type", "code": "note", "msg": "E85 predictions are less accurate (...)."}
  ]
}
```
CO2 is computed from the **unrounded** prediction times `co2_factors[fuel_type]`. Then fuel is rounded to 2 decimals and CO2 to a whole number.

### 7.3 Validation rules

Implemented in a Pydantic model with `extra="forbid"`, plus our own checks against the values from startup step 5.

| Field | Rule |
|---|---|
| `model_year` | strict int, `min ≤ x ≤ max` from the scaler (1995 to 2026). 2027 gets 422 (no extrapolation). |
| `engine_size_l` | number, within the scaler min/max |
| `cylinders` | strict int, within the scaler min/max |
| `make`, `vehicle_class`, `transmission`, `fuel_type` | string, **exact** member of the encoder categories |

- Strings like `"2026"` for numeric fields are rejected (strict types).
- If a category matches a known value only when case is ignored, the error message includes a hint: `"Unknown make 'toyota'. Did you mean 'Toyota'?"` The hint never changes the request.
- Warnings (not errors): `low_data` when the value's `category_counts` is below `low_data_threshold`, plus any matching entry in `notes`. There is no warning for years near 2026. `/meta` shows the accuracy numbers instead.

### 7.4 Error format

Every error uses one shape, FastAPI's existing one:
```json
{"detail": [{"loc": ["body", "make"], "msg": "Unknown make 'toyota'. Did you mean 'Toyota'?",
             "type": "unknown_category", "ctx": {"hint": "Toyota"}}]}
```
Our own `type` values: `unknown_category`, `out_of_range`, `query_length`, `not_found`, `too_large`, `rate_limited`.
404, 413 and 429 (the 429 comes from the Worker) use the same list shape. 5xx responses never include stack traces.

### 7.5 `GET /meta`

```json
{
  "model_version": "v1", "trained_at": "2026-11-21",
  "fields": {
    "model_year":    {"type": "int",   "min": 1995, "max": 2026},
    "engine_size_l": {"type": "float", "min": 0.8,  "max": 8.4},
    "cylinders":     {"type": "int",   "min": 2,    "max": 16},
    "make":          {"type": "category", "values": ["Acura", "..."], "low_data": ["SRT", "..."]},
    "vehicle_class": {"type": "category", "values": ["..."], "low_data": []},
    "transmission":  {"type": "category", "values": ["..."], "low_data": ["M4", "..."]},
    "fuel_type":     {"type": "category", "values": ["D","E","N","X","Z"], "low_data": ["N"],
                      "labels": {"X": "Regular gasoline", "...": "..."}}
  },
  "notes": [{"field": "fuel_type", "value": "E", "msg": "..."}],
  "accuracy": {"typical_rmse": 0.631, "new_vehicle_rmse": 0.888, "within_1_0": 0.907,
               "summary": "Typical error 0.63 L/100 km; about 0.89 for a vehicle unlike anything in the data."},
  "co2_factors": {"D": 26.95, "...": 0}
}
```
The min and max numbers shown are examples. The real values come from the fitted scaler.

### 7.6 `GET /search?q=&year=&make=&limit=`

- `q`: required, 2 to 50 characters after trimming, otherwise 422 `query_length`.
- `year` (optional): only names that exist in that model year. `make` (optional, exact): only that make.
- `limit`: 1 to 10, default 10.

Response:
```json
{"query": "toyta rav4",
 "results": [
   {"make": "Toyota", "model": "RAV4 AWD",        "score": 95.2, "years": [1996, 1997, "...", 2026]},
   {"make": "Toyota", "model": "RAV4 Hybrid AWD", "score": 93.0, "years": [2016, "...", 2026]}
 ]}
```
Sorted by score (highest first), then by latest year. Results below score 70 are dropped. An empty list is a valid answer.
Nothing is ever auto-corrected.

### 7.7 `GET /vehicles?make=&model=&year=`

Exact match on all three (case-sensitive, values taken from a `/search` result). An unknown make or model gives 404. A known name with no rows for that year gives an empty list.

```json
{"results": [
  {"vehicle_id": 12345, "model_year": 2024, "make": "Toyota", "model": "RAV4 AWD",
   "vehicle_class": "Sport utility vehicle: Small", "engine_size_l": 2.5, "cylinders": 4,
   "transmission": "AV8", "fuel_type": "X",
   "official": {"fuel_l_100km": 6.9, "co2_g_km": 161}}
]}
```

## 8. Search design

- **Index:** at startup, build one entry per unique (Make, Model) pair, storing its years and the matching `vehicle_id`s.
- **Normalization** (applied to both the index and the query): Unicode NFKD with accents stripped, lowercase, remove `- / . _ '`, collapse whitespace. Also keep a compact form with all spaces removed, so `f-150` = `f150`, `cr-v` = `crv`, `rav 4` = `rav4`.
- **Aliases:** `app/search_aliases.py` is a small dict applied to query tokens before matching: `chevy→chevrolet`, `vw→volkswagen`, `merc / mercedes / benz→mercedes-benz`, `landrover→land rover`, and so on. New aliases come from the `search_miss` data.
- **Matching:** rapidfuzz, scoring the query against `make + model`, `model` alone, and their compact forms, and taking the best score per entry. That way both "toyta rav4" and "crv" work. The exact scorer (e.g. `WRatio` vs `token_set_ratio`) is the builder's call. The search tests in section 11 are the acceptance criteria.
- **Misses:** if no result reaches 70, insert `(normalized_query, best_score)` into `search_miss`. Inserts happen after the response is sent.
- **Frontend side:** a 250 ms debounce, no request under 2 characters, and stale responses dropped (`latest-guard.ts` already exists).

## 9. Database (existing MySQL CT)

- Database `carvet`. App user `carvet_app` with only `SELECT, INSERT, DELETE` on `carvet.*`. Migrations run manually with an admin user.
- Driver: SQLAlchemy 2 Core + PyMySQL (connection pooling, no ORM).
- All writes happen **after the response is sent** (FastAPI background tasks). DB errors are caught, logged, and counted, and never fail a request. `CARVET_DB_URL` empty means DB disabled (tests, local dev).
- Migrations: `migrations/NNN_name.sql` files, applied in order by `scripts/migrate.py`, recorded in `schema_migrations`. The script reads an admin connection string from `CARVET_MIGRATE_DB_URL`, which is set only in the shell when running it and never in `.env`.
- One-time DB setup (create database, `carvet_app` user and grants) is a SQL snippet in `docs/deploy.md`.
- Assumes MySQL 8.x (JSON column type). Check the CT's version.

### 9.1 Schema (`migrations/001_init.sql`)

```sql
CREATE TABLE schema_migrations (
  version     VARCHAR(64) PRIMARY KEY,
  applied_at  DATETIME NOT NULL
);

CREATE TABLE prediction_log (
  id             BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
  created_at     DATETIME(3) NOT NULL,          -- UTC
  model_version  VARCHAR(16)  NOT NULL,
  model_year     SMALLINT     NOT NULL,
  make           VARCHAR(64)  NOT NULL,
  vehicle_class  VARCHAR(64)  NOT NULL,
  engine_size_l  DOUBLE       NOT NULL,
  cylinders      TINYINT      NOT NULL,
  transmission   VARCHAR(16)  NOT NULL,
  fuel_type      CHAR(1)      NOT NULL,
  fuel_pred      DOUBLE       NOT NULL,         -- unrounded
  co2_pred       DOUBLE       NOT NULL,         -- unrounded
  warning_codes  VARCHAR(255) NULL,             -- e.g. "make:low_data,fuel_type:note"
  latency_ms     DOUBLE       NOT NULL,
  vehicle_id     INT          NULL,             -- set only if inputs exactly match that CSV row
  KEY idx_created (created_at),
  KEY idx_version_created (model_version, created_at)
);

CREATE TABLE search_miss (
  id                BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
  created_at        DATETIME(3) NOT NULL,
  normalized_query  VARCHAR(64) NOT NULL,
  best_score        DOUBLE      NULL,
  KEY idx_created (created_at)
);

CREATE TABLE request_metrics (
  minute       DATETIME    NOT NULL,            -- UTC, truncated to the minute
  route        VARCHAR(32) NOT NULL,            -- "predict", "search", "vehicles", "meta", "health"
  count        INT NOT NULL,
  status_2xx   INT NOT NULL, status_4xx INT NOT NULL, status_5xx INT NOT NULL,
  p50_ms       DOUBLE NULL,  p95_ms     DOUBLE NULL,
  error_codes  JSON NULL,                       -- {"model_year:out_of_range:2027": 3, "make:unknown_category": 1}
  db_write_failures INT NOT NULL DEFAULT 0,
  PRIMARY KEY (minute, route)
);
```

`error_codes` holds codes only, never full request bodies. Rejected `model_year` values are kept
inside the code (e.g. `:2027`), because years after 2026 are a drift signal. No other rejected values are kept.

### 9.2 Privacy: what is not logged

No IP addresses (the API only sees the Worker anyway), no user agent, no `CF-*` headers, no cookies, no
user or session identifiers, no request bodies in stdout logs, and no search text except normalized misses.
None of the stored data is personal information.

### 9.3 Retention

The app runs one daily background job that deletes rows older than 12 months from `prediction_log`,
`search_miss` and `request_metrics`.

### 9.4 Backups

A nightly cron job on the MySQL CT (or wherever existing DB backups run) does `mysqldump --single-transaction carvet | gzip`,
keeps 14 days, and copies the dumps to the existing Proxmox backup storage. Script: `scripts/backup_mysql.sh`.
If the CT already has dump-based backups, add `carvet` to them instead.

## 10. Observability

- **Edge:** `"observability": {"enabled": true}` in the frontend `wrangler.jsonc`. The Cloudflare dashboard shows `/api/*` requests, errors and latency.
- **Logs:** one JSON line per request to stdout: `ts, request_id, route, status, latency_ms, model_version`. `request_id` is the `cf-ray` header if present, otherwise a generated UUID. Docker log rotation is set in compose (`max-size: 10m`, `max-file: 5`).
- **In-memory counters** per route: count, status classes, error codes, latency samples. Served at `/internal/stats` (since the last restart).
- **Flush:** every 60 s, the previous minute's counters are written as rows to `request_metrics`. If the DB is down, that minute is dropped and counted in the logs.
- **`/health`:** `{status: "ok", model_version, model_sha256_ok: true, search_rows, db: "ok"|"down"|"disabled", uptime_s}` (`disabled` when `CARVET_DB_URL` is empty). It returns 200 whenever predictions work, and stays 200 while MySQL is down.
- **`/internal/dashboard`:** one server-rendered HTML page with Chart.js, ranges 24 h / 7 d / 30 d:
  1. Requests and errors per route over time, plus p50/p95 latency.
  2. Top `error_codes`, including requested years after 2026.
  3. Top search misses (alias candidates).
  4. Input mix vs training: share of each fuel type, top makes, classes, and year bands in `prediction_log` vs `category_counts`.
  5. Accuracy: MAE of `fuel_pred` vs official Combined for logged rows with `vehicle_id`, compared with the 0.888 time-check RMSE and 0.617 MAE.
- **`scripts/monitoring_report.sql`:** the same queries as plain SQL, for the ARTI409 write-up and as a backup.
- **No alerting.** Downtime is only noticed when someone checks. This is an accepted limitation, worth stating in the ARTI409 report as a future improvement (e.g. Uptime Kuma).

### Monitoring protocol (monthly, a team member)
1. Open the dashboard on the 30 d range.
2. Accuracy: if MAE on search-picked rows goes above 0.617 (the time-check MAE), investigate. Retraining would be a new model version produced by the notebook, never in the backend.
3. Drift: flag any fuel type or class whose share differs from training by more than 10 points, and any growth in year-out-of-range rejections.
4. Search misses: add aliases for the top recurring misses (PR + test).
5. Record findings in `docs/monitoring-log.md` (date, numbers, action).

## 11. Testing

pytest, run with `uv run pytest`. GitHub Actions (`.github/workflows/ci.yml`) runs on every push and PR: install Python 3.14 + uv, `uv sync --locked`, `uv run pytest`. The DB is disabled in tests.

- **Reference:** the reference input gives `fuel_l_100km == 5.83`, `co2_g_km == 134`.
- **Golden:** every row in `golden_v1.csv` gives the notebook's prediction to within `1e-6`. If CI (Linux) and the notebook machine differ by tiny float amounts, the builder may loosen this to `1e-4` and record why. Anything larger is a real mismatch.
- **Integrity:** the model file hash equals the card. A temp copy with one changed byte makes startup raise. A wrong library version in a faked card makes startup raise. `n_jobs == 1` after loading. Hashes for the vehicles and golden files match.
- **Validation (422 with the right `loc` and `type`):** `"toyota"` (with hint `Toyota`), unknown make, year 2027 and 1994, year `"2026"` as a string, an extra field, cylinders `7.5`, engine size above max, an unknown fuel code. A body over 2 KB gets 413.
- **Warnings:** `N` → `low_data`. `Hummer` → `low_data`. `E` → `note`. Toyota/X → no warnings.
- **Search:** `toyta rav4` → Toyota RAV4 in the top 3. `hundai` → Hyundai. `f150` → Ford F-150. `crv` → Honda CR-V. `chevy silverado` → Chevrolet Silverado. `vw golf` → Volkswagen Golf. A `q` of 1 or 51 characters → 422. Gibberish (`qxzvbn`) → empty list. A `year` filter only returns names available that year.
- **Vehicles:** an exact lookup returns rows that all pass `/predict`. An unknown name gives 404.
- **Data:** every CSV row passes validation (this is also a startup check).
- **Resilience:** with `CARVET_DB_URL` pointing at an unreachable host, `/predict` still returns 200 and `/health` shows `db: "down"`.
- **Prod config:** with `CARVET_ENV=prod`, `/docs` and `/openapi.json` return 404. `/internal/*` with the wrong Host returns 404.

## 12. Security

- No public exposure: Cloudflare Access (service token) on `api.<domain>`, a team email policy on `carvet-admin.<domain>`, and the VM firewall allowing 8000 only from the cloudflared host. MySQL is firewalled to the API VM. No JWT verification inside FastAPI (overkill given the firewall).
- Worker: a route allowlist (section 7.1), rate limits via the Workers rate-limit binding keyed on `CF-Connecting-IP` (about 60/min for search and vehicles, 30/min for predict), and a 2 KB body limit. The backend also enforces the 2 KB limit.
- Model loading: hash before load, versions checked, never from a request (section 6.4).
- Input validation: strict, exact (section 7.3).
- Container: non-root user, read-only root filesystem (`tmpfs` for `/tmp`), no secrets in the image.
- Secrets: VM `.env` (mode 600, never committed, `.env.example` committed). Access token ID and secret as Worker secrets.
- Dependencies: exact `==` pins for the ML libraries, everything locked in `uv.lock`, `uv sync --locked` in the image and CI. Non-ML packages get security updates. The ML libraries change only with a new model version.
- No CORS (same-origin through the Worker). No docs endpoints in prod. No stack traces in responses.
- Accepted risk: a bot can use up the 100k/day Worker quota. Predict and search then return 429 until the reset, while pages still load.

## 13. ARTI409 Phase 3 evidence map

| Rubric item | Where it is in this system |
|---|---|
| Security review | Section 12: model-file hash check (pickle code-execution risk), Access + firewall (nothing public), strict input validation, rate limits, non-root read-only container, secrets handling, accepted quota risk |
| Privacy review | Section 9.2: no personal information collected. 12-month retention. Relevant law is PIPEDA and Alberta PIPA (GDPR and HIPAA are not applicable, but data minimization satisfies their principles too) |
| Maintenance and updates | Section 6.5: versioned model directory, model card, env-var rollback, ML libraries pinned to the model. Section 9.4 backups. CI blocks changes that alter predictions |
| Monitoring protocols | Section 10: dashboard, monthly protocol with thresholds, monitoring log |
| Scalability / interoperability | Stateless single container, could add replicas behind the tunnel later (metrics would then need per-instance rows). JSON API with a documented schema. Model card as a portable record |
| Policies and standards | Fail-closed model loading, no retraining in production, exact-input policy, logging and retention policy, dependency policy |
| Governance | Model changes only via the notebook + PR + CI + reviewed card. Monthly monitoring owner. Rollback procedure |
| Known limits | No extrapolation beyond 2026. E85 less accurate. N low-data. No alerting. City/Highway not predicted |

## 14. Repository layout and config

```
app/
  main.py              # app factory, lifespan (startup sequence), middleware
  config.py            # pydantic-settings
  model_store.py       # card, hashing, loading, n_jobs, allowed values, reference check
  validation.py        # request schema + category/range checks + warnings
  search.py            # normalization, index, matching
  search_aliases.py
  db.py                # engine, background writes, retention job
  metrics.py           # in-memory counters, minute flush
  routes/              # health.py, meta.py, predict.py, search.py, vehicles.py, internal.py
  templates/dashboard.html
models/v1/...
migrations/001_init.sql
scripts/migrate.py  scripts/monitoring_report.sql  scripts/backup_mysql.sh
tests/
Dockerfile  compose.yaml  .env.example  .python-version
.github/workflows/ci.yml
docs/backend-design.md  docs/monitoring-log.md
docs/deploy.md         # runbook: VM + Docker, firewall rules, DB setup SQL, migrations, tunnel hostnames,
                       # Access apps, backups, deploy, rollback (also ARTI409 maintenance evidence)
```

The root `main.py` scaffold is removed. The README is rewritten (no FastAPI Cloud).

Env vars: `CARVET_ENV` (`dev`|`prod`), `CARVET_MODEL_VERSION` (`v1`), `CARVET_DB_URL`
(`mysql+pymysql://carvet_app:...@<ct-ip>/carvet`, empty = disabled), `CARVET_ADMIN_HOST`, `CARVET_LOG_LEVEL`.

Dependencies: replace `fastapi[standard]` (it brings in fastapi-cloud-cli, sentry-sdk, OpenTelemetry) with
`fastapi`, `uvicorn`, `pydantic-settings`, `rapidfuzz`, `sqlalchemy`, `pymysql`, `jinja2`, plus the pinned ML set.
Dev: `pytest`, `httpx`. `requires-python = ">=3.14,<3.15"`.

Docker: `python:3.14-slim` (pin by digest) with `libgomp1` installed for XGBoost, `uv sync --locked --no-dev`,
non-root user, `CMD uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1 --proxy-headers`.
Compose: one `api` service, `env_file: .env`, `read_only: true`, `tmpfs: /tmp`, log rotation, `restart: unless-stopped`,
port `8000:8000` (protected by the VM firewall). Deploy: `git pull && docker compose build && docker compose up -d`.

## 15. Changes needed in other repos

### Notebook (`03-carvet-notebook`)

**Deliverable: a notebook guide, not direct notebook edits.** The builder writes
`docs/005-backend-export-guide.md` in the notebook repo (on its own branch there), and the team applies it
to `CarVet.ipynb`. It must follow the format of the existing guides, especially
`docs/002-fuel-models-tuning-joblib-guide.md` and `docs/004-fuel-time-check-guide.md`:

- **Intro:** what the guide adds and where (which step, after which cell), that it builds on guides 002 and 004, which existing variables the new cells use, and "run the whole notebook from the top first".
- **About the numbers:** all numbers in the guide come from actually running the code. The builder runs it in the notebook's locked environment before writing the Observation text. For this guide, say plainly that the export **must** be run locally with `uv sync` (Python 3.14, the locked versions), **not in Colab**, because the equivalence check and the card's library versions depend on the exact versions.
- **"Before you start: decisions this guide makes"** table (Decision | Choice | Why), e.g. re-run everything vs. export only, the equivalence check, dedup key and tie-break for the vehicles CSV, golden sample size and seed, card contents, hashes last, local run instead of Colab.
- **Run time** note.
- **"Update existing cells first"**, with exact replacement text in ```` ````markdown ```` blocks:
  1. Table of Contents: add the new sub-sections.
  2. A new cell **before the 9.2 save cell** that copies the existing `carvet_fuel_model.joblib` to `carvet_fuel_model.DATA440.joblib` if that copy doesn't exist yet, and checks the copy's hash is `f18867f9…9d65`. This keeps the backup inside the notebook flow instead of a manual step.
  3. 9.5 Download: move it to the end of Step 9 and download all backend files, not just the model and CO2 JSON.
  4. Step 10 Summary: add rows for the backend files and the equivalence-check result.
- **New cells**, each block labelled **Markdown cell** or **Code cell**, in order, with headings that follow the notebook (`###` steps, `####` sub-sections). New sub-sections in Step 9, before Download. Every Code cell gets a Markdown cell before it (what and why) and an **Observation** Markdown cell after it (the real output numbers).
- **"Done when"** checklist: Restart Kernel & Run All runs without errors, the list of Observation cells whose numbers must be checked against the run, the equivalence check passes (or the documented fallback was used), the files are copied to the backend's `models/v1/`, and no em dashes in new text.
- **Backend links** section (in place of "Rubric links"): which backend requirement each new cell satisfies, pointing to this design doc's sections.

What the guide's cells must do: re-run the whole notebook from the start, so every file comes from one run.
The export cells use `df`, `X`, `X_test` and `final_model` from memory.
Re-running retrains the model, so the new file may not be byte-identical to the one reported in DATA440
(SHA-256 `f18867f934473c3e598a9054683072e82acd0aa99c425de389bef4e99b059d65`). The run must prove
it reproduced the same model (constraint 4):

1. **Keep the DATA440 model:** the new cell before 9.2 copies it to `carvet_fuel_model.DATA440.joblib` (hash-checked) before the save cell overwrites the original. `carvet_fuel_model.joblib` is committed in the notebook repo, so if it was already overwritten, restore it first with `git checkout -- carvet_fuel_model.joblib`. The `.DATA440` copy is not committed (add it to `.gitignore`).
2. **Re-run from the start** in the notebook's locked environment (`uv sync`, Python 3.14), so the library versions recorded in the card are the real ones.
3. **Equivalence check cell:** load the DATA440 copy after verifying it still has hash `f18867f9…9d65`, then assert `np.allclose(old.predict(X), final_model.predict(X))` on all 25,822 rows, and that the reference input still gives 5.83 / 134.
   - **Passes:** the new file is the same model. Use it and record its new hash.
   - **Fails:** the re-run produced a different model (e.g. training nondeterminism). Restore the DATA440 file as `carvet_fuel_model.joblib` and generate the exports from **that** loaded file instead of `final_model`. In this case the card's `metrics` use the submitted DATA440 numbers (not the re-run's printed ones), and the card's `equivalence_check` records `allclose: false` with a note saying the DATA440 file was used.
4. **Compare the metric tables** (CV, test, time-check, MAE by fuel) with the submitted DATA440 outputs. They must match to the printed decimals.
5. Save `carvet_vehicles_v1.csv` (section 6.3).
6. Save `golden_v1.csv`: ~200 rows from `X_test` (fixed `random_state`) with the 7 inputs and the model's unrounded prediction.
7. Save the model card `carvet_fuel_v1.json` (section 6.2), with `category_counts` from the 25,822 training rows, metrics, CO2 factors, notes, the reference, and the equivalence-check result.
8. **Hash last:** only after every output file above (and the model file) is written, compute the SHA-256 of the model, vehicles and golden files and write them into the card. That is the final cell.
9. Copy the 4 files into the backend as `models/v1/`, renaming the model to `carvet_fuel_v1.joblib` (renaming doesn't change the hash).

**Source of truth: the team's run.** Two runs happen: the builder runs the guide's code once, only to get
real numbers for the guide's Observation text. The team then applies the guide to `CarVet.ipynb` and runs
it. **Only the team's run produces the backend files.** The team commits the notebook with its outputs plus
all export files (model, card, vehicles CSV, golden CSV) to the notebook repo, and the backend's `models/v1/`
is copied from that commit. The backend PR that adds `models/v1/` names the notebook repo commit SHA it came
from. If the team's numbers differ slightly from the builder's, the team updates the Observation cells to
match its own output (as in the earlier guides). The builder's run outputs are never committed anywhere.

From then on, the hash in the card is the pin. Re-running the notebook again later produces a new candidate,
which only reaches the backend as a reviewed PR (and becomes a new version if its predictions differ).

### Frontend (`carvet-frontend`)
1. Remove `city` and `hwy` from the `Prediction` type and the predict results panel. The compare page keeps the official dataset values.
2. Load the predict dropdowns and ranges from `GET /api/meta` instead of `stats.json`.
3. Call `POST /api/predict` with snake_case fields, use `fuel_l_100km` / `co2_g_km`, and handle 422 `detail` errors per field (show the hint).
4. Two-step car picker: search box (`/api/search`, 250 ms debounce, ≥2 characters, stale responses dropped) → pick a name → pick a year and variant (`/api/vehicles`) → prefill the form and remember `vehicle_id`, sending it with predict. Show "official vs predicted" when available.
5. Add `worker/index.ts` and in `wrangler.jsonc` add `main`, an `ASSETS` binding, `run_worker_first: ["/api/*"]`. The Worker forwards allowlisted routes to `API_ORIGIN` (a `vars` entry, `https://api.<domain>`) with the Access service-token headers `ACCESS_CLIENT_ID` / `ACCESS_CLIENT_SECRET` (stored via `wrangler secret put`).
6. Show `warnings` and the `/meta` accuracy summary on each result.
7. In the Worker, add the `ratelimits` binding (search/vehicles about 60/min, predict about 30/min per `CF-Connecting-IP`), the route allowlist, the 2 KB body limit, and 429s in the shared error shape. Turn on `observability`.

### Cloudflare / homelab (one-time)
- Tunnel: add public hostnames `api.<domain>` and `carvet-admin.<domain>` → `http://<api-vm-ip>:8000` on the existing cloudflared.
- Access: a service-token application for `api.<domain>`, a team email application for `carvet-admin.<domain>`.
- VM: Ubuntu + Docker, firewall 8000 from the cloudflared host only. MySQL CT: database, user, firewall, backup cron.

## 16. Left to the builder

- The exact rapidfuzz scorer and per-field weighting (the search tests are the acceptance criteria).
- The full alias list beyond the examples.
- Exact versions of the non-ML dependencies (latest stable at implementation, then locked).
- Whether Chart.js is vendored or loaded from a CDN on the internal dashboard.
- The dedup tie-break rule for the vehicles CSV (it must be stable and documented in the notebook).

---

# Part 2: Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build the Carvet FastAPI backend described in Part 1, plus the notebook export guide that produces its model files.

**Architecture:** One FastAPI app (single uvicorn process) that loads a hash-verified model bundle and a vehicles CSV at startup, serves predict/search/meta, writes logs and per-minute metrics to MySQL in background tasks, and serves a host-gated internal dashboard. Tasks T3 to T9 are tested against a small **fake model bundle** built in the tests, so backend work does not wait for the notebook. T10 adds the real `models/v1/` after gate G1.

**Tech Stack:** Python 3.14, uv, FastAPI, Pydantic v2, pydantic-settings, scikit-learn 1.9.1, XGBoost 3.4.1, pandas 3.1.1, numpy 2.5.5, scipy 1.18.1, joblib 1.6.0, rapidfuzz, SQLAlchemy 2 Core + PyMySQL, Jinja2, Chart.js, pytest, httpx, Docker Compose, GitHub Actions.

**Spec:** Part 1 of this document (sections 1 to 16). Every task cites the sections it implements.

## Task table: who implements and who reviews

| Task | What | Repo | Depends on | Implementer model | Reviewer model | Why these models |
|---|---|---|---|---|---|---|
| T1 | Notebook export guide `005-backend-export-guide.md` | notebook | none | **Opus 5.5** | **Sonnet 5.5** | Must run the notebook, get the equivalence logic right, and write teaching prose in the house style. Review is a format and number check |
| T2 | Scaffold, pinned deps, config, CI | backend | none | **Sonnet 5.5** | **Haiku 5.5** | Dependency resolution on 3.14 needs care. Review is a checklist |
| T3 | Model store: card, hashes, versions, load, `n_jobs`, allowed values, fake bundle fixture | backend | T2 | **Opus 5.5** | **Opus 5.5** | Security-critical (pickle loading, fail-closed). A missed check here is the worst bug in the system |
| T4 | Validation, `/predict`, error format, body limit, recorder interface | backend | T3 | **Sonnet 5.5** | **Opus 5.5** | Constraint 2 lives here. The reviewer must hunt for inputs that slip through |
| T5 | Search, `/search`, `/vehicles`, `vehicle_id` matching, CSV row validation | backend | T4 | **Opus 5.5** | **Sonnet 5.5** | Getting typo matching to pass the tests without false positives takes judgment. Review checks the tests and limits |
| T6 | `/meta`, `/health` | backend | T5 | **Haiku 5.5** | **Sonnet 5.5** | Small, fully specified shapes |
| T7 | DB recorder, schema, migrations, retention | backend | T4 | **Sonnet 5.5** | **Sonnet 5.5** | Standard SQLAlchemy work. Review checks SQL/metadata consistency and failure isolation |
| T8 | Metrics, JSON logs, `/internal/stats`, host gate, minute flush | backend | T6, T7 | **Sonnet 5.5** | **Sonnet 5.5** | Middleware and background-loop work with clear tests |
| T9 | Dashboard page, monitoring SQL, monitoring log | backend | T8 | **Sonnet 5.5** | **Haiku 5.5** | Queries and one HTML page. Low risk |
| G1 | **Human gate:** team applies T1 guide, runs notebook, commits outputs and files | notebook | T1 | team | n/a | Part 1 section 15: the team's run is the source of truth |
| T10 | Real `models/v1/` and real-model tests | backend | T9, G1 | **Sonnet 5.5** | **Opus 5.5** | Copying is easy. The review must confirm the files match the notebook commit and constraint 4 |
| T11 | Dockerfile, compose, `.env.example`, `deploy.md`, backup script, README | backend | T10 | **Sonnet 5.5** | **Opus 5.5** | Container hardening and the runbook are security and ARTI409 evidence |
| G2 | **Human gate:** homelab and Cloudflare setup with `docs/deploy.md` | infra | T11 | you | n/a | Needs your accounts and machines |
| Final | Whole-branch review | backend | T11 | n/a | **Opus 5.5** | One last pass across task boundaries |

The frontend changes (Part 1 section 15) are **not** in this plan. They need their own plan in the frontend repo once T6 is merged, because they depend on the final API shapes.

Branches: T1 on `docs/backend-export-guide` in the notebook repo (its own PR). T2 to T11 on `feat/backend-v1` in this repo, branched from `docs/backend-design`, one commit per task, one PR at the end.

## Global Constraints

- Python `>=3.14,<3.15`, with `.python-version` = `3.14`.
- Exact pins: `scikit-learn==1.9.1`, `xgboost==3.4.1`, `pandas==3.1.1`, `numpy==2.5.5`, `scipy==1.18.1`, `joblib==1.6.0`. These change only with a new model version.
- Never `joblib.load` a file before its SHA-256 matches the card. Never load a model path that comes from a request.
- XGBoost `n_jobs=1` after loading.
- `/predict` accepts only exact categories and in-range numbers, with no fuzzy matching. Every error uses `{"detail": [{"loc", "msg", "type", "ctx"?}]}`.
- No IP addresses, user agents, `CF-*` headers (except `cf-ray` as request id), cookies or request bodies in logs or tables.
- DB failures never fail a request. `CARVET_DB_URL=""` disables the DB.
- Env vars use the `CARVET_` prefix: `CARVET_ENV`, `CARVET_MODEL_VERSION`, `CARVET_MODELS_DIR`, `CARVET_DB_URL`, `CARVET_ADMIN_HOST`, `CARVET_LOG_LEVEL`. `CARVET_MIGRATE_DB_URL` is read only by `scripts/migrate.py`.
- Run tests with `uv run pytest`. Every task ends with the full suite green.
- No em dashes in new prose (house style of the notebook guides).

## Review Focus

Inputs the spec implies but doesn't spell out, most likely to bite first. Each one has a test in the owning task:

1. **`NaN` / `Infinity` in the JSON body** (Python's JSON parser accepts them): `/predict` must return 422, not a prediction. The test is in T4 (`allow_inf_nan=False`).
2. **Leading or trailing whitespace in a category** (`" Toyota"`): must return 422 `unknown_category` with hint `Toyota`, never a silent trim. The test is in T4.
3. **JSON booleans for int fields** (`"cylinders": true`, which Python treats as an int): must return 422 `int_type`. The test is in T4.
4. **A search query that normalizes to nothing or to non-ASCII** (`"--"`, `"Citroën"`): must return 200 with an empty list (or matches), never a 500. The test is in T5.
5. **A stale or forged `vehicle_id`** (unknown id, or inputs edited after the pick): the prediction still returns 200, and the logged `vehicle_id` is `None`. The test is in T5.

## Shared interfaces (defined once, used everywhere)

```python
# app/config.py (T2)
class Settings(BaseSettings):            # env_prefix="CARVET_"
    env: Literal["dev", "prod"] = "dev"
    model_version: str = "v1"
    models_dir: Path = Path("models")
    db_url: str = ""
    admin_host: str = ""
    log_level: str = "INFO"

# app/main.py (T2, grown by later tasks)
def create_app(settings: Settings | None = None) -> FastAPI
app = create_app()

# app/state set in the lifespan:
#   app.state.settings: Settings, app.state.bundle: ModelBundle (T3), app.state.search: SearchIndex (T5),
#   app.state.recorder: Recorder (T4 default NullRecorder, T7 real), app.state.metrics: Metrics (T8),
#   app.state.started_at: float
```

API field names to dataset columns, `FIELD_TO_COLUMN` in `app/model_store.py` (T3):
`model_year→"Model year"`, `make→"Make"`, `vehicle_class→"Vehicle class"`, `engine_size_l→"Engine size (L)"`, `cylinders→"Cylinders"`, `transmission→"Transmission"`, `fuel_type→"Fuel type"`. `CATEGORY_FIELDS = ("make","vehicle_class","transmission","fuel_type")`, `NUMERIC_FIELDS = ("model_year","engine_size_l","cylinders")`.

---

### Task T1: Notebook export guide (notebook repo)

Implements Part 1 section 15 (Notebook), 6.2, 6.3.

**Files:**
- Create: `03-carvet-notebook/docs/005-backend-export-guide.md`
- Modify: `03-carvet-notebook/.gitignore` (add `carvet_fuel_model.DATA440.joblib`)
- Scratch only, never committed: a copy of `CarVet.ipynb` with the guide applied, in the session scratchpad

**Interfaces:**
- Produces, for G1 and T10: the files `carvet_fuel_model.joblib`, `carvet_fuel_v1.json`, `carvet_vehicles_v1.csv`, `golden_v1.csv`, with the exact column names and card keys of Part 1 sections 6.2 and 6.3. Golden CSV columns: the 7 dataset input columns + `prediction`.

- [ ] **Step 1: Set up the locked environment.** In the notebook repo: `uv sync`. Then check `uv run python -c "import sklearn, xgboost, pandas, numpy; print(sklearn.__version__, xgboost.__version__, pandas.__version__, numpy.__version__)"`. Expected: `1.9.1 3.4.1 3.1.1 2.5.5`.
- [ ] **Step 2: Draft the guide** following `docs/002-...` and `docs/004-...`: the intro, "About the numbers" (local `uv` run required, not Colab), the decisions table, the run time, "Update existing cells first" (TOC, a new backup cell before 9.2, moving Download to the end of Step 9 with all files, Step 10 summary rows), the new Step 9 sub-sections (equivalence check, vehicles CSV, golden CSV, model card, hashes last), "Done when", and "Backend links".
  Pinned choices: golden = `X_test.sample(n=200, random_state=RANDOM_STATE)`. The vehicles dedup key = the 7 inputs + `Model`, with `keep="first"` after a stable sort on `["Model year","Make","Model","Vehicle class","Engine size (L)","Cylinders","Transmission","Fuel type"]` (`kind="mergesort"`), and `vehicle_id` = row number starting at 1 after the sort. `category_counts` come from `X` (25,822 rows). The equivalence check uses `np.allclose(old.predict(X), final_model.predict(X))`.
- [ ] **Step 3: Apply the guide to a scratch copy and run it end to end:** `uv run jupyter nbconvert --to notebook --execute <scratch>/CarVet.ipynb --output <scratch>/CarVet.run.ipynb`. Expected: no errors, the equivalence check prints `True`, and the reference prints `5.83` and `134`.
- [ ] **Step 4: Copy every number from the scratch run into the guide's Observation cells.** Check that the card has every key from Part 1 section 6.2 (`python -c "import json; ..."` against the list) and that the vehicles CSV has the section 6.3 columns.
- [ ] **Step 5: Confirm nothing from the scratch run leaks into the repo.** Expected: `git status` shows only the guide and `.gitignore`. The real `carvet_fuel_model.joblib` is unchanged (`shasum -a 256` gives `f18867f9…9d65`).
- [ ] **Step 6: Commit** on `docs/backend-export-guide`: `git commit -m "docs: add backend export guide (005)"`.

---

### Task T2: Scaffold, pinned dependencies, config, CI

Implements Part 1 sections 7.1 (docs toggle), 12 (dependency policy), 14.

**Files:**
- Delete: `main.py`
- Modify: `pyproject.toml`, `uv.lock`, `README.md` (short: what this is, `uv sync`, `uv run pytest`, `uv run fastapi dev app/main.py`, link to the design doc, no FastAPI Cloud)
- Create: `.python-version`, `app/__init__.py`, `app/config.py`, `app/main.py`, `tests/__init__.py`, `tests/test_app_config.py`, `.github/workflows/ci.yml`

**Interfaces:**
- Produces: `Settings`, `create_app(settings)` (see Shared interfaces). In `prod`, `docs_url=None, redoc_url=None, openapi_url=None`.

- [ ] **Step 1: Set the dependencies.** `requires-python = ">=3.14,<3.15"`. `uv remove fastapi` (the `[standard]` extra), then `uv add fastapi uvicorn pydantic-settings rapidfuzz sqlalchemy pymysql jinja2 "scikit-learn==1.9.1" "xgboost==3.4.1" "pandas==3.1.1" "numpy==2.5.5" "scipy==1.18.1" "joblib==1.6.0"` and `uv add --dev pytest httpx`. Expected: `uv tree | grep -E "sentry|opentelemetry|fastapi-cloud"` prints nothing.
- [ ] **Step 2: Write the failing tests** in `tests/test_app_config.py`:

```python
def test_docs_enabled_in_dev():
    c = TestClient(create_app(Settings(env="dev")))
    assert c.get("/openapi.json").status_code == 200

@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json"])
def test_docs_disabled_in_prod(path):
    c = TestClient(create_app(Settings(env="prod")))
    assert c.get(path).status_code == 404

def test_settings_from_env(monkeypatch):
    monkeypatch.setenv("CARVET_MODEL_VERSION", "v2")
    monkeypatch.setenv("CARVET_ENV", "prod")
    s = Settings()
    assert (s.model_version, s.env) == ("v2", "prod")
```
(Use `TestClient` without `with`, so no lifespan runs.)
- [ ] **Step 3: Run** `uv run pytest tests/test_app_config.py -v`. Expected: FAIL (`ModuleNotFoundError: app.config`).
- [ ] **Step 4: Implement** `Settings` and `create_app` in `app/config.py` and `app/main.py`.
- [ ] **Step 5: Run** `uv run pytest -v`. Expected: 5 passed.
- [ ] **Step 6: Add the CI workflow**: on push and pull_request, ubuntu-latest, `astral-sh/setup-uv` (pinned to a tag), `uv python install 3.14`, `uv sync --locked`, `uv run pytest`.
- [ ] **Step 7: Commit:** `git commit -m "chore: scaffold app, pin dependencies, add CI"`.

---

### Task T3: Model store and fake bundle

Implements Part 1 sections 6.1, 6.2, 6.4 steps 1 to 6, constraints 1 and 3.

**Files:**
- Create: `app/model_store.py`, `tests/fake_models.py`, `tests/conftest.py`, `tests/test_model_store.py`
- Modify: `app/main.py` (lifespan loads the bundle)

**Interfaces:**
- Produces:
  - `class ModelIntegrityError(RuntimeError)`
  - `class ModelCard(BaseModel)`: every key in Part 1 section 6.2 (nested models for `metrics`, `reference`, `notes`, `equivalence_check`). `extra="forbid"`.
  - `def sha256_file(path: Path) -> str` (reads in 1 MiB chunks)
  - `def load_card(models_dir: Path, version: str) -> ModelCard`
  - `def check_versions(card: ModelCard) -> None` (compares Python `major.minor` and `importlib.metadata.version()` of each library)
  - `@dataclass(frozen=True) class AllowedValues: categories: dict[str, tuple[str, ...]]; numeric: dict[str, tuple[float, float]]`, keyed by API field name
  - `@dataclass class ModelBundle: card: ModelCard; pipeline: Pipeline; allowed: AllowedValues; version_dir: Path`, with methods `predict_fuel(self, inputs: Mapping[str, object]) -> float` (unrounded; builds a one-row DataFrame in `card.features` order via `FIELD_TO_COLUMN`) and `co2_for(self, fuel: float, fuel_type: str) -> float` (unrounded)
  - `def load_bundle(models_dir: Path, version: str) -> ModelBundle`: Part 1 section 6.4 steps 1 to 6, in that order, raising `ModelIntegrityError` with a message naming what failed
  - `tests/fake_models.py`: `def build_fake_models(root: Path, version: str = "v1", *, low_data_threshold: int = 5) -> Path`. Writes `root/<version>/` with the 4 files and a correct card. Returns `root`.
  - `tests/conftest.py`: fixtures `fake_models_dir` (a fresh copy per test), `settings` (`Settings(models_dir=fake_models_dir, db_url="")`), `client` (`with TestClient(create_app(settings))`)

`build_fake_models` builds deterministic synthetic data (no randomness without a seed, `rng = np.random.default_rng(0)`):
- make/model pairs: `("Toyota","RAV4 AWD")`, `("Toyota","RAV4 Hybrid AWD")` (years 2016 to 2026 only), `("Hyundai","Tucson")`, `("Ford","F-150")`, `("Honda","CR-V")`, `("Chevrolet","Silverado")`, `("Volkswagen","Golf")`, `("Hummer","H3")` (exactly 3 rows)
- years 1995 to 2026. Classes `"Sport utility vehicle: Small"`, `"Pickup truck: Standard"`, `"Compact"`. Transmissions `"AV"`, `"AV8"`, `"A6"`, `"M6"`. Fuels `X`, `Z`, `D`, `E`, and `N` (exactly 2 rows). Engine 1.4 to 6.2, cylinders in {4, 6, 8}.
- target = `2 + 1.1*engine + 0.1*cylinders + (fuel=="E")*2 - (year-1995)*0.03`
- the same `Pipeline([("preprocess", ColumnTransformer([("num", MinMaxScaler(), num), ("cat", OneHotEncoder(handle_unknown="ignore"), cat)])), ("model", XGBRegressor(n_estimators=20, n_jobs=4, random_state=0))])`. Note `n_jobs=4`, so the reset is observable.
- card: real installed library versions, and `metrics`, CO2 factors, fuel labels and E note copied from Part 1 section 6.2, `category_counts` from the training frame, `reference` = the Toyota reference input with its fake prediction rounded, golden = 20 rows. The vehicles CSV uses the training rows plus `Model`, `vehicle_id`, and official values = target and target × factor.

- [ ] **Step 1: Write the failing tests** in `tests/test_model_store.py`:

```python
def test_load_bundle_ok(fake_models_dir):
    b = load_bundle(fake_models_dir, "v1")
    assert b.card.version == "v1"
    assert b.pipeline.named_steps["model"].get_params()["n_jobs"] == 1
    assert "Toyota" in b.allowed.categories["make"]
    assert b.allowed.numeric["model_year"] == (1995.0, 2026.0)

def test_hash_checked_before_load(fake_models_dir, monkeypatch):
    p = fake_models_dir / "v1" / "carvet_fuel_v1.joblib"
    data = bytearray(p.read_bytes()); data[100] ^= 0xFF; p.write_bytes(data)
    monkeypatch.setattr("joblib.load", lambda *a, **k: pytest.fail("loaded before hash check"))
    with pytest.raises(ModelIntegrityError, match="sha256"):
        load_bundle(fake_models_dir, "v1")

@pytest.mark.parametrize("fname", ["carvet_vehicles_v1.csv", "golden_v1.csv"])
def test_tampered_data_file_refused(fake_models_dir, fname): ...   # append a byte, expect ModelIntegrityError("sha256")

def test_wrong_library_version_refused(fake_models_dir):           # rewrite card libraries.xgboost = "0.0.0"
    ...; with pytest.raises(ModelIntegrityError, match="xgboost"): load_bundle(fake_models_dir, "v1")

def test_reference_mismatch_refused(fake_models_dir): ...          # card reference.fuel_l_100km = 99.0 -> ModelIntegrityError("reference")
def test_unknown_version_refused(fake_models_dir): ...             # load_bundle(dir, "v9") -> ModelIntegrityError
def test_predict_fuel_unrounded(fake_models_dir): ...              # equals pipeline.predict(df)[0] exactly
def test_app_refuses_to_start_on_tampered_model(settings): ...    # with pytest.raises(ModelIntegrityError): with TestClient(create_app(settings)): pass
```
- [ ] **Step 2: Run** `uv run pytest tests/test_model_store.py -v`. Expected: FAIL (import error).
- [ ] **Step 3: Implement** `tests/fake_models.py` and `tests/conftest.py`, then `app/model_store.py`. Wire `load_bundle(settings.models_dir, settings.model_version)` into the `create_app` lifespan as `app.state.bundle`.
- [ ] **Step 4: Run** `uv run pytest -v`. Expected: all pass.
- [ ] **Step 5: Commit:** `git commit -m "feat: hash-verified model store with fail-closed startup"`.

---

### Task T4: Validation, `/predict`, errors, body limit, recorder interface

Implements Part 1 sections 7.2, 7.3, 7.4, 9 ("writes after response"), constraint 2.

**Files:**
- Create: `app/validation.py`, `app/errors.py`, `app/recording.py`, `app/routes/__init__.py`, `app/routes/predict.py`, `tests/test_predict.py`
- Modify: `app/main.py` (handlers, body-limit middleware, router, `app.state.recorder = NullRecorder()`)

**Interfaces:**
- Consumes: `ModelBundle`, `AllowedValues`, `ModelCard` (T3).
- Produces:
  - `class PredictRequest(BaseModel)` with `model_config = ConfigDict(extra="forbid", allow_inf_nan=False)`. Fields: `model_year: StrictInt`, `make: StrictStr`, `vehicle_class: StrictStr`, `engine_size_l: float` (int accepted, `"2.5"` rejected via `Strict()`), `cylinders: StrictInt`, `transmission: StrictStr`, `fuel_type: StrictStr`, `vehicle_id: StrictInt | None = None`
  - `@dataclass class FieldError: field: str; type: str; msg: str; ctx: dict | None = None`, with a `code` property → `"model_year:out_of_range:2027"` for out-of-range years, otherwise `f"{field}:{type}"`
  - `class InputRejected(Exception): errors: list[FieldError]`
  - `@dataclass class InputWarning: field: str; code: Literal["low_data","note"]; msg: str`
  - `def check_inputs(req: PredictRequest, allowed: AllowedValues) -> list[FieldError]`. The hint is the single allowed value equal to `value.strip().casefold()` under casefold. Message: `f"Unknown {label} '{value}'. Did you mean '{hint}'?"`, where label = field name with `_` → space.
  - `def warnings_for(req: PredictRequest, card: ModelCard) -> list[InputWarning]`. low_data message: `f"Only {n} training vehicles with {label} '{value}'."`
  - `app/errors.py`: `def error_response(status: int, errors: list[dict]) -> JSONResponse`, plus handlers that put `RequestValidationError`, `InputRejected`, `HTTPException` (404 → `not_found`) and 413 (`too_large`) into the one list shape. They also set `request.state.error_codes: list[str]` for T8.
  - `app/recording.py`: `@dataclass class PredictionRecord` (all `prediction_log` columns except `id`), `class Recorder(Protocol)` with `record_prediction(rec) -> None`, `record_search_miss(query: str, best_score: float | None) -> None`, `write_metrics(rows: list) -> None`, `purge_older_than(days: int) -> int`, and `status -> Literal["ok","down","disabled"]`. Also `class NullRecorder` (no-ops, status `"disabled"`).
  - `POST /predict` → `{"fuel_l_100km", "co2_g_km", "model_version", "warnings"}`, and `background_tasks.add_task(recorder.record_prediction, rec)` with `vehicle_id=None` (T5 fills it in).
  - Body-limit middleware: 413 when `Content-Length > 2048`, or when the streamed body goes past 2048 bytes.

- [ ] **Step 1: Write the failing tests** in `tests/test_predict.py` (`valid` = the card's reference input as a dict):

```python
def test_predict_ok(client, bundle, valid):
    r = client.post("/predict", json=valid); assert r.status_code == 200
    raw = bundle.predict_fuel(valid)
    assert r.json() == {"fuel_l_100km": round(raw, 2), "co2_g_km": round(raw * 23.02),
                        "model_version": "v1", "warnings": []}

@pytest.mark.parametrize("field,value,etype,hint", [
    ("make", "toyota", "unknown_category", "Toyota"),
    ("make", " Toyota", "unknown_category", "Toyota"),          # Review Focus 2
    ("make", "Tesla", "unknown_category", None),
    ("fuel_type", "Q", "unknown_category", None),
    ("model_year", 2027, "out_of_range", None),
    ("model_year", 1994, "out_of_range", None),
    ("model_year", "2026", "int_type", None),
    ("cylinders", 7.5, "int_type", None),
    ("cylinders", True, "int_type", None),                       # Review Focus 3
    ("engine_size_l", 99.0, "out_of_range", None),
])
def test_predict_rejects(client, valid, field, value, etype, hint):
    r = client.post("/predict", json={**valid, field: value})
    assert r.status_code == 422
    d = r.json()["detail"][0]
    assert d["loc"] == ["body", field] and d["type"] == etype
    if hint: assert d["ctx"]["hint"] == hint and f"Did you mean '{hint}'?" in d["msg"]

def test_extra_field_rejected(client, valid): ...      # {"color": "red"} -> 422, type "extra_forbidden"
def test_nan_rejected(client, valid): ...              # raw body with NaN for engine_size_l -> 422 (Review Focus 1)
def test_body_too_large(client, valid): ...            # 3000-byte body -> 413, detail[0]["type"] == "too_large"
def test_unknown_route_shape(client): ...              # GET /nope -> 404, detail[0]["type"] == "not_found"

@pytest.mark.parametrize("change,expected", [
    ({"fuel_type": "N"}, [("fuel_type", "low_data")]),
    ({"make": "Hummer"}, [("make", "low_data")]),
    ({"fuel_type": "E"}, [("fuel_type", "note")]),
    ({}, []),
])
def test_warnings(client, valid, change, expected): ...   # [(w["field"], w["code"]) for w in warnings] == expected

def test_prediction_recorded_after_response(client, valid, capture_recorder): ...
    # record.fuel_pred == unrounded, record.warning_codes is None, record.latency_ms > 0, record.vehicle_id is None
```
(Add fixtures `bundle`, `valid` and `capture_recorder` to `conftest.py`. `capture_recorder` swaps `app.state.recorder` for a list-backed fake.)
- [ ] **Step 2: Run** `uv run pytest tests/test_predict.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement** the modules listed under Interfaces.
- [ ] **Step 4: Run** `uv run pytest -v`. Expected: all pass.
- [ ] **Step 5: Commit:** `git commit -m "feat: strict input validation and /predict"`.

---

### Task T5: Search, `/search`, `/vehicles`, vehicle matching

Implements Part 1 sections 6.3, 6.4 step 7, 7.6, 7.7, 8.

**Files:**
- Create: `app/search.py`, `app/search_aliases.py`, `app/routes/search.py`, `tests/test_search.py`
- Modify: `app/main.py` (lifespan: load the vehicles CSV, validate every row, build the index), `app/routes/predict.py` (set `vehicle_id`)

**Interfaces:**
- Consumes: `check_inputs`, `PredictRequest` (T4), `ModelBundle` (T3), `Recorder.record_search_miss` (T4).
- Produces:
  - `@dataclass(frozen=True) class VehicleRow`: `vehicle_id: int`, `model: str`, the 7 API fields, `official_fuel: float`, `official_co2: float`. Method `inputs() -> dict` returns the 7 fields.
  - `def load_vehicles(path: Path) -> list[VehicleRow]`
  - `def validate_vehicle_rows(rows: list[VehicleRow], allowed: AllowedValues) -> None`. Raises `ModelIntegrityError(f"vehicle row {id}: ...")`.
  - `def normalize(text: str) -> str` and `def compact(text: str) -> str`. `ALIASES: dict[str, str]` and `def apply_aliases(normalized: str) -> str`, which replaces whole tokens.
  - `MIN_SCORE = 70.0`, `MAX_LIMIT = 10`
  - `@dataclass class NameHit: make: str; model: str; score: float; years: list[int]`
  - `class SearchIndex(rows)` with `.rows`, `search(q, year=None, make=None, limit=10) -> tuple[list[NameHit], float | None]` (hits, best score seen even if below the threshold), `variants(make, model, year) -> list[VehicleRow] | None` (`None` = unknown name), and `get(vehicle_id) -> VehicleRow | None`
  - `GET /search` (`q` 2 to 50 characters after `strip()`, else 422 `query_length`; `limit` 1 to 10) and `GET /vehicles` (unknown name → 404 `not_found`). A search with no hits schedules `record_search_miss(normalize(apply_aliases(q)), best)`.

- [ ] **Step 1: Write the failing tests** in `tests/test_search.py`:

```python
@pytest.mark.parametrize("raw,norm,comp", [
    ("Ford F-150", "ford f150", "fordf150"), ("CR-V", "crv", "crv"),
    ("  Rav 4 ", "rav 4", "rav4"), ("Citroën", "citroen", "citroen")])
def test_normalize(raw, norm, comp): assert normalize(raw) == norm and compact(raw) == comp

@pytest.mark.parametrize("q,out", [("chevy silverado", "chevrolet silverado"), ("vw golf", "volkswagen golf")])
def test_aliases(q, out): assert apply_aliases(q) == out

@pytest.mark.parametrize("q,make,model", [
    ("toyta rav4", "Toyota", "RAV4 AWD"), ("hundai", "Hyundai", "Tucson"), ("f150", "Ford", "F-150"),
    ("crv", "Honda", "CR-V"), ("chevy silverado", "Chevrolet", "Silverado"), ("vw golf", "Volkswagen", "Golf")])
def test_typo_search(client, q, make, model):
    res = client.get("/search", params={"q": q}).json()["results"]
    assert (make, model) in [(h["make"], h["model"]) for h in res[:3]]
    assert all(h["score"] >= 70 for h in res) and res == sorted(res, key=lambda h: -h["score"])

@pytest.mark.parametrize("q", ["qxzvbn", "--", "Citroën"])          # Review Focus 4
def test_no_match_is_empty_200(client, q): ...                       # 200, results == []
@pytest.mark.parametrize("q", ["a", "  a  ", "x" * 51])
def test_query_length(client, q): ...                                # 422, type "query_length"
def test_limit_bounds(client): ...                                   # limit=11 -> 422, limit=1 -> len <= 1
def test_year_filter(client): ...                                    # q="rav4", year=2005 -> no "RAV4 Hybrid AWD"
def test_miss_recorded(client, capture_recorder): ...                # q="qxzvbn" -> one miss ("qxzvbn", float or None)
def test_vehicles_exact(client): ...                                 # every returned row passes check_inputs; has "official"
def test_vehicles_unknown_name_404(client): ...
def test_vehicles_known_name_no_rows_for_year(client): ...           # "RAV4 Hybrid AWD", 2000 -> 200, []
def test_vehicle_id_kept_when_inputs_match(client, capture_recorder): ...
@pytest.mark.parametrize("case", ["edited_engine", "unknown_id"])    # Review Focus 5
def test_vehicle_id_dropped(client, capture_recorder, case): ...     # 200, record.vehicle_id is None
def test_startup_refuses_invalid_vehicle_row(fake_models_dir): ...   # add a "Tesla" row, re-hash in card -> ModelIntegrityError("vehicle row")
```
- [ ] **Step 2: Run** `uv run pytest tests/test_search.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement** the modules. The approach for `search`: score each index entry with `rapidfuzz` against `make model`, `model`, and their compact forms, and keep the best score. The scorer is the implementer's choice (Part 1 section 16). Ties are broken by latest year.
- [ ] **Step 4: Run** `uv run pytest -v`. Expected: all pass.
- [ ] **Step 5: Commit:** `git commit -m "feat: typo-tolerant search and vehicle lookup"`.

---

### Task T6: `/meta` and `/health`

Implements Part 1 sections 7.5 and 10 (`/health`).

**Files:**
- Create: `app/routes/meta.py`, `app/routes/health.py`, `tests/test_meta_health.py`

**Interfaces:**
- Consumes: `ModelBundle`, `SearchIndex.rows`, `Recorder.status`.
- Produces: `GET /meta` in exactly the section 7.5 shape. `values` are the encoder categories in encoder order. `low_data` lists the values with `category_counts < low_data_threshold`. `accuracy.summary = f"Typical error {test.rmse:.2f} L/100 km; about {time_check.rmse:.2f} for a vehicle unlike anything in the data."`. `GET /health` → `{"status": "ok", "model_version", "model_sha256_ok": True, "search_rows": int, "db": recorder.status, "uptime_s": int}`.

- [ ] **Step 1: Write the failing tests:**

```python
def test_meta(client, bundle):
    m = client.get("/meta").json()
    assert m["model_version"] == "v1"
    assert m["fields"]["model_year"] == {"type": "int", "min": 1995, "max": 2026}
    assert m["fields"]["make"]["values"] == list(bundle.allowed.categories["make"])
    assert m["fields"]["make"]["low_data"] == ["Hummer"] and m["fields"]["fuel_type"]["low_data"] == ["N"]
    assert m["fields"]["fuel_type"]["labels"]["X"] == "Regular gasoline"
    assert m["accuracy"]["typical_rmse"] == 0.631 and m["accuracy"]["new_vehicle_rmse"] == 0.888
    assert m["accuracy"]["summary"].startswith("Typical error 0.63 L/100 km; about 0.89")
    assert m["co2_factors"]["D"] == 26.95 and m["notes"][0]["value"] == "E"

def test_health(client, bundle):
    h = client.get("/health").json()
    assert h["status"] == "ok" and h["model_sha256_ok"] is True and h["db"] == "disabled"
    assert h["search_rows"] == len(client.app.state.search.rows) and h["uptime_s"] >= 0
```
(The fake card copies the section 6.2 metrics, so 0.631 and 0.888 hold.)
- [ ] **Step 2: Run** `uv run pytest tests/test_meta_health.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement** both routes.
- [ ] **Step 4: Run** `uv run pytest -v`. Expected: all pass.
- [ ] **Step 5: Commit:** `git commit -m "feat: /meta and /health"`.

---

### Task T7: Database recorder, schema, migrations, retention

Implements Part 1 sections 9, 9.1, 9.3.

**Files:**
- Create: `app/db.py`, `migrations/001_init.sql` (exactly section 9.1), `scripts/migrate.py`, `tests/test_db.py`
- Modify: `app/main.py` (`app.state.recorder = make_recorder(settings.db_url)`)

**Interfaces:**
- Consumes: `PredictionRecord`, `Recorder` (T4).
- Produces:
  - `metadata` with SQLAlchemy `Table`s `prediction_log`, `search_miss`, `request_metrics` (same columns as `001_init.sql`)
  - `class DbRecorder(Recorder)`: `__init__(self, engine: Engine)`, `failures: int`, and `status` = `"ok"` if the last write or ping succeeded, otherwise `"down"`. Every method catches `SQLAlchemyError`, logs it, increments `failures`, and never raises.
  - `def make_recorder(db_url: str) -> Recorder` (`NullRecorder` when empty, otherwise a `DbRecorder` with `pool_pre_ping=True`, a `connect_timeout` of 3 s, and a background ping retry)
  - `@dataclass class MetricsRow`: the `request_metrics` columns (T8 fills these in)
  - `scripts/migrate.py`: `def apply_migrations(engine: Engine, migrations_dir: Path) -> list[str]` (applies `NNN_*.sql` files in order, skips the versions already in `schema_migrations`, and returns the ones applied), plus a `main()` that reads `CARVET_MIGRATE_DB_URL`

- [ ] **Step 1: Write the failing tests** (SQLite engine with `metadata.create_all`, which is enough for the Core inserts):

```python
def test_record_prediction(sqlite_recorder): ...      # one row, all columns equal the PredictionRecord
def test_record_search_miss(sqlite_recorder): ...
def test_write_metrics_with_error_codes(sqlite_recorder): ...   # error_codes JSON round-trips
def test_purge_older_than(sqlite_recorder): ...       # rows at now-400d deleted, now-10d kept, returns count
def test_unreachable_db_never_raises():
    r = make_recorder("mysql+pymysql://u:p@127.0.0.1:1/carvet")
    r.record_prediction(sample_record()); assert r.failures == 1 and r.status == "down"
def test_app_works_with_db_down(fake_models_dir, valid): ...   # db_url unreachable -> /predict 200, /health db == "down"
def test_sql_matches_metadata():
    # regex-extract table and column names from migrations/001_init.sql; equal to metadata (except schema_migrations)
def test_apply_migrations_order_and_idempotent(tmp_path): ...   # 2 SQLite-compatible files -> ["001_a","002_b"], second run -> []
```
- [ ] **Step 2: Run** `uv run pytest tests/test_db.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement** `app/db.py`, `migrations/001_init.sql` and `scripts/migrate.py`.
- [ ] **Step 4: Run** `uv run pytest -v`. Expected: all pass (`test_unreachable_db_never_raises` takes about 3 s).
- [ ] **Step 5: Commit:** `git commit -m "feat: MySQL recorder, schema and migrations"`.

---

### Task T8: Metrics, JSON logs, internal stats, host gate, flush loop

Implements Part 1 sections 7.1 (`/internal` gate), 9.3 (daily purge), 10.

**Files:**
- Create: `app/metrics.py`, `app/logging_setup.py`, `app/routes/internal.py`, `tests/test_metrics.py`
- Modify: `app/main.py` (metrics middleware, logging, background loop in the lifespan)

**Interfaces:**
- Consumes: `request.state.error_codes` (T4), `Recorder.write_metrics` and `purge_older_than` (T7), `MetricsRow` (T7).
- Produces:
  - `class Metrics` with `observe(route: str, status: int, latency_ms: float, error_codes: list[str]) -> None`, `snapshot() -> dict` (per route: `count`, `status_2xx/4xx/5xx`, `p50_ms`, `p95_ms`, `error_codes`, plus `since`), and `drain_completed_minutes(now: datetime) -> list[MetricsRow]` (only minutes before `now`'s minute, removed once returned)
  - Route labels: the matched route path without the slash (`"predict"`, `"search"`, `"vehicles"`, `"meta"`, `"health"`, `"internal"`), and `"other"` for anything unmatched
  - `async def flush_once(app: FastAPI, now: datetime) -> None`, and a lifespan loop that calls it every 60 s and calls `purge_older_than(365)` once a day. It runs only when `recorder.status != "disabled"`.
  - `def require_admin_host(request: Request) -> None` (404 `not_found` unless `settings.admin_host` is non-empty and equals the `Host` header without the port). `GET /internal/stats` → `metrics.snapshot()`.
  - Log line (JSON, stdout): `{"ts", "request_id", "route", "status", "latency_ms", "model_version"}`, where `request_id` = the `cf-ray` header, otherwise `uuid4().hex`.

- [ ] **Step 1: Write the failing tests:**

```python
def test_metrics_percentiles(): ...           # observe 1..100 ms -> p50 == 50.5 (+-1), p95 == 95.05 (+-1)
def test_drain_completed_minutes_only(): ...  # obs at 10:00:30 and 10:01:10, drain at 10:01:20 -> one row (10:00), then []
def test_stats_after_requests(admin_client, valid):
    admin_client.post("/predict", json=valid); admin_client.post("/predict", json=valid)
    admin_client.post("/predict", json={**valid, "model_year": 2027})
    s = admin_client.get("/internal/stats").json()["routes"]["predict"]
    assert (s["count"], s["status_2xx"], s["status_4xx"]) == (3, 2, 1)
    assert s["error_codes"] == {"model_year:out_of_range:2027": 1}
@pytest.mark.parametrize("admin_host,host", [("carvet-admin.test", "api.test"), ("", "carvet-admin.test")])
def test_internal_hidden(fake_models_dir, admin_host, host): ...   # 404 not_found
def test_log_line(client, valid, capsys): ...  # header cf-ray: abc -> JSON line with request_id "abc", route "predict",
                                               # and no "make" / body content anywhere in the line
async def test_flush_once_writes_rows(app_with_capture_recorder): ...
```
(Fixture `admin_client`: `Settings(admin_host="carvet-admin.test")`, a client with `headers={"host": "carvet-admin.test"}`.)
- [ ] **Step 2: Run** `uv run pytest tests/test_metrics.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement** the modules.
- [ ] **Step 4: Run** `uv run pytest -v`. Expected: all pass.
- [ ] **Step 5: Commit:** `git commit -m "feat: request metrics, JSON logs and internal stats"`.

---

### Task T9: Dashboard, monitoring SQL, monitoring log

Implements Part 1 section 10 (dashboard, monthly protocol).

**Files:**
- Create: `app/dashboard.py`, `app/templates/dashboard.html`, `scripts/monitoring_report.sql`, `docs/monitoring-log.md` (a heading plus a table template: Date | Checked by | MAE | Drift flags | Search misses | Action), `tests/test_dashboard.py`
- Modify: `app/routes/internal.py` (`GET /internal/dashboard?days=1|7|30`, default 1)

**Interfaces:**
- Consumes: `DbRecorder.engine` (T7), `SearchIndex.get` (T5), `ModelCard` (T3), `require_admin_host` (T8).
- Produces: `def fetch_dashboard(engine: Engine, days: int, index: SearchIndex, card: ModelCard) -> dict` with keys `traffic` (per-minute rows), `errors` (top 20 error codes), `search_misses` (top 20 normalized queries with counts), `input_mix` (per-field `{value: {"logged_share", "training_share"}}`, plus a `drift_flags` list for differences over 10 points), and `accuracy` (`{"n", "mae", "threshold_mae": 0.617, "threshold_rmse": 0.888}`, where MAE is over logged rows with `vehicle_id`, against `index.get(id).official_fuel`).

- [ ] **Step 1: Write the failing tests** (seed the SQLite tables directly):

```python
def test_accuracy_mae(seeded): ...        # 2 rows with vehicle_id, errors 0.2 and 0.4 -> n == 2, mae == pytest.approx(0.3)
def test_drift_flag(seeded): ...          # 100% fuel_type "E" logged -> "fuel_type:E" in drift_flags
def test_top_misses(seeded): ...          # ordered by count desc
def test_dashboard_page(admin_client_db): ...   # 200, text/html, contains "Carvet monitoring" and "chart"
def test_dashboard_db_disabled(admin_client): ... # 200, contains "Database not configured"
def test_dashboard_hidden(client): ...    # without the admin host -> 404
```
- [ ] **Step 2: Run** `uv run pytest tests/test_dashboard.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement** `fetch_dashboard`, the template (Chart.js loaded from cdnjs with an exact version; vendoring it is fine too), the route, and `monitoring_report.sql`, which runs the same three checks as Part 1 section 10's monthly protocol as plain MySQL queries.
- [ ] **Step 4: Run** `uv run pytest -v`. Expected: all pass.
- [ ] **Step 5: Commit:** `git commit -m "feat: internal monitoring dashboard and report"`.

---

### Gate G1 (team): produce the real model files

The team applies `docs/005-backend-export-guide.md` to `CarVet.ipynb`, runs it locally with `uv`, completes its "Done when" list, and commits the notebook with outputs, plus the 4 files, to the notebook repo. Then send the builder the **notebook commit SHA**. T10 can't start without it.

---

### Task T10: Real `models/v1/` and real-model tests

Implements Part 1 sections 2 (reference check), 6.1, 11 (reference, golden, integrity), constraint 4.

**Files:**
- Create: `models/v1/carvet_fuel_v1.joblib`, `models/v1/carvet_fuel_v1.json`, `models/v1/carvet_vehicles_v1.csv`, `models/v1/golden_v1.csv` (copied from the G1 commit, model renamed), `tests/test_real_model.py`

**Interfaces:**
- Consumes: everything above, with `Settings()` defaults (`models_dir=Path("models")`).

- [ ] **Step 1: Copy the files** from the notebook repo at the G1 SHA (`git -C <notebook> show <sha>:<file> > models/v1/<name>`). Expected: `shasum -a 256 models/v1/*` equals the card's three hashes.
- [ ] **Step 2: Write the tests** in `tests/test_real_model.py` (fixture `real_client` = `with TestClient(create_app(Settings(db_url="")))`):

```python
def test_reference_prediction(real_client):
    r = real_client.post("/predict", json={"model_year": 2026, "make": "Toyota",
        "vehicle_class": "Sport utility vehicle: Small", "engine_size_l": 2.5, "cylinders": 4,
        "transmission": "AV", "fuel_type": "X"}).json()
    assert (r["fuel_l_100km"], r["co2_g_km"]) == (5.83, 134)

def test_golden(real_client):
    b = real_client.app.state.bundle
    g = pd.read_csv("models/v1/golden_v1.csv")
    preds = b.pipeline.predict(g[b.card.features])
    assert np.max(np.abs(preds - g["prediction"])) <= 1e-6

def test_card_pins(real_client): ...   # sha256_file(model) == card.sha256;
                                        # card.equivalence_check.reference_sha256 == "f18867f934473c3e598a9054683072e82acd0aa99c425de389bef4e99b059d65"
def test_category_sizes(real_client): ...   # len(categories) == {"make": 56, "vehicle_class": 17, "transmission": 30, "fuel_type": 5}
                                             # numeric["model_year"] == (1995.0, 2026.0)
@pytest.mark.parametrize("q,make,model_contains", [("toyta rav4", "Toyota", "RAV4"), ("hundai", "Hyundai", ""),
    ("f150", "Ford", "F-150"), ("crv", "Honda", "CR-V"), ("chevy silverado", "Chevrolet", "Silverado"),
    ("vw golf", "Volkswagen", "Golf")])
def test_real_typos(real_client, q, make, model_contains): ...   # a top-3 hit with that make and model_contains in model
@pytest.mark.parametrize("change,code", [({"fuel_type": "N"}, ("fuel_type", "low_data")),
    ({"make": "Hummer", "model_year": 2008}, ("make", "low_data")), ({"fuel_type": "E"}, ("fuel_type", "note"))])
def test_real_warnings(real_client, change, code): ...   # code in the returned warnings
```
(For the Hummer case, use real values from a Hummer row in the vehicles CSV, not the Toyota reference specs, so that only `make` changes the warning set.)
- [ ] **Step 3: Run** `uv run pytest -v`. Expected: all pass. If the golden test fails by less than `1e-4`, follow Part 1 section 11 (loosen and record why). Anything larger is a stop and report.
- [ ] **Step 4: Commit:** `git commit -m "feat: add model v1 from notebook <sha>"`. The message body names the notebook commit SHA.

---

### Task T11: Container, compose, runbook, backups

Implements Part 1 sections 6.5, 9.4, 12 (container, secrets), 14 (Docker, compose).

**Files:**
- Create: `Dockerfile`, `.dockerignore`, `compose.yaml`, `.env.example` (every `CARVET_*` var with placeholder values and comments, no real secrets), `scripts/backup_mysql.sh`, `docs/deploy.md`
- Modify: `README.md` (a deploy section linking to `docs/deploy.md`)

**Interfaces:**
- Consumes: the app (T2 to T10), `scripts/migrate.py` (T7).
- `docs/deploy.md` sections, in order: Overview diagram (copy of Part 1 section 5); VM setup (Ubuntu, Docker, `ufw` allow 8000 from `<cloudflared-ip>` only); MySQL CT (a version check, `CREATE DATABASE carvet`, `CREATE USER 'carvet_app'@'<api-vm-ip>'`, `GRANT SELECT, INSERT, DELETE ON carvet.*`, firewall 3306 from `<api-vm-ip>` only); Migrations (`CARVET_MIGRATE_DB_URL=... uv run python scripts/migrate.py`); Tunnel hostnames (`api.<domain>`, `carvet-admin.<domain>`); Access apps (service token, team emails); Worker secrets; Deploy; Rollback (Part 1 section 6.5); Backups (cron line for `scripts/backup_mysql.sh`, 14-day retention, copy target); Monthly monitoring (Part 1 section 10 protocol).

- [ ] **Step 1: Write** the `Dockerfile`: `python:3.14-slim@sha256:<digest>`, `apt-get install --no-install-recommends libgomp1`, uv copied from `ghcr.io/astral-sh/uv:<exact tag>`, `uv sync --locked --no-dev`, a non-root user `carvet` (uid 10001), `COPY app models migrations scripts`, `CMD ["uv","run","--no-sync","uvicorn","app.main:app","--host","0.0.0.0","--port","8000","--workers","1","--proxy-headers"]`. `.dockerignore` excludes `.git`, `.venv`, `tests`, `.env*`.
- [ ] **Step 2: Write** `compose.yaml`: service `api`, `build: .`, `env_file: .env`, `read_only: true`, `tmpfs: [/tmp]`, `ports: ["8000:8000"]`, `restart: unless-stopped`, `logging: {driver: json-file, options: {max-size: "10m", max-file: "5"}}`, `healthcheck` on `/health`.
- [ ] **Step 3: Verify the image.** Run `docker compose build`, then `cp .env.example .env` (set `CARVET_ENV=prod`, empty DB URL), `docker compose up -d`, then `curl -s localhost:8000/health`.
  Expected: `"model_sha256_ok":true`, `"db":"disabled"`. Then check that `curl -s -o /dev/null -w "%{http_code}" localhost:8000/docs` gives `404`, that `docker compose exec api id -u` gives `10001`, and that `docker compose exec api touch /app/x` fails with "Read-only file system". Finish with `docker compose down`.
- [ ] **Step 4: Write** `scripts/backup_mysql.sh` (`set -euo pipefail`, `mysqldump --single-transaction carvet | gzip > <dir>/carvet-$(date +%F).sql.gz`, delete files older than 14 days, credentials from `~/.my.cnf`, not arguments) and `docs/deploy.md`. Check with `bash -n scripts/backup_mysql.sh` (exit 0).
- [ ] **Step 5: Commit:** `git commit -m "feat: container, compose, deploy runbook and backups"`.

---

### Gate G2 (you): homelab and Cloudflare

Follow `docs/deploy.md` on the real machines: VM, firewall, MySQL user, migrations, tunnel hostnames, Access apps, then the first deploy. Done when `/health` through `carvet-admin.<domain>` shows `db: "ok"` and the dashboard loads.

### Final review (Opus 5.5)

Whole-branch review against Part 1 and the Global Constraints, focused on the Review Focus list and on the interfaces where tasks meet (state names, recorder calls, error codes). Then open one PR from `feat/backend-v1`.
