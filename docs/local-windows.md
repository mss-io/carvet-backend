# Run the API on Windows

How to run and test the Carvet API on your own Windows PC. The API runs natively with uv. You do not need Docker or a database. Commands are for PowerShell (Windows 10 or 11).

## What you get

- The API at `http://localhost:8000`, with the model loaded.
- The test suite (pytest) passing.
- Interactive docs at `/docs` and the monitoring dashboard at `/internal/dashboard`.
- No database. `/health` shows `"db":"disabled"` and the dashboard says "Database not configured". Everything else works.

## Install the tools

You need Git, uv, the Microsoft Visual C++ Redistributable (for XGBoost), and optionally Node.js and the Bruno app. Open PowerShell and run:

```powershell
winget install --id Git.Git -e
winget install --id=astral-sh.uv -e
winget install Microsoft.VCRedist.2015+.x64
```

Alternative for uv, without winget:

```powershell
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
```

If the Redistributable is already installed, winget says so and does nothing. You can also download "Microsoft Visual C++ Redistributable (x64)" from Microsoft.

For the Bruno tests, also install Node.js (only needed for the command line tool) and optionally the Bruno app:

```powershell
winget install OpenJS.NodeJS.LTS
winget install Bruno.Bruno
```

If the Bruno package is not found, download the app from https://www.usebruno.com/downloads.

Close PowerShell and open a new window so the new programs are found. Then check:

```powershell
git --version
uv --version
```

## Get the code

```powershell
git clone <repo-url> carvet-backend
cd carvet-backend
```

Clone with a current Git. The repository has a `.gitattributes` file that keeps the files in `models/` byte for byte, so Windows does not change their line endings.

## Install Python and packages

```powershell
uv sync --locked
```

This installs Python 3.14 (the version in `.python-version`) if you do not have it, creates `.venv`, and installs the exact locked packages. To install Python on its own first, run `uv python install 3.14`.

## Run the tests

```powershell
uv run pytest
```

Expected: every test passes (a line like `181 passed`). The first run can take a minute.

## Run the API

The settings come from environment variables that start with `CARVET_`. There is no `.env` file. Set the admin host in the shell, then start the server:

```powershell
$env:CARVET_ADMIN_HOST = "localhost"
uv run uvicorn app.main:app --reload
```

Leave this window open. In a browser or a second PowerShell window:

- `http://localhost:8000/health` returns JSON with `"model_sha256_ok":true` and `"db":"disabled"`.
- `http://localhost:8000/docs` shows the interactive API docs. They are on because `CARVET_ENV` defaults to `dev`.
- `http://localhost:8000/internal/dashboard` shows the dashboard. It works because the admin host is `localhost`.

```powershell
curl.exe -s http://localhost:8000/health
```

Use `curl.exe` with the `.exe`. Plain `curl` in PowerShell 5 is a different command.

## Test with Bruno

The `bruno/` folder is a collection that calls every endpoint. The `local` environment points at `http://localhost:8000` and needs no values.

With the API running (started with `CARVET_ADMIN_HOST` set to `localhost`), open a second PowerShell window in the repository and run:

```powershell
cd bruno
npx @usebruno/cli@4.4.0 run -r --env local
```

Every request and test should pass. The first run downloads the command line tool.

To use the app instead, open Bruno, choose Open Collection, pick the `bruno` folder, select the `local` environment and run the collection.

## Optional: use a MySQL database

Skip this unless you want to see request logging and the dashboard numbers. You need an existing MySQL server and a database called `carvet` on it (for example the one on the homelab). Do not install MySQL on your PC for this. Replace the placeholders.

Create the tables once. This needs an admin user. Run the script and answer its questions (host, port, database, admin user, then the password, which is not shown). It lists the migrations and changes nothing until you answer `y`:

```powershell
uv run python scripts/migrate.py
```

Then start the API with the app user, which only needs SELECT, INSERT and DELETE. This password goes into a URL, so percent-encode it first if it has characters like `@ / : #`: `uv run python -c "import urllib.parse; print(urllib.parse.quote(input(), safe=''))"`.

```powershell
$env:CARVET_DB_URL = "mysql+pymysql://carvet_app:<password>@<mysql-host>/carvet"
$env:CARVET_ADMIN_HOST = "localhost"
uv run uvicorn app.main:app --reload
```

`/health` now shows `"db":"ok"`. The MySQL user must be allowed to log in from your PC's address. Setting up users is described in [deploy-proxmox.md](deploy-proxmox.md).

## Stop the API

Press `Ctrl+C` in the window that runs uvicorn. To clear the variables you set in that window:

```powershell
Remove-Item Env:CARVET_ADMIN_HOST, Env:CARVET_DB_URL -ErrorAction SilentlyContinue
```

## Troubleshooting

**An error about a missing DLL, or `xgboost` fails to import.** XGBoost needs the Microsoft Visual C++ Redistributable (x64). Run `winget install Microsoft.VCRedist.2015+.x64`, restart PowerShell and try again.

**`Address already in use`, `[WinError 10048]` or another port 8000 error.** Another program uses the port. Find it with `Get-NetTCPConnection -LocalPort 8000`, stop it, or start the API on another port: `uv run uvicorn app.main:app --reload --port 8001`. Then use that port in the browser. The Bruno `local` environment expects 8000.

**Startup stops with `sha256 mismatch for <file>`.** The API refuses to start if a file in `models/` differs from the model card. Do not edit the card. Most often Git changed the line endings of a CSV file (LF to CRLF) because the clone was made before `.gitattributes` existed. The simplest fix is a fresh clone into a new folder. If you would rather repair the clone, update it first so you get `.gitattributes`. Run `git status` first and check that you made no changes of your own in `models/`, because the next commands discard them. Then restore only the model files:

```powershell
git pull
Remove-Item -Recurse -Force models
git checkout -- models
```

If it still fails, make a fresh clone.

**`test_golden` fails with tiny differences.** The tests compare predictions with the notebook values to 1e-6. A new platform such as Windows can give a tiny difference. Do not change the tolerance. Report it with your CPU type, Windows version and the output of `uv pip list`.

**`/internal/dashboard` returns 404.** The API was started without `CARVET_ADMIN_HOST` set to `localhost`. Stop it and start it again with the variable set.

**`uv` or `git` is not recognized.** Close PowerShell and open a new window so the path is reloaded.

**`running scripts is disabled` when you use `npx`.** Run `npx.cmd @usebruno/cli@4.4.0 run -r --env local` instead.
