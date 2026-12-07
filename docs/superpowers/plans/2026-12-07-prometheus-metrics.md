# Prometheus Metrics Endpoint Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Expose Prometheus metrics on a dedicated private HTTP port (default `9000`, disabled when `0`) without changing any existing port-8000 API, `/internal/stats`, MySQL flush, or logging behavior, and bump the package version to `1.1.0`.

**Architecture:** A new `app/prom.py` module defines `PromMetrics` backed by a dedicated per-app `CollectorRegistry` (plus `ProcessCollector`, `PlatformCollector`, and `GCCollector`), with `_created` series disabled process-wide. `MetricsMiddleware._record` calls `app.state.prom.observe(...)` in its own `try/except` right after `app.state.metrics.observe(...)`, while a custom scrape-time collector reads DB status, DB write failures, model/app version, and search row count directly from `app.state`. Lifespan starts `prometheus_client.start_http_server` on `0.0.0.0:CARVET_METRICS_PORT` (logging and continuing on failure) and shuts it down cleanly on exit.

**Tech Stack:** Python 3.14, FastAPI, Pydantic Settings, `prometheus-client==0.26.0`, pytest, uv.

**Spec:** [docs/superpowers/specs/2026-12-07-prometheus-metrics-design.md](../specs/2026-12-07-prometheus-metrics-design.md)

## Global Constraints

- Python 3.14, FastAPI + uvicorn `--workers 1`, read-only container (only `/tmp` writable).
- Pin `prometheus-client==0.26.0` in `pyproject.toml` and update `uv.lock`; bump `project.version` to `"1.1.0"`.
- Metrics must NEVER be exposed on port 8000 / through the Cloudflare tunnel (`GET /metrics` on port 8000 stays `404`).
- No label value may carry user input; `route` is `KNOWN_ROUTES ∪ {"other"}`, `status` is numeric HTTP status string, and any error code starting with `model_year:out_of_range` maps to `model_year:out_of_range` in Prometheus only (prefix match, not regex).
- A metrics bug must never fail a request, and a metrics port failure must never prevent the API from starting.
- Call `prometheus_client.disable_created_metrics()` once at import or startup (process-wide); no exported sample name may end in `_created`.
- Tests must not open real ports, except the explicit real-port scrape test and port-conflict test.
- Keep every existing behavior (`/health`, `/internal/stats`, per-minute MySQL flush, JSON access log, admin-host gate) unchanged and all existing tests passing.

## Review Focus

1. **Out-of-range `CARVET_METRICS_PORT` values (`-1`, `65536`):** Must fail fast with `pydantic.ValidationError` instead of failing later at socket bind. → Pinned in Task 1 (`tests/test_app_config.py`).
2. **Pre-lifespan scrape (before `bundle` and `search` are loaded on `app.state`):** Must not raise `AttributeError` or emit `0`; must omit `carvet_model_info` and `carvet_search_rows` while still returning `carvet_db_*`. → Pinned in Task 2 (`tests/test_prom.py`).
3. **Live `DbRecorder` states (`"ok"` vs `"down"`) and non-zero `failures`:** `carvet_db_enabled` must stay `1` for both `"ok"` and `"down"`, `carvet_db_up` must flip `1` → `0`, and `carvet_db_write_failures_total` must reflect `recorder.failures`. → Pinned in Task 2 (`tests/test_prom.py`).
4. **Custom collector exception safety:** If reading `app.state` raises during a scrape, the collector must log and return whatever metrics it could collect without raising. → Pinned in Task 2 (`tests/test_prom.py`).
5. **Duplicate error codes and latency units (`ms` → `s`):** Duplicate codes in a single request must increment `carvet_errors_total` once per occurrence (matching `/internal/stats`), and `latency_ms` must be divided by `1000` when observed in `carvet_http_request_duration_seconds`. → Pinned in Task 2 (`tests/test_prom.py`).

---

## File Structure

