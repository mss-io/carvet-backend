# Deploy runbook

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
              firewall: 8000 only from the cloudflared host IP
                     │
                     ▼
            existing MySQL CT: database "carvet"
              firewall: 3306 only from the API VM

Team ──▶ carvet-admin.<domain> (Cloudflare Access: team email policy) ──▶ same tunnel ──▶ api /internal/*
```

The API runs as one uvicorn process. It keeps no state except in-memory counters.

## VM setup

Use an Ubuntu VM. Install Docker Engine and the compose plugin from Docker's apt repository, then:

```bash
sudo apt-get update && sudo apt-get install -y git ufw
sudo usermod -aG docker "$USER"   # log out and in again
git clone <repo-url> carvet-backend && cd carvet-backend
```

Firewall for the host. Allow SSH first so you do not lock yourself out:

```bash
sudo ufw allow OpenSSH
sudo ufw allow from <cloudflared-ip> to any port 8000 proto tcp
sudo ufw enable
```

ufw alone does not protect Docker ports. Docker rewrites published ports before ufw's rules run, so port 8000 would stay open to the whole LAN, including `/internal`. Add a rule to the `DOCKER-USER` chain, which Docker checks first. Append this block to the end of `/etc/ufw/after.rules`, after the last `COMMIT` line:

```
*filter
:DOCKER-USER - [0:0]
-A DOCKER-USER -m conntrack --ctstate RELATED,ESTABLISHED -j RETURN
-A DOCKER-USER -p tcp -m conntrack --ctorigdstport 8000 ! -s <cloudflared-ip> -j DROP
-A DOCKER-USER -j RETURN
COMMIT
```

Then reload:

```bash
sudo ufw reload
sudo iptables -S DOCKER-USER   # the DROP rule must be listed
```

`--ctorigdstport 8000` matches the port as clients used it, before Docker's rewrite. Here the host port and container port are both 8000.

Create the secrets file:

```bash
cp .env.example .env
chmod 600 .env
```

Edit `.env`: set `CARVET_ENV=prod`, `CARVET_ADMIN_HOST=carvet-admin.<domain>` and
`CARVET_DB_URL=mysql+pymysql://carvet_app:<password>@<ct-ip>/carvet`. Never commit `.env`.

## MySQL CT

Check the version first. The migrations need MySQL 8 or MariaDB 10.5 or newer:

```bash
mysql --version
```

As an admin user. The app user and the migration user must both be allowed from the API VM, because only the API VM can reach port 3306:

```sql
CREATE DATABASE carvet CHARACTER SET utf8mb4;
CREATE USER 'carvet_app'@'<api-vm-ip>' IDENTIFIED BY '<password>';
GRANT SELECT, INSERT, DELETE ON carvet.* TO 'carvet_app'@'<api-vm-ip>';
CREATE USER '<admin-user>'@'<api-vm-ip>' IDENTIFIED BY '<admin-password>';
GRANT CREATE, ALTER, INDEX, DROP, SELECT, INSERT, UPDATE, DELETE ON carvet.* TO '<admin-user>'@'<api-vm-ip>';
```

Make sure MySQL listens on the CT address (`bind-address` in the MySQL config), not only on localhost.

Firewall on the CT: allow 3306 only from the API VM. ufw is inactive by default, so an allow rule alone does nothing. Allow SSH first, deny the rest, then enable:

```bash
sudo ufw allow OpenSSH
sudo ufw allow from <api-vm-ip> to any port 3306 proto tcp
sudo ufw default deny incoming
sudo ufw enable
```

ufw often does not work inside an unprivileged Proxmox LXC container. If `ufw enable` fails, use the Proxmox firewall for the CT instead: Datacenter > Firewall (enable it), then CT > Firewall > Options (enable it, input policy DROP), and add rules that allow TCP 3306 from `<api-vm-ip>` and TCP 22 from your admin address.

Check it. From the API VM this must connect:

```bash
nc -zv -w 5 <ct-ip> 3306
```

From another LAN host (not the API VM) the same command must fail:

```bash
nc -zv -w 5 <ct-ip> 3306
```

## Migrations

Run migrations on the API VM, through the image. Only the API VM can reach the CT, and the image already has Python and `scripts/migrate.py`. Build the image first (the `.env` file from VM setup must exist, because compose reads it):

```bash
docker compose build
```

Set the admin URL in the shell only. Never put it in `.env`. The leading space keeps the line out of shell history in bash with `HISTCONTROL=ignorespace` (the Ubuntu default), and `read -s` keeps the password off the screen:

```bash
 read -rs -p 'Admin password: ' ADMIN_PW; echo
 export CARVET_MIGRATE_DB_URL="mysql+pymysql://<admin-user>:${ADMIN_PW}@<ct-ip>/carvet"
docker compose run --rm --no-deps -e CARVET_MIGRATE_DB_URL api uv run --no-sync python scripts/migrate.py
unset ADMIN_PW CARVET_MIGRATE_DB_URL
```

The bare `-e CARVET_MIGRATE_DB_URL` passes the value from the shell without putting it on the command line. The script applies `migrations/NNN_*.sql` in order and records them in `schema_migrations`. Running it again does nothing. It runs fine in the read-only container.

## Tunnel hostnames

In Cloudflare Zero Trust, open Networks > Tunnels, pick the existing tunnel, and add two public hostnames. Both point to `http://<api-vm-ip>:8000`:

- `api.<domain>`
- `carvet-admin.<domain>`

The API only serves `/internal/*` when the Host header equals `CARVET_ADMIN_HOST`, so `api.<domain>` can never reach it.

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

Expected: `"status":"ok"`, `"model_sha256_ok":true` and `"db":"ok"`. Without a database the value is `"db":"disabled"`. Then open `https://carvet-admin.<domain>/internal/dashboard` and sign in.

Useful commands: `docker compose ps` (shows health), `docker compose logs -f api`.

### Verify the firewall

Do this once the container is running. From another LAN machine that is not the cloudflared host, this must time out (curl exit code 28). A refused connection is not a pass, because it only means nothing is listening:

```bash
curl -m 5 http://<api-vm-ip>:8000/health; echo "exit=$?"
```

From the cloudflared host the same command must return JSON:

```bash
curl -m 5 http://<api-vm-ip>:8000/health
```

## Rollback

Every model version is inside the image, so rolling back the model needs no rebuild.

1. Set `CARVET_MODEL_VERSION=<previous>` in `.env`.
2. Run `docker compose up -d`.

To roll back code, `git checkout <previous-commit>`, then `docker compose build && docker compose up -d`.

New model versions (for example v2): the notebook produces the 4 files. Add them under `models/v2/`, update the ML library pins only if the model card says so, open a PR, wait for CI (golden test for v2), merge, deploy, then switch the env var. The ML libraries change only together with a new model version.

## Backups

Run the backup on the MySQL CT, or wherever the existing DB backups run. If the CT already has dump-based backups, add `carvet` to them instead.

1. Put credentials for a read-only backup user in `~/.my.cnf` (mode 600) under `[client]`. The script never takes passwords as arguments.
2. Add a nightly cron line (`crontab -e`):

```
15 2 * * * /opt/carvet-backend/scripts/backup_mysql.sh /var/backups/carvet >> /var/log/carvet-backup.log 2>&1
```

The script runs `mysqldump --single-transaction carvet | gzip` into `/var/backups/carvet/carvet-<date>.sql.gz` and deletes dumps older than 14 days.

3. Copy the dumps to the Proxmox backup storage, for example by adding `/var/backups/carvet` to the existing backup job, or with `rsync -a /var/backups/carvet/ <backup-host>:<backup-path>/`.
4. Test a restore once: `gunzip -c carvet-<date>.sql.gz | mysql carvet_restore_test`.

## Monthly monitoring

A team member does this once a month.

1. Open the dashboard on the 30 d range.
2. Accuracy: if MAE on search-picked rows goes above 0.617 (the time-check MAE), investigate. Retraining would be a new model version produced by the notebook, never in the backend.
3. Drift: flag any fuel type or class whose share differs from training by more than 10 points, and any growth in year-out-of-range rejections.
4. Search misses: add aliases for the top recurring misses (PR plus test).
5. Record findings in `docs/monitoring-log.md` (date, numbers, action).
