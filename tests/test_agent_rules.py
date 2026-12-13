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


# ── Claude Code's skills (.claude/skills/<name>/SKILL.md) ──

SKILLS = ROOT / ".claude" / "skills"
# What a skill may run without asking: the read-only scripts. A project skill's allowed-tools are
# applied even in a folder nobody trusted, so nothing that writes (ontology.py abox, questions,
# merge -o) and no pattern wider than one script's command.
READ_ONLY = ("uv run python scripts/search.py ", "uv run python scripts/ontology.py about ",
             "uv run python scripts/ontology.py search ")


def _skill(path: Path) -> tuple[dict, str]:
    text = path.read_text(encoding="utf-8")
    assert text.startswith("---\n"), path
    head, _, body = text[4:].partition("\n---\n")
    fields = dict(re.match(r"^([\w-]+):\s*(.*)$", line).groups() for line in head.splitlines() if line.strip())
    return fields, body


def test_every_skill_says_what_it_is_and_when_to_use_it():
    skills = sorted(SKILLS.glob("*/SKILL.md"))
    assert skills
    for path in skills:
        fields, body = _skill(path)
        assert fields.get("name") == path.parent.name, path
        description = fields.get("description", "")
        assert "Use when" in description and len(description + fields.get("when_to_use", "")) < 1536, path
        assert body.strip() and len(body.splitlines()) < 500, path


def test_a_skill_pre_approves_only_what_reads():
    for path in sorted(SKILLS.glob("*/SKILL.md")):
        granted = re.findall(r"Bash\(([^)]*)\)", _skill(path)[0].get("allowed-tools", ""))
        assert all(g.startswith(READ_ONLY) and g.endswith("*") and g.count("*") == 1 for g in granted), granted
        assert "Bash(*)" not in _skill(path)[0].get("allowed-tools", "")


def test_the_find_skill_runs_the_scripts_that_exist():
    fields, body = _skill(SKILLS / "find-in-repo" / "SKILL.md")
    script = _script()
    assert (ROOT / "scripts" / "search.py").exists() and hasattr(script, "area_files_for")
    commands = re.findall(r"^uv run python (scripts/\S+) (\S+)", body, re.M)
    assert {path for path, _ in commands} == {"scripts/search.py", "scripts/ontology.py"}
    assert {sub for path, sub in commands if path == "scripts/ontology.py"} == {"about", "search"}
    ignored = subprocess.run(["git", "check-ignore", "-q", ".claude/skills/find-in-repo/SKILL.md"], cwd=ROOT)
    assert ignored.returncode == 1                                          # shared, not ignored
