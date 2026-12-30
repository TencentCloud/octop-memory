"""Probe PostgreSQL once and isolate each test's memory namespace."""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

import pytest

if TYPE_CHECKING:
    from octop_memory import Memory


@pytest.fixture
def deterministic_recall(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep real database reads in content tests, independent of worker scheduling."""
    from octop_memory.pipeline.recall import multi_source, timeout

    # Probes use a short stopwatch and a separate SQL worker deadline. Run both
    # the initial search and the live-origin recheck inline. Tests that need a
    # timeout inject it at the relevant probe.
    monkeypatch.setattr(timeout.Stopwatch, "elapsed_ms", property(lambda _: 0))
    for module in (multi_source, timeout):
        monkeypatch.setattr(module, "with_deadline", lambda search, **_: search())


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


@pytest.fixture(params=["sqlite", "postgres"])
def dual_memory(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Memory]:
    """Give both drivers identical input and assertions without a shared user store."""
    from octop_memory import Memory

    config = (
        {"db_path": str(tmp_path / "isolated.sqlite")}
        if request.param == "sqlite"
        else {"dsn": request.getfixturevalue("postgres_dsn")}
    )
    with closing(Memory("checks_" + uuid4().hex, request.param, config)) as db:
        try:
            yield db
        finally:
            if request.param == "postgres":
                assert hasattr(db.backend, "purge_namespace")
                db.backend.purge_namespace()
