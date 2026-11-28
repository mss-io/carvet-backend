# Deploy on the Proxmox homelab

How to run the Carvet API on the homelab. Follow the sections in order the first time. Replace every `<placeholder>` with your own value.

## Overview

```
Browser ──▶ carvet.<domain>/predict, /explore ...   static assets (free, unlimited)
Browser ──▶ carvet.<domain>/api/*                   frontend Worker script:
               route allowlist, rate limit per IP, 2 KB body limit,
               strips "/api", adds CF-Access-Client-Id / -Secret
                     │
                     ▼
            api.<domain>  (Cloudflare Access: service-token policy)
                     │  existing Cloudflare Tunnel (existing cloudflared host)
                     ▼
            Ubuntu VM: Docker Compose, container "api" (FastAPI, port 8000)
                     │
                     ▼
            existing MySQL CT: database "carvet"

Team ──▶ carvet-admin.<domain> (Cloudflare Access: team email policy) ──▶ same tunnel ──▶ api /internal/*
```

The API runs as one uvicorn process. It keeps no state except in-memory counters.

## VM setup

Use an Ubuntu VM. Install Docker Engine and the compose plugin from Docker's apt repository, then:

```bash
sudo apt-get update && sudo apt-get install -y git
sudo usermod -aG docker "$USER"   # log out and in again
git clone <repo-url> carvet-backend && cd carvet-backend
```

Create the secrets file:

```bash
cp .env.example .env
chmod 600 .env
```

Edit `.env`: set `CARVET_ENV=prod`, `CARVET_ADMIN_HOST=carvet-admin.<domain>` and
`CARVET_DB_URL=mysql+pymysql://carvet_app:<password>@<ct-ip>/carvet`. Never commit `.env`.

Percent-encode the password before putting it in a DB URL, because `@ / : #` and similar characters break the URL. For example: `python3 -c "import urllib.parse; print(urllib.parse.quote(input(), safe=''))"`, then paste the output as `<password>`.

## MySQL CT

Check the version first. The migrations and the monitoring report (`scripts/monitoring_report.sql` uses `JSON_TABLE`) need MySQL 8.0.14 or newer, or MariaDB 10.6 or newer:

```bash
mysql --version
```

As an admin user. The app user and the migration user only accept logins from the API VM's address:

```sql
CREATE DATABASE carvet CHARACTER SET utf8mb4;
CREATE USER 'carvet_app'@'<api-vm-ip>' IDENTIFIED BY '<password>';
GRANT SELECT, INSERT, DELETE ON carvet.* TO 'carvet_app'@'<api-vm-ip>';
CREATE USER '<admin-user>'@'<api-vm-ip>' IDENTIFIED BY '<admin-password>';
GRANT CREATE, ALTER, INDEX, DROP, SELECT, INSERT, UPDATE, DELETE ON carvet.* TO '<admin-user>'@'<api-vm-ip>';
```

Make sure MySQL listens on the CT address (`bind-address` in the MySQL config), not only on localhost.

## Migrations

Run migrations on the API VM, through the image. The migration user only accepts logins from the API VM, and the image already has Python and `scripts/migrate.py`. Build the image first (the `.env` file from VM setup must exist, because compose reads it):

```bash
docker compose build
```

Then run the script and answer its questions:

```bash
docker compose run --rm --no-deps api uv run --no-sync python scripts/migrate.py
```

```
MySQL host [localhost]: <ct-ip>
MySQL port [3306]:
Database [carvet]:
Admin user (needs CREATE, ALTER, INDEX, DROP on the database): <admin-user>
Admin password:
Migrations to apply: 001_init
Apply 1 migration(s)? [y/N]: y
applied: 001_init
```

Press Enter to keep a default in brackets. The password is not shown while you type, and it never goes on a command line, into shell history or into a file. Type it as it is: the script handles characters like `@ / : #` itself. Nothing changes until you answer `y`.

The script applies `migrations/NNN_*.sql` in order and records each one in `schema_migrations`. Running it again prints `nothing to apply`. It runs fine in the read-only container.

Run it again whenever an update adds a file to `migrations/`, before `docker compose up -d` starts the new version (see Deploy). The app never changes the tables itself.

## Tunnel hostnames

In Cloudflare Zero Trust, open Networks > Tunnels, pick the existing tunnel, and add two public hostnames. Both point to `http://<api-vm-ip>:8000`:

- `api.<domain>`
- `carvet-admin.<domain>`

The API only serves `/internal/*` when the Host header equals `CARVET_ADMIN_HOST`, so `api.<domain>` can never reach it.

There is no firewall on the VM or the CT. Anyone on the home network can reach port 8000 directly, skip Cloudflare Access and the Worker's rate limit, and open the dashboard by sending `Host: carvet-admin.<domain>`. This is an accepted risk: the dashboard shows only counts, error codes and search misses, with no personal data. MySQL still only accepts the Carvet users from the API VM's address, and their passwords.

## Access apps

Create one Access application per hostname (Zero Trust > Access > Applications > Add > Self-hosted).

- `api.<domain>`: one policy with action Service Auth, including the service token that the Worker uses. Create the token under Access > Service Auth > Service Tokens. Copy the ID and secret when shown, because the secret is shown once. Service tokens do not use user seats.
- `carvet-admin.<domain>`: one policy with action Allow, listing the team emails.

