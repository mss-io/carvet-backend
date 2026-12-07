# Prometheus metrics endpoint: design

Date: 2026-12-07. Size: small change. Target version: 1.1.0 (`registry.mss.io/carvet-backend:1.1.0`).

## Intent

Grafana Alloy, running inside the Talos Kubernetes cluster, scrapes the backend so Grafana can show
traffic, errors, latency and DB health. The metrics are summed across pods by Prometheus, so they
no longer depend on running a single replica. Everything that exists today keeps working exactly
as it does now: `/health`, `/internal/stats`, the per-minute MySQL flush into `request_metrics`, the
JSON access log and the admin-host gate.

## Goals

- Serve Prometheus metrics on a separate port (default 9000) that is reachable only inside the cluster.
- Derive the request metrics from the same observation that feeds `/internal/stats` and MySQL, so all
  three always agree.
- Name metrics and labels exactly as listed below, since dashboards and alerts will be written against them.

## Non-goals

- Kubernetes manifests, scrape annotations, Grafana dashboards, alert rules (other repos).
- Changing `/internal/stats`, `request_metrics` or the dashboard.

## Anti-goals (failure even if it "works")

- Metrics reachable on port 8000 / through the Cloudflare tunnel.
- Unbounded label values (request ids, paths, query strings, vehicle names, any free user input).
- A metrics bug failing a request, or a metrics port problem taking the API down.

## Constraints

- Python 3.14, FastAPI + uvicorn `--workers 1`, read-only container (only `/tmp` writable).
- `prometheus_client==0.26.0` (current; `start_http_server` returns `(server, thread)`).
- Tests must not open real ports, except one test that does it on purpose with a free port.

## Approaches considered

1. **Chosen: the `prometheus_client` built-in HTTP server on its own port**, with a dedicated
   `CollectorRegistry` per app. The request metrics are updated in `MetricsMiddleware._record`, and the state
   metrics are read from `app.state` at scrape time by a custom collector. This is the simplest way to
   meet "separate port, never public", and you specified it.
2. Rejected: `/metrics` route on the FastAPI app (port 8000 sits behind the tunnel), or a second
   uvicorn/ASGI server on 9000 (more event-loop plumbing, same result).
3. Rejected: pushing `db_up`, failure counts and `search_rows` into gauges whenever they change (hooks in
   `db.py`/search, risk of drift). Reading them at scrape time is always correct.
4. Rejected: exporting from `Metrics.snapshot()`. Its counts are only status classes and its latencies
   are percentiles, so it cannot produce exact status codes or histogram buckets.

## Design

### Config

`app/config.py`: `metrics_port: int = 9000` (env `CARVET_METRICS_PORT`), `0` disables the endpoint.
Validated to `0..65535`.

### Module `app/prom.py`

`PromMetrics`: one instance per app, created in `create_app` and stored as `app.state.prom`.

- `self.registry = CollectorRegistry()` plus `ProcessCollector(registry=...)`,
  `PlatformCollector(registry=...)` and `GCCollector(registry=...)`, so the `process_*` and `python_*`
  metrics appear on the dedicated registry. `process_*` is Linux-only, so it appears in the container
  but not in tests on macOS.
- Request metrics (registered on `self.registry`):

  | Metric | Type | Labels |
  |---|---|---|
  | `carvet_http_requests_total` | counter | `route`, `status` |
  | `carvet_http_request_duration_seconds` | histogram, buckets `0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5` (+Inf) | `route` |
  | `carvet_errors_total` | counter | `route`, `code` |

  Bucket choice: measured locally against the real model and search dataset, `/predict` takes ~6.3 ms
  cold and ~2.3–3.2 ms warm, and `/search` takes ~37.7 ms cold and ~23.8–36.7 ms warm. Normal
  requests stay well below 5 s, so the 5 s upper bucket is sufficient and no 10 s bucket is needed.

  `observe(route, status, latency_ms, codes)`: increments the request counter with `status=str(status)`,
  observes `latency_ms / 1000` and increments `carvet_errors_total` once per entry in `codes`. Duplicate
  entries count twice, the same as the `Counter.update` in `/internal/stats`.
- State collector (custom `Collector`, reads `app.state` on every scrape). Recorder `status` values
  in the codebase are `"disabled"` (`NullRecorder` in `app/recording.py`) and `"ok"` / `"down"`
  (`DbRecorder` in `app/db.py`):

  | Metric | Type | Labels | Value |
  |---|---|---|---|
  | `carvet_db_up` | gauge | none | 1 if `recorder.status == "ok"`, else 0 (0 for `"down"` and `"disabled"`) |
  | `carvet_db_enabled` | gauge | none | 1 if `recorder.status in ("ok", "down")`, else 0 (`"disabled"`) |
  | `carvet_db_write_failures_total` | counter | none | `getattr(recorder, "failures", 0)` (pass `carvet_db_write_failures` to `CounterMetricFamily`; `prometheus_client` appends `_total` on exposition) |
  | `carvet_model_info` | gauge | `app_version`, `model_version` | always 1 |
  | `carvet_search_rows` | gauge | none | `len(app.state.search.rows)` |

  Before the lifespan has loaded the bundle and the search index (only in the first moments of
  startup), `carvet_model_info` and `carvet_search_rows` are left out instead of being reported wrong.
  The collector never raises: on error it logs and returns what it has.

