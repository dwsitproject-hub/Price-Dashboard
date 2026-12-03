# 09 — Two-zone readiness (HA, ALB, Redis, API Gateway)

AASTAR Price Dashboard against the **"HA, API GW, Redis & DRC — Application Team Guideline v4"** (1 Dec 2026).
This is step 1 of the guideline's "Your path to HA" (score the app, list every hostname, port, job, file and
outside system) plus the code and config work of step 2, done on `SIT`. **Every change sits behind a setting whose
default is today's behaviour**: the running production (docs/08) is untouched until cutover.

> Scope: this repository is **AASTAR Price** (guideline row "AASTAR Price — Config only"). The guideline's
> separate row "AASTAR Logs — Blocked, 10 services on SQLite" is a different application (AASTAR Logistic) and
> does not apply here.

Target layout (guideline v4, topology Dec 2026):

| Role | Zone A | Zone B |
|---|---|---|
| FE (nginx + SPA) | 172.28.80.50:3170 | 172.28.96.50:3170 |
| BE (API + worker) | 172.28.80.51:4170 | 172.28.96.51:4170 |
| ALB-Local VIP | 172.28.92.68 | 172.28.103.207 |
| Database | ApsaraDB PG18 HA (primary A / secondary B), one endpoint | |
| Redis | ApsaraDB for Redis (master A / replica B), one endpoint | |

Users → ALB (FE server group) → FE nginx → ALB internal listener (frontend-only port) → either BE. The API
Gateway carries external systems only; AASTAR has none (see Inventory).

---

## 1. Critique of the GAP analysis for this app

The guideline rates AASTAR Price **"Config only — baseline; aastar-price-worker stays exactly one replica"
(effort S)**. Reading the code against R1–R10 shows the verdict is right in spirit (no SQLite, no local files,
sessions already in PostgreSQL, every job already behind an advisory lock) but **misses five real gaps**, two
of which would have caused an outage on the first day behind the ALB.

| # | Finding | Why it matters | What we did |
|---|---|---|---|
| C1 | **Client address behind the ALB (R1) cannot be configured with Gunicorn.** Gunicorn 23 validates `FORWARDED_ALLOW_IPS` as single IPs and rejects CIDRs; the ALB connects to backends from a *pool* of addresses in its vSwitches. R1's "set trust-proxy to the hop count" is an Express idiom; hop counts also differ between the office path (CHR → ALB) and the public path (WAF → ALB). | Every request would look like it came from the ALB: **one shared sign-in rate-limit bucket (10/min) for the whole company** — at 08:00 people get "Too many attempts" — and every audit-log IP would be the ALB. | `TRUSTED_PROXIES` (CIDRs, app-level proxy-header middleware that walks X-Forwarded-For from the right). FE nginx: `TRUSTED_PROXY_CIDRS` list + `real_ip_recursive on`. |
| C2 | **In-process rate limiter (R4) not listed.** Sign-in 10/min/IP, 600/min/session, AI 20/h, manual pipeline 6/h live in each process's memory. | Two nodes × 2 Gunicorn workers = every limit ×4; the sign-in limit stops protecting anything. This is the only thing in this app that needs Redis. | Shared sliding window in Redis (`REDIS_URL`), per-process fallback when Redis is unset or down. |
| C3 | **"Worker stays one replica" is a single point of failure, and R5's grep would pass this app falsely.** Each job run is locked, but the *cron that queues them* is not: two workers would each queue the 08:00 LSEG pull (two full runs, double LSEG usage, two data-version publishes); the intel queue de-duplicates with a racy check-then-insert. | Keeping one replica avoids that but loses the schedule whenever Zone A's BE is down, and keeps AASTAR blocked on open decision D4. | Active/standby worker on **every** BE node via a PostgreSQL leader lock (key 42000). The standby takes over when the active one's DB session ends; failover tested. D4 no longer blocks this app. |
| C4 | **R8 violations in the current production kit.** `extra_hosts: dwshub.kpndomain.com:172.28.80.50` (the guideline forbids pinned Hub addresses); BE bind and FE upstream default to `172.28.80.51:4170`; and our preflight *suggested* Docker subnets in 172.17–172.27 — inside the VPC 172.16.0.0/12 that v4 now forbids. | Zone B nodes would reach the Hub through Zone A's FE; a 172.x Docker network can hide routes to RDS / Synology / office. | HA compose without `extra_hosts`, all addresses from `.env`; preflight suggests only 192.168.x /24s and warns about a network inside 172.16.0.0/12. |
| C5 | **Keep-alive towards the BE is not covered.** The guideline fixes FE nginx ↔ ALB (nginx 10 s < ALB 75 s) but not ALB ↔ BE: Gunicorn's default keep-alive is 2 s. | The ALB can reuse a connection the BE just closed → sporadic 502s, a non-idempotent POST is not retried. | HA env: `GUNICORN_CMD_ARGS=--keep-alive 90` (> ALB idle 75 s). FE nginx upstream keep-alive 10 s. |

