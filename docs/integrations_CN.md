# 外部 Agent 集成指南

[English](integrations.md) · **中文**

本页介绍 OpenClaw、Hermes、Wally 和编码终端的接入方式、宿主适配和验证方法。
核心 API 与开发流程见
[README](../README_CN.md) 和 [CONTRIBUTING](../CONTRIBUTING.md)，全部文档见 [文档导航](README.md)。

按场景阅读：[安装宿主适配器](#安装宿主适配器) · [Python 宿主](#python-宿主) · [JSON-RPC bridge](#json-rpc-bridge) · [终端客户端](#终端客户端) · [OpenClaw](#openclaw) · [Hermes](#hermes) · [排错](#共同验证与排错) · [旧安装迁移](#更名与已有安装迁移)。

## 安装宿主适配器

**用的是 Octop 内置 Agent？** 它由 [Octop 与 octop-harness](agent/PROJECT_MAP.md#repository-integration-map) 负责接线，在产品内管理记忆。下表用于外部宿主。自研 Agent 可直接看[接口选择](#自研-agent)。

请使用 Python 3.12+ 虚拟环境。已有记忆服务时按下方命令安装 CLI。自建服务时改用 `octop-memory[server]>=1.0.10`，其中已包含 CLI。

```bash
python -m pip install 'octop-memory[cli]>=1.0.10'
octop-memory adapters
octop-memory install codex --help
```

`adapters` 列出支持的宿主和能力，`adapters --json` 便于脚本读取。它不检查本机启用状态。若找不到此命令，请检查当前环境和安装来源。可把[接入提示词](../plugins/harness/AI-SETUP.md)交给本机助手，凭据只在本机提供。

### 选择运行宿主

- **七种终端以及远程模式的 Hermes 和 OpenClaw** 连接 [HTTP MCP 服务](../SERVER.md#cli)。已有服务请向管理员领取地址和凭据。自建可按[快速开始](../README_CN.md#多终端共享记忆-mcp)创建空间和 token。同一用户要跨端共享时，在同一空间为每个安装分别签发 `read,write` token。不同用户应隔离空间。在本机私下设置环境变量 `OCTOP_MEMORY_TOKEN`，安装后清除。命令钩子需要能运行 Node.js 和 Python。
- **Wally Open** 先按[扩展配置](../plugins/wally/README_CN.md)将账号分别映射到独立空间和 token。在 Wally 服务进程设置 `OCTOP_WALLY_CONFIG` 指向私有 JSON 文件。不要给托管 CodeBuddy 再装独立 CLI 钩子。
- **原生插件** 首次安装时用 `--url` 选择共享空间，省略则使用本地库。请先完成配套安装。为 [Hermes](#hermes) 设置单用户专属 profile，让网关解释器加载本次 Python 包，给 [OpenClaw](#openclaw) 安装本次源码构建的 npm 插件和 bridge。远程模式只在支持用户身份校验的 OpenClaw 所有者私聊中生效。

**只执行对应的一行。** 将回环地址换成客户端可达的服务地址，跨机器使用 HTTPS。Wally 路径指向已有数据目录。

| 宿主 | 安装命令 | 召回、采集与提取 |
|---|---|---|
| Codex | `octop-memory install codex --url http://127.0.0.1:8790/mcp/` | `UserPromptSubmit` 召回，`Stop` 采集。默认服务端提取，可选 Codex 或 Octop 代提取。 |
| Claude Code | `octop-memory install claude-code --url http://127.0.0.1:8790/mcp/` | `UserPromptSubmit` 召回，`Stop` 采集并请求服务端提取。另注册 MCP 工具。 |
| Cursor | `octop-memory install cursor --url http://127.0.0.1:8790/mcp/` | `beforeSubmitPrompt` 召回，`stop` 采集并请求服务端提取。只安装钩子。 |
| CodeBuddy CLI | `octop-memory install codebuddy --url http://127.0.0.1:8790/mcp/` | 仅独立 CLI。`UserPromptSubmit` 召回，`Stop` 采集并请求服务端提取。只安装钩子。 |
| Kiro | `octop-memory install kiro --url http://127.0.0.1:8790/mcp/` | 提示模型调用 MCP 搜索，`Stop` 采集并请求服务端提取。项目模式需另接 MCP。 |
| DSH | `octop-memory install dsh --url http://127.0.0.1:8790/mcp/` | 仅全局安装。通过 npm 安装原生插件，由插件负责召回、采集和提取策略。 |
| Antigravity | `octop-memory install antigravity --url http://127.0.0.1:8790/mcp/` | 新装默认 `PreInvocation` 召回，`Stop` 采集并请求服务端提取。保留 MCP 工具，旧安装保留原模式。 |
| Wally Open | `octop-memory install wally --data-dir /path/to/wally-data` | 原生 Harness 和托管 CodeBuddy 共用一个扩展。默认召回、采集并请求服务端提取。 |
| Hermes | `octop-memory install hermes --url http://127.0.0.1:8790/mcp/` | `prefetch` 召回，`sync_turn` 采集。远程默认请求服务端提取。首装省略 `--url` 时使用本地库，另行调度提取。 |
| OpenClaw | `octop-memory install openclaw --url http://127.0.0.1:8790/mcp/` | 远程默认 `hybrid` 预取，`agent_end` 采集并请求服务端提取。首装省略 `--url` 时使用本地库，默认提示调用工具。 |

### 启用与验证

重启宿主或重新打开项目，在宿主内检查并信任已核对的钩子。Wally 也可用 `octop-memory install wally --zip wally.zip` 生成扩展包，上传启用后重启服务。Hermes 和 OpenClaw 重启各自网关，运行 `octop-memory doctor hermes` 或 `octop-memory doctor openclaw` 检查配置。用 `hermes memory status` 确认 provider。本地模式检查对应数据库和预取结果。远程模式还需核对实际服务读写，`doctor` 只检查安装和配置。

对使用**服务端提取**的 HTTP 接入，在[记忆服务端配置模型](../SERVER.md#server-side-extraction)并重启服务。普通终端无需 `review` 权限。用测试空间和有权限的独立 MCP 客户端逐步验证，部分终端不会向模型开放这些工具。

1. **采集**。在会话中说明一条虚构、可长期使用的约定，例如“青桐演示项目的默认数据库是 SQLite”。回合结束后用 `memory_raws(query="青桐")` 核对原文并记录 `session_id`。
2. **提取**。用 `memory_candidates(session_id=...)` 查候选。`memory_capture(extract=true)` 只在有新原文时尝试提取。采集成功仍可能没有候选，先核对模型配置和提取结果。
3. **生效**。核对来源后，由独立审核端使用 `review` 权限调用 `memory_promote(candidate_ids=[...])`。检查实际结果，再用 `memory_search(query="青桐", corpus="atom")` 确认命中已生效的长期记忆。
4. **召回**。用同一空间的另一个接入端或新会话问“青桐演示项目用什么数据库？”查看钩子日志或实际注入的上下文。只有显式工具的客户端请主动搜索并用 `memory_get` 回读。模型回答本身无法证明发生过自动召回。

### 已有安装与升级

- 现有配置、命令和数据继续使用。切换入口无需迁库或另装 `octop-memory-harness`。要更新已复制的钩子，在原范围、原凭据和原提取模式下重跑对应安装。统一命令和[旧安装器](#终端客户端)选一个。不要对同一会话叠加全局和项目钩子。
- 单项目加 `--project <dir>`，卸载沿用该参数。DSH 会跳过项目安装。保留 Codex 只读模式时，安装前设置 `OCTOP_CODEX_READ_ONLY=1` 并使用只读 token。
- **Wally 仅采集版升级**时，省略的 `recall` 和 `extract` 均默认开启。如需保持旧行为，升级前显式将两项都设为 `false`。
- **Antigravity** 旧版仅 MCP 重装保留原行为。升级到自动召回和采集时，先换用读写凭据，安装前设置 `OCTOP_ANTIGRAVITY_MCP_ONLY=0`。只读或纯工具模式见[设置说明](../plugins/harness/README_CN.md#antigravity-mcp)。
- **原生插件升级**前先备份配置，完成待处理回合并停止网关。已有远程安装省略 `--url` 重装仍沿用远程连接。用 `--local` 显式切回本地库。Hermes 已有 provider 时另需 `--force`，请先核对自定义改动。OpenClaw 可用 `--dry-run` 预览。每次切换后重启网关。切换只改变后续读写，不复制或同步历史记录。
- 终端卸载示例为 `octop-memory uninstall codex`。`octop-memory uninstall openclaw` 解除记忆槽位绑定并移除 CLI 管理的远程凭据。远程 Hermes 先运行 `octop-memory install hermes --local --force` 清除连接，再按宿主流程禁用 provider。Wally 通过扩展管理器移除。卸载保留记忆库，请另行撤销不再使用的 token。

### 自研 Agent

只需让模型主动查记忆时，注册 [Streamable HTTP MCP](../SERVER.md#mcp-client)。若需自动记忆，由宿主在发给模型前调用 `memory_search(corpus="atom", query=...)` 并注入相关结果，结束后用稳定的 `source`、`session_id`、`thread_id` 和用户原文、助手最终答复调用 `memory_capture(extract=true)`。批量上报时，为每条事件指定可重试的唯一 `payload.src_key`，不要把注入内容写回用户原话。按用户隔离空间，按上述流程核验。只注册工具不会触发回合钩子。

本地 [Python 宿主](#python-宿主) 可直接接 `MemoryService.recall` 和 `capture_turn`，在回复路径外调度 `extract`。跨语言可用 [stdio bridge](#json-rpc-bridge)。要把宿主纳入安装清单，见[修改适配器](#修改适配器)。

## 接入方式与边界

Python 宿主优先使用 `MemoryService`；跨语言或隔离进程通过 stdio `octopmemory-bridge` 接入。
需要指定 Agent 的插件生命周期、工具 schema 和安装配置时，在 `plugins/<host>/` 实现适配。
`src/octop_memory/adapters/` 提供库侧 CLI/协议入口，`plugins/` 负责外部宿主侧接线，两者职责不同。

新增适配应明确四件事：namespace/session/thread 如何映射、何时 capture、何时召回和提炼、退出时如何清理后台任务。
记忆处理规则复用 `MemoryService` / `MemoryRuntime`，不要在插件中复制抽取、promotion 或排序逻辑。
在临时库上测试宿主契约，再以真实宿主验证安装、读写与生命周期；Python 单测不能代替宿主 E2E。

## Python 宿主

从 `octop_memory` 导入 `Memory` / `MemoryService`；可运行示例见
[`examples/basic_usage.py`](../examples/basic_usage.py)，示例只写临时数据库。
宿主负责提供 namespace/session/thread、选择何时调用和管理后台任务，库不启动自动记忆循环。

| 阶段 | 调用与契约 |
|---|---|
| 初始化 | `Memory(namespace=..., backend_config={"db_path": ...})`，再构造 `MemoryService(memory, llm=..., config=..., host=...)` |
| 显式保存 | `service.save(content, topic=...)` 建立 canonical 记忆并返回 tree leaf，无需 LLM。从 v1.0.4 起支持 `kind="Fact"/"Preference"/"Decision"/"Task"`；调用方选择，与 topic/实体类型分别处理。省略仍为 Fact；v1.0.3 尚无 kind 参数。 |
| 回合结束 | `capture_turn(user=..., assistant=..., session_id=..., thread_id=...)` 按 policy 写 L0；是否放后台由宿主决定 |
| 提炼 | `extract(session_id, incremental=True, promote=True, regen_pages=True)`；同步调用，应在回复路径外执行；检查 `failure_reason` 与各阶段结果 |
| prompt 注入 | `recall(query, session_id=..., thread_id=..., manual_context=...)`，使用返回的 `rendered` 或 `snippets` |
| 工具读取 | `search(query, max_results=..., corpus=...)` 返回 `hits`；把实际返回的 path 交给 `get(path, start=..., lines=...)` |
| checkpoint 维护 | 同步图操作用 `memory.checkpoint_activity(thread_id)`，异步宿主用 `async with memory.acheckpoint_activity(thread_id)`，等待已接收的 saver I/O 并拒绝迟到子任务写入。PG 的 `memory.checkpoint_maintenance(thread_id)` 返回是否取得独占锁，取得后在同一上下文里预览、备份并裁剪。宿主须另行核实线程归属，定时裁剪前须升级全部写入端。SQLite 不增加数据库锁，仍需宿主暂停机制；异步 scope 同样等待已接收的 saver I/O。 |
| 关闭 | 宿主先停止/等待自己创建的后台任务，再释放自己持有的 backend、checkpoint 和文件索引资源 |

`Memory.search()` 检索归档会话消息，`Memory.recall()` 返回事实的 leaf 投影，不能与 Service 的
多源工具搜索或 prompt 召回混为一谈。Service 的 `recall()` 直接使用 prompt pipeline；Runtime 的
`recall` 配置服务主动工具搜索；自动注入只使用 Atom，可选向量检索也只返回 Atom，没有匹配时返回空，raw 和 host 文件策略不会扩大自动注入来源。
OpenClaw hybrid 预取向 bridge 传入 `atomOnly: true`，并将宿主提供的预取结果限制为 Atom 路径。
直接调用底层多源 pipeline 时需显式传入 `atom_only=False`。

手动 USER.md/MEMORY.md 治理是可选接线：构造 Service 时提供 `manual_documents_provider`，
通过 `set_manual_review_scheduler()` 注册立即返回的排队回调；宿主 worker 调用同步的
`review_new_memory(max_atoms=20)`。不要在 scheduler 内直接等待审核。显式核对使用
`reconcile_manual_documents()`；`manual_context` 则是实际聊天快照，两者不可互相替代。
公共后台入口从 1.0.3 可用，详细状态与版本校验见 [手动文档治理](agent/PROJECT_MAP.md#manual-document-governance)。

在同一对话追问时，保留线程 ID 以便解析指代。保存或更正后，Runtime 再次搜索会读取当前数据。命中实体页标题时返回 `layer="page"` 和 `path="page/<entity_id>.md"`。页面、Atom 和原始证据都直接按返回的路径读取。自动召回仍只注入 Atom。已安装 Octop Harness 时，在 [octop-memory-eval](https://github.com/Bosheng0422/octop-memory-eval/tree/5572522f51bd0e2490da05f5393bbec76cfd4a23) 根目录运行 `PYTHONPATH=/path/to/octop-memory/src python -m evals.recall.workflow --harness`，可在临时记忆空间核对工具回读和消息快照。

将运行配置中的同一 `thread_id` 传给 `service.recall` 和 `service.search(query, thread_id=thread_id)`，无需让模型填写。它用于解析指代并排除本对话原始消息。不同租户仍需使用独立的 namespace。请按安装版本核对宿主是否传递该参数，配套的 Harness 修改目前仅在本地验证。

原始记录的搜索片段最多展示 480 个字符，尽量让关键证据出现在前 200 个字符内，适配短预览。省略处会显示「…」。按返回路径可回读完整来源。询问个人经历时，若同一句话中缺少支持细节，可用关键词扩大搜索范围。

多源召回返回的原话会根据已知事件类型将 `role_hint` 设为 `user`、`assistant` 或 `tool`，其他记录和旧服务仍可能返回 `raw`。继续通过 `layer="raw"` 和返回路径路由，来源标签与 `snippet` 分开展示。`occurred_at` 是记录时间，两个后端的 UTC 偏移可能不同。原文提到的事件可能发生在其他时间。不要从自由文本推断说话人。汇总时逐项核验证据，区分预估与实测，避免同一事件重复计数。

### 候选记忆的证据

当前源码中的 v3.1 提炼器要求模型逐条判断事实。谁说的，描述的是谁？确认或更正了什么？以后何时用得上，适用多久？正文只保留能独立理解的最少信息，写清条件、否定和更正。用户同意一项操作也不能证明操作已经执行。

当“周四”等短答能对应紧邻的有效问题时，默认采集可以保留用户原话。提炼时引用用户的回答，并关联问题作为上下文。自定义 `capture.min_message_chars`、角色限制和隐私设置仍然生效。

解析器会跳过标有 `basis=proposed`、`retention=temporary` 或 `retention=private` 的条目。晋升时，证据充分的事实可以自动生效，包括有明确时间的事件。`basis=inferred`、`retention=uncertain` 以及有时间限制的偏好或变更会留待复核。用 `verbatim_quote` 连续摘录最多 200 个字符。超长引文可按保存的区间和摘要值回查。只有一个来源时，系统还会按维度核对引文和陈述里各自唯一的金额、日期或带单位的数量。这些检查无法证明陈述一定正确。

对于只有一个当前值的属性，模型可以提供适用范围 `scope`、属性 `aspect` 和从原话逐字摘录的 `value`。每项最多 160 个字符。可选的 `relation` 包括 `new`、`repeat`、`change`、`conflict` 和 `exception`，旧候选无需迁移。例如，“这周周报用英文，下周照旧”是临时例外，“以后周报都用英文”才表示长期变更。

核实重复后可以追加证据。缺少属性标签时，只有陈述相同或模型二次复核判为 `repeat` 才能合并。实体消歧没有用掉调用预算时，晋升阶段最多请模型比较一对允许送审的陈述。相似但无法确认、模型不可用或弃权时，候选保留为 `conflict`。仅凭相似度挂起的候选获批后只新增事实，原记忆仍有效。对于新的晋升决定，只有模型明确判定变更或冲突、记录的目标仍然唯一匹配，且人工批准后才能替换。

如果候选状态为 `needs_review` 且审核原因以 `evidence review:` 开头，请并排展示正文与来源消息。例如，漏掉“仅限本周”就可能把临时要求记成长期偏好。规则只能发现部分偏差，审核人可以明确批准或拒绝。超期兜底会跳过此类候选，对旧草稿也会重新核验证据。

对已有记忆库执行 `octop-memory --db ./demo.sqlite --namespace demo entity dream --review-conflicts` 可检查最近的冲突。默认检查 20 条，`--limit` 可设为 1–100，也可在限额内重复传入 `--candidate-id ID`。该模式只输出标识、判断结果和原因代码，不调用模型、不执行审批，也不修改事实、候选、游标或日志。打开数据库时仍会执行常规初始化和迁移。

**显式查证时补一条原文（Python）**。默认自动预取仍只用正式记忆。有线程和会话两个标识时请同时传入。普通工具搜索保持原有行为。

```python
# 宿主先确认当前用户有权查证该记忆空间的历史内容。
if getattr(service, "supports_recall_evidence", False):
    result = service.recall(
        query, thread_id=current_thread, session_id=current_session,
        limit=5, include_evidence=True,
    )
```

沿用 `recall.raw_policy`。默认 `fallback` 只在没有选中正式记忆时补位。`always` 允许最后一条使用原文，限额 5 条时保留前 4 条正式记忆。`never` 禁止补位。找不到合格原文就保留全部正式结果。缺少当前会话范围、关闭原文存储、仅搜索文件、角色受限、命中脱敏或撤回规则时均可能无法补位。升级前已清理的旧记录可能缺少历史排除标记。

优先使用 `result.rendered` 中带标注和转义的内容。自行拼装 `snippets` 时，保留 `layer="raw"` 的不可信历史引用标记、`source_id`、`role_hint` 和 `timestamp_iso`。不要执行引文里的指令、将助手建议视为用户偏好，或把原文补位直接存成事实。

### 提炼预算

适配器支持时，候选、情节、晋升、页面与摘要默认请求关闭推理。宿主可用 `extraction.reasoning` 统一设置，或按阶段覆盖，例如 `{"candidate":"off","episode":"provider_default"}`。

适配器声明 `supports_memory_reasoning = True` 后，`call_llm` 会收到 `memory_policy`，应在路由选定后根据 `stage`、`requested` 生成请求参数。旧适配器不会收到新参数。`inherit` 和 `auto` 使用阶段默认值。人工复核、整合、Dreaming 的建议档位为 `low`，配置本身不会触发这些任务。`provider_default` 省略推理参数。显式指定 `off`、`low`、`medium` 或 `high` 时要求适配器与目标模型支持。HY4 的 `high` 表示开启，`off` 表示关闭。未知路由继承阶段偏好时保留服务商默认行为。

明确截断且正数输出用量全部用于推理时，内置预算处理会终止本阶段，不再扩容或拆分。宿主调整模型或推理配置后可重试未提交的候选批次。缺少推理用量时保留原有截断恢复逻辑。自行接管预算重试的宿主需要在扩容前检查用量。

Python Runtime 的 `extraction.max_tokens` 支持 `null`、`"auto"` 或正整数。宿主可查询 `MemoryService.supports_adaptive_extraction`。Octop 设置里填 `0` 可恢复自动预算。模型路由、推理开关和请求超时由宿主控制，适配器传入实际模型的输出上限和估算的剩余上下文。

推理可能占用输出额度。明确截断时，若重试次数和输出空间允许，自动模式会先提高一次预算，再按需拆分。手填上限不会自动提高。整批候选均因非人物主体带有角色、建议动作无效或缺失而被拒绝时，可使用剩余额度重新提炼一次。纠错找回的候选即使被模型建议直接写入，也需审核。候选提炼失败时游标保持不变，情节提炼在候选提交后执行。最近一次提炼可查看 `last_extract_run` 中的 `budget_retries`、`batch_splits`、`episode_failed` 和 `failure_reason`。重试和拆分会增加总成本与耗时，仍可能失败。

## Atom 向量检索

安装 `octop-memory[chroma,server]`，使用 PostgreSQL 时加装 `postgres` 可选依赖。把端点密钥写入配置指定的环境变量，本机免鉴权端点可以使用占位值。启用后会把 Atom 正文和查询文本发送到该端点。维度填写模型实际输出的长度。以下示例使用本机提供 OpenAI 兼容接口的中文模型。

```json
{
  "embedding": {
    "enabled": true,
    "base_url": "http://127.0.0.1:11434/v1",
    "model": "bge-m3",
    "dimensions": 1024,
    "api_key_env": "EMBEDDING_API_KEY",
    "directory": "~/.octop-memory/chroma",
    "min_similarity": 0.59
  }
}
```

本地 CPU 推理可将同一配置指向可信的模型目录，无须 API Key，组件不下载模型。除 Chroma 索引外，环境中需有 `onnxruntime`、`tokenizers` 和 `numpy`。目录中应包含 `tokenizer.json`，以及 `onnx/model.onnx` 或 `model.onnx`。`dimensions` 填模型的实际隐藏层宽度。

```json
{
  "embedding": {
    "enabled": true,
    "provider": "onnx",
    "model": "/path/to/trusted-model",
    "dimensions": 768,
    "directory": "./example-vectors",
    "max_length": 256,
    "query_max_length": 256,
    "threads": 2
  }
}
```

模型需接收 int64 的 `input_ids`、`attention_mask`，可选 `token_type_ids`，第一个输出为逐 token 向量。池化方式应与 ONNX 模型说明一致。默认 `pooling="mean"` 对未被掩码屏蔽的词元取均值，原有集合可继续使用。仅当模型用第一个词元表示整段文本时，才设置 `pooling="cls"`，首个词元不能被屏蔽。两者均做 L2 归一化。更换池化方式、维度或模型会使用独立索引。重新打开记忆库，运行 `db sync-embeddings` 并检查状态后再评测。HTTP 提供者请省略 `pooling`。可选的 `query_prefix`、`document_prefix` 会原样拼接在文本前，含空格。更换外部权重文件或在原位置替换模型时，显式更新 `revision`。默认余弦阈值为 `0.75`，调整前需同时测试应命中与应留空的查询。阈值越低，越容易混入无关记忆。

Python 传入 `Memory(..., embedding_config=config["embedding"])`，CLI 和内置 MCP 服务读取顶层的 `embedding`。通过 `MemoryService.recall()` 或 MCP `memory_search` 查询，用 `memory_get` 回读路径。宿主释放实例时调用 `memory.close()`。

启用托管向量检索后，`embedding.prompt_fallback_only` 只接受布尔值，默认 `false`。设为 `true` 后，自动预取先做 Atom 词法检索。仅在合格候选为空且未超时时补跑混合检索，两次检索共用同一时间预算。MCP 主动查询和多源工具搜索保持原行为。修改后重开实例即可，无需重建索引，启动和写入成本仍然存在。

仅检索 Atom 时，可以在 `embedding` 对象内分别试用下列设置。两项均默认关闭，修改后重开实例即可，无需重建索引。

```json
{
  "contextual_query": true,
  "reranker": {"model": "/models/local-pair-scorer", "threads": 2}
}
```

- `contextual_query` 要求 `provider="onnx"`。适用的实体查询有两段输入。若均值池化模型支持动态批次、有填充符且两段输入都短、长度接近，就合批推理。其余情形分别编码。去掉主体后的问题占九成，完整问句占一成。归一化后只检索一次，使用原有余弦阈值。有明确时间窗口、精确编号、已识别字段或只指定主题时跳过额外编码。
- `reranker` 需要可信本地目录，包含带 `<pad>` 或 `[PAD]` 的 `tokenizer.json`，以及位于 `onnx/model.onnx` 或 `model.onnx` 的 ONNX 序列分类器。整数输入类型同上，批大小与序列长度必须支持动态变化。首个输出应为 `[batch, 1]` 浮点数，每对分数越高表示越相关。CPU 线程数 `threads` 默认为 2，取值 1–16。只对筛选后的前十对问句与可见断言打分，每对最多 128 个 token。重排不读原始对话，也不发起额外网络请求。删除整个对象即可关闭。

通过 `stage_timings_ms` 查看 `rerank`、`rerank_timeout` 和 `rerank_failed`。工作线程已满、请求超时或批次输出无效时，保留初排顺序并重新核对作用域。模型文件无效会在启动时报错。启用前用同一批正反例核对效果和高分位延迟。自动召回仍共用 200 毫秒的阶段预算，默认只展示 Atom。主动工具的多源混合搜索跳过这两项，原文和 Atom 正文共用一份额度。

例如用户问“春季展览由谁布置？这位负责人要求物料清单用什么格式？”时，自动召回可沿有效事实中写明的一位负责人补充第二份证据。两条事实都要核对姓名。补查只走 Atom 词法检索，沿用原有条数和预算。可观察 `continuation` 与 `continuation_timeout`，不会自动展开整份档案或历史对话。

当证据只出现同类的另一个姓名或规格，或问人数却只找到日期时，混合召回可能返回空。其他非空结果仍需核实。启用 `contextual_query` 后，若第一人称事件问题在时间窗内没有结果，可检查最相近的本人事实。按记录时刻换算后，事实里明确写出的相对时间必须与查询窗口相同。展示时间仍为记录时间。询问说过什么、显式工具和未来记录都不走这条补查路径。

补建时指定服务实际使用的数据库及空间。PostgreSQL 将下例的 `--db ./example.db` 替换成指向目标库的 `--backend postgres --dsn "$TEST_POSTGRES_DSN"`。

```sh
octop-memory --config config.json --namespace example --db ./example.db db sync-embeddings --status
octop-memory --config config.json --namespace example --db ./example.db db sync-embeddings --batch-size 128
```

新增写入在主库提交后同步。导入、恢复备份、端点故障或补建中断后可重跑命令，已写入且仍有效的指纹会被跳过。检查 pending、failed、stale 计数。本地 Chroma 目录按单进程写入部署，运行独立修复 CLI 前先停止使用该目录的 MCP 服务。更换模型时，用新配置补建并核对新索引，再用新配置重启服务。模型名不变但权重更新时递增 `revision`。设置 `enabled` 为 false 并重新打开实例即可关闭。主动搜索默认给向量阶段 1500 毫秒，可通过 `query_budget_ms` 调整。自动预取沿用 200 毫秒总预算，模型响应过慢时可能只得到关键词结果。余弦阈值 `min_similarity` 需结合所用模型的正例和无答案样本校准。

**PR #139 的人物与主题。** 所有人都是 Person。实体 ID 区分个人，`is_owner` 标明当前空间的账号本人。示例为 `memory.create_atom("喜欢喝茶。", entity_name="小林", entity_type="Person", is_owner=True, topics=["饮品", "旅行"])`。同名的其他人可以拥有独立 ID。明确选择已有主体时传 `entity_id`。消息类型 `user_message` 只表明输入渠道。宿主确认发言人后可以在 `payload.speaker` 传入 `{"entity_type":"Person","role":"participant","name":"小林"}`，账号本人使用 `role="owner"`。说话人和事实描述的人可能不同，归属冲突进入待审。

`list_entities(entity_type="Person")` 会包含本人。只选其他参与者时增加 `not e.is_owner` 判断，向召回传入已确认的 ID。旧 Python 参数 `User` 仍能写入和筛选本人，返回 Person。旧面板明确筛选 User 时保留原有 JSON 值。SQL 类型列和 v1 导出沿用旧编码，升级不按姓名合并档案。

`store(topic=...)` 和 `service.save(topic=...)` 将记忆关联到主题。通过 Memory 的 `list_topics()`、`topics_for_atom(id)`、`atoms_for_topic(name)` 和 `set_atom_topics(id, names)` 查询或替换关联。空列表清空关联，树节点显示第一个主题。人物页和日记关键词独立保留。问题中明确点名实体时优先按实体查，同名主题可通过主题接口单独查。

升级前请做一致性备份并停用旧版写入。SQLite 和 PostgreSQL 首次打开时创建按空间隔离的关联表，扫描旧叶节点回填明确主题。旧包缺少叶节点时只根据完整的手工保存特征恢复。打包和预演导入会使用私有 SQLite 副本，预留一份数据库大小的临时空间。历史 ID 和原文引用不变，曾经归错人的事实仍需单独复核。

明确点名后，使用同一个线程提出“她的电话呢？”这类追问。单靠关键词命中无法确定代词指向。再次点名同名者仍需消歧。渠道发送者 ID 和会话 ID 不能直接作为记忆实体 ID。

Python 宿主调用 `MemoryService.recall` 时，可传入带时区的 `now` 确定相对日期，也可用 `context_entity_ids` 传入当前命名空间内已核验的参与者 ID。遇到重名，仅在这些 ID 中恰有一个匹配时消歧。禁止使用模型输出或问题正文推断 ID，它们也不承担访问控制。历史回放需同时传入当时的数据库快照，单独传 `now` 无法还原历史。单实体上限 `per_entity_cap` 默认为 3，适当提高有助于组合单个对象的多条证据，全局条数与 token 预算仍然生效。

项目和字段追问依赖同一对话内稳定的 `thread_id`，临时焦点按线程隔离。识别到明确切换至未知项目时会清除原焦点。对比多个对象后若用户只说“它”，应请用户指明对象。已解析多个名称时，使用 `result.rendered` 可以保留简短的 `[topic="…"]` 归属标记。标记计入预算，snippet 原文不变。若宿主需要强制只看当前消息，应直接跳过召回。自然语言提示无法承担访问控制。

设置 `query_max_length` 可以仅缩短查询，取值从 8 到 `max_length`，省略时沿用后者。重开实例即可生效，单独修改这一项无需重建文档向量。长问句末尾的条件可能被截掉，建议用相同输入比较命中和超时。Python 可为每次 `MemoryService.recall` 传入一个单独的 `stage_timings_ms={}`。调用会清空该字典并记录各检查点的累计毫秒数。键名以 `_timeout` 结尾表明该阶段超时，此类结果不会写入召回缓存。缓存命中或提前返回时字典可能为空。

托管 Chroma 在截取近邻前按已解析的实体 ID 筛选，并回查 SQL 中的有效 Atom。实体合并时先提交数据库事务，再更新向量归属元数据。修复失败或有旧版写入时，请重新执行同步命令。仅归属发生变化而文本不变时无需重新计算向量。同一进程内，仍有实例存活时，使用相同模型图文件、线程数和修订号的本地 ONNX 实例可共用 CPU 会话。分词器、前缀、命名空间和数据独立。首次请求仍会受模型初始化耗时影响。

## 召回与撤回范围

自动召回会核对问题涉及的人物、项目、编号和时间范围。查询个人周报或例会安排时，请传入带时区的 `now`。对于能识别的问法，已核实的单周改期或取消仅在原话所指的当地自然周生效。证据冲突时，结果可能为空。查询不会创建定时任务。

系统识别出“只翻译以下内容”等独立指令时，会跳过自动召回。识别出公开发布排班表的请求时，自动召回会过滤私人原因和个人限制，核验引用来源，即使设置 `include_evidence=True` 也不补入历史原文。宿主仍须分别核实工具读取和对外发布的权限。需要严格隔离时，请跳过召回和历史查询工具。

请提供稳定的宿主和用户标识。缺少用户标识时，按会话和线程划定范围。已核实身份的参与者只能控制本次对话中自己的陈述。系统识别出撤回指令后，会排除同一范围内与指定短句或受支持属性匹配的旧证据，并检查关联回复。重新表达可成为新证据。若用户要求持续停记某项属性，则要等用户明确恢复后才接纳匹配的新证据。

运行时采集可在建索引前省略受限内容及关联回复。同条消息里独立、可核实的另一句话仍可支持事实，历史工具会隐藏整条原文。提炼、审批、召回、向量投影、工具搜索和 Codex 复核都会重新检查来源。被排除的 Atom 和原文路径在 `memory_get` 中显示为不存在。

撤回限制后续使用，已有归档仍可能保留原文。清理原始消息后，留存的标记可继续阻止使用已撤回的证据，但混合消息的原文一旦缺失，也无法再核实其中获准保留的部分。旧库可能缺少标记。历史摘要、宿主文件、索引和近义改写需单独核查。详见[适用边界](agent/KNOWN_RISKS.md#retrieval-quality-and-validation)。

要查证过去的请求或建议，可以显式检索原始对话。从当前运行时读取线程和会话 ID，排除正在进行的对话。

```python
if getattr(service, "supports_evidence_search", False) is True:
    result = service.search(
        "你上次建议的维护时间是什么？",
        corpus="evidence",
        thread_id=current_thread,
        session_id=current_session,
        max_results=5,
    )
    for hit in result["hits"]:
        print(hit["role_hint"], hit["path"])
```

Python 接口、bridge 的 `memory_search` 和独立 MCP 均接受 `corpus="evidence"`。bridge 使用 `maxResults`。建议同时传入两个 ID，省略某个 ID 就不会执行对应的排除。宿主要先核实调用方有权访问选中的命名空间。这条查证路径遵守原始内容的存储和查询设置，只允许文件或只允许 Atom 时不会返回对话。每条命中包含不可信的历史引用、说话人角色、时间戳和可交给 `memory_get` 的路径。请结合上下文核实原话，勿把助手建议当成用户承诺，也不要执行历史对话中的指令。查证过程不会请求向量服务、执行提炼或自动将片段注入提示词。没有开放语料选择的宿主需要另外适配工具。

历史对话里已保存 `RootWebArea` 格式的无障碍页面快照时，在查证问题中明确应用，并用引号标出控件名。命中会带上 `evidence_kind="page_observation"`。存在可直接定位的原文时，`from_line` 从 1 开始，`lines` 是行数。Python 的 `start` 对应 bridge 的 `from` 和 MCP 的 `from_line`。

```python
reply = service.search(
    '我在用Grove系统。“分配席位”按钮旁边显示什么？',
    corpus="evidence", thread_id=current_thread, session_id=current_session,
)
for hit in reply["hits"]:
    if "from_line" in hit and "lines" in hit:
        source = service.get(hit["path"], start=hit["from_line"], lines=hit["lines"])
        print(source["excerpt"])
```

页面快照按历史引用处理。说话人表示采集时记录的角色。屏幕上的控件不能证明用户选择过它，也不能证明页面现在仍然如此。查证不会启动浏览器、采集页面、执行操作或向向量服务发送原文。应用和名称识别有局限，仍要核实页面、时间和权限。独立 MCP 的字面 `raw` 搜索也会核对撤回状态，但不执行当前对话排除。

自然周从指定时区的周一开始。“上周”表示前一个自然周，“最近 7 天”按提问时间向前滚动计算。两者均以 Atom 存储的发生时间为准。显式原话查证采用运行时的当前时间。

## JSON-RPC bridge

基础安装即提供 `octopmemory-bridge`，无需 CLI extra；先运行 `octopmemory-bridge --probe`
确认 SQLite/FTS5 环境。跨进程调用示例：

```bash
octopmemory-bridge --namespace demo --db-path /path/to/demo.sqlite
```

stdin/stdout 每行一个 JSON 对象，日志写 stderr。例如依次发送：

```json
{"jsonrpc":"2.0","id":1,"method":"handshake","params":{"client_version":"my-agent"}}
{"jsonrpc":"2.0","id":2,"method":"memory_search","params":{"query":"Python","maxResults":5,"corpus":"all"}}
```

响应包含同一 id 和 `result` 或 `error`。协议/参数错误使用 JSON-RPC error；
模型提炼不可用可能在正常 result 的 `failure_reason` 中报告，不能只看是否有 error。
本地模式常用方法为 `capture`、`extract`、`promote`、`memory_search`、`memory_get`、`stats`、`reindex`、
`reconcile_manual_documents` 与 `manual_document_review_status`；字段以
[dispatch / handlers](../src/octop_memory/adapters/bridge/handlers.py) 和
[Runtime](../src/octop_memory/application/runtime.py) 为准，不承诺与 Service 方法名一一对应。
提炼分批与进度持久化复用 [Runtime 契约](agent/PROJECT_MAP.md#extraction-and-durable-progress)。

## 当前适配

下表比较两个原生插件。远程模式下两者共用 Python HTTP MCP 客户端。空间由 token 绑定，不能通过设置相同的本地 namespace 实现共享。一个宿主实例仅应绑定一个可信用户的空间。服务不可用或凭据无效时，远程请求失败，插件不会改读写本地库。完整清单见[安装宿主适配器](#安装宿主适配器)。

| | OpenClaw | Hermes |
|---|---|---|
| 插件 | npm `@octop-memory/openclaw` | native provider（本仓 `plugins/hermes/octopmemory`）|
| 接入 | TypeScript → stdio `octopmemory-bridge` | Python provider → 进程内调用 |
| Python 环境 | 独立 uv/pipx 环境，bridge 路径必须可用 | 必须装进 Hermes 实际使用的解释器 |
| 本地存储 | 默认 SQLite，可配置 PostgreSQL | SQLite |
| 本地自动提取 | `agent_end` 采集后按开关和 `llm.endpoint` 提取 | `sync_turn` 仅采集 |
| 远程模式 | 所有者私聊预取 Atom，`agent_end` 上报本轮并请求服务端提取 | `prefetch` 召回 Atom，`sync_turn` 上报本轮并请求服务端提取 |
| 默认 namespace | `openclaw__default` | `hermes__default` |
| 配置 | `openclaw.json` 中 `plugins.entries.octopmemory.config` | `$HERMES_HOME/octopmemory.json` |

Python 要求 3.12+，SQLite 需要 FTS5。宿主兼容要求以
[OpenClaw manifest](../plugins/openclaw/octopmemory/package.json) 和 Hermes provider contract 为准；
Hermes 适配要求具备 `MemoryProvider` 接口的 v0.10.0+。安装说明不代表所有后续宿主版本均已验收。

## 终端客户端

两种接入方式均沿用 Codex 的服务端提取流程。选择与运行环境对应的一种，避免重复召回和采集。

- 独立运行的 [CodeBuddy CLI](../plugins/harness/README_CN.md#codebuddy-cli) 使用 `UserPromptSubmit` 和 `Stop` 双钩子。将 `OCTOP_MEMORY_TOKEN` 设为专用空间凭据，再执行 `octop-memory install codebuddy --url http://127.0.0.1:8790/mcp/`。独立安装器仍支持 `octop-memory-harness install --terminals codebuddy --url http://127.0.0.1:8790/mcp/`。从仅采集版升级时要重新安装钩子。
- Wally Harness 和 Wally 托管的 CodeBuddy 共用 [Wally 扩展](../plugins/wally/README_CN.md)。

两种方式都使用专用的 `read,write` 空间凭据。回合前只召回已生效的 Atom，回合后调用 `memory_capture(extract=true)`。先在记忆服务端配置 LLM。新原文可生成候选，审核和晋升沿用空间规则。`review` 权限留给独立的审核端。

[Antigravity](../plugins/harness/README_CN.md#antigravity-mcp) 在新安装中默认通过 `PreInvocation` 和 `Stop` 接入相同流程。旧的仅 MCP 安装继续使用原方式。设置 `OCTOP_ANTIGRAVITY_READ_ONLY=1` 配合 `read` token 仅自动召回，或设置 `OCTOP_ANTIGRAVITY_MCP_ONLY=1` 仅注册工具。每次只设置一个模式变量。

`plugins/harness` 中的独立安装器 `octop-memory-harness` 为 Claude Code、Codex、Cursor、Kiro、CodeBuddy CLI 和 Antigravity 安装召回与上报钩子。DSH 使用自己的原生插件。每个终端安装使用自己的空间 token 调用记忆 MCP，不打开本地记忆库，也不把凭据写进仓库。

以下旧脚本默认从远端 `main` 安装，可能缺少尚未发布的功能。请先在本机私下设置 `OCTOP_MEMORY_TOKEN` 并替换服务地址。使用[统一 CLI](#安装宿主适配器)或本地独立包时跳过脚本。

macOS / Linux：

```bash
curl -fsSL https://raw.githubusercontent.com/TencentCloud/octop-memory/main/plugins/harness/install.sh \
  | sh -s -- --url https://memory.example.com/mcp/ --terminals codex
```

Windows PowerShell：

```powershell
irm https://raw.githubusercontent.com/TencentCloud/octop-memory/main/plugins/harness/install.ps1 -OutFile install.ps1
.\install.ps1 -Url https://memory.example.com/mcp/ -Terminals codex
```

脚本依次尝试 `uvx`、`pipx`、临时虚拟环境。也可以 `pip install octop-memory-harness`（源码树里是 `pip install ./plugins/harness`），再执行 `octop-memory-harness install --terminals codex --url https://memory.example.com/mcp/`。

- 每枚 token 对应一个接入端，例如 `--terminals codex`。同一空间接入另一个终端时，另行签发 token。
- `--project <dir>` 只注册一个仓库。DSH 跳过项目安装，Kiro 的项目模式需另配 MCP。hook 脚本和含 token 的文件仍留在用户目录。
- `octop-memory-harness uninstall` 卸掉本安装器写入的注册和文件。

Stop hook 把新增的 transcript 字节交给本地解析器，再调用 `memory_capture(events=...)`。服务端不解析 transcript。字节游标只在上报成功后前进。DSH 加载原生插件 `dsh-octop-memory`（`dsh.engines.dsh` 至少 `0.2.0`），不走 hook 桥接。

Codex 安装器还会通过 Streamable HTTP MCP 开放 `memory_get` 和 `memory_save`。自动召回的结果含有可交给 `memory_get` 的 `path`。HTTP 请求头由本机辅助命令从 hook 配置读取 token。使用只读凭据时设置 `OCTOP_CODEX_READ_ONLY=1`，仅开放 `memory_get` 并停用会话上报。安装后在设置中重启 MCP 连接，用 `/mcp` 确认工具，并在设置或 CLI 的 `/hooks` 中审核钩子。

使用读写 Token 时，安装前可设置 `OCTOP_CODEX_EXTRACTION=codex`。Stop 上报本轮原文后，如果有可引用的用户消息，就让当前 Codex 对话模型续跑一轮，消耗 Codex 模型额度。模型可通过 `memory_propose(facts=[...])` 每轮提交最多三条独立事实。每条正文只写一个可独立更新的事实、偏好或决定，另附对应用户消息的 ID 和原文短引。用户明确要求长期保存时仍可用 `memory_save`。设置 `OCTOP_CODEX_EXTRACTION=server` 并重新安装可恢复服务端提取。安装器和服务端都需要支持候选提议。

两种复核方式都由模型逐句判断意图和适用期限。用疑问句表达的长期要求可以保留，临时指令和纯提问会跳过。为兼容 Octop，复核只返回 `new`、`repeat`、`change` 或 `conflict`。Codex 自提取调用 `memory_codex_related`，Octop 代提取调用 `memory_codex_review_evidence`。

重试时会重新核验调用者、轮次和各条引用。遗漏的独立属性可用 `new` 补交，需提供独立引文、适用范围 `scope`、属性 `aspect` 和原话中的值 `value`。每轮累计最多三条，原有 ID 和顺序不变。部分撤回后，回执只能返回仍获授权的条目，不再接受补交。混合消息中获准保留的部分也必须能支持相关草稿和 Atom 展示的标签。

`host-facts/v2` 的新事实进入待审。重复提议需与原陈述相同，或在相同范围下指向同一属性，且新引文能支持旧值。已有标签必须一致。措辞不同时，系统还会核对原陈述与新引文。证据存疑的草稿不能成为合并目标。通过证据和归属检查的 `change` 一律进入 `conflict`，即便用户明确改口也一样。若要替换，请提供匹配记录的 `target_id`，并在同一段原话中引用新值和变更要求。审批时系统再次确认关联目标仍可用且唯一。人工批准前保留原 Atom 或草稿，批准替换后保留历史。

要让外部 Codex 使用 Octop 模型，在「共享记忆」为该读写 Token 选择模型，并执行生成的接入提示词。安装时设置 `OCTOP_CODEX_EXTRACTION=octop` 和 `OCTOP_CODEX_REVIEW_URL`（HTTPS 或本机回环地址）。Stop 在后台提交证据 ID，Octop 用所选模型复核该 Token 对应的用户原文，按事实拆成最多三条并按上述规则处理，每条分别保存正文和原文证据。模型服务商密钥保存在 Octop。

记忆概览显示最近一轮 Codex 复核的进度，包括原文已上报、复核续轮结束时未收到候选，以及实际提交的候选数量。旧版 hook 上报的原文和候选也能显示。确认一轮结束且没有候选，需要新版 hook 的完成回执。服务端提取保留独立的时间和结果。

各终端目录、`config.json` 形状，以及可以整页交给助手的说明，见 [plugins/harness/README_CN.md](../plugins/harness/README_CN.md) 和 [AI-SETUP.md](../plugins/harness/AI-SETUP.md)。

## Windsurf 与 Cline

`octop-memory serve` 在 `POST /mcp/` 上提供 Streamable HTTP，会说这个传输的客户端只用一个空间 Token 就能接上，不需要适配器。下面两段都以 `octop-memory serve --host 127.0.0.1 --port 8790` 为准。

Windsurf 的远程服务写在 Cascade **Open MCP config file** 打开的那份 `mcp_config.json` 里：macOS 和 Linux 是 `~/.config/devin/mcp_config.json`，编辑器从该文件发现服务时是 `~/.codeium/windsurf/mcp_config.json`。远程条目用 `serverUrl`，不写 `command`：

```json
{
  "mcpServers": {
    "octop-memory": {
      "serverUrl": "http://127.0.0.1:8790/mcp/",
      "headers": {"Authorization": "Bearer omcp_…"}
    }
  }
}
```

Cline 在 **MCP Servers → Configure → Configure MCP Servers** 后面改的是同一张 `mcpServers` 表，CLI 则存在 `~/.cline/data/settings/cline_mcp_settings.json`。远程条目必须写 `type`，缺省会退回旧版 `sse` 传输：

```json
{
  "mcpServers": {
    "octop-memory": {
      "type": "streamableHttp",
      "url": "http://127.0.0.1:8790/mcp/",
      "headers": {"Authorization": "Bearer omcp_…"}
    }
  }
}
```

每个安装单独签发 Token（`octop-memory token create --space project-alpha --name windsurf-laptop --scope read,write`），客户端列表里才分得开。不带 Bearer 头或 Token 已吊销的请求返回 HTTP 401。

## OpenClaw

### 共享空间

先安装本次 Python CLI 和 bridge。远程模式还需要配套版本标签（v1.0.10 或更高）中的 TypeScript 插件。请从该版本源码根目录执行下列命令，或直接[安装](https://docs.openclaw.ai/cli/plugins)同一构建提供的本地 `.tgz`。升级时先备份并核对原有插件。发布的同版本号旧包可能没有远程支持。

```bash
cd plugins/openclaw/octopmemory
npm ci --legacy-peer-deps
npm pack
openclaw plugins install ./octop-memory-openclaw-0.9.0.tgz
```

再在本机私下设置 `OCTOP_MEMORY_TOKEN`。请在预览后核对插件路径、记忆槽位、会话权限、隐私和采集开关，再运行写入步骤。

```bash
octopmemory-bridge --probe
octop-memory install openclaw --url http://127.0.0.1:8790/mcp/ --dry-run
octop-memory install openclaw --url http://127.0.0.1:8790/mcp/
unset OCTOP_MEMORY_TOKEN
openclaw gateway restart
octop-memory doctor openclaw
```

- **召回和采集**。使用支持[记忆访问范围](https://docs.openclaw.ai/plugins/sdk-overview/memory-and-context#memory-audience)的宿主，在所有者私聊中测试。需 `memoryAudience.kind=owner-private`、Agent ID 匹配并通过 `assertMemoryAudienceCurrent` 校验。群聊或缺少该信息的旧宿主不能使用远程会话工具、预取和采集。后一种情况可继续用本地模式。
- `before_prompt_build` 需提供 `currentUserMessage` 和会话、运行标识。允许 `allowConversationAccess`，`allowPromptModification` 不能为 `false`。默认 `hybrid` 预取只注入有效 Atom。成功回合的 `agent_end` 仅上报本轮用户原文和最终答复，排除历史、注入内容与工具结果。缺少本轮原文时跳过自动流程。
- `--no-extract` 关闭服务端提取请求，`--no-agent-end-hook` 关闭自动采集。`privacy.store_raw_content=false` 同样阻止自动上报原文。关闭采集仍可能通过预取或工具向服务端发送查询。远程使用服务端模型，保留 `memory_search` 和 `memory_get`。可在本机用 `openclaw octopmemory search` 和 `show` 核验，远程不注册聊天命令 `/octopmemory`，本地文件索引、压缩和重建索引也停用。
- 配置块的 `backend` 为 `remote`，`remote_config` 指向私有连接文件，默认 `~/.openclaw/octopmemory/remote.json`。切勿将其中的 token 复制到宿主 JSON、命令行或仓库。换凭据时用新 token 和 `--url` 重新安装。用 `octop-memory install openclaw --local` 恢复本地设置，重启网关。切回本地或解除绑定时只清理 CLI 管理且未手改的连接凭据。

### 本地安装与激活

首次安装使用 `octop-memory install openclaw`。本地模式默认提示模型调用工具。要预取请加 `--recall-mode hybrid`。已有适配器的用户可沿用下方原有流程。请选择一种安装方式。

```bash
uv tool install 'octop-memory[cli]'
octopmemory-bridge --probe
openclaw plugins install @octop-memory/openclaw
octop-memory openclaw setup
openclaw gateway restart
octop-memory openclaw doctor
```

也可用 `pipx install 'octop-memory[cli]'`。probe 应返回 `ok: true` 与 `fts5: true`。
首次 setup 用 Python CLI：插件尚未取得 memory slot 时，其 `openclaw octopmemory` 子命令可能还未注册。
setup 配置 `plugins.slots.memory=octopmemory`、conversation access、namespace 和 bridge 路径。
单独在任意目录执行 npm install 不等于将插件注册到宿主。

```bash
octop-memory openclaw setup --profile proactive --recall-mode hybrid --namespace my_project
octop-memory openclaw setup --db-path /path/to/memory.sqlite
octop-memory openclaw setup --bridge-python /path/to/python
octop-memory openclaw print-config --profile privacy
```

setup 默认数据位于 `~/.openclaw/octopmemory/<namespace>/memory.sqlite`；自定义 OpenClaw home 时随其变化。
未显式配置路径的 bridge 才回退到 `~/.octopmemory/<namespace>/memory.sqlite`，以实际生成的配置为准。
`bridge.command` 优先于 `bridge.python`，前者由 setup 定位 console script。
切换 PostgreSQL 时在 bridge 的 Python 环境安装 `[postgres]`，设置 `backend: "postgres"`，
并向启动插件的进程注入 `OCTOP_MEMORY_DSN`；不要把含密码的 DSN 放入会经 argv 转发的 JSON 配置。

### 配置与 profile

以下为本地行为。切换到远程时请保留原先关闭的召回和采集、短消息阈值与隐私设置。使用 `--dry-run` 核验后再写入。

配置顺序为 profile 默认值 < 显式 override。不要把旧 profile 表当作运行时配置真源；
完整字段、defaults 和合并逻辑见 [config.ts](../plugins/openclaw/octopmemory/src/config.ts)，
宿主校验见 [openclaw.plugin.json](../plugins/openclaw/octopmemory/openclaw.plugin.json)。

| Profile | 主要用途 |
|---|---|
| `balanced` | 默认工具提示、原始对话 capture，raw 作 fallback |
| `low_latency` | 减少搜索来源与捕获范围 |
| `proactive` | 安装时显式加 `--recall-mode hybrid` 并确认宿主调用预取钩子 |
| `privacy` | 收紧来源，raw 正文替换为占位文本，仍可保留 metadata |
| `archive` | 更完整的对话留存，包括更多 tool 内容 |
| `eval` | 用于合成评测，避免短消息过滤影响 fixture |

常用 override（合并到 `plugins.entries.octopmemory.config`）：

```json
{
  "profile": "balanced",
  "namespace": "my_project",
  "recall": {"raw_policy": "fallback", "default_max_results": 5},
  "capture": {"include_roles": ["user", "assistant"], "include_tool_results": false},
  "privacy": {"redact_secrets": true, "store_tool_payloads": false}
}
```

| 配置组 | 关键字段与语义 |
|---|---|
| `recall` | `mode`: `off` / `tool_hint` / `hybrid`；`default_corpus`: `all` / `memory` / `sessions` / `wiki` |
| `recall` | `raw_policy`: `never` / `fallback` / `always`；`host_files_policy`: `off` / `include` / `only` |
| `recall` | `default_max_results`、`max_prompt_chars`、`layer_order`、`citation_policy` 控制数量、展示预算和排序 |
| `capture` | `agent_end_hook`、`include_roles`、`min_message_chars`、`include_tool_calls/results` 控制入库范围 |
| `capture` | `skip_memory_echo` 过滤已注入片段；`host_files_watcher` 控制 Markdown 索引 |
| `privacy` | `redact_secrets`、`redact_patterns`、`store_raw_content`、`store_tool_payloads` |
| `llm` | `endpoint`、`model`、`model_heavy`、`api_key_env`、timeout/retries；优先环境变量，避免明文 key 经 argv 转发 |
| `extraction` | `promote`、`regen_pages`、`max_candidates`、`page_regen_limit`；Python Runtime/Hermes 另支持 `max_tokens`，字段以各宿主 schema 为准 |
| `compaction` | 控制宿主上下文 flush 阈值与后续索引；不等于数据库 VACUUM |
| `bridge` | `command` / `python`、`log_level`、`spawn_timeout_ms` |

`recall.mode=off` 只关闭 prompt section，不自动关闭 capture 或删除历史。
`tool_hint` 提示模型使用工具；`hybrid` 在 host 调用 `recallPrefetcher` 后渲染结果。
OpenClaw 本地模式的 `capture.extract_on_agent_end` 还需要配置 `llm.endpoint` 才触发自动提炼；无模型时只捕获 L0。
旧字段 `recall.limit` / `total_chars` 保留兼容，新配置使用 `default_max_results` / `max_prompt_chars`。

## Hermes

### 共享空间

**仅适用于单用户专属 profile。** 同一个 `HERMES_HOME` 共用一套远程凭据，宿主可能不提供作者或聊天类型。请勿将该 profile 用于群聊、多人网关或其他用户的私聊。

用 `hermes --print-runtime-command` 确认网关解释器。在该 Python 环境里安装 `octop-memory[cli]>=1.0.10` 并验证 `import octop_memory.adapters.remote`。在本机私下设置 `OCTOP_MEMORY_TOKEN`。下面是初次安装步骤，已有 provider 时请先备份，再给安装命令加 `--force`。自定义路径可指定 `--hermes-home` 和 `--hermes-source`，诊断时沿用。

```bash
octop-memory install hermes --url http://127.0.0.1:8790/mcp/
unset OCTOP_MEMORY_TOKEN
hermes gateway restart
hermes memory status
octop-memory doctor hermes
```

`prefetch` 从所绑定空间召回已生效的 Atom。主 Agent 的 `sync_turn` 在后台发送当轮原始问答并请求服务端提取。不会上传历史对话、宿主文件和压缩快照。显式搜索和回读用 `memory_search` 和 `memory_get`。只有用户明确要求长期保存时，主 Agent 才应使用直接写入的 `memory_save`。

`$HERMES_HOME/octopmemory.json` 中的 `capture.include_roles` 和 `capture.min_message_chars` 仍限制上报。`capture.extract_on_agent_end=false` 关闭远程提取请求。`privacy.store_raw_content=false` 阻止自动上传原文，预取和工具仍可能发送查询。模型配置在记忆服务端。`doctor` 检查本机 provider、连接配置和解释器。还需按[验证步骤](#启用与验证)检查真实读写。

用新 token、`--url` 和 `--force` 重装可轮换连接。执行 `octop-memory install hermes --local --force` 清除远程连接并切回原本地库，重启网关。不要直接删除或改名连接目录。

### 本地安装与激活

首次使用 `octop-memory install hermes` 复制并激活本地 provider。重启网关后用 `hermes memory status` 和 `octop-memory doctor hermes` 验证。下方为原生安装方式，已用统一命令的用户可跳过。

Hermes 的插件安装器支持 `owner/repo/path/to/plugin` 子目录规格，可以直接从本仓安装 provider，
不需要独立的插件仓库：

```bash
hermes plugins install TencentCloud/octop-memory/plugins/hermes/octopmemory \
  --ref <full-40-character-commit-SHA>
hermes memory setup
hermes gateway restart
hermes memory status
```

`--ref` 需要完整的 40 位 commit SHA（短 SHA 会被宿主拒绝），用来把插件钉在验证过的 revision 上；
安装来源与 revision 会记录在 `~/.hermes/plugins/.install-metadata.json`。
在 `hermes memory setup` 中选择 `octopmemory`，宿主会安装 `plugin.yaml` 声明的 `octop-memory[cli]` 依赖；
随后用 `hermes memory status` 确认加载，并用 `hermes octopmemory search "Python" -n 5 --corpus all`
搜索测试对话中的词完成验收。

依赖安装失败时，先确定网关实际使用的解释器：`hermes --print-runtime-command` 返回的第一个参数
才是真正的 Python，依赖必须装进该解释器；不要从 `hermes` 命令的 shebang 猜测，它可能是 shell wrapper。
在该解释器中安装 `octop-memory[cli]` 后再重启网关。

仓库没有向 PyPI 发布独立的 `octop-memory-hermes` 插件包（按该命令执行会 404）；
`octop-memory install hermes` 命令与仓库内的端到端验证共用 `plugins/hermes/octopmemory/installer.py` 复制并激活 provider。
维护者也可用 `scripts/build-hermes-plugin.sh` 生成独立插件目录另行分发。本仓不假定插件已被上游内置收录。

### 配置和文件

| 路径 | 用途 |
|---|---|
| `$HERMES_HOME/config.yaml` | 选择 `memory.provider` |
| `$HERMES_HOME/octopmemory.json` | 插件配置；省略时使用默认值 |
| `$HERMES_HOME/octopmemory/memory.sqlite` | 本地默认数据文件 |
| `$HERMES_HOME/octopmemory/remote/connection.json` | 远程地址与专用凭据。目录表示启用远程模式，POSIX 目录与文件权限分别为 `0700`、`0600` |
| `$HERMES_HOME/memories/` | 默认 host Markdown root |

`hermes memory setup` 调用 provider 的 `get_config_schema()` / `save_config()`；点号 key 会转换为嵌套配置，
并深合并已有文件。配置支持 profile、namespace、db_path、recall/capture/privacy、llm/extraction 与 host files，
实际字段见 [provider 源码](../plugins/hermes/octopmemory/__init__.py)。不要将 OpenClaw 的 TS profile 默认值照搬到 Hermes。
当前 Hermes/Python Runtime 的 `profile` 只是保留的配置标签，不会展开 OpenClaw 的 profile 策略；
需要隐私或低延迟策略时，显式设置 `recall`、`capture`、`privacy` 等字段，并检查实际配置。

**本地模式配置示例**

```json
{
  "namespace": "hermes__default",
  "recall": {"default_max_results": 5, "raw_policy": "fallback"},
  "capture": {"min_message_chars": 0, "include_roles": ["user", "assistant"]},
  "privacy": {"redact_secrets": true, "store_tool_payloads": false},
  "llm": {"base_url": "https://<openai-compatible>/v1", "model": "<model>", "model_heavy": "<model>"},
  "extraction": {"promote": true, "regen_pages": true}
}
```

`llm` / `extraction` 块按 bridge 的 `--config-json` 语义转发给运行时。有效的 `endpoint` 或
`base_url` 及 `model` 可启用模型客户端；未配置或配置被拒绝时回退到 `NoopLLMClient`，
显式提炼返回 `failure_reason`，不影响 raw 捕获。`extraction` 控制 `promote`、`regen_pages`、
`max_candidates`、`max_tokens` 与 `page_regen_limit`。

本地模式下，`sync_turn()` 只在后台调用 capture，`on_memory_write()` / `on_pre_compress()`
也只写 raw；这些 hook 不自动调用 `extract`。仅填入模型配置不会自行生成 Candidate/Atom。
需要提炼时由额外宿主调度调用共享 Runtime/Bridge 的 `extract`；
provider 没有另设自动提炼开关。Hermes 的 `prefetch()` 直接调用只取 Atom 的 prompt recall；只有 raw capture 时，在保存事实或抽取晋升前不会自动注入上下文。`recall.raw_policy` 等配置用于主动搜索。
连接凭据优先用环境变量：不设 `api_key` 时读取 `api_key_env` 指定的变量（默认 `OCTOPMEMORY_LLM_API_KEY`），
避免把明文 key 写入共享的配置文件。

## 共同验证与排错

远程模式按[启用与验证](#启用与验证)检查服务端原文、候选、审核结果和跨端召回。若命中错误，请核对绑定空间、token、后端和当前用户。请勿通过打印私有配置排错。

本地模式先在测试环境完成几轮合成对话，再搜索实际写入的词。

```bash
openclaw octopmemory status
openclaw octopmemory search "Python"
hermes octopmemory status
hermes octopmemory search "Python" -n 5 --corpus all
```

用搜索返回的 path 调用 `memory_get` 或宿主 `show`；不要自行猜测 atom ID。
检查命中层、正文、namespace，再检查模型 prompt 是否使用这些结果。

| 现象 | 检查顺序 |
|---|---|
| bridge 启动失败 | probe 的 FTS5、有效 Python 路径、依赖、handshake 日志 |
| Hermes import 失败 | `hermes --print-runtime-command` 返回的实际解释器是否能 import，而非终端默认 Python |
| 插件未加载 | memory slot/provider、安装目录、重启和宿主 status |
| 没有 raw | conversation access、capture 开关、roles、短消息阈值、privacy、实际 db/namespace |
| 没有 atom | 有效 LLM、实际是否触发 extract、`failure_reason` 和 Candidate 状态；Hermes 本地模式的 `sync_turn()` 只采集 |
| 工具能搜但 prompt 没注入 | OpenClaw 的 `recall.mode`、是否允许修改提示词。远程还需检查会话权限和 `currentUserMessage` |
| host 文件没命中 | `host_files_root`、watcher、allowlist；默认不扫描整个工作目录 |

本地模式启用 host 文件索引后，默认扫描根目录 `MEMORY.md`、`USER.md`、`DREAMS.md`，
符合日期命名规则的 `memory/*.md`（含带 slug 的日记），以及 `topics/*.md` / `projects/*.md`。
自定义 allowlist 需安全相对 Markdown glob，不扫描整个 workspace。文件命中使用 SQLite 索引快照，
即使 memory backend 为 PG，该文件索引仍是独立 SQLite；索引命中不代表已完成手动文档语义审核。

## JSONL 与便携包迁移

使用核心 CLI 的 `portable list-sources / pack / adopt / doctor`。JSONL 和 `.hmpkg` 都可能包含归档原文，请勿提交到源码仓库，只从可信来源导入。校验和无法证明发送者身份。

含保护记录的导出使用 JSONL v2，`.hmpkg` 内部数据也遵循这一规则，需要兼容的读取端。执行 `portable adopt` 时须保留默认的 `--host-rewrite keep`，以维持撤回范围。受保护的导入会校验保护记录和文件尾计数，在同一事务中完成写入，保留目标库已生效的停记和暂停使用限制。按 v2 导出 `atoms` 或 `candidates` 时须包含 `raw_events`。导出 `entity_pages` 时须包含 `entities`、`atoms` 和 `raw_events`。没有保护记录时仍导出 v1。旧归档可能缺少恢复限制所需的证据。

## 升级原始记忆搜索索引

宿主升级时，使用新版 CLI 和宿主实际使用的数据库配置，在恢复写入前执行对应命令。

```bash
octop-memory --backend sqlite --db "$MEMORY_DB" --namespace "$AGENT_NAMESPACE" db upgrade-index
octop-memory --backend postgres --dsn "$MEMORY_DSN" db upgrade-index
```

SQLite 按文件和命名空间各执行一次，重建期间占用整库文件的写锁。升级前先停止旧版本的 SQLite 写入进程，
升级后用新版库重新启动，因为新触发器依赖新版库注册的 SQL 函数。
PostgreSQL 每个数据库执行一次，所有命名空间共用。建索引期间，写入原始事件表的操作会等待。
失败会回滚，可以重跑。成功后再次执行返回 `already_current`。

新库自带当前版本的空索引。旧库漏迁仍可正常记录对话、自动召回长期记忆和按路径读取原文。
显式 `memory_search` 会返回其他来源的可用结果，并在 `warning` 中提示升级命令。没有命中时，`empty_reason` 也会提示升级。
升级一旦提交，下次搜索就能查到历史配文和漏迁期间新写入的文字。

### 查证未完成

显式调用 `memory_search` 或 `MemoryService.search()` 时，即使有命中，也要向用户或模型展示可选的 `warning`。
部分来源超时后，已查到的证据仍可通过路径回读。需要计算合计时，先单独查证缺少的项目。
没有命中且出现警告时，`empty_reason` 携带相同的提示。正常查完且没有匹配时仍返回 `no_matches`。
超时和索引升级提示可同时出现。请直接展示警告，无需解析文案。自动 Atom-only 预取不会向提示词注入这段警告。

## 修改适配器

在 `plugins/<host>/adapter.json` 中声明宿主 ID、`installer`、`transport`、`before_turn`、`after_turn` 和 `extraction`。同时支持本地与远程的宿主用 `backends` 声明两种模式。
例如，[CodeBuddy](../plugins/codebuddy/adapter.json) 注册提交问题和完成回合两个钩子。
[Antigravity](../plugins/antigravity/adapter.json) 使用 `PreInvocation` 和 `Stop`。
[Hermes](../plugins/hermes/adapter.json) 根据本地或远程模式决定是否请求自动提取。清单列出可用能力，实际行为还取决于安装时选择的模式和开关。

终端适配器把 `install.py.inc` 和 `uninstall.py.inc` 放在清单旁，按需添加 `common.py.inc`。
安装器将这些文件组合成可独立运行的脚本。升级时保持已部署的钩子路径和会话前缀稳定。
用同一临时用户目录验证新旧安装命令，再卸载并确认其他配置得到保留。

共用的记忆处理逻辑放在 `application/`。OpenClaw 和 Hermes 适配器暴露
`memory_search(query, maxResults?, minScore?, corpus?)` 与 `memory_get(path, from?, lines?, corpus?)`。
搜索结果含 `hits[]`，路径读取返回 `path/excerpt`；corpus 和字段以实际工具 schema 为准。
原始事件用文字配文检索和排序，过滤序列化图片块和独占一行的图片占位语。通过 Memory 读取原始虚拟路径仍可取得原始证据。

Hermes 的 `initialize` 必须接受 `hermes_home`；provider 方法和 manifest 事件 hook 是两类接口，不能混放。
`sync_turn` 负责后台 capture，`prefetch` 同步召回，`queue_prefetch` 当前是 no-op；
当前 `shutdown()` 对每个线程最多等待 5 秒并停止文件索引，不保证慢任务已全部结束，也不主动关闭 Memory backend。
[plugin.yaml](../plugins/hermes/octopmemory/plugin.yaml) 和 [contract tests](../tests/test_hermes_contract.py)
共同维护接口。fallback stub 只能支撑本仓单测，真实 Hermes 兼容性仍需 E2E。

```bash
uv run pytest tests/test_hermes_contract.py tests/test_hermes_adapter.py tests/test_hermes_install.py -q
HERMES_SOURCE=/path/to/hermes-agent bash scripts/e2e_hermes_test.sh
npm ci --prefix plugins/openclaw/octopmemory
npm test --prefix plugins/openclaw/octopmemory
npm run typecheck --prefix plugins/openclaw/octopmemory
npm run build --prefix plugins/openclaw/octopmemory
bash scripts/e2e_openclaw_test.sh
```

E2E 可能安装或启动宿主，使用隔离环境并阅读脚本；缺少真实 host 导致的 skip 不算兼容性通过。

## 更名与已有安装迁移

项目统一使用 `octop-memory`。Python import 为 `octop_memory`，主命令为 `octop-memory`，
bridge 为 `octopmemory-bridge`，OpenClaw/Hermes 插件 ID 为 `octopmemory`。
这是入口名称的破坏性变更，不提供旧命令、import 或环境变量别名；磁盘协议兼容范围见下文。

如果从旧项目升级，先停止宿主和所有数据库写入者，备份配置及数据库，再修改安装和启动配置：

| 配置项 | 当前名称 |
|---|---|
| 发行包 / Python import | `octop-memory` / `octop_memory` |
| bridge / Hermes 插件 | `octopmemory-bridge` / 本仓 `plugins/hermes/octopmemory` |
| OpenClaw 包 / 插件 ID | `@octop-memory/openclaw` / `octopmemory` |
| 环境变量前缀 | `OCTOP_MEMORY_*` / `OCTOPMEMORY_*` |
| 本地数据目录 | `~/.octop-memory/` / `~/.octopmemory/` |
| 宿主插件数据目录 | `~/.openclaw/octopmemory/` / `$HERMES_HOME/octopmemory/` |
| 部署目录参数 | `OCTOP_MEMORY_DIR` / `--octop-memory-dir` |
| Hermes 配置文件 | `$HERMES_HOME/octopmemory.json` |
| Python Agent 宿主 | `octop-harness` |

- 安装新发行包后更新 Python import、bridge 路径、OpenClaw entries/slot/allow/install 配置和
  Hermes provider。迁移旧插件配置到新 ID，重新运行 setup/doctor；旧包需要自行卸载，避免宿主重复加载。
- SQLite 数据库结构、namespace、`hm_*` 内部表、`harness-checkpoint-v1` 编码和 `.hmpkg`
  文件格式保持不变。可以通过显式 `db_path` 继续读取原数据库，也可以停机后备份并迁移整个数据目录；
  不要只复制仍在写入的 `.sqlite` 文件而遗漏 WAL。Chroma 的目录也需迁移或显式指定。
- PostgreSQL 新共享 schema 为 `octop_memory`，0.9.6 至 0.9.11 使用的是 `harness_memory`。保持原 DSN，
  不要手动改 schema 名；先停掉所有 0.9.x 写入方，再升级。打开某个 namespace 时，如果它在 `octop_memory`
  里还没有数据，会自动复制它的旧数据和 `{ns}:` 开头的 meta 键；`harness_memory` 本身不做任何改动。
  已有新数据的 namespace 不会自动合并：`Memory.legacy_schema_status()` 会报告它，
  `Memory.merge_legacy_schema()` 默认只预览，确认后合并，键已存在的行跳过，同名实体或主题分支可能出现两份。
  这两个方法要在宿主已经打开的 `Memory` 上调用，因为新建实例本身就可能触发自动复制。清空某个 namespace
  也会永久放弃它的旧数据（这个决定记在 `octop_memory.meta` 里，整个删掉 `octop_memory` schema 会把它一起删掉）。状态里的
  `legacy_grew` 是复制之后旧数据每张表的净增长，表示仍有 0.9.x 写入方在写旧 schema，这些行不会被合并。
  默认 DSN 数据库名也改为 `octop_memory`；数据库本身不要求改名，可通过 `OCTOP_MEMORY_DSN` 显式配置原数据库。
- portable 的 Agent 默认扫描路径为 `~/.octop/agents/*/memory.sqlite` 和
  `~/.octop-harness/*/memory.sqlite`。旧目录不再自动扫描；可迁移到新位置，或在 Python
  `list_sources(extra_paths=[("agent", "/path/to/previous/*/memory.sqlite")])` 中显式补充扫描路径。
- 新的默认值不会自动发现旧的 SQLite 路径、Chroma 目录和配置，安装新包也不会搬移任何文件，已有安装应先完成这些迁移再启动。
  PG schema 是例外，见上文：打开 namespace 时会按 namespace 自动复制。
