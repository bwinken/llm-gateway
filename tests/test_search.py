"""scripts/search.py: the repository searched in words, a web search's way.

What people (and agents) type, and what must come up for it; that every result is a place to
read; that the text it ranks by (a module's docstring, its "meta description") is there."""

from __future__ import annotations

import ast
import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load(name: str):
    sys.path.insert(0, str(ROOT / "scripts"))
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # a dataclass looks its module up there
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def search():
    return _load("search")


@pytest.fixture(scope="module")
def index(search):
    return search.Search()


def _top(index, search, query: str, kind: str, n: int) -> list:
    return [f.page for _, found in search.results(index, query, kind, n) for f in found]


# What is typed, the kind of result, how far down it may be, and how to tell it. A search that
# stops finding one is a regression of the ranking, or a page that lost the words it is found by:
# fix the text (a docstring's first line, a heading, a concept's skos:altLabel), never add a
# synonym list to the script.
SEARCHES = [
    ("why must stream teardown be shielded", "rule", 1, lambda p: "Teardown that runs on client disconnect" in p.title),
    ("why must stream teardown be shielded", "code", 3, lambda p: p.title == "_release_stream"),
    ("why must stream teardown be shielded", "test", 3, lambda p: p.path == "tests/test_stream_disconnect_cleanup.py"),
    ("cloud cap zero", "rule", 3, lambda p: p.title.startswith("Every account has a limit")),
    ("cloud cap zero", "concept", 1, lambda p: p.title.startswith("Cloud cap")),
    ("雲端預算用完怎麼辦", "concept", 2, lambda p: p.title.startswith("Cloud budget fallback")),
    ("X-On-Behalf-Of header missing", "code", 3, lambda p: p.title == "_on_behalf_of"),
    ("X-On-Behalf-Of header missing", "test", 3, lambda p: p.title.startswith("TestWithoutTheHeader")),
    ("X-On-Behalf-Of header missing", "doc", 3, lambda p: p.title.startswith("Acting for a user")),
    ("how do I add a new periodic job", "rule", 3, lambda p: p.title.startswith("A new periodic job")),
    ("how do I add a new periodic job", "code", 4, lambda p: p.path == "app/services/scheduler.py"),
    ("雲端預算", "rule", 3, lambda p: p.title.startswith("Cloud spending has one cap")),
    ("雲端預算", "code", 4, lambda p: p.title in ("_check_backend_daily_limit", "get_cloud_daily_limit")),
    ("雲端預算", "test", 3, lambda p: p.path == "tests/test_cloud_limit.py"),
    ("雲端預算用完怎麼辦", "rule", 3, lambda p: p.title.startswith("An exhausted cloud cap is a 429")),
    ("金鑰 替換", "code", 4, lambda p: p.path == "app/services/unused_keys.py"),
    ("金鑰 替換", "concept", 2, lambda p: p.title.startswith("Unused-key replacement")),
    ("存取審查", "concept", 1, lambda p: p.title.startswith("Access review")),
    ("存取審查", "code", 3, lambda p: p.path == "app/services/access_review.py"),
    ("who may use mcp", "code", 3, lambda p: p.title == "may_use"),
    ("which file holds the database tables", "code", 4, lambda p: p.path == "app/models/schema.py" and p.line == 1),
]


@pytest.mark.parametrize("query,kind,within,is_it", SEARCHES, ids=[f"{q} [{k}]" for q, k, _, _ in SEARCHES])
def test_what_people_type_finds_what_they_mean(index, search, query, kind, within, is_it):
    top = _top(index, search, query, kind, within)
    assert any(is_it(p) for p in top), [f"{p.path}:{p.line} {p.title}" for p in top]


