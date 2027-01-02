"""Fixtures for the review tests. Shared builders are in review_samples.py.

Every test with a store needs the isolated PostgreSQL cluster of tests/conftest.py
(TEST_DOCUMENT_POSTGRES=1), and each one gets its own database.
"""

import json
from copy import deepcopy

import pytest
from review_samples import FIXTURES

from app.stock_review.store import Store, migrate


@pytest.fixture
def fixtures() -> dict:
    return deepcopy(json.loads(FIXTURES.read_text(encoding="utf-8")))


@pytest.fixture
def review_dsn(document_db, monkeypatch) -> str:
    """A migrated review database, also the one the command line finds."""
    migrate(document_db)
    monkeypatch.setenv("STOCK_REVIEW_DATABASE_URL", document_db)
    return document_db


@pytest.fixture
def store(review_dsn):
    opened = Store(review_dsn)
    yield opened
    opened.close()
