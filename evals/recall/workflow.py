"""A local development-workflow replay. Optional Harness mode exercises the actual host snapshot."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from octop_memory import Memory, MemoryService

# Synthetic facts. Never access the host's own memory files or its default database.
FACTS = {
    "branch": ("Atlas", "联调分支用 feature/bridge，合入前先验证迁移。"),
    "review": ("Atlas", "PR #271 修复提炼超时，尚未发布。"),
    "release": ("Atlas", "版本 1.3.4 只更新依赖，保留原有检查点。"),
    "preview": ("Atlas", "版本 1.3.4-rc1 只做预览测试。"),
    "draft": ("Atlas", "PR #272 保存模型草稿后还要点击应用。"),
    "other": ("Beacon", "PR #271 解决缓存失效。"),
    "budget": ("Beacon", "The budget for this release is capped."),
    "style": ("Writing", "PR titles should be in English. Explain the design in Chinese."),
}
# Only the listed facts should be visible in a prompt.
CASES = (
    ("上次 Atlas 联调分支定的是哪个？", "branch"),
    ("Atlas #271合入了吗？", "review"),
    ("Atlas PR 272", "draft"),
    ("Atlas v1.3.4 里做了什么？", "release"),
    ("Atlas 1.3.4-rc1", "preview"),
    ("Beacon PR #271", "other"),
    ("What language should I use for PR titles in Writing?", "style"),
    ("Atlas PR #999 有结果吗？", None),
    ("Beacon PR #272", None),
    ("Atlas 1.3.5 里做了什么？", None),
    ("What is the budget for Atlas?", None),
    ("谢谢，先这样", None),
)


def evaluate(service: MemoryService, *, harness: bool, question: str | None = None) -> dict:
    facts = {service.save(text, topic=owner).atom_id: key for key, (owner, text) in FACTS.items()}
    middleware = None
    if harness:
        from langchain_core.messages import HumanMessage
        from octop_harness.builtin.tools.memory_tools import build_memory_tools
        from octop_harness.middleware.memory import MemoryMiddleware
        from octop_harness.middleware.memory_recall import get_recall_candidates, replay_recall_snapshots

        middleware = MemoryMiddleware(service=service, jsonl_enabled=False, capture_enabled=False)

    def recall(query: str, thread: str, documents: dict[str, str]) -> list[str]:
        if middleware is None:
            result = service.recall(query, thread_id=thread, session_id=thread, manual_context=documents)
            return [facts[s.source_id] for s in result.snippets]
        runtime = SimpleNamespace(configurable={"thread_id": thread, "session_id": thread})
        state = {"messages": [HumanMessage(query)], "memory_contents": documents}
        update = middleware.before_model(state, runtime)
        message = update["messages"][0]
        hits = [facts.get(c.atom_id, "unexpected") for c in get_recall_candidates(message)]
        rendered = replay_recall_snapshots([message])[0].content
        assert message.content == query
        assert (rendered != query) == bool(hits)
        assert all(FACTS[key][1] in rendered for key in hits if key in FACTS)
        return hits

    try:
        if question is not None:
            keys = recall(question, "trial", {})
            hits = service.search(question, thread_id="trial", corpus="memory")["hits"]
            return {
                "query": question,
                "prompt_facts": [FACTS[key][1] for key in keys],
                "search": [{"path": hit["path"], "snippet": hit["snippet"]} for hit in hits],
            }
        rows = []
        for i, (query, expected) in enumerate(CASES):
            rows.append((query, expected, recall(query, f"thread-{i}", {})))
        query = "Atlas PR #271"
        rows.append(("already in USER.md", None, recall(query, "manual", {"USER.md": FACTS["review"][1]})))
        if middleware is not None:
            tools = {tool.name: tool for tool in build_memory_tools(service)}
            receipt = tools["memory_save"].invoke(
                {"content": "PR #301 needs a canary.", "topic": "Atlas", "kind": "Decision"}
            )
            assert "failed" not in receipt
            path = service.search("Atlas #301")["hits"][0]["path"]
            assert path in tools["memory_search"].invoke({"query": "Atlas #301"})
            assert "canary" in tools["memory_get"].invoke({"path": path})
        positive = [row for row in rows if row[1]]
        return {
            "positive": len(positive),
            "top1": sum(hits[:1] == [gold] for _, gold, hits in positive),
            "negative": len(rows) - len(positive),
            "false_injections": sum(bool(hits) for _, gold, hits in rows if not gold),
            "failures": [row for row in rows if row[2] != ([row[1]] if row[1] else [])],
        }
    finally:
        if middleware is not None:
            middleware.shutdown()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--harness", action="store_true", help="Use the optional octop-harness middleware")
    parser.add_argument("--query", help="Try one question against temporary Atlas and Beacon facts")
    args = parser.parse_args()
    if not hasattr(Memory, "close"):
        parser.error("An older installation is active. Run from the checkout with PYTHONPATH=src.")
    with TemporaryDirectory() as temp:
        memory = Memory(namespace="workflow", backend_config={"db_path": str(Path(temp) / "probe.sqlite")})
        try:
            report = evaluate(MemoryService(memory), harness=args.harness, question=args.query)
            print(json.dumps(report, ensure_ascii=False, indent=2))
            raise SystemExit(int(bool(report.get("failures"))))
        finally:
            memory.close()
