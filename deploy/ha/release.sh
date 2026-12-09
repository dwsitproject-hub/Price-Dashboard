#!/usr/bin/env bash
# Rolling release for the two-zone layout, on ONE node. Guide: docs/09-HA-READINESS.md.
# Release Zone A's BE, then Zone B's BE, then the two FEs. Before each node: set its weight to 0 in the ALB
# server group, wait ~10 s, release, check, set it back to 100 - users see nothing.
#
#   .../deploy/ha/release.sh be <ref> [--skip-migrate]   # ref: SIT (pilot) or a release tag (production)
#   .../deploy/ha/release.sh fe <ref>
#   AASTAR_PRICE_RUN_DIR=/opt/aastar-price-pilot .../release.sh be SIT     # the test servers
#
# BE: builds the image (old one kept as :ha-prev), runs the migrations ONCE (skip them on the second zone with
# --skip-migrate; two at once are safe anyway - migrations take advisory lock 42003), then replaces the API
# container and the worker, the worker only after the API is healthy. While the worker restarts, the other
# node's standby worker takes over the schedule.
set -euo pipefail
ROLE="${1:-}"; REF="${2:-}"
case "$ROLE" in be|fe) ;; *) echo "usage: release.sh be|fe <git ref> [--skip-migrate]" >&2; exit 2 ;; esac
[ -n "$REF" ] && [ "${REF#--}" = "$REF" ] || { echo "usage: release.sh $ROLE <git ref, e.g. SIT or v1.2.0>" >&2; exit 2; }
shift 2
MIGRATE=1
for arg in "$@"; do
  case "$arg" in --skip-migrate) MIGRATE=0 ;; *) echo "unknown option: $arg" >&2; exit 2 ;; esac
done

RUN="${AASTAR_PRICE_RUN_DIR:-/opt/aastar-price-ha}"
SRC="${AASTAR_PRICE_SRC:-$RUN/src}"
stop() { echo "STOP - $*" >&2; exit 1; }
need_filled() {
  [ -f "$RUN/$1" ] || stop "$RUN/$1 is missing (copy it from $SRC/deploy/ha or deploy/production)"
  if grep -nE '^[^#]*FILL_' "$RUN/$1"; then stop "fill in the FILL_ values above in $RUN/$1"; fi
}
need_filled .env
if [ "$ROLE" = be ]; then
  need_filled production.env; need_filled ha.env; need_filled secrets.env
  [ "$(stat -c %a "$RUN/secrets.env")" = 600 ] || stop "chmod 600 $RUN/secrets.env"
  # Production two-zone stack beside the single-server one (Phase 10): a single-server worker from before the
  # HA release knows no leader lock and would schedule every job a second time on the same database. Once
  # production runs the HA release (SIT -> staging -> main first, as Phase 10 says) it takes the same lock and
  # the new workers simply wait as standby.
  if [ "$(grep -sE '^COMPOSE_PROJECT_NAME=' "$RUN/.env" | cut -d= -f2)" != aastar-price-pilot ]      && docker ps --format '{{.Names}}' | grep -qx aastar-price-worker      && ! docker exec aastar-price-worker python -c "import app.core.leader" >/dev/null 2>&1; then
    stop "aastar-price-worker runs a release without the leader lock: release the HA code to the single-server production first, or docker stop aastar-price-worker (guide, Phase 10)"
  fi
else
  need_filled fe-build.env
fi

# -- code: the ref, in a checkout without local edits --
[ -z "$(git -C "$SRC" status --porcelain --untracked-files=no)" ] || { git -C "$SRC" status -sb; stop "the code in $SRC has local changes"; }
git -C "$SRC" fetch --tags --force origin
if git -C "$SRC" rev-parse -q --verify "refs/tags/$REF" >/dev/null; then
  git -C "$SRC" -c advice.detachedHead=false checkout -q "$REF"
elif git -C "$SRC" rev-parse -q --verify "refs/remotes/origin/$REF" >/dev/null; then
  git -C "$SRC" checkout -q -B "$REF" "origin/$REF"
else
  stop "$REF is neither a tag nor a branch on origin"
fi
SHA=$(git -C "$SRC" rev-parse --short HEAD)
echo "Releasing $REF ($SHA: $(git -C "$SRC" log -1 --format=%s | cut -c1-70)) from $RUN"
export AASTAR_PRICE_RELEASE="$REF-$SHA"
DC="$SRC/deploy/ha/dc.sh $ROLE"

wait_healthy() {  # <service>: healthy (API, web) or running (worker), 90 s at most
  local svc="$1" cid status=starting
  cid=$($DC ps -q "$svc")
  [ -n "$cid" ] || stop "no container for $svc"
  for _ in $(seq 1 45); do
    status=$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' "$cid" 2>/dev/null || echo missing)
    case "$status" in healthy|running) break ;; esac
    sleep 2
  done
  echo "  $svc: $status"
  case "$status" in healthy|running) ;; *) docker logs --tail 40 "$cid" >&2; stop "$svc is $status - rollback: docker tag $IMAGE:ha-prev $IMAGE:ha && $DC up -d --force-recreate" ;; esac
}

if [ "$ROLE" = be ]; then
  IMAGE=aastar-price-backend
  docker image inspect "$IMAGE:ha" >/dev/null 2>&1 && docker tag "$IMAGE:ha" "$IMAGE:ha-prev"
  docker build -t "$IMAGE:ha" "$SRC/backend"
  if [ "$MIGRATE" = 1 ]; then
    echo "Applying the schema migrations and the reference data (once per release)..."
    $DC run --rm migrate
  fi
  for svc in api worker; do
    echo "Replacing $svc..."
    $DC up -d --no-deps --force-recreate "$svc"
    wait_healthy "$svc"
  done
  BIND=$(grep -E '^AASTAR_PRICE_BIND_IP=' "$RUN/.env" | cut -d= -f2)
  PORT=$(grep -sE '^AASTAR_PRICE_API_PORT=' "$RUN/.env" | cut -d= -f2); PORT="${PORT:-4171}"
  curl -fsS "http://$BIND:$PORT/health/ready" && echo
  echo "Checks inside the image:"
  $DC run --rm --no-deps api python -m app.cli ha-check || echo "ha-check reported failures - read them above"
else
  IMAGE=aastar-price-frontend
  BUILD_ARGS=()
  while IFS= read -r line || [ -n "$line" ]; do
    case "$line" in ''|'#'*) continue ;; esac
    BUILD_ARGS+=(--build-arg "$line")
  done < "$RUN/fe-build.env"
  docker image inspect "$IMAGE:ha" >/dev/null 2>&1 && docker tag "$IMAGE:ha" "$IMAGE:ha-prev"
  docker build "${BUILD_ARGS[@]}" --build-arg "VITE_GIT_SHA=$SHA" -t "$IMAGE:ha" "$SRC/frontend"
  echo "Replacing web..."
  $DC up -d --force-recreate web
  wait_healthy web
  BIND=$(grep -E '^AASTAR_PRICE_BIND_IP=' "$RUN/.env" | cut -d= -f2)
  PORT=$(grep -sE '^AASTAR_PRICE_WEB_PORT=' "$RUN/.env" | cut -d= -f2); PORT="${PORT:-3171}"
  curl -fsS "http://$BIND:$PORT/health"
  curl -sS "http://$BIND:$PORT/api/health/ready" && echo
fi
echo "Released $REF ($SHA) on $(hostname). Instant rollback: docker tag $IMAGE:ha-prev $IMAGE:ha && $DC up -d --force-recreate"
