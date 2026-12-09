#!/usr/bin/env bash
# Two-zone preflight - READ-ONLY, changes nothing. Guide: docs/09-HA-READINESS.md.
#
#   AASTAR_PRICE_RUN_DIR=/opt/aastar-price-pilot bash .../deploy/ha/preflight.sh be    # test BE nodes
#   bash .../deploy/ha/preflight.sh be                                                  # production BE nodes
#   ... preflight.sh fe                                                                 # FE nodes
#
# Runs the production preflight (tools, ports, outbound paths) with this layout's ports, then the checks the
# two-zone guideline adds: the server starts empty (Zone B nodes are clones of Zone A), the app subnet is
# outside the VPC 172.16.0.0/12 and the office ranges, the routes to RDS / Redis / the office do not fall into
# a Docker bridge, the Hub resolves by DNS (no pinned address), Redis and the /api upstreams are reachable.
# Paste the whole output into the test write-up.
#
# Settings (environment, optional): RDS_HOST (default: the RDS that secrets.env names), REDIS_HOST (default:
# the host in ha.env), ROUTE_CHECKS (extra addresses whose route must not enter a Docker bridge).
set -u
ROLE="${1:-}"
case "$ROLE" in be|fe) ;; *) echo "usage: preflight.sh be|fe"; exit 2 ;; esac
RUN="${AASTAR_PRICE_RUN_DIR:-/opt/aastar-price-ha}"
HERE="$(cd "$(dirname "$0")" && pwd)"
envval() { grep -sE "^$2=" "$RUN/$1" | tail -1 | cut -d= -f2-; }
urlhost() { echo "$1" | sed -E 's#^[a-z+]+://([^@]*@)?([^:/?]+).*#\2#'; }
say() { printf '%-5s %s\n' "$1" "$2"; }
tcp() { timeout 6 bash -c "exec 3<>/dev/tcp/$1/$2" 2>/dev/null; }

if [ "$ROLE" = be ]; then
  PORTS="${PORTS:-$(envval .env AASTAR_PRICE_API_PORT)}"; PORTS="${PORTS:-4171}"
  RDS_HOST="${RDS_HOST:-$(urlhost "$(envval secrets.env DATABASE_URL)")}"
  REDIS_HOST="${REDIS_HOST:-$(urlhost "$(envval ha.env REDIS_URL)")}"
  case "$RDS_HOST" in *FILL_*|"") RDS_HOST= ;; esac
  case "$REDIS_HOST" in *FILL_*|"") REDIS_HOST= ;; esac
else
  PORTS="${PORTS:-$(envval .env AASTAR_PRICE_WEB_PORT)}"; PORTS="${PORTS:-3171}"
  RDS_HOST=; REDIS_HOST=
fi
PORTS="$PORTS" RDS_HOST="$RDS_HOST" bash "$HERE/../production/preflight.sh" "$ROLE"

echo "== two-zone checks ($ROLE), run dir $RUN"
# -- the server starts empty: nothing copied from Zone A may run here --
N=$(docker ps -q | wc -l)
say INFO "running containers: $N"; docker ps --format '        {{.Names}}  {{.Image}}  {{.Status}}' 2>/dev/null
C=$(crontab -l 2>/dev/null | grep -vE '^\s*(#|$)' | wc -l)
[ "$C" = 0 ] && say OK "no crontab lines for $(whoami)" || { say WARN "crontab of $(whoami) has $C line(s) - a clone of Zone A must not run its jobs:"; crontab -l | grep -vE '^\s*(#|$)' | sed 's/^/        /'; }
docker ps --format '{{.Names}}' | grep -E '^aastar-price-(api|worker|web)$' >/dev/null \
  && say WARN "single-server production containers (aastar-price-*) run here - expected on ECS-App / ECS-DB until the cutover, NEVER on a Zone B or test server"

# -- the app subnet: outside the VPC 172.16.0.0/12 and the office ranges --
SUB=$(envval .env AASTAR_PRICE_SUBNET)
if [ -z "$SUB" ] || [ "${SUB#FILL_}" != "$SUB" ]; then
  say WARN "AASTAR_PRICE_SUBNET not set in $RUN/.env yet - take a /24 from Infra's register (the production preflight above suggests one)"
else
  MSG=$(python3 - "$SUB" <<'PY'
import ipaddress, sys
net = ipaddress.ip_network(sys.argv[1], strict=False)
fence = ["172.16.0.0/12", "172.30.0.0/16", "10.1.1.0/24", "192.168.100.0/29", "172.16.0.0/16",
         "172.31.64.0/20", "10.10.10.0/24", "192.168.1.0/24", "172.23.0.0/16"]
hit = [f for f in fence if net.overlaps(ipaddress.ip_network(f))]
print(", ".join(hit))
raise SystemExit(1 if hit else 0)
PY
)
  [ $? = 0 ] && say OK "AASTAR_PRICE_SUBNET $SUB is outside 172.16.0.0/12 and the office ranges" \
    || say FAIL "AASTAR_PRICE_SUBNET $SUB overlaps $MSG (guideline v4: Docker networks outside the VPC and office ranges)"
fi

# -- routes: the paths this node needs must not fall into a Docker bridge (an app network shadowing them).
#    172.30.61.190 stands for an office laptop (guideline Phase 2, step 2); the NAS is checked above. --
for h in $RDS_HOST $REDIS_HOST 172.30.61.190 ${ROUTE_CHECKS:-}; do
  a=$(getent hosts "$h" | awk '{print $1}' | head -1); a="${a:-$h}"
  R=$(ip route get "$a" 2>/dev/null | head -1)
  case "$R" in
    *" dev br-"*|*" dev docker"*) say FAIL "route to $h ($a) goes into a Docker bridge: $R" ;;
    "") say WARN "no route to $h ($a)" ;;
    *) say OK "route to $h ($a): $R" ;;
  esac
done

# -- the Hub by its DNS name (no extra_hosts in this layout) --
H=$(getent hosts dwshub.kpndomain.com | awk '{print $1}' | head -1)
[ -n "$H" ] && say OK "dwshub.kpndomain.com resolves to $H" || say FAIL "dwshub.kpndomain.com does not resolve - internal DNS needed; SSO stays off until it does (test stack: SSO off anyway)"

if [ "$ROLE" = be ]; then
  if [ -n "$RDS_HOST" ]; then
    tcp "$RDS_HOST" 5432 && say OK "database $RDS_HOST:5432 reachable" || say FAIL "database $RDS_HOST:5432 NOT reachable (RDS whitelist: this BE node)"
  else
    say WARN "no database host yet (secrets.env DATABASE_URL, or RDS_HOST=...)"
  fi
  if [ -n "$REDIS_HOST" ]; then
    tcp "$REDIS_HOST" 6379 && say OK "Redis $REDIS_HOST:6379 reachable" \
      || say FAIL "Redis $REDIS_HOST:6379 NOT reachable (ApsaraDB Redis whitelist: every BE node)"
  else
    say WARN "no Redis host yet (ha.env REDIS_URL, or REDIS_HOST=...)"
  fi
else
  for b in $(envval .env BACKEND_SERVERS | tr ',' ' '); do
    case "$b" in *FILL_*) say WARN "BACKEND_SERVERS still has $b"; continue ;; esac
    tcp "${b%:*}" "${b##*:}" && say OK "/api upstream $b reachable" || say FAIL "/api upstream $b NOT reachable (ALB internal listener / security group)"
  done
fi
echo "== done"