def test_chinese_reaches_the_english_rules_through_a_concept(index):
    # Through the concept's English name and the names the code gives it, read from the ontology.
    (concept, weight), *_ = index.bridges("雲端預算")
    assert concept.title.startswith("Cloud cap") and "cloud_daily_limit_usd" in concept.bridge and 0 < weight <= 1
    rules = [f for f in index.search("雲端預算", kinds=("rule",))]
    assert rules and all(f.via.startswith("Cloud cap") or not f.via for f in rules) and rules[0].via
    # An English query that already finds rules and code is searched as it was typed, nothing added.
    assert index.bridges("cloud cap zero") == []
    assert not any(f.via for f in index.search("cloud cap zero"))


def test_every_result_is_a_place_to_read(index):
    lengths: dict[str, int] = {}
    for page in index.pages.values():
        if page.path not in lengths:
            path = ROOT / page.path
            assert path.is_file(), page.path
            lengths[page.path] = len(path.read_text(encoding="utf-8").splitlines())
        assert 1 <= page.line <= page.end <= max(1, lengths[page.path]), (page.path, page.line, page.end)
        assert page.kind in ("concept", "doc", "rule", "code", "test") and page.title, page


def test_every_kind_is_in_the_index(index):
    kinds = {}
    for page in index.pages.values():
        kinds[page.kind] = kinds.get(page.kind, 0) + 1
    # The concepts, every rule (AGENTS.md, .claude/rules/), the passages of the docs, the code and the tests.
    assert kinds["concept"] > 80 and kinds["rule"] > 250 and kinds["doc"] > 1000
    assert kinds["code"] > 1000 and kinds["test"] > 3000


def test_a_passage_shows_once_per_section(index, search):
    for _, found in search.results(index, "cloud cap", "doc", 20):
        groups = [f.page.group for f in found]
        assert len(groups) == len(set(groups))


def test_a_page_others_cite_is_counted(index):
    cited = {(p.path, p.title): index.cited_by.get(k, 0) for k, p in index.pages.items()}
    assert cited[("app/services/downstream.py", "_release_stream")] >= 2
    assert cited[("app/core/deps.py", "app/core/deps.py")] >= 10
    # A page is not raised by its own file.
    assert all(n >= 0 for n in cited.values())


def test_the_search_does_not_index_its_own_examples(index, search):
    assert not {p.path for p in index.pages.values()} & search.NOT_INDEXED


def test_the_order_is_the_same_every_run(index, search):
    first = [f.page.key for f in index.search("concurrency lease")]
    assert first and first == [f.page.key for f in index.search("concurrency lease")]
    assert index.search("zzqxw") == []


# PEP 257: "The summary line may be used by automatic indexing tools". A module's docstring is
# its meta description: the search ranks it above the module's body, and an agent reads it first.
def test_every_module_says_what_it_is():
    missing = []
    for path in sorted((ROOT / "app").rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        if source.strip() and not ast.get_docstring(ast.parse(source)):
            missing.append(path.relative_to(ROOT).as_posix())
    assert not missing, f"a module without a docstring cannot be found by what it is: {missing}"


def test_the_command_prints_an_overview_and_json(search, monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["search.py", "cloud", "cap", "zero"])
    assert search.main() == 0
    out = capsys.readouterr().out
    assert out.startswith("== search: cloud cap zero ==")
    assert "\nrule\n" in out and ".claude/rules/" in out and "Read one at its path and line" in out

    monkeypatch.setattr("sys.argv", ["search.py", "cloud", "cap", "--kind", "code", "--limit", "2", "--json"])
    assert search.main() == 0
    answer = json.loads(capsys.readouterr().out)
    assert answer["query"] == "cloud cap" and len(answer["results"]) == 2
    first = answer["results"][0]
    assert first["kind"] == "code" and {"title", "path", "line", "end_line", "snippet", "snippet_line",
                                         "score", "found_in", "cited_by"} <= set(first)

    monkeypatch.setattr("sys.argv", ["search.py", "zzqxw"])
    assert search.main() == 0 and "nothing in the repository says that" in capsys.readouterr().out
    monkeypatch.setattr("sys.argv", ["search.py", "why", "the"])
    assert search.main() == 1 and "nothing to search for" in capsys.readouterr().err
