# 09 — Two-zone readiness (HA, ALB, Redis, API Gateway)

AASTAR Price Dashboard against the **"HA, API GW, Redis & DRC — Application Team Guideline v4"** (updated Dec 2026:
test servers, Phases 1–11, tests T1–T11). It covers the guideline's "score the app, list every hostname, port,
job, file and outside system", the code and config work, and the AASTAR values for every runbook phase. **Every
change sits behind a setting whose default is today's behaviour**: the running production (docs/08) is untouched
until the Phase 10 switch.

> Scope: this repository is **AASTAR Price** (guideline row "AASTAR Price — Config only"). The row "AASTAR Logs —
> Blocked, 10 services on SQLite" is a different application (AASTAR Logistic) and does not apply here.

## Servers

| Node | Address | AASTAR container, port | Run dir |
|---|---|---|---|
| FE Zone A Test | 172.28.85.50 | web 3171 | `/opt/aastar-price-pilot` |
| BE Zone A Test | 172.28.85.51 | api + worker, 4171 | `/opt/aastar-price-pilot` |
| FE Zone B | 172.28.96.50 | web 3171 (test first, production after Phase 10 prep) | pilot, then `/opt/aastar-price-ha` |
| BE Zone B | 172.28.96.51 | api + worker, 4171 (test first, then production) | pilot, then `/opt/aastar-price-ha` |
| ECS-App (production FE, Zone A) | 172.28.80.50 | today web 3170; new web 3171 beside it | `/opt/aastar-price` → `/opt/aastar-price-ha` |
| ECS-DB (production BE, Zone A) | 172.28.80.51 | today api + worker 4170; new 4171 beside it | `/opt/aastar-price` → `/opt/aastar-price-ha` |
| ALB-Local | VIP 172.28.92.68 (A), 172.28.103.207 (B) | HTTP:80 hostname rule → FE group; internal listener (port from the register) → BE group | — |
| Test database | staging RDS `pgm-d9jx9o06qae8gf3h`, database + role `aastar_pilot` | | |
| Production database | `pgm-d9jn3khh0b3907w4`, database `aastar` (PG18 HA, one endpoint) | | |
| Redis | ApsaraDB for Redis `r-d9j39gx2fzd2e2nixs` (master A / replica B, one endpoint) | | |
| API Gateway | local `env-dc96oqum1hkq8ai37nhg-ap-southeast-5.vpc.alicloudapi.com`, public `env-dc96oqum1hkq8ai37nhg-ap-southeast-5.alicloudapi.com` | **not used by AASTAR** (docs/10) | |

> Naming: the request called 172.28.85.51 "BE Zone B for testing"; the guideline names it **BE Zone A Test** (its
> 172.28.85.x vSwitch is in Zone A). This kit follows the guideline. The test pair for T1 is BE Zone B
> 172.28.96.51 + BE Zone A Test 172.28.85.51, as the guideline's own T1 command uses.

Users → ALB (FE group) → FE nginx → ALB internal listener (both zone addresses, frontend-only port) → either BE.
The API Gateway carries external systems only; AASTAR has none.

---

## 1. Critique of the guideline for this app

The guideline rates AASTAR Price **"Config only — baseline; aastar-price-worker stays exactly one replica"
(effort S)**. Reading the code against R1–R10 shows the verdict is right in spirit (no SQLite, no local files,
sessions in PostgreSQL, every job behind an advisory lock) but **misses five real gaps**, two of which would have
caused an outage on the first day behind the ALB.

