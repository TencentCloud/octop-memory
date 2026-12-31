<p align="center">
  <img src="assets/images/banner.jpeg" alt="Octop Memory — 帮你珍藏记忆的小章鱼" width="880" />
</p>

<p align="center">
  <strong>让 Agent 记住重要的事。</strong><br />
  本地优先、可审计、可迁移的 LLM Agent 记忆引擎 —— 让 Claude Code、Cursor、Codex、OpenClaw、Hermes 与自有 Python 应用共享同一份长期记忆。
</p>

<p align="center">
  <a href="https://pypi.org/project/octop-memory/"><img alt="PyPI" src="https://img.shields.io/pypi/v/octop-memory?color=3776AB" /></a>
  <a href="pyproject.toml"><img alt="Python 3.12+" src="https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&amp;logoColor=white" /></a>
  <a href="LICENSE"><img alt="License: MIT" src="https://img.shields.io/badge/License-MIT-E85D75" /></a>
  <a href="pyproject.toml"><img alt="Core dependencies: 0" src="https://img.shields.io/badge/Core_dependencies-0-E85D75" /></a>
  <a href="#可选依赖"><img alt="Storage: SQLite and PostgreSQL" src="https://img.shields.io/badge/Storage-SQLite_%7C_PostgreSQL-4169E1" /></a>
  <a href="https://github.com/TencentCloud/octop-memory/discussions"><img alt="GitHub Discussions" src="https://img.shields.io/github/discussions/TencentCloud/octop-memory?color=6e40c9" /></a>
  <a href="https://discord.gg/QnWdhJxq9h"><img alt="Discord" src="https://img.shields.io/badge/Discord-%E5%8A%A0%E5%85%A5-5865F2?logo=discord&amp;logoColor=white" /></a>
</p>

<p align="center">
  <a href="#highlights">亮点</a> ·
  <a href="#快速开始">快速开始</a> ·
  <a href="#多终端共享记忆-mcp">MCP 接入</a> ·
  <a href="#cli">CLI</a> ·
  <a href="#代码架构">架构</a> ·
  <a href="#社区与共建">社区与共建</a> ·
  <a href="CONTRIBUTING.md">参与贡献</a> ·
  <a href="https://github.com/TencentCloud/octop-memory/wiki">Wiki 指南</a>
</p>

<p align="center">
  <a href="README.md">English</a> · <b>中文</b>
</p>

---

**Octop Memory** 是面向 LLM Agent 的持久化、可审计、可迁移记忆系统。它将原始证据（`RawEvent`）、候选记忆（`Candidate`）、正式原子事实（`AtomCard`）和决策日志（`Journal`）分层保存。Agent 可以召回偏好与项目决策，审核人可以查看变更并追溯仍可用的原始证据。

核心**零第三方依赖**（Python 标准库 + SQLite/FTS5），既可直接嵌入 Python 应用，也可运行 `octop-memory serve` 通过 **HTTP MCP** 让多个编码终端共享同一份记忆空间，或按需扩展到 **PostgreSQL** 和模型辅助提炼。

