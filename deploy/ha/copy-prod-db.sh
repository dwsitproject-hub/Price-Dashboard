#!/usr/bin/env bash
# Fill the TEST database (aastar_pilot on the STAGING RDS) with a copy of PRODUCTION - guideline v4, Phase 4.
# Run on BE Zone A Test 172.28.85.51 (needs that server on BOTH RDS whitelists for the copy):
#
#   bash /opt/aastar-price-pilot/src/deploy/ha/copy-prod-db.sh              # target must be empty
#   bash .../copy-prod-db.sh --replace                                      # refresh: drop the old copy first
#
# Reads $RUN/copy-db.env (chmod 600, deleted right after; deploy/ha/copy-db.env.example):
#   SOURCE_URL  production, aastar_owner @ pgm-d9jn3khh0b3907w4 / aastar     (read only)
#   TARGET_URL  test,       aastar_pilot @ pgm-d9jx9o06qae8gf3h / aastar_pilot
#
# Safety: refuses unless the target signs in as aastar_pilot on database aastar_pilot, on a different server
# than the source; production is only read (pg_dump). The dump file is NOT kept (it is production data on a
# test server): it lives in a temporary volume removed at the end.
#
# After the restore it makes the copy harmless, in one transaction: sessions and pending Hub sign-ins
# (production cookies) removed; the LSEG token and stored keys removed (encrypted with production's key -
# the test stack has its own keys and no LSEG / Google access); queued jobs removed; one audit entry records
# the copy. Testers then get local passwords: python -m app.cli set-local-password --this-is-a-copy.
set -euo pipefail
RUN="${AASTAR_PRICE_RUN_DIR:-/opt/aastar-price-pilot}"
ENVF="${COPY_DB_ENV:-$RUN/copy-db.env}"
CLIENT="${PG_CLIENT_IMAGE:-postgres:18-alpine}"
PROD_HOST="pgm-d9jn3khh0b3907w4.pgsql.ap-southeast-5.rds.aliyuncs.com"
stop() { echo "STOP - $*" >&2; exit 1; }

REPLACE=0
case "${1:-}" in "") ;; --replace) REPLACE=1 ;; *) stop "usage: copy-prod-db.sh [--replace]" ;; esac
[ -f "$ENVF" ] || stop "$ENVF is missing (copy deploy/ha/copy-db.env.example, fill it with nano)"
[ "$(stat -c %a "$ENVF")" = 600 ] || stop "chmod 600 $ENVF"
grep -qE '^(SOURCE|TARGET)_URL=.*FILL_' "$ENVF" && stop "fill in the FILL_ values in $ENVF"
grep -E '^TARGET_URL=' "$ENVF" | grep -q "$PROD_HOST" && stop "TARGET_URL points at the PRODUCTION RDS - the test database lives on the staging RDS"

VOL="aastar-pilot-copy-$$"
docker volume create "$VOL" >/dev/null
trap 'docker volume rm -f "$VOL" >/dev/null 2>&1 || true' EXIT

docker run --rm -i --env-file "$ENVF" -e REPLACE="$REPLACE" -v "$VOL:/work" "$CLIENT" sh -eu <<'INNER'
TABLES="iam.users market.series market.price_daily market.series_points market.oi_cumulative ops.pipeline_runs intel.sheet_snapshots intel.cftc_positions intel.documents intel.ai_reports"
q() { psql "$1" -X -q -v ON_ERROR_STOP=1 -Atc "$2"; }
host() { echo "$1" | sed -E 's#^[a-z]+://[^@]*@([^:/?]+).*#\1#'; }

SV=$(q "$SOURCE_URL" 'show server_version') || { echo "STOP - cannot sign in to PRODUCTION (SOURCE_URL): password, whitelist"; exit 1; }
TV=$(q "$TARGET_URL" 'show server_version') || { echo "STOP - cannot sign in to the test database (TARGET_URL): pilot-db.sql run? whitelist?"; exit 1; }
echo "source (production): PostgreSQL $SV, schema $(q "$SOURCE_URL" 'select version_num from public.alembic_version')"
echo "target (test):       PostgreSQL $TV as $(q "$TARGET_URL" 'select current_user') on $(q "$TARGET_URL" 'select current_database()')"
[ "$(q "$TARGET_URL" 'select current_user')" = aastar_pilot ] || { echo "STOP - TARGET_URL must sign in as aastar_pilot"; exit 1; }
[ "$(q "$TARGET_URL" 'select current_database()')" = aastar_pilot ] || { echo "STOP - TARGET_URL must name the database aastar_pilot"; exit 1; }
[ "$(host "$SOURCE_URL")" != "$(host "$TARGET_URL")" ] || { echo "STOP - source and target are the SAME server ($(host "$TARGET_URL"))"; exit 1; }
case "$TV" in 18*|19*|2*) ;; *) echo "STOP - the test server is PostgreSQL $TV; the schema needs 18"; exit 1;; esac