| # | Finding | Why it matters | What we did |
|---|---|---|---|
| C1 | **Client address behind the ALB (R1) cannot be set as a hop count.** The runbook's `TRUST_PROXY = 2` (Phase 5) and "the hops in front of the backend" (Phase 10) are an Express idiom. Gunicorn 23 takes single IPs only (`FORWARDED_ALLOW_IPS`, no CIDRs), the ALB connects from a *pool* of addresses, and the hop count differs between the test path (FE nginx → ALB) and production (host nginx → ALB → FE nginx → ALB). | Every request would look like it came from the ALB: **one shared sign-in limit (10/min) for the whole company**, and every audit IP would be the ALB. | `TRUSTED_PROXIES` (CIDRs; app-level proxy-header middleware walking X-Forwarded-For from the right, past trusted addresses only). FE nginx: `TRUSTED_PROXY_CIDRS` + `real_ip_recursive on`. Same result as a hop count on every path, and a client cannot forge an extra hop. |
| C2 | **In-process rate limiter (R4) not listed.** Sign-in 10/min/IP, 600/min/session, AI 20/h, manual pipeline 6/h lived in process memory. | Two nodes × 2 Gunicorn workers = every limit ×4. The only thing in this app that needs Redis. | Shared sliding window in Redis (`REDIS_URL`), per-process fallback when Redis is unset or down. |
| C3 | **"Worker stays one replica" is a single point of failure, and R5's grep passes this app falsely.** Each job run is locked, but the *cron that queues them* was not: two workers would each queue the 08:00 LSEG pull. | One replica loses the schedule whenever its node is down and keeps AASTAR waiting on decision D4. | Active/standby worker on **every** BE node via a PostgreSQL leader lock (42000); the standby takes over when the active one's session ends. |
| C4 | **R8 violations in the production kit.** `extra_hosts: dwshub.kpndomain.com:172.28.80.50`; BE bind and FE upstream defaulting to Zone A addresses; the preflight suggested Docker subnets inside 172.16.0.0/12. | Zone B would reach the Hub through Zone A; a 172.x Docker network hides routes to RDS / Synology / the office. | `deploy/ha/` without `extra_hosts`, addresses from `.env`; both preflights fence 172.16.0.0/12 **and the office ranges**. |
| C5 | **Keep-alive ALB → BE not covered.** The guideline fixes FE nginx ↔ ALB (10 s < 75 s), not ALB → BE: Gunicorn's default is 2 s. | The ALB reuses a connection the BE just closed → sporadic 502s. | `GUNICORN_CMD_ARGS=--keep-alive 90` (> ALB idle 75 s). |

Points from the **updated** runbook:

- **T6 "containers stay up, 0 restarts".** Our first worker exited on losing the leader lock so Docker would
  restart it — a restart, so T6 would fail. Now an idle leader whose session is killed stops its scheduler and
  goes back to standby **in the same process**, then re-takes the lock (test
  `test_killed_leader_session_steps_back_to_standby_without_restart`). Only a leader that loses the lock *while a
  job runs* still exits (that job's own lock went with the session); run T6 while no job runs.
- **"Migrations once" (Phase 5 / 9)** now holds even if both zones release at once: `alembic` takes advisory lock
  42003 before migrating.
- **T1 "App checks across zones"** — PM's `ha-check.js` equivalent: `python -m app.cli ha-check --node … --node …`
  checks each node's readiness and that a session made on one BE is accepted by the other and a sign-out on one is
  seen by the other (same `APP_SECRET_KEY`, sessions in PostgreSQL).
- **Readiness "ok, db ok and the network file store" (Phase 5).** AASTAR keeps every file in PostgreSQL
  (documents, SND sources, Atlas) — no Synology mount, Phase 3 does not apply. `/health/ready` answers
  `{"ok": true, "status": "ready", "db": "ok", "files": "postgres", "redis": "ok|down|off", "revision": …}`; Redis
  is reported, never required (R6).
- **`BACKEND_API_ONLY=true`** is now the setting's name (as in PM); it turns the OpenAPI / Swagger UI off.
  `API_DOCS_ENABLED` still overrides it.
- **One backend container per BE server.** The earlier `api2` ("pair") profile is gone; the test uses two servers.
- **nginx `max_fails=2 fail_timeout=10s`** (was 1): one blip does not eject a zone.
- **Test database on its own role.** The guideline's `<app>_pilot` role gives the test its own CONNECTION LIMIT
  40, so the test runs production pool sizes instead of squeezing into staging's `aastar_app` budget (our earlier
  recipe lowered the pools — no longer needed).
- **Phase 10 beside production.** The new containers run on 3171 / 4171 next to today's 3170 / 4170. One trap the
  runbook does not mention: a single-server worker from **before** the HA release has no leader lock, so beside the
  new workers on the same database every job would be scheduled twice. `deploy/ha/release.sh` refuses to start
  until the old worker runs the HA release (then it simply holds the lock and the new workers wait) or is stopped.
- **Smaller:** the per-app table still says "one replica" for the AASTAR worker (D4) — no longer true for this
  app. The runbook's examples are PM's ports (8082 / 13001 / 13000); AASTAR's are 3171 / 4171 / the register's
  internal port. Database TLS: `sslmode=require` encrypts but does not verify the certificate (libpq); move to
  `verify-full` once the ApsaraDB CA file is distributed. DR: images are still built per server (D5).

## 2. Scorecard R1–R10

