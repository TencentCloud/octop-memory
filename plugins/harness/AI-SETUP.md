# 给编码助手的接入说明

先确认 Agent 实际运行在哪里。Octop 内置 Agent 由产品和 octop-harness 接入，在产品内管理。已有安装可以沿用原入口、安装范围和凭据。完整命令见[统一接入指南](../../docs/integrations_CN.md#安装宿主适配器)。

**通用提示词**（填入一个宿主和范围后复制）

> 请按 TencentCloud/octop-memory 仓库的 `plugins/harness/AI-SETUP.md` 为 `<宿主>` 接入记忆，范围是 `<当前用户 / 指定项目 / 指定服务实例>`，使用 `<原有模式 / 共享 HTTP MCP 空间 / 本地库>`。先检查已有配置和本机 CLI 支持的命令，保留原有空间和提取方式。只安装这一项。Wally Harness 和 Wally 托管的 CodeBuddy 共用服务端扩展。凭据由我在本机提供，不要向我索取明文、回显密钥或上传历史对话。请分别报告安装、加载、召回、采集、提取的实际验证结果。未经授权不要写测试数据或审核候选。

## Codex 一次性接入提示词

> 请为本机 Codex 接入 Octop Memory，MCP 地址是 `<MCP 地址>`。先检查 `octop-memory adapters --json` 和 `octop-memory install codex --help`。清单列出 Codex 且安装命令可用时，用 `octop-memory install codex --url <MCP 地址>`，已装旧版独立安装器时也可以用 `octop-memory-harness install --terminals codex --url <MCP 地址>`，二选一。只通过本机环境变量 `OCTOP_MEMORY_TOKEN` 提供专用凭据，不要让我在聊天中粘贴或输出它。保留已有安装范围和模式。首次读写接入默认用服务端提取，请核对服务端已配置 LLM。若我选择当前对话模型，设 `OCTOP_CODEX_EXTRACTION=codex`。若我选择后台提取，请按下方 `codex-background` 说明设置。只读时设置 `OCTOP_CODEX_READ_ONLY=1`。
>
> 安装后请在当前对话检查本次注册的 MCP 工具，包括按需加载的工具。只读查 `memory_get`，读写还要查 `memory_save`，当前对话续轮模式或开启面板同步时还需 `memory_codex_related` 和 `memory_propose`。只检查可用性，不写测试记忆。未发现工具时报告「已配置，当前对话待重载」，重载后在原对话复查。请提醒我审核并信任新钩子，单独说明召回和上报是否实测。

**重载与授权**　在桌面 Codex 按 ⌘K（Windows/Linux 按 Ctrl+K）搜索 MCP，在 MCP 设置中重启服务器连接。CLI 保存配置后退出并恢复原会话，用 `/mcp` 检查。在「设置 → Hooks」或 `/hooks` 审核并信任新钩子。配置文件、独立进程或服务端工具列表都不能证明当前对话已加载。

**提取模式**　在安装器进程中设置以下选项。切换时只重装同一范围的 Codex 适配器。

- `OCTOP_CODEX_READ_ONLY=1` 仅开放 `memory_get`，停用会话上报。
- `OCTOP_CODEX_EXTRACTION=server` 由记忆服务端提取，需要服务端配置 LLM。
- `OCTOP_CODEX_EXTRACTION=codex` 会在 Stop 上报后按需续跑当前模型，消耗 Codex 额度。先用 `memory_codex_related` 核对已有记录。可跳过，或通过一次 `memory_propose(facts=[...])` 提交 1–3 条长期事实、偏好或决定。每条附用户消息 ID 和原文短引，跳过临时指令和纯提问。仅在用户明确要求保存时用 `memory_save`。
- `OCTOP_CODEX_EXTRACTION=codex-background` 让本机 Codex CLI 在后台提取，主对话不续轮。先确认安装器支持此模式、`PATH` 中有 `codex`、`codex login status` 已登录，且用户同意将本轮用户原话和相关记忆发给模型并额外消耗额度。默认模型为 `gpt-6-sol`，可用 `OCTOP_CODEX_BACKGROUND_MODEL` 指定账号可用的模型 ID。不要同时开启面板同步。后台直接调用 MCP，前台仅需 `memory_get` 和 `memory_save`。详见[安装与验证](README_CN.md#codex-mcp)。
- `OCTOP_CODEX_EXTRACTION=octop` 使用 Octop 模型。按「共享记忆」的接入指令配置 `OCTOP_CODEX_REVIEW_URL=<Octop 地址>/api/memory-mcp/codex-review`，使用 HTTPS 或本机回环地址。启用面板同步时安装前另设 `OCTOP_CODEX_PANEL_SYNC=1`，在面板为本终端读写凭据选择模型并点击「应用到终端」。支持同步的钩子会在回合结束时拉取模式，断线时沿用上次成功应用的模式。

## CodeBuddy CLI 自动召回和服务端提取

> 请只为独立运行的 `@tencent-ai/codebuddy-code` 接入 Octop Memory。先核对 Node.js、Python 3.12+（Windows 还需 Git Bash）和服务端提取模型。用本机 `OCTOP_MEMORY_TOKEN` 提供专用读写凭据，不要输出密钥。使用 `octop-memory` 1.0.10 或更高版本的统一 CLI 运行 `octop-memory install codebuddy --url <MCP 地址>`。若继续使用独立安装器，在仓库根目录运行 `python -m pip install --upgrade ./plugins/harness`，再执行 `octop-memory-harness install --terminals codebuddy --url <MCP 地址>`。两种方式选一种。升级仅采集版时也要重装钩子。核对 `UserPromptSubmit` 召回和 `Stop` 采集，提醒我重启 CLI。无需注册 MCP 工具或启用 Codex 自提取。只用获准的新测试会话验证，不上传历史对话。

项目级安装追加 `--project <dir>`，避免全局和项目重复注册。详见 [CodeBuddy CLI](README_CN.md#codebuddy-cli)。Wally 托管的 CodeBuddy 与 Wally Harness 共用下文的 Wally 扩展。

## 其他终端

按实际运行的终端选一个 ID，替换下方示例中的 `codex`。Claude Code、Cursor、Kiro、独立 CodeBuddy CLI 和全量模式 Antigravity 的提取由记忆服务端处理，需要服务端配置 LLM。各终端的配置路径和依赖见[终端安装说明](README_CN.md)。

| 终端 | ID | 安装后核对 |
|---|---|---|
| Claude Code | `claude-code` | `UserPromptSubmit` 召回和 `Stop` 上报 |
| Codex | `codex` | 同名钩子和当前会话的 MCP 工具，只读模式跳过上报 |
| CodeBuddy CLI | `codebuddy` | 独立 CLI 的双钩子和服务端提取 |
| Cursor | `cursor` | `beforeSubmitPrompt` 和 `stop`，检查实际上下文 |
| Kiro | `kiro` | 提示词引导模型调用 MCP 召回，`Stop` 上报。项目模式跳过含凭据的 MCP 条目，需另核对已有 MCP 连接 |
| DSH | `dsh` | 全局 npm 原生插件 `dsh-octop-memory`，重启后核对进程内召回和上报 |
| Antigravity | `antigravity` | 新装默认启用 `PreInvocation` 召回、`Stop` 采集和服务端提取请求。保留 MCP 工具 |

[Antigravity](README_CN.md#antigravity-mcp) 需要 Node.js 18+、Python 3.12+ 和支持原生钩子的宿主。旧安装重装保留原模式。获准开启自动采集后，用 `read,write` 凭据和 `OCTOP_ANTIGRAVITY_MCP_ONLY=0` 重装。若只需 MCP 工具则设为 `1`。只读自动召回用 `OCTOP_ANTIGRAVITY_READ_ONLY=1` 和 `read` 凭据。每次只设一个模式变量。重启后在 CLI `/hooks` 或 IDE `Customizations → Hooks` 核对活动钩子。验证同一轮多次模型调用不会重复注入或采集。

## 规则（必须遵守）

1. 先运行 `octop-memory adapters --json` 和 `octop-memory install <host> --help`。清单表示 CLI 支持哪些适配器。若旧包缺少入口，沿用旧命令，或在 Python 3.12+ 独立虚拟环境中运行 `python -m pip install 'octop-memory[cli]>=1.0.10'` 后复查。不要假设已发布的包或远端 `main` 包含本地改动。
2. 终端使用 `OCTOP_MEMORY_URL`（例如 `http://127.0.0.1:8790/mcp/`，远程用 HTTPS）和本机私密提供的 `OCTOP_MEMORY_TOKEN`。同一 URL 可对应多个空间，每个接入端单独签发最小权限凭据。需要采集时用 `read,write`，审核权限留给独立审核端。不要把密钥写入命令参数、对话、日志或仓库，不要复制安装器的私有配置到项目。
3. 只执行适用的一条安装命令。升级沿用原安装范围，支持项目模式的终端附加 `--project <dir>`（PowerShell 脚本用 `-Project <dir>`）。保留已有的其他钩子和插件。使用统一 CLI 时无需另装 `octop-memory-harness`。

## macOS / Linux

统一 CLI 示例

```sh
octop-memory install codex --url "$OCTOP_MEMORY_URL"
```

旧入口可用 `octop-memory-harness install --terminals codex --url "$OCTOP_MEMORY_URL"`，或从仓库根目录运行 `sh plugins/harness/install.sh --url "$OCTOP_MEMORY_URL" --terminals codex`。

## Windows

统一 CLI 的 PowerShell 示例

```powershell
octop-memory install codex --url $env:OCTOP_MEMORY_URL
```

旧入口可用 `octop-memory-harness install --terminals codex --url $env:OCTOP_MEMORY_URL`，或从仓库根目录运行 `.\plugins\harness\install.ps1 -Url $env:OCTOP_MEMORY_URL -Terminals codex`。

两个旧脚本默认从远端 `main` 获取安装器，依赖 uvx、pipx 或 Python。可用 `OCTOP_MEMORY_REF` 指定远端已有的版本。仅本地源码才有的功能请直接从本地安装。

## Wally、Hermes 和 OpenClaw

这些宿主有自己的配置方式，请跳过上面的终端安装命令。

- [Wally](../wally/README_CN.md)　在服务端执行 `octop-memory install wally --data-dir /path/to/wally-data`，或用 `--zip wally.zip` 打包后上传。仍支持手动复制扩展。将 `OCTOP_WALLY_CONFIG` 指向服务账号私有的 JSON 文件，配置稳定的实例名、每个账号独立的空间和读写凭据，重启 Wally。旧版若需保持仅采集，**升级前**将 `recall` 和 `extract` 都设为 `false`，省略时都默认开启。
- [Hermes](../../docs/integrations_CN.md#hermes)　远程仅用于单用户专属 `HERMES_HOME`。先确认该 profile 不处理群聊或其他用户的请求。在网关实际使用的 Python 环境安装 `octop-memory[cli]>=1.0.10` 并验证 `import octop_memory.adapters.remote`。首装远程模式运行 `octop-memory install hermes --url <MCP 地址>`。已有 provider 时先核对自定义改动，备份后用 `--force` 替换。用 `--local --force` 切回本地。重启网关，检查 `hermes memory status` 和 `octop-memory doctor hermes`。`prefetch` 召回已有 Atom，`sync_turn` 在后台采集原文。只有远程模式默认请求服务端提取。
- [OpenClaw](../../docs/integrations_CN.md#openclaw)　远程模式需要 `octop-memory[cli]>=1.0.10` 提供的 Python bridge，并另行安装从对应 Git 标签构建的 npm 插件。先运行 `octop-memory install openclaw --url <MCP 地址> --dry-run`，备份并核对插件配置，再去掉 `--dry-run` 执行。远程默认 `hybrid` 预取、`agent_end` 采集并请求提取。在所有者私聊中测试。远程需要宿主提供 `memoryAudience.kind=owner-private`、匹配的 Agent ID 和 `assertMemoryAudienceCurrent` 校验。自动流程还要求 `before_prompt_build` 提供 `currentUserMessage`、会话和运行标识。群聊与缺少这些能力的旧宿主请勿宣称自动记忆已生效。可用 `--no-extract` 仅关闭提取。用 `--local` 恢复本地库。重启网关后用 `octop-memory doctor openclaw` 检查配置，核对实际提示词是否出现命中。

**Hermes 和 OpenClaw 的后端选择**　首装省略 `--url` 默认用本地库，原有远程安装重装时保留远程模式。切换后端不迁移历史。远程安装在本机单独提供 `OCTOP_MEMORY_TOKEN`，每个宿主绑定一个可信用户的空间。共用同一空间时仍为每个接入端分别签发 `read,write` 凭据。切换后重启宿主。远程连接失败时检查配置和服务，不得自行切回本地。`doctor` 不验证联网或候选生成，按下方步骤另验。远程提取在记忆服务端配置模型，`capture.extract_on_agent_end=false` 只关闭提取，`privacy.store_raw_content=false` 阻止自动上报原文。

## 自研 Agent

> 请先检查宿主能否接入回合开始和结束事件，按以下一种方式接入。按租户隔离空间，保持会话和线程标识稳定。将召回结果作为参考上下文，避免把它存回用户原话。采集和提取放在回复路径之外，退出前等待后台任务结束。不要为测试自动晋升候选。

- [HTTP MCP](../../SERVER.md) 适合跨进程共享已部署的服务。只注册工具时由模型主动调用。需要自动接入时，回合前调用 `memory_search(query=..., corpus="atom")`，按需用返回的 `path` 调用 `memory_get`。回合成功后用 `memory_capture(source=..., session_id=..., events=..., extract=true)` 发送原始问答。每个事件使用稳定的 `payload.src_key`。服务端提取需要配置 LLM，仅采集时显式传 `extract=false`。
- [Python SDK](../../docs/integrations_CN.md#python-宿主) 适合进程内集成。由宿主调度 `MemoryService.recall`、`capture_turn` 和 `extract`，需要独立审核时显式设置 `promote=False`。其他语言可通过 [JSON-RPC bridge](../../docs/integrations_CN.md#json-rpc-bridge) 使用 stdio 调用 `octopmemory-bridge`。

## 验证（AI 自己做完要报告结果）

1. **已配置**　检查目标范围内的注册项、地址和开关，只报告脱敏结果。**已加载**　重启或重载后在目标进程或当前会话检查钩子、工具或 provider。配置成功不代表已加载。
2. **已采集、已提取**　仅获准后在测试空间开新会话，输入带独特关键词的虚构长期偏好。对于服务端提取，用有权限的独立客户端通过 `memory_raws` 核对原文，再用 `memory_candidates` 核对同一会话的候选。无候选时检查模型配置和提取结果。原文到达不代表已生成候选。候选由独立审核端按流程处理，安装助手不自动晋升。
3. **已召回**　使用已有或经审核生效的 Atom。在全新会话只给关键词，不透露答案，检查真实模型输入是否包含对应片段。只有主动工具的宿主单独记录工具搜索和回读结果。HTTP 200、token 最近访问时间、命中数和模型回答都不足以单独证明自动注入成功。

## 卸载

终端用 `octop-memory uninstall codex`，旧入口用 `octop-memory-harness uninstall --terminals codex`，或运行 `sh plugins/harness/uninstall.sh --terminals codex`（Windows 用 `.\plugins\harness\uninstall.ps1 -Terminals codex`）。将 `codex` 换成原宿主 ID，项目级安装带上原项目参数。`octop-memory uninstall openclaw` 解除记忆槽位绑定并移除 CLI 管理的远程凭据。远程 Hermes 先用 `octop-memory install hermes --local --force` 清除远程连接，再按宿主流程禁用 provider。Wally 使用宿主的卸载流程。移除注册保留记忆库。停用时在服务端撤销不再需要的 token。

## 完成后向用户汇报

报告宿主、范围、使用的入口、权限和提取模式。将加载、采集、提取、召回逐项标为「通过 / 未验证 / 不适用 / 失败」，附脱敏证据和剩余步骤，例如重启、信任钩子或等待独立审核。
