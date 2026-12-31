"""Public maintenance-document contracts, independent of dates and Git history."""

from __future__ import annotations

import json
import re
from pathlib import Path
from urllib.parse import unquote, urlsplit

import pytest

ROOT = Path(__file__).resolve().parents[1]
PUBLIC_FILES = [
    ROOT / "ACKNOWLEDGMENTS.md",
    ROOT / "AGENTS.md",
    ROOT / "CODE_OF_CONDUCT.md",
    ROOT / "CONTRIBUTING.md",
    ROOT / "README.md",
    ROOT / "README_CN.md",
    ROOT / "SERVER.md",
    *sorted((ROOT / "docs").glob("*.md")),
    *sorted((ROOT / "docs" / "agent").glob("*.md")),
    *sorted((ROOT / ".github" / "ISSUE_TEMPLATE").glob("*.yml")),
    ROOT / ".github" / "pull_request_template.md",
    ROOT / "plugins" / "harness" / "README.md",
    ROOT / "plugins" / "harness" / "README_CN.md",
    ROOT / "plugins" / "harness" / "AI-SETUP.md",
    ROOT / "plugins" / "wally" / "README.md",
    ROOT / "plugins" / "wally" / "README_CN.md",
    ROOT / "plugins" / "openclaw" / "octopmemory" / "README.md",
    ROOT / "plugins" / "hermes" / "octopmemory" / "README.md",
    ROOT / "plugins" / "hermes" / "octopmemory" / "after-install.md",
]
MAINTAINER_FILES = [
    ROOT / "AGENTS.md",
    ROOT / "CONTRIBUTING.md",
    *sorted((ROOT / "docs" / "agent").glob("*.md")),
]


def test_documentation_keeps_engineering_docs_and_bilingual_integration_guide() -> None:
    assert {path.name for path in (ROOT / "docs").glob("*.md")} == {
        "README.md",
        "integrations.md",
        "integrations_CN.md",
    }
    assert {path.name for path in (ROOT / "docs" / "agent").glob("*.md")} == {
        "HANDOFF.md",
        "PROJECT_MAP.md",
        "DECISIONS.md",
        "TEST_MATRIX.md",
        "KNOWN_RISKS.md",
        "GLOSSARY.md",
        "README_AUDIT.md",
    }
    assert not (ROOT / "CLAUDE.md").exists()
    assert (ROOT / "AGENTS.md").read_text(encoding="utf-8").startswith("# AGENTS.md\n")


