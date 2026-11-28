# Run the API on a Mac

How to run and test the Carvet API on your own Mac. The API runs natively with uv. You do not need Docker or a database. Commands are for zsh (the default Terminal).

## What you get

- The API at `http://localhost:8000`, with the model loaded.
- The test suite (pytest) passing.
- Interactive docs at `/docs` and the monitoring dashboard at `/internal/dashboard`.
- No database. `/health` shows `"db":"disabled"` and the dashboard says "Database not configured". Everything else works.

## Install the tools

You need Git, uv, OpenMP (for XGBoost), and optionally Node.js and the Bruno app. Homebrew makes this easy. If you do not have it, install it from https://brew.sh first.

```zsh
brew install git uv libomp
```

Alternatives:

- Git: `xcode-select --install`.
- uv: `curl -LsSf https://astral.sh/uv/install.sh | sh`.

For the Bruno tests, also install Node.js (only needed for the command line tool) and optionally the Bruno app:

```zsh
brew install node
brew install --cask bruno
```

Check the tools:

```zsh
git --version
uv --version
```

## Get the code

```zsh
git clone <repo-url> carvet-backend
cd carvet-backend
```

## Install Python and packages

```zsh
uv sync --locked
```

This installs Python 3.14 (the version in `.python-version`) if you do not have it, creates `.venv`, and installs the exact locked packages. To install Python on its own first, run `uv python install 3.14`.

## Run the tests

```zsh
uv run pytest
```

Expected: every test passes (a line like `181 passed`). The first run can take a minute.

## Run the API

The settings come from environment variables that start with `CARVET_`. There is no `.env` file. Set the admin host in the shell, then start the server:

```zsh
export CARVET_ADMIN_HOST=localhost
uv run uvicorn app.main:app --reload
```

Leave this terminal open. In a browser or a second terminal:

- `http://localhost:8000/health` returns JSON with `"model_sha256_ok":true` and `"db":"disabled"`.
- `http://localhost:8000/docs` shows the interactive API docs. They are on because `CARVET_ENV` defaults to `dev`.
- `http://localhost:8000/internal/dashboard` shows the dashboard. It works because the admin host is `localhost`.

```zsh
curl -s http://localhost:8000/health
```

## Test with Bruno

The `bruno/` folder is a collection that calls every endpoint. The `local` environment points at `http://localhost:8000` and needs no values.

With the API running (started with `CARVET_ADMIN_HOST=localhost`), open a second terminal in the repository and run:

```zsh
cd bruno
npx @usebruno/cli@4.4.0 run -r --env local
```

Every request and test should pass. The first run downloads the command line tool.

To use the app instead, open Bruno, choose Open Collection, pick the `bruno/` folder, select the `local` environment and run the collection. If the app is not installed with Homebrew, download it from https://www.usebruno.com/downloads.

## Optional: use a MySQL database

Skip this unless you want to see request logging and the dashboard numbers. You need an existing MySQL server and a database called `carvet` on it (for example the one on the homelab). Do not install MySQL on your Mac for this. Replace the placeholders.

Create the tables once. This needs an admin user. Run the script and answer its questions (host, port, database, admin user, then the password, which is not shown). It lists the migrations and changes nothing until you answer `y`:

```zsh
uv run python scripts/migrate.py
```

Then start the API with the app user, which only needs SELECT, INSERT and DELETE. This password goes into a URL, so percent-encode it first if it has characters like `@ / : #`: `uv run python -c "import urllib.parse; print(urllib.parse.quote(input(), safe=''))"`.

```zsh
export CARVET_DB_URL='mysql+pymysql://carvet_app:<password>@<mysql-host>/carvet'
export CARVET_ADMIN_HOST=localhost
uv run uvicorn app.main:app --reload
```

`/health` now shows `"db":"ok"`. The MySQL user must be allowed to log in from your laptop's address. Setting up users is described in [deploy-proxmox.md](deploy-proxmox.md).

## Stop the API

Press `Ctrl+C` in the terminal that runs uvicorn. To clear the variables you set in that terminal:

```zsh
unset CARVET_ADMIN_HOST CARVET_DB_URL
```

## Troubleshooting

**`Library not loaded: libomp.dylib` or an XGBoost import error.** OpenMP is missing. Run `brew install libomp`, then run the command again.

**`Address already in use` on port 8000.** Another program uses the port. Find it with `lsof -i :8000`, stop it, or start the API on another port: `uv run uvicorn app.main:app --reload --port 8001`. Then use that port in the browser. The Bruno `local` environment expects 8000.

**Startup stops with `sha256 mismatch for <file>`.** The API refuses to start if a file in `models/` differs from the model card. Do not edit the card. Most often a Git setting changed the line endings of a CSV file. The simplest fix is a fresh clone. If the clone is old, update it first so you get `.gitattributes`. Run `git status` first and check that you made no changes of your own in `models/`, because the next commands discard them. Then restore only the model files:

```zsh
git pull
rm -r models
git checkout -- models
```

If it still fails, make a fresh clone.

**`test_golden` fails with tiny differences.** The tests compare predictions with the notebook values to 1e-6. If a new computer or platform gives a tiny difference, do not change the tolerance. Report it with your CPU type, macOS version and the output of `uv pip list`.

**`/internal/dashboard` returns 404.** The API was started without `CARVET_ADMIN_HOST=localhost`. Stop it and start it again with the variable set.

**`uv: command not found` after install.** Open a new terminal window so the path is reloaded.
