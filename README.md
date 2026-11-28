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

## Run and deploy

- Mac: [docs/local-mac.md](docs/local-mac.md)
- Windows: [docs/local-windows.md](docs/local-windows.md)
- Proxmox homelab (Docker, database, migrations, backups): [docs/deploy-proxmox.md](docs/deploy-proxmox.md)
- Cloudflare in front of the homelab (tunnel routes, Access, the Worker's token): [docs/deploy-cloudflare.md](docs/deploy-cloudflare.md)
- Frontend integration (a prompt for an agent in `carvet-frontend`): [docs/frontend-integration-prompt.md](docs/frontend-integration-prompt.md)

## Releases

The version lives in `pyproject.toml` (`project.version`). When a pull request is merged into `main`, the `Release tag` workflow (`.github/workflows/release-tag.yml`) tags the merge commit as `v<version>`, for example `v1.0.0`. If that tag already exists, it does nothing, so tags never move. To release a new version, bump `project.version` in the pull request and run `uv lock`: a fix is `1.0.1`, a new model version (`models/v2`) is `1.1.0`. Build the container image from the tag (`git checkout v1.0.0`) and push it under the same version, never reusing a tag.
