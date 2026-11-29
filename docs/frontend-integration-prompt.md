# Prompt: connect carvet-frontend to the backend API

This file is a ready-to-use prompt for an AI coding agent (Claude Code or similar) working in the **`carvet-frontend`** repo. It describes every frontend change the backend needs (spec section 15, "Frontend") with the real API contract, so the agent does not have to read this repo.

## How to use it

1. Open a new session in the `carvet-frontend` repo, on a new branch (for example `feat/backend-api`).
2. Paste everything under [The prompt](#the-prompt) below.
3. Let the agent brainstorm and write its own spec and plan first (the repo uses the superpowers workflow in `docs/superpowers/`), review that plan, then let it implement.
4. Before merging, check the "Done when" list at the end of the prompt.

The response examples in the prompt were captured from the running API with the real model v1 (notebook commit `9d94ad6`). If the backend contract changes later, update this file in the backend repo first.

---

## The prompt

```text
You are working in the carvet-frontend repo (React Router 8, ssr: false, prerendered static
pages served by a Cloudflare Worker with static assets). Read AGENTS.md first and follow it,
except where this prompt says a rule changes. Brainstorm the design with me first, write the
spec and plan to docs/superpowers/, and only then implement. One branch, one PR.

GOAL
Replace the placeholder predict() and the static dropdown data with the real Carvet backend
API, add a search-based car picker, and add a small Worker script that proxies /api/* to the
backend through Cloudflare Access. Pages stay prerendered and static; only /api/* runs code.

WHAT ALREADY EXISTS IN THIS REPO
- app/lib/data.ts: all data access. predict(spec: VehicleSpec): Promise<Prediction | null> is a
  placeholder that only matches presets ("Phase 2: replace body with a call to the prediction
  API; keep the signature").
- app/lib/types.ts: VehicleRecord { year, make, model, cls, engine, cyl, trans, fuel, city, hwy,
  comb, co2 }, VehicleSpec = year | make | cls | engine | cyl | trans | fuel,
  Prediction { co2, comb, city, hwy, label, source }.
- app/routes/predict.tsx with app/components/predict/{VehicleForm, ResultsPanel, RunningCost}.
- app/data/stats.json (generated, do not hand-edit) feeds Explore and today's Predict dropdowns.
- wrangler.jsonc serves ./build/client only (no main, no bindings).
- AGENTS.md says the app is "static-only: no server code, no bindings". That rule changes:
  a Worker script now handles /api/* only. Update AGENTS.md and docs/cloudflare-deploy.md to say
  so, and keep everything else static (no route loaders/actions calling the API at build time).

THE BACKEND API (behind the Worker, the browser calls same-origin /api/<path>)
The Worker strips "/api" and forwards to API_ORIGIN (https://carvet-api.<domain>). There is no
CORS: the browser only ever talks to its own origin. Every error, from the API or the Worker,
uses one shape: {"detail": [{"loc": [...], "msg": "...", "type": "...", "ctx": {...}?}]}.

1) GET /api/meta  (load once per page view; values come from the trained model)
{"version": "1.0.2", "model_version": "v1", "trained_at": "2026-11-28",
 "fields": {
   "model_year":    {"type": "int",   "min": 1995, "max": 2026},
   "engine_size_l": {"type": "float", "min": 0.8,  "max": 8.4},
   "cylinders":     {"type": "int",   "min": 2,    "max": 16},
   "make":          {"type": "category", "values": [56 makes], "low_data": [10 makes]},
   "vehicle_class": {"type": "category", "values": [17 classes], "low_data": []},
   "transmission":  {"type": "category", "values": [30 codes], "low_data": [5 codes]},
   "fuel_type":     {"type": "category", "values": ["D","E","N","X","Z"], "low_data": ["N"],
                     "labels": {"D": "Diesel", "E": "E85", "N": "Natural gas",
                                "X": "Regular gasoline", "Z": "Premium gasoline"}}},
 "notes": [{"field": "fuel_type", "value": "E",
            "msg": "E85 predictions are less accurate (average error 0.57 vs 0.43 L/100 km for regular gasoline)."}],
 "accuracy": {"typical_rmse": 0.631, "new_vehicle_rmse": 0.888, "within_1_0": 0.907,
              "summary": "Typical error 0.63 L/100 km; about 0.89 for a vehicle unlike anything in the data."},
 "co2_factors": {"D": 26.95, "E": 16.01, "N": 18.89, "X": 23.02, "Z": 23.03}}

2) POST /api/predict  (JSON body, max 2 KB, snake_case, exact values only)
Request:  {"model_year": 2026, "make": "Toyota", "vehicle_class": "Sport utility vehicle: Small",
           "engine_size_l": 2.5, "cylinders": 4, "transmission": "AV", "fuel_type": "X",
           "vehicle_id": 27043}          <- vehicle_id optional, only after a search pick
200:      {"fuel_l_100km": 5.83, "co2_g_km": 134, "model_version": "v1", "warnings": []}
With E85: {"fuel_l_100km": 10.64, "co2_g_km": 170, "model_version": "v1",
           "warnings": [{"field": "fuel_type", "code": "note", "msg": "E85 predictions are less accurate (...)"}]}
Warning codes: "low_data" (few training vehicles with that value) and "note".
The model predicts combined fuel and CO2 only: there is no city or highway prediction.
422 (one entry per bad field, all at once):
{"detail": [
  {"loc": ["body","model_year"], "msg": "Model year must be between 1995 and 2026.",
   "type": "out_of_range", "ctx": {"min": 1995.0, "max": 2026.0, "value": 2027}},
  {"loc": ["body","make"], "msg": "Unknown make 'toyota'. Did you mean 'Toyota'?",
   "type": "unknown_category", "ctx": {"hint": "Toyota"}}]}
Other 422 types you may see: int_type (e.g. 2026.5 or a boolean for an int), float_type,
finite_number, missing, extra_forbidden (unknown field; loc ["body", <name>]), string_type.
Strings like "2026" for numbers are rejected. Nothing is auto-corrected: a hint is only a hint.

3) GET /api/search?q=<text>&year=<int>&make=<exact make>&limit=<1-10, default 10>
q is 2 to 50 characters after trimming, otherwise 422 type "query_length" with loc ["query","q"].
{"query": "toyta rav4",
 "results": [{"make": "Toyota", "model": "RAV4", "score": 95.2, "years": [1997, 1998, ..., 2023]},
             {"make": "Toyota", "model": "RAV4 AWD LE", "score": 85.5, "years": [2021, ..., 2024]}]}
Sorted best first; an empty list is a normal answer ("no car found").

4) GET /api/vehicles?make=<exact>&model=<exact>&year=<int>   (values from a search result)
{"results": [{"vehicle_id": 27043, "model_year": 2023, "make": "Toyota", "model": "RAV4",
              "vehicle_class": "Sport utility vehicle: Small", "engine_size_l": 2.5,
              "cylinders": 4, "transmission": "AS8", "fuel_type": "X",
              "official": {"fuel_l_100km": 7.9, "co2_g_km": 184}}]}
Unknown make or model: 404 {"detail": [{"loc": [], "msg": "Unknown make or model.", "type": "not_found"}]}.
Known name, no rows that year: 200 with an empty list.

5) GET /api/health  {"status": "ok", "version": "1.0.2", "model_version": "v1", "model_sha256_ok": true, ...}
Not needed by the UI; allow it through the Worker for smoke tests.

Other statuses: 413 type "too_large" (body over 2 KB), 429 type "rate_limited" (from the Worker),
404 type "not_found". 5xx never contains a stack trace; show a generic "try again" message.

PART A: THE WORKER (worker/index.ts)
- wrangler.jsonc: add "main": "worker/index.ts", assets { "directory": "./build/client",
  "binding": "ASSETS", "run_worker_first": ["/api/*"] } (keep the existing not_found_handling and
  html_handling), "vars": { "API_ORIGIN": "https://carvet-api.<domain>" }, "observability":
  { "enabled": true }, and two "ratelimits" bindings:
    SEARCH_LIMITER  simple { limit: 60, period: 60 }   for search and vehicles
    PREDICT_LIMITER simple { limit: 30, period: 60 }   for predict (meta and health share SEARCH_LIMITER)
  namespace_id values are any numbers unique in the Cloudflare account. Generate Env types with
  `wrangler types`.
- Secrets (never in git): ACCESS_CLIENT_ID and ACCESS_CLIENT_SECRET, set with
  `npx wrangler secret put ...` (or in the dashboard for Workers Builds). Send them as
  CF-Access-Client-Id / CF-Access-Client-Secret on every upstream request, only when both are set
  (local development has none).
- Allowlist, exact method + path, everything else answers 404 in the shared error shape (405 for
  a known path with the wrong method). Never forward /api/internal/*:
    GET /api/meta, GET /api/health, GET /api/search, GET /api/vehicles, POST /api/predict
- Strip "/api", keep the query string, forward to API_ORIGIN. Forward only what the API needs:
  method, body, Content-Type and Accept. Do not forward cookies or the client's other headers.
  Return the upstream status and JSON body unchanged.
- POST /api/predict: reject a body over 2048 bytes with 413 "too_large" before calling upstream
  (check Content-Length and the actual length read).
- Rate limit per client IP (CF-Connecting-IP) with the right binding; when over the limit answer
  429 {"detail": [{"loc": [], "msg": "Too many requests. Try again in a minute.", "type": "rate_limited"}]}
  with a Retry-After: 60 header.
- If upstream is unreachable or times out (use an AbortSignal, about 10 s), answer 502 with the
  shared shape and a plain message. Never leak upstream error text you did not get as JSON.
- Keep the Worker small, dependency-free and unit-tested: put the routing, allowlist, size and
  header logic in pure functions (worker/*.ts) with Vitest tests using Request/Response objects
  and a fake fetch.

PART B: THE APP
1. Types: replace Prediction with the API shape (fuelL100km, co2Gkm, modelVersion, warnings:
   {field, code, msg}[]) plus whatever the UI needs (label, official values when picked). Remove
   city and hwy from the predict result type and from ResultsPanel. The Compare page keeps its
   own dataset values (city/hwy from the CSV) unchanged.
2. app/lib/api.ts (or inside data.ts, AGENTS.md says all data access goes through data.ts: keep
   predict() exported from data.ts with its signature): a small typed client for meta, predict,
   search and vehicles. Map VehicleSpec (year, make, cls, engine, cyl, trans, fuel) to the
   snake_case body (model_year, make, vehicle_class, engine_size_l, cylinders, transmission,
   fuel_type) and back. Parse every error into {field?: keyof VehicleSpec, message, hint?}: map
   loc ["body", <api field>] to the form field, keep loc-less errors as a form-level message.
   Pure functions, unit-tested with a fake fetch.
3. Predict dropdowns and ranges come from GET /api/meta instead of stats.json: makes, classes,
   transmissions, fuel types (show labels, e.g. "Regular gasoline (X)"), and the min/max of year,
   engine size and cylinders. Load it after mount (not during prerender). While it loads or if
   it fails, keep the form usable with the current static lists and say the live check is
   unavailable. Mark low_data values in the dropdowns (for example "(few examples)").
4. Submit calls POST /api/predict. Show a field's error message under that field; when ctx.hint
   exists, show a "Use Toyota" button that fills the hint in (never change values silently).
   Show warnings[] under the result, and show meta.accuracy.summary once near the result as the
   "how accurate is this" note. 429: "Too many requests, try again in a minute." Network error or
   5xx: "The prediction service is not reachable right now."
5. Car picker (above the form): a search box calling /api/search after 2 characters, with a
   250 ms debounce, dropping stale responses (the repo already has app/lib/latest-guard.ts for
   this pattern). Pick a name -> choose a year from its "years" -> call /api/vehicles -> if more
   than one variant, let the user pick one (show transmission, engine, fuel) -> prefill the form
   and remember vehicle_id. Send vehicle_id with predict only while the 7 values still equal the
   picked variant; if the user edits the form, drop it. When a picked, unedited variant is
   predicted, show "Official rating vs predicted" (official.fuel_l_100km and official.co2_g_km
   from /api/vehicles next to the prediction). Empty search results: "No car found. Try another
   spelling or fill in the form below." Keyboard accessible (arrow keys, Enter, Escape), and the
   result list is announced to screen readers.
6. Running cost and CO2 band components keep working with the new numbers (fuel_l_100km is the
   combined L/100 km).
7. Keep the house rules: Tailwind theme tokens, en-CA number formatting, no window/document
   during render, no useMemo/useCallback for performance (React Compiler), no CDN scripts.

LOCAL DEVELOPMENT
- Run the backend locally (backend repo docs/local-mac.md or docs/local-windows.md):
  `CARVET_ADMIN_HOST=localhost uv run uvicorn app.main:app --reload` on http://localhost:8000.
- `npm run dev` (Vite): add a dev-only proxy in vite.config.ts that sends /api/* to
  http://localhost:8000 and strips /api, so the app calls the same paths as in production.
- `npm run preview` (wrangler dev): put API_ORIGIN=http://localhost:8000 in .dev.vars
  (git-ignored) so the real Worker runs locally without Access headers.
- Document both in README and docs/cloudflare-deploy.md.

DEPLOYMENT NOTES (docs/cloudflare-deploy.md)
- Backend side is already done: carvet-api.<domain> is behind a Cloudflare Access app with a
  Service Auth policy for the carvet-worker service token. Without the two secrets every API call
  returns Access's 403/login page instead of JSON; detect a non-JSON upstream reply and answer 502
  with a clear message rather than passing HTML through.
- Steps to add: set the two secrets, set API_ORIGIN, deploy, then open /predict and run a search
  and a prediction. Expected for the reference car (2026 Toyota, "Sport utility vehicle: Small",
  2.5 L, 4 cylinders, AV, X): 5.83 L/100 km and 134 g/km.
- The Worker counts against the free plan's 100k requests/day only for /api/* calls.

OUT OF SCOPE
- Changing the backend or its contract. If something in the contract blocks you, stop and ask.
- Explore and Compare data sources (they keep stats.json, cars.json and the R2 CSV).
- Any login for end users.

DONE WHEN
- npm run lint && npm run typecheck && npm test && npm run build && npm run check:build pass.
- Unit tests cover: the Worker allowlist (allowed, unknown path, wrong method, /api/internal/*),
  the 2 KB limit, the rate-limit 429 shape, the Access headers (sent only when set), the
  non-JSON-upstream 502; the API client's spec <-> snake_case mapping and error parsing (field
  error, hint, loc-less error, 429, network error); the picker's stale-response handling and the
  vehicle_id rule (dropped after an edit).
- With the local backend running: the reference car predicts 5.83 / 134; "toyta rav4" finds
  Toyota RAV4; picking a variant fills the form and shows official vs predicted; model year 2027
  shows the range error under the year field; make "toyota" shows "Use Toyota"; E85 shows the
  accuracy warning.
- Visual check of Predict against the mockup for everything that did not intentionally change;
  the changes (no city/highway, picker, warnings, official vs predicted) are listed in the PR.
- AGENTS.md, README and docs/cloudflare-deploy.md describe the Worker, the secrets and local dev.
```
