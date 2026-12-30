# Acknowledgments

Thank you to everyone who has helped build and improve **Octop Memory** — whether by contributing code and documentation, diagnosing subtle bugs, proposing architecture improvements, or submitting sanitized bad case reports.

GitHub's [Contributors graph](https://github.com/TencentCloud/octop-memory/graphs/contributors) and automatic Release Notes track merged commits and PRs. This document additionally recognizes **PR contributors**, **issue reporters**, and **Octop Memory Officers (记忆官)** whose feedback shapes the project even when it does not show up as a commit.

## Code & Documentation Contributors

Alphabetical list of community and cross-team PR contributors (in addition to core repository maintainers listed on the [GitHub Contributors](https://github.com/TencentCloud/octop-memory/graphs/contributors) page):

| Contributor | Notable contributions |
|---|---|
| [@66cmw](https://github.com/66cmw) | Guard `EntityPage` regeneration against stale writebacks ([#24](https://github.com/TencentCloud/octop-memory/pull/24)) |
| [@ArvinQi](https://github.com/ArvinQi) | Harness terminal client plugin ([#47](https://github.com/TencentCloud/octop-memory/pull/47)), recall token-coverage admission floor ([#56](https://github.com/TencentCloud/octop-memory/pull/56)), standalone HTTP MCP service with space isolation and per-client tokens ([#59](https://github.com/TencentCloud/octop-memory/pull/59)) |
| [@fancyboi999](https://github.com/fancyboi999) | PostgreSQL lifecycle GC support and pass-starvation fix ([#69](https://github.com/TencentCloud/octop-memory/pull/69)) |
| [@fengyue-xve](https://github.com/fengyue-xve) | PostgreSQL idle connection release ([#7](https://github.com/TencentCloud/octop-memory/pull/7)), Hermes `llm`/`extraction` config forwarding & subdirectory install docs ([#15](https://github.com/TencentCloud/octop-memory/pull/15), [#16](https://github.com/TencentCloud/octop-memory/pull/16)), Windows rooted host-file glob fix ([#26](https://github.com/TencentCloud/octop-memory/pull/26)) |
| [@haiyu614](https://github.com/haiyu614) | Default `max_tokens` budget for extraction completions ([#6](https://github.com/TencentCloud/octop-memory/pull/6)) |
| [@HankGuo](https://github.com/HankGuo) | Honor `session_id` filter in standalone MCP `memory_candidates` ([#75](https://github.com/TencentCloud/octop-memory/pull/75)) |
| [@Iamgs05](https://github.com/Iamgs05) | Accept the command-level `--json` flag for `atom list` and `recall` ([#94](https://github.com/TencentCloud/octop-memory/pull/94)) |
| [@Juanjuanoio](https://github.com/Juanjuanoio) | Keep authenticated MCP requests running after usage-counter write errors ([#106](https://github.com/TencentCloud/octop-memory/pull/106)) |
| [@liukewia](https://github.com/liukewia) | Release merge confirmation ([#137](https://github.com/TencentCloud/octop-memory/pull/137)) and task-specific agent guides ([#147](https://github.com/TencentCloud/octop-memory/pull/147)) |
| [@mig-builds](https://github.com/mig-builds) | SQLite walkthrough of decision replacement and evidence history ([#98](https://github.com/TencentCloud/octop-memory/pull/98)) |
| [@sofar-3rd](https://github.com/sofar-3rd) | Standalone HTTP MCP quickstart ([#97](https://github.com/TencentCloud/octop-memory/pull/97)) |
| [@sravan793](https://github.com/sravan793) | Installation hint for missing dependencies in the standalone MCP service ([#91](https://github.com/TencentCloud/octop-memory/pull/91)) |
| [@TrueFurina](https://github.com/TrueFurina) | Batched session extraction & durable cursor persistence ([#29](https://github.com/TencentCloud/octop-memory/pull/29)), manual-document audit `uncertain` cursor handling ([#33](https://github.com/TencentCloud/octop-memory/pull/33)) |
| [@vicfei](https://github.com/vicfei) | PostgreSQL checkpointer checkout liveness probe ([#3](https://github.com/TencentCloud/octop-memory/pull/3)), SQLite orphaned connection cleanup on thread-ident reuse ([#5](https://github.com/TencentCloud/octop-memory/pull/5)) |
| [@Yusyer174](https://github.com/Yusyer174) | Bilingual recall evaluation cases for negative queries and questions ([#95](https://github.com/TencentCloud/octop-memory/pull/95)) |

## Issue Reporters & Community Feedback

Alphabetical list of contributors who filed actionable bug reports, root-cause analyses, or design proposals:

| Contributor | Reports & feedback |
|---|---|
| [@AceJY](https://github.com/AceJY) | Hermes `llm`/`extraction` config drop & broken install paths ([#9](https://github.com/TencentCloud/octop-memory/issues/9), [#10](https://github.com/TencentCloud/octop-memory/issues/10)), episode recall routing gap ([#18](https://github.com/TencentCloud/octop-memory/issues/18)) |
| [@adogshz](https://github.com/adogshz) | Early diagnosis & proposal for the manual-document `uncertain` audit loop ([#28](https://github.com/TencentCloud/octop-memory/pull/28)) |
| [@fancyboi999](https://github.com/fancyboi999) | Dangling tree leaves after `deprecate_atom()` / `run_gc()` ([#70](https://github.com/TencentCloud/octop-memory/issues/70)), preserving Episode-referenced raw events during GC ([#71](https://github.com/TencentCloud/octop-memory/issues/71)) |
| [@HankGuo](https://github.com/HankGuo) | `memory_candidates` ignoring `session_id` filter ([#74](https://github.com/TencentCloud/octop-memory/issues/74)) |
| [@henryZhouLikeStudy](https://github.com/henryZhouLikeStudy) | Candidate semantic deduplication and stable fingerprinting analysis ([#27](https://github.com/TencentCloud/octop-memory/issues/27)) |
| [@Juanjuanoio](https://github.com/Juanjuanoio) | Usage-counter write failures rejecting authenticated MCP requests ([#105](https://github.com/TencentCloud/octop-memory/issues/105)) |
| [@leidake](https://github.com/leidake) | Unbounded extraction session batching & in-memory cursor restart bug ([#25](https://github.com/TencentCloud/octop-memory/issues/25)) |
| [@ningblue](https://github.com/ningblue) | Interrogative recall bad case report ([#53](https://github.com/TencentCloud/octop-memory/issues/53)) |
| [@vincentyang2026](https://github.com/vincentyang2026) | False positives in Chinese conflict detection ([#109](https://github.com/TencentCloud/octop-memory/issues/109)) |

## Bad Case Contributors & Octop Memory Officers (记忆官)

Sanitized real-world bad cases submitted via the [Bad Case Report template](.github/ISSUE_TEMPLATE/bad_case_report.yml) (or promoted from [GitHub Discussions](https://github.com/TencentCloud/octop-memory/discussions)) and adopted into our official regression suite (`evals/` / `tests/`, labeled `eval-adopted`) are credited here.

*No community-submitted eval cases have been merged yet — [submit the first Bad Case Report](https://github.com/TencentCloud/octop-memory/issues/new?template=bad_case_report.yml) to join this section!*

## Attribution Policy

- **Merged PRs:** Credited in [CHANGELOG.md](CHANGELOG.md) (`by @username`), GitHub Release notes, and this file.
- **Adopted issue & bad case reports:** Credited in [CHANGELOG.md](CHANGELOG.md) when fixed or incorporated into `evals/`, and listed in this file.
- **Updates & opt-out:** If your entry is missing, outdated, or you prefer to change or remove your listing, please open a PR or let a maintainer know.
