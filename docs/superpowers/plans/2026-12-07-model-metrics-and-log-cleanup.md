# Model Metrics and Log Cleanup (v1.2.0) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add model-level Prometheus metrics (`carvet_prediction_l_per_100km`, `carvet_unknown_category_total`, `carvet_input_out_of_range_total`, and `carvet_model_info{sha256}`), clean up JSON request and uvicorn access logging, and release version `1.2.0`.

**Architecture:** Follow Approach A from the spec: compute and store `model_sha256` from the loaded joblib bytes in `app/model_store.py`, add the new histogram/counters (with startup zero-initialization and strict `FieldError.type` classification + deduplication) to `PromMetrics` in `app/prom.py`, and call them from `app/routes/predict.py` inside warning-logged `try/except` guards. Clean up stdout logging in `app/logging_setup.py`, `app/main.py`, and `Dockerfile`.

**Tech Stack:** Python 3.14, FastAPI, Starlette, `prometheus_client==0.26.0`, scikit-learn, pytest, uv, uvicorn.

**Spec:** `docs/superpowers/specs/2026-12-07-model-metrics-and-log-cleanup-design.md`

## Global Constraints

- Do not touch the model file, prediction logic, or API contract (422 response bodies must remain byte-for-byte identical to the committed golden fixtures `tests/fixtures/422_unknown_make.json` and `tests/fixtures/422_model_year_out_of_range.json`).
- Keep all existing Prometheus metric names, types, and labels unchanged except adding `sha256` to `carvet_model_info`.
- Never use raw user input values or high-cardinality values as Prometheus labels; only fixed dataset column names from `FIELD_TO_COLUMN` and validated `fuel_type` (closed set) are permitted.
- Every `try/except` around a metrics call must log at `WARNING` with exception type and message (no input values) and let the request continue; never use `except: pass`.
- Strict TDD: write each test first, run it, and confirm it fails for the right reason before implementing.
- No secrets in code, tests, or output. No em-dashes in docs or comments.
- Version is `1.2.0` in `pyproject.toml`.

## Review Focus

- `/health` returning a 5xx status must log at `"error"` (only healthy `< 400` `/health` requests drop to `DEBUG`). Pinned in Task 3.
- A request with both a valid `FieldError` and an unrecognized `field` name (not in `FIELD_TO_COLUMN`) must skip the unknown field with a warning log while still incrementing the valid field. Pinned in Task 2.
- A metrics failure inside `/predict` (`observe_prediction` or `observe_input_errors`) must log at `WARNING` with exception type and message without leaking raw request values, and must still return the normal 200 or 422 response. Pinned in Task 2.
- Calling `create_app` repeatedly must keep `uvicorn.access` disabled, keep `uvicorn.error` enabled, and avoid duplicating handlers on `carvet.access`. Pinned in Task 3.
- A failure in `app.state.prom.observe` inside `MetricsMiddleware._record` must log at `WARNING` (exception type and message, no input values) and still emit the JSON access log line. Pinned in Task 3.

---

### Task 0: Capture the 422 Golden Files (Completed on branch as commit `9570e65`)

**Files:**
- Create: `tests/fixtures/422_unknown_make.json`
- Create: `tests/fixtures/422_model_year_out_of_range.json`

**Interfaces:**
- Produces: Two committed raw-byte 422 response fixtures captured from unchanged `main` code, read verbatim by Task 2's compatibility test.

- [x] **Step 1: Capture raw 422 response bodies on unchanged `main` code**

Send `POST /predict` with the reference Toyota input modified to `make="toyota"` and modified to `model_year=1950`. Save each raw `response.content` (exact bytes, no reformatting) to `tests/fixtures/422_unknown_make.json` and `tests/fixtures/422_model_year_out_of_range.json`.

- [x] **Step 2: Commit only these two files as the first commit on the branch**

