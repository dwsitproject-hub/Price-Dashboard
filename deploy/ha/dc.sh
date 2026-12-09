#!/usr/bin/env bash
# Docker Compose for the two-zone layout. The compose files stay in the checkout; everything filled in on the
# server is read from the run dir (.env, production.env, ha.env, secrets.env). Guide: docs/09-HA-READINESS.md.
#
#   /opt/aastar-price-ha/src/deploy/ha/dc.sh be ps
#   /opt/aastar-price-ha/src/deploy/ha/dc.sh be logs -f worker
#   /opt/aastar-price-ha/src/deploy/ha/dc.sh be run --rm --no-deps api python -m app.cli ha-check
#   AASTAR_PRICE_RUN_DIR=/opt/aastar-price-pilot .../dc.sh be ps          # the test servers
set -euo pipefail
ROLE="${1:-}"
case "$ROLE" in be|fe) shift ;; *) echo "usage: dc.sh be|fe <docker compose command...>" >&2; exit 2 ;; esac
RUN="${AASTAR_PRICE_RUN_DIR:-/opt/aastar-price-ha}"
HERE="$(cd "$(dirname "$0")" && pwd)"
AASTAR_PRICE_RELEASE="${AASTAR_PRICE_RELEASE:-$(git -C "$HERE" describe --tags --always 2>/dev/null || echo ha)}"
export AASTAR_PRICE_RELEASE
exec docker compose --project-directory "$RUN" -f "$HERE/$ROLE.compose.yml" "$@"