- Modify `pyproject.toml` — add `prometheus-client==0.26.0`, bump `version` to `"1.1.0"`.
- Modify `uv.lock` — regenerated via `uv lock`.
- Modify `Dockerfile` — update `EXPOSE 8000` to `EXPOSE 8000 9000`.
- Modify `app/config.py` — add `metrics_port: int = Field(default=9000, ge=0, le=65535)`.
- Create `app/prom.py` — `PromMetrics`, `normalize_error_code`, and scrape-time state collector.
- Modify `app/main.py` — instantiate `app.state.prom`, call `app.state.prom.observe(...)` in `MetricsMiddleware._record`, start/stop the metrics HTTP server in `lifespan`.
- Modify `tests/conftest.py` — default `metrics_port=0` in test settings and autouse `CARVET_METRICS_PORT=0` so existing tests never bind port 9000.
- Modify `tests/test_app_config.py` — test `metrics_port` default, env override, and range validation.
- Create `tests/test_prom.py` — unit and integration tests for `app/prom.py`, `app/main.py` wiring, and the real-port HTTP server.
- Modify `README.md` — add "Metrics" section.
- Modify `docs/superpowers/specs/2026-11-28-backend-design.md` — update section 10 (Observability).

---

### Task 1: Dependency, version bump, `metrics_port` config, Dockerfile, and test port isolation

**Files:**
- Modify: `pyproject.toml:1-25`
- Modify: `uv.lock`
- Modify: `Dockerfile:28-31`
- Modify: `app/config.py:1-21`
- Modify: `tests/conftest.py:25-29`
- Modify: `tests/test_app_config.py:1-33`

**Interfaces:**
- Consumes: existing `Settings` in `app/config.py`
- Produces:
  - `Settings.metrics_port: int` (default `9000`, env `CARVET_METRICS_PORT`, validated `0 <= metrics_port <= 65535`)
  - Installed `prometheus-client==0.26.0`
  - `APP_VERSION == "1.1.0"` (read automatically from `pyproject.toml` by `app/version.py`)

- [ ] **Step 1: Add `prometheus-client==0.26.0` and bump version to `1.1.0`**

Update `pyproject.toml`: set `version = "1.1.0"` and add `"prometheus-client==0.26.0"` to `dependencies` (alphabetical order). Update `Dockerfile` line `EXPOSE 8000` to `EXPOSE 8000 9000`. Run `uv lock && uv sync`.

Verify: `uv run python -c "import prometheus_client; from app.version import APP_VERSION; print(prometheus_client.__version__, APP_VERSION)"` prints `0.26.0 1.1.0`.

- [ ] **Step 2: Write failing config tests in `tests/test_app_config.py`**

Add tests for default `metrics_port`, `CARVET_METRICS_PORT` env override, and out-of-range rejection:

```python
def test_metrics_port_default_and_env(monkeypatch):
    monkeypatch.delenv("CARVET_METRICS_PORT", raising=False)
    assert Settings().metrics_port == 9000
    monkeypatch.setenv("CARVET_METRICS_PORT", "0")
    assert Settings().metrics_port == 0


@pytest.mark.parametrize("bad", [-1, 65536])
def test_metrics_port_rejects_out_of_range(bad):
    import pydantic
    with pytest.raises(pydantic.ValidationError, match="metrics_port"):
        Settings(metrics_port=bad)
```

- [ ] **Step 3: Run tests to verify they fail**

Run: `uv run pytest tests/test_app_config.py -v`
Expected: FAIL (`AttributeError: 'Settings' object has no attribute 'metrics_port'`).

- [ ] **Step 4: Add `metrics_port` to `Settings` in `app/config.py` and isolate test ports in `tests/conftest.py`**

In `app/config.py`, import `Field` from `pydantic` and add:
`metrics_port: int = Field(default=9000, ge=0, le=65535)`

In `tests/conftest.py`:
- Add an `autouse=True` fixture `_disable_metrics_port_in_tests(monkeypatch)` that calls `monkeypatch.setenv("CARVET_METRICS_PORT", "0")` so tests that construct `Settings(...)` directly (`test_metrics.py`, `test_dashboard.py`, `test_db.py`, `test_real_model.py`) never open port 9000.
- Also pass `metrics_port=0` in the `settings` fixture.

- [ ] **Step 5: Run tests to verify they pass**

Run: `uv run pytest tests/test_app_config.py -v`
Expected: PASS.

- [ ] **Step 6: Commit**

```bash
git add pyproject.toml uv.lock Dockerfile app/config.py tests/conftest.py tests/test_app_config.py
git commit -m "chore: add prometheus-client 0.26.0, metrics_port setting, and bump to 1.1.0"
```

---

