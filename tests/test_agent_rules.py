"""The rules for agents: AGENTS.md for every file, `.claude/rules/<area>.md` for one area each.

Claude Code reads CLAUDE.md, which imports AGENTS.md, and loads an area's file when it reads a
file the area's `paths` name; any other agent reads AGENTS.md, whose index names the area files.
What is held here is that layout: a rule is in one place, every area file is in the index and is
loaded for files that exist, and the file every session reads stays the short one.
"""

from __future__ import annotations

import importlib.util
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
AREAS = ROOT / ".claude" / "rules"
# The sections of AGENTS.md: what holds for every file. A section about one area goes in its file.
EVERY_FILE = ["DB connections and request lifetime", "Streams", "Side effects never break a request",
              "Security and logs", "Lint and config"]


def _script():
    spec = importlib.util.spec_from_file_location("ontology_rules", ROOT / "scripts" / "ontology.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _tracked() -> list[str]:
    out = subprocess.run(["git", "ls-files", "--cached", "--others", "--exclude-standard"],
                         cwd=ROOT, capture_output=True, text=True, check=True).stdout
    return out.splitlines()


def test_claude_md_imports_agents_md_and_holds_no_rule():
    text = (ROOT / "CLAUDE.md").read_text(encoding="utf-8")
    assert re.search(r"^@AGENTS\.md$", text, re.M)
    assert "## Rules" not in text and not re.search(r"^- .*\(`?test_", text, re.M)
    assert len(text.splitlines()) < 30


def test_agents_md_holds_the_rules_for_every_file_and_no_area():
    script = _script()
    sections = [section for path, section, _ in script.rules_by_file() if path == "AGENTS.md"]
    assert list(dict.fromkeys(sections)) == EVERY_FILE


def test_a_rule_section_is_in_one_file():
    script = _script()
    where: dict[str, set] = {}
    for path, section, _ in script.rules_by_file():
        where.setdefault(section, set()).add(path)
    assert len(where) > 25
    assert {s: p for s, p in where.items() if len(p) > 1} == {}


def test_every_area_file_is_in_the_index_with_its_sections():
    script = _script()
    agents = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    index = agents.split("## Rules by area", 1)[1].split("\n## ", 1)[0]
    for path in sorted(AREAS.glob("*.md")):
        row = next((line for line in index.splitlines() if f"(.claude/rules/{path.name})" in line), None)
        assert row, f"{path.name} is not in AGENTS.md's index"
        for section in {s for f, s, _ in script.rules_by_file() if f.endswith(path.name)}:
            assert f"*{section}*" in row.replace("`", ""), f"{path.name}: {section} not in its index row"


def test_every_area_file_is_loaded_for_files_that_exist():
    # An area file with no `paths`, or with a glob nothing matches, would load for every session
    # or for none: Claude Code reads the YAML list in its front matter.
    script, files = _script(), _tracked()
    areas = script.area_paths()
    assert len(areas) == len(list(AREAS.glob("*.md"))) > 15
    for area, patterns in areas.items():
        assert patterns, f"{area} has no paths"
        text = (ROOT / area).read_text(encoding="utf-8")
        assert text.startswith("---\npaths:\n"), area
        for pattern in patterns:
            glob = script._glob(pattern)
            assert any(glob.match(f) for f in files), f"{area}: {pattern} matches no file"


def test_the_module_an_area_is_about_loads_its_rules():
    # The module each area is named for: reading it is what makes Claude Code load the rules.
    script = _script()
    for path, area in {
        "app/services/overflow.py": "peak-overflow", "app/services/mcp_gateway.py": "mcp-gateway",
        "app/services/client_rules.py": "client-rules", "app/services/audit.py": "audit-log",
        "app/core/api_token.py": "sign-in", "app/routers/admin/users.py": "admin-ui",
        "app/services/usage_rollup.py": "usage-reports", "deploy/migration/compose.sh": "deploy",
        "app/services/observability.py": "observability", "app/routers/v1_api.py": "routing-and-config",
    }.items():
        assert f".claude/rules/{area}.md" in script.area_files_for(path), path


def test_the_area_files_are_shared_and_claudes_local_state_is_not():
    ignored = subprocess.run(["git", "check-ignore", "-q", ".claude/rules/audit-log.md"], cwd=ROOT).returncode
    assert ignored == 1                                                     # not ignored
    assert subprocess.run(["git", "check-ignore", "-q", ".claude/settings.local.json"], cwd=ROOT).returncode == 0
