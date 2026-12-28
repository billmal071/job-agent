"""Database engine and session factory."""

from __future__ import annotations

import re

import os

from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from job_agent.config import Settings
from job_agent.db.models import Base

_engine = None
_session_factory: sessionmaker[Session] | None = None


def get_engine(settings: Settings | None = None):
    """Get or create the SQLAlchemy engine."""
    global _engine
    if _engine is None:
        if settings is None:
            from job_agent.config import load_settings

            settings = load_settings()
        _engine = create_engine(
            settings.db_path,
            echo=False,
            pool_pre_ping=True,
        )
    return _engine


def get_session_factory(settings: Settings | None = None) -> sessionmaker[Session]:
    """Get or create the session factory."""
    global _session_factory
    if _session_factory is None:
        engine = get_engine(settings)
        _session_factory = sessionmaker(bind=engine, expire_on_commit=False)
    return _session_factory


def get_session(settings: Settings | None = None) -> Session:
    """Create a new database session."""
    factory = get_session_factory(settings)
    return factory()


def init_db(settings: Settings | None = None) -> None:
    """Create all database tables and migrate missing columns."""
    engine = get_engine(settings)
    Base.metadata.create_all(engine)
    _migrate(engine)
    _backfill_dedupe_keys(engine)


_MIGRATIONS = [
    ("jobs", "bookmarked", "BOOLEAN DEFAULT 0"),
    ("jobs", "duplicate_of_id", "INTEGER REFERENCES jobs(id)"),
    ("jobs", "match_attempts", "INTEGER DEFAULT 0"),
    ("jobs", "last_match_attempt_at", "DATETIME"),
    ("jobs", "region", "VARCHAR(255) DEFAULT ''"),
    ("jobs", "skip_reason", "VARCHAR(255) DEFAULT ''"),
    ("jobs", "dedupe_key", "VARCHAR(600)"),
    ("match_results", "content_hash", "VARCHAR(64)"),
    ("jobs", "apply_attempt_id", "VARCHAR(32)"),
    ("jobs", "apply_attempt_expires_at", "DATETIME"),
    ("jobs", "apply_attempt_adopted", "BOOLEAN DEFAULT 0"),
]


def _sqlite_uri_enabled(value) -> bool:
    """The ``uri`` query flag, with SQLAlchemy's boolean spellings (yes/on/t/...)."""
    from sqlalchemy.util import asbool

    if isinstance(value, tuple):  # repeated parameter: the last one wins
        value = value[-1] if value else ""
    try:
        return asbool(value) if value != "" else False
    except ValueError:
        return False


def _native_uri_path(path: str, windows: bool | None = None) -> str:
    """``/C:/x.db`` from a ``file:`` URI is ``C:/x.db`` on Windows; POSIX is as is."""
    windows = (os.name == "nt") if windows is None else windows
    if windows and re.match(r"^/[A-Za-z]:/", path):
        return path[1:]
    return path


def _sqlite_file_path(url) -> Path | None:
    """Filesystem path behind a SQLite URL, or None for in-memory databases.

    Handles URI filenames (``sqlite:///file:/tmp/x.db?uri=true``), where
    ``url.database`` is ``file:/tmp/x.db`` rather than a plain path.
    """
    from urllib.parse import unquote, urlparse

    db = url.database
    if not db or db == ":memory:":
        return None
    uri = _sqlite_uri_enabled(url.query.get("uri", ""))
    if uri:
        parsed = urlparse(db)
        if not db.startswith("file:"):  # SQLite needs the exact lowercase prefix
            return Path(db)
        if str(url.query.get("mode", "")).lower() == "memory":
            return None
        path = unquote(parsed.path)
        if not path or path == ":memory:":
            return None
        return Path(_native_uri_path(path))
    return Path(db)


def schema_needs_migration(settings: Settings | None = None) -> bool:
    """True if the DB lacks tables/columns init_db would add (read-only check)."""
    import sqlalchemy

    engine = get_engine(settings)
    if engine.dialect.name == "sqlite":
        path = _sqlite_file_path(engine.url)
        # Connecting would create a missing SQLite file.
        if path is not None and not path.exists():
            return True
    insp = sqlalchemy.inspect(engine)
    tables = set(insp.get_table_names())
    if not set(Base.metadata.tables) <= tables:
        return True
    return any(
        col not in {c["name"] for c in insp.get_columns(table)}
        for table, col, _ in _MIGRATIONS
    )


def _migrate(engine) -> None:
    """Add columns that may be missing from an older schema."""
    import sqlalchemy

    migrations = _MIGRATIONS

    with engine.connect() as conn:
        for table, column, col_def in migrations:
            try:
                conn.execute(
                    sqlalchemy.text(
                        f"ALTER TABLE {table} ADD COLUMN {column} {col_def}"
                    )
                )
                conn.commit()
            except sqlalchemy.exc.OperationalError:
                # Column already exists
                conn.rollback()


def _backfill_dedupe_keys(engine) -> None:
    """Compute dedupe_key for jobs stored before the column existed.

    Also recomputes keys of rows whose text holds line breaks (duplicated
    "X\\nX" text from older scrapes): the key is derived from the cleaned text,
    as for newly discovered postings, so reposts still match. The column is
    not unique, so recomputing can never violate a constraint.
    """
    import sqlalchemy

    from job_agent.platforms.base import clean_text
    from job_agent.utils.job_text import dedupe_key

    with engine.begin() as conn:
        rows = conn.execute(
            sqlalchemy.text(
                "SELECT id, title, company, location, dedupe_key FROM jobs "
                "WHERE dedupe_key IS NULL "
                "OR title LIKE '%' || char(10) || '%' "
                "OR company LIKE '%' || char(10) || '%' "
                "OR location LIKE '%' || char(10) || '%' "
                "OR title LIKE '%' || char(13) || '%' "
                "OR company LIKE '%' || char(13) || '%' "
                "OR location LIKE '%' || char(13) || '%'"
            )
        ).all()
        for job_id, title, company, location, old in rows:
            key = dedupe_key(
                clean_text(title or ""),
                clean_text(company or ""),
                clean_text(location or ""),
            )
            if key == old:
                continue
            conn.execute(
                sqlalchemy.text("UPDATE jobs SET dedupe_key = :k WHERE id = :i"),
                {"k": key, "i": job_id},
            )


def reset_engine() -> None:
    """Reset the engine and session factory (for testing)."""
    global _engine, _session_factory
    if _engine:
        _engine.dispose()
    _engine = None
    _session_factory = None


def can_preview_ownership(settings: Settings | None = None) -> bool:
    """True if an existing database has the tables the ownership preview reads.

    The preview selects only ``jobs.profile_name`` and ``agent_runs.profile_name``,
    so it works on a database that predates newer columns, without creating or
    migrating anything.
    """
    import sqlalchemy

    engine = get_engine(settings)
    if engine.dialect.name == "sqlite":
        path = _sqlite_file_path(engine.url)
        if path is not None and not path.exists():
            return False  # connecting would create the file
    tables = set(sqlalchemy.inspect(engine).get_table_names())
    return {"jobs", "agent_runs"} <= tables
