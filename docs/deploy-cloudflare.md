# Put the API behind Cloudflare

How to publish the Carvet API through your existing Cloudflare Tunnel and protect it with Cloudflare Access. Do this **after** the API runs on its host: [deploy-proxmox.md](deploy-proxmox.md) up to and including Deploy, where `curl -s localhost:8000/health` on the VM returns `"status":"ok"`. Replace every `<placeholder>` with your own value.

Dashboard names below match the Cloudflare dashboard at the time of writing. If a menu has moved, search the dashboard for the item name.

## What Cloudflare does here

```
Browser ──▶ carvet.<domain>          frontend Worker (static site + /api/* proxy)
               │  adds CF-Access-Client-Id / -Secret (service token)
               ▼
            carvet-api.<domain>      Access app 1: Service Auth, only the Worker's token
               │
Team ───▶   carvet-admin.<domain>    Access app 2: Allow, team emails (email login)
               │
               ▼  both hostnames: the existing tunnel ──▶ http://<api-vm-ip>:8000 (one container)
```

| Piece | Where | Why |
|---|---|---|
| Service token `carvet-worker` | Zero Trust > Access controls > Service credentials | The Worker's login for `carvet-api.<domain>`. Machines use it instead of a person |
| Access app "Carvet API" | `carvet-api.<domain>` | Lets in requests that carry the Worker's token, and nothing else |
| Access app "Carvet admin" | `carvet-admin.<domain>` | Lets your team open the dashboard after an email login |
| Two tunnel routes | your existing tunnel | Send both hostnames to the same API, with the original `Host` header |
| Worker secrets and vars | frontend repo (`wrangler`) | Tell the Worker where the API is and which token to send |

**Order matters.** Create the token and both Access apps **before** the tunnel routes. A route without an Access app in front of it makes the API public until you add one.

## Before you start

- Your domain uses Cloudflare DNS (it is a zone in your Cloudflare account).
- The tunnel already exists and is **Healthy** under **Networking > Tunnels**, and `cloudflared` runs on a host that can reach `http://<api-vm-ip>:8000`. Check from the cloudflared host: `curl -s http://<api-vm-ip>:8000/health` returns JSON.
- Zero Trust is set up on the account (the free plan is enough). The one-time PIN login method is on by default under **Zero Trust > Settings > Authentication**.
- On the VM, `.env` has `CARVET_ADMIN_HOST=carvet-admin.<domain>`, exactly the hostname you will use below.

## 1. Create the service token