### Task 2: Prometheus metrics module (`app/prom.py`)

**Verified names:**
- `tests/conftest.py`: `sqlite_recorder`, `fake_models_dir`, `valid`, `bundle`, `client`, `settings` all exist as named.
- `app/db.py`: `DbRecorder` has `_mark_down()` (sets `status` to `"down"` and starts the retry thread, which `sqlite_recorder`'s `rec.close()` teardown stops cleanly) and a writable `failures: int` attribute (initialized to `0`).
- `app/config.py`: DB URL setting is `db_url: str = ""`.

**Files:**
- Create: `app/prom.py`
- Create: `tests/test_prom.py`

**Interfaces:**
- Consumes:
  - `app.version.APP_VERSION`
  - `app.state.recorder` (`status` in `{"ok", "down", "disabled"}`, optional `failures: int`)
  - `app.state.bundle` (optional; `bundle.card.version: str`)
  - `app.state.search` (optional; `search.rows: Sequence`)
- Produces:
  - `normalize_error_code(code: str) -> str`
  - `class PromMetrics`:
    - `__init__(self, app: FastAPI) -> None`
    - `self.registry: CollectorRegistry`
    - `observe(self, route: str, status: int, latency_ms: float, codes: Sequence[str]) -> None`

- [ ] **Step 1: Write failing unit tests in `tests/test_prom.py`**

Cover:
1. `test_normalize_error_code`:
   - `normalize_error_code("model_year:out_of_range:2027") == "model_year:out_of_range"`
   - `normalize_error_code("model_year:out_of_range:other") == "model_year:out_of_range"`
   - `normalize_error_code("model_year:out_of_range") == "model_year:out_of_range"`
   - `normalize_error_code("make:unknown") == "make:unknown"`
2. `test_prom_observe_counts_latency_and_duplicates`:
   - Build a minimal `FastAPI()` with `app.state.recorder = NullRecorder()` and `prom = PromMetrics(app)`.
   - Call `prom.observe("predict", 422, 125.0, ["make:unknown", "make:unknown", "model_year:out_of_range:2027", "model_year:out_of_range:other"])`.
   - Assert `prom.registry.get_sample_value("carvet_http_requests_total", {"route": "predict", "status": "422"}) == 1.0`.
   - Assert `prom.registry.get_sample_value("carvet_http_request_duration_seconds_count", {"route": "predict"}) == 1.0`.
   - Assert `prom.registry.get_sample_value("carvet_http_request_duration_seconds_sum", {"route": "predict"}) == pytest.approx(0.125)`.
   - Assert `prom.registry.get_sample_value("carvet_http_request_duration_seconds_bucket", {"route": "predict", "le": "0.1"}) == 0.0` and `le="0.25"` is `1.0` and `le="5.0"` is `1.0`.
   - Assert `prom.registry.get_sample_value("carvet_errors_total", {"route": "predict", "code": "make:unknown"}) == 2.0`.
   - Assert `prom.registry.get_sample_value("carvet_errors_total", {"route": "predict", "code": "model_year:out_of_range"}) == 2.0`.
3. `test_no_created_series`:
   - Collect all metric families from `prom.registry.collect()` after an `observe(...)` call.
   - Assert no sample `s.name.endswith("_created")`.
4. `test_state_collector_pre_lifespan_and_null_recorder`:
   - Fresh `FastAPI()` with `app.state.recorder = NullRecorder()` (no `bundle` or `search` attributes on `app.state`).
   - Assert `carvet_db_up == 0.0`, `carvet_db_enabled == 0.0`.
   - Collect sample names and assert `"carvet_db_write_failures_total"` is present with value `0.0`.
   - Assert `carvet_model_info` and `carvet_search_rows` are absent (`None` from `get_sample_value` / not in collected family names).
   - Assert `python_info` sample is present (proves default Python collectors are registered).
5. `test_state_collector_db_recorder_ok_down_and_failures(sqlite_recorder)`:
   - Attach real `sqlite_recorder` to `app.state.recorder`.
   - In initial `"ok"` state: `carvet_db_up == 1.0`, `carvet_db_enabled == 1.0`, `carvet_db_write_failures_total == 0.0`.
   - Trigger `_mark_down()` and increment `sqlite_recorder.failures = 3`: assert `carvet_db_up == 0.0`, `carvet_db_enabled == 1.0`, `carvet_db_write_failures_total == 3.0`.
6. `test_state_collector_never_raises(caplog)`:
   - Set `app.state.recorder` to an object whose `status` property raises `RuntimeError("boom")`.
   - Assert `list(prom.registry.collect())` succeeds without raising and logs an error.

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/test_prom.py -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'app.prom'`).

- [ ] **Step 3: Implement `app/prom.py`**

Implement in `app/prom.py`:
- Call `prometheus_client.disable_created_metrics()` once at module import.
- `HISTOGRAM_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0)`.
- `normalize_error_code(code: str) -> str`: if `code.startswith("model_year:out_of_range")`, return `"model_year:out_of_range"`; else return `code`.
- Custom `_StateCollector(Collector)` holding `app: FastAPI`:
  - Reads `recorder = getattr(app.state, "recorder", None)`; if present, derives `status = recorder.status`:
    - `GaugeMetricFamily("carvet_db_up", ..., value=1.0 if status == "ok" else 0.0)`
    - `GaugeMetricFamily("carvet_db_enabled", ..., value=1.0 if status in ("ok", "down") else 0.0)`
    - `CounterMetricFamily("carvet_db_write_failures", ..., value=float(getattr(recorder, "failures", 0)))` (no `_total` suffix; `prometheus_client` appends `_total` on exposition)
  - Reads `bundle = getattr(app.state, "bundle", None)`; if present, yields `GaugeMetricFamily("carvet_model_info", ..., labels=["app_version", "model_version"])` with `[APP_VERSION, bundle.card.version]` and value `1.0`.
  - Reads `search = getattr(app.state, "search", None)`; if present, yields `GaugeMetricFamily("carvet_search_rows", ..., value=float(len(search.rows)))`.
  - Wrap each independent block (or collector body) in `try/except Exception:` logging to `logging.getLogger("carvet.prom")` so one broken attribute never breaks the scrape and yields whatever succeeded.
- `PromMetrics(app: FastAPI)`:
  - `self.registry = CollectorRegistry()`
  - Register `ProcessCollector(registry=self.registry)`, `PlatformCollector(registry=self.registry)`, `GCCollector(registry=self.registry)`.
  - Register `Counter("carvet_http_requests", ..., ["route", "status"], registry=self.registry)` (exposes `carvet_http_requests_total`).
  - Register `Histogram("carvet_http_request_duration_seconds", ..., ["route"], buckets=HISTOGRAM_BUCKETS, registry=self.registry)`.
  - Register `Counter("carvet_errors", ..., ["route", "code"], registry=self.registry)` (exposes `carvet_errors_total`).
  - Register `_StateCollector(app)` on `self.registry`.
  - `observe(self, route: str, status: int, latency_ms: float, codes: Sequence[str]) -> None`: increments request counter with `status=str(status)`, observes `latency_ms / 1000.0`, and increments error counter once per `normalize_error_code(code)` in `codes`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/test_prom.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add app/prom.py tests/test_prom.py
git commit -m "feat: add Prometheus metrics registry and custom state collector"
```

