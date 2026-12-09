#!/bin/sh
# Runs from /docker-entrypoint.d/ before the nginx image renders the templates (20-envsubst-on-templates.sh).
# Writes the two lists that envsubst cannot loop over (docs/09-HA-READINESS.md):
#
#   BACKEND_SERVERS      where /api goes: "host:port host:port ..." (spaces or commas). Two-zone setup: the ALB
#                        internal listener's Zone A and Zone B addresses. Unset = API_UPSTREAM, one server -
#                        today's behaviour.
#   TRUSTED_PROXY_CIDRS  addresses / CIDRs whose X-Forwarded-For is believed (the ALB's vSwitch ranges, a host
#                        nginx). Unset = TRUSTED_PROXY_CIDR + TRUSTED_HOST_IP - today's behaviour.
#   UPSTREAM_KEEPALIVE_TIMEOUT  idle keep-alive to the backends; must stay SHORTER than the ALB's idle timeout
#                        (75 s) or a POST can land on a connection the ALB just closed. Default 10s.
set -eu

servers=$(echo "${BACKEND_SERVERS:-${API_UPSTREAM:-api:8000}}" | tr ',' ' ')
proxies=$(echo "${TRUSTED_PROXY_CIDRS:-${TRUSTED_PROXY_CIDR:-127.0.0.1/32} ${TRUSTED_HOST_IP:-127.0.0.1}}" | tr ',' ' ')
keepalive_timeout="${UPSTREAM_KEEPALIVE_TIMEOUT:-10s}"

valid() { echo "$1" | grep -Eq '^[A-Za-z0-9._:/-]+$'; }
fail() { echo "12-aastar-upstream.sh: $*" >&2; exit 1; }

valid "$keepalive_timeout" || fail "bad UPSTREAM_KEEPALIVE_TIMEOUT: $keepalive_timeout"

{
  echo "# Generated at container start by 12-aastar-upstream.sh - do not edit."
  echo "upstream aastar_api {"
  for s in $servers; do
    valid "$s" || fail "bad BACKEND_SERVERS entry: $s"
    # Two failures within 10 s take a server out for 10 s (guideline v4: one blip must not eject a zone);
    # nginx ignores this when the group has one server.
    echo "    server $s max_fails=2 fail_timeout=10s;"
  done
  echo "    keepalive 16;"
  echo "    keepalive_timeout $keepalive_timeout;"
  echo "}"
} > /etc/nginx/conf.d/00-aastar-upstream.conf

{
  echo "# Generated at container start by 12-aastar-upstream.sh - do not edit."
  for p in $proxies; do
    valid "$p" || fail "bad TRUSTED_PROXY_CIDRS entry: $p"
    echo "set_real_ip_from $p;"
  done
  echo "real_ip_header X-Forwarded-For;"
  # Walk X-Forwarded-For from the right past every trusted hop (WAF -> ALB -> this nginx).
  echo "real_ip_recursive on;"
} > /etc/nginx/aastar-realip.inc

echo "12-aastar-upstream.sh: /api -> $servers; trusted proxies: $proxies"