Smaller points:

- **Health paths differ from the guideline.** BE served `/api/health`, `/api/health/ready`; FE `/healthz`.
  Added `/health/live`, `/health/ready` (BE, at the root, as the internal listener probes the BE port) and
  `/health` (FE), keeping the old paths.
- **Readiness and Redis.** The guideline says readiness checks "DB and file store". This app keeps every file in
  PostgreSQL (documents, SND sources, Atlas) — there is no file store to check — and Redis is deliberately *not*
  part of readiness (R6: an empty or failed-over Redis must not take nodes out). The body reports it.
- **Graceful stop.** "Fail /health/ready on SIGTERM" does not map onto Gunicorn: its master stops accepting
  connections immediately, so the ALB and the FE nginx see a refused connection and use the other node (nginx
  retries refused connections even for POST). The real answer is the guideline's own weight-0 procedure, plus
  `--graceful-timeout 25` (added) so in-flight requests finish before Docker's 30 s kill.
- **R3 / docs UI.** `/api/docs` was on whenever `APP_ENV=sit` — the pilot would expose it. `API_DOCS_ENABLED=false`
  in the HA env.
- **Connection budget in the pilot recipe.** The pilot DB sits on the *staging* RDS; PostgreSQL roles are
  cluster-wide, so the pilot shares `aastar_app`'s limit (40) with the staging app (18). The pilot env lowers the
  pools (see §4).
- **Database TLS.** Production uses `sslmode=require`: encrypted but the certificate is not verified (libpq,
  unlike node-pg). Recommended: `sslmode=verify-full&sslrootcert=/run/secrets/ApsaraDB-ca.pem` once the CA file
  is distributed — a settings change only.
- **Topology diagram is out of date.** It shows Zone B as 172.31.96.0/20 (nodes .50/.51); since 2 Dec it is
  **172.28.96.0/20** (FE 172.28.96.50, BE 172.28.96.51), as the guideline and Infra state. It also draws ALB and
  API Gateway arrows into the backends; v4 has ALB → FE only and API Gateway → BE for external systems only.
- **DR (R9, D5, D6).** The app starts from image + env, but images are built on each server; DR needs the
  Container Registry (D5). Redis loss in DR costs nothing (rate-limit windows only); sessions are in PostgreSQL
  and travel with DTS, so users are not even logged out.

## 2. Scorecard R1–R10

