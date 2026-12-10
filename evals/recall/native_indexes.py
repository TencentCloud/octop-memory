"""Probe database-native cosine KNN separately from the managed Chroma integration.

Run with python -m evals.recall.native_indexes. SQLite needs sqlite-vec.
For PostgreSQL, set TEST_POSTGRES_DSN to a dedicated database with pgvector enabled.
"""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing


def sqlite_probe():
    import sqlite_vec

    with closing(sqlite3.connect(":memory:")) as db:
        db.enable_load_extension(True)
        try:
            sqlite_vec.load(db)
        finally:
            db.enable_load_extension(False)
        db.execute(
            "CREATE VIRTUAL TABLE atoms_probe USING vec0(id INTEGER PRIMARY KEY, "
            "embedding FLOAT[3] distance_metric=cosine)"
        )
        db.executemany(
            "INSERT INTO atoms_probe VALUES (?, ?)",
            ((i, sqlite_vec.serialize_float32([1.0, i * 0.001, 0.0])) for i in range(1, 1001)),
        )
        sql = "SELECT id FROM atoms_probe WHERE embedding MATCH '[1,0.5,0]' AND k=3 ORDER BY distance"
        plan = [r[3] for r in db.execute("EXPLAIN QUERY PLAN " + sql)]
        ids = [r[0] for r in db.execute(sql)]
        assert any("VIRTUAL TABLE INDEX" in line for line in plan) and ids[0] == 500 and set(ids) == {499, 500, 501}
        return {"version": db.execute("SELECT vec_version()").fetchone()[0], "plan": plan, "ids": ids}


def postgres_probe(db):
    with db.transaction(force_rollback=True):
        db.execute("CREATE TEMP TABLE atoms_probe(id INTEGER PRIMARY KEY, embedding vector(3))")
        db.execute("INSERT INTO atoms_probe SELECT i, ARRAY[1.0,i*0.001,0.0]::vector FROM generate_series(1,1000) i")
        db.execute("CREATE INDEX atoms_probe_hnsw ON atoms_probe USING hnsw (embedding vector_cosine_ops)")
        db.execute("ANALYZE atoms_probe")
        sql = "SELECT id FROM atoms_probe ORDER BY embedding <=> '[1,0.5,0]' LIMIT 3"
        plan = [r[0] for r in db.execute("EXPLAIN (ANALYZE,COSTS OFF) " + sql)]
        ids = [r[0] for r in db.execute(sql)]
        assert (
            any("Index Scan using atoms_probe_hnsw" in line for line in plan)
            and ids[0] == 500
            and set(ids) == {499, 500, 501}
        )
        return {"plan": plan, "ids": ids}


if __name__ == "__main__":
    print("sqlite", json.dumps(sqlite_probe()))
    if dsn := os.getenv("TEST_POSTGRES_DSN"):
        import psycopg

        with psycopg.connect(dsn) as db:
            print("postgres", json.dumps(postgres_probe(db)))
