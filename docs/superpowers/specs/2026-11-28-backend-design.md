# Carvet Backend Design

Status: agreed design, not yet implemented. Date: 2026-11-28.
This document is the design of record. The implementation plan is in `docs/superpowers/plans/2026-11-28-backend-v1.md`. We do not use an issue tracker, so changes to the design or the plan go in these two files.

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
            carvet-api.<domain>  (Cloudflare Access: service-token policy)
                     │  existing Cloudflare Tunnel (existing cloudflared host)
                     ▼
            Ubuntu VM: Docker Compose, container "api" (FastAPI, port 8000)
                     │
                     ▼
            existing MySQL CT: database "carvet"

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
5. Extract the allowed values: categories from the fitted OneHotEncoder (`preprocess` → `cat`), and numeric min and max from the fitted MinMaxScaler (`preprocess` → `num`, `data_min_`/`data_max_`). Then check that the card covers them: a `co2_factors` entry for every fuel type the encoder knows, and `category_counts` for all four category columns. A gap would make some requests fail with 500, so it stops startup instead.
6. Run the reference input from the card and require it to round to 5.83 / 134.
7. Load the vehicles CSV, validate **every row** with the same validator `/predict` uses, and build the search index.
8. Connect to MySQL if `CARVET_DB_URL` is set. A failure here does **not** stop startup. It sets `db: "down"` and retries in the background.

### 6.5 Rollback and new versions

- Rollback: set `CARVET_MODEL_VERSION=<previous>` in `.env`, then run `docker compose up -d`. Every version is in the image. Model-only rollback works only between versions with the same ML library pins; otherwise roll back the code (the startup version check refuses a mismatch).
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
| `GET /` | **no** | On the admin host only: `307` redirect to `/internal/dashboard`. On any other host: 404 |

`/internal/*` returns 404 unless the request `Host` header equals `CARVET_ADMIN_HOST`
(`carvet-admin.<domain>`, which is only reachable through Cloudflare Access with the team email policy).
cloudflared forwards the original Host by default. Also, the Worker allowlist never forwards `/internal/*`.
There is no firewall, so a client on the home network can reach port 8000 directly and send that Host header.
This is an accepted risk (section 12): the dashboard holds no personal data.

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
- **Aliases:** `app/search_aliases.py` is a small dict applied to query tokens before matching: `chevy→chevrolet`, `vw→volkswagen`, `merc / mercedes / benz→mercedes-benz`, `landrover→land rover`, and so on. New aliases come from the `search_miss` data. When the query already spells an alias's expansion out over that token and the next one (`mercedes benz`, `alfa romeo`), both tokens become the expansion once, so the make is never doubled.
- **Matching:** rapidfuzz, scoring the query against `make + model`, `model` alone, and their compact forms, and taking the best score per entry. That way both "toyta rav4" and "crv" work. The exact scorer (e.g. `WRatio` vs `token_set_ratio`) is the builder's call. The search tests in section 11 are the acceptance criteria.
- **Misses:** if no result reaches 70 on a search **without** `year` or `make` filters, insert `(normalized_query, best_score)` into `search_miss`. A filtered search that finds nothing is not a miss: the name may be fine and the filter removed the hits. Inserts happen after the response is sent.
- **Frontend side:** a 250 ms debounce, no request under 2 characters, and stale responses dropped (`latest-guard.ts` already exists).

## 9. Database (existing MySQL CT)

