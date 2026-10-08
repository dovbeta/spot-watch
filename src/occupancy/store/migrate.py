"""Версійні SQL-міграції: store/migrations/NNN_*.sql застосовуються по порядку, кожна — один раз.

Запускається автоматично при старті воркера/API (під advisory lock, тож кілька процесів
не застосують ту саму міграцію двічі). Нова зміна схеми = новий файл 002_*.sql; старі не редагувати.
"""
from __future__ import annotations

import logging
from pathlib import Path

log = logging.getLogger(__name__)
MIGRATIONS = Path(__file__).parent / "migrations"
_LOCK_ID = 727_101  # довільна константа для pg_advisory_lock


def migrate(conn) -> list[str]:
    applied_now = []
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (_LOCK_ID,))
        conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations ("
                     " version text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())")
        done = {r["version"] if isinstance(r, dict) else r[0]
                for r in conn.execute("SELECT version FROM schema_migrations").fetchall()}
        for f in sorted(MIGRATIONS.glob("*.sql")):
            if f.stem in done:
                continue
            log.info("applying migration %s", f.name)
            conn.execute(f.read_text(encoding="utf-8"))
            conn.execute("INSERT INTO schema_migrations(version) VALUES (%s)", (f.stem,))
            applied_now.append(f.stem)
    return applied_now