| Rule | Before | Now (behind settings) | Evidence |
|---|---|---|---|
| R1 No TLS in app; trusted proxies only | Proxy trust: one IP ✗ for ALB | ✓ `TRUSTED_PROXIES` CIDRs (BE), `TRUSTED_PROXY_CIDRS` (FE) | `test_trusted_proxies_*`, `test_untrusted_peer_*` |
| R2 Same FE image both nodes, no FE state | `container_name` + Zone A binds ✗ | ✓ `deploy/ha/fe.compose.yml` | — |
| R3 BE = /api + health only; FE → both | `/api/docs` on sit; FE → one IP ✗ | ✓ `BACKEND_API_ONLY`; FE upstream = both ALB addresses, retry the other | `test_backend_api_only_*`, `test_alb_health_checks` |
| R4 No state in process memory / disk | rate limiter ✗ | ✓ Redis; settings cache 30 s TTL accepted | `test_rate_limit_is_shared_across_nodes` |
| R5 Every job once | cron enqueue per worker ✗ | ✓ leader lock 42000 + job locks; T6 step-down without restart | `test_only_one_worker_is_active`, `test_standby_takes_over_*`, `test_killed_leader_session_*` |
| R6 Redis from env, survives loss | (no Redis) | ✓ back-off 1→60 s, per-process fallback, not in readiness | `test_redis_loss_*`, `test_login_still_works_when_redis_is_down` |
| R7 DB by name, TLS, reconnect, migrations once | ✓ (`pool_pre_ping`); TLS unverified ~ | ✓ + migration lock 42003; recommend `verify-full` | `ha-check` |
| R8 No fixed IPs; Docker nets outside VPC / office | ✗ (C4) | ✓ | `deploy/ha/*`, both preflights |
| R9 Starts from image + env | ✓ | ✓; images per server (D5) | — |
| R10 Staging = prod images and env names | ✓ | ✓ `ha.env` only overrides existing keys | — |

## 3. Inventory (for the HA lead)

