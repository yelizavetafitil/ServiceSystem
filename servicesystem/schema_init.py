"""Сериализация DDL при старте нескольких gunicorn-воркеров (PostgreSQL)."""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

from sqlalchemy import text

from servicesystem.extensions import db

# Один числовой ключ на всю установку ServiceSystem.
STARTUP_SCHEMA_LOCK_ID = 9_345_820_17


def run_startup_schema_serialized(work: Callable[[Any | None], None]) -> None:
    """Выполнить work один раз; остальные воркеры ждут на advisory lock.

    ``work(conn)`` получает Connection для PostgreSQL (все DDL через него),
    или ``None`` для SQLite/прочих — тогда work использует db.session.
    """
    if db.engine.dialect.name != "postgresql":
        work(None)
        return

    with db.engine.connect() as conn:
        got = conn.execute(
            text("SELECT pg_try_advisory_lock(:id)"),
            {"id": STARTUP_SCHEMA_LOCK_ID},
        ).scalar()
        try:
            if got:
                work(conn)
            else:
                conn.execute(
                    text("SELECT pg_advisory_lock(:id)"),
                    {"id": STARTUP_SCHEMA_LOCK_ID},
                )
        finally:
            conn.execute(
                text("SELECT pg_advisory_unlock(:id)"),
                {"id": STARTUP_SCHEMA_LOCK_ID},
            )
            conn.commit()