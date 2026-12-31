# octop-memory-harness

[English](README.md) · **中文**

本安装器连接独立的 HTTP MCP 记忆服务。Codex、Claude Code、Cursor 和[独立 CodeBuddy CLI](#codebuddy-cli) 使用回合钩子。Kiro 提示模型搜索，DSH 使用原生插件，[Antigravity](#antigravity-mcp) 支持 MCP 和原生回合钩子。Wally 托管的 CodeBuddy 请使用 [Wally 扩展](../wally/README_CN.md)。

## 统一 CLI

从 `octop-memory` 1.0.10 起，[宿主适配器安装入口](../../docs/integrations_CN.md#安装宿主适配器)包含相同的终端脚本。
运行 `python -m pip install 'octop-memory[cli]>=1.0.10'`，再运行 `octop-memory adapters`。设置好 `OCTOP_MEMORY_TOKEN` 后，
每次安装只需选择一条命令。

```bash
octop-memory install codex --url http://127.0.0.1:8790/mcp/
```

该命令等价于 `octop-memory-harness install --terminals codex --url http://127.0.0.1:8790/mcp/`。
两种命令使用相同的配置和钩子路径。卸载时执行 `octop-memory uninstall codex`，项目级安装请加上原来的
`--project <dir>`。如需单独安装终端包，可继续使用下面的独立安装器。

## 快速安装（一行）

旧脚本默认从远端 `main` 安装。如需使用本地改动，请按下方说明从本地安装。下例假定已在本机私下设置 `OCTOP_MEMORY_TOKEN`，请替换服务地址。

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

脚本优先用 `uvx`/`pipx`，都没有时用 `python3 -m venv` 建临时环境安装 `octop-memory-harness`，
凭据保存在用户目录。安装完成后请清除临时环境变量。

要交给本机 Codex 安装，复制 [一次性接入提示词](./AI-SETUP.md#codex-一次性接入提示词)，再通过本机提供凭据。其他终端的助手接入说明也在同一页。

## 手动安装

发布版使用 `pip install octop-memory-harness`，当前源码在仓库根目录用 `python -m pip install ./plugins/harness`。任选其一。然后用专用的 `OCTOP_MEMORY_TOKEN` 执行以下命令。

```bash
octop-memory-harness install --terminals codex --url https://memory.example.com/mcp/
```

- `--terminals codex`：选择一个终端。每个终端使用自己的 token，分别安装
- `--project /path/to/repo` DSH 仅支持全局。其他终端只注册到这个项目（hook 脚本和含 token 的 `config.json` 仍留在用户目录）
- 卸载：`octop-memory-harness uninstall [--terminals …] [--project …]`

安装器不内置任何凭据：token 由你在运行时传入，按接入方式保存在用户目录。带 hook 的终端将凭据保存在本机私有的 `config.json` 中。

## 支持的终端

| 终端 | hooks 目录 | 注册位置 | 说明 |
|------|-----------|---------|------|
| Claude Code | `~/.claude/hooks-events/` | `~/.claude/settings.json` | UserPromptSubmit 召回 + Stop 上报 |
| Kiro | `~/.kiro/hooks/` | `~/.kiro/hooks/*.json` | 提示模型调用 MCP 搜索，`Stop` 采集，项目模式另配 MCP |
| DSH | — | `~/.dsh/bundles/dsh-octop-memory/` + profile | 原生插件 `dsh-octop-memory`（npm 安装，进程内召回/上报），不装 hook 桥接 |
| Codex | `~/.codex/hooks/` | `~/.codex/config.toml`，hooks 可沿用现有 `hooks.json` | UserPromptSubmit 召回 + Stop 上报，MCP 开放 `memory_get` 和 `memory_save` |
| Cursor | `~/.cursor/hooks/` | `~/.cursor/hooks.json` | `beforeSubmitPrompt` 召回和 `stop` 采集，不注册 MCP 工具 |
| CodeBuddy CLI | `~/.codebuddy/octop-memory/` | `~/.codebuddy/settings.json` | `UserPromptSubmit` 召回 + `Stop` 采集并请求服务端提取 |
| Antigravity | `~/.octop-memory/antigravity/<scope>/hooks/` | 全局或项目 `hooks.json`、`mcp_config.json` | 新装默认 `PreInvocation` 召回和 `Stop` 上报，可选只读或仅 MCP |

DSH 原生插件在独立仓库发布：<https://github.com/ArvinQi/dsh-octop-memory>。

## CodeBuddy CLI

两个钩子已用独立运行的 `@tencent-ai/codebuddy-code` 2.173.0 和本地模拟模型验证。
Wally Harness 和 Wally 托管的 CodeBuddy 请只用 [Wally 扩展](../wally/README_CN.md)。

CodeBuddy 沿用 Codex 的服务端提取模式。`UserPromptSubmit` 将当前问题发给
`memory_search(corpus="atom")`，把命中的已生效 Atom 注入上下文。`Stop` 在后台调用
`memory_capture`，以 `source=codebuddy`、`extract=true` 上报用户原文和最终回复，跳过工具结果和推理内容。
安装器不为模型注册 MCP 工具，也不开启 Codex 自提取。

### 安装或升级

1. 在[记忆服务端](../../SERVER.md)配置 `llm.endpoint` 和 `llm.model`，通过
   `llm.api_key_env` 指定的服务端环境变量提供模型密钥，重启服务。将本机
   `OCTOP_MEMORY_TOKEN` 设为该终端专用的 `read,write` 空间凭据。`review` 权限留给独立的审核端。
2. 准备 Node.js 和 Python 3.12+，Windows 还需 Git Bash。可在 CLI 环境中用 `OCTOP_PYTHON`
   指定解释器。使用[统一 CLI](#统一-cli) 时执行 `octop-memory install codebuddy --url http://127.0.0.1:8790/mcp/`。
   使用独立安装器时，在仓库根目录运行以下两条命令。从仅采集版本升级时要重新安装钩子。

```bash
pip install --upgrade ./plugins/harness
octop-memory-harness install --terminals codebuddy --url http://127.0.0.1:8790/mcp/
```

全局和项目级二选一。仅对单个项目启用时加 `--project <dir>`。项目的 `<dir>/.codebuddy/settings.local.json`
只注册钩子命令，脚本和凭据存放在 `~/.codebuddy/octop-memory-projects/<hash>/`。重启 CLI 后从当前回合开始采集，
续聊时也不补传历史。旧版 `cb:<session_id>` 的原文不进入新版 `cb:server:<session_id>` 会话的提取范围。
上报失败后，同一会话下次触发 `Stop` 时可重试。

### 验证采集、提取和召回

1. 在测试空间里说出一条带有独特关键词的长期偏好。收到回复后，检查钩子目录下的 `octop-hook.log`，
   确认有 `source=codebuddy`、`http=200` 且 `imported` 大于零。用日志里的 `session` 值替换 `<session_id>`，
   在该空间的 MCP 客户端调用 `memory_raws(session_id="cb:server:<session_id>")` 核对原文。
2. 单独调用 `memory_candidates(session_id="cb:server:<session_id>")` 检查候选。服务端收到新原文后以
   `promote=false` 请求提取。模型不可用或没有发现值得保留的事实时，可能只有原文。
3. 用独立授权的审核账号核对证据。对确认无误的候选调用 `memory_promote(candidate_ids=["<id>"])`，
   根据现有晋升规则检查处理结果。
4. 待 Atom 生效后，新开会话，用同一关键词提问且不透露答案。查看日志中 `urecall.codebuddy` 的
   `hits` 是否大于零，再用 `memory_search(query="<关键词>", corpus="atom")` 核对命中的内容。

卸载两个钩子时运行 `octop-memory-harness uninstall --terminals codebuddy`，项目级安装需带上原来的 `--project <dir>`。

## Antigravity MCP

需要支持[原生钩子](https://antigravity.google/docs/hooks/)的 Antigravity、Node.js 18+ 和 Python 3.12+。先用本机环境变量 `OCTOP_MEMORY_TOKEN` 提供这个安装独用的空间凭据。全量模式用 `read,write`，审核权限留给独立审核端。

```bash
octop-memory install antigravity --url http://127.0.0.1:8790/mcp/
```

也可用对应源码的 `octop-memory-harness install --terminals antigravity --url https://memory.example.com/mcp/`。全局和 `--project <dir>` 选一个范围。安装后清除临时环境变量。

| 模式 | 安装前设置 | 验证 |
|---|---|---|
| 自动召回和采集 | 首装默认。旧版仅 MCP 升级时设置 `OCTOP_ANTIGRAVITY_MCP_ONLY=0` | `PreInvocation` 注入相关 Atom。`Stop` 采集本轮原文并请求服务端提取 |
| 自动召回 | `OCTOP_ANTIGRAVITY_READ_ONLY=1`，配合 `read` 凭据 | 只有 `PreInvocation`，没有 `Stop` |
| 仅 MCP | `OCTOP_ANTIGRAVITY_MCP_ONLY=1` | 无回合钩子。主动调用 `memory_search`，把返回的 `path` 交给 `memory_get` |

重装不设置开关会保留原模式，旧版纯 MCP 用户也一样。每次只设置一个开关。所有模式都保留 MCP 工具，允许的操作由服务端 token 决定。**只读接入须显式选择只读模式并签发只读凭据**，安装器不会从 token 推断权限。

- 全局注册在 `~/.gemini/config/` 下。`mcp_config.json` 含端点和授权请求头，`hooks.json` 注册启用的钩子。
- 项目注册在 `.agents/` 下。`mcp_config.json` 启动本机 Python stdio 转发器，`hooks.json` 注册启用的钩子。凭据保留在用户目录。请逐机安装，核验工作区后再信任项目钩子。
- 重启并用 CLI 的 `/hooks` 或 IDE 的 `Customizations → Hooks` 核对已加载的事件。钩子目录为 `~/.octop-memory/antigravity/<scope>/hooks/`，`<scope>` 为 `global` 或项目路径摘要。结合 `octop-hook.log` 和[分阶段验证](../../docs/integrations_CN.md#启用与验证)，检查同一轮多次模型调用不会重复注入，历史和注入片段没有写回。钩子只接受官方目录下的 transcript。若最后 4 MiB 中找不到完整问答，则跳过采集。
- 按原范围执行 `octop-memory uninstall antigravity` 或 `octop-memory-harness uninstall --terminals antigravity`，项目安装加上原来的 `--project <dir>`。

## Codex MCP

安装器注册 Streamable HTTP MCP。`http_headers_helper` 从权限为 `0600` 的本机 hook 配置读取凭据，TOML 只保存端点和辅助命令。Agent 可用 `memory_get` 展开召回结果附带的 `path`，也可用 `memory_save` 保存用户明确要求记住的信息。

使用读写 Token 时，安装前可设置 `OCTOP_CODEX_EXTRACTION=codex`。Stop 上报本轮原文后，如果有可引用的用户消息，就让当前 Codex 对话模型续跑一轮，消耗 Codex 模型额度。每轮可以跳过或一次通过 `memory_propose(facts=[...])` 提交 1–3 条有原话依据的事实。每条正文只写一个可独立更新的事实、偏好或决定，另附对应用户消息的 ID 和原文短引。用户明确要求长期保存时仍可用 `memory_save`。设置 `OCTOP_CODEX_EXTRACTION=server` 并重新安装可恢复服务端提取。安装器和服务端都需要支持候选提议。

**用 Codex CLI 在后台提取**　请使用从当前源码构建的安装器，在本机通过 `OCTOP_MEMORY_TOKEN` 私密提供专用读写凭据。安装时要能从 `PATH` 找到 `codex`。先检查 CLI 登录状态，选择不依赖 `config.toml` 中自定义服务商的可用模型。后台进程会将本轮可引用的用户原话和相关记忆发送给模型，额外消耗 Codex 额度。

```bash
codex login status
OCTOP_CODEX_EXTRACTION=codex-background \
  OCTOP_CODEX_BACKGROUND_MODEL=gpt-6-sol \
  octop-memory install codex --url http://127.0.0.1:8790/mcp/
```

后台模型默认为 `gpt-6-sol`。要换模型，请将 `OCTOP_CODEX_BACKGROUND_MODEL` 设为目标模型 ID，按原安装范围重跑上述命令。保持 `OCTOP_CODEX_PANEL_SYNC` 关闭。主对话保留原模型、`memory_get` 和 `memory_save`，Stop 将复核任务排入后台队列，主对话不会续轮。在获准的测试空间中，可通过记忆概览核对最近一次 Codex 复核的模型和候选数。复核完成也可能没有候选。

后台进程按需启动。在钩子目录的 `octop-hook.log` 中查看完成或失败记录。本地队列保存轮次元数据和证据 ID。失败任务会在相同连接和模型的后续 Stop 中最多重试三次。提案响应丢失时，重试可能再次消耗额度。队列下次打开时会清理超过七天的任务。失败不会自动切换到其他提取模式。

Codex 自提取会先调用 `memory_codex_related`；Octop 代提取从同一服务读取规则和相关记录。模型逐句判断意图与适用期限，只提交长期事实、偏好或要求。临时指令和纯提问跳过。通过核验的重复陈述会给同一条记忆追加原话证据。即便用户明确改口，替换旧值也需要人工批准。批准前旧值继续生效，批准后保留历史。审核期间如果证据发生变化，请重新打开草稿再审批。

使用只读凭据时设置 `OCTOP_CODEX_READ_ONLY=1`，仅开放 `memory_get` 并停用会话上报。安装后在「设置 → MCP Servers」重启连接，并用 `/mcp` 检查工具列表。在「设置 → Hooks」或 CLI 的 `/hooks` 审核并信任新钩子。

## DSH 版本兼容

DSH 原生插件 `dsh-octop-memory` 在 `package.json` 声明 `dsh.engines.dsh` / `peerDependencies`
（当前 `>= 0.2.0`，已在 `0.2.2-rc.1` 验证）。安装器拉取的版本会带上这个约束，DSH 版本过低时
插件不会加载，安装日志会提示。

## 对话记录怎么上报

终端在本机解析 transcript。Antigravity 通过原生钩子定位当前回合。以下终端的 `Stop` / `stop` 钩子把新增字节交给本地
`lib/octop_ingest.py`（随安装器一起复制），由它按终端格式解析成
`user_message` / `assistant_message` 事件，再调用 `memory_capture(events=[...])`：

- 解析在客户端完成，服务端只有一条写入路径（`MemoryRuntime.capture`），脱敏、
  回声保护、长度限制统一生效
- 大多数钩子把读取进度保存在 `octop-transcript-state.json`。CodeBuddy 在钩子目录下按会话
  原子写入 `codebuddy/state/<digest>.json`。更换 URL 或 token 后从新回合开始，旧凭据的待传内容
  不会补发给新凭据。即使 HTTP 返回 200，工具报告失败时也会保留待传进度。
- 支持 Claude Code / Kiro / Codex / Cursor / CodeBuddy CLI 的 JSONL 格式（解析器在
  `octopmemory_harness/hook_scripts/lib/transcript.py`）

## 配置

`config.json` 形状（安装器写入）：

```json
{
  "url": "https://memory.example.com/mcp/",
  "token": "omcp_…",
  "tokenHeader": "Authorization"
}
```

服务端按签发的 token 记录用量。要禁用某个接入端，撤销它的 token，同一空间的其他终端可以继续使用。

## 验证

```bash
# 召回：提问前 hook 会打一行 hits=… http=200
tail -f ~/.claude/hooks-events/octop-hook.log

# 上报：Stop 后应看到 imported=N http=200
tail -f ~/.claude/hooks-events/octop-hook.log
```

## 脱敏

安装器、hooks 与文档里不包含任何内部域名、员工姓名或实例凭据；token 只在运行时由用户传入。