---

### Task 3: Wire `PromMetrics` and metrics HTTP server into `app/main.py`

**Files:**
- Modify: `app/main.py:14-26, 143-228`
- Modify: `tests/test_prom.py`

**Interfaces:**
- Consumes:
  - `Settings.metrics_port` from Task 1
  - `PromMetrics` from Task 2
  - `prometheus_client.start_http_server(port, addr="0.0.0.0", registry=...) -> tuple[WSGIServer, threading.Thread]`
- Produces:
  - `app.state.prom: PromMetrics`
  - `app.state.metrics_server: Any | None` (`None` when disabled or failed to bind)
  - `app.state.metrics_thread: threading.Thread | None` (`None` when disabled or failed to bind)

- [ ] **Step 1: Write failing integration tests in `tests/test_prom.py`**

Add tests covering every spec integration requirement (Tests 1–9 from the spec):
1. `test_http_requests_histogram_and_errors(client, valid)`:
   - Call `GET /health`, `POST /predict` (with `valid`), `POST /predict` (invalid: e.g. missing/bad `make`), and `GET /nope`.
   - Assert `carvet_http_requests_total` has `{route="health", status="200"} == 1`, `{route="predict", status="200"} == 1`, `{route="predict", status="422"} == 1`, `{route="other", status="404"} == 1`.
   - Assert `carvet_http_request_duration_seconds_count` matches per route (`health == 1`, `predict == 2`, `other == 1`).
   - Assert `carvet_errors_total` has the invalid `/predict`'s error code(s) and `{route="other", code="not_found"} == 1`.
