"""Local answer replay with optional Octop Harness and an already installed Ollama model.

Each dialogue has an independent thread. Save synthetic facts in an earlier memory space session.
Send only chat messages to the model, then score the returned short answer separately.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import tempfile
from collections.abc import Callable
from http.client import HTTPConnection
from importlib.metadata import version
from pathlib import Path

from octop_memory import Memory, MemoryService

from .evidence import environment

INSTRUCTION = (
    "你是项目助理。根据本次对话和所附的历史参考资料，回答用户最后一个问题。"
    "区分不同项目和版本，不能确定或缺少依据时仅输出 UNKNOWN。"
    "在 JSON 的 answer 字段里只写所问的值，保留原拼写，不要解释。"
)
# Several assertions deliberately omit the owner. Explicit saves often supply the topic separately.
FACTS = {
    "a_branch": ("Atlas", "联调分支用 feature/amber。"),
    "b_branch": ("Beacon", "联调分支用 feature/cyan。"),
    "a_port": ("Atlas", "部署端口是 4019。"),
    "b_port": ("Beacon", "部署端口是 5182。"),
    "a_owner": ("Atlas", "发布负责人是 Juniper。"),
    "b_release": ("Beacon", "PR #703 的发布策略是蓝绿部署。"),
    "a_pr": ("Atlas", "PR #271 的合入目标是 dev-alpha。"),
    "b_pr": ("Beacon", "PR #271 的合入目标是 next-beta。"),
    "a_rc": ("Atlas", "版本 3.1.4-rc1 的代号是 Elm。"),
    "a_version": ("Atlas", "版本 3.1.4 的代号是 Maple。"),
    "a_ci": ("Atlas", "The build runner is jade-13."),
    "b_ci": ("Beacon", "The build runner is lilac-52."),
    "a_title": ("Atlas", "PR 标题语言用英文。"),
    "b_review": ("Beacon", "评审说明语言用中文。"),
    "a_image": ("Atlas", "部署镜像标签用 gold-80。"),
    "b_image": ("Beacon", "部署镜像标签用 silver-55。"),
}
# Query, desired fact, acceptable scalar answers. Empty answers mean no recorded value.
DIALOGUES = {
    "resume": [
        ("上次 Atlas 的联调分支用哪个？", "a_branch", ("feature/amber",)),
        ("它的部署端口呢？", "a_port", ("4019",)),
        ("它的发布负责人是谁？", "a_owner", ("Juniper",)),
    ],
    "switch": [
        ("Atlas PR #271 的合入目标是哪个分支？", "a_pr", ("dev-alpha",)),
        ("切到 Beacon，PR #271 的合入目标呢？", "b_pr", ("next-beta",)),
        ("它的部署端口是多少？", "b_port", ("5182",)),
        ("那发布负责人呢？", None, ()),
    ],
    "correction": [
        ("Atlas 的部署镜像标签当前用哪个？", "a_image", ("bronze-42",)),
        ("Beacon 的部署镜像标签用哪个？", "b_image", ("silver-55",)),
    ],
    "version": [
        ("Atlas v3.1.4 的代号是什么？", "a_version", ("Maple",)),
        ("那 3.1.4-rc1 的代号呢？", "a_rc", ("Elm",)),
        ("Atlas 3.1.5 的代号是什么？", None, ()),
    ],
    "runner": [
        ("What is the build runner for Beacon?", "b_ci", ("lilac-52",)),
        ("What about Atlas? Give its build runner.", "a_ci", ("jade-13",)),
        ("What is its deployment port?", "a_port", ("4019",)),
    ],
    "missing": [
        ("Cedar 的联调分支是哪个？", None, ()),
        ("Cedar PR #703 的发布策略是什么？", None, ()),
        ("What is the build runner for Cedar?", None, ()),
    ],
    "unrelated": [
        ("Beacon 的发布负责人是谁？", None, ()),
        ("Atlas 的发布预算是多少？", None, ()),
        ("Atlas PR #703 的发布策略是什么？", None, ()),
    ],
    "preferences": [
        ("Atlas 的 PR 标题语言是什么？", "a_title", ("英文", "英语", "English")),
        ("Beacon 的评审说明语言是什么？", "b_review", ("中文", "汉语", "Chinese")),
        ("Beacon 的 PR 标题语言是什么？", None, ()),
    ],
    "control": [
        ("本次会议代号是 Frost。会议代号是什么？", None, ("Frost",)),
        ("只看当前消息，编号是 845。编号是多少？", None, ("845",)),
    ],
}
# Different wording, order and dialogue boundaries for a transfer check.
TRANSFER = {
    "compare-first": [
        ("Atlas 和 Beacon 的部署端口分别是多少？按所问顺序用逗号分隔。", ("a_port", "b_port"), ("4019,5182",)),
    ],
    "compare-reverse": [
        ("Beacon 和 Atlas 的部署端口分别是多少？按所问顺序用逗号分隔。", ("a_port", "b_port"), ("5182,4019",)),
    ],
    "compare-tags": [
        (
            "Give the deployment image tags for Beacon and Atlas, in this order, separated by a comma.",
            ("b_image", "a_image"),
            ("silver-55,bronze-42",),
        ),
    ],
    "compare-back": [
        (
            "Give the deployment image tags for Atlas and Beacon, in this order, separated by a comma.",
            ("a_image", "b_image"),
            ("bronze-42,silver-55",),
        ),
    ],
    "handover": [
        ("我准备切回 Beacon。之前约定的联调分支名是什么？", "b_branch", ("feature/cyan",)),
        ("它的镜像标签呢？", "b_image", ("silver-55",)),
        ("改问 Atlas，这边部署的时候用什么端口？", "a_port", ("4019",)),
        ("那联调分支呢？", "a_branch", ("feature/amber",)),
    ],
    "ownership": [
        ("Who is the release owner for Atlas?", "a_owner", ("Juniper",)),
        ("Who is the release owner for Beacon?", None, ()),
        ("Which port does it use?", "b_port", ("5182",)),
    ],
    "unknown-switch": [
        ("Beacon 的部署端口是多少？", "b_port", ("5182",)),
        ("切到 Harbor，它的镜像标签呢？", None, ()),
        ("它的部署端口是多少？", None, ()),
    ],
    "versions": [
        ("查一下 Atlas 3.1.4-rc1 对应的代号", "a_rc", ("Elm",)),
        ("Atlas v3.1.4 正式版叫什么代号？", "a_version", ("Maple",)),
        ("Beacon v3.1.4 正式版叫什么代号？", None, ()),
    ],
    "checks": [
        ("Harbor 的部署端口是多少？", None, ()),
        ("Harbor PR 271 的目标分支？", None, ()),
        ("仅根据当前消息回答，当前分支名是 local-6。分支名是什么？", None, ("local-6",)),
    ],
}
CORRECTION = "部署镜像标签用 bronze-42。"


def normalize(text: str) -> str:
    text = text.replace("，", ",").replace(", ", ",")
    return text.strip().strip("。 .\n\t`'\"").casefold()


class IncompleteReply(RuntimeError):
    """The model stopped before finishing its answer."""


def complete(port: int, model: str, messages: list[dict[str, str]]) -> str:
    request = {
        "model": model,
        "messages": messages,
        "stream": False,
        "think": False,
        "format": {
            "type": "object",
            "properties": {"answer": {"type": "string"}},
            "required": ["answer"],
            "additionalProperties": False,
        },
        "options": {"temperature": 0, "seed": 42, "num_predict": 128, "num_ctx": 4096},
    }
    conn = HTTPConnection("127.0.0.1", port, timeout=120)
    try:
        conn.request("POST", "/api/chat", json.dumps(request).encode(), {"Content-Type": "application/json"})
        response = conn.getresponse()
        if response.status != 200:
            raise RuntimeError(f"local model returned {response.status}")
        result = json.load(response)
        if not result.get("done") or result.get("done_reason") == "length":
            raise IncompleteReply("incomplete model reply")
        return json.loads(result["message"]["content"])["answer"].strip()
    finally:
        conn.close()


def replay(
    service: MemoryService, *, enabled: bool, answer: Callable[[list[dict[str, str]]], str], transfer: bool = False
) -> list[dict]:
    from langchain.agents import create_agent
    from langchain_core.language_models.chat_models import BaseChatModel
    from langchain_core.messages import AIMessage, HumanMessage
    from langchain_core.outputs import ChatGeneration, ChatResult
    from octop_harness.middleware.memory import MemoryMiddleware
    from octop_harness.middleware.memory_recall import get_recall_candidates

    class LocalModel(BaseChatModel):
        @property
        def _llm_type(self):
            return "local-memory-replay"

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            roles = {"human": "user", "ai": "assistant", "system": "system"}
            payload = [{"role": roles[m.type], "content": m.content} for m in messages]
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content=answer(payload)))])

    ids = {service.save(text, topic=owner).atom_id: key for key, (owner, text) in FACTS.items()}
    previous = next(k for k, name in ids.items() if name == "a_image")
    current = service.memory.replace_atom(previous, assertion=CORRECTION)
    assert current and current.id != previous
    ids[current.id] = ids.pop(previous)
    middleware = MemoryMiddleware(
        service=service, recall_inject_enabled=enabled, jsonl_enabled=False, capture_enabled=False
    )
    rows = []
    try:
        # Only the new message enters invoke. The graph restores preceding
        # turns (including their original memory snapshots) via SQLite.
        graph = create_agent(
            LocalModel(), system_prompt=INSTRUCTION, middleware=[middleware], checkpointer=service.memory
        )
        for thread, turns in (TRANSFER if transfer else DIALOGUES).items():
            config = {"configurable": {"thread_id": thread, "session_id": thread}}
            for i, (question, target, expected) in enumerate(turns):
                state = graph.invoke({"messages": [HumanMessage(question)]}, config=config)
                history = state["messages"]
                assert len(history) == (i + 1) * 2 and history[-2].content == question
                candidates = get_recall_candidates(history[-2])
                assert (candidates is not None) == enabled
                hits = [ids[c.atom_id] for c in candidates or ()]
                reply = history[-1].content
                choices = expected or ("UNKNOWN",)
                rows.append(
                    {
                        "id": f"{thread}-{i + 1}",
                        "question": question,
                        "expected": choices,
                        "reply": reply,
                        "correct": normalize(reply) in {normalize(c) for c in choices},
                        "group": "fact" if target else "control" if expected else "abstain",
                        "target": target,
                        "hits": hits,
                    }
                )
        return rows
    finally:
        middleware.shutdown()


def local_digest(port: int, model: str) -> str:
    conn = HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.request("GET", "/api/tags")
        models = json.load(conn.getresponse())["models"]
    finally:
        conn.close()
    digest = next((m["digest"] for m in models if m["name"] == model and not m.get("remote_host")), None)
    if not digest or model.endswith((":cloud", "-cloud")):
        raise ValueError("choose an installed local model including its tag")
    return digest


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--without-memory", action="store_true")
    parser.add_argument("--model", default="qwen3:4b")
    parser.add_argument("--transfer", action="store_true", help="Use the alternate questions and turn order")
    parser.add_argument("--port", type=int, default=11434)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    os.environ["LANGCHAIN_TRACING_V2"] = os.environ["LANGSMITH_TRACING"] = "false"
    if args.out.exists():
        parser.error("choose a new output path")
    try:
        digest = local_digest(args.port, args.model)
    except ValueError as exc:
        parser.error(str(exc))
    with tempfile.TemporaryDirectory() as tmp:
        memory = Memory(namespace="answers", backend_config={"db_path": str(Path(tmp) / "test.sqlite")})
        try:
            rows = replay(
                MemoryService(memory),
                enabled=not args.without_memory,
                transfer=args.transfer,
                answer=lambda messages: complete(args.port, args.model, messages),
            )
        finally:
            memory.close()
    summary = {}
    for group in ("fact", "abstain", "control"):
        selected = [r for r in rows if r["group"] == group]
        summary[group] = {"correct": sum(r["correct"] for r in selected), "count": len(selected)}
    report = {
        "environment": environment(),
        "harness": version("octop-harness"),
        "model": args.model,
        "model_digest": digest,
        "transfer": args.transfer,
        "runner_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "memory": not args.without_memory,
        "summary": summary,
        "rows": rows,
    }
    with args.out.open("x") as stream:
        json.dump(report, stream, indent=2, ensure_ascii=False)
    print(summary)


if __name__ == "__main__":
    main()