```bash
git add tests/fixtures/422_unknown_make.json tests/fixtures/422_model_year_out_of_range.json
git commit -m "test: capture golden 422 response fixtures from main"
```

---

### Task 1: Expose Loaded-Bytes `sha256` on `ModelBundle` and `carvet_model_info`

**Files:**
- Modify: `app/model_store.py:125-139, 210-255`
- Modify: `app/prom.py:67-79`
- Test: `tests/test_prom.py:134-152`
- Test: `tests/test_real_model.py`
- Check/Update: any test or fixture constructing `ModelBundle(...)` directly

**Interfaces:**
- Produces: Required `ModelBundle.model_sha256: str` (no default value, 64-hex SHA-256 computed from the loaded `model_bytes` in `load_bundle`), `carvet_model_info{app_version,model_version,sha256}` Gauge set to `1.0`.

- [ ] **Step 1: Write/update the failing tests**

Update `test_db_disabled_and_info_metrics_with_real_null_recorder` in `tests/test_prom.py` to assert `carvet_model_info` includes `sha256` equal to `sha256_file(bundle.version_dir / bundle.card.model_file)` (64 lowercase hex chars), add `test_real_model_info_sha256_matches_disk` in `tests/test_real_model.py` comparing `carvet_model_info`'s `sha256` label against `sha256_file(Path("models/v1/carvet_fuel_v1.joblib"))`, and add `test_model_bundle_requires_model_sha256` in `tests/test_model_store.py` asserting that `ModelBundle(...)` without `model_sha256` raises `TypeError`.

- [ ] **Step 2: Run the tests to verify they fail**

Run: `uv run pytest tests/test_prom.py::test_db_disabled_and_info_metrics_with_real_null_recorder tests/test_real_model.py::test_real_model_info_sha256_matches_disk tests/test_model_store.py::test_model_bundle_requires_model_sha256 -v`
Expected: FAIL because `carvet_model_info` does not have the `sha256` label yet and `ModelBundle` does not yet require `model_sha256`.

- [ ] **Step 3: Implement required `ModelBundle.model_sha256` and update `_StateCollector`**

In `app/model_store.py`:
- Add required `model_sha256: str` (no `""` default) to `ModelBundle`, always populated in `load_bundle` directly from `model_sha256 = hashlib.sha256(model_bytes).hexdigest()` (already verified against `card.sha256` before unpickling). Missing `model_sha256` must fail construction and never export `sha256=""`.
- Update every call site constructing `ModelBundle(...)` (including tests and fixtures).

