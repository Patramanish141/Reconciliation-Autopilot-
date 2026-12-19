"""
Engine + session management.

Connection details come from DATABASE_URL in the environment only - no
credentials in code, no credentials in git. See config.py.
"""
from contextlib import contextmanager

from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

import config
from models import Base


def _build_engine():
    # pool_pre_ping avoids handing out a connection the DB has already dropped
    # (common with a Postgres idle timeout or a restarted container).
    kwargs = {"echo": config.DATABASE_ECHO, "pool_pre_ping": True, "future": True}

    if config.DATABASE_URL.startswith("sqlite"):
        # SQLite has no server-side pool; these are the standard settings for
        # using one file across Flask's threads and inside tests.
        kwargs.pop("pool_pre_ping")
        kwargs["connect_args"] = {"check_same_thread": False}

    return create_engine(config.DATABASE_URL, **kwargs)


engine = _build_engine()
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False, future=True)


@event.listens_for(engine, "connect")
def _enforce_sqlite_foreign_keys(dbapi_connection, connection_record):
    """
    SQLite ignores FOREIGN KEY constraints unless explicitly told not to. The
    test suite would otherwise silently pass on FK violations that Postgres
    rejects, which defeats the point of testing against a real schema.
    """
    if config.DATABASE_URL.startswith("sqlite"):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()


@contextmanager
def session_scope():
    """Transactional scope: commits on success, rolls back on any exception."""
    session = SessionLocal()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def create_all():
    """
    Create every table and index directly from the models.

    This is the 'plain init script' path, used by the test suite and handy for
    a fresh local database. Alembic (migrations/) is the path for an existing
    database that must be migrated in place without losing data.
    """
    Base.metadata.create_all(engine)


def drop_all():
    Base.metadata.drop_all(engine)


if __name__ == "__main__":
    create_all()
    where = "SQLite fallback" if config.DATABASE_URL_IS_FALLBACK else "DATABASE_URL"
    # Never print the URL itself - it may embed a password.
    print(f"Schema created via {where} ({engine.dialect.name}).")
