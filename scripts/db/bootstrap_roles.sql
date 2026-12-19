-- One-time role split for a Voxa database (docs/ARCHITECTURE.md §16.3 step 4).
--
--   voxa_owner  owns the database and every table; runs migrations.
--   voxa_app    runtime role: DML only, no DDL. Table grants come from the
--               migrations (0010 onwards), so run this BEFORE them.
--
-- Run as a superuser, connected to the application database:
--
--   docker compose exec -T postgres sh -c \
--     'psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' \
--     < scripts/db/bootstrap_roles.sql
--
-- Safe to run again. It sets no passwords: until you set them with psql's
-- `\password voxa_owner` and `\password voxa_app`, neither role can log in over
-- a password-authenticated connection.

BEGIN;

DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'voxa_owner') THEN
    CREATE ROLE voxa_owner LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'voxa_app') THEN
    CREATE ROLE voxa_app LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE;
  END IF;
END $$;

-- pgvector is not a trusted extension, so voxa_owner cannot create it.
-- Migration 0013's CREATE EXTENSION IF NOT EXISTS is then a no-op.
CREATE EXTENSION IF NOT EXISTS vector;
-- For 0018. Its owner may create this one too; here for the same reason.
CREATE EXTENSION IF NOT EXISTS pg_trgm;

DO $$
DECLARE
  rel record;
BEGIN
  EXECUTE format('ALTER DATABASE %I OWNER TO voxa_owner', current_database());
  EXECUTE format('GRANT CONNECT ON DATABASE %I TO voxa_app', current_database());
  ALTER SCHEMA public OWNER TO voxa_owner;

  -- Tables, views and free-standing sequences, including alembic_version.
  -- Indexes and serial/identity sequences follow their table; objects that
  -- belong to an extension stay with it.
  FOR rel IN
    SELECT c.oid::regclass AS name, c.relkind
    FROM pg_class c
    WHERE c.relnamespace = 'public'::regnamespace
      AND c.relkind IN ('r', 'p', 'v', 'm', 'S')
      AND NOT EXISTS (
        SELECT 1 FROM pg_depend d
        WHERE d.classid = 'pg_class'::regclass AND d.objid = c.oid
          AND d.deptype IN ('e', 'a', 'i')
      )
  LOOP
    EXECUTE format(
      'ALTER %s %s OWNER TO voxa_owner',
      CASE rel.relkind WHEN 'S' THEN 'SEQUENCE' WHEN 'v' THEN 'VIEW'
                       WHEN 'm' THEN 'MATERIALIZED VIEW' ELSE 'TABLE' END,
      rel.name
    );
  END LOOP;
END $$;

-- Databases restored from before Postgres 15 let every role create objects.
REVOKE CREATE ON SCHEMA public FROM PUBLIC;

COMMIT;
