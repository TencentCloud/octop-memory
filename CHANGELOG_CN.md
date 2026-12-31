# 更新日志

[English](CHANGELOG.md) · 简体中文

本文件记录 Octop Memory 各版本的重要变化，采用 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/) 格式与[语义化版本](https://semver.org/lang/zh-CN/)。社区 PR 及采纳的反馈按版本署名，完整名单见[贡献者致谢](ACKNOWLEDGMENTS.md)。

## [Unreleased]

### 新增

- [#151](https://github.com/TencentCloud/octop-memory/pull/151) 为显式搜索新增可选的 `recall.raw_policy="adaptive"`，在原有条数和 Token 上限内选择原文片段、事实和页面标题。当长文片段只覆盖部分问题时，可在其他消息中补查缺失的关键词，并按事件 ID 合并结果。Episode 摘要继续供独立的日记和主动关心流程使用。SQLite 和 PostgreSQL 会为长原文建立重叠窗口索引，已有数据库可用 `upgrade_search_index()` 补齐索引。

## [1.0.10] - 2026-12-30

### 新增

- 可用 `octop-memory adapters` 查看全部十个宿主适配器，用 `octop-memory install <host>` 配置所需的适配器（#152）。CodeBuddy CLI 和 Wally 新增自动召回、回合采集与服务端提取。新装 Antigravity 默认启用原生钩子，之前仅配置 MCP 的用户保留原设置。
- Hermes 和 OpenClaw 可通过 `--url` 共用 HTTP MCP 记忆空间，通过 `--local` 切回本地。新装默认使用本地库，切换模式不会迁移历史数据。OpenClaw 仍需配套的 npm 插件和桥接程序。
- [#148](https://github.com/TencentCloud/octop-memory/pull/148) 新增只读冲突检查命令 `entity dream --review-conflicts`。启用托管向量后，可打开 `embedding.prompt_fallback_only`，仅在自动召回完成关键词检索、没有可用结果且还有剩余时间时查询向量。主动搜索保持原有行为。
- 仅检索 Atom 时可选用 `embedding.contextual_query` 和本地 ONNX `embedding.reranker`。两项均默认关闭，复用现有向量索引（#141）。本地 ONNX 另可选择 `pooling="cls"` 并重建独立索引，默认仍用掩码均值。
- 人物统一为 Person，单独标记账号本人。主题可跨主体关联多条事实。升级保留旧 User 输入、原有 ID、原文和 v1 备份。已标记的其他参与者不进入本人日记，账户归属冲突进入待审。
- Python、bridge 和独立 MCP 支持显式 `corpus="evidence"` 对话查证，返回带说话人和来源的历史引用。
- Chroma 可选用本地 ONNX 模型做均值池化向量检索。原有向量服务保留，向量功能仍默认关闭。
- `MemoryService.recall` 增加可选的 `now`、`context_entity_ids` 和 `per_entity_cap`，支持本地日历、按已核验参与者消歧和单实体条数控制。

### 变更

- 升级前请备份数据库，并同时升级写入同一份数据库的所有进程。架构 v4 只在迁移时补建一次主题关联。仅列出其他参与者时，请过滤掉 `is_owner` 为真的 Person（#139）。Wally 如果只需采集，请在升级前将 `recall` 和 `extract` 都设为 `false`（#152）。
- 候选提炼 v3.1 在一次提炼中逐条核对事实，为符合条件的短答关联原问题。召回先核对说话人、对象和生效时间，再在原有预算内补充互相印证或互补的证据。
- 包含受支持的保留控制记录时，导出使用 JSONL v2，在导入时保留原有限制。其他导出继续使用 v1。请先确认导入端支持 v2。受保护的可移植包要求 `host_rewrite=keep`。
- 候选提炼 v3.0 精简提示词，由模型核对原意、证据和适用期限。范围、属性、值和关系均为可选字段，兼容旧记录。晋升时核对引文和可比较的数值，每条候选最多调用模型比较一对陈述。这项改进部分回应了中文冲突误报问题（#109、#140，感谢 @vincentyang2026 反馈）。
- Codex `host-facts/v2` 提交的变更需人工批准后才能替换旧事实。仅凭文字相似不能指定要停用的记忆。MCP 复核和重试提交都会排除已撤回的来源，包括后来追加的证据。
- 宿主可在授权查证时调用 `MemoryService.recall(include_evidence=True)`，最多补一条标为不可信的历史引文。自动预取默认只用正式记忆。SQLite 和 PostgreSQL 清理已拒绝草稿及废止记忆时，为保留的来源记录排除标记。
- 混合召回先检查有效事实、适用范围与出处，再计算向量名额，优先选择独立证据。工具混合展示时，Atom 与原文共用一份预算，已选事实引用的原文不再重复展示。
- 自动召回能沿已核实的人物关系补充后半问的证据。混合召回从第三条起调整互补证据，遇到部分明确冲突时返回空，命中缓存后重新核对字段归属。兼容的本地查询输入会合批推理。
- 显式查证长中文问题和合计类问题时优先覆盖不同对象，保留完整检索的排序及中断时的提示。
- 晋升和提取的 `llm_calls` 现计入未匹配、无效回复和已处理的调用失败。修正统计不增加模型调用，也不改变晋升决定。
- 英文召回支持 `switch` 与 `switches` 等常见 `-es` 词形的双向匹配。
- 追问会沿用同一对话里明确提到的项目。切换到不明确的新项目时停止沿用旧项目。同时比较两个项目时会标明对应的事实。询问部署端口等常见属性时会核对相关事实。以「只看当前消息」开头可跳过本轮新增的自动召回。
- 显式历史查证遇到已保存的页面快照时，优先显示同一应用中相邻的相关控件，并提供可核对的原文行号。独立 MCP 原文搜索也会过滤已撤回的来源。
- 工具搜索与旧路径读回重新核对 Atom 和原始证据的撤回状态，包括只引用助手回复的事实。改进中英文项目切换和缺少指定属性时的处理。
- 可选记录召回阶段累计耗时。超时结果不进入缓存。ONNX 可以单独限制查询长度，Chroma 返回集合中的等距离结果按 ID 排序。
- 托管向量索引在截取近邻前按已解析的归属筛选。同一进程中使用相同模型文件、修订号和线程数的本地实例可共用 CPU 模型图。
- 区分自然周和滚动时间范围。自动召回校验项目、环境和问题所需的字段，优先检索明确编号，降低常见中英文词项在 SQLite 和 PostgreSQL 上的排序开销（#85、#139）。
- 自动召回在有效 Atom 内融合关键词、时间与可选的语义证据。通过去重和预算检查后再占用实体配额。区分精确标识符，限制超时后的后台读取数量。
- 提炼、自动召回和向量建索引会过滤明确的撤回请求。新采集的精确撤回时间写入命名空间元数据，原始记录保留。提炼时可用结构化说话人元数据核实被引用者身份。
- 更新双语贡献指南和终端接入说明（#96）。发布流程增加合并确认，开发指引按任务拆分（#137、#147，感谢 @liukewia）。

### 修复

- 提炼提示词要求每条事实及其检索短语沿用对应原话的语言，支持同一批对话包含多种语言。已有记忆保持不变（#154）。
- 当整批候选均因主体角色不兼容、建议动作缺失或无效而被拒绝时，可在原预算内重试一次。纠错找回的候选需审核，重试失败后保留原提炼进度（#153）。
- 修复内嵌代码围栏导致合法 JSON 被截断的问题，提炼失败的批次可重试。审批、合并、页面重建和清理时重新检查证据是否已撤回或受限。
- 账号归属冲突、说话人不符和存在歧义的偏好变更保留待审。相同断言只在同一主体内去重。人物追问和联系方式查找会复核归属。
- 主动搜索历史时，若后续关键词超时，保留之前已查到的证据。查证不全时返回提示，即便没有命中也会说明超时。
- 汇总问题优先展示不同证据，询问总耗时时避免把部署端口当成结果。主动搜索原话时，`role_hint` 标明已知说话人。通用召回评测和试用入口迁到 [octop-memory-eval](https://github.com/Bosheng0422/octop-memory-eval)，可用 `/history` 和 `/open 1` 回读证据。
- 主动搜索可在长消息超出结果预算时返回命中附近的原文，优先展示对应说话人的记录。部分个人经历问题会核对同一句话里的相关线索。原始路径仍可回读。交互试用的 `/search` 会沿用当前项目。
- 召回会核对事实正文中的工单号和版本号，带主题询问「上次」时也能找到更早的决定。PostgreSQL 能在连续中文原文中匹配短语。工具搜索综合多个关键词检索历史对话，编辑后再次查询可看到新内容，命中实体页标题时可按 `page/<entity_id>.md` 回读。
- 修复带冒号等外部消息 ID 的历史命中无法通过 `memory_get` 回读的问题。
- 实体合并时若日志写入失败则回滚。同步双方计数，提交后更新向量归属元数据。返回缓存结果前复核事实的当前归属。

## [1.0.9] - 2026-12-16

### 新增

- Antigravity 可通过 MCP 搜索记忆并按路径回读命中的 Atom。终端安装器支持全局和项目级注册（#112）。
- Python、CLI 和独立 MCP 服务可通过 OpenAI 兼容的嵌入模型和持久化 Chroma 启用 Atom 语义搜索。运行 `db sync-embeddings` 可为 SQLite 或 PostgreSQL 中的存量 Atom 补建索引（#112）。
- CLI 的 `--json` 可放在 `atom list` 和 `recall` 子命令前后（#84、#94，感谢 @Iamgs05）。
- [HTTP MCP 快速入门](examples/mcp_server_quickstart.py)演示如何保存、搜索和回读事实（#83、#97，感谢 @sofar-3rd）。[SQLite 示例](examples/decision_conflict_walkthrough.py)演示如何替换决定并追溯原始证据和编辑历史（#82、#98，感谢 @mig-builds）。
- 新增 18 条中英文召回评测用例，两个已知误召回案例仍由 #85 跟踪（#95，感谢 @Yusyer174）。

### 修复

- MCP 服务写入 SQLite 用量计数失败时记录警告，继续处理已通过认证的请求。无效或已撤销的令牌仍返回 HTTP 401（#105、#106，感谢 @Juanjuanoio 反馈并修复）。
- SQLite 可在清理旧祖先和已完成的任务子图前，将最新根检查点的消息保存为独立快照，并保留持久化子图和无法识别的子图。两种后端都能识别 DeltaChannel 快照中的最终回复。遇到祖先链断裂、成环或解码失败时，`read_checkpoint_messages` 抛出 `CheckpointMessageError`。`CHECKPOINT_RETENTION_CAPABILITY` 升至 2（#119）。
- PostgreSQL 从历史检查点创建分支时使用原生版本号，避免消息和文件数据发生键冲突。备份、检查和 VACUUM 按保存器的连接配置定位检查点表（#119）。

### 变更

- `extraction.max_tokens` 留空或设为 `"auto"` 时，候选和情节提炼根据输入大小及近期用量调整输出预算。显式上限仍生效。兼容客户端可通过 `extraction.reasoning` 分阶段控制推理。若截断时模型报告全部输出额度用于推理，内置客户端停止重试该批次（#127）。
- 收到明确的截断信号后，提炼可拆小批次并在限定次数内重试，保留来源 ID 和输出上限。候选提炼失败时不推进游标，CLI 提炼和历史回填避免写入不完整的会话结果（#126）。
- 宿主可用 `Memory.checkpoint_activity`、`acheckpoint_activity` 和 `checkpoint_maintenance` 协调检查点访问。维护时通过 PostgreSQL 咨询锁或 SQLite 进程内锁和文件锁跳过忙碌线程。异步取消时等待已接收的写入完成，并拒绝迟到的写入。`backup_postgres_checkpoints(..., thread_id=...)` 可导出单个已核验线程（#119）。

## [1.0.8] - 2026-12-02

### 新增

- PostgreSQL 支持按命名空间分批清理被拒候选、已停用 Atom 和无引用原始事件，与 SQLite 行为一致（#69，@fancyboi999）。

### 修复

- SQLite 和 PostgreSQL 按来源键持久去重。长会话重投返回原证据 ID。Codex 按事件类型识别工具结果，默认跳过仅含工具结果的批次（#73）。
- `memory_candidates` 按 `session_id` 过滤，只返回指定会话的候选（#74、#75，@HankGuo）。
- 废弃 Atom 时移除对应树叶，GC 可修复历史残留，并保留同一命名空间内 Episode 引用的原始证据。大量新记录也不会阻塞旧记录清理（#69、#70、#71、#77，感谢 @fancyboi999）。
- 缺少服务依赖时，`octop-memory serve` 提示安装 `octop-memory[server]`（#87、#91，@sravan793）。

### 变更

- 更新中英文 README、Issue 模板、贡献者致谢和社区反馈指引（#78）。

## [1.0.7] - 2026-11-26

### 新增

- 安装 `octop-memory[server]` 可运行独立的 HTTP MCP 服务，按记忆空间隔离数据，并为每个终端单独签发、轮换和撤销凭据（#59，by @ArvinQi）。
- Codex 终端 hook 支持由当前对话模型或配套 Octop 服务复核记忆。启用面板同步后，终端可拉取并确认已发布的提取配置。复核按一条事实附一份原话证据提交，重复事实合并证据，明确变更可更新原记忆。
- 宿主可用 `extraction.keep_rules` 和 `extraction.skip_rules` 指定提取时应保留或跳过的内容。
- `memory_search` 和 `MemoryService.recall()` 支持设置词项覆盖率下限 `recall.min_token_coverage`。默认值 `0.0` 表示关闭。启用后，相关结果不足时可少于条数上限，也可以为空（#56，by @ArvinQi）。

### 修复

- 开启召回覆盖率过滤后，未达标的候选不再占用同一项目的返回名额、压掉相似结果或阻止原始记录回退。已识别的项目名和别名可命中项目下的事实，端口号等独立数字也参与覆盖率计算。
- 同一线程重复查询时，修改返回条数上限会按新上限取结果。

## [1.0.6] - 2026-11-25

### 新增

- 发布包加入 `py.typed`，类型检查器可以直接使用 `Memory`、`MemoryService` 等公开接口的类型注解。

### 修复

- 显式记忆搜索只按文字配文索引和排序，纯图片不再占用结果名额。按路径读取原始记忆时仍返回原始证据。
- 实体复核的名称前缀改为字面匹配，避免在 `en_US.UTF-8` 等排序规则下漏掉 `Hermes2` 这类边界名称。SQLite 与 PostgreSQL 行为一致。
- 同名实体按类型和唯一名字或别名判断归属；有歧义的自动提炼候选进入审核。无向量召回合并实体内事实与全库主题结果，正文明确提到目标时可以召回跨实体事实。后台可分批审计历史归属，并保留原始证据。

### 变更

- 旧库的原始搜索索引不再在打开或搜索时隐式重建，改为维护窗口执行 `octop-memory db upgrade-index`。漏迁时显式搜索会提示升级；对话记录、长期记忆召回和按路径读取仍可用。
- 无向量召回会展开电话、附件大小、日志保留期限等常见字段的近义问法，并核对事实是否给出对应的值。提炼新事实时可在同一次模型调用中附加最多三个近义检索词；进入提示词的仍是原始事实。
- 集成文档补充 Claude Code、Codex、Cursor、Kiro、DSH 终端客户端的安装说明。

## [1.0.5] - 2026-11-17

### 新增

- 记忆可以接到外部编码工具。Claude Code、Codex、Cursor、Kiro、DSH 用一行命令连上记忆 MCP：对话写入记忆，下次打开还能召回。token 只留在本机。

### 变更

- 新增 `plugins/harness`（包名 `octop-memory-harness`）：为 Claude Code、Codex、Cursor、Kiro、DSH 安装召回与上报 hook。凭据在运行时传入，写进用户目录下权限 `0600` 的 `config.json`。客户端本地解析 transcript 后调用 `memory_capture(events=...)`，服务端不再解析对话记录。DSH 使用原生插件 `dsh-octop-memory`。安装脚本在 `develop` 分支，尚未进入 `main`（#47，by @ArvinQi）。
- PostgreSQL checkpoint 裁剪需指定已核实归属的线程，实际裁剪前需在所有宿主上暂停该线程的执行、恢复和分叉。定时维护跳过共享 PG checkpoint 表。可预览并按数量、日期和恢复依赖裁剪，支持从 DeltaChannel 恢复最后一条回复后裁剪已结束的任务级子图。持久子图及其父线程保留。裁剪只回收删除后已无引用的候选 blob 版本。
- SQLite checkpoint 裁剪支持由宿主提供 `messages` 的 DeltaChannel。在仅依赖消息增量的根图保留边界写入完整快照后，裁掉旧父链及写入，并保留窗口内的 checkpoint ID 和恢复状态。
- Checkpoint 库不再随对话无限变大。长会话每轮都会落一份快照，旧快照会一直占空间。现在可以按线程裁掉已经用完的旧快照，只保留还能恢复和回放的检查点。正在执行的任务，以及还要继续用的子图，不会被裁掉。

### 修复

- PostgreSQL 上，1.0 改名前写入的长期记忆会找回来。当前记忆还是空的会自动迁过来；已经有新数据则不会自动合并。

## [1.0.4] - 2026-11-10

### 修复

- SQLite checkpoint 裁剪保留每个恢复点依赖的快照、写入和原有 ID。离线维护仍可通过调用方提供的名单保护指定快照。
- `Memory.store()` / `MemoryService.save()` 接受显式 `kind`，保存 Fact、Preference、Decision、Task，修复手动“记住”路径固定写成 Fact 的限制；调用方选择类型，不新增分类模型调用。省略时保留 Fact 默认值，拒绝非法类别与直接晋升 ConflictCandidate；保留原始证据、事务、用户来源与后台审核调度，不重新分类历史内容或增加 schema。

### 变更

- 每轮自动召回只检索 Atom（含可选向量 Atom），没有匹配时返回空，不再回退注入原始对话或页面摘要；主动工具搜索继续保留多源及 raw 策略。OpenClaw hybrid 预取与 Hermes 同步采用该规则，缓存隔离自动注入和多源搜索，不增加模型调用或删除历史记录。
- 文档与当前实现对齐：README 链接中英文 Wiki，维护者文档统一为英文，集成指南提供中英文两版。

## [1.0.3] - 2026-11-04

### 修复

- 候选提炼按单批事件数（默认 100）与字符预算（默认 20,000）分批调用模型，不再把整个 session 的事件塞进一次请求；此前长会话积压会让 prompt 超出上下文、以「长度截断 / 超时」失败（#25，#29，感谢 @leidake 反馈、@TrueFurina 实现）。
- 「已提炼」游标写入 `{ns}_meta`（`extracted_ids/v1/<session>`），重启后从 meta 恢复，不再整段重跑（#25，#29，by @TrueFurina）。增量提取路径以 `strict=True` 持久化游标：游标写失败会让整个事务回滚、候选写入一并撤销，事件留在未提炼状态等待重试，而非被默默跳过；仅非严格路径的持久化失败才只告警。
- 旧手动文档审计记录缺少 `uncertain` 字段时，不再信任其已比较进度：只读状态将活跃事实列为待审，后续按现有批次上限重审一次；新格式的空未决集合保留有效进度，避免重复调用模型（#33，by @TrueFurina，感谢 @adogshz 在 #28 提出同类问题）。
- EntityPage 再生成写回校验页面修订号，拒绝覆盖模型调用期间的用户编辑、事实 dirty 标记或更新的生成结果；迟到的生成失败不会重新污染已成功的新页。SQLite/PostgreSQL schema 2 自动补充修订列，SQLite 并发首次迁移使用短写事务；原有 summary_version 含义及不带条件的旧页接口调用保持兼容（#24，by @66cmw）。
- Windows 宿主文件扫描忽略带根或驱动器的 allowlist glob，避免 rooted pattern 抛错；portable source 测试正确隔离 Windows 用户目录（#26，by @fengyue-xve）。
- **Hermes 适配器不再丢弃 `llm` / `extraction` 配置**：`_bridge_config()` 现在按桥解析器的同一语义把两个配置块转发进 `MemoryRuntimeConfig`，`$HERMES_HOME/octopmemory.json` 里的模型端点与抽取开关能真正抵达运行时；非对象值按缺省处理，坏配置不会挡住启动，`stats` 输出依旧不回显 `api_key`。此前 Hermes 宿主永远落到 `NoopLLMClient`，模型辅助抽取静默不可用（无 candidate/atom，也不报错）（#9，#15，感谢 @AceJY 反馈、@fengyue-xve 修复）。
- 补齐 `MemoryService.review_new_memory(max_atoms=20)` 公共入口，修复宿主保存后和定时维护静默跳过手动文档审核的问题；保存仍不等待模型。新增真实 octop-harness 中间件与 SQLite/PostgreSQL 的跨包测试，并纳入 CI 和发布检查（TencentCloud/Octop#2358）。
- 手动文档审计中，无结论（`uncertain`）的比较仍推进游标，但不再被报告为 `complete`：未验证的 atom 按断言哈希记录，后续无待比对项的巡检仍返回 `uncertain`；新文档 revision 重新比对后可恢复 `complete`（#33，by @TrueFurina）。
- 手动文档审计的未决集合改按当前活跃 atom 计算：已停用、已删除或断言已变的记录不再滞留，`remaining` 与状态读取同样只统计活跃 atom，因此停用一个 atom 后无需修改文档即可清除 `uncertain`，SQLite/PostgreSQL 同组回归（#33，by @TrueFurina）。

### 变更

- **修正 Hermes 安装文档**：`docs/integrations.md` 与 provider README 收敛为一条可用路径——用 `hermes plugins install TencentCloud/octop-memory/plugins/hermes/octopmemory --ref <完整 40 位 SHA>` 从本仓子目录直接安装，无需独立插件仓库；并补充用 `hermes --print-runtime-command` 获取网关实际解释器。同时写明仓库未向 PyPI 发布独立的 `octop-memory-hermes` 插件包（按旧命令执行会 404），`installer.py` 仅为仓库内 E2E 工具（#10，#16，感谢 @AceJY 反馈、@fengyue-xve 修复）。

## [1.0.2] - 2026-10-16

### 新增

- 手动 USER.md／MEMORY.md 与普通记忆核对：手动文档优先，明确冲突将旧 Atom 软停用、替代事实转候选并保留来源审计；重复仅在匹配的会话上下文抑制召回。`MemoryService` / Bridge 共用对账、状态接口；宿主可注册文档读取器在保存/晋升后检查。语义判断须引用原文，不确定、模型失败、过期文档和未完成批次显式报告。SQLite/PostgreSQL 同组验证，不增加 schema。

### 修复

- SQLite 每个 backend 复用一条连接，完整 SQL 操作与显式事务串行执行，避免多 agent 与常驻 worker 的连接数相乘；关闭等待正在进行的操作，独立失败写入回滚后再抛出异常（TencentCloud/Octop#2060）。
- PostgreSQL 按进程与连接配置共享有界池：业务最多 8 条，checkpoint/维护最多 4 条；操作归还连接、显式事务持有同一连接、最后引用关闭才销毁池。checkpoint 初始化串行复用，失败立即释放租约；修复 69 个活跃 agent 超出服务端连接上限的问题（TencentCloud/Octop#2060）。
- PostgreSQL 容量、排队超限、空闲回收、断连恢复、初始化失败及引用关闭加入真实服务回归；CI 与 release 测试均启动专用 PostgreSQL，显式配置测试 DSN 不可用时失败而非跳过。
- 系统运行报错仅按结构化来源标记隔离，不再自动采集、提炼或兜底召回。移除记忆意图、排障价值关键词及短消息意图例外，Agent 自行调用 memory_save；手工保存、人工批准按来源保护。存量预览/应用仅停用全部证据均带错误标记的自动记录，旧版报错文本、缺失或混合来源仅列入审核清单并保持原状态，保留原始证据与审计，SQLite/PostgreSQL 行为一致。

## [1.0.1] - 2026-10-09

### 修复

- 线程 ident 复用时关闭被丢弃的 SQLite 连接，短命线程不再累积 fd 并最终进入不可恢复的 disk I/O error（#5，TencentCloud/Octop#1339，by @vicfei）。
- PostgreSQL 空闲连接不再长期占用：连接建立时申请 `idle_session_timeout`（PostgreSQL 14+，旧版本自动降级）；本地按同一阈值主动关闭并重拨，不必等下一条语句。checkpointer 连接池 `min_size` 改为 0，空闲超过 `max_idle` 后关闭。常驻 agent 不再永久持有 1–2 个连接（#7，TencentCloud/Octop#1795，by @fengyue-xve）。小时 checkpoint 裁剪在打开连接池之前会拒绝已空闲的 Postgres backend。
- checkpointer 连接池在取出连接时做存活性探测，丢弃服务器已关闭的连接并重建（#3，TencentCloud/Octop#1172，by @vicfei）。
- 提炼补全默认带 `max_tokens` 预算（2048）；调用方传入 `None` 视为未设置并回落到该默认值，避免推理模型占满上下文并超过读取超时（#6，TencentCloud/Octop#1360，by @haiyu614）。
- 提高删除后与空闲维护的 SQLite 增量 vacuum 页数，避免 300 页的小时预算在大批删除后追不上。compact 统计计入 SQLite 主库、WAL 与 shm，Postgres 则报告数据库大小与回收字节。

### 变更

- 发版时同步检查多语言 README 版本。

## [1.0.0] - 2026-09-24

### 新增

- 首个 1.0.0 正式版本发布到 PyPI。

- 新增宿主协调的 SQLite/WAL 在线 checkpoint 瘦身：一致备份、并发安全的批次去重和显式空间回收结果，不删历史或共享正文。`scripts/memory-slim --online AGENT` 调用运行中的新版 Octop 显示维护提示并协调暂停/恢复，不能用于旧 reader。

- 新增 `db slim FILE` 简单瘦身入口：默认只读预览；`--apply --offline` 自动备份、复用 checkpoint 重复字段并回收文件空间，不删除历史。提供本地源码启动器 `scripts/memory-slim`。

- SQLite checkpoint 默认复用重复的 `skills_metadata` / `workspace_file_contents`（工作区文件内容；底层字段仍为 DeepAgents 的 `memory_contents`）内容版本，兼容读取旧 inline 快照；`OCTOP_MEMORY_CHECKPOINT_DEDUP=0` 可关闭新增引用写入。新增 `db checkpoints` 只读预览、离线批量迁移、保守历史裁剪、压缩及 `--expand` 格式回退。新格式须使用兼容读端，不能直接回退旧二进制；详见 [Checkpoint 维护](CONTRIBUTING.md#checkpoint-maintenance)。

### 变更

- 对齐 Octop：引入 `develop` 集成分支策略；禁止直推 `main`/`develop`；发版后由 `sync-main-to-develop.yml` 同步；新增 `/publish` skill（发版同步 CHANGELOG / README）。

- 项目及分发包更名为 `octop-memory`，Python 包更名为 `octop_memory`，宿主插件 ID 统一为 `octopmemory`。
- CLI 入口、环境变量、默认路径与 PostgreSQL 共享 schema 同步更名。现有安装需要显式迁移，详见[迁移指南](docs/integrations.md#renaming-and-migrating-existing-installations)。
- 更新宿主适配器、构建元数据、示例、文档与 README 横幅。SQLite checkpoint 和可移植包格式保持兼容。
- 最低 Python 版本提升到 3.12，与 Octop 基线对齐；核心、Hermes 包声明、开发环境与 CI 同步调整，Python 3.11 不再受支持。

### 文档

- README banner 改用仓库相对路径，补充代码目录与记忆数据流；明确 Candidate 可自动处理、EntityPage 按触发再生成、Episode 为独立提炼流程。
- 清理个人工具配置、重复发布 skill 和私人数据库诊断脚本；合并基础/树示例为公共 API 临时库演示，保留合成 recall eval 并明确指标与覆盖限制。
- 合并 OpenClaw/Hermes 安装、配置和排错到 `docs/integrations.md`；贡献入口集中到 CONTRIBUTING，AI 规则集中到 AGENTS；保留精简、脱敏的 `docs/agent/` Harness 澄清、决策与交接流程。

### 修复

- SQLite checkpoint 解码器支持为独立只读连接创建专用实例与缓存，供宿主安全回填历史；离线裁剪逐条释放正文，避免内存按重复正文总量增长。补充 SQLite/真实 PostgreSQL 重开后审批恢复且不重复已完成步骤的对照测试。

- **Episode 时间统一为 UTC**：LLM 返回不带时区的 `occurred_at` 时不再把 naive `datetime` 写入存储；SQLite/PostgreSQL 写入和查询边界统一规范化为 UTC，SQLite 读取历史 naive Episode 时也会兼容转换。Dashboard 对 Episode 的两个排序入口增加 UTC 防御，避免混合 naive/aware 历史数据触发 `TypeError: can't compare offset-naive and offset-aware datetimes` 并让情绪日记页面显示为空。

## [0.9.9] - 2026-09-04

### 修复

- **PostgreSQL 读事务泄漏**：长驻 dashboard 连接会停在 `idle in transaction` 并持有 `AccessShareLock`，导致另一个实例初始化时在 FTS `DROP INDEX` 上无限等待。`PostgresMemoryBackend._cursor()` 现在在非显式事务、非 schema bootstrap 的情况下，为每次公开操作建立并结束一个短事务，读操作返回后连接恢复 `IDLE`；显式的 `backend.transaction()` 仍然可以跨多个操作保持原子性。
- **启动 DDL 卡锁**：schema bootstrap 完成 `SET search_path` 后显式提交，不再由 session 设置遗留隐式事务；DDL 设置 `lock_timeout=5s`，遇到异常长锁等待时快速报错；FTS 索引已是目标形态时先查 `pg_indexes` 并完全跳过扩展检查与 DDL。
- **Dashboard 采纳 `conflict` / `needs_review` 候选不再报错**：`promote_candidate` 只允许 `pending`，所以记忆沉淀「采纳」一条 `conflict` 记录会抛错，重跑 5-check worker 也只会再次把它停在 `conflict`。用户批准后现在强制写入 atom（SQLite 与 Postgres 共用这条路径）；已存在的矛盾 atom 被 supersede，召回只保留一侧。

### 变更

- 人工采纳路径达到发布门槛：修复 `PromotionWorker._approve_one()` 的 mypy 控制流类型错误——为分支间共用的 `entity_id` 显式声明 `str | None`，由 return/赋值分支收窄为 `str`，不使用 `cast` / `type: ignore` 掩盖。语义不变：exact duplicate 执行 merge，contradictory atom 被 supersede，candidate/journal 的决策来源记为 `user`。
- 补回 `chore: exclude node_modules from the published sdist`：hatchling 收集 sdist 时只认仓库根目录的 `.gitignore`，缺少 `node_modules/` 规则会把本地 `plugins/openclaw/octopmemory/node_modules`（约 373MB / 1.7 万文件）打进发布产物。
- 把此前滞留在 `## [Unreleased]`、实际已随 `0.9.8` 发布的条目归档到下方 `## [0.9.8]`，`## [Unreleased]` 恢复为空。

## [0.9.8] - 2026-09-02

### 新增

- 支持手动写入 Atom。`Memory.create_atom()` 经与晋升相同的 RawEvent → Candidate → AtomCard → 实体分支树叶路径创建标准 Atom，可同时创建实体。`Memory.replace_atom()` 以追加方式建立后继，在 `user_edit` 记录修改前后内容，并在一个事务中替换仍活跃的前任，无需构造新的 RawEvent 或 Candidate（ADR-010、ADR-034）。Dashboard RPC 提供 `create_atom`、`replace_atom`。

- `run_idle_maintenance()` 供宿主空闲定时器依次执行裁剪、GC 和 `nudge_vacuum`，单项失败可继续。新建 SQLite 数据库启用 `auto_vacuum=INCREMENTAL`，后续可直接增量回收空间。
- `maybe_bootstrap_incremental()` 在空闲或启动时执行一次 `compact_vacuum`，将旧 SQLite 库从 NONE 转为 `INCREMENTAL`。短空闲只处理不超过 200 MB 的库，安静启动或长空闲不限大小。可用空间不足数据库文件和 WAL 大小之和再加 64 MB 时返回 `insufficient_disk`，可稍后重试。
- 确认空闲且 `-wal` 文件至少为 2 MB 时，`maybe_truncate_wal()` 执行 `wal_checkpoint(TRUNCATE)`。

### 变更

- Checkpoint 保留策略（ADR-029）的 `keep_last` 默认值为 **1**，每个线程保留最近一个已封存的父快照。`prune_checkpoints` 删除祖先前，先将增量省略的 `messages` 补全到新的根父快照。回放失败则跳过该线程父链。启用 `drop_subgraph_streams=True` 时，父快照封存后仍可删除已完成的 `tools:*` 和子图流。CLI 接口保持兼容。
- 启动时清理孤立原始记录只读取 ID。宿主可用 `run_idle_maintenance(include_orphan_raw=False)` 跳过此步骤。SQLite 连接设置 `busy_timeout=30s`。
- 日志保留策略（ADR-028）：`run_gc` 清理超过 14 天的 `extract_run`、`gc_*`、`page_regen*` 和 `consolidate` 记录，保留晋升、拒绝等决策。清理本身不写日志。每次提炼覆盖元数据中的 `last_extract_run`，`stats_counts` 可读取该摘要。
- `recall_for_prompt` 默认 `raw_policy=fallback`，仅在没有 Atom、页面或 Episode 候选时使用原始对话。它排除 `session_id` 或 `thread_id` 属于当前会话的原始记录（缺少 `session_id` 时回退到 `thread_id`），包括同会话的其他线程。`memory_search` 继续使用其配置的 `raw_policy`，`always` 可混合原始记录与 Atom。`recall_multi_source` 的评测基线保持不变。
- `psycopg` 加入 `dev` 依赖，此前缺少依赖会导致 `tests/test_postgres.py` 全部跳过。mypy 通过 override 兼容未安装的情形，避免安装后逐行的 `type: ignore[import-not-found]` 在 `--strict` 下报多余忽略。无可用服务器时测试仍会跳过。
- `langgraph-checkpoint-postgres` 和 `psycopg_pool` 纳入开发依赖。原测试只替换构建器、验证缓存，缺依赖时 `_create_postgres_checkpointer` 只能返回 `None`。新增真实 PostgreSQL `Memory` 测试覆盖首次使用前无池、首次使用后获得 `PostgresSaver`、checkpoint 入库并读回，无服务时跳过。为 `ConnectionPool` 补充与运行时 `row_factory=dict_row` 一致的字典行注解，并修复由真实类型暴露的三个 `mypy --strict` 错误。
- GC 跳过某轮清理时以 `debug` 记录原因，减少小时维护产生的 `info` 日志。

### 修复

- 生命周期 GC 原先根据 `_conn` 和 `_ns` 判断 SQLite，导致 PostgreSQL 也执行含 `{ns}_atoms` 和 `?` 占位符的 SQLite 语句。`UndefinedTable` 会中断共享事务，之后的写入和提炼均以 `InFailedSqlTransaction` 失败。`run_gc` 现在先检查后端类型，在当时尚未支持的后端返回空统计，使空闲维护定时器可以继续运行。
- `memory export` 的 `_iter_active_entities` 现按后端选择语句。此前 PostgreSQL 执行对 `{ns}_thread_active_entities` 的 SQLite 查询后，`UndefinedTable` 被捕获却没有回滚，导致同一进程后续写入均报 `InFailedSqlTransaction`。修复后，PostgreSQL 导出也包含 `thread_active_entities`。
- `_reset_if_aborted` 只能恢复仍连接但事务中止的会话。连接因服务重启、网络中断或空闲超时关闭时，`closed` 为 1，`transaction_status` 为 `UNKNOWN`，回滚无效，后续写入会报 `OperationalError: the connection is closed`。`_cursor()` 现在先重连并重新设置会话级 `search_path`，避免查询落入 `public`。显式 `close()` 后、正在执行的 `transaction()` 内和 schema 初始化期间均不重连。失败重拨间隔至少 2 秒。
- 所有 PostgreSQL 数据访问经 `_cursor()` 在执行前清理中止的事务。此前连接进入 `INERROR` 后读写均会失败，只有 `transaction()` 和 `save_raw_batch` 能恢复，其余 27 个写方法及读方法均受影响。schema 初始化和显式 `transaction()` 仍自行处理回滚。

  当时的 PostgreSQL 安装需自行管理保留策略。`run_gc` 跳过 PostgreSQL，`prune_checkpoints` 拒绝执行，两者当时仅支持 SQLite（D46-C / M6）。

## [0.9.1] - 2026-07-13

### 修复

- OpenClaw npm 插件版本升至 0.9.1，与 Python 包同步。

## [0.9.0] - 2026-07-13

### 新增

- `portable adopt` 和 `doctor` 从 `~/.openclaw/openclaw.json` 的 `plugins.entries.octopmemory.config.namespace` 读取 OpenClaw 命名空间，迁移数据直接进入插件实际打开的空间。
- OpenClaw TypeScript 插件通过 `api.registerCommand` 注册 `/octopmemory`，支持 `status / search / show / reindex` 子命令，接口与 memory-core 的 `/dreaming` 相同。
- `sdk-shim.ts` 增加 `ChatCommandContext`、`ChatCommandReply`、`RegisterChatCommandOptions`，`OpenClawPluginApi` 增加可选 `registerCommand?`，运行时检测旧宿主是否支持。

### 修复

- OpenClaw 安装默认写入 `hooks.allowConversationAccess: true`。自 OpenClaw 2026.4.29 起，`agent_end`、`llm_input` 和 `llm_output` 需要显式授权。缺少授权时自动采集不会保存数据，而状态检查可能看似正常。
- OpenClaw 安装显式写入 `namespace`（`openclaw__default`），避免运行时推导出不同命名空间。
- OpenClaw `doctor` 检查 `hooks.allowConversationAccess`。缺失时以退出码 1 结束并给出修复提示。
- OpenClaw `doctor` 也检查 npm 管理的插件目录 `~/.openclaw/npm/projects/*/node_modules/@octop-memory/openclaw`，可识别 `openclaw plugins install` 的安装布局。
- OpenClaw TypeScript 插件的 npm 包名从 `@octopmemory/openclaw-plugin` 更正为 `@octop-memory/openclaw`。
- 删除 `commandAliases` 中无效的 `kind: runtime-slash`，消除新版宿主加载插件时的警告。

## [0.2.0] - 2026-06-18

### 新增

#### L0–L4 记忆流水线
- L0 原始事件使用 `RawEvent` 数据类及带 FTS5 索引的 SQLite 表。事件只追加，为上层保留不可变的原始证据。
- `io/` 异步写入线程批量提交（50 个事件或 200 毫秒），采用指数退避重试 3 次、死信表和 WAL 模式隔离。
- L1 的 `CandidateExtractor` 使用 v2.1 提示词、抗稀释规则与带引用完整性检查的 JSON 解析器，由 `extract_session()` 串联。
- L1 到 L2 的晋升按价值、证据、实体、重复、冲突执行五项检查。规则可直接决策，模糊情形可调用模型，并配有 7 天兜底规则。通过 `PromotionResult` 记录结果。
- L2 `AtomCard` 只追加，使用 `superseded_by` 表达停用链。FTS5 对 `assertion + verbatim_quote + search_terms` 建索引。
- L3 实体为 Atom 提供归属，别名表用于名称归一与指代解析。
- L3 `EntityPage` 保存实体的 Markdown 长文摘要，支持 `dirty` 标记、定时异步再生成和 `headline` 快速读取字段。再生成时原样保留 `## My Notes`。
- L4 日志以追加方式记录晋升、合并、冲突、停用与 GC 操作。

#### 召回流水线（M4）
- `recall_for_prompt_v2` 包含八步：解析查询、路由、多源搜集、重排、多样化、抑制、token 预算和缓存。重排综合 BM25、重要性、置信度、时效和层级先验。
- 每个线程通过 `ActiveEntity` 表和 `thread_state` 辅助函数维护活跃实体 LRU 栈，解析“那个项目”等指代。
- 召回来源包括优先的 `atom`、`page_headline`、`tree`（MemoryNode）和兜底的 `raw`。路由按查询形态选择来源，有时间约束的查询排除树。
- `recall_for_prompt` 提供较简单的 M2.9 基线，使用 Atom 和原始记录，无重排。

#### MemoryNode 树与流水线衔接
- `PromotionWorker._sync_atom_to_tree()` 在晋升成功后把 AtomCard 映射为实体分支下的 MemoryNode 叶节点，用 `metadata["mirror"]="auto"` 区分自动映射与手工内容。树同步失败不会中止晋升。
- `gather_candidates()` 与 `recall_for_prompt_v2` 增加 `"tree"` 来源，层级先验 0.70，位于 Atom 与原始事件之间，token 预算占总量的 30%。

#### 宿主集成
- OpenClaw 插件（`plugins/openclaw/octopmemory/`）通过 TypeScript 启动 Python bridge，注册 `registerMemoryCapability`（D3 路径），提供 `setup / doctor / uninstall / print-config` 子命令。
- Hermes 适配器（`plugins/hermes/octopmemory/`）实现 Python `MemoryProvider`，提供 `install / doctor` 子命令及运行时策略设置。
- Python bridge（`bridge/`）基于 stdio 提供 JSON-RPC 服务，每 30 秒轮询 `host_files`，支持跨系统路径映射。

#### 迁移与生命周期（M5）
- 导入与导出使用可选 gzip 的流式 JSONL，覆盖整个命名空间，包括 raw_events、candidates、atoms、entities、aliases、entity_pages、journal 和 thread_active_entities。
- 命名空间更名支持预览。
- 迁移 schema 时可从 L0 原始事件回填 L1–L4。
- `lifecycle/gc.py` 按可配置的时间阈值清理被拒候选、已停用 Atom 和孤立原始事件。

#### CLI 命令
新增命令组 `raw`、`candidate`、`atom`、`entity`、`journal`、`page`、`recall`、`thread`、`export`、`import`、`migrate`、`backfill`、`gc`、`openclaw`、`hermes`。

#### 开发与测试
- 开发依赖新增 `pytest-asyncio>=0.23`，设置 `asyncio_mode = "auto"`，6 项异步 checkpointer 测试全部通过。
- 共 763 项测试，因缺少 PostgreSQL 环境跳过 13 项。

### 变更
- **破坏性变更**：`save_conversation` 以 `thread_id` 为键执行 upsert，同一 `thread_id` 后续调用会追加消息。现有数据库需要重新创建。
- `ConversationRecord` 和 `ConversationSummary` 新增 `title`。`ConversationSummary` 公开 `ended_at` 和 `message_count`。
- `MemoryNode.metadata` 改为以 JSON 持久化的自由字典，不参与 FTS 索引。上层在其中保存 `entity_id`、`atom_id` 和 `mirror` 引用。
- 无时间约束的查询默认来源由 `("atom", "raw")` 改为 `("atom", "tree", "raw")`。

### 修复
- `migration/export.py` 不再在类型不同的分支中复用 `row` 循环变量，修复 mypy 严格模式的 `[assignment]` 报错。
- `recall/multi_source.py` 中 `_gather_atoms`、`_per_token_atom_search`、`_per_token_raw_search` 和 `_per_token_tree_search` 补全返回类型注解 `list[AtomCard]`、`list[RawEvent]`、`list[MemoryNode]`。

## [0.1.1] - 2026-05-24

### 新增
- `Memory` 类提供统一的记忆存储与召回接口。
- `MemoryBackend` 协议支持替换后端。
- 默认的 `SqliteMemoryBackend` 提供 FTS5 全文检索。
- 数据类型包括 `MemoryNode`、`ConversationRecord`、`Message`、`SearchResult`、`ConversationSummary`。
- 记忆树按根、分支、叶三层组织。
- 命名空间隔离允许多个智能体安全共用一个数据库。
- 后端工厂将 `"sqlite"`、`"postgres"` 和 `"qdrant"` 字符串解析为相应实现。

[Unreleased]: https://github.com/TencentCloud/octop-memory/compare/v1.0.8...HEAD
[0.2.0]: https://github.com/TencentCloud/octop-memory/compare/v0.1.3...v0.2.0