In `app/prom.py`:
- Update `_StateCollector.collect` so `carvet_model_info` has `labels=["app_version", "model_version", "sha256"]` and adds `[APP_VERSION, bundle.card.version, bundle.model_sha256]`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/test_prom.py tests/test_real_model.py tests/test_model_store.py -v`
Expected: PASS.

- [ ] **Step 5: Commit and verify clean tree + full suite**

Stage and commit `app/model_store.py`, `app/prom.py`, `tests/test_prom.py`, `tests/test_real_model.py`, `tests/test_model_store.py`, and every other test or fixture file modified by making `model_sha256` required (stage files by name or with `git add -u`, never `git add -A` or `git add .`):

```bash
git add -u
git add tests/test_model_store.py   # only if it is a new, untracked file
git status --short                  # must list only the intended files before committing
git commit -m "feat(metrics): expose loaded joblib sha256 on carvet_model_info"
git status
uv run pytest -v
```

Expected: before the commit, `git status --short` lists only the app and test files changed by this task (no `.env`, scratch, coverage or editor files). After the commit, `git status` is clean and `uv run pytest -v` passes.

---

### Task 2: Add Model Metrics, Input Error Classification/Dedupe, and `/predict` Instrumentation

**Files:**
- Modify: `app/prom.py:25-36, 92-126`
- Modify: `app/routes/predict.py:1-46`
- Test: `tests/test_prom.py`
- Test: `tests/test_real_model.py`

**Interfaces:**
- Consumes: `FIELD_TO_COLUMN`, `CATEGORY_FIELDS`, `NUMERIC_FIELDS` from `app.model_store`; `FieldError` from `app.validation`.
- Produces:
  - `PREDICTION_BUCKETS = (4, 5, 6, 7, 8, 9, 10, 12, 14, 16, 20, 25, 30)` in `app/prom.py`
  - `PromMetrics.observe_prediction(self, fuel_type: str, model_version: str, fuel_l_per_100km: float) -> None`
  - `PromMetrics.observe_input_errors(self, errors: Sequence[FieldError]) -> None`
  - Prometheus series:
    - `carvet_prediction_l_per_100km` (Histogram, labels `["fuel_type", "model_version"]`, buckets `PREDICTION_BUCKETS`)
    - `carvet_unknown_category_total` (Counter registered as `"carvet_unknown_category"`, label `["field"]`, pre-initialized to `0.0` for `Make`, `Vehicle class`, `Transmission`, `Fuel type`)
    - `carvet_input_out_of_range_total` (Counter registered as `"carvet_input_out_of_range"`, label `["field"]`, pre-initialized to `0.0` for `Model year`, `Engine size (L)`, `Cylinders`)

- [ ] **Step 0: Verify golden 422 fixtures pass against unchanged `/predict` behavior (after Task 1)**

Add `test_real_model_422_golden_bytes` in `tests/test_real_model.py` comparing `POST /predict` raw `response.content` for `make="toyota"` against `Path("tests/fixtures/422_unknown_make.json").read_bytes()` and for `model_year=1950` against `Path("tests/fixtures/422_model_year_out_of_range.json").read_bytes()`.
Run: `uv run pytest tests/test_real_model.py::test_real_model_422_golden_bytes -v`
Expected: PASS on unchanged branch code (after Task 1). If this fails, the golden fixtures are wrong and must be fixed before continuing.

- [ ] **Step 1: Write the failing tests**

In `tests/test_prom.py`:
- `test_bad_input_counters_initialized_to_zero_at_startup`: assert all 4 categorical columns exist at `0.0` on `carvet_unknown_category_total` and all 3 numeric columns exist at `0.0` on `carvet_input_out_of_range_total` before any request.
- `test_observe_input_errors_classifies_by_type_dedupes_and_skips_unknown_fields`:
  - `FieldError("make", "unknown_category", "...")` increments `carvet_unknown_category_total{field="Make"}` by 1.
  - `FieldError("model_year", "out_of_range", "...")` increments `carvet_input_out_of_range_total{field="Model year"}` by 1.
  - Other kinds (`"missing"`, `"int_type"`, `"future_check"`) increment neither counter even when `field` is `"make"` or `"model_year"` and `msg` contains `"out of range"` or `"unknown"`.
  - Two errors with the same `(type, field)` in one call move the counter by exactly 1.
  - An error with a field missing from `FIELD_TO_COLUMN` (e.g. `"mystery_field"`) is skipped, logs at `WARNING`, never creates a label series, and still increments valid errors in the same call.
- `test_predict_duplicate_errors_on_same_field_increment_once`: monkeypatch `check_inputs` on `/predict` to return two `FieldError("make", "unknown_category", ...)` errors; assert 422 and `carvet_unknown_category_total{field="Make"}` increases by exactly `1.0`.
- `test_predict_metrics_failure_logs_warning_without_inputs_and_continues`:
  - Monkeypatch `prom.observe_prediction` to raise `RuntimeError("hist boom")`; `POST /predict` with `valid` returns `200`, logs at `WARNING` containing `"RuntimeError"` and `"hist boom"`, and does not contain `valid["make"]`.
  - Monkeypatch `prom.observe_input_errors` to raise `RuntimeError("err boom")`; `POST /predict` with invalid make `"NoSuchMake"` returns `422`, logs at `WARNING` containing `"RuntimeError"` and `"err boom"`, and does not contain `"NoSuchMake"`.

In `tests/test_real_model.py`:
- `test_real_model_prediction_and_input_metrics_and_422_golden_bytes`:
  - Using a fresh `TestClient(create_app(Settings(db_url="", metrics_port=0)))`:
  - Reference Toyota input returns 200 with `fuel_l_100km == 5.83`, leaves all 7 bad-input counters at `0.0`, and records 1 sample in `carvet_prediction_l_per_100km_count{fuel_type="X",model_version="v1"}` (with bucket `le="6.0"` equal to `1.0` and `le="5.0"` equal to `0.0`).
  - Reference input with `make="toyota"` returns 422, `response.content == Path("tests/fixtures/422_unknown_make.json").read_bytes()`, and `carvet_unknown_category_total{field="Make"} == 1.0`.
  - Reference input with `model_year=1950` returns 422, `response.content == Path("tests/fixtures/422_model_year_out_of_range.json").read_bytes()`, and `carvet_input_out_of_range_total{field="Model year"} == 1.0`.

- [ ] **Step 2: Run the tests to verify they fail**

Run: `uv run pytest tests/test_prom.py tests/test_real_model.py::test_real_model_prediction_and_input_metrics_and_422_golden_bytes -v`
Expected: FAIL because the new metrics and `observe_prediction` / `observe_input_errors` do not exist yet.

- [ ] **Step 3: Implement metrics in `app/prom.py` and wire them in `app/routes/predict.py`**

In `app/prom.py`:
- Define `PREDICTION_BUCKETS = (4, 5, 6, 7, 8, 9, 10, 12, 14, 16, 20, 25, 30)`.
- In `PromMetrics.__init__`, register `_predictions`, `_unknown_category`, and `_input_out_of_range` on `self.registry`, and pre-initialize `.labels(field=FIELD_TO_COLUMN[f])` for all `CATEGORY_FIELDS` and `NUMERIC_FIELDS`.
- Implement `observe_prediction(self, fuel_type: str, model_version: str, fuel_l_per_100km: float) -> None`.
- Implement `observe_input_errors(self, errors: Sequence[FieldError]) -> None`:
  - Dedupe on `(err.type, err.field)`.
  - Branch strictly on `err.type`: `"unknown_category"` or `"out_of_range"`; ignore all other values.
  - Look up `column = FIELD_TO_COLUMN.get(err.field)`; if `None`, log `logger.warning("skipping input error metric for unmapped field %r", err.field)` and skip.
  - Increment the matching counter with `.labels(field=column).inc()`.

In `app/routes/predict.py`:
- When `errors` is non-empty, call `request.app.state.prom.observe_input_errors(errors)` inside `try/except Exception as exc:` logging `logger.warning("prometheus observe_input_errors failed: %s: %s", type(exc).__name__, exc)` before raising `InputRejected(errors)`.
- After `fuel = bundle.predict_fuel(inputs)`, call `request.app.state.prom.observe_prediction(req.fuel_type, bundle.card.version, fuel)` inside `try/except Exception as exc:` logging `logger.warning("prometheus observe_prediction failed: %s: %s", type(exc).__name__, exc)`.
- Add comment at the `observe_prediction` call explaining that `req.fuel_type` is safe as a label only because validation (`check_inputs`) already passed (closed set) and it must stay after `check_inputs`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/test_prom.py tests/test_real_model.py tests/test_predict.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add app/prom.py app/routes/predict.py tests/test_prom.py tests/test_real_model.py
git commit -m "feat(metrics): add prediction histogram and bad-input counters"
```