2. `test_db_disabled_and_info_metrics_with_real_null_recorder(client, bundle)`:
   - Assert `isinstance(client.app.state.recorder, NullRecorder)`.
   - Assert `carvet_db_up == 0.0`, `carvet_db_enabled == 0.0`, exact sample name `carvet_db_write_failures_total == 0.0`.
   - Assert `carvet_model_info{app_version=APP_VERSION, model_version=bundle.card.version} == 1.0`.
   - Assert `carvet_search_rows == float(len(client.app.state.search.rows))`.
3. `test_out_of_range_model_years_collapse_to_single_series(client, valid)`:
   - Confirmed in `app/validation.py`: `PredictRequest.model_year` is `StrictInt` with no Pydantic range check, and `FieldError.code` clamps years outside `1900..2100` to `"other"`. So `model_year=2027` produces `model_year:out_of_range:2027` and `model_year=1800` produces `model_year:out_of_range:other`; both are exercised here.
   - Send `POST /predict` with `{**valid, "model_year": 2027}` and `{**valid, "model_year": 1800}`.
   - Assert `carvet_errors_total{route="predict", code="model_year:out_of_range"} == 2.0`.
   - Assert no other sample in `carvet_errors_total` has a `code` starting with `"model_year:out_of_range"`.
4. `test_main_app_metrics_route_returns_404(client)`:
   - `assert client.get("/metrics").status_code == 404`
   - `assert client.app.state.prom.registry.get_sample_value("carvet_http_requests_total", {"route": "other", "status": "404"}) == 1.0`
5. `test_metrics_port_zero_starts_no_server(client)`:
   - Assert `client.app.state.metrics_server is None` and `client.app.state.metrics_thread is None`.
6. `test_real_port_serves_metrics_and_releases_port_on_shutdown(fake_models_dir)`:
   - Retry up to 3 attempts (picking a new free port each attempt via a temporary `socket.socket()` bound to `("127.0.0.1", 0)` and closed) in case another process grabs the port between close and `start_http_server`: start `TestClient(create_app(Settings(models_dir=fake_models_dir, db_url="", metrics_port=port)))`; if `c.app.state.metrics_server is None`, retry on a fresh port (fail if all 3 attempts fail to bind).
   - Fetch `http://127.0.0.1:<port>/metrics` with `urllib.request.urlopen` (timeout=5), assert status 200, body contains `"carvet_model_info"` and `"python_info"`, and no line starts with a sample name ending in `_created `.
   - After `with TestClient(...)` exits, verify a new socket can bind `("127.0.0.1", port)`.
