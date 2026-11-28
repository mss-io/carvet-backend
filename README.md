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

XGBoost needs OpenMP. Run `brew install libomp`, or the tests fail to import xgboost. Linux and the Docker image need nothing extra (the image installs libgomp1).

## Deploy

Container, firewall, database, Cloudflare and backup steps are in [docs/deploy.md](docs/deploy.md).
