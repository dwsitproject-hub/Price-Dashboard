-- AASTAR Price - the TEST database for the two-zone runbook (guideline v4: <app>_pilot role + database on the
-- STAGING RDS pgm-d9jx9o06qae8gf3h, never on production). Run once, as the staging RDS privileged account:
--   psql "host=pgm-d9jx9o06qae8gf3h.pgsql.ap-southeast-5.rds.aliyuncs.com port=5432 dbname=postgres \
--         user=<privileged> sslmode=prefer" -v pilot_pw="$PILOT_PW" -f deploy/ha/pilot-db.sql
-- (export PILOT_PW from the vault first, `read -rs PILOT_PW`; never type it on the command line.)
--
-- One role does everything on this throwaway copy: it owns the restored objects (copy-prod-db.sh) and the
-- test containers sign in as it. Its own CONNECTION LIMIT 40, so the test stack runs the PRODUCTION pool
-- sizes without eating staging's aastar_app budget. Unlike production, the app role here owns ops.audit_logs
-- (it could rewrite it) - acceptable on a copy that is deleted after Phase 11, and the reason this role must
-- never be pointed at a real database.
--
-- Afterwards: copy-prod-db.sh fills it. To throw the test database away (after Phase 11):
--   DROP DATABASE aastar_pilot WITH (FORCE); DROP ROLE aastar_pilot;
\set ON_ERROR_STOP on

CREATE ROLE aastar_pilot LOGIN PASSWORD :'pilot_pw' CONNECTION LIMIT 40;
GRANT aastar_pilot TO CURRENT_USER;     -- PG16+: needed before CREATE DATABASE ... OWNER

CREATE DATABASE aastar_pilot OWNER aastar_pilot ENCODING 'UTF8' TEMPLATE template0;
\connect aastar_pilot
-- Only the pilot role may connect. The migrations also grant table rights to aastar_app / aastar_ro when those
-- roles exist - they do on the staging RDS - and without CONNECT those grants reach nothing.
REVOKE ALL ON DATABASE aastar_pilot FROM PUBLIC;
GRANT CONNECT, TEMPORARY ON DATABASE aastar_pilot TO aastar_pilot;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT CREATE, USAGE ON SCHEMA public TO aastar_pilot;   -- alembic_version lives in public
ALTER DATABASE aastar_pilot SET timezone TO 'UTC';
ALTER ROLE aastar_pilot SET statement_timeout = '120s';