Notes on seats:

- The free Zero Trust plan has 50 user seats. A seat is taken at a person's first login.
- To remove someone, delete their email from the policy first. Then remove the user in Zero Trust > Team & Resources > Users. Removing the seat alone does not block them.

## Worker secrets

In the frontend repo, set these for the Worker:

```bash
npx wrangler secret put ACCESS_CLIENT_ID
npx wrangler secret put ACCESS_CLIENT_SECRET
```

`API_ORIGIN` is a plain var in `wrangler.jsonc`, not a secret: `https://api.<domain>`.

## Deploy

On the VM:

```bash
cd carvet-backend
git pull
docker compose build
docker compose up -d
curl -s localhost:8000/health
```

For an update, check whether `git pull` brought a new file in `migrations/` (`git diff --stat HEAD@{1} -- migrations`). If it did, run the Migrations step after `docker compose build` and before `docker compose up -d`. Otherwise the new version starts against the old tables, and its database writes fail quietly.

Expected: `"status":"ok"`, `"model_sha256_ok":true` and `"db":"ok"`. Without a database the value is `"db":"disabled"`. Then open `https://carvet-admin.<domain>/internal/dashboard` and sign in.

Smoke test of the whole API through the tunnel, from a machine where `bruno/.env` is filled in (see the README, "Manual API testing with Bruno"):

```bash
cd bruno
npx @usebruno/cli@4.4.0 run 1-health-meta 2-predict 3-search-vehicles 4-pick-and-predict -r --env tunnel
```

Expected: every request and test passes. `/internal/*` is skipped because `carvet-admin.<domain>` needs an email login.

Useful commands: `docker compose ps` (shows health), `docker compose logs -f api`.

## Rollback

Every model version is inside the image, so rolling back the model needs no rebuild.

1. Set `CARVET_MODEL_VERSION=<previous>` in `.env`.
2. Run `docker compose up -d`.

Model-only rollback works only between versions that use the same ML library pins. If the pins differ, roll back the code instead (the startup version check refuses a mismatch).

To roll back code, `git checkout <previous-commit>`, then `docker compose build && docker compose up -d`.

New model versions (for example v2): the notebook produces the 4 files. Add them under `models/v2/`, update the ML library pins only if the model card says so, open a PR, wait for CI (golden test for v2), merge, deploy, then switch the env var. The ML libraries change only together with a new model version.

## Backups

Run the backup on the MySQL CT, or wherever the existing DB backups run. If the CT already has dump-based backups, add `carvet` to them instead.

1. Create a read-only backup user (as an admin user on the CT). `mysqldump --single-transaction --no-tablespaces` needs only SELECT on the tables, plus SHOW VIEW and TRIGGER if the schema ever gains views or triggers. `LOCK TABLES` is not needed with `--single-transaction`, and `--no-tablespaces` avoids the PROCESS privilege:

```sql
CREATE USER 'carvet_backup'@'localhost' IDENTIFIED BY '<backup-password>';
GRANT SELECT, SHOW VIEW, TRIGGER ON carvet.* TO 'carvet_backup'@'localhost';
```

2. Put the credentials in `~/.my.cnf` of the user that runs the cron job, then `chmod 600 ~/.my.cnf`. The script never takes passwords as arguments:

```
[client]
user=carvet_backup
password=<backup-password>
```

3. Put the script on the CT. From the API VM: `ssh <ct-user>@<ct-ip> mkdir -p /opt/carvet-backup`, then `scp scripts/backup_mysql.sh <ct-user>@<ct-ip>:/opt/carvet-backup/` and `chmod +x /opt/carvet-backup/backup_mysql.sh` on the CT. Copy-pasting the file content also works.
4. Add a nightly cron line (`crontab -e` on the CT):

```
15 2 * * * /opt/carvet-backup/backup_mysql.sh /var/backups/carvet >> /var/log/carvet-backup.log 2>&1
```

The script runs `mysqldump --single-transaction --no-tablespaces carvet | gzip` into `/var/backups/carvet/carvet-<date>.sql.gz` and deletes dumps older than 14 days.

5. Copy the dumps to the Proxmox backup storage, for example by adding `/var/backups/carvet` to the existing backup job, or with `rsync -a /var/backups/carvet/ <backup-host>:<backup-path>/`.
6. Test a restore once, as an admin user, into a scratch database (the dump has no `CREATE DATABASE`):

```bash
mysql -u <admin-user> -p -e 'CREATE DATABASE carvet_restore_test;'
gunzip -c carvet-<date>.sql.gz | mysql -u <admin-user> -p carvet_restore_test
mysql -u <admin-user> -p -e 'DROP DATABASE carvet_restore_test;'
```

## Monthly monitoring

A team member does this once a month.

1. Open the dashboard on the 30 d range.
2. Accuracy: if MAE on search-picked rows goes above 0.617 (the time-check MAE), investigate. Retraining would be a new model version produced by the notebook, never in the backend.
3. Drift: flag any fuel type or class whose share differs from training by more than 10 points, and any growth in year-out-of-range rejections.
4. Search misses: add aliases for the top recurring misses (PR plus test).
5. Record findings in `docs/monitoring-log.md` (date, numbers, action).
