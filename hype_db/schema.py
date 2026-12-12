"""Connections and read-only schema checks for the Aiven sync role."""
from __future__ import annotations

import logging
import re
import time
from contextlib import contextmanager
from typing import Any

import psycopg2
from psycopg2.extras import DictCursor, execute_batch

from hype_db.common import postgres_connect_config, postgres_connect_kwargs, postgres_url

__all__ = ["connect", "verify_postgres_schema"]
LOG = logging.getLogger("hype_db")
_POSTGRES_SCHEMA_VERIFIED = False
_POSTGRES_ACTIVE_CLAIM_PREDICATE = (
    "(status = any (array['running'::text, 'mutation_failed'::text, "
    "'recovery_required'::text]))"
)
PLAYLIST_ORDER_PK = ("service", "job_name", "source_variant", "reference_period", "rank_order")
LEGACY_PLAYLIST_ORDER_PK = ("service", "job_name", "source_variant", "reference_period", "song_id")


class Database:
    def __init__(self, connection):
        self.connection = connection

    def execute(self, sql, params=None):
        cursor = self.connection.cursor(cursor_factory=DictCursor)
        cursor.execute(sql, params)
        return cursor

    def executemany(self, sql, rows):
        with self.connection.cursor() as cursor:
            execute_batch(cursor, sql, rows)

    def commit(self):
        self.connection.commit()

    def rollback(self):
        self.connection.rollback()


def verify_postgres_schema(raw_conn: Any) -> None:
    """Fail fast when application SQL and the deployed PostgreSQL schema differ."""
    global _POSTGRES_SCHEMA_VERIFIED
    if _POSTGRES_SCHEMA_VERIFIED:
        return
    with raw_conn.cursor() as cursor:
        cursor.execute(
            """
            SELECT c.condeferrable, array_agg(a.attname ORDER BY key_column.ordinality)
            FROM pg_constraint c
            JOIN pg_class t ON t.oid = c.conrelid
            JOIN pg_namespace n ON n.oid = t.relnamespace
            JOIN unnest(c.conkey) WITH ORDINALITY AS key_column(attnum, ordinality) ON TRUE
            JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = key_column.attnum
            WHERE n.nspname = 'public'
              AND t.relname = 'playlist_order'
              AND c.contype = 'p'
            GROUP BY c.oid, c.condeferrable
            """
        )
        row = cursor.fetchone()
        if not row or tuple(row[1] or ()) != PLAYLIST_ORDER_PK or bool(row[0]):
            actual = tuple(row[1] or ()) if row else ()
            raise RuntimeError(
                "PostgreSQL schema is not ready for rank-slot playlist_order writes: "
                f"expected non-deferrable PK {PLAYLIST_ORDER_PK}, found {actual}."
            )

        cursor.execute(
            """
            SELECT array_agg(a.attname ORDER BY key_column.ordinality)
            FROM pg_index i
            JOIN pg_class t ON t.oid = i.indrelid
            JOIN pg_namespace n ON n.oid = t.relnamespace
            JOIN unnest(i.indkey) WITH ORDINALITY AS key_column(attnum, ordinality) ON key_column.attnum > 0
            JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = key_column.attnum
            WHERE n.nspname = 'public'
              AND t.relname = 'playlist_order'
              AND i.indisunique
            GROUP BY i.indexrelid
            """
        )
        unique_keys = {tuple(item[0] or ()) for item in cursor.fetchall()}
        if LEGACY_PLAYLIST_ORDER_PK in unique_keys:
            raise RuntimeError(
                "PostgreSQL playlist_order still has the legacy song-id unique key; "
                "duplicate chart positions cannot be preserved."
            )

        cursor.execute(
            """
            SELECT column_name
            FROM information_schema.columns
            WHERE table_schema = 'public'
              AND table_name = 'match_runs'
              AND column_name IN ('reference_period', 'status', 'completed_at')
            """
        )
        readiness_columns = {item[0] for item in cursor.fetchall()}
        missing = {"reference_period", "status", "completed_at"} - readiness_columns
        if missing:
            raise RuntimeError(f"PostgreSQL match_runs is missing readiness columns: {sorted(missing)}")

        cursor.execute(
            """
            SELECT column_name
            FROM information_schema.columns
            WHERE table_schema = 'public'
              AND table_name = 'source_song_relations'
            """
        )
        relation_columns = {item[0] for item in cursor.fetchall()}
        expected_relation_columns = {
            "service",
            "source_song_id",
            "relation_type",
            "related_service",
            "related_song_id",
            "evidence_source",
            "first_seen_reference_period",
            "last_seen_reference_period",
            "updated_at",
        }
        missing = expected_relation_columns - relation_columns
        if missing:
            raise RuntimeError(f"PostgreSQL source_song_relations is missing columns: {sorted(missing)}")

        cursor.execute(
            """
            SELECT column_name
            FROM information_schema.columns
            WHERE table_schema = 'public'
              AND table_name = 'playlist_update_runs'
            """
        )
        update_columns = {item[0] for item in cursor.fetchall()}
        expected_update_columns = {
            "status",
            "completed_at",
            "error",
            "differences_json",
            "match_started_at",
            "evidence_version",
            "recovery_payload_json",
        }
        missing = expected_update_columns - update_columns
        if missing:
            raise RuntimeError(f"PostgreSQL playlist_update_runs is missing audit columns: {sorted(missing)}")
        cursor.execute(
            """
            SELECT column_name
            FROM information_schema.columns
            WHERE table_schema = 'public'
              AND table_name = 'playlist_update_items'
            """
        )
        item_columns = {item[0] for item in cursor.fetchall()}
        if "set_video_id" not in item_columns:
            raise RuntimeError("PostgreSQL playlist_update_items is missing set_video_id.")
        cursor.execute(
            """
            SELECT
                i.indisunique,
                i.indisvalid,
                i.indisready,
                i.indnkeyatts,
                i.indnatts,
                i.indexprs IS NULL,
                ARRAY(
                    SELECT a.attname
                    FROM unnest(i.indkey::smallint[]) WITH ORDINALITY
                         AS key_column(attnum, ordinality)
                    JOIN pg_attribute a
                      ON a.attrelid = i.indrelid
                     AND a.attnum = key_column.attnum
                    WHERE key_column.ordinality <= i.indnkeyatts
                    ORDER BY key_column.ordinality
                ),
                pg_get_expr(i.indpred, i.indrelid)
            FROM pg_index i
            JOIN pg_class index_table ON index_table.oid = i.indexrelid
            JOIN pg_class source_table ON source_table.oid = i.indrelid
            JOIN pg_namespace n ON n.oid = source_table.relnamespace
            WHERE n.nspname = 'public'
              AND source_table.relname = 'playlist_update_runs'
              AND index_table.relname = 'idx_playlist_update_one_active'
            """
        )
        active_index = cursor.fetchone()
        predicate = re.sub(r"\s+", " ", str(active_index[7] or "").lower()) if active_index else ""
        if (
            not active_index
            or not bool(active_index[0])
            or not bool(active_index[1])
            or not bool(active_index[2])
            or int(active_index[3] or 0) != 1
            or int(active_index[4] or 0) != 1
            or not bool(active_index[5])
            or tuple(active_index[6] or ()) != ("playlist_id",)
            or predicate != _POSTGRES_ACTIVE_CLAIM_PREDICATE
        ):
            raise RuntimeError(
                "PostgreSQL idx_playlist_update_one_active is missing or has the wrong predicate."
            )
        cursor.execute(
            "SELECT 1 FROM information_schema.columns "
            "WHERE table_schema='public' AND table_name='tracks' "
            "AND column_name='yt_metadata_verified_key'"
        )
        if cursor.fetchone() is None:
            raise RuntimeError("PostgreSQL tracks is missing yt_metadata_verified_key.")
    _POSTGRES_SCHEMA_VERIFIED = True


