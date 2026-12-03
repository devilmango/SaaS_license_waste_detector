"""Tenant-scoped PostgreSQL event storage for production deployments.

The existing SQLite ledgers remain useful for single-organization installs.
This store provides an optional PostgreSQL backend with forced row-level
security for deployments that share one database across organizations.
"""

from __future__ import annotations

import json
import os
from typing import Any

from .engine import InputError


MIGRATIONS: tuple[tuple[int, str], ...] = (
    (1, """
        CREATE TABLE IF NOT EXISTS saas_sentry_tenants (
            tenant_id TEXT PRIMARY KEY,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now()
        );
        CREATE TABLE IF NOT EXISTS saas_sentry_tenant_events (
            tenant_id TEXT NOT NULL REFERENCES saas_sentry_tenants(tenant_id),
            event_id BIGINT GENERATED ALWAYS AS IDENTITY,
            event_type TEXT NOT NULL,
            subject_id TEXT NOT NULL,
            payload JSONB NOT NULL,
            recorded_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, event_id)
        );
        CREATE INDEX IF NOT EXISTS saas_sentry_tenant_events_lookup
            ON saas_sentry_tenant_events (tenant_id, event_type, subject_id, event_id);
        ALTER TABLE saas_sentry_tenant_events ENABLE ROW LEVEL SECURITY;
        ALTER TABLE saas_sentry_tenant_events FORCE ROW LEVEL SECURITY;
        DROP POLICY IF EXISTS tenant_isolation ON saas_sentry_tenant_events;
        CREATE POLICY tenant_isolation ON saas_sentry_tenant_events
            USING (tenant_id = current_setting('saas_sentry.tenant_id', true))
            WITH CHECK (tenant_id = current_setting('saas_sentry.tenant_id', true));
    """),
)


def _connect(database_url: str | None = None):
    dsn = (database_url or os.environ.get("SAAS_SENTRY_DATABASE_URL", "")).strip()
    if not dsn:
        raise InputError("set SAAS_SENTRY_DATABASE_URL or pass --database-url")
    try:
        import psycopg
    except ImportError as exc:
        raise InputError("PostgreSQL support requires the optional dependency: pip install 'saas-sentry[postgres]'") from exc
    try:
        return psycopg.connect(dsn, connect_timeout=10)
    except psycopg.Error as exc:
        raise InputError(f"Cannot connect to PostgreSQL: {exc.__class__.__name__}") from exc


def migrate_postgres(database_url: str | None = None) -> int:
    """Apply ordered forward-only PostgreSQL migrations under an advisory lock."""
    connection = _connect(database_url)
    try:
        with connection.transaction():
            connection.execute("SELECT pg_advisory_xact_lock(hashtext('saas_sentry_schema_migrations'))")
            connection.execute("""
                CREATE TABLE IF NOT EXISTS saas_sentry_schema_migrations (
                    version INTEGER PRIMARY KEY,
                    applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
                )
            """)
            current = connection.execute(
                "SELECT COALESCE(MAX(version), 0) FROM saas_sentry_schema_migrations"
            ).fetchone()[0]
            if current > len(MIGRATIONS):
                raise InputError(f"PostgreSQL schema version {current} is newer than this application")
            for version, sql in MIGRATIONS:
                if version <= current:
                    continue
                for statement in sql.split(";"):
                    if statement.strip():
                        connection.execute(statement)
                connection.execute(
                    "INSERT INTO saas_sentry_schema_migrations(version) VALUES (%s)", (version,),
                )
        return len(MIGRATIONS)
    except InputError:
        raise
    except Exception as exc:
        raise InputError(f"PostgreSQL migration failed: {exc.__class__.__name__}") from exc
    finally:
        connection.close()


def append_tenant_event(
    tenant_id: str, event_type: str, subject_id: str, payload: dict[str, Any], *,
    database_url: str | None = None,
) -> int:
    tenant_id, event_type, subject_id = tenant_id.strip(), event_type.strip(), subject_id.strip()
    if not tenant_id or not event_type or not subject_id:
        raise InputError("tenant ID, event type, and subject ID are required")
    if len(tenant_id) > 200 or len(event_type) > 100 or len(subject_id) > 500:
        raise InputError("tenant event keys exceed their supported length")
    if not isinstance(payload, dict):
        raise InputError("tenant event payload must be a JSON object")
    connection = _connect(database_url)
    try:
        with connection.transaction():
            connection.execute("SELECT set_config('saas_sentry.tenant_id', %s, true)", (tenant_id,))
            connection.execute("INSERT INTO saas_sentry_tenants(tenant_id) VALUES (%s) ON CONFLICT DO NOTHING",
                               (tenant_id,))
            row = connection.execute(
                "INSERT INTO saas_sentry_tenant_events(tenant_id,event_type,subject_id,payload) "
                "VALUES (%s,%s,%s,%s::jsonb) RETURNING event_id",
                (tenant_id, event_type, subject_id, json.dumps(payload, ensure_ascii=False)),
            ).fetchone()
            return int(row[0])
    except Exception as exc:
        if isinstance(exc, InputError):
            raise
        raise InputError(f"Cannot append tenant event: {exc.__class__.__name__}") from exc
    finally:
        connection.close()


def list_tenant_events(
    tenant_id: str, *, event_type: str = "", limit: int = 500,
    database_url: str | None = None,
) -> tuple[dict[str, Any], ...]:
    tenant_id = tenant_id.strip()
    if not tenant_id:
        raise InputError("tenant ID is required")
    if not 1 <= limit <= 5000:
        raise InputError("event limit must be between 1 and 5000")
    connection = _connect(database_url)
    try:
        with connection.transaction():
            connection.execute("SELECT set_config('saas_sentry.tenant_id', %s, true)", (tenant_id,))
            if event_type:
                rows = connection.execute(
                    "SELECT event_id,event_type,subject_id,payload,recorded_at FROM saas_sentry_tenant_events "
                    "WHERE tenant_id=%s AND event_type=%s ORDER BY event_id DESC LIMIT %s",
                    (tenant_id, event_type, limit),
                ).fetchall()
            else:
                rows = connection.execute(
                    "SELECT event_id,event_type,subject_id,payload,recorded_at FROM saas_sentry_tenant_events "
                    "WHERE tenant_id=%s ORDER BY event_id DESC LIMIT %s", (tenant_id, limit),
                ).fetchall()
            return tuple({"event_id": row[0], "event_type": row[1], "subject_id": row[2],
                          "payload": row[3], "recorded_at": row[4].isoformat()} for row in rows)
    except Exception as exc:
        raise InputError(f"Cannot list tenant events: {exc.__class__.__name__}") from exc
    finally:
        connection.close()
