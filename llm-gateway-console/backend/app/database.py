from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Iterator, Mapping, Sequence

import psycopg
from psycopg.rows import dict_row

from .config import get_settings

# SQLite's BEGIN IMMEDIATE serialised read-check-write sections behind the
# database write lock. PostgreSQL has no equivalent statement; a
# transaction-scoped advisory lock gives the same one-at-a-time guarantee
# and is released automatically when the transaction ends.
_WRITE_LOCK_KEY = 727271


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _normalise_value(value: Any) -> Any:
    # PostgreSQL AVG() returns numeric (Decimal); SQLite returned float.
    if isinstance(value, Decimal):
        return float(value)
    return value


def dict_from_row(row: Mapping[str, Any]) -> dict[str, Any]:
    return {key: _normalise_value(row[key]) for key in row.keys()}


def _normalise_params(params: Any) -> Any:
    # SQLite stored Python bools as 0/1 integers; the flag columns are still
    # integers here, so coerce bools the same way instead of letting psycopg
    # send a PostgreSQL boolean.
    def conv(value: Any) -> Any:
        return int(value) if isinstance(value, bool) else value

    if params is None:
        return None
    if isinstance(params, Mapping):
        return {key: conv(value) for key, value in params.items()}
    return tuple(conv(value) for value in params)


class _Connection:
    """Adapter giving a psycopg connection the surface the gateway code
    used from sqlite3: execute/executemany returning a cursor whose rows
    are mappings, plus commit/rollback/close."""

    def __init__(self, conn: psycopg.Connection) -> None:
        self._conn = conn

    def execute(self, query: str, params: Sequence[Any] = ()):
        if isinstance(query, str) and query.strip().upper() == "BEGIN IMMEDIATE":
            return self._conn.execute(
                "SELECT pg_advisory_xact_lock(%s)", (_WRITE_LOCK_KEY,)
            )
        return self._conn.execute(query, _normalise_params(params) or None)

    def executemany(self, query: str, seq_of_params: Sequence[Sequence[Any]]):
        cursor = self._conn.cursor()
        cursor.executemany(
            query, [_normalise_params(params) for params in seq_of_params]
        )
        return cursor

    def commit(self) -> None:
        self._conn.commit()

    def rollback(self) -> None:
        self._conn.rollback()

    def close(self) -> None:
        self._conn.close()


@contextmanager
def get_db() -> Iterator[_Connection]:
    settings = get_settings()
    if not settings.database_url:
        raise RuntimeError(
            "DATABASE_URL is not set; the gateway requires a PostgreSQL database"
        )
    conn = psycopg.connect(settings.database_url, row_factory=dict_row)
    try:
        yield _Connection(conn)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