**Hostnames.** Production `aastar-pi.kpndomain.com` (internal). Carried by `APP_BASE_URL`, `APP_ALLOWED_ORIGINS`
(also lists `http://172.28.80.50:3170` — drop it at Phase 11: direct IP access is not allowed in v4),
`HUB_REDIRECT_URI=http://aastar-pi.kpndomain.com/api/auth/sso/callback`. Test: `aastar-price-pilot.kpndomain.com`
(testers' hosts file → ALB).

**Ports.** Test and new production: FE 3171, BE 4171 (today's production 3170 / 4170 until Phase 11). ALB internal
listener port and the Docker /24: Infra's register.

**Jobs** (worker, Asia/Jakarta): LSEG pipeline `0 8 * * mon-fri`; Google Sheet refresh `30 8 * * mon-fri` (and
after each pipeline run); CFTC `0 7 * * sat`; event calendar `45 7 * * mon-fri` (Claude key only); housekeeping
03:15; queue drain every 5 s. No host cron, **no e-mail** (no mail catcher needed).

**Files.** None on disk; no Synology. `GOOGLE_SERVICE_ACCOUNT_FILE` stays empty (the key is stored encrypted in the
database via Admin).

**Outbound** (per-zone SNAT, D7): LSEG `selectapi.datascope.lseg.com:443`, Anthropic `api.anthropic.com:443`, CFTC
`www.cftc.gov:443`, Google (`docs.google.com`, `sheets.googleapis.com`, `oauth2.googleapis.com`), DWS Hub
`dwshub.kpndomain.com` by DNS. Ask LSEG whether they allow-list our outgoing IP; if so add Zone B's SNAT address.

**Inbound / API Gateway.** Browsers only (through the FE); the SSO callback is a browser redirect. **No API Gateway
candidate route** — the full list with access class and caller is [docs/10-API-ROUTES.md](10-API-ROUTES.md)
(72 routes, generated by `python -m app.cli routes --out ../docs/10-API-ROUTES.md`). AASTAR is a `kpndomain.com`
app and must never be published on the public gateway.

**Redis.** Rate-limit windows only, keys `aastar-price:rl:*` (test: `aastar-price-pilot:`), each with a TTL. Sessions
stay in PostgreSQL on purpose: no re-login on Redis loss, nothing to copy in DR.

## 4. Settings

| Setting (where) | Default = today | Two-zone value |
|---|---|---|
| `REDIS_URL`, `REDIS_PASSWORD`, `REDIS_KEY_PREFIX`, `REDIS_TIMEOUT_SECONDS` (BE) | empty → per-process limits | `redis://r-d9j39gx2fzd2e2nixs.redis.ap-southeast-5.rds.aliyuncs.com:6379/0`; password in `secrets.env` |
| `TRUSTED_PROXIES` (BE) | empty | `172.28.80.0/20,172.28.96.0/20`, `FORWARDED_ALLOW_IPS=127.0.0.1` |
| `BACKEND_API_ONLY` (BE) | false (docs on for local/dev/sit) | `true` |
| `GUNICORN_CMD_ARGS` (BE) | — | `--keep-alive 90` |
| `WORKER_STANDBY_POLL_SECONDS` (worker) | 15 | 15 |
| `BACKEND_SERVERS` (FE) | `API_UPSTREAM` (one server) | `172.28.92.68:<internal port>,172.28.103.207:<internal port>` |
| `TRUSTED_PROXY_CIDRS` (FE) | `TRUSTED_PROXY_CIDR` + `TRUSTED_HOST_IP` | `172.28.80.0/20,172.28.96.0/20` |
| `UPSTREAM_KEEPALIVE_TIMEOUT` (FE) | 10s | 10s (< ALB idle 75 s) |

Always on (no change for one server): `/health/live`, `/health/ready` (BE), `/health` (FE); Gunicorn
`--graceful-timeout 25`; DB pool closed on shutdown; the leader lock (one worker takes it at once); the migration lock.

**Connection budget** (per role, CONNECTION LIMIT 40; per API container = `WEB_CONCURRENCY × (DB_POOL_SIZE + DB_MAX_OVERFLOW)`):

| Layout | API | Worker active (pool 6 + lock 1) | Standby (lock only) | Total |
|---|---|---|---|---|
| Today, one server (`aastar_app`) | 12 | 6 | — | 18 |
| Test, `aastar_pilot` (own limit 40) | 2 nodes × 12 = 24 | 7 | 1 | 32 |
| Production two zones (`aastar_app`) | 24 | 7 | 1 | 32 |
| Phase 10 overlap, old (HA release) + new on production | 12 + 24 = 36 | 7 (old) | 2 (new) | **45 > 40** |

The Phase 10 overlap does not fit: for those days set `WEB_CONCURRENCY=1` on the two new API containers
(12 + 12 + 7 + 1 + 1 = 33), or have Infra raise `aastar_app` to 60 (check `SHOW max_connections`), and go back
after Phase 11.

## 5. Deploy kit `deploy/ha/`

| File | What |
|---|---|
| `be.compose.yml`, `fe.compose.yml` | one API + one worker per BE; one web per FE; no `container_name` / `extra_hosts`; port, bind address, subnet from `.env` |
| `dc.sh` | compose with `--project-directory` = run dir (settings never in the checkout) |
| `release.sh be\|fe <ref> [--skip-migrate]` | stops on FILL_ / local changes / an old leader-less worker; builds (keeps `:ha-prev`), migrates once, replaces api then worker, prints `ha-check` |
| `preflight.sh be\|fe` | production preflight + empty server, subnet outside VPC and office ranges, routes (RDS, Redis, office) not into a Docker bridge, Hub by DNS, Redis / database / upstreams reachable |
| `pilot-db.sql` | role + database `aastar_pilot` on the staging RDS (own limit 40, CONNECT for itself only) |
| `copy-prod-db.sh` + `copy-db.env.example` | Phase 4: production → `aastar_pilot` (read-only dump, no dump kept, refuses a production target), then removes sessions, Hub sign-ins, tokens, stored keys, queued jobs; audit entry |
| `compose.env.example`, `ha.env.example`, `secrets.env.example` | `.env` (node table), two-zone + test settings, secrets (percent-encoding helper) |
| `host-vhost-aastar-pi-alb.conf` | Phase 10: the host vhost on ECS-App pointed at the ALB (both zones), reload, rollback |

Tools in the image: `python -m app.cli ha-check [--node URL --node URL]`, `python -m app.cli set-local-password
--email … --this-is-a-copy` (testers; refused while SSO is on), `python -m app.cli routes --out FILE`.

## 6. Runbook phases — AASTAR values

| Phase | AASTAR |
|---|---|
| 1 Infra prerequisites | SNAT for 172.28.85.x and 172.28.96.x; staging RDS whitelist for 172.28.85.51 + 172.28.96.51 (and production RDS for 172.28.85.51 during the copy only); Redis whitelist for every BE node; register: Docker /24, ports 3171 / 4171, internal listener port. Internal DNS for `dwshub.kpndomain.com` is only needed for production (test runs SSO off). |
| 2 Prepare every server | `preflight.sh` on all four: empty server (no cloned containers / cron / fstab), routes, subnet. |
| 3 Synology | **Not applicable** — no files on disk. |
| 4 Test database | `pilot-db.sql` as the staging privileged account, then `copy-prod-db.sh` on BE Zone A Test. Done when row counts match and sessions / tokens / jobs are empty (the script prints both). No e-mail queue or API clients exist. |
| 5 Backends | BE Zone B first, then BE Zone A Test: `.env`, `production.env`, `ha.env` with the TEST block uncommented, `secrets.env` (fresh `gen-keys`, **identical on both**), `release.sh be SIT` (second node `--skip-migrate`). No mail catcher. Done when both answer `/health/ready` with `"ok": true`. Then `set-local-password` for each tester. |
| 6 Frontends | `fe-build.env` (empty Hub SDK key), `.env` with `BACKEND_SERVERS` = both ALB addresses (before Phase 7: `172.28.85.51:4171,172.28.96.51:4171`), `release.sh fe SIT`. Done: `/health` 200 and `/api/health/ready` ok. |
| 7 ALB | below |
| 8 Tests T1–T11 | below |
| 9 Day to day | weight 0, wait 30 s, `release.sh`, check `/health/ready`, weight 100 — one server at a time, BE first. Rollback: `docker tag aastar-price-backend:ha-prev aastar-price-backend:ha && dc.sh be up -d --force-recreate`. |
| 10 Cutover | below |
| 11 Clean-up | below |

### Phase 7 — ALB

| Item | Setting |
|---|---|
| Server group `aastar-price-web` | FE 172.28.85.50:3171, 172.28.96.50:3171, weight 100; `HEAD /health`, 2 s / 2 s / 2 / 2, http_2xx; draining 30 s; no persistence |
| HTTP:80 rule | Domain `aastar-price-pilot.kpndomain.com` → `aastar-price-web` (default action untouched) |
| Server group `aastar-price-api` | BE 172.28.85.51:4171, 172.28.96.51:4171; `GET /health/ready`, same timings; draining 30 s |
| Internal listener `aastar-price-api-internal` | port from the register → `aastar-price-api`; request timeout 120 s; idle 75 s; X-Forwarded-For Add |
| `sg-alb-local` | Allow the internal port from 172.28.85.50/32 and 172.28.96.50/32, then Deny 0.0.0.0/0 (in the ALB-only group, never in KPN-EUP) |

### Phase 8 — tests

Request loop as in the guideline, against `http://aastar-price-pilot.kpndomain.com/api/health`.

| Test | AASTAR how | Pass |
|---|---|---|
| T1 Across zones | BE Zone B: `HA_CHECK_EMAIL=<tester> HA_CHECK_PASSWORD=… dc.sh be run --rm --no-deps -e HA_CHECK_EMAIL -e HA_CHECK_PASSWORD api python -m app.cli ha-check --node http://172.28.96.51:4171 --node http://172.28.85.51:4171` (export both from a `read -rs` prompt, never on the command line) | `== passed`, "active workers: 1", session accepted across nodes, sign-out seen across nodes |
| T2 One FE down | `docker stop aastar-price-pilot-web-1` on FE Zone B, 30 s, start | all 200 |
| T3 One BE down | `dc.sh be stop api` on one BE, 30 s, `dc.sh be start api` | all 200 |
| T4 Every BE down | stop api on both, start both | 502 while down; 200 ≈ 10 s after start |
| T5 Zone B outage | stop FE Zone B web and BE Zone B api + worker together | ≤ ≈ 8 s failures; the Zone A Test worker takes the schedule within 15 s (`ha-check`) |
| T6 DB connections dropped | DMS: `SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename = 'aastar_pilot';` (no job running) | containers up, 0 restarts (`docker ps` uptime), `/health/ready` ok, worker log "back to standby (no restart)" then "active scheduler", `ha-check` 1 active worker |
| T7 Files across zones | no files on disk: upload a document (Intel → Documents) through the app, download it several times (requests spread over both BEs) | every download works |
| T8 Jobs run once | Admin → Pipeline: run once manually; wait for a scheduled run; `ha-check` "scheduled pipeline runs queued twice: 0"; both workers' logs | each run appears once (no e-mail exists) |
| T9 Users stay signed in | signed in during T2–T5; change a chart setting / save an admin item | no sign-out, saves land |
| T10 Backends closed | laptop: `Test-NetConnection 172.28.96.51 -Port 4171` and `… 172.28.85.51 -Port 4171`; internal listener from a laptop | False / 000 |
| T11 Production untouched | before/after: `docker ps` on ECS-App / ECS-DB, production row counts, production audit log | no change (the copy only reads production) |

### Phase 10 — cutover with zero downtime

1. **Days before.** Release the HA code to the single-server production through the normal route (SIT → staging →
   main, docs/08) — its worker then holds leader lock 42000 too. Production RDS whitelist for 172.28.96.51; Redis
   whitelist for both production BEs; `sg-alb-local` Allow for 172.28.80.50 and 172.28.96.50.
2. **Zone B from test to production.** `dc.sh be down` / `dc.sh fe down` in `/opt/aastar-price-pilot` on the Zone B
   servers; preflight again (nothing cloned left).
3. **Build beside production** on ECS-DB + BE Zone B (`/opt/aastar-price-ha`, port 4171): `production.env` as
   today, `ha.env` without the TEST block, `secrets.env` with **production's** `DATABASE_URL`, `APP_SECRET_KEY`,
   `APP_ENCRYPTION_KEY` (users stay signed in), LSEG and Claude keys; SSO on, `HUB_REDIRECT_URI` on the real name.
   Mind the connection budget (§4). FEs on ECS-App + FE Zone B port 3171.
4. **ALB:** groups `aastar-price-prod-web` (172.28.80.50:3171, 172.28.96.50:3171) and `aastar-price-prod-api`
   (172.28.80.51:4171, 172.28.96.51:4171), internal listener, rule for `aastar-pi.kpndomain.com`.
5. **Testers** map `aastar-pi.kpndomain.com` to the ALB in their hosts file: SSO sign-in, a document upload, T2, T3,
   T6, T7, T9.
6. **The switch (≈ 5 min):** on ECS-App replace the vhost with `deploy/ha/host-vhost-aastar-pi-alb.conf`, then
   `nginx -t && systemctl reload nginx` (reload, never restart). Check: 40-request loop, SSO sign-in, upload and
   download, both BEs' logs for 15 min, `ha-check` on both BEs. **Rollback:** old vhost back + reload.
7. Done when the old path's access log (the old containers on 3170 / 4170) shows no traffic for 24 h.

### Phase 11 — clean-up

- After 24 h idle: `docker update --restart=no aastar-price-api aastar-price-worker aastar-price-web && docker stop …`;
  close 3170 / 4170 in the security group.
- After two weeks without rollback: remove the old containers, images and `/opt/aastar-price` compose files, the IP
  origin in `APP_ALLOWED_ORIGINS`; retire `deploy/production/*.compose.yml` in favour of `deploy/ha/`; remove the
  host vhost once DNS points at the WAF / ALB; restore `WEB_CONCURRENCY=2` if lowered for the overlap.
- Test leftovers: `DROP DATABASE aastar_pilot WITH (FORCE); DROP ROLE aastar_pilot;` on the staging RDS; remove
  `/opt/aastar-price-pilot` on the Zone A Test servers; the test hostname rule and test server groups on ALB-Local;
  testers' hosts lines; 172.28.85.51 from the RDS whitelists (and from production's after the copy); the
  `aastar-price-pilot:*` keys expire on their own.

## 7. Open items

| Item | Owner | Blocks |
|---|---|---|
| Register: Docker /24, ports 3171 / 4171, ALB internal listener port | Infra | Phases 5–7 |
| Redis password + whitelist (every BE node) | Infra | shared rate limits |
| Staging / production RDS whitelists for 172.28.85.51, 172.28.96.51 | Infra | Phase 4–5 |
| `aastar_app` limit for the Phase 10 overlap (or `WEB_CONCURRENCY=1`) | Infra / app owner | Phase 10 |
| Internal DNS for `dwshub.kpndomain.com` from Zone B (no `extra_hosts`) | Infra (D3/D9) | SSO on Zone B production |
| ApsaraDB CA file for `sslmode=verify-full` | Infra | R7 full |
| LSEG outgoing-IP allow-list (Zone B SNAT) | App owner + Infra (D7) | pipeline from Zone B |
| Container Registry for DR images | Infra (D5) | R9 in DR |
| Per-app table: AASTAR worker no longer "one replica" | HA lead | — |