| Rule | Before | Now (on SIT, behind settings) | Evidence |
|---|---|---|---|
| R1 No TLS in app; trusted proxy hops only | TLS: none ✓. Proxy trust: one IP (FE host) ✗ for ALB | ✓ `TRUSTED_PROXIES` CIDRs (BE), `TRUSTED_PROXY_CIDRS` (FE) | `app/main.py`, `frontend/nginx/12-aastar-upstream.sh`, tests `test_trusted_proxies_*` |
| R2 Same FE image both nodes, no FE state | Static SPA ✓; `container_name` + Zone A IP binds ✗ | ✓ `deploy/ha/fe.compose.yml` | — |
| R3 BE = /api + health only; FE → both BEs | `/api` only, but `/api/docs` on sit; FE → one IP ✗ | ✓ `API_DOCS_ENABLED`; FE upstream `BACKEND_SERVERS` with retry on the other | `test_api_docs_switch`, `test_alb_health_checks` |
| R4 No session/cache/file in process memory or disk | Sessions, OIDC state, lockout, files in PG ✓; market cache keyed by shared `data_version` ✓; settings cache 30 s TTL ~; **rate limiter ✗** | ✓ rate limits in Redis. Settings cache: accepted — an admin change of session timeouts reaches the other node within 30 s | `test_rate_limit_is_shared_across_nodes` |
| R5 Every job once | Job runs locked ✓; **cron enqueue per worker ✗** | ✓ leader-elected scheduler, job locks kept | `test_only_one_worker_is_active`, `test_standby_takes_over_*` |
| R6 Redis from env, survives failover / empty | (no Redis) | ✓ `REDIS_URL`, back-off 1→60 s, per-process fallback, not in readiness | `test_redis_loss_falls_back_*`, `test_login_still_works_when_redis_is_down` |
| R7 DB by name, TLS, reconnect, migrations once | ✓ (`pool_pre_ping`, one-off `migrate`); TLS without verification ~ | ✓; recommend `verify-full` | `ha-check` reports TLS |
| R8 No fixed IPs; Docker nets outside VPC | `extra_hosts` Hub IP ✗; IP defaults ✗; subnet suggestion inside 172.16/12 ✗ | ✓ HA compose; preflight fixed | `deploy/ha/*`, `deploy/production/preflight.sh` |
| R9 Starts from image + env | ✓ (idempotent migrate + bootstrap, settings in `/opt/...`) | ✓; images still built per server (D5) | — |
| R10 Staging = prod images and env names | ✓ same keys | ✓ `ha.env` only overrides existing keys | — |

## 3. Inventory (for the HA lead)

**Hostnames.** Production `aastar-pi.kpndomain.com` (internal, kpndomain = office/VPN only). Settings that carry
it: `APP_BASE_URL`, `APP_ALLOWED_ORIGINS` (also lists the IP origin `http://172.28.80.50:3170` — drop it at
cutover: direct IP access is "not allowed" in v4), `HUB_REDIRECT_URI=http://aastar-pi.kpndomain.com/api/auth/sso/callback`
(registered in the Hub). Staging: 172.28.92.56:3170 / 172.28.92.57:4170. Pilot: a test hostname via a hosts line.

**Ports.** FE 3170, BE 4170 (pilot second API container 4171). ALB internal listener port: to be allocated by
Infra (register). Docker subnet: a /24 outside 172.16.0.0/12 from Infra's register.

**Jobs** (all in the worker, Asia/Jakarta): LSEG pipeline `0 8 * * mon-fri`; Google Sheet refresh `30 8 * * mon-fri`
(and after each pipeline run); CFTC `0 7 * * sat`; event calendar `45 7 * * mon-fri` (only with a Claude key);
housekeeping 03:15 daily; queue drains every 5 s (manual runs, documents, AI reports). No host cron, no e-mail.

**Files.** None on disk. Uploaded documents, SND sources and Atlas data are stored in PostgreSQL.
`GOOGLE_SERVICE_ACCOUNT_FILE` must stay empty in HA (the key is stored encrypted in the database via Admin).

**Outside systems — outbound** (per-zone SNAT, decision D7): LSEG DataScope `selectapi.datascope.lseg.com:443`,
Anthropic `api.anthropic.com:443`, CFTC `www.cftc.gov:443`, Google `docs.google.com`, `sheets.googleapis.com`,
`oauth2.googleapis.com` (443), DWS Hub `dwshub.kpndomain.com` (OIDC discovery, token, JWKS — by DNS, direct).
Action: confirm whether LSEG allow-lists our outgoing IP; if so, add Zone B's SNAT address.

**Outside systems — inbound.** Browsers only (through the FE). The SSO callback is a browser redirect.
**API Gateway candidate routes: none** — no external system calls this API. Nothing to configure (D11).

**Redis use.** Rate-limit windows only, keys `aastar-price:rl:*`, each with a TTL ≤ its window. Sessions stay
in PostgreSQL on purpose (no re-login on Redis loss, nothing to copy in DR).

## 4. What changed and how it is switched on

