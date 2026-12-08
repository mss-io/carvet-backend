# Model Metrics and Log Cleanup (v1.2.0)

## Intent and Why

Expose model-level Prometheus metrics (prediction distribution, unknown categories, out-of-range numeric inputs, and model file SHA-256) so homelab Grafana dashboards and alerts can monitor model inputs and outputs independently of MySQL, and clean up stdout logging so Loki parses log levels cleanly without duplicate uvicorn lines or health-check noise.

## Goals

- Add `carvet_prediction_l_per_100km` Histogram with labels `fuel_type`, `model_version` and buckets `[4, 5, 6, 7, 8, 9, 10, 12, 14, 16, 20, 25, 30]`, observed on every successful `/predict` call.
- Add `carvet_unknown_category_total` Counter with label `field` (dataset column names: `Make`, `Vehicle class`, `Transmission`, `Fuel type`), pre-initialized to `0` at startup and incremented once per unknown-category field rejected on `/predict`.
- Add `carvet_input_out_of_range_total` Counter with label `field` (dataset column names: `Model year`, `Engine size (L)`, `Cylinders`), pre-initialized to `0` at startup and incremented once per out-of-range numeric field rejected on `/predict`.
- Add label `sha256` (the 64-hex SHA-256 of the joblib bytes actually loaded by the process) to `carvet_model_info` (labels: `app_version`, `model_version`, `sha256`, value `1`). Note this label-set change in the release notes.
- Add a `level` field (`info`, `warning`, `error`, or `debug` when emitted at debug) to the JSON request log line on stdout.
- Disable uvicorn's duplicate access log while keeping `uvicorn.error` active for startup and shutdown.
- Suppress `/health` request logs at the default `INFO` log level by logging `/health` at `DEBUG` and setting `carvet.access` level from `settings.log_level`.
- Bump the package version in `pyproject.toml` to `1.2.0` (minor release due to new metrics and the changed `carvet_model_info` label set) and ship via a branch and PR.

## Non-Goals and Anti-Goals

- Do not change the model file, prediction logic, or API contract (existing 422 rejections for unknown categories and out-of-range numeric inputs stay intact).
- Do not change existing Prometheus metric names, types, or label sets other than adding `sha256` to `carvet_model_info`.
- Never use raw user input values or high-cardinality values (such as `Make` values) as Prometheus label values.
- Out of scope (report as follow-ups): Kubernetes replicas and rollout strategy. (`n_jobs=1` at load and 422 validation are already implemented in the codebase.)
- No secrets in code, tests, or output. No em-dashes in docs or comments.

## Constraints

- Existing metrics (`carvet_http_requests_total`, `carvet_http_request_duration_seconds`, `carvet_errors_total`, `carvet_db_up`, `carvet_db_enabled`, `carvet_db_write_failures_total`, `carvet_search_rows`) and `/internal/dashboard`, `/internal/stats`, and `/health` must continue working unchanged.
- Metrics recording must never fail an HTTP request: every `try/except` around a metrics call logs at warning (exception type and message, no input values) and lets the request continue. Never use `except: pass`.
- Training categories and numeric min/max ranges come directly from the loaded scikit-learn Pipeline via `app.model_store._allowed_values` (`OneHotEncoder.categories_` and scaler `data_min_`/`data_max_`).

## Approaches Considered

- **Approach A: Instrument directly in `/predict` (Selected).** Add `observe_prediction(fuel_type, model_version, fuel)` and `observe_input_errors(errors)` to `PromMetrics` in `app/prom.py`, and call them directly from `app/routes/predict.py` on validation failure and prediction success. Uses structured `FieldError` objects directly without re-parsing string error codes and keeps all three model metrics together.
- **Approach B: Derive bad-input counters in `MetricsMiddleware`.** Keep `observe_prediction` in `predict.py` and parse `error_codes` strings in `MetricsMiddleware._record`. Rejected because it splits model metrics across two files and relies on fragile string parsing of error codes.

## Decided Design Details

- **Error classification and deduplication (`app/prom.py`):**
  - `observe_input_errors(errors)` classifies each `FieldError` strictly by its existing `type` attribute (already set by `check_inputs` to `"unknown_category"` or `"out_of_range"`): `"unknown_category"` increments `carvet_unknown_category_total`, `"out_of_range"` increments `carvet_input_out_of_range_total`, and any other kind (missing, wrong type, future checks) increments neither counter. Never infer the kind from message text or field name.
  - Because `FieldError.type` already exists and is serialized by `_rejected_handler`, no changes to `FieldError` or the 422 response shape are needed; the 422 response body must stay byte-for-byte identical.
  - Deduplicate on `(error.type, error.field)` before incrementing so one request moves each counter by at most 1 per field.
  - Map `error.field` through the fixed `FIELD_TO_COLUMN` table only. If a field is missing from `FIELD_TO_COLUMN`, skip it and log at warning, never using it as a label value.