- Call `prometheus_client.disable_created_metrics()` once at import or startup. This is process-wide;
  nothing uses the `_created` series.

### Label bounds

- `route`: `KNOWN_ROUTES ∪ {"other"}`, exactly as computed in `_record`.
- `status`: an HTTP status code.
- `code`: the error codes already collected in scope state: field × pydantic/validation type, fixed
  HTTP types (`not_found`, `too_large`, …) and `query.<known field>:<type>`.
  **Decided:** in Prometheus only, map any code that starts with `model_year:out_of_range`
  (including `model_year:out_of_range:<year>` and the clamped `model_year:out_of_range:other`) to
  exactly `model_year:out_of_range`, using a prefix match rather than a year regex. `/internal/stats`
  and MySQL keep the year.
- **Rule for any future code:** no label value may carry user input.

### Wiring in `app/main.py`

- `create_app`: `app.state.prom = PromMetrics(app)`.
- `MetricsMiddleware._record`: right after `app.state.metrics.observe(...)`, call
  `app.state.prom.observe(route, status, latency_ms, codes)` in its own `try/except` that logs, so a
  Prometheus error never affects the stats, the MySQL flush or the access log.
- Lifespan startup, after the recorder is set: if `settings.metrics_port` is non-zero, run
  `start_http_server(port, addr="0.0.0.0", registry=prom.registry)` and keep `(server, thread)`.
  On `OSError` (or any exception), log `"metrics server failed to start on port N"` at ERROR and
  keep serving (your decision). Alloy will then show the target as down.
- Lifespan shutdown: `server.shutdown(); server.server_close(); thread.join(timeout=5)`.
- Nothing is added to the FastAPI router. `GET /metrics` on 8000 stays a 404 (`route="other"`).

### Dockerfile

`EXPOSE 8000 9000` (documentation only). The CMD is unchanged.

### Tests (`tests/test_prom.py`; `tests/conftest.py` `settings` fixture gets `metrics_port=0`)

Values are read with `registry.get_sample_value(...)`.

1. Requests to `/health`, a valid `/predict`, an invalid `/predict` and `/nope`:
   `carvet_http_requests_total{route="health",status="200"} == 1`, `{predict,200} == 1`, `{predict,422} == 1`,
   `{other,404} == 1`. The `_count` of `carvet_http_request_duration_seconds` per route matches.
   `carvet_errors_total` has the invalid request's codes and `{other,not_found}`.
2. DB disabled (against the real `NullRecorder`, not a stub, so a renamed status fails the test):
   `carvet_db_up == 0`, `carvet_db_enabled == 0`, exported sample name is exactly
   `carvet_db_write_failures_total` with value `0`,
   `carvet_model_info{app_version=APP_VERSION,model_version=<fake card version>} == 1`,
   `carvet_search_rows == len(rows)`.
3. Out-of-range model years: one `/predict` with a year just outside the accepted range (for example
   2027) and one far outside (for example 1800, which is clamped to `other`) together produce a single
   `carvet_errors_total{route="predict",code="model_year:out_of_range"}` series with value 2, and no
   other `model_year:out_of_range*` series exists.
4. No sample name collected from the registry ends in `_created`.
5. `GET /metrics` on the main app returns 404.
6. `metrics_port=0`: no server or thread is started (`app.state` holds none).
7. One real-port test: pick a free port, start the app with it, fetch `http://127.0.0.1:<port>/metrics`,
   check it contains `carvet_model_info` and `python_info`. After the app shuts down the port can be
   bound again.
8. The port is already taken: the app still starts and serves `/health`, and the error is logged.
9. A Prometheus `observe` that raises does not change the response or `/internal/stats`.

All existing tests still pass.

### Docs and version

- README: a "Metrics" section covering the port and setting, how to run locally, the metric table above,
  that metrics are per process (Prometheus sums across pods, so the `replicas: 1` limit does not apply to
  them, while `/internal/stats` and the `request_metrics` rows are still per process), a note on health
  probe traffic (kubelet probes call `/health` every few seconds so `route="health"` dominates request
  counts; keep counting it, and filter `route!="health"` in dashboards and error-rate alerts, for example
  `sum(rate(carvet_http_requests_total{route!="health",status=~"5.."}[5m])) / sum(rate(carvet_http_requests_total{route!="health"}[5m]))`),
  and a port-exposure warning: port 9000 binds `0.0.0.0`, so any pod in the cluster can read the metrics
  (there are no NetworkPolicies). That is accepted because the data is counts and versions only, never
  user input or secrets (which is also why the no-user-input label rule matters). Port 9000 must never
  be in the Kubernetes Service or the Cloudflare tunnel.
- Backend spec section 10: a bullet with the same facts, including the `route!="health"` guidance for
  dashboards and error-rate alerts (with the same example query). The "No alerting" line notes that the
  Prometheus metrics now make alerting possible (rules are out of scope here).
- `pyproject.toml` `version = "1.1.0"`, `uv lock`. `app/version.py` reads pyproject, so no edit there.

## Left to the builder

- Internal names inside `app/prom.py`, log wording, how the free port is picked in tests.