_DDL = """
CREATE TABLE IF NOT EXISTS providers (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name TEXT NOT NULL,
    endpoint_url TEXT NOT NULL,
    api_key TEXT,
    is_active BIGINT NOT NULL DEFAULT 1,
    priority BIGINT NOT NULL DEFAULT 1,
    timeout_seconds BIGINT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS models (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    provider_id BIGINT,
    name TEXT NOT NULL,
    display_name TEXT,
    is_active BIGINT NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY(provider_id) REFERENCES providers(id) ON DELETE SET NULL
);
CREATE TABLE IF NOT EXISTS routing_rules (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name TEXT NOT NULL,
    model_pattern TEXT NOT NULL DEFAULT '*',
    provider_id BIGINT,
    priority BIGINT NOT NULL DEFAULT 1,
    is_active BIGINT NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY(provider_id) REFERENCES providers(id) ON DELETE SET NULL
);
CREATE TABLE IF NOT EXISTS request_logs (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    requested_model TEXT,
    provider_id BIGINT,
    provider_name TEXT,
    status TEXT NOT NULL,
    status_code BIGINT,
    error_message TEXT,
    duration_ms BIGINT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS api_keys (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name TEXT NOT NULL,
    key_prefix TEXT NOT NULL,
    key_hash TEXT NOT NULL UNIQUE,
    key_value TEXT,
    provider_id BIGINT,
    model_id BIGINT,
    is_active BIGINT NOT NULL DEFAULT 1,
    last_used_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY(provider_id) REFERENCES providers(id) ON DELETE SET NULL,
    FOREIGN KEY(model_id) REFERENCES models(id) ON DELETE SET NULL
);
CREATE TABLE IF NOT EXISTS api_key_providers (
    api_key_id BIGINT NOT NULL,
    provider_id BIGINT NOT NULL,
    PRIMARY KEY (api_key_id, provider_id),
    FOREIGN KEY(api_key_id) REFERENCES api_keys(id) ON DELETE CASCADE,
    FOREIGN KEY(provider_id) REFERENCES providers(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS api_key_models (
    api_key_id BIGINT NOT NULL,
    model_id BIGINT NOT NULL,
    PRIMARY KEY (api_key_id, model_id),
    FOREIGN KEY(api_key_id) REFERENCES api_keys(id) ON DELETE CASCADE,
    FOREIGN KEY(model_id) REFERENCES models(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS model_routing_profiles (
    model_id BIGINT PRIMARY KEY,
    capabilities_json TEXT NOT NULL DEFAULT '[]',
    context_tokens BIGINT,
    task_quality_json TEXT NOT NULL DEFAULT '{}',
    evidence_source TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    model_revision TEXT,
    FOREIGN KEY(model_id) REFERENCES models(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_request_logs_routing
    ON request_logs(provider_id, requested_model, created_at);
CREATE TABLE IF NOT EXISTS routing_evaluations (
    model_id BIGINT NOT NULL REFERENCES models(id) ON DELETE CASCADE,
    case_id TEXT NOT NULL,
    model_revision TEXT NOT NULL,
    rubric TEXT NOT NULL,
    encoder_revision TEXT NOT NULL,
    request_text TEXT NOT NULL,
    embedding_json TEXT NOT NULL,
    score DOUBLE PRECISION NOT NULL CHECK(score >= 0 AND score <= 1),
    source TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    latency_ms DOUBLE PRECISION CHECK(latency_ms > 0),
    evaluation_group TEXT,
    PRIMARY KEY(model_id, case_id)
);
CREATE TABLE IF NOT EXISTS routing_configuration (
    id BIGINT PRIMARY KEY CHECK(id = 1),
    settings_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS routing_preparation (
    id BIGINT PRIMARY KEY CHECK(id = 1),
    status TEXT NOT NULL,
    message TEXT NOT NULL,
    completed BIGINT NOT NULL DEFAULT 0,
    total BIGINT NOT NULL DEFAULT 0,
    owner TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS routing_runtime_identity (
    model_id BIGINT PRIMARY KEY REFERENCES models(id) ON DELETE CASCADE,
    model_digest TEXT NOT NULL,
    runtime_version TEXT NOT NULL,
    endpoint_url TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS routing_predictors (
    model_id BIGINT PRIMARY KEY REFERENCES models(id) ON DELETE CASCADE,
    model_revision TEXT NOT NULL,
    encoder_revision TEXT NOT NULL,
    rubric TEXT NOT NULL,
    snapshot_revision TEXT NOT NULL,
    artifact_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS routing_defaults (
    id BIGINT PRIMARY KEY CHECK(id=1),
    fallback_model_id BIGINT REFERENCES models(id) ON DELETE SET NULL
);
CREATE TABLE IF NOT EXISTS routing_decisions (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    selected_model_id BIGINT REFERENCES models(id) ON DELETE SET NULL,
    decision_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS routing_node_leases (
    id TEXT PRIMARY KEY,
    provider_id BIGINT NOT NULL REFERENCES providers(id) ON DELETE CASCADE,
    expires_at DOUBLE PRECISION NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_routing_node_leases
    ON routing_node_leases(provider_id, expires_at);
"""


def _columns(db: _Connection, table: str) -> set[str]:
    rows = db.execute(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema = 'public' AND table_name = %s",
        (table,),
    ).fetchall()
    return {row["column_name"] for row in rows}


def init_db() -> None:
    with get_db() as db:
        for statement in _DDL.split(";\n"):
            statement = statement.strip()
            if statement:
                db.execute(statement)
        if "key_value" not in _columns(db, "api_keys"):
            db.execute("ALTER TABLE api_keys ADD COLUMN key_value TEXT")
        if "model_revision" not in _columns(db, "model_routing_profiles"):
            db.execute(
                "ALTER TABLE model_routing_profiles ADD COLUMN model_revision TEXT"
            )
        evaluation_columns = _columns(db, "routing_evaluations")
        if "latency_ms" not in evaluation_columns:
            db.execute(
                "ALTER TABLE routing_evaluations "
                "ADD COLUMN latency_ms DOUBLE PRECISION CHECK(latency_ms > 0)"
            )
        if "evaluation_group" not in evaluation_columns:
            db.execute(
                "ALTER TABLE routing_evaluations ADD COLUMN evaluation_group TEXT"
            )


def fetch_all(query: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    with get_db() as db:
        rows = db.execute(query, params).fetchall()
        return [dict_from_row(row) for row in rows]


def fetch_one(query: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
    with get_db() as db:
        row = db.execute(query, params).fetchone()
        return dict_from_row(row) if row else None