n=$(q "$TARGET_URL" "select count(*) from pg_tables where schemaname not in ('pg_catalog','information_schema')")
if [ "$n" != 0 ]; then
  [ "$REPLACE" = 1 ] || { echo "STOP - the test database already has $n tables; refresh it with --replace"; exit 1; }
  echo "Dropping the previous copy ($n tables) - everything aastar_pilot owns in aastar_pilot..."
  q "$TARGET_URL" "DROP OWNED BY aastar_pilot"
  q "$TARGET_URL" "GRANT CREATE, USAGE ON SCHEMA public TO aastar_pilot"
fi

echo "Dumping production (read only)..."
pg_dump --format=custom --no-owner --no-privileges --file=/work/prod.dump "$SOURCE_URL"
echo "Restoring into aastar_pilot (owner aastar_pilot, no grants copied)..."
pg_restore --no-owner --no-privileges --exit-on-error --dbname="$TARGET_URL" /work/prod.dump \
  || { echo "STOP - pg_restore failed (above); run again with --replace"; exit 1; }
rm -f /work/prod.dump

bad=0
echo "Row counts (production / test; production may have written a few more since the dump):"
for t in $TABLES; do
  s=$(q "$SOURCE_URL" "select count(*) from $t" 2>/dev/null || echo "-")
  p=$(q "$TARGET_URL" "select count(*) from $t" 2>/dev/null || echo "-")
  if [ "$p" = "-" ] || { [ "$s" != "-" ] && [ "$p" -gt "$s" ]; }; then mark=FAIL; bad=1; elif [ "$s" = "$p" ]; then mark=OK; else mark=WARN; fi
  printf '  %-26s %12s %12s  %s\n' "$t" "$s" "$p" "$mark"
done
[ "$bad" = 0 ] || { echo "STOP - a table is missing or larger in the copy"; exit 1; }

echo "Making the copy harmless..."
psql "$TARGET_URL" -X -q -At -v ON_ERROR_STOP=1 <<'SQL'
\set QUIET on
BEGIN;
CREATE TEMP TABLE copy_report (item text, n bigint);
WITH d AS (DELETE FROM iam.sessions RETURNING 1) INSERT INTO copy_report SELECT 'production sessions removed', count(*) FROM d;
WITH d AS (DELETE FROM iam.oidc_login_states RETURNING 1) INSERT INTO copy_report SELECT 'pending Hub sign-ins removed', count(*) FROM d;
WITH d AS (DELETE FROM ops.integration_tokens RETURNING 1) INSERT INTO copy_report SELECT 'LSEG tokens removed', count(*) FROM d;
WITH d AS (DELETE FROM ops.integration_secrets RETURNING 1) INSERT INTO copy_report SELECT 'stored keys removed', count(*) FROM d;
WITH d AS (DELETE FROM ops.jobs WHERE status IN ('queued', 'running') RETURNING 1) INSERT INTO copy_report SELECT 'queued / running jobs removed', count(*) FROM d;
INSERT INTO ops.audit_logs (action, target_type, target_id, details)
  VALUES ('DATABASE_COPIED_FROM_PRODUCTION', 'database', 'aastar_pilot',
          jsonb_build_object('purpose', 'two-zone test (guideline v4)',
                             'report', (SELECT jsonb_object_agg(item, n) FROM copy_report)));
COMMIT;
SELECT format('  %-40s %s', item, n) FROM copy_report;
SQL
echo "schema version copied: $(q "$TARGET_URL" 'select version_num from public.alembic_version') (release.sh be migrates it)"
echo "Copy complete."
INNER
echo "Done. Now: rm $ENVF, then release.sh be on the test BE nodes, then set-local-password for each tester."