def _open_connection(read_only=False):
    url = postgres_url()
    raw = psycopg2.connect(url, **postgres_connect_kwargs(url))
    try:
        if read_only:
            raw.set_session(readonly=True)
        with raw.cursor() as cursor:
            cursor.execute("SET search_path TO public")
            cursor.execute("SET lock_timeout = '30s'")
            cursor.execute("SET statement_timeout = '180s'")
            cursor.execute("SET idle_in_transaction_session_timeout = '180s'")
        raw.commit()
        return raw
    except BaseException:
        raw.close()
        raise


def _verified_connection(read_only):
    config = postgres_connect_config()
    retries = int(config["retries"])
    for attempt in range(retries):
        raw = None
        try:
            raw = _open_connection(read_only)
            verify_postgres_schema(raw)
            raw.commit()
            return raw
        except BaseException as exc:
            if raw is not None:
                raw.close()
            if not isinstance(exc, psycopg2.OperationalError) or attempt + 1 == retries:
                raise
            delay = config["retry_delay"] * 2 ** attempt
            LOG.warning("PostgreSQL connection failed. Retrying in %.1fs... (%d/%d)", delay, attempt + 1, retries)
            time.sleep(delay)


@contextmanager
def connect(*, read_only: bool = False):
    raw = _verified_connection(read_only)
    try:
        yield Database(raw)
        raw.commit()
    except BaseException:
        raw.rollback()
        raise
    finally:
        raw.close()
