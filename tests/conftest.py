"""Shared fixtures: a PostgreSQL probe and deterministic recall timing."""

import os

import pytest


@pytest.fixture(scope="session")
def postgres_dsn() -> str:
    psycopg = pytest.importorskip("psycopg")
    dsn = os.environ.get("TEST_POSTGRES_DSN", "postgresql://localhost/octop_memory_test")
    try:
        with psycopg.connect(dsn, connect_timeout=2):
            pass
    except psycopg.OperationalError:
        if "TEST_POSTGRES_DSN" in os.environ:
            pytest.fail("TEST_POSTGRES_DSN is set but the dedicated PostgreSQL is unavailable")
        pytest.skip("PostgreSQL not available")
    return dsn


@pytest.fixture
def deterministic_recall(monkeypatch: pytest.MonkeyPatch) -> None:
    # For storage/lexical assertions. Exercise the real database or vector index reads
    # even if a scheduled worker, database or cold index takes longer than an interactive turn.
    from octop_memory.pipeline.recall import multi_source
    from octop_memory.pipeline.recall.timeout import Stopwatch

    monkeypatch.setattr(Stopwatch, "elapsed_ms", property(lambda _: 0))
    monkeypatch.setattr(multi_source, "with_deadline", lambda search, **_: search())
    monkeypatch.setattr(multi_source, "vector_with_deadline", lambda search, **_: search())