- **Startup pre-initialization (`app/prom.py`):**
  - `PromMetrics.__init__` registers `carvet_prediction_l_per_100km`, `carvet_unknown_category` (exported as `carvet_unknown_category_total`), and `carvet_input_out_of_range` (exported as `carvet_input_out_of_range_total`), and initializes `.labels(field=FIELD_TO_COLUMN[f])` for all `CATEGORY_FIELDS` and `NUMERIC_FIELDS` so all 7 series exist at `0.0` from startup.
- **Model SHA-256 (`app/model_store.py`, `app/prom.py`):**
  - `load_bundle` already reads the joblib file once into `model_bytes`, computes `hashlib.sha256(model_bytes).hexdigest()`, fails startup closed (`ModelIntegrityError`) if it does not match `card.sha256`, and unpickles those exact bytes. Store `model_sha256` on `ModelBundle` (computed from the loaded bytes) and emit it as the `sha256` label on `carvet_model_info` in `_StateCollector.collect`.
- **Route instrumentation (`app/routes/predict.py`):**
  - When `check_inputs` returns errors, call `request.app.state.prom.observe_input_errors(errors)` inside `try/except` (logging at warning with exception type and message, no input values) before raising `InputRejected(errors)`.
  - After `bundle.predict_fuel(inputs)`, call `request.app.state.prom.observe_prediction(req.fuel_type, bundle.card.version, fuel)` inside `try/except` (logging at warning with exception type and message, no input values).
  - Add an explicit comment at `observe_prediction` noting that `req.fuel_type` is safe as a label only because validation (`check_inputs`) already passed (closed set) and the call must stay after `check_inputs`.
- **Logging (`app/logging_setup.py`, `app/main.py`, `Dockerfile`):**
  - In `configure_logging(level)`, set `carvet.access` level to `level.upper()` instead of hardcoded `logging.INFO`, and disable `uvicorn.access` (`disabled = True`, `propagate = False`) while leaving `uvicorn.error` enabled.
  - Add `--no-access-log` to the uvicorn `CMD` in `Dockerfile`.
  - In `MetricsMiddleware._record`, compute log level from status (`error` for >=500, `warning` for 400-499, `info` for <400; `debug` for `route == "health"` when status < 400), include `"level"` in the JSON dict, and emit with the matching logger method (`debug`/`info`/`warning`/`error`).
- **Release Notes (`1.2.0`):**
  - Bump `pyproject.toml` to `1.2.0`.
  - Explicitly note in release notes that `carvet_model_info` gains a `sha256` label, so a new series appears and queries joining on its labels need checking.
- **Tests:**
  - Reference Toyota input predicts 5.83 L/100 km, leaves both bad-input counters at 0, and records 1 sample in `carvet_prediction_l_per_100km{fuel_type="X",model_version="v1"}`.
  - Miscased make `toyota` returns 422 and increments `carvet_unknown_category_total{field="Make"}` by 1.
  - Out-of-range model year `1950` returns 422 and increments `carvet_input_out_of_range_total{field="Model year"}` by 1.
  - Exact 422 response body compatibility test: before changing any application code, capture the raw 422 response bytes from `main` for `make="toyota"` and `model_year=1950` into `tests/fixtures/422_unknown_make.json` and `tests/fixtures/422_model_year_out_of_range.json` (committed on their own as the first commit on the branch). The compatibility test compares the live 422 response bytes byte-for-byte against those committed fixture files, never against a response generated in the same test run.
  - Duplicate errors on the same `(kind, field)` in one request increment that counter by exactly 1; unknown error kinds increment neither counter; fields missing from `FIELD_TO_COLUMN` are skipped with a warning log.
  - `carvet_model_info` carries a 64-hex `sha256` label matching `sha256_file` of the joblib file on disk.
  - Guarded metrics calls log at warning (exception type and message, no input values) and let the request succeed or return its normal 422.
  - Logging tests: 200 logs `"level": "info"`, 422 from `/predict` logs one JSON line with `"level": "warning"`, 5xx logs `"level": "error"`, `GET /health` at default `INFO` emits no stdout log line, no `uvicorn.access` line appears for any request, and `uvicorn.error` still logs startup/shutdown.
  - The 5xx test route or dependency override exists only in the test app (registered in a pytest fixture/test or via `app.dependency_overrides`), never in `app/main.py` or any production router. Add a test asserting the production app's route table contains no such route.
- **Process and Delivery:**
  - TDD: write each test first, run it, and confirm it fails for the right reason before implementing.
  - Run the full test suite at the end, not only the new tests.
  - Verify exported metric names and all 7 `field` label values against live `/metrics` output on the metrics port (e.g. `curl :9000/metrics`).
  - Ship on a branch with one PR. The PR description includes:
    - how each design point (1 to 7) and both additions (test-only 5xx route, byte-for-byte 422 compatibility) are implemented and tested;
    - exact metric names and the 7 `field` label values as exported;
    - where the training ranges come from;
    - anything not implemented;
    - follow-ups: Kubernetes replicas and rollout strategy;
    - release notes for 1.2.0 stating that `carvet_model_info` gains a `sha256` label, so a new series appears and queries joining on its labels need checking.

## Left to the Builder

- Updating any existing tests that assert the old `carvet_model_info` label set or exact JSON log keys / `/health` stdout output.
- Commit breakdown, PR creation, and final summary report.