| Setting (where) | Default = today | HA value |
|---|---|---|
| `REDIS_URL`, `REDIS_PASSWORD`, `REDIS_KEY_PREFIX`, `REDIS_TIMEOUT_SECONDS` (BE) | empty → per-process limits | ApsaraDB Redis endpoint; password in `secrets.env` |
| `TRUSTED_PROXIES` (BE) | empty → only Gunicorn's `FORWARDED_ALLOW_IPS` | `172.28.80.0/20,172.28.96.0/20`, with `FORWARDED_ALLOW_IPS=127.0.0.1` |
| `API_DOCS_ENABLED` (BE) | on for local/dev/sit | `false` |
| `GUNICORN_CMD_ARGS` (BE) | — | `--keep-alive 90` |
| `WORKER_STANDBY_POLL_SECONDS` (worker) | 15 | 15 |
| `BACKEND_SERVERS` (FE) | `API_UPSTREAM` (one server) | ALB internal listener, Zone A and B addresses |
| `TRUSTED_PROXY_CIDRS` (FE) | `TRUSTED_PROXY_CIDR` + `TRUSTED_HOST_IP` | `172.28.80.0/20,172.28.96.0/20` |
| `UPSTREAM_KEEPALIVE_TIMEOUT` (FE) | 10s | 10s (< ALB idle 75 s) |

Always on (no behaviour change for one server): `/health/live`, `/health/ready` (BE), `/health` (FE); Gunicorn
`--graceful-timeout 25`; DB pool closed on shutdown; the worker leader lock (one worker acquires it at once).

New tools: `python -m app.cli ha-check` (runs inside the image: TLS, schema, exactly one active worker, no
scheduled run queued twice, Redis round trip, Hub by DNS, connection use) and
`python -m app.cli set-local-password --email … --this-is-a-copy` (pilot testers; refused while SSO is on).
Deploy kit: `deploy/ha/` — `be.compose.yml`, `fe.compose.yml`, `dc.sh`, `release.sh` (rolling, one container
at a time, migrations once), `preflight.sh` (production preflight + two-zone checks), `compose.env.example`,
`ha.env.example`.

**Connection budget** (`aastar_app` CONNECTION LIMIT 40; per API container = `WEB_CONCURRENCY × (DB_POOL_SIZE + DB_MAX_OVERFLOW)`):

| Layout | API | Worker active (pool 6 + lock 1) | Worker standby (lock only) | Total |
|---|---|---|---|---|
| Today, one server | 2 × 6 = 12 | 6 | — | 18 |
| Two zones, one API container per node | 2 nodes × 12 = 24 | 7 | 1 | **32** |
| Pilot on staging RDS (pools 2 + 1, api + api2) | 2 × 2 × 3 = 12 | 4 | — | 16 (+ staging 18 = 34) |

Do not run `api2` in production without lowering the pools or raising the role limit.

## 5. Zone B pilot (isolated) — AASTAR values

Follow the guideline's recipe; app-specific settings:

| Thing | Pilot setting |
|---|---|
| Servers | FE 172.28.96.50, BE 172.28.96.51 — **check they are empty first** (`deploy/ha/preflight.sh` lists containers and cron) |
| Run dir | `/opt/aastar-price-pilot` (`AASTAR_PRICE_RUN_DIR`), checkout in `/opt/aastar-price-pilot/src` on branch `SIT` |
| Database | `aastar_pilot` on the staging RDS, restored from a production dump; pools 2 + 1 |
| Keys | fresh `APP_SECRET_KEY` / `APP_ENCRYPTION_KEY` (`python -m app.cli gen-keys`) — never copy production secrets. Consequence: the copied encrypted LSEG token and Google key cannot be read, so those jobs fail visibly; that is intended |
| LSEG / Claude | empty; keep `APP_ENV=prod` so the pipeline refuses synthetic prices (a scheduled run fails once — the "ran once" signal) |
| SSO / Hub SDK | `SSO_ENABLED=false`, `AUTH_LOCAL_ENABLED=true`; testers via `set-local-password` |
| E-mail | none sent by this app |
| Redis | the staging Redis (or a pilot DB index) with `REDIS_KEY_PREFIX=aastar-price-pilot:` |
| Compose | `COMPOSE_PROJECT_NAME=aastar-price-pilot`, `COMPOSE_PROFILES=pair` (api 4170 + api2 4171) on the BE; FE `BACKEND_SERVERS=172.28.96.51:4170,172.28.96.51:4171` until the ALB internal listener exists |