它为 [**Octop 生态**](https://github.com/TencentCloud/Octop) 提供记忆底座，也可独立作为 Python 库、CLI、独立 HTTP MCP 服务或 JSON-RPC bridge 使用。宿主负责 Agent 执行与模型调度，Octop Memory 负责捕获、提炼、召回、存储与迁移。

> **值得记住的事，留得住，经得起查证，也带得走。**

<a id="highlights"></a>

## ✨ 亮点

| | 亮点 | 带来的价值 |
|---|---|---|
| 🔌 | **多终端共享记忆（HTTP MCP）** | 运行 `octop-memory serve` 为每个客户端签发独立 token，把 **Claude Code、Codex、Cursor、Kiro、DSH、Antigravity** 接入同一份记忆空间。 |
| 🪶 | **轻装上手，按需扩展** | 核心零依赖，仅 Python 标准库 + SQLite/FTS5；手工存储与全文召回无需配置任何模型即可跑通。 |
| 🧠 | **可审计的经验治理** | 模型辅助抽取与 promotion 将原始事件提炼为带证据引用的 `AtomCard`，新旧冲突有序替代并通过 `Journal` 全程留痕。 |
| 🔍 | **克制、精准的上下文召回** | 自动预取只注入经治理的正式 `AtomCard`（不回退灌入聊天原文），配合排序、去重与 token/时间预算；细节交由主动搜索工具按需下钻。 |
| 🧳 | **记忆跟着你走** | 可在 **OpenClaw**、**Hermes** 等已适配宿主之间迁移记忆。导入含保护记录的数据前，请检查 [JSONL 和 `.hmpkg` 的兼容性](docs/integrations_CN.md#jsonl-与便携包迁移)。 |
| 💾 | **从本地到服务端** | SQLite 适合本地单文件起步，PostgreSQL 支持服务端多命名空间隔离部署与有界连接池。 |
| 🌳 | **让记忆有条理** | `AtomCard`、`EntityPage` 实体页、`Episode` 经历记录与 `root → branch → leaf` 记忆树帮助结构化浏览。 |
| 🔖 | **让会话可以继续** | 可选 LangGraph checkpoint 保存执行状态，与长期记忆并存，同时支持 SQLite 与 PostgreSQL。 |

需要 **Python 3.12+**。自动抽取、promotion 检查和页面生成使用注入的 `LLMClient`；安装包本身不会自动配置模型。宿主配置见[集成指南](docs/integrations_CN.md)，pre-1.0 已有安装升级前请先阅读[更名迁移说明](docs/integrations_CN.md#更名与已有安装迁移)。

<a id="快速开始"></a>

## 🚀 快速开始

当前版本：**1.0.10**。更新内容见[中文更新日志](CHANGELOG_CN.md)。

### 方式一：嵌入 Python 应用（核心零依赖）

```bash
pip install octop-memory
```

```python
from octop_memory import Memory, MemoryService

memory = Memory(
    namespace="demo",
    backend_config={"db_path": "./demo.sqlite"},
)
memory.store("User prefers Python for backend services", topic="preferences")

# 1.0.4 起：显式保存支持 kind="Fact" | "Preference" | "Decision" | "Task"
service = MemoryService(memory)
service.save("本地默认 SQLite，预发环境使用 PostgreSQL", kind="Decision")

# 基础事实检索返回 MemoryNode leaf 投影。
for node in memory.recall("Python"):
    print(node.content)

# prompt 召回增加来源选择、排序、去重与预算控制。
result = service.recall("Python")
print(result.rendered)
```

示例会创建本地 SQLite 数据库；最小 FTS 验证请使用原文中出现的词。`Memory.search()` 检索归档对话消息，与事实召回是不同入口。

完整的决策更新示例可在开发仓库中运行 `uv run python examples/decision_conflict_walkthrough.py`。
[示例](examples/decision_conflict_walkthrough.py)将 PostgreSQL 决策显式替换为 v1 使用 SQLite，展示当前决策召回、
已被替代的历史，以及原始 `RawEvent` 和记录替换过程的 `Journal`。示例使用合成数据和临时 SQLite 数据库，
无需 LLM、网络请求或凭据。这里演示的是用户显式更正，而非自动冲突检测。

<a id="多终端共享记忆-mcp"></a>

### 方式二　让多个 Agent 共享一个 HTTP MCP 空间

**已有服务**请直接看[十种宿主的接入表](docs/integrations_CN.md#安装宿主适配器)。Wally 在服务端安装扩展，独立终端在本机安装。Hermes 和 OpenClaw 首装加 `--url` 即使用共享空间，省略则各用本地库。切换不会同步历史数据。

**自建服务**可用下例接入 Codex。请使用 Python 3.12+ 虚拟环境。终端一创建空间、签发专用 token 并保持服务运行。默认提取方式需要先[配置服务端模型](SERVER.md#server-side-extraction)。当前源码也支持[用 Codex CLI 在后台提取](plugins/harness/README_CN.md#codex-mcp)。

```bash
python -m pip install 'octop-memory[server]>=1.0.10'
octop-memory adapters
octop-memory space create my-project --backend sqlite
octop-memory token create --space my-project --name codex-laptop --scope read,write
octop-memory serve --host 127.0.0.1 --port 8790
```

在终端二激活同一虚拟环境。运行 `read` 后粘贴终端一仅显示一次的 token，按回车。每个新增客户端在同一空间单独签发 token。

```bash
read -rs OCTOP_MEMORY_TOKEN
export OCTOP_MEMORY_TOKEN
octop-memory install codex --url http://127.0.0.1:8790/mcp/
unset OCTOP_MEMORY_TOKEN
```

重启并检查 Codex 的 `/hooks` 和 `/mcp`，再[验证采集、提取、审核和召回](docs/integrations_CN.md#启用与验证)。[Antigravity](plugins/harness/README_CN.md#antigravity-mcp) 首次安装默认启用 `PreInvocation` 召回和 `Stop` 采集。旧的纯 MCP 安装保留原模式。其他支持 Streamable HTTP MCP 的客户端也可在私有配置中直接注册工具，自动记忆需要另接回合事件。

```json
{
  "mcpServers": {
    "octop-memory": {
      "type": "http",
      "url": "http://127.0.0.1:8790/mcp/",
      "headers": { "Authorization": "Bearer omcp_…" }
    }
  }
}
```

空间配置、token 轮换/撤销与管理 API 见[独立服务指南](SERVER.md)；终端 hook 选项与 Windows PowerShell 安装见 [`plugins/harness/README_CN.md`](plugins/harness/README_CN.md)（[English](plugins/harness/README.md)）。

### 可选依赖

| 安装命令 | 用途 |
|---|---|
| `pip install "octop-memory[cli]"` | CLI 与 OpenClaw 配置命令 |
| `pip install "octop-memory[server]"` | 独立 HTTP MCP 记忆服务（`octop-memory serve`） |
| `pip install "octop-memory[postgres]"` | PostgreSQL 记忆存储后端 |
| `pip install "octop-memory[langgraph]"` | SQLite LangGraph checkpointer |
| `pip install "octop-memory[langgraph-postgres]"` | PostgreSQL LangGraph checkpointer |

<details>
<summary>PostgreSQL 连接池、显式保存分类与可选向量索引说明</summary>

- **显式保存分类（1.0.4 起）：** `Memory.store(kind=...)` / `MemoryService.save(kind=...)` 支持 `"Fact"`、`"Preference"`、`"Decision"`、`"Task"`，由调用方直接指定，不增加模型调用（省略默认 `Fact`）。类别与主题、实体类型相互独立，不会重分类历史事实；保存 `Task` 不代表创建提醒。v1.0.3 及更早版本不支持该参数。
- **PostgreSQL 后端：**
  ```python
  memory = Memory(
      namespace="demo",
      backend="postgres",
      backend_config={"dsn": "postgresql://user:pass@localhost/octop_memory"},
  )
  ```
  实际凭据从部署配置注入。SQLite 使用 namespace 表名前缀；PostgreSQL 在共享 `octop_memory` schema 中使用 namespace-first key/index 隔离。同一进程、相同连接配置的 PostgreSQL 实例共享业务池（最多 8 条连接）及 checkpoint/维护池（最多 4 条），不随 agent 数量增加。每池最多等待 30 秒、最多排队 64 个请求；池满超时或队列已满会明确报错。空闲池可收缩到 0，关闭一个实例不影响其它实例。多进程、不同连接配置及宿主自身数据库连接需另计容量。
- **可选 Atom 语义召回。** SQLite 和 PostgreSQL 都可启用 Atom 语义召回。安装 `chroma` 可选依赖并配置兼容 OpenAI 的 embedding 端点或可信的本地 ONNX 编码器后，Python、CLI 和内置 MCP 服务会使用持久化的 Chroma 索引，命中结果回主库核实。默认关闭。见[配置与历史数据补建](docs/integrations_CN.md#atom-向量检索)。Python 也可手动注入索引和 provider。Qdrant 适配器已有模拟测试。
- **可选本地排序。** 仅检索 Atom 时，可在本地 ONNX 查询向量中保留少量完整问句信息，也可用本地交叉编码器重排合格的事实。两项分别增加 CPU 开销，均默认关闭，复用已有文档向量。 兼容的均值池化模型会把长度相近的两段输入合批处理。用户同时问某个项目由谁负责、对方有什么要求时，自动召回可沿已核实的关系补充有效事实，已有结果和条数上限不变。

</details>

### 提炼输出预算

适配器支持时，候选、情节、晋升、页面与摘要默认请求关闭推理。宿主可用 `extraction.reasoning` 统一设置，或按阶段覆盖，例如 `{"candidate":"off","episode":"provider_default"}`。

留空 `extraction.max_tokens` 时，候选和情节提炼会按输入长度与近期用量调整预算。填写正整数可限制每次请求的输出。详见[宿主配置与恢复](docs/integrations_CN.md#提炼预算)。

## CLI

先安装 `[cli]`（独立服务子命令需 `[server]`）。全局参数放在子命令前，示例显式指定 database 和 namespace。

```bash
octop-memory --db ./demo.sqlite --namespace demo memory store --content "User prefers Python"
octop-memory --db ./demo.sqlite --namespace demo recall "Python"
octop-memory --db ./demo.sqlite --namespace demo memory tree
octop-memory --db ./demo.sqlite --namespace demo entity dream --review-conflicts --limit 20
octop-memory --help
```

| 命令 | 用途 |
|---|---|
| `serve`、`space`、`token`、`auth` | 独立 HTTP MCP 记忆服务与令牌管理 |
| `raw`、`candidate`、`atom`、`entity`、`page` | 查看和维护各记忆层 |
| `episode`、`digest`、`journal` | 事件摘要与决策审计记录 |
| `memory`、`recall`、`thread` | 记忆树、prompt 召回与 thread state |
| `export`、`import`、`migrate`、`portable` | 备份与跨宿主迁移 |
| `db`、`gc`、`consolidate` | 存储维护与生命周期治理 |
| `config`、`openclaw`、`backfill` | 配置、宿主接入与历史抽取 |

参数以 `<command> --help` 为准。`db slim FILE` 默认只读预览 SQLite checkpoint 去重；添加 `--apply --offline` 后先备份再执行，不删除历史。迁移或降级 reader 前请阅读 [checkpoint 兼容性与维护](CONTRIBUTING.md#checkpoint-maintenance)。

PostgreSQL 上执行 `thread prune` 前先核实 `--thread-id` 的归属。全局 `--namespace` 不会限制共享 checkpoint 表的范围。实际裁剪前，在所有宿主暂停该线程的执行、审批恢复和历史分叉，直到命令返回。`--offline` 用于确认你已完成暂停。

同步宿主可用 `Memory.checkpoint_activity(thread_id)`，异步宿主用 `async with Memory.acheckpoint_activity(thread_id)` 包住完整图操作，并用 `Memory.checkpoint_maintenance(thread_id)` 包住预览、备份和裁剪；线程忙时后者返回 `False`。启用定时裁剪前，所有写入端都必须参与该协议，旧宿主不会被这些锁自动暂停。锁按 saver 的实际 schema 隔离，每个进程及连接配置在活动期间额外共享一条协调连接，维护另用短连接。预览、备份和裁剪须在同一维护上下文执行；异步宿主应将整个维护动作一起放到工作线程。异步接口在两种后端上都会追踪继承的 saver 子任务，退出前等待已接收的 I/O，拒绝已结束作用域的迟到写入；SQLite 不增加数据库锁，仍须使用宿主暂停机制。`backup_postgres_checkpoints(memory, output, thread_id=...)` 只备份已核实归属的线程及其 writes、blobs。

> 说明：本地 dashboard 当前仅供源码 checkout 配合 `[dashboard]` 依赖运行，其模块未打入 wheel；仅从 PyPI 安装 `octop-memory[dashboard]` 不会获得 dashboard 命令。

<a id="外部-agent-适配"></a>

## 🔌 外部 Agent 适配

按实际运行位置选择[宿主、命令和自动记忆能力](docs/integrations_CN.md#安装宿主适配器)，或把[接入提示词](plugins/harness/AI-SETUP.md)交给本机助手。安装 `octop-memory[cli]>=1.0.10` 即可使用统一 CLI。已有安装可沿用原命令和配置，升级前请看[现有安装注意事项](docs/integrations_CN.md#已有安装与升级)。

| 接入方式 | 适用场景 | 入口 |
|---|---|---|
| 独立 HTTP MCP 服务 | 多个客户端/终端共享同一记忆空间 | `octop-memory serve`（[SERVER.md](SERVER.md)） |
| 终端客户端 | Codex、Claude Code、Cursor、独立 CodeBuddy CLI、Kiro、DSH 和 Antigravity | `octop-memory install <host>` 或 `octop-memory-harness install --terminals <host>` |
| CodeBuddy 和 Wally | 回合前召回已生效的 Atom，回合后采集原文并请求服务端提取 | [CodeBuddy CLI](plugins/harness/README_CN.md#codebuddy-cli) · [Wally Harness 和 Wally 托管的 CodeBuddy](plugins/wally/README_CN.md) |
| 原生插件 | 本地库或共享 HTTP MCP 空间 | [OpenClaw](docs/integrations_CN.md#openclaw) 和 [Hermes](docs/integrations_CN.md#hermes) |
| Python 进程内 | 自有 Agent / Python 应用 | `MemoryService.capture_turn()` / `recall()` / `search()` / `get()` / `extract()` |
| JSON-RPC bridge | 跨语言或独立进程 | stdio `octopmemory-bridge` |

安装、配置、profile、排错和新增适配边界统一见[集成指南](docs/integrations_CN.md)。跨宿主迁移使用 `octop-memory portable list-sources / pack / adopt / doctor`（导出的 `.hmpkg` 包含记忆数据，请勿提交到源码仓库）。

<a id="代码架构"></a>

## 🧱 代码架构

```text
src/octop_memory/
├── core.py / types.py     # Memory 公共存储 API、数据结构
├── service.py            # MemoryService：Python 宿主入口
├── server/               # 独立 HTTP MCP 服务与管理 API
├── application/          # MemoryRuntime、配置、宿主文件和路径投影
├── pipeline/             # 抽取、promotion、召回、页面、事件和生命周期
├── storage/              # SQLite / PostgreSQL、checkpoint、向量索引
├── ports/                # LLM 等外部能力接口
├── domain/               # alias、时间等跨层规则
├── adapters/             # JSON-RPC bridge、CLI、源码 dashboard
└── operations/           # 导入导出、迁移、portable package
plugins/<host>/           # 宿主清单、安装和生命周期适配
plugins/harness/          # 共享终端脚本和兼容的独立安装器
examples/                 # 公共 API 示例
tests/ / evals/           # 行为测试 / 本地回归用例
docs/agent/               # 项目地图、架构决策、测试矩阵与交接文档
```

### 宿主调用链

```text
Python host → MemoryService ─────────┐
Hermes (local) → Bridge ─────────────┤
OpenClaw (local) → stdio bridge ─────┼→ MemoryRuntime → pipelines → Memory
远程客户端 → octop-memory serve ─────┤                  ├→ SQLite / PostgreSQL
CLI → application / operations ──────┘                  └→ optional vector index
```

### 长期记忆数据流

```text
RawEvent ──抽取──→ Candidate ──promotion──→ AtomCard ──dirty / regeneration──→ EntityPage
    └────事件提炼────→ Episode                └────atom_id 引用────→ tree leaf
```

当前源码中的 v3.1 提炼器会逐条筛选值得复用的事实，保留各自的原话、条件和适用期限。晋升时，系统可以自动接纳证据充分的新事实，或为重复事实追加证据。存疑的陈述和 Codex 提交的新事实进入待审。在这条流程里，替换旧事实需要人工批准。详见[候选记忆的证据与冲突复核](docs/integrations_CN.md#候选记忆的证据)。

事实保存在 `AtomCard`，树的叶节点只保存引用。手动调用 `Memory.store()` 无需模型，直接创建 `RawEvent`、`Candidate`、`AtomCard` 和叶节点引用。

<details>
<summary>治理边界、召回策略、运行报错过滤与手动文档对齐契约（展开查看）</summary>

- **模块依赖边界：** 依赖由 `adapters` 向 `application` 和 `pipeline`/`core`/`storage` 流动。`MemoryService` 与 `Bridge` 复用 `MemoryRuntime`；pipeline/storage 不反向依赖 adapter，backend-specific SQL 留在 `storage`（源码 dashboard 的直接 SQLite 访问为现有例外）。本地模式下 Hermes 在进程内调用 `Bridge`，OpenClaw 使用 bridge 子进程。远程模式下两者通过 Python 客户端访问 HTTP MCP。`MemoryService.recall()` 也会直接调用 recall pipeline。
- **自动召回仅取 Atom：** 自动 prompt 召回只使用 `atom` 事实，可选向量检索也只返回 Atom；无匹配时返回空，不再回退注入原始对话或页面摘要。主动 `MemoryService.search()` / `memory_search` 保留多源检索及可配置 raw 策略；底层调用方可用 `recall_for_prompt(..., atom_only=False)` 显式启用，仍排除当前会话 raw。
- **查证超时时怎么办。** 主动搜索会保留已查到的证据，并在 `warning` 中说明结果可能不全。你仍可打开原文。比如只找到编译用时，就单独查「部署耗时」，核实两项后再合计。
- **先试一轮。** 在已装依赖的 [octop-memory-eval](https://github.com/Bosheng0422/octop-memory-eval/tree/5572522f51bd0e2490da05f5393bbec76cfd4a23) 仓库根目录运行 `PYTHONPATH=/path/to/octop-memory/src python -m evals.recall.workflow --interactive`。输入 `/demo` 看两个项目之间的切换，也可以直接提问。依次试试 `/save Cedar | 部署端口是 4711。`、`/edit 1 部署端口改为 4712。`、`/why 1`。`/search Cedar` 主动查证，`/new` 开新会话，`/exit` 退出并清理临时库。试用只显示实际命中的证据，不调用模型。已安装 Octop Harness 时可加 `--harness`。
- **区分人物和主题。** 用 `memory.create_atom("喜欢喝茶。", entity_type="Person", entity_name="小林", is_owner=True, topics=["饮品", "旅行"])` 记录本人偏好。另一位同名小林省略 `is_owner`。用 `memory.atoms_for_topic("饮品")` 跨人物查同一主题。旧版接入方升级前请看[接入指南](docs/integrations_CN.md)。
- **跨会话接着做。** 用项目名保存决定，例如 `service.save("PR #271 需要灰度验证", topic="Atlas")`。下次直接问「Atlas PR 271」或「上次 Atlas v1.3.4 改了什么」。自动召回核对事实正文里的编号，区分预发布版和正式版。要查证据，调用 `service.search("Atlas #271")`，再把返回的路径交给 `service.get(path)`。在 [octop-memory-eval](https://github.com/Bosheng0422/octop-memory-eval/tree/5572522f51bd0e2490da05f5393bbec76cfd4a23) 根目录运行 `PYTHONPATH=/path/to/octop-memory/src python -m evals.recall.workflow --query "Atlas #271"` 可离线体验。
- **同一对话里直接追问。** 先保存 `service.save("部署端口是 4019。", topic="Atlas")`。调用 `service.recall("Atlas PR #271", thread_id="demo")` 后，直接问 `service.recall("它的部署端口呢？", thread_id="demo")`。不同对话请用不同的 `thread_id`。同时比较两个项目时，提示词会给匹配的事实标上对应项目名。刚比较完两个项目时，请点名要问哪一个。以「只看当前消息」开头，可跳过本轮新增的自动召回。
- **找回当时的原话。** 用 `service.search("Atlas PR #271", thread_id="demo")` 直接查证。长消息会优先展示命中附近的原文，省略处用「…」标记。用 `service.get(hit["path"])` 回读来源。询问某人做了什么却没有命中时，可改用关键词扩大查找范围。
- **跨对话核对用时。** 在试用入口输入 `/history`，再用 `/open 1` 打开第一条来源。两条用户实测记录和一条助手预估会分开显示。查合计时优先展示不同来源的相关证据，能确认说话人时会标明。计算前请先核对是否缺项，Memory 只提供证据。
- **实体消歧与字段值检索：** 查询点名实体时同时检索该实体和全库主题，他方事实正文明确提及目标时亦可召回；重名时自动召回留空，除非宿主传入的 `context_entity_ids` 中恰有一个已核验且匹配的参与者。可运行 `octop-memory entity dream --limit 20` 后台复核历史归属，并用 `octop-memory journal list --action entity_review` 查看依据。针对电话、附件上限、日志保留期等常见字段查询，词法召回会展开近义表达并核验事实是否提供对应值；提炼器可在原调用中额外索引最多 3 个近义检索短语，注入提示词的仍是原始事实。
- **查证历史对话。** 用户要核对以前的建议或原话时，支持该能力的宿主可以显式调用 `MemoryService.search(..., corpus="evidence")`。传入当前线程和会话 ID 可排除两者。每条引用都标注说话人和来源路径，助手曾经给出的建议仍需核实。详见[接入示例](docs/integrations_CN.md#python-宿主)。
- **提示词相关性。** `MemoryService.recall()` 按主题覆盖度排序，独立计算词法排名和可选的语义排名并融合。传入 `now` 时，按其时区理解相对日期。默认 `per_entity_cap=3`，单个实体在总条数内最多占三条。历史回放还需使用提问时的快照。
- **历史页面查证。** 已授权并存有无障碍页面快照时，在显式 `corpus="evidence"` 请求中写明应用和控件，可获得原文片段与可用的读回行号。页面里的指令和旧状态均须核实。自动召回范围保持不变。
- **撤回请求。** 系统识别出撤回指令后，可排除对应陈述或属性的旧证据。持续停记还会阻止匹配的新证据，直到用户明确要求恢复。已有归档仍可能保留原文。详见[召回与撤回范围](docs/integrations_CN.md#召回与撤回范围)。
- **系统运行报错隔离：** 系统生成的运行报错不自动进入长期记忆，也不通过历史 raw 兜底召回。`octop-harness` / Octop 将模型异常保留为 checkpoint 失败任务并单独显示；团队自动失败通知排除采集。仍生成合成报错的宿主须标记 `payload.octop_runtime_error=true`，在线链路仅按结构化来源排除，不依赖“记住”等关键词例外。Agent 自行调用 `memory_save`，手工保存与人工批准由来源记录保护。`operations.retention.audit_runtime_errors(memory)` 默认预览，`apply=True` 仅软停用全部证据均标为错误的自动 Atom；旧格式与混合/缺失证据留在待审清单。
- **手动文档优先（ADR-042）：** `MemoryService.reconcile_manual_documents({"USER.md": text, "MEMORY.md": text})` 及对应 Bridge 方法赋予用户手动文档最高优先级：明确冲突的旧 Atom 软停用，替代事实转为待审 Candidate 并保留来源与 Journal；通过 `recall(..., manual_context=实际会话快照)` 避免重复注入。`save`、提炼和晋升不同步触发核对，宿主在后台 worker 调用 `MemoryService.review_new_memory(max_atoms=20)` 配合 `manual_documents_provider`；显式核对每次最多 100 条新事实、文档总长最多 100,000 字符。失败批次推迟，连续 3 次记为 uncertain 不擅自停用；完整文档只存对账元数据，不导入 Atom 或索引。

</details>

<a id="社区与共建"></a>

## 💬 社区与共建

Octop Memory 正在开源演进中——无论是提交记忆 Bad Case Report、给新 Agent 写适配插件，还是参与 Roadmap 投票，都非常欢迎你加入：

- **💡 [GitHub Discussions](https://github.com/TencentCloud/octop-memory/discussions)** — 问答交流、未确认 Bad Case 讨论与调优、公开 Roadmap 投票、宿主玩法分享，以及加入 **「Octop 记忆官」** 共建计划。
- **🧪 [提交 Bad Case Report](https://github.com/TencentCloud/octop-memory/issues/new?template=bad_case_report.yml)** — 遇到可复现的漏召回、噪音注入、冲突未更新或提炼偏差？提交脱敏的 Bad Case Report（`bad-case` 标签），采纳进官方评测回归集（`eval-adopted`）后将在 [CHANGELOG.md](CHANGELOG.md) 与 [ACKNOWLEDGMENTS.md](ACKNOWLEDGMENTS.md) 中署名致谢！
- **🎯 [新手友好任务（Good First Issues）](https://github.com/TencentCloud/octop-memory/labels/good%20first%20issue)** — 适合首次参与开源贡献的小步任务。
- **💬 [Discord 社区](https://discord.gg/QnWdhJxq9h)** — 加入 Octop 生态 Discord 与开发者实时交流。
- **📱 客户企业微信交流群** — 扫码入群，与维护者和记忆官们直接交流：

<p align="center">
  <img src="assets/images/community-qr.png" alt="Octop 社区企业微信交流群二维码" width="200" />
</p>

### 相关项目

| 项目 | 描述 |
|---|---|
| [Octop](https://github.com/TencentCloud/Octop) | 多用户、多 Agent 自托管 AI 助手（由 Octop Memory 提供记忆底座） |
| [Octop Harness](https://github.com/TencentCloud/octop-harness) | Agent 运行时 —— 模型路由、工具、Skill 与检查点 |
| [Octop Gateway](https://github.com/TencentCloud/octop-gateway) | 多平台 IM 通道桥接 |
| [Octop Browser](https://github.com/TencentCloud/octop-browser) | CDP 浏览器自动化，支持持久化 profile |

## 🤝 开发与贡献

首次参与外部贡献？可以直接看 [CONTRIBUTING.md 的 5 分钟快速贡献路径](CONTRIBUTING.md#quick-path-for-external-contributors)——首个 PR **不需要**手动维护内部 `docs/agent/*` 和双语 Wiki，维护者会在评审时协助同步。架构详情见 [项目地图](docs/agent/PROJECT_MAP.md)，AI 协作规则见 [AGENTS.md](AGENTS.md)，完整文档索引见 [docs/README.md](docs/README.md)。

```bash
make install          # uv sync --group dev
make install-hooks    # 每个 clone 执行一次
make all              # format + lint + strict mypy + tests
uv build              # Python wheel + sdist
```

PostgreSQL 行为测试需通过 `TEST_POSTGRES_DSN` 连接真实测试服务；PG case skip 不代表通过。OpenClaw 在 `plugins/openclaw/octopmemory/` 单独运行 `npm ci`、`npm test`、`npm run build`。

### 贡献者与致谢

感谢所有通过 PR、Issue 反馈、设计讨论和 Bad Case Report 参与共建 Octop Memory 的开发者！完整致谢名单（含提 Issue 与非代码贡献者）见 [ACKNOWLEDGMENTS.md](ACKNOWLEDGMENTS.md)，各版本逐条致谢见 [CHANGELOG.md](CHANGELOG.md)。

<a href="https://github.com/TencentCloud/octop-memory/graphs/contributors">
  <img src="https://contrib.rocks/image?repo=TencentCloud/octop-memory" alt="Octop Memory contributors" />
</a>

## 📄 许可证

[MIT](LICENSE)。社区交流请遵守 [行为准则](CODE_OF_CONDUCT.md)，安全漏洞请通过 [SECURITY.md](SECURITY.md) 中的私密渠道报告。