@pytest.mark.parametrize("path", MAINTAINER_FILES, ids=lambda path: path.name)
def test_maintainer_docs_have_no_chinese_prose(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    text = re.sub(r"```.*?```", "", text, flags=re.DOTALL)
    text = re.sub(r"`[^`]+`", "", text)
    # Legacy fragment aliases may contain Chinese; they are not visible prose.
    text = re.sub(r"<[^>]+>", "", text)
    assert not re.search(r"[\u3400-\u4dbf\u4e00-\u9fff]", text), f"{path.relative_to(ROOT)}: Chinese prose"


@pytest.mark.parametrize(
    ("english", "chinese"),
    [
        (ROOT / "README.md", ROOT / "README_CN.md"),
        (ROOT / "docs" / "integrations.md", ROOT / "docs" / "integrations_CN.md"),
        (ROOT / "plugins" / "harness" / "README.md", ROOT / "plugins" / "harness" / "README_CN.md"),
        (ROOT / "plugins" / "wally" / "README.md", ROOT / "plugins" / "wally" / "README_CN.md"),
    ],
    ids=["readme", "integrations", "harness_plugin_readme", "wally_plugin_readme"],
)
def test_user_docs_link_to_their_translation(english: Path, chinese: Path) -> None:
    for source, target in ((english, chinese), (chinese, english)):
        text = source.read_text(encoding="utf-8")
        assert f"]({target.name})" in text or f'href="{target.name}"' in text


@pytest.mark.parametrize(
    ("suffix", "heading", "anchor"),
    [("", "Install a host adapter", "install-a-host-adapter"), ("_CN", "安装宿主适配器", "安装宿主适配器")],
    ids=["en", "zh"],
)
def test_quick_start_matches_installer_catalog(suffix: str, heading: str, anchor: str) -> None:
    filename = f"integrations{suffix}.md"
    text = (ROOT / "docs" / filename).read_text(encoding="utf-8")
    guide = text.split(f"\n## {heading}\n", 1)[1].split("\n## ", 1)[0]
    commands = re.findall(r"^\| ([^|]+) \| `octop-memory install ([^`]+)` \|", guide, re.MULTILINE)
    expected = set()
    for manifest in (ROOT / "plugins").glob("*/adapter.json"):
        host = json.loads(manifest.read_text(encoding="utf-8"))
        command = host["id"]
        if host["installer"] in {"terminal", "hermes", "openclaw"}:
            command += " --url http://127.0.0.1:8790/mcp/"
        elif host["installer"] == "wally":
            command += " --data-dir /path/to/wally-data"
        expected.add((host["label"], command))
    assert expected and sorted(commands) == sorted(expected)
    for entry in (ROOT / f"README{suffix}.md", ROOT / "docs" / "README.md"):
        links = entry.read_text(encoding="utf-8")
        assert f"{filename}#{anchor})" in links
        assert "plugins/harness/AI-SETUP.md)" in links


@pytest.mark.parametrize("filename", ["README.md", "README_CN.md"])
def test_harness_guides_cover_each_terminal_once(filename: str) -> None:
    guide = (ROOT / "plugins" / "harness" / filename).read_text(encoding="utf-8")
    for terminal in ("Claude Code", "Kiro", "DSH", "Codex", "Cursor", "CodeBuddy CLI", "Antigravity"):
        assert guide.count(f"| {terminal} |") == 1, terminal
    assert "## CodeBuddy CLI" in guide
    assert "octop-memory-harness install --terminals codebuddy" in guide
    assert "octop-memory-harness uninstall --terminals codebuddy" in guide
    assert f"](plugins/harness/{filename}#codebuddy-cli)" in (ROOT / filename).read_text(encoding="utf-8")
    assert "## Antigravity MCP" in guide
    assert "octop-memory-harness install --terminals antigravity" in guide
    assert "OCTOP_MEMORY_TOKEN" in guide
    assert f"](plugins/harness/{filename}#antigravity-mcp)" in (ROOT / filename).read_text(encoding="utf-8")


@pytest.mark.parametrize("path", PUBLIC_FILES, ids=lambda path: path.name)
def test_public_docs_have_no_calendar_log_or_personal_paths(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    forbidden_patterns = {
        "calendar date": r"\b20\d{2}(?:[-/]\d{1,2}[-/]\d{1,2}|年\d{1,2}月\d{1,2}日|\d{4})\b",
        "personal home path": r"(?:/Users/|/home/|[A-Za-z]:\\Users\\)[^\s/\\]+[/\\]",
        "private key": r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----",
        "access token": r"\b(?:ghp_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,}|sk-(?:proj-)?[A-Za-z0-9_-]{30,})\b",
    }
    for label, pattern in forbidden_patterns.items():
        # Report the category and path, never echo potentially sensitive matches.
        assert not re.search(pattern, text), f"{path.relative_to(ROOT)}: {label}"


@pytest.mark.parametrize("path", PUBLIC_FILES, ids=lambda path: path.name)
def test_public_doc_local_links_exist(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    text = re.sub(r"```.*?```", "", text, flags=re.DOTALL)
    targets = re.findall(r"\]\(([^)]+)\)", text)
    targets += re.findall(r"""(?:src|href)=["']([^"']+)["']""", text)
    for target in targets:
        parsed = urlsplit(target)
        repository_prefix = "/TencentCloud/octop-memory/blob/main/"
        if parsed.netloc == "github.com" and parsed.path.startswith(repository_prefix):
            destination = ROOT / unquote(parsed.path.removeprefix(repository_prefix))
        elif parsed.scheme or parsed.netloc or not parsed.path:
            continue
        else:
            destination = path.parent / unquote(parsed.path)
        destination = destination.resolve()
        assert destination.is_relative_to(ROOT), f"{path.relative_to(ROOT)}: link outside repository"
        assert destination.exists(), f"{path.relative_to(ROOT)}: broken local link {target}"
