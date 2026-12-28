## Summary / 改动摘要

<!-- What does this PR change and why? / 简要说明本次改动内容与原因。 -->

## Related issue / 关联 Issue 或讨论

<!-- Link the Issue or Discussion (e.g. `Fixes #123`). First-time external contributors do NOT need to edit `docs/agent/*` or the GitHub Wiki — maintainers will help sync those during review. -->
<!-- 关联对应 Issue 或 Discussion（例如 `Fixes #123`）。首次参与的外部贡献者无需手改 `docs/agent/*` 或双语 Wiki，维护者会在评审时协助同步。 -->

## Target branch / 目标分支

- [ ] Base is **`develop`** (feature / fix / docs — default / 日常功能、修复与文档默认合入 `develop`)
- [ ] Base is **`main`** (`release/*` or `hotfix/*` only / 仅限发版或紧急热修)

## Type of change / 改动类型

- [ ] Bug fix / 缺陷修复
- [ ] New feature / 新功能
- [ ] Breaking change / 破坏性变更
- [ ] Documentation or examples / 文档或示例
- [ ] Refactor, chore, or CI / 重构、杂项或 CI
- [ ] Release or hotfix / 发版或热修

## Test plan / 验证方式

<!-- How did you verify this? Include commands run (e.g. `make all`). / 请说明验证方式与执行的命令（如 `make all`）。 -->

- [ ] `make all` passes locally / 本地 `make all` 通过
- [ ] Added or updated behavior tests with synthetic data / 已补充或更新基于合成数据的行为测试

## Checklist / 提交检查项

- [ ] PR title is in English (unless another language was explicitly requested) / PR 标题默认使用英文
- [ ] Updated `CHANGELOG.md` if user-facing (optional for first-time PRs — maintainers can help) / 若影响用户行为，可补充 `CHANGELOG.md`（首次外部 PR 可由维护者代补）
- [ ] Updated affected user docs (`README.md` / `README_CN.md` / `docs/integrations*.md`, if needed) / 同步更新受影响的用户文档（如需要）
- [ ] *(Maintainers / coding agents)* Synchronized `docs/agent/*` and GitHub Wiki when architecture, risks, or public contracts changed
