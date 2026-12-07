# carvet-backend

FastAPI backend for Carvet, a SAIT course project that serves an XGBoost fuel-consumption model.

```bash
uv sync
uv run pytest
uv run uvicorn app.main:app --reload
```

Design: [docs/superpowers/specs/2026-11-28-backend-design.md](docs/superpowers/specs/2026-11-28-backend-design.md)
Plan: [docs/superpowers/plans/2026-11-28-backend-v1.md](docs/superpowers/plans/2026-11-28-backend-v1.md)

## macOS note

XGBoost needs OpenMP on a Mac: run `brew install libomp`. The full steps are in [docs/local-mac.md](docs/local-mac.md).

## Manual API testing with Bruno

The `bruno/` folder is a [Bruno](https://www.usebruno.com/) collection that calls every endpoint by hand, so you can test the API before the frontend is wired up. It is not run in CI; pytest stays the gate.

1. Install the Bruno app and open the `bruno/` folder as a collection, or use the CLI without installing anything (Node.js needed). The CLI version is pinned: `@usebruno/cli@4.4.0`.
2. Copy the variable names: `cp bruno/.env.example bruno/.env`, then fill in what you need. `bruno/.env` is git-ignored. The `local` environment needs no values.
3. Pick an environment and run it:

```bash
# local: start the API with CARVET_ADMIN_HOST=localhost first (the admin host of this environment)
cd bruno
npx @usebruno/cli@4.4.0 run -r --env local
```

| Environment | Target | Notes |
|---|---|---|
| `local` | `http://localhost:8000` | Run the API with `CARVET_ADMIN_HOST=localhost`. |
| `homelab` | `HOMELAB_BASE_URL`, straight to the VM | `/internal/*` requests send `Host: ADMIN_HOST`, which must equal the server's `CARVET_ADMIN_HOST`. |
| `tunnel` | `TUNNEL_BASE_URL` (`https://carvet-api.<domain>`) | Sends `CF-Access-Client-Id` and `CF-Access-Client-Secret` from `CF_ACCESS_CLIENT_ID` and `CF_ACCESS_CLIENT_SECRET` on every request. `/internal/*` is not reachable here, so run only the other folders: `npx @usebruno/cli@4.4.0 run 1-health-meta 2-predict 3-search-vehicles 4-pick-and-predict -r --env tunnel`. |

The access headers are added by a pre-request script in `bruno/collection.bru`, only when both variables are set, so `local` and `homelab` send nothing extra. The `4-pick-and-predict` folder is the frontend's flow in 3 steps: `1. Search` finds a vehicle by name, `2. Vehicles` lists its exact variants, and `3. Predict` predicts the first variant. Each step saves what it picked in Bruno variables for the next one, so run them in order (running the folder does that). To try another vehicle, change the query and the `find(...)` line in step 1. Every other folder holds standalone requests. Folders and requests start with a number, so Bruno lists them in the order they are meant to run.

## Metrics

The backend exposes a Prometheus `/metrics` endpoint on a separate port controlled by `CARVET_METRICS_PORT` (default `9000`; set to `0` to disable). It binds `0.0.0.0` using `prometheus_client`'s built-in HTTP server so Grafana Alloy can scrape the pod IP inside Kubernetes.

When running locally (with `uv run uvicorn app.main:app --reload` or Docker), `http://localhost:9000/metrics` serves Prometheus metrics while `http://localhost:8000/metrics` returns `404`.

| Metric | Type | Labels | Notes |
|---|---|---|---|
| `carvet_http_requests_total` | counter | `route`, `status` | `route` is one of `KNOWN_ROUTES` or `"other"`; `status` is the numeric HTTP status code |
| `carvet_http_request_duration_seconds` | histogram | `route` | buckets: `0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5` (+Inf) |
| `carvet_errors_total` | counter | `route`, `code` | `model_year:out_of_range*` is normalized to `model_year:out_of_range`; no user input in labels |
| `carvet_db_up` | gauge | none | `1` when recorder status is `"ok"`, else `0` (including when disabled) |
| `carvet_db_enabled` | gauge | none | `1` when recorder status is `"ok"` or `"down"`, `0` when `"disabled"` |
| `carvet_db_write_failures_total` | counter | none | Mirrors `recorder.failures` (`0` when disabled) |
| `carvet_model_info` | gauge | `app_version`, `model_version` | Always `1` once loaded |
| `carvet_search_rows` | gauge | none | Number of vehicle rows in the search index |

Default `process_*` (Linux only) and `python_*` collectors are also registered; `*_created` series are disabled process-wide.

- **Per-process & replicas:** Metrics are per process and summed across pods by Prometheus, so the `replicas: 1` limit no longer applies to them. `/internal/stats` and the per-minute MySQL `request_metrics` rows remain per process.
- **Health probe traffic:** Kubelet probes call `/health` every few seconds, so `route="health"` dominates request counts. Keep counting it, and filter `route!="health"` in dashboards and error-rate alerts, for example:
  ```promql
  sum(rate(carvet_http_requests_total{route!="health",status=~"5.."}[5m])) / sum(rate(carvet_http_requests_total{route!="health"}[5m]))
  ```
- **Port exposure warning:** Port `9000` binds `0.0.0.0`, so any pod in the cluster can read the metrics (there are no NetworkPolicies). That is accepted because the data is counts and versions only, never user input or secrets (which is also why no label value may carry user input). **Port `9000` must never be in the Kubernetes Service or the Cloudflare tunnel.**

## Run and deploy

- Mac: [docs/local-mac.md](docs/local-mac.md)
- Windows: [docs/local-windows.md](docs/local-windows.md)
- Proxmox homelab (Docker, database, migrations, backups): [docs/deploy-proxmox.md](docs/deploy-proxmox.md)
- Cloudflare in front of the homelab (tunnel routes, Access, the Worker's token): [docs/deploy-cloudflare.md](docs/deploy-cloudflare.md)
- Frontend integration (a prompt for an agent in `carvet-frontend`): [docs/frontend-integration-prompt.md](docs/frontend-integration-prompt.md)

## Releases

The version lives in `pyproject.toml` (`project.version`). When a pull request is merged into `main`, the `Release tag` workflow (`.github/workflows/release-tag.yml`) tags the merge commit as `v<version>`, for example `v1.0.0`. If that tag already exists, it does nothing, so tags never move. To release a new version, bump `project.version` in the pull request and run `uv lock`: a fix is `1.0.1`, a new model version (`models/v2`) is `1.1.0`. Build the container image from the tag (`git checkout v1.0.0`) and push it under the same version, never reusing a tag.