---

### Task 3: Structured Log Levels, Silent `/health` at INFO, and Uvicorn Access Log Cleanup

**Files:**
- Modify: `app/logging_setup.py:39-52`
- Modify: `app/main.py:145-176`
- Modify: `Dockerfile:33`
- Test: `tests/test_metrics.py:111-133`

**Interfaces:**
- Produces:
  - JSON access log line with keys `{"ts", "level", "request_id", "route", "status", "latency_ms", "model_version"}`.
  - `level` values: `"debug"` (`route == "health"` and `status < 400`), `"info"` (`status < 400`), `"warning"` (`400 <= status < 500`), `"error"` (`status >= 500`).
  - `carvet.access` logger level matches `settings.log_level`.
  - `uvicorn.access` logger disabled (`disabled = True`, `propagate = False`); `uvicorn.error` remains enabled.
  - `Dockerfile` uvicorn `CMD` includes `--no-access-log`.

- [ ] **Step 1: Write/update the failing tests in `tests/test_metrics.py`**

- Update `test_log_line`: assert `set(line) == {"ts", "level", "request_id", "route", "status", "latency_ms", "model_version"}` and `line["level"] == "info"`.
- Update `test_log_request_id_fallback` and `test_logging_not_duplicated` to call `GET /meta` (since `GET /health` is now silent at default `INFO`).
- Add `test_health_silent_at_default_info_and_logged_at_debug`:
  - At default `INFO`, `GET /health` emits no stdout line.
  - At `Settings(..., log_level="DEBUG")`, `GET /health` emits one JSON line with `"level": "debug"` and `"route": "health"`.
