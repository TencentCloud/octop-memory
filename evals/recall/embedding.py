"""Compare keyword and configured hybrid recall using isolated synthetic Chinese fixtures.

OCTOP_EMBEDDING_CONFIG points to JSON containing an embedding section. Provide
TEST_POSTGRES_DSN to repeat the same run on a dedicated PostgreSQL database.
Run with python -m evals.recall.embedding.
"""

from __future__ import annotations

import json
import logging
import os
import statistics
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient

from octop_memory import Memory, MemoryService
from octop_memory.pipeline.recall.timeout import Stopwatch
from octop_memory.server.app import build_app
from octop_memory.server.control import ControlStore
from octop_memory.storage.vector.embeddings import OpenAIEmbeddingProvider

FACTS = [
    "客户会议尽量排在午饭之后。",
    "出差时优先选高铁二等座。",
    "发票报销必须提交纸质原件。",
    "备份文件要保留三十天。",
    "饮品偏好是无糖黑咖啡。",
    "演示环境的机器名是 quartz-17。",
]
QUERIES = {
    "paraphrase": [
        ("上午方便约客户吗？", 0),
        ("外地办公通常乘哪种交通工具？", 1),
        ("差旅费用凭证能用电子版吗？", 2),
        ("灾备副本多久可以清理？", 3),
    ],
    "exact": [("quartz-17", 5), ("无糖黑咖啡", 4), ("高铁二等座", 1)],
    "empty": [("木星的卫星有几颗？", None), ("怎样给兰花授粉？", None), ("贝多芬生于哪一年？", None)],
}


def tool(client, token, name, args):
    response = client.post(
        "/mcp/",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream"},
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}},
    )
    response.raise_for_status()
    event = next(line[6:] for line in response.text.splitlines() if line.startswith("data: "))
    result = json.loads(event)["result"]
    assert not result.get("isError"), result
    return result["structuredContent"]


@contextmanager
def observe():
    counts = {"model_calls": 0, "vector_timeouts": 0}
    original_embed = OpenAIEmbeddingProvider.embed
    original_split = Stopwatch.split

    def embed(self, text):
        counts["model_calls"] += 1
        return original_embed(self, text)

    def split(self, label):
        counts["vector_timeouts"] += label == "vector_timeout"
        return original_split(self, label)

    with patch.object(OpenAIEmbeddingProvider, "embed", embed), patch.object(Stopwatch, "split", split):
        yield counts


def run(backend, settings, embedding, folder):
    ns = "eval_" + uuid4().hex
    config = {**embedding, "directory": str(folder / "index")}
    control = ControlStore(folder / "control.db")
    control.create_space(ns, ns, backend, settings)
    _, token = control.create_token(ns, "test", ["read", "write"])
    base_app = {"control": {"sqlite": {"db_path": str(control.path)}}, "recall": {"min_token_coverage": 0.5}}
    output = {}
    ids = []
    for mode, emb in [("keyword", {}), ("hybrid", config)]:
        mem = Memory(ns, backend, settings, embedding_config=emb)
        service = MemoryService(mem)
        with TestClient(build_app({**base_app, "embedding": emb})) as client:
            if mode == "keyword":
                for fact in FACTS:
                    tool(client, token, "memory_save", {"source": "eval", "content": fact})
                atoms = {atom.assertion: atom.id for atom in mem.list_atoms()}
                ids = [atoms[fact] for fact in FACTS]
            else:
                start = time.monotonic()
                report = mem.managed_embedding.sync(batch_size=2)
                assert report["indexed"] == len(FACTS) and report["failed"] == 0, report
                output["backfill_seconds"] = round(time.monotonic() - start, 3)
                assert mem.managed_embedding.sync(batch_size=2)["current"] == len(FACTS)
            for entry in ["python", "mcp"]:
                with observe() as counts:
                    latencies = []
                    scores = {}
                    for group, cases in QUERIES.items():
                        matched = 0
                        for query, expected in cases:
                            start = time.monotonic()
                            if entry == "python":
                                hits = [
                                    row.source_id
                                    for row in service.recall(query, limit=5, min_token_coverage=0.5).snippets
                                ]
                            else:
                                rows = tool(client, token, "memory_search", {"query": query, "max_results": 5})["hits"]
                                hits = [row["source_id"] for row in rows]
                            latencies.append(1000 * (time.monotonic() - start))
                            if expected is None:
                                matched += bool(hits)
                            elif ids[expected] in hits:
                                matched += 1
                                if entry == "mcp":
                                    hit = next(row for row in rows if row["source_id"] == ids[expected])
                                    assert (
                                        FACTS[expected]
                                        in tool(client, token, "memory_get", {"path": hit["path"]})["content"]
                                    )
                        scores[group] = [matched, len(cases)]
                    scores["p95_ms"] = round(statistics.quantiles(latencies, n=20, method="inclusive")[18], 1)
                    output[f"{mode}_{entry}"] = scores
                output[f"{mode}_{entry}"].update(counts)
        mem.close()
    # Restart the MCP app and exercise a new write while embedding is enabled.
    with TestClient(build_app({**base_app, "embedding": config})) as client:
        tool(client, token, "memory_save", {"source": "eval", "content": "验收编号 Cedar928"})
    with TestClient(build_app({**base_app, "embedding": config})) as client:
        hits = tool(client, token, "memory_search", {"query": "Cedar928"})["hits"]
        assert any("Cedar928" in tool(client, token, "memory_get", {"path": h["path"]})["content"] for h in hits)
    control.close()
    return output


if __name__ == "__main__":
    logging.disable(logging.INFO)
    config = json.loads(Path(os.environ["OCTOP_EMBEDDING_CONFIG"]).read_text())["embedding"]
    with tempfile.TemporaryDirectory() as tmp:
        for backend in ["sqlite", "postgres"]:
            root = Path(tmp) / backend
            root.mkdir()
            if backend == "sqlite":
                settings = {"db_path": str(root / "memory.db")}
            elif dsn := os.getenv("TEST_POSTGRES_DSN"):
                settings = {"dsn": dsn}
            else:
                continue
            results = run(backend, settings, config, root)
            print(backend, json.dumps(results, ensure_ascii=False), flush=True)
            for entry in ["python", "mcp"]:
                baseline, hybrid = results["keyword_" + entry], results["hybrid_" + entry]
                assert hybrid["paraphrase"][0] > baseline["paraphrase"][0]
                assert hybrid["exact"][0] >= baseline["exact"][0]
                assert hybrid["empty"][0] <= baseline["empty"][0]
                assert baseline["model_calls"] == 0 and hybrid["model_calls"] > 0
