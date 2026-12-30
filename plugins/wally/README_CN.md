# Wally Harness 与托管 CodeBuddy 接入 Octop Memory

[English](README.md) · **中文**

Wally Open 的两条对话链路共用一个扩展，连接独立部署的
[Octop Memory HTTP MCP 服务](../../SERVER.md)。扩展复用 Wally 的 FastAPI、HTTPX 和数据库连接，
Wally 进程无需安装 Octop Python 包。[独立 CLI 钩子](../harness/README_CN.md#codebuddy-cli)
只用于 Wally 之外的 CodeBuddy。同一对话不要同时安装两者，以免重复召回和采集。

**从仅采集版升级前请检查配置。** 旧配置省略的 `recall` 和 `extract` 都默认为 `true`。
若要保留仅采集模式，**升级前先把两项都设为 `false`**。先等审批和上报完成，再切换
`extract`、MCP 地址、空间或 token。切换后从当时的最新消息开始，跳过旧的待处理回合。
更新代码或配置后必须重启 Wally，不支持热重载。

## 安装或升级

1. 启用服务端提取时，在记忆服务端配置 `llm.endpoint` 和 `llm.model`，用 `llm.api_key_env`
   指定的环境变量提供模型密钥，重启记忆服务。为每个 Wally 账号分别创建独立空间和专用的
   `read,write` 凭据。`review` 权限留给独立审核端。服务端会核对 token 与 `X-Octop-Space` 的绑定。
2. 在扩展目录、代码仓库和 CLI 工作区之外保存以下 JSON 文件，只允许 Wally 服务账号读取。
   `owners` 的键要与 Wally 的实际账号名一致，`instance` 填写该 Wally 数据库独有且稳定的名称。
   两个开关对列出的所有账号生效，都关闭时仍采集原文。

   ```json
   {
     "url": "https://memory.example.com/mcp/",
     "instance": "wally-primary",
     "recall": true,
     "extract": true,
     "owners": {
       "alice": {"space": "alice-private", "token": "<alice-read-write-token>"}
     }
   }
   ```

3. 在 **Wally 服务端**环境中设置 `OCTOP_WALLY_CONFIG`，值为上述 JSON 的绝对路径。
   Docker 部署时只读挂载该文件，并使用服务端容器可访问的 URL。跨机器时使用 HTTPS。
   保持 Wally 扩展功能开启。未指定配置路径时，扩展不工作。
4. 选择一种安装方式。使用[统一 CLI](../../docs/integrations_CN.md#安装宿主适配器)时，先运行 `python -m pip install 'octop-memory[cli]>=1.0.10'`。
   用 Wally 服务账号运行下方第一条命令即可直接安装。若通过 Wally 扩展管理器上传，改用第二条命令生成 ZIP。
   如果目标文件内容不同，先检查差异，再按需加 `--force` 覆盖。

   ```sh
   octop-memory install wally --data-dir "${WALLY_DATA_DIR:?请设置现有 Wally 数据目录}"
   # 或者生成 ZIP，供扩展管理器上传
   octop-memory install wally --zip wally.zip
   ```

   手动安装时，仍可从 octop-memory 仓库根目录复制两个运行文件到 Wally 的已有数据目录，
   也可把它们放在 ZIP 根目录。安装后保留原扩展 ID 并重启 Wally。

   ```sh
   target="${WALLY_DATA_DIR:?请设置现有 Wally 数据目录}/extensions/octop-memory-capture"
   mkdir -p "$target"
   cp plugins/wally/backend.py plugins/wally/wally-extension.yaml "$target/"
   ```

## 验证默认流程

1. 在测试空间中新建 Harness 或托管 CodeBuddy 对话，说出一条带有独特关键词的长期偏好。
   回复完成后，等后台扫描，再用有读取权限的 MCP 客户端调用 `memory_raws(query="<关键词>")`，
   用 `memory_raws(session_id="<返回的 session_id>")` 核对原始问答。会话前缀为
   `wally-harness:server:` 或 `wally-codebuddy:server:`。`extract=false` 时会话 ID 省略
   `server:`，此前仅采集的原文不会进入新会话的提取范围。
2. 单独调用 `memory_candidates(session_id="<返回的 session_id>")` 检查候选。与 Codex 服务端模式相同，
   `memory_capture(extract=true)` 收到新原文后以 `promote=false` 请求提取。
   模型不可用或没有发现值得保留的事实时，可能只有原文。
3. 用独立授权的审核账号核对证据，对确认无误的候选调用 `memory_promote(candidate_ids=["<id>"])`，
   按现有晋升规则检查处理结果。扩展不代为审核，也不为模型注册工具。
4. 待 Atom 生效后，用 `memory_search(query="<关键词>", corpus="atom")` 核对内容。
   同一账号切换到另一条链路，新开对话，用同一关键词提问且不透露答案。
   仅使用测试数据，检查模型输入中的 `[octop memory search]` 是否包含对应片段。

## 运行与限制

- `recall=true` 时，扩展核对账号后将普通用户问题发给 `memory_search`，
  把最多五条已生效的 Atom 片段加入 Harness 前缀或 CodeBuddy 提示词。
  无命中、出错或超过两秒时，对话跳过召回继续执行。片段可能出现在 CLI 参数、会话历史和模型请求里，
  请确认空间内容适合在这些位置使用。
- 后台每两秒按账号扫描 Wally 保存的消息，跳过上一轮尚未完成的账号。首次启用跳过历史，
  只发送同一会话中相邻的用户正文和成功回复，服务端沿用现有过滤与脱敏规则。
  审批中继续等待，失败、中止、斜杠命令、关联任务记录和分仓计划均跳过。
  活跃的 SOP 会话、分仓子会话和全自动模式生成的选项回复也会跳过。
  不发送工具、附件和推理字段。用户或助手粘贴到正文中的内容仍属于对话。
- 持久化 `<data_dir>/octop-memory-capture/` 下的进度文件，其中保存消息编号和启用标记。
  上报失败时后续扫描会重试，期间保持配置和凭据稳定。进度丢失或重新启用扩展时从当时的最新消息开始。
  仅移除账号再以相同凭据添加，可能沿用旧进度。需要从当前开始时请签发新 token。
- 停用扩展会暂停后续查询和采集。会话私有文件仍保留已注入的记忆块，续聊时这些内容可能继续影响回答。
  如果服务启动时扩展已停用，启用后需要重启。
  卸载时先停用，移除扩展、配置和环境变量，重启 Wally 并吊销专用凭据。已写入 Octop 的记录仍会保留。
- 已在 Wally Open `8567ac1` 使用 SQLite 的环境中，用本地模拟模型验证真实 Harness 和托管
  CodeBuddy 2.173.0。采集依赖 Wally 聊天表结构，召回在进程内包装
  `harness_adapter.prepare_harness_message` 和 `cli_turn.start`，升级宿主后需复测。
  独立调用 Wally Harness SDK 不会触发此扩展。Wally 自身使用 PostgreSQL 的场景尚未验证，
  并发写入可能乱序提交，导致漏采。
