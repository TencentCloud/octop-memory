"""A local development-workflow replay. Optional Harness mode exercises the actual host snapshot."""

from __future__ import annotations

import argparse
import json
from collections.abc import Callable
from datetime import UTC, datetime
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


HELP = """
  试着依次问    上次 Atlas 联调分支定的是哪个？
                它的部署端口呢？
                切到 Beacon，PR #271 改了什么？
                Beacon 和 Atlas 的部署端口分别是多少？
  /demo         一键演示项目切换和追问
  /history      演示跨会话查证，区分实际用时和助手预估
  /open 1       打开最近一次查证的第 1 条原始记录
  /why 1        查第 1 条事实的来源和原话
  /save 项目 | 事实    例如 /save Cedar | 部署端口是 7601。
  /edit 1 新事实       例如 /edit 1 部署端口改为 7602。
  /search 关键词       主动查证，可包含旧的原始记录
  /new          开新对话，共享事实，重置本轮指代
  /help         查看示例        /exit  退出并清理临时库
"""


def interact(service: MemoryService, recall_ids: Callable[[str, str, dict], list[str]]) -> None:
    """Inspect real prompt candidates and evidence without generating replies."""
    memory = service.memory
    for name, port in [("Atlas", 4019), ("Beacon", 5182)]:
        service.save(f"部署端口是 {port}。", topic=name)
    print("Octop Memory  ·  临时空间  ·  仅显示记忆证据，未接入生成模型")
    print("已载入 Atlas 和 Beacon 示例。输入只用于本次试用，退出后清理。")
    print(HELP)
    turn = 1
    ids: list[str] = []
    guided: list[str] = []
    sources: list[str] = []
    history_loaded = False
    while True:
        try:
            if guided:
                line = guided.pop(0)
                print(f"对话 {turn} > {line}")
            else:
                line = input(f"对话 {turn} > ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not line:
            continue
        if not line.isprintable():
            print("请使用单行可打印文本。")
            continue
        command, _, value = line.partition(" ")
        value = value.strip()
        if command == "/exit":
            break
        if command == "/demo":
            guided = [
                "上次 Atlas 联调分支定的是哪个？",
                "它的部署端口呢？",
                "/search 它的部署端口呢？",
                "切到 Beacon，PR #271 改了什么？",
                "它的部署端口呢？",
                "/search 它的部署端口呢？",
                "Beacon 和 Atlas 的部署端口分别是多少？",
            ]
            continue
        if command == "/history":
            if not history_loaded:
                for day, role, note in (
                    (2, "assistant_message", "编译和部署预计合计 90 分钟。"),
                    (3, "user_message", "编译实际用了 16 分钟。"),
                    (4, "user_message", "部署实际耗时 8 分钟。"),
                ):
                    memory.add_raw(
                        note,
                        event_type=role,
                        timestamp=datetime(2026, 4, day, 9, tzinfo=UTC),
                        session_id=f"build-{day}",
                    )
                history_loaded = True
            print("示例记录  ·  两次实测，一次预估。输入 /open 1 核对原话。")
            guided = ["/search 编译和部署一共用了多少分钟？"]
            continue
        if command == "/open":
            if not (value.isascii() and value.isdigit() and len(value) <= 3 and 1 <= int(value) <= len(sources)):
                print("请用最近一次查证的来源编号。")
                continue
            path = sources[int(value) - 1]
            print("原始记录", path)
            print(service.get(path)["excerpt"])
            continue
        if command == "/new":
            sources.clear()
            turn += 1
            ids = []
            print("新对话已就绪，请先提到项目名。")
            continue
        if command in ("/why", "/edit"):
            index, _, text = value.partition(" ")
            if not (index.isascii() and index.isdigit() and len(index) <= 3 and 1 <= int(index) <= len(ids)):
                print("请用最近一组结果里的编号。")
                continue
            atom_id = ids[int(index) - 1]
            atom = memory.get_atom(atom_id)
            if atom is None or atom.deprecated_at:
                print("这条事实已经变更，请重新查询。")
                continue
            if command == "/why":
                item = service.get(f"atom/{atom_id}.md")
                quote = memory.get_raw(atom.quote_event_id)
                print("来源", item["path"])
                print("当前事实", atom.assertion)
                if quote:
                    print("最初原话（可能已更正）", quote.content)
                continue
            if not text.strip():
                print("请在编号后写出完整的新事实。")
                continue
            corrected = memory.replace_atom(atom_id, assertion=text.strip(), actor="user", note="Interactive trial")
            if not corrected:
                print("未更正，请重新查询。")
                continue
            ids = [corrected.id]
            print("已更正，可用 /why 1 核对原话。")
        elif command == "/save":
            topic, _, text = value.partition("|")
            if not topic.strip() or not text.strip():
                print("格式  /save 项目 | 事实")
                continue
            node = service.save(text.strip(), topic=topic.strip())
            ids = [node.atom_id] if node.atom_id else []
            print("已在本次试用中保存。")
        elif command == "/search" and value:
            result = service.search(value, thread_id=f"demo-{turn}", corpus="memory")
            hits = result["hits"]
            ids = [hit["source_id"] for hit in hits if hit["layer"] == "atom"]
            print("主动查证  ·  原始记录可能早于更正")
            sources.clear()
            if warning := result.get("warning"):
                if warning.startswith("Memory search timed out."):
                    print("查证未完成，部分记录可能缺失。请用 /search 分别查找每一项，再核对总数。")
                else:
                    print("查证未完成，暂时无法确认是否找齐。", warning)
            for hit in hits:
                if hit["layer"] == "raw":
                    sources.append(hit["path"])
                    role = {"user": "用户", "assistant": "助手", "tool": "工具"}.get(hit["role_hint"], "原话")
                    print(f"  来源 {len(sources)}  {role} · {hit['occurred_at'][:10]}  {hit['snippet']}")
                elif hit["layer"] != "atom":
                    print("  ", hit["path"], hit["snippet"])
            if not hits and not warning:
                print("没有匹配的证据。")
        elif line.startswith("/"):
            print(HELP)
            continue
        else:
            ids = recall_ids(line, f"demo-{turn}", {})
            print("自动召回" if ids else "本轮没有新增记忆。可用 /search 关键词 查证。")
        for num, atom_id in enumerate(ids, 1):
            fact = memory.get_atom(atom_id)
            if fact:
                owner = memory.get_entity(fact.entity_id)
                print(f"  {num}  {owner.canonical_name if owner else '—'}  ·  {fact.assertion}")


def evaluate(service: MemoryService, *, harness: bool, question: str | None = None, interactive: bool = False) -> dict:
    facts = {service.save(text, topic=owner).atom_id: key for key, (owner, text) in FACTS.items()}
    middleware = None
    if harness:
        from langchain_core.messages import HumanMessage
        from octop_harness.builtin.tools.memory_tools import build_memory_tools
        from octop_harness.middleware.memory import MemoryMiddleware
        from octop_harness.middleware.memory_recall import get_recall_candidates, replay_recall_snapshots

        middleware = MemoryMiddleware(service=service, jsonl_enabled=False, capture_enabled=False)

    def recall_ids(query: str, thread: str, documents: dict[str, str]) -> list[str]:
        if middleware is None:
            result = service.recall(query, thread_id=thread, session_id=thread, manual_context=documents)
            return [s.source_id for s in result.snippets]
        runtime = SimpleNamespace(configurable={"thread_id": thread, "session_id": thread})
        state = {"messages": [HumanMessage(query)], "memory_contents": documents}
        update = middleware.before_model(state, runtime)
        message = update["messages"][0]
        hits = [c.atom_id for c in get_recall_candidates(message)]
        rendered = replay_recall_snapshots([message])[0].content
        assert message.content == query
        assert (rendered != query) == bool(hits)
        assert all(FACTS[facts[aid]][1] in rendered for aid in hits if aid in facts)
        return hits

    def recall(query: str, thread: str, documents: dict[str, str]) -> list[str]:
        return [facts.get(aid, "unexpected") for aid in recall_ids(query, thread, documents)]

    try:
        if interactive:
            interact(service, recall_ids)
            return {}
        if question is not None:
            keys = recall(question, "trial", {})
            result = service.search(question, thread_id="trial", corpus="memory")
            hits = result["hits"]
            return {
                "query": question,
                **({"warning": result["warning"]} if result.get("warning") else {}),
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
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--interactive", action="store_true", help="Try live recall in a disposable space")
    mode.add_argument("--query", help="Try one question against temporary Atlas and Beacon facts")
    args = parser.parse_args()
    if not hasattr(Memory, "close"):
        parser.error("An older installation is active. Run from the checkout with PYTHONPATH=src.")
    with TemporaryDirectory() as temp:
        memory = Memory(namespace="workflow", backend_config={"db_path": str(Path(temp) / "probe.sqlite")})
        try:
            report = evaluate(
                MemoryService(memory), harness=args.harness, question=args.query, interactive=args.interactive
            )
            if args.interactive:
                raise SystemExit(0)
            print(json.dumps(report, ensure_ascii=False, indent=2))
            raise SystemExit(int(bool(report.get("failures"))))
        finally:
            memory.close()