- Database `carvet`. App user `carvet_app` with only `SELECT, INSERT, DELETE` on `carvet.*`. Migrations run manually with an admin user.
- Driver: SQLAlchemy 2 Core + PyMySQL (connection pooling, no ORM).
- All writes happen **after the response is sent** (FastAPI background tasks). DB errors are caught, logged (with the table name), and counted, and never fail a request. While the DB is marked down, writes are skipped and counted without connecting, so an outage cannot tie up worker threads on connect or pool timeouts; the retry ping restores writing. `CARVET_DB_URL` empty means DB disabled (tests, local dev). Only real connection problems mark it down (MySQL client errors 2002/2003/2005/2006/2013/2055, too many connections 1040, login or host refusals 1045/1129/1130, a pool timeout, an invalidated connection); a server answer such as an unknown column, a missing grant, a lock wait timeout or a deadlock counts as a failed write while the DB stays "ok". On shutdown the in-memory metric buckets (including the current minute) are flushed once, so a restart or deploy loses none. `db_write_failures` moves on only after a metrics batch is written, so failures during an outage are reported by the first flush after it. Migrations are split into statements by a quote-aware splitter, so `;` and `--` inside string literals are safe. A pool timeout (every pooled connection busy) is a dropped write, not an outage; the pool has 10 connections plus 30 overflow, matching AnyIO's 40 worker threads. The daily purge is skipped while the DB is down and is not counted as a write failure. If a metrics batch hits a duplicate key (the wall clock stepped back over a flushed minute), the rows are inserted one by one so only the duplicate is dropped; the in-memory buckets also move a request for an already flushed minute into the next minute. A failed migration statement reports which statements of its file were already applied and how to finish the file by hand. `CARVET_LOG_LEVEL` must be DEBUG, INFO, WARNING, ERROR or CRITICAL (any case); anything else is a clear settings error at startup. A MySQL read timeout (2013 "timed out", from the 5 s read/write timeout) is a failed write too: the server is slow, and a server that is really gone fails the next connect with 2003. While the DB is down the daily purge is retried on the next flush tick instead of a day later. `write_metrics` returns the rows it could not write, and the failure count only moves on when the row carrying it was written. Each request is counted in the minute its response finished (not when its background write ended), and a request answered before routing (such as a 413) counts under the route its path names. Migrations run raw SQL (`exec_driver_sql` with `no_parameters`), so `:name` and `%` inside a literal are kept as written. A purge that fails is retried on the next tick. In the row-by-row fallback, `write_metrics` reports exactly the rows that were not written. Error responses keep the exception's headers (for example `Allow` on a 405). The dashboard window starts at the first chart bucket (hour, 6 hours or day), so the first point is a whole period.
- Migrations: `migrations/NNN_name.sql` files, applied in order by `scripts/migrate.py`, recorded in `schema_migrations`. The script is interactive: it asks for the host, port, database, admin user and password (hidden), builds the URL itself (no manual encoding), lists the pending migrations and applies them only after a `y`. Nothing is read from `.env`. `CARVET_MIGRATE_DB_URL` (a full URL in the shell) skips the questions for scripted runs. The app never changes the schema; migrations run again whenever an update adds a file.
- One-time DB setup (create database, `carvet_app` user and grants) is a SQL snippet in `docs/deploy-proxmox.md`.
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
  instance     VARCHAR(64) NOT NULL DEFAULT '',  -- added by 002: host-pid-random of the writing process
  PRIMARY KEY (minute, route, instance)          -- 001 had (minute, route)
);
```

`instance` (migration `002_request_metrics_instance.sql`) lets two processes, such as replicas or the old and new
pod during a rolling update, flush the same minute without a primary-key collision. Readers sum the rows per
minute and route, so nothing else changes.

`error_codes` holds codes only, never full request bodies. Rejected `model_year` values are kept
inside the code (e.g. `:2027`), because years after 2026 are a drift signal. No other rejected values are kept.
An unknown car name on `/vehicles` keeps the normal 404 response but records the code `vehicle_not_found`, so it is not mistaken for someone opening an address that does not exist. Codes for `/predict` body fields are `<field>:<type>` (for example `make:missing`); codes for query parameters start
with `query.` (for example `query.make:missing` from `/vehicles`, `query.q:query_length` from `/search`), so the two
sources stay apart on the dashboard.

### 9.2 Privacy: what is not logged

No visitor IP addresses (the API only sees the Worker anyway), no user agent, no `CF-*` headers, no cookies, no
user or session identifiers, no request bodies in stdout logs, and no search text in the database except normalized misses.
None of the stored data is personal information.

uvicorn's default access log stays on. Each line has the connecting address and the request path with its query string,
for example `<cloudflared-host-ip> - "GET /search?q=toyota+rav4 HTTP/1.1" 200`. For tunnel traffic that address is the
cloudflared host's LAN address, never a visitor's (uvicorn ignores `X-Forwarded-For` from hosts other than localhost).
A LAN client that calls port 8000 directly appears with its LAN address. Search text in these lines is car names, not
personal data. These lines live only in the Docker json-file logs, which rotate at 5 x 10 MB.

### 9.3 Retention

The app runs one daily background job that deletes rows older than 12 months from `prediction_log`,
`search_miss` and `request_metrics`.

### 9.4 Backups

A nightly cron job on the MySQL CT (or wherever existing DB backups run) does `mysqldump --single-transaction carvet | gzip`,
keeps 14 days, and copies the dumps to the existing Proxmox backup storage. Script: `scripts/backup_mysql.sh`.
If the CT already has dump-based backups, add `carvet` to them instead.

## 10. Observability

- **Edge:** `"observability": {"enabled": true}` in the frontend `wrangler.jsonc`. The Cloudflare dashboard shows `/api/*` requests, errors and latency.
- **Logs:** one JSON line per request to stdout: `ts, request_id, route, status, latency_ms, model_version`, next to uvicorn's own access line (section 9.2). `request_id` is the `cf-ray` header if present, otherwise a generated UUID. Docker log rotation is set in compose (`max-size: 10m`, `max-file: 5`).
- **In-memory counters** per route: count, status classes, error codes, latency samples. Served at `/internal/stats` (since the last restart).
- **Flush:** every 60 s, the previous minute's counters are written as rows to `request_metrics`. If the DB is down, that minute is dropped and counted in the logs.
- **`/health`:** `{status: "ok", model_version, model_sha256_ok: true, search_rows, db: "ok"|"down"|"disabled", uptime_s}` (`disabled` when `CARVET_DB_URL` is empty). It returns 200 whenever predictions work, and stays 200 while MySQL is down.
- **`/internal/dashboard`:** one server-rendered HTML page with Chart.js, ranges 24 h / 7 d / 30 d, written so a non-technical team member can read it:
  0. A plain-language summary: one overall status line, headline numbers (predictions, searches, share of invalid input, typical answer time) and four checks with an icon and a word (Good / Check / Problem / Info): service failures (any 5xx is a problem), prediction accuracy (MAE above 0.617 needs a look), cars people ask about (any drift flag), searches with no result. Automatic health checks are counted separately, not as usage.
  1. Usage over time (predictions, searches, form loads), problems over time (invalid input and failures as stacked columns), and prediction answer time (typical p50 and worst-minute p95), one point per hour (24 h), 6 hours (7 d) or day (30 d), empty periods shown as zero.
  2. Top `error_codes`, each explained in a sentence (for example "Model year 2027 is outside the years the model knows").
  3. Top search misses (alias candidates).
  4. Input mix vs training: share of each fuel type, top makes, classes, and year bands in `prediction_log` (rows of the model version being served only) vs `category_counts`, as paired bars, with values that drift by more than 10 points marked. The make chart shows the top 10 makes in real requests plus every flagged make. With no logged predictions in the period the mix charts are empty ("No requests yet"). `/internal/stats` notes that its percentiles cover the last 10,000 requests per route while its counts cover the whole process lifetime.
  5. Accuracy: MAE of `fuel_pred` vs official Combined for logged rows with `vehicle_id` of the model version being served, shown on a meter against the 0.617 MAE limit, with the 0.888 time-check RMSE in the table.
  Every chart has a "Show the numbers" table, light and dark themes use a colorblind-checked palette, and a short glossary explains the terms. Behind Cloudflare Access, the header shows the signed-in email (from `Cf-Access-Authenticated-User-Email`, display only) and a **Log out** link to `/cdn-cgi/access/logout`, which ends the Access session. Without that header (local or direct LAN access) the link is hidden.
- **`scripts/monitoring_report.sql`:** the same queries as plain SQL, for the ARTI409 write-up and as a backup.
- **Prometheus (`/metrics` on port 9000):** controlled by `CARVET_METRICS_PORT` (default `9000`, `0` disables), bound to `0.0.0.0` on a dedicated `prometheus_client` HTTP server (never on port `8000`, never in the Kubernetes Service or Cloudflare tunnel; cluster pods can scrape it since there are no NetworkPolicies, which is accepted because labels carry no user input or secrets). Exposes `carvet_http_requests_total{route,status}`, `carvet_http_request_duration_seconds{route}` (buckets `0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5`), `carvet_errors_total{route,code}` (normalizing `model_year:out_of_range*` to `model_year:out_of_range`), `carvet_db_up`, `carvet_db_enabled`, `carvet_db_write_failures_total`, `carvet_model_info{app_version,model_version}`, `carvet_search_rows`, plus `process_*` (Linux) and `python_*` (with `_created` series disabled). Metrics are per process and summed across pods by Prometheus, so the `replicas: 1` limit no longer applies to them (`/internal/stats` and `request_metrics` rows remain per process). Kubelet probes call `/health` every few seconds so `route="health"` dominates request counts; keep counting it, and filter `route!="health"` in dashboards and error-rate alerts, e.g. `sum(rate(carvet_http_requests_total{route!="health",status=~"5.."}[5m])) / sum(rate(carvet_http_requests_total{route!="health"}[5m]))`.
- **Alerting:** Initially no alerting was configured; the Prometheus metrics on port `9000` now make alerting possible (alert rules and dashboards live outside this repo).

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

### 11.1 Manual API testing with Bruno

A [Bruno](https://www.usebruno.com/) collection in `bruno/` lets the team call every endpoint by hand against a running API, before and while the frontend is wired up. It does not replace pytest, which stays the gate in CI. The collection is not run in CI (it needs a running server, and pytest already covers the same cases).

- **Format:** classic `.bru` files with `bruno.json` at the collection root, so both the Bruno app and the Bruno CLI (`@usebruno/cli`, exact version pinned in the README) can open it.
- **Environments** (`bruno/environments/`):
  - `local`: `http://localhost:8000`, for a dev server or `docker compose up` on your own machine. The admin host is `localhost`, so run the API with `CARVET_ADMIN_HOST=localhost`.
  - `homelab`: straight to the VM over the home network (`http://<api-vm-ip>:8000`), with the `Host: carvet-admin.<domain>` header on `/internal/*` requests. This uses the LAN access accepted in section 12.
  - `tunnel`: `https://carvet-api.<domain>` with the `CF-Access-Client-Id` / `CF-Access-Client-Secret` headers of the Worker's service token. `/internal/*` is not available here, because `carvet-admin.<domain>` needs an email login.
- **No secrets or real addresses in git:** the environment files only reference `{{process.env.NAME}}`. The values live in `bruno/.env` (git-ignored); `bruno/.env.example` lists the names with placeholders.
- **Requests**, one folder per area, each with a `tests` block that checks the status and the key fields. Folder and request names start with a number (`1-health-meta` to `5-internal`, `1. ...` inside each folder, matching `seq`), so Bruno lists them in run order:
  - health and meta: `/health`, `/meta`;
  - predict: the reference input (5.83 L/100 km, 134 g/km, no warnings), the `N` low-data and `E` note warnings, and 422 cases (`"toyota"` with hint `Toyota`, year 2027, an extra field, `"cylinders": true`, a `NaN` value);
  - search and vehicles (standalone): a gibberish query (empty list), a `year` filter, a too-short query (422), an unknown name (404);
  - pick and predict, a separate folder for the chained flow: `1. Search` (`toyta rav4`, Toyota RAV4 in the top 3), `2. Vehicles` for the picked name, `3. Predict` with its `vehicle_id`, passed through Bruno variables. Steps 2 and 3 stop with a clear message if step 1 has not run;
  - internal: `/internal/stats` and `/internal/dashboard` with the admin Host (404 without it).
- **Smoke test:** `bru run --env local` (or `homelab` / `tunnel`) runs the whole collection and reports each test. `docs/deploy-cloudflare.md` uses the `tunnel` run as its last check.

## 12. Security

- No public exposure: Cloudflare Access (service token) on `carvet-api.<domain>` and a team email policy on `carvet-admin.<domain>`. The VM and the MySQL CT have no firewall. MySQL accepts the Carvet users only from the API VM's address, with passwords. No JWT verification inside FastAPI.
- Accepted risk: anyone on the home network can reach port 8000 directly. They skip Cloudflare Access and the Worker's rate limit, and can open `/internal/*` by sending `Host: carvet-admin.<domain>`. The dashboard and stats hold only counts, error codes and normalized search misses, no personal data. If this changes, verify the Access JWT (`Cf-Access-Jwt-Assertion`) on `/internal/*`.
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
| Security review | Section 12: model-file hash check (pickle code-execution risk), Access on both hostnames (nothing public), LAN exposure as an accepted risk, strict input validation, rate limits, non-root read-only container, secrets handling, accepted quota risk |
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
docs/superpowers/      # specs/ (this design), plans/ (implementation plan)
docs/monitoring-log.md
docs/deploy-proxmox.md # homelab runbook: VM + Docker, DB setup SQL, migrations, deploy,
                       # rollback, backups, monitoring (also ARTI409 maintenance evidence)
docs/deploy-cloudflare.md # tunnel routes, Access apps, service token, Worker settings, checks
docs/local-mac.md      # run and test the API on a Mac (section 14.1)
docs/local-windows.md  # run and test the API on Windows (section 14.1)
.gitattributes         # models/** binary, so Windows checkouts keep the hashed bytes
bruno/                 # Bruno collection for manual API testing (section 11.1); bruno/.env is git-ignored
```

The root `main.py` scaffold is removed. The README is rewritten (no FastAPI Cloud).

### 14.1 Run guides

Four guides: one per place the API runs, plus the Cloudflare setup in front of the homelab. The README links all four.

- `docs/local-mac.md` and `docs/local-windows.md`: run the API natively for development and testing, not Docker. Install Git and uv (on a Mac also `brew install libomp`; on Windows the Microsoft Visual C++ Redistributable if XGBoost cannot load its DLL). `uv sync --locked` installs Python 3.14 from `.python-version` and the locked packages. Then `uv run pytest`, then `uv run uvicorn app.main:app --reload` with `CARVET_ADMIN_HOST=localhost` set in the shell (the settings read environment variables only, no `.env` file). The DB stays disabled (`CARVET_DB_URL` empty), so `/health` shows `db: "disabled"` and the dashboard shows "Database not configured"; a short optional section explains pointing `CARVET_DB_URL` at an existing MySQL and running migrations. Each guide ends with the Bruno `local` run (section 11.1) and a troubleshooting list. Commands are written for that system's shell (zsh on Mac, PowerShell on Windows).
- `docs/deploy-proxmox.md`: the homelab runbook (Docker on the Ubuntu VM, the existing MySQL CT, migrations, deploy, rollback, backups, monitoring), previously `docs/deploy.md`.
- `docs/deploy-cloudflare.md`: the Cloudflare side, done after the API runs on the VM. In this order: the `carvet-worker` service token; the Access app for `carvet-api.<domain>` (Service Auth, only that token); the Access app for `carvet-admin.<domain>` (Allow, team emails, one-time PIN); then the two tunnel routes to `http://<api-vm-ip>:8000` with HTTP Host Header left empty (Access apps first, so the API is never public). Then the Worker's secrets, `API_ORIGIN`, rate-limit bindings and custom domain; checks with and without the token; token rotation; troubleshooting.
- Line endings: Git on Windows converts LF to CRLF by default, which would change the bytes of the hashed CSV files in `models/` and make startup fail closed. `.gitattributes` marks `models/** binary` so every checkout gets the exact committed bytes.

Env vars: `CARVET_ENV` (`dev`|`prod`), `CARVET_MODEL_VERSION` (`v1`), `CARVET_DB_URL`
(`mysql+pymysql://carvet_app:...@<ct-ip>/carvet`, empty = disabled), `CARVET_ADMIN_HOST`, `CARVET_LOG_LEVEL`.

Dependencies: replace `fastapi[standard]` (it brings in fastapi-cloud-cli, sentry-sdk, OpenTelemetry) with
`fastapi`, `uvicorn`, `pydantic-settings`, `rapidfuzz`, `sqlalchemy`, `pymysql`, `jinja2`, plus the pinned ML set.
Dev: `pytest`, `httpx`. `requires-python = ">=3.14,<3.15"`.

Docker: `python:3.14-slim` (pin by digest) with `libgomp1` installed for XGBoost, `uv sync --locked --no-dev`,
non-root user, `CMD uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1 --proxy-headers`.
Compose: one `api` service, `env_file: .env`, `read_only: true`, `tmpfs: /tmp`, log rotation, `restart: unless-stopped`,
port `8000:8000` (no firewall, see section 12). Deploy: `git pull && docker compose build && docker compose up -d`.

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
A ready-to-paste prompt for an agent in the frontend repo, with the verified API contract, Worker rules, local development and a done-when list: `docs/frontend-integration-prompt.md`.

1. Remove `city` and `hwy` from the `Prediction` type and the predict results panel. The compare page keeps the official dataset values.
2. Load the predict dropdowns and ranges from `GET /api/meta` instead of `stats.json`.
3. Call `POST /api/predict` with snake_case fields, use `fuel_l_100km` / `co2_g_km`, and handle 422 `detail` errors per field (show the hint).
4. Two-step car picker: search box (`/api/search`, 250 ms debounce, ≥2 characters, stale responses dropped) → pick a name → pick a year and variant (`/api/vehicles`) → prefill the form and remember `vehicle_id`, sending it with predict. Show "official vs predicted" when available.
5. Add `worker/index.ts` and in `wrangler.jsonc` add `main`, an `ASSETS` binding, `run_worker_first: ["/api/*"]`. The Worker forwards allowlisted routes to `API_ORIGIN` (a `vars` entry, `https://carvet-api.<domain>`) with the Access service-token headers `ACCESS_CLIENT_ID` / `ACCESS_CLIENT_SECRET` (stored via `wrangler secret put`).
6. Show `warnings` and the `/meta` accuracy summary on each result.
7. In the Worker, add the `ratelimits` binding (search/vehicles about 60/min, predict about 30/min per `CF-Connecting-IP`), the route allowlist, the 2 KB body limit, and 429s in the shared error shape. Turn on `observability`.

### Cloudflare / homelab (one-time; steps in `docs/deploy-cloudflare.md` and `docs/deploy-proxmox.md`)
- Tunnel: add public hostnames `carvet-api.<domain>` and `carvet-admin.<domain>` → `http://<api-vm-ip>:8000` on the existing cloudflared.
- Access: a service-token application for `carvet-api.<domain>`, a team email application for `carvet-admin.<domain>`.
- VM: Ubuntu + Docker. MySQL CT: database, users allowed only from the API VM, backup cron.

## 16. Left to the builder

- The exact rapidfuzz scorer and per-field weighting (the search tests are the acceptance criteria).
- The full alias list beyond the examples.
- Exact versions of the non-ML dependencies (latest stable at implementation, then locked).
- Whether Chart.js is vendored or loaded from a CDN on the internal dashboard.
- The dedup tie-break rule for the vehicles CSV (it must be stable and documented in the notebook).
