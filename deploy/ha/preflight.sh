#!/usr/bin/env bash
# Two-zone preflight - READ-ONLY, changes nothing. Guide: docs/09-HA-READINESS.md.
#
#   RDS_HOST=pgm-... REDIS_HOST=r-... bash .../deploy/ha/preflight.sh be     # on each BE node
#   bash .../deploy/ha/preflight.sh fe                                        # on each FE node
#
# Runs the production preflight (tools, ports, outbound paths, RDS) with this layout's ports, then the
# checks the two-zone guideline adds: the server starts empty (Zone B nodes were clones of Zone A), the
# app subnet is outside the VPC 172.16.0.0/12, the Hub resolves by DNS (no pinned address), Redis and the
# ALB internal listener are reachable. Paste the whole output into the pilot write-up.
set -u
ROLE="${1:-}"
case "$ROLE" in be|fe) ;; *) echo "usage: preflight.sh be|fe"; exit 2 ;; esac
RUN="${AASTAR_PRICE_RUN_DIR:-/opt/aastar-price-ha}"
HERE="$(cd "$(dirname "$0")" && pwd)"
envval() { grep -sE "^$1=" "$RUN/.env" | tail -1 | cut -d= -f2-; }
say() { printf '%-5s %s\n' "$1" "$2"; }
tcp() { timeout 6 bash -c "exec 3<>/dev/tcp/$1/$2" 2>/dev/null; }

if [ "$ROLE" = be ]; then
  PORTS="${PORTS:-$(envval AASTAR_PRICE_API_PORT),$(envval AASTAR_PRICE_API2_PORT)}"; PORTS="${PORTS#,}"; PORTS="${PORTS%,}"
  PORTS="${PORTS:-4170}"
else
  PORTS="${PORTS:-$(envval AASTAR_PRICE_WEB_PORT)}"; PORTS="${PORTS:-3170}"
fi
PORTS="$PORTS" bash "$HERE/../production/preflight.sh" "$ROLE"

echo "== two-zone checks ($ROLE), run dir $RUN"
# -- the server starts empty: nothing copied from Zone A may run here --
N=$(docker ps -q | wc -l)
say INFO "running containers: $N"; docker ps --format '        {{.Names}}  {{.Image}}  {{.Status}}' 2>/dev/null
C=$(crontab -l 2>/dev/null | grep -vE '^\s*(#|$)' | wc -l)
[ "$C" = 0 ] && say OK "no crontab lines for $(whoami)" || { say WARN "crontab of $(whoami) has $C line(s) - a clone of Zone A must not run its jobs:"; crontab -l | grep -vE '^\s*(#|$)' | sed 's/^/        /'; }
docker ps --format '{{.Names}}' | grep -E '^aastar-price-(api|worker|web)$' >/dev/null \
  && say WARN "single-server production containers (aastar-price-*) run here - expected on Zone A until cutover, NEVER on Zone B"

# -- the app subnet: outside the VPC 172.16.0.0/12 --
SUB=$(envval AASTAR_PRICE_SUBNET)
if [ -z "$SUB" ] || [ "${SUB#FILL_}" != "$SUB" ]; then
  say WARN "AASTAR_PRICE_SUBNET not set in $RUN/.env yet - take a /24 outside 172.16.0.0/12 from Infra's register"
else
  python3 - "$SUB" <<'PY' && say OK "AASTAR_PRICE_SUBNET $SUB is outside 172.16.0.0/12" || say FAIL "AASTAR_PRICE_SUBNET $SUB overlaps the VPC 172.16.0.0/12 (guideline v4: Docker networks outside it)"
import ipaddress, sys
raise SystemExit(1 if ipaddress.ip_network(sys.argv[1], strict=False).overlaps(ipaddress.ip_network("172.16.0.0/12")) else 0)
PY
fi

# -- the Hub by its DNS name (no extra_hosts in this layout) --
H=$(getent hosts dwshub.kpndomain.com | awk '{print $1}' | head -1)
[ -n "$H" ] && say OK "dwshub.kpndomain.com resolves to $H" || say FAIL "dwshub.kpndomain.com does not resolve - internal DNS needed (decision D3/D9); SSO stays off until it does"

if [ "$ROLE" = be ]; then
  if [ -n "${REDIS_HOST:-}" ]; then
    tcp "$REDIS_HOST" "${REDIS_PORT:-6379}" && say OK "Redis $REDIS_HOST:${REDIS_PORT:-6379} reachable" \
      || say FAIL "Redis $REDIS_HOST:${REDIS_PORT:-6379} NOT reachable (ApsaraDB Redis whitelist: both BE nodes)"
  else
    say WARN "REDIS_HOST not given - re-run as: REDIS_HOST=r-....redis.rds.aliyuncs.com bash preflight.sh be"
  fi
else
  for b in $(envval BACKEND_SERVERS | tr ',' ' '); do
    case "$b" in *FILL_*) say WARN "BACKEND_SERVERS still has $b"; continue ;; esac
    tcp "${b%:*}" "${b##*:}" && say OK "/api upstream $b reachable" || say FAIL "/api upstream $b NOT reachable (ALB internal listener / security group)"
  done
fi
echo "== done"