- Add `test_log_level_warning_on_422_predict`: `POST /predict` with invalid input emits one JSON line with `"level": "warning"` and `"status": 422`.
- Add `test_log_level_error_on_5xx_via_test_route`: register a test-only `/test-5xx` route on a test `create_app(...)` instance (with `raise_server_exceptions=False`), call it, and assert one JSON line with `"level": "error"` and `"status": 500`.
- Add `test_production_app_has_no_5xx_test_route`: inspect `create_app(Settings(models_dir=fake_models_dir, db_url="")).routes` and assert only that `/test-5xx` and `/boom` are absent from the route paths (do not assert the full list of production routes).
- Add `test_health_5xx_logs_error_not_suppressed`: use a test-only app/override or direct `MetricsMiddleware._record` call with `route="health"` and `status=500` at default `INFO` to confirm it emits `"level": "error"`.
- Add `test_uvicorn_access_disabled_and_error_enabled_and_dockerfile_flag`:
  - Assert `logging.getLogger("uvicorn.access").disabled is True` and emitting a record on `uvicorn.access` produces no output.
  - Assert `logging.getLogger("uvicorn.error").disabled is False` and `logging.getLogger("uvicorn.error").getEffectiveLevel() <= logging.INFO` (do not expect startup/shutdown lines from `TestClient`; confirm the real startup line in Task 4's live run).
  - Assert `"--no-access-log"` is present in `Dockerfile`.
- Add `test_prom_observe_failure_logs_warning_and_still_emits_access_log`: verify `MetricsMiddleware._record` logs at `WARNING` with exception type and message when `prom.observe` fails and still writes the JSON access log line.

- [ ] **Step 2: Run the tests to verify they fail**

Run: `uv run pytest tests/test_metrics.py -k "log or health_silent or uvicorn or production_app" -v`
Expected: FAIL because `level` is missing, `/health` still logs at `INFO`, `uvicorn.access` is not disabled, and `Dockerfile` lacks `--no-access-log`.

- [ ] **Step 3: Implement logging cleanup in `app/logging_setup.py`, `app/main.py`, and `Dockerfile`**

In `app/logging_setup.py`:
- Set `access.setLevel(level.upper())`.
- Configure `uvicorn_access = logging.getLogger("uvicorn.access")` with `uvicorn_access.disabled = True` and `uvicorn_access.propagate = False`. Do not disable `uvicorn.error`.

In `app/main.py`:
- In `MetricsMiddleware._record`:
  - Change the `prom.observe` exception handler to log at `WARNING` with exception type and message (`logging.getLogger("carvet.prom").warning("prometheus observe failed: %s: %s", type(exc).__name__, exc)`).
  - Compute `log_level`: `"error"` if `status >= 500`, `"warning"` if `status >= 400`, `"debug"` if `route == "health"`, else `"info"`.
  - Include `"level": log_level` in `line`.
  - Emit via `getattr(logging.getLogger(ACCESS_LOGGER), log_level)(json.dumps(line))`.

In `Dockerfile`:
- Add `"--no-access-log"` to the uvicorn `CMD` list.

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/test_metrics.py tests/test_prom.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add app/logging_setup.py app/main.py Dockerfile tests/test_metrics.py
git commit -m "feat(logging): add JSON log level, silence health at INFO, disable uvicorn access log"
```

---

### Task 4: Bump Version to `1.2.0`, Run Full Verification, Check Live `/metrics`, and Open PR

**Files:**
- Modify: `pyproject.toml:3`
- Test: `tests/test_app_config.py`

**Interfaces:**
- Produces: `pyproject.toml` version `1.2.0` matching `APP_VERSION`, verified `/metrics` output on port 9000, verified real `uvicorn.error` startup log line, pushed branch and PR.

- [ ] **Step 1: Write `test_app_version_matches_pyproject` and run it before bumping `pyproject.toml`**

Add `test_app_version_matches_pyproject` in `tests/test_app_config.py` that reads `pyproject.toml` with `tomllib` and asserts `APP_VERSION == data["project"]["version"]` (no hardcoded version number in the test).
`APP_VERSION` in `app/version.py` is read directly from `pyproject.toml` (with `importlib.metadata` only as a fallback when `pyproject.toml` is absent), so this test is a guard that cannot fail by construction; do not expect it to fail before the bump.
Run: `uv run pytest tests/test_app_config.py::test_app_version_matches_pyproject -v`
Expected: PASS (at `1.1.0`).

- [ ] **Step 2: Bump `pyproject.toml` to `1.2.0` and re-run the test**

Edit `pyproject.toml` line 3 to `version = "1.2.0"`.
Run: `uv run pytest tests/test_app_config.py -v`
Expected: PASS (at `1.2.0`).

- [ ] **Step 3: Commit version bump**

```bash
git add pyproject.toml tests/test_app_config.py
git commit -m "chore: bump version to 1.2.0"
```

- [ ] **Step 4: Run the full test suite and check for em-dashes**

Run: `uv run pytest -v`
Expected: All tests PASS with 0 failures.
Check modified docs and code comments for em-dashes (U+2014).

- [ ] **Step 5: Verify live `/metrics` on port 9000 and real `uvicorn.error` startup output**

Start uvicorn briefly with `--no-access-log`, `CARVET_METRICS_PORT=9000`, and `CARVET_DB_URL=""`:
- Confirm `uvicorn.error` prints the real startup log line (record it for the report).
- Send a `GET /health` and confirm no `uvicorn.access` line and no JSON stdout health log appear.
- Scrape `http://127.0.0.1:9000/metrics` with `curl`, confirm exact metric names, all 7 `field` label values initialized at `0.0`, and `carvet_model_info{app_version="1.2.0",model_version="v1",sha256="..."}`.
- Stop uvicorn cleanly.

- [ ] **Step 6: Push branch and create one PR with full report and 1.2.0 release notes**

Push `feat/model-metrics-log-cleanup` and open a PR targeting `main` containing:
- How each design point (1 to 7) and both additions (test-only 5xx route, golden-file byte-for-byte 422 compatibility) are implemented and tested;
- Exact metric names and the 7 `field` label values as exported from live `/metrics`;
- Where the training ranges come from;
- Anything not implemented;
- Follow-ups: Kubernetes replicas and rollout strategy;
- 1.2.0 release notes calling out that `carvet_model_info` gains a `sha256` label so a new series appears and queries joining on its labels need checking.