7. `test_port_already_taken_logs_error_and_keeps_serving(fake_models_dir, caplog)`:
   - Open and listen on a holder socket (must call `listen()`, not only `bind()`, because `prometheus_client`'s server sets `SO_REUSEADDR` and bind-only would not fail on Linux):
     `holder = socket.socket(); holder.bind(("0.0.0.0", 0)); holder.listen(); port = holder.getsockname()[1]`
   - In a `try`/`finally` (closing `holder` in `finally` after the assertions), start `TestClient(create_app(Settings(models_dir=fake_models_dir, db_url="", metrics_port=port)))`.
   - Assert `GET /health` returns 200, `app.state.metrics_server is None`, and an ERROR log record mentions the port failure.
8. `test_prom_observe_failure_does_not_break_request_or_stats(client)`:
   - Replace `client.app.state.prom.observe` with a function that raises `RuntimeError("prom boom")`.
   - Call `GET /health`, assert status 200, and assert `client.app.state.metrics.snapshot()["routes"]["health"]["count"] == 1`.

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/test_prom.py -v`
Expected: FAIL (`AttributeError: 'State' object has no attribute 'prom'`).

- [ ] **Step 3: Wire `PromMetrics` and `start_http_server` in `app/main.py`**

In `app/main.py`:
- Import `start_http_server` from `prometheus_client` and `PromMetrics` from `app.prom`.
- In `create_app`:
  - Initialize `app.state.prom = PromMetrics(app)`, `app.state.metrics_server = None`, `app.state.metrics_thread = None`.
- In `MetricsMiddleware._record`:
  - Right after `app.state.metrics.observe(route, status, latency_ms, codes, now=answered_at)`, call:
    ```python
    try:
        app.state.prom.observe(route, status, latency_ms, codes)
    except Exception:
        logging.getLogger("carvet.prom").exception("prometheus observe failed")
    ```
- In `lifespan` startup, right after `app.state.recorder = recorder` (and flusher setup):
  - If `settings.metrics_port`:
    - Try `server, thread = start_http_server(settings.metrics_port, addr="0.0.0.0", registry=app.state.prom.registry)` and store on `app.state.metrics_server` / `app.state.metrics_thread`.
    - On `Exception`: log `logging.getLogger("carvet.prom").error("metrics server failed to start on port %s", settings.metrics_port, exc_info=True)` and continue serving.
- In `lifespan` `finally`:
  - If `app.state.metrics_server is not None`: call `server.shutdown()`, `server.server_close()`, `thread.join(timeout=5)`, and clear `app.state.metrics_server = None`, `app.state.metrics_thread = None`.

- [ ] **Step 4: Run full test suite to verify everything passes**

Run: `uv run pytest -v`
Expected: All tests in `tests/test_prom.py` and every existing test pass.

- [ ] **Step 5: Commit**

```bash
git add app/main.py tests/test_prom.py
git commit -m "feat: wire Prometheus metrics middleware and private HTTP server"
```

---

### Task 4: Update `README.md` and backend design spec section 10

**Files:**
- Modify: `README.md:40-50`
- Modify: `docs/superpowers/specs/2026-11-28-backend-design.md:432-450`

**Interfaces:**
- Consumes: exact metric names, labels, buckets, port, and warnings from `docs/superpowers/specs/2026-12-07-prometheus-metrics-design.md`
- Produces: updated operator and design documentation

- [ ] **Step 1: Add "Metrics" section to `README.md`**

Add a `## Metrics` section (before `## Run and deploy`) containing:
- Setting `CARVET_METRICS_PORT` (default `9000`, `0` disables) and local run check (`http://localhost:9000/metrics` serves Prometheus metrics while `http://localhost:8000/metrics` returns `404`).
- The exact metric table (names, types, labels, and `carvet_http_request_duration_seconds` buckets `0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5`, plus `process_*` on Linux and `python_*`, with `_created` series disabled).
- Per-process note: metrics are per process and summed across pods by Prometheus, so the `replicas: 1` limit no longer applies to them; `/internal/stats` and `request_metrics` rows remain per process.
- Health probe note: kubelet probes call `/health` every few seconds so `route="health"` dominates request counts; keep counting it, and filter `route!="health"` in dashboards and error-rate alerts, e.g.:
  `sum(rate(carvet_http_requests_total{route!="health",status=~"5.."}[5m])) / sum(rate(carvet_http_requests_total{route!="health"}[5m]))`
- Port-exposure warning: port `9000` binds `0.0.0.0`, so any pod in the cluster can read the metrics (there are no NetworkPolicies). That is accepted because the data is counts and versions only, never user input or secrets (which is also why no label value may carry user input). Port `9000` must never be in the Kubernetes Service or the Cloudflare tunnel.

- [ ] **Step 2: Update section 10 of `docs/superpowers/specs/2026-11-28-backend-design.md`**

In `## 10. Observability`:
- Add a **`Prometheus (`/metrics` on port 9000)`** bullet covering the port and `CARVET_METRICS_PORT` setting, the metric list, the per-process / Prometheus-summing multi-replica note (while `/internal/stats` and `request_metrics` stay per process), the never-in-Service-or-tunnel / cluster-internal note, and the `route!="health"` guidance with the example error-rate PromQL query.
- Update the **`No alerting.`** bullet to note that the Prometheus metrics now make alerting possible (alert rules are out of scope in this repo).

- [ ] **Step 3: Run full test suite as final verification**

Run: `uv run pytest`
Expected: All tests pass with 0 failures.

- [ ] **Step 4: Commit**

```bash
git add README.md docs/superpowers/specs/2026-11-28-backend-design.md
git commit -m "docs: document Prometheus metrics endpoint in README and spec section 10"
```
