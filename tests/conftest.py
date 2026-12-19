"""
Test bootstrap.

DATABASE_URL is pointed at a throwaway SQLite file BEFORE any project module is
imported, because config.py reads the environment at import time and db.py
builds its engine from it at import time. conftest.py is loaded before test
modules, which makes this the right place for it.

To run the same suite against a real Postgres instead:
    DATABASE_URL=postgresql+psycopg2://user@localhost:5432/recon_test pytest
"""
import os
import sys
import tempfile

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)

if not os.environ.get("DATABASE_URL"):
    _handle, _path = tempfile.mkstemp(prefix="recon_test_", suffix=".db")
    os.close(_handle)
    os.environ["DATABASE_URL"] = "sqlite:///" + _path.replace("\\", "/")

import pytest  # noqa: E402

import db  # noqa: E402
from models import (  # noqa: E402
    Flag, Merchant, Order, ReconciliationMatch, ReconciliationRun, Transaction,
)


@pytest.fixture(scope="session", autouse=True)
def _schema():
    db.create_all()
    yield
    db.drop_all()


@pytest.fixture(autouse=True)
def clean_tables():
    """
    Empty every table between tests. Deleted child-first so foreign keys hold -
    SQLite enforces them here because db.py turns on PRAGMA foreign_keys.
    """
    yield
    with db.session_scope() as session:
        for model in (ReconciliationMatch, Flag, ReconciliationRun,
                      Transaction, Order, Merchant):
            session.query(model).delete()


@pytest.fixture
def session():
    with db.session_scope() as active_session:
        yield active_session


@pytest.fixture
def merchant(session):
    record = Merchant(session_sid="test-session-sid")
    session.add(record)
    session.flush()
    return record