Steps (BE node, then FE node):

1. `AASTAR_PRICE_RUN_DIR=/opt/aastar-price-pilot RDS_HOST=… REDIS_HOST=… bash src/deploy/ha/preflight.sh be` — no FAIL.
2. Fill `.env`, `production.env`, `ha.env` (with the pilot block), `secrets.env` (chmod 600), `fe-build.env` (FE; empty Hub SDK key).
3. Create `aastar_pilot`, restore the production dump into it (owner role), check for real restore errors.
4. `release.sh be SIT` → migrations once, api, api2, worker replaced one by one, `ha-check` printed.
5. `release.sh fe SIT`.
6. `dc.sh be run --rm --no-deps api python -m app.cli set-local-password --email <tester> --this-is-a-copy`.
7. Checks to keep for the write-up:
   - `ha-check` on the BE: no FAIL; "active workers: 1".
   - Failover: loop 80 requests through the FE (`/api/health/ready` and a signed-in `/api/market/...` call), stop
     `api` mid-loop → all succeed; start it, stop `api2` → all succeed.
   - Worker: stop the worker → `docker compose ... up -d worker` on a second run dir or node shows "standby",
     and `ha-check` still reports exactly one active worker.
   - DB drop: `SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname='aastar_pilot' AND usename='aastar_app'`
     → the next request works; the worker restarts and re-acquires the leader lock.
   - Redis: stop / block Redis → sign-in still works, readiness stays 200 with `"redis":"down"`.
8. Clean up: drop `aastar_pilot`, delete dumps, `dc.sh be down`, remove `/opt/aastar-price-pilot`.

## 6. ALB onboarding — AASTAR values

| Item | Setting |
|---|---|
| Server group `aastar-price-web` | FE 172.28.80.50:3170 and 172.28.96.50:3170; health check `HEAD /health` → 200; 2 s / 2 s / 2 / 2; draining 30 s; no stickiness |
| Listener rule (HTTP:80) | `aastar-pi.kpndomain.com` → `aastar-price-web` (test hostname first) |
| Internal listener | port from Infra's register → server group `aastar-price-api`: BE 172.28.80.51:4170 and 172.28.96.51:4170, health check `GET /health/ready`, same timings, draining 30 s, request timeout 120 s (long AI / pipeline calls), idle timeout 75 s |
| FE `.env` | `BACKEND_SERVERS=172.28.92.68:<port>,172.28.103.207:<port>` |
| Security groups | FE port from 172.28.80.0/20 and 172.28.96.0/20; BE 4170 only from the ALB; internal port: Allow per FE, Deny 0.0.0.0/0 in the ALB-only group |
| Redis / RDS whitelists | both BE nodes |

## 7. Cutover and removing the old path

Gate checks (guideline step 6): stop one FE and one BE — the app still works; `ha-check` on both BE nodes shows
one active worker; the next scheduled run appears once in Admin → Pipeline runs. Then remove: the host-nginx vhost
`deploy/production/nginx/host-vhost-aastar-pi.conf`, the single-server containers (`aastar-price-api`,
`aastar-price-worker`, `aastar-price-web`), the IP origin in `APP_ALLOWED_ORIGINS`, and the
`extra_hosts`/IP defaults in `deploy/production/*.compose.yml` (or retire that kit in favour of `deploy/ha/`).

## 8. Open items

| Item | Owner | Blocks |
|---|---|---|
| ALB internal listener port + Docker /24 for AASTAR in the register | Infra | FE `BACKEND_SERVERS`, pilot subnet |
| Internal DNS for `dwshub.kpndomain.com` reachable from Zone B (no `extra_hosts`) | Infra (D3/D9) | SSO on Zone B |
| ApsaraDB Redis endpoint, password, whitelist for both BE nodes | Infra | shared rate limits |
| ApsaraDB CA file for `sslmode=verify-full` | Infra | R7 full |
| LSEG outgoing-IP allow-list (Zone B SNAT) | App owner + Infra (D7) | pipeline from Zone B |
| Container Registry for DR images | Infra (D5) | R9 in DR |
| Update the topology diagram: Zone B 172.28.96.0/20; ALB → FE only | Infra | — |