1. Go to **Zero Trust > Access controls > Service credentials > Service Tokens** and select **Create Service Token**.
2. Name: `carvet-worker`.
3. Duration: **1 year** is a good default. When it expires, the Worker gets blocked, so put a reminder in your calendar a few weeks before (see [Rotate the service token](#rotate-the-service-token)). Non-expiring is simpler, but a leaked token then works forever.
4. Select **Generate token**. Copy the **Client ID** and the **Client Secret** now and keep them in your password manager. The secret is shown only once.

Service tokens do not use a user seat.

## 2. Access app for `carvet-api.<domain>`

1. Go to **Zero Trust > Access controls > Applications** and select **Add an application**.
2. Keep the **Self-hosted and private** tab. The buttons under it (**Private destinations**, **Workers**, **Public DNS**, **Service auth**) only show example setups and choose nothing. **Service auth** shows the one this app follows: a machine with a service token, a Service Auth policy, then a public hostname. Select **Continue with Self-hosted and private**.

The page **Create new self-hosted application** opens on the **Application details** tab. Fill it in from top to bottom:

3. **Destinations.** The page starts with an empty **Private IPs** row. Do not fill it in. Select **Add public hostname** and enter subdomain `carvet-api`, domain `<domain>`, path empty. If the page lets you remove the empty Private IP row, remove it; a blank row can block **Create**. Use a public hostname, not a private one: the tunnel route (section 4 below) publishes it in your DNS, and private destinations only work for devices running the Cloudflare One Client, which the Worker cannot use.
4. **Allow access through browser-based RDP, SSH, or VNC sessions:** leave it **Off**.
5. **Access policies.** Select **Create new policy**. Policies are reusable objects, so the policy is created on its own and then attached to this app:

   | Field | Value |
   |---|---|
   | Policy name | `Worker service token` |
   | Action | **Service Auth** |
   | Include | Selector **Service Token**, value `carvet-worker` |

   Save the policy, come back to the app, and pick `Worker service token` in **Add current policies** if it is not attached yet. Do not attach an Allow or Bypass policy here. With Service Auth only, a request without the token never reaches the API.
6. **Authentication (Identity):** keep the defaults (**Accept all available identity providers** on, **Apply instant authentication** off, **Authenticate with Cloudflare One Client** off). A token-only app never shows a login page, so these settings do not matter here.
7. **Preview** should now show the policy and the destination `carvet-api.<domain>`. If it says "No policies added" or "No destinations assigned", go back to step 3 or 5.
8. **Details:** Name `Carvet API`. **Session Duration:** keep 24 hours.
9. Leave the **Additional settings** tab on its defaults and select **Create**.

## 3. Access app for `carvet-admin.<domain>`

1. **Add an application** again, keep **Self-hosted and private**, and select **Continue with Self-hosted and private**. (Its **Public DNS** example matches this app: logged-in people, an Allow policy, a public hostname.)
2. **Destinations:** **Add public hostname** with subdomain `carvet-admin`, domain `<domain>`, path empty. Leave or remove the empty Private IP row as in section 2.
3. **Allow access through browser-based RDP, SSH, or VNC sessions:** **Off**.
4. **Access policies:** **Create new policy**:

   | Field | Value |
   |---|---|
   | Policy name | `Team` |
   | Action | **Allow** |
   | Include | Selector **Emails**, one value per team member (or **Emails ending in** `@<school-domain>` if everyone uses a school address) |

   Attach it with **Add current policies** if needed. Do not attach `Worker service token` here: the admin pages are for people only.
5. **Authentication (Identity):** keep **Accept all available identity providers** on. With only the default One-time PIN login, Access emails a code to the address. Turning on **Apply instant authentication** skips the login-method choice when only one method exists, which is handy with One-time PIN only. Leave **Authenticate with Cloudflare One Client** off.
6. **Preview:** the `Team` policy and `carvet-admin.<domain>`.
7. **Details:** Name `Carvet admin`. **Session Duration:** 24 hours is a good default (how long a login lasts).
8. Leave **Additional settings** on its defaults and select **Create**.

Seats on the free plan:

- There are 50 user seats. A person takes a seat at their first login, and keeps it for every app and later login.
- To remove someone, delete their email from the `Team` policy first. Then remove the user in **Zero Trust > Team & Resources > Users**. Removing the seat alone does not block them: their next login takes a seat again.
- To free seats automatically, turn on seat expiration under **Zero Trust > Settings > Admin controls** (shortest: 1 month of inactivity).

## 4. Tunnel routes

1. Go to **Networking > Tunnels** and select your existing tunnel.
2. On the **Routes** tab, select **Add route**, then **Published application**.
3. First route:

   | Field | Value |
   |---|---|
   | Subdomain | `carvet-api` |
   | Domain | `<domain>` |
   | Path | empty |
   | Service URL | `http://<api-vm-ip>:8000` |

4. Expand **Additional application settings > HTTP** and leave **HTTP Host Header** empty. Empty means cloudflared forwards the original `Host`, which the API needs to tell the two hostnames apart. Do not turn on TLS options: the API speaks plain HTTP inside your network.
5. Select **Add route**. Repeat with subdomain `carvet-admin` and the same Service URL.

Cloudflare creates the DNS records (`CNAME` to the tunnel) for both hostnames. Use one-level subdomains as above: a multi-level one such as `api.carvet.<domain>` needs an extra certificate.

The API only serves `/internal/*` when the `Host` header equals `CARVET_ADMIN_HOST`. Through `carvet-api.<domain>` the same path answers 404.

If the API runs in Kubernetes instead of on the VM, the Service URL is the address cloudflared can reach: the cluster Service (`http://<service>.<namespace>.svc:<port>`) when cloudflared runs in the cluster, otherwise a NodePort or LoadBalancer address.

### Open the dashboard from the bare admin hostname

So that `https://carvet-admin.<domain>/` goes straight to the dashboard, add a redirect rule on the zone. The API itself has no page at `/`.

1. In the Cloudflare dashboard, select your domain, then go to **Rules > Overview** and select **Create rule > Redirect Rule** (older dashboards: **Rules > Redirect Rules > Create rule**).
2. **Rule name:** `Carvet admin root to dashboard`.
3. **If incoming requests match:** **Custom filter expression**, then either build it with the fields (**Hostname** equals `carvet-admin.<domain>` AND **URI Path** equals `/`) or select **Edit expression** and paste:

   ```
   (http.host eq "carvet-admin.<domain>" and http.request.uri.path eq "/")
   ```

4. **Then:** **Type** Static, **URL** `https://carvet-admin.<domain>/internal/dashboard`, **Status code** `302`, **Preserve query string** off.
5. Select **Deploy**.

Use `302`, not the default `301`: browsers cache a `301` with no expiry, so a later change to the rule would not reach people who already opened the page. The rule only matches the exact path `/` on the admin hostname, so `carvet-api.<domain>` and every other path are untouched. Access still asks for the email login: the redirect only changes where the browser goes next.

Check: `curl -s -o /dev/null -w "%{http_code} %{redirect_url}\n" https://carvet-admin.<domain>/` prints `302 https://carvet-admin.<domain>/internal/dashboard`.

## 5. Worker settings (frontend repo)

The Worker is the only client of `carvet-api.<domain>`. Its code lives in the frontend repo (spec section 15); these are the Cloudflare settings it needs.

Secrets, from the frontend repo folder (paste the values from step 1 when asked):

```bash
npx wrangler secret put ACCESS_CLIENT_ID
npx wrangler secret put ACCESS_CLIENT_SECRET
```

In `wrangler.jsonc`:

```jsonc
{
  "main": "worker/index.ts",
  "assets": { "directory": "./dist", "binding": "ASSETS", "run_worker_first": ["/api/*"] },
  "routes": [{ "pattern": "carvet.<domain>", "custom_domain": true }],
  "vars": { "API_ORIGIN": "https://carvet-api.<domain>" },
  "ratelimits": [
    { "name": "SEARCH_LIMITER",  "namespace_id": "<unique-number-1>", "simple": { "limit": 60, "period": 60 } },
    { "name": "PREDICT_LIMITER", "namespace_id": "<unique-number-2>", "simple": { "limit": 30, "period": 60 } }
  ],
  "observability": { "enabled": true }
}
```

- `run_worker_first: ["/api/*"]` sends only API calls through the Worker script; pages and assets are served directly (free and unlimited).
- `API_ORIGIN` is a plain var, not a secret.
- The rate limits are per client IP (`CF-Connecting-IP`): about 60 per minute for search and vehicles, 30 per minute for predict. `namespace_id` is any number of your choice, unique in your account.
- `observability` shows `/api/*` requests, errors and latency under **Workers & Pages > your Worker > Observability**.

Deploy the Worker with `npx wrangler deploy`.

## 6. Check it

From any machine:

```bash
# Without the token, Access stops the request (a redirect to the login page or 403), never API JSON:
curl -s -o /dev/null -w "%{http_code}\n" https://carvet-api.<domain>/health

# With the token, the API answers:
curl -s -H "CF-Access-Client-Id: <client-id>" -H "CF-Access-Client-Secret: <client-secret>" \
  https://carvet-api.<domain>/health
# expected: "status":"ok", "model_sha256_ok":true, "db":"ok"

# The admin pages are not reachable through carvet-api.<domain>, even with the token:
curl -s -o /dev/null -w "%{http_code}\n" -H "CF-Access-Client-Id: <client-id>" \
  -H "CF-Access-Client-Secret: <client-secret>" https://carvet-api.<domain>/internal/stats
# expected: 404
```

In a browser:

1. Open `https://carvet-admin.<domain>/internal/dashboard`. Access asks for your email, sends a code, and then shows the Carvet monitoring page.
2. Open `https://carvet.<domain>` and use the search and predict pages (once the frontend changes are deployed). Under the hood they call `/api/*` through the Worker.

Full smoke test through the tunnel with Bruno, from a machine where `bruno/.env` has `TUNNEL_BASE_URL`, `CF_ACCESS_CLIENT_ID` and `CF_ACCESS_CLIENT_SECRET` (see the README, "Manual API testing with Bruno"):

```bash
cd bruno
npx @usebruno/cli@4.4.0 run 1-health-meta 2-predict 3-search-vehicles 4-pick-and-predict -r --env tunnel
```

Expected: every request and test passes. `5-internal` is skipped because `carvet-admin.<domain>` needs an email login.

## Rotate the service token

Before the token expires, or right away if it may have leaked:

1. In **Service Tokens**, select `carvet-worker` and **Refresh** it (same Client ID, new expiry), or create a new token `carvet-worker-2`.
2. For a new token: add it to the `Worker service token` policy of `Carvet API` (keep the old one there for now), run both `wrangler secret put` commands with the new values, and deploy the Worker.
3. Check that `https://carvet.<domain>` still works, then remove the old token from the policy and delete it.

## Troubleshooting

| What you see | Likely cause | Fix |
|---|---|---|
| `502 Bad Gateway` on both hostnames | cloudflared cannot reach `http://<api-vm-ip>:8000` | From the cloudflared host, `curl http://<api-vm-ip>:8000/health`. Check the Service URL and that the container runs (`docker compose ps`) |
| Error 1033 | The tunnel is down | **Networking > Tunnels** shows the tunnel as Down: restart cloudflared |
| `curl` with the token still gets the login page or 403 | The token is not in the `Carvet API` policy, the action is not Service Auth, or the ID and secret are swapped or expired | Check the policy and the token's expiry; test with the `curl` above |
| The Worker's `/api/*` calls return HTML instead of JSON | Same as above: Access answered, not the API | Check the Worker secrets (`npx wrangler secret list`) and the policy |
| `carvet-admin.<domain>/internal/dashboard` answers 404 after login | `CARVET_ADMIN_HOST` is not exactly `carvet-admin.<domain>`, or the route sets an HTTP Host Header | Fix `.env` and run `docker compose up -d`; leave HTTP Host Header empty on both routes |
| A team member cannot log in | Their email is not in the `Team` policy, or all 50 seats are used | Add the email, or free seats in **Team & Resources > Users** |
