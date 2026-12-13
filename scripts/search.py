#!/usr/bin/env python3
"""Search the whole repository in your own words: concepts, docs, rules, code, tests.

    uv run python scripts/search.py why must stream teardown be shielded
    uv run python scripts/search.py 雲端預算 --lang zh
    uv run python scripts/search.py cloud cap --kind rule --limit 10
    uv run python scripts/search.py overflow budget --json

Made for whoever comes to the code cold, an agent first: one call gives an overview (the
concept, the doc section, the rules, the code, the tests), each a location to read (path:line)
and the line that holds most of the words, so the next step is reading those lines, not a file.

Every result is a page, as on a web search:

    concept  a class or relation of docs/ontology: its names (title), where it lives, what it is,
             what is easy to get wrong and why it was built so
    doc      a section of a Markdown file (docs/, the READMEs, AGENTS.md and .claude/rules/ outside
             their rules), cut at its headings; a row of docs/repo-map.md and a subsystem's
             paragraph (an area file's Overview) are a page each
    rule     a bullet under Rules of AGENTS.md or an area file of .claude/rules/ (and of AGENTS.md's
             Testing, Database and migrations)
    code     a module under app/ or scripts/ (its docstring is its description), and each function,
             class and method in it (its name, docstring and route)
    test     a test file, class or function under tests/ (the names say what is held)

Ranked by BM25F (scripts/bm25f.py) over four fields: the title 4, where it lives 2, its summary
(a docstring's first paragraph, a section's first paragraph, a concept's definition) 1.5, the
rest 1. A page others cite (a module, function, test or doc section named in backticks or linked
from another file) is raised a little, as links raise a page on the web: by 10 % of the logarithm
of the pages that cite it.

The rules, the code and the tests are in English. A query in Chinese (or any query that finds
a concept and nothing else) is also searched by the English names of the concepts it finds best,
and the names the code gives them (a table or column, a setting, a route): 雲端預算 reaches the
cloud cap's rules, code and tests in one call, each marked "(via Cloud cap)". Those names are the
ontology's own words, not a list of synonyms.

What makes this work is the text, as with a web page's title and description: a module's
docstring, a section's heading, a test's name, a concept's labels. A search that does not find
what it should is fixed there (a better first line, a heading that says it, a skos:altLabel),
never with a list of synonyms here. tests/test_search.py holds what must keep being found.

It reads the files and nothing else: no model, no network, no database, the same order every run.
"""

from __future__ import annotations

import argparse
import ast
import json
import posixpath
import re
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))

import bm25f  # noqa: E402

FIELDS = {"title": 4.0, "where": 2.0, "summary": 1.5, "body": 1.0}
KINDS = ("concept", "doc", "rule", "code", "test")
OVERVIEW = {"concept": 2, "doc": 3, "rule": 3, "code": 4, "test": 3}
CITED_BOOST = 0.10
# A query in Chinese (or one that finds only concepts) is also searched by the English names of
# the concepts it finds best: up to BRIDGE_CONCEPTS of them, each within BRIDGE_FLOOR of the best,
# their results weighed by BRIDGE times the concept's share of the best concept's score.
BRIDGE, BRIDGE_CONCEPTS, BRIDGE_FLOOR = 0.8, 2, 0.5
# The overview leaves out a result under KIND_FLOOR of the best of its kind, and a kind whose best
# is under GLOBAL_FLOOR of the best of all: scores of different kinds are not on one scale (a rule's
# title is a sentence that says it), so one share of the overall best would empty whole kinds.
KIND_FLOOR, GLOBAL_FLOOR = 0.4, 0.1
# The search's own files hold example queries in their docstrings: they would answer every example.
NOT_INDEXED = {"scripts/search.py", "scripts/bm25f.py"}
MARKDOWN = ("AGENTS.md", "CLAUDE.md", ".claude/rules", "README.md", "README.zh-TW.md", "docs", "deploy/migration")
CODE = ("app", "scripts")
_TOP_PACKAGES = {"app", "app/core", "app/services", "app/routers", "app/models"}
_LANGS = {"en": "en", "zh": "zh-TW", "zh-TW": "zh-TW"}
RULE_SECTIONS = ("Rules", "Testing", "Database and migrations")
OVERVIEW_SECTIONS = ("Subsystems", "Overview")   # a bullet there is a subsystem's paragraph
# The files that hold the rules, the subsystems and the repo map, read by `_rule_md`.
RULE_MD = ("AGENTS.md", "CLAUDE.md", "docs/repo-map.md")


def _is_rule_md(path: str) -> bool:
    return path in RULE_MD or path.startswith(".claude/rules/")


@dataclass
class Page:
    kind: str
    title: str
    path: str
    line: int
    end: int
    fields: dict
    lines: list = field(default_factory=list)  # (line number, text) a snippet is picked from
    names: set = field(default_factory=set)  # how other pages refer to it
    cites: set = field(default_factory=set)  # what it refers to, as written
    section: str = ""
    group: str = ""  # passages of one section share it: a result list shows the best of them
    bridge: str = ""  # a concept's English name and the names the code gives it (table, setting, route)

    @property
    def key(self) -> str:
        return f"{self.kind}:{self.path}:{self.line}:{self.title}"


def _rel(path: Path) -> str:
    return path.relative_to(ROOT).as_posix()


def _slug(heading: str) -> str:
    """GitHub's anchor of a heading."""
    text = re.sub(r"[^\w\- ]", "", heading.strip().lower().replace("`", ""))
    return text.replace(" ", "-")


def _cites(text: str, path: str) -> set[str]:
    """What a text refers to: what it puts in backticks, the files it links and the paths it names."""
    out = {c.strip() for c in re.findall(r"`([^`\n]{2,120})`", text)}
    for target in re.findall(r"\]\(([^)\s]+)\)", text):
        if not re.match(r"[a-z]+:", target):
            base, _, anchor = target.partition("#")
            resolved = posixpath.normpath(posixpath.join(posixpath.dirname(path), base)) if base else path
            out.add(f"{resolved}#{anchor}" if anchor else resolved)
    out |= set(re.findall(r"(?<![\w/.-])((?:app|tests|scripts|docs|deploy)/[\w./-]+\.\w+)", text))
    return out


def _plain(text: str) -> str:
    return re.sub(r"\*\*|`", "", text).strip()


def _first_sentence(text: str, limit: int = 160) -> str:
    text = _plain(text)
    sentence = re.split(r"(?<=[.;:])\s|(?<=[。；：])", text, maxsplit=1)[0]
    return sentence if len(sentence) <= limit else sentence[: limit - 1].rstrip() + "…"


# ── Markdown: sections, and the rules, map rows and subsystems ──

def _markdown_files() -> list[Path]:
    out = []
    for name in MARKDOWN:
        p = ROOT / name
        out += sorted(p.rglob("*.md")) if p.is_dir() else ([p] if p.exists() else [])
    return out


def _blocks(lines: list[str], first: int) -> list[tuple[int, int, list[str]]]:
    """A section's passages, as (first line, last line, lines): a paragraph, each item of a list,
    each row of a table, a fenced block whole."""
    out: list[tuple[int, int, list[str]]] = []
    current: list[tuple[int, str]] = []
    fence = False

    def flush() -> None:
        if current and any(t.strip() for _, t in current):
            out.append((current[0][0], current[-1][0], [t for _, t in current]))
        current.clear()

    for k, line in enumerate(lines):
        n = first + k
        stripped = line.strip()
        if stripped.startswith("```"):
            if not fence:
                flush()
            fence = not fence
            current.append((n, line))
            if not fence:
                flush()
            continue
        if fence:
            current.append((n, line))
            continue
        if not stripped:
            flush()
            continue
        starts_item = re.match(r"^(\s{0,1}[-*+]\s|\d+\.\s|\|)", line)
        if starts_item and not re.match(r"^\|[\s:|-]+\|?$", stripped):
            flush()
        elif re.match(r"^\|[\s:|-]+\|?$", stripped):
            flush()
            continue
        current.append((n, line))
    flush()
    return out


def _sections(path: str, lines: list[str]) -> list[Page]:
    """The passages of a Markdown file, each a page: its section's heading is its title, the
    headings above it and the file where it lives, the passage its body. A section with nothing
    but a heading is a page of its own."""
    pages: list[Page] = []
    stack: list[tuple[int, str]] = []
    fence = False
    starts: list[tuple[int, int, str, str]] = [(1, 0, Path(path).name, "")]  # (line, level, title, parents)
    for i, line in enumerate(lines, 1):
        if line.lstrip().startswith("```"):
            fence = not fence
        m = None if fence else re.match(r"^(#{1,4})\s+(.+?)\s*#*\s*$", line)
        if m:
            level, title = len(m.group(1)), m.group(2)
            stack = [(lv, t) for lv, t in stack if lv < level]
            starts.append((i, level, title, " > ".join(t for _, t in stack)))
            stack.append((level, title))
    file_named = False  # the file's own name goes to its first passage, as a link to the file lands there
    for n, (start, level, title, parents) in enumerate(starts):
        end = (starts[n + 1][0] - 1) if n + 1 < len(starts) else len(lines)
        first = start + 1 if level else start
        body = lines[first - 1:end]
        if not any(t.strip() for t in body) and not level:
            continue
        names = {f"{path}#{_slug(title)}"} | ({path} if not file_named else set())
        file_named = True
        blocks = _blocks(body, first) or [(start, start, [])]
        for nth, (b_first, b_last, block) in enumerate(blocks):
            text = "\n".join(block)
            pages.append(Page(
                kind="doc", title=_plain(title), path=path, line=b_first, end=b_last,
                fields={"title": title, "where": f"{path} {parents}", "summary": "", "body": text},
                lines=[(b_first + k, t) for k, t in enumerate(block) if t.strip() and not t.lstrip().startswith("```")]
                or [(start, title)],
                names=names if nth == 0 else set(), cites=_cites(text, path), section=" > ".join(x for x in (parents, _plain(title)) if x),
                group=f"{path}:{start}"))
    return pages


def _rule_md(path: str, lines: list[str]) -> list[Page]:
    """AGENTS.md, an area file of .claude/rules/, docs/repo-map.md: a page per rule (its first
    sentence is its title, its section where it lives), per repo map row (the path is its title)
    and per subsystem paragraph; the other parts as sections. An area file's front matter (the
    paths Claude Code loads it for) is no passage."""
    if lines and lines[0] == "---" and "---" in lines[1:]:
        end = lines.index("---", 1)
        lines = [""] * (end + 1) + lines[end + 1:]
    pages: list[Page] = []
    h2, bold, current = "", "", None

    def close() -> None:
        nonlocal current
        if current is None:
            return
        page, parts = current
        text = " ".join(parts)
        page.end = page.line + len(parts) - 1
        page.lines = [(page.line + k, t) for k, t in enumerate(parts)]
        page.cites = _cites(text, path)
        if page.kind == "rule":
            title = _first_sentence(text)
            page.title = title
            page.fields = {"title": title, "where": f"{path} {h2} {page.section}", "summary": "",
                           "body": _plain(text)}
        else:
            name = re.match(r"^\*\*\[?([^\]*]+)\]?(?:\([^)]*\))?\*\*", text)
            page.title = _plain(name.group(1)) if name else _first_sentence(text, 80)
            page.fields = {"title": page.title, "where": f"{path} {h2}", "summary": _plain(text), "body": ""}
        pages.append(page)
        current = None

    for i, line in enumerate(lines, 1):
        if line.startswith("## "):
            close()
            h2, bold = line[3:].strip(), ""
            continue
        in_rules = h2 in RULE_SECTIONS
        if in_rules and re.match(r"^\*\*[^*]+\*\*\s*$", line):
            close()
            bold = line.strip("* \n")
            continue
        if (in_rules or h2 in OVERVIEW_SECTIONS) and line.startswith("- "):
            close()
            kind = "rule" if in_rules else "doc"
            current = (Page(kind=kind, title="", path=path, line=i, end=i, fields={},
                            section=bold or h2), [line[2:]])
            continue
        if current is not None and line.startswith("  ") and line.strip():
            current[1].append(line.strip())
            continue
        close()
        if (h2 == "Repo map" or path == "docs/repo-map.md") and line.startswith("| `"):
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            title = _plain(cells[0])
            pages.append(Page(kind="doc", title=title, path=path, line=i, end=i,
                              fields={"title": title, "where": f"{path} Repo map", "summary": _plain(cells[-1]), "body": ""},
                              lines=[(i, _plain(cells[-1]))], cites=_cites(line, path), section="Repo map"))
            continue
    close()
    # The rest (the introduction, Commands, Request flow, CI, the prose around the rules) as
    # passages; a rule, a subsystem and a map row are pages of their own already.
    for page in _sections(path, lines):
        own = page.title.strip() in (*RULE_SECTIONS, *OVERVIEW_SECTIONS, "Repo map")
        if not (own and page.lines and page.lines[0][1].lstrip().startswith(("- ", "|", "**"))):
            pages.append(page)
    return pages


def markdown_pages() -> list[Page]:
    pages: list[Page] = []
    for p in _markdown_files():
        path, lines = _rel(p), p.read_text(encoding="utf-8").splitlines()
        pages += _rule_md(path, lines) if _is_rule_md(path) else _sections(path, lines)
    return pages


# ── Python: modules, their functions and classes; tests ──

def _short(path: str) -> list[str]:
    """How a module is named in prose: `deps`, `admin.users`, `app.core.deps`."""
    p = Path(path)
    dotted = ".".join(p.with_suffix("").parts)
    parent = p.parent.as_posix()
    short = p.stem if parent in _TOP_PACKAGES or parent == "scripts" else f"{p.parent.name}.{p.stem}"
    return [short, dotted] if p.stem != "__init__" else [".".join(p.parent.parts)]


def _distinctive(name: str) -> bool:
    """Whether a bare name says which thing it is: `_release_stream`, `CrossSiteRequestGuard`,
    `TestThrottle`, not `read` or `id` (as Aider's repo map weighs names)."""
    return "_" in name.strip("_") or "." in name or bool(re.search(r"[a-z][A-Z]", name)) or len(name) >= 8


def _doc_lines(node, docstring: str) -> list[tuple[int, str]]:
    first = node.body[0].lineno if node.body and isinstance(node.body[0], ast.Expr) else node.lineno
    return [(first + k, t.strip()) for k, t in enumerate(docstring.splitlines()) if t.strip()]


def _split_doc(docstring: str) -> tuple[str, str]:
    parts = re.split(r"\n\s*\n", docstring.strip(), maxsplit=1)
    return parts[0], parts[1] if len(parts) > 1 else ""


def _routes_of(node) -> list[str]:
    out = []
    for d in getattr(node, "decorator_list", []):
        if isinstance(d, ast.Call) and isinstance(d.func, ast.Attribute) and d.func.attr in (
                "get", "post", "put", "patch", "delete", "api_route", "websocket"):
            if d.args and isinstance(d.args[0], ast.Constant) and isinstance(d.args[0].value, str):
                out.append(f"{d.func.attr.upper()} {d.args[0].value}")
    return out


def python_pages(path: str, kind: str) -> list[Page]:
    source = (ROOT / path).read_text(encoding="utf-8")
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    lines = source.splitlines()
    names = _short(path)
    docstring = ast.get_docstring(tree) or ""
    summary, rest = _split_doc(docstring)
    defined = [n.name for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))]
    module = Page(kind=kind, title=path, path=path, line=1, end=max(1, len(lines)),
                  fields={"title": f"{path} {' '.join(names)}", "where": path, "summary": summary,
                          "body": f"{rest}\n{' '.join(defined)}"},
                  lines=_doc_lines(tree, docstring) if docstring else [(1, path)],
                  names={path, *names}, cites=_cites(docstring, path))
    pages = [module]

    def symbol(node, owner: str = "") -> None:
        qual = f"{owner}.{node.name}" if owner else node.name
        is_test = node.name.startswith(("test_", "Test"))
        if kind == "test" and not is_test:
            return
        doc = ast.get_docstring(node) or ""
        first, more = _split_doc(doc)
        routes = _routes_of(node)
        signature = lines[node.lineno - 1].strip() if node.lineno <= len(lines) else node.name
        page = Page(kind=kind, title=qual, path=path, line=node.lineno, end=node.end_lineno or node.lineno,
                    fields={"title": f"{qual} {' '.join(routes)}", "where": f"{path} {names[0]}",
                            "summary": first, "body": more},
                    lines=[(node.lineno, signature)] + (_doc_lines(node, doc) if doc else []),
                    names={f"{n}.{qual}" for n in names} | {x for x in (qual, node.name) if _distinctive(x)},
                    cites=_cites(doc, path),
                    section=names[0])
        pages.append(page)
        if isinstance(node, ast.ClassDef):
            for child in node.body:
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    symbol(child, qual)

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            symbol(node)
    return pages


def code_pages() -> list[Page]:
    pages: list[Page] = []
    for top in CODE:
        for p in sorted((ROOT / top).rglob("*.py")):
            if "__pycache__" not in p.parts and _rel(p) not in NOT_INDEXED:
                pages += python_pages(_rel(p), "code")
    for p in sorted((ROOT / "tests").rglob("*.py")):
        if p.name.startswith("test_") or p.name == "conftest.py":
            pages += python_pages(_rel(p), "test")
    return pages


# ── the ontology's concepts and relations ──

def concept_pages(lang: str = "en") -> list[Page]:
    import ontology
    import rdflib
    from rdflib import OWL, RDF, RDFS, SKOS

    graph = ontology.merge()
    gw = rdflib.Namespace(ontology.NS)
    lang = _LANGS.get(lang, "en")
    files = {p: p.read_text(encoding="utf-8").splitlines() for p in ontology._hand_written()}
    pages = []
    for kind, cls in (("concept", OWL.Class), ("relation", OWL.ObjectProperty)):
        for s in sorted(set(graph.subjects(RDF.type, cls))):
            if not str(s).startswith(ontology.NS):
                continue
            local = str(s).removeprefix(ontology.NS)
            where, line = "docs/ontology", 1
            for p, text in files.items():
                hit = next((n for n, t in enumerate(text, 1) if re.match(rf"^gw:{re.escape(local)}\s+a\s+owl:", t)), 0)
                if hit:
                    where, line = _rel(p), hit
                    break
            en, zh = ontology._label(graph, s, "en"), ontology._label(graph, s, "zh-TW")
            bridge = " ".join([en, *(str(o) for p in (gw.storedIn, gw.setting, gw.route) for o in graph.objects(s, p))])
            said = [(line, t) for prop in (RDFS.comment, gw.caution, gw.rationale)
                    for t in ontology._said(graph, s, prop, lang) + ontology._said(graph, s, prop, "en")]
            pages.append(Page(
                kind="concept", title=en if en == zh else f"{en} · {zh}", path=where, line=line, end=line,
                fields={
                    "title": " ".join([local, *map(str, graph.objects(s, RDFS.label)), *map(str, graph.objects(s, SKOS.altLabel))]),
                    "where": " ".join(str(o) for p in (gw.code, gw.storedIn, gw.setting, gw.route) for o in graph.objects(s, p)),
                    "summary": " ".join(map(str, graph.objects(s, RDFS.comment))),
                    "body": " ".join(str(o) for p in (gw.caution, gw.rationale) for o in graph.objects(s, p)),
                },
                lines=list(dict.fromkeys(said)), names={f"gw:{local}"}, section=kind, bridge=bridge))
    return pages


# ── the index ──

@dataclass
class Found:
    score: float
    page: Page
    fields: list
    cited_by: int
    via: str = ""     # the concept it was found through, when it was (see Search.bridges)
    query: str = ""   # the words it was found by: the query, or the concept's English names


class Search:
    def __init__(self, lang: str = "en"):
        self.pages: dict[str, Page] = {}
        for page in concept_pages(lang) + markdown_pages() + code_pages():
            key = page.key
            while key in self.pages:  # two pages of one title on one line: keep both
                key += "'"
            self.pages[key] = page
        self.index = bm25f.Index(FIELDS)
        for key, page in self.pages.items():
            self.index.add(key, {f: page.fields.get(f, "") for f in FIELDS})
        self.cited_by = self._citations()

    def _citations(self) -> dict[str, int]:
        """How many pages of other files cite each page, by a name it is known by."""
        self._module_of = {p.path: k for k, p in self.pages.items() if p.kind in ("code", "test") and p.line == 1
                           and p.title == p.path}
        by_name: dict[str, set[str]] = defaultdict(set)
        for key, page in self.pages.items():
            for name in page.names:
                by_name[name].add(key)
        counts: dict[str, set[str]] = defaultdict(set)
        for key, page in self.pages.items():
            for cited in page.cites:
                name = re.sub(r"\(.*$", "", cited).strip().removeprefix("app.") if not cited.startswith("app/") else cited
                targets = by_name.get(cited) or by_name.get(name) or set()
                if len(targets) > 3:  # a bare name several pages share says nothing about which
                    continue
                for target in targets:
                    cited_page = self.pages[target]
                    if cited_page.path != page.path:
                        counts[target].add(page.path)
                        module = self._module_of.get(cited_page.path)
                        if module and module != target:  # a function cited is its module cited too
                            counts[module].add(page.path)
        return {k: len(v) for k, v in counts.items()}

    def _ranked(self, query: str, kinds) -> list[Found]:
        import math

        out = []
        for score, key, fields in self.index.search(query, keep=lambda k: self.pages[k].kind in kinds
                                                    or (self.pages[k].kind == "relation" and "concept" in kinds)):
            cited = self.cited_by.get(key, 0)
            out.append(Found(score * (1 + CITED_BOOST * math.log1p(cited)), self.pages[key], fields, cited, query=query))
        return out

    def bridges(self, query: str) -> list[tuple[Page, float]]:
        """The concepts a query reaches the rest through, each with the weight its results get.

        The rules, the code and the tests are written in English, so Chinese words find a
        concept (its Chinese labels and text) and little else. The concept's English name and
        the names the code gives it (its table or column, setting, route) are then searched
        too: words the ontology already holds, not a list of synonyms. The same happens to any
        query that finds a concept and nothing else."""
        concepts = [f for f in self._ranked(query, ("concept",)) if f.page.kind == "concept" and f.page.bridge]
        if not concepts:
            return []
        if not bm25f.CJK.search(query) and self._ranked(query, tuple(k for k in KINDS if k != "concept")):
            return []
        best = concepts[0].score
        return [(f.page, BRIDGE * f.score / best) for f in concepts[:BRIDGE_CONCEPTS] if f.score >= best * BRIDGE_FLOOR]

    def search(self, query: str, kinds=KINDS) -> list[Found]:
        found = {f.page.key: f for f in self._ranked(query, kinds)}
        others = tuple(k for k in kinds if k != "concept")
        for concept, weight in self.bridges(query) if others else ():
            for f in self._ranked(concept.bridge, others):
                f.score, f.via = f.score * weight, concept.title
                if f.page.key not in found or found[f.page.key].score < f.score:
                    found[f.page.key] = f
        return sorted(found.values(), key=lambda f: (-f.score, f.page.path, f.page.line))

    def snippet(self, query: str, page: Page, width: int = 200) -> tuple[int, str]:
        """The line of the page that holds most of the words, cut around the first of them."""
        if not page.lines:
            return page.line, ""
        line, text = max(page.lines, key=lambda lt: (self.index.hits(query, lt[1]), -lt[0]))
        text = re.sub(r"\s+", " ", text).strip()
        lowered = text.lower()
        positions = [lowered.find(t) for stands_for, _ in self.index.query_terms(query) for t in stands_for
                     if lowered.find(t) >= 0]
        start = max(0, min(positions) - width // 3) if positions else 0
        cut = text[start:start + width]
        return line, ("…" if start else "") + cut + ("…" if start + width < len(text) else "")


def _location(page: Page) -> str:
    return f"{page.path}:{page.line}" + (f"-{page.end}" if page.end > page.line else "")


def results(search: Search, query: str, kind: str = "", limit: int = 0) -> list[tuple[str, list[Found]]]:
    """The results by kind: the overview (a few of each, in the order one reads them) or one kind."""
    found, seen = [], set()
    for f in search.search(query, kinds=(kind,) if kind else KINDS):
        group = f.page.group or f.page.key
        if group not in seen:
            seen.add(group)
            found.append(f)
    if kind:
        return [(kind, found[: limit or 10])] if found else []
    best = found[0].score if found else 0
    groups = []
    for k in KINDS:
        of_kind = [f for f in found if f.page.kind == k]
        if of_kind and of_kind[0].score >= best * GLOBAL_FLOOR:
            top = of_kind[0].score
            groups.append((k, [f for f in of_kind if f.score >= top * KIND_FLOOR][: limit or OVERVIEW[k]]))
    return groups


def render(search: Search, query: str, groups) -> str:
    import textwrap

    lines = [f"== search: {query} =="]
    via = list(dict.fromkeys(f.via for _, found in groups for f in found if f.via))
    if via:
        lines.append(f"  also searched in English through the concept{'s' if len(via) > 1 else ''}: " + "; ".join(via))
    if not groups:
        lines.append("  nothing in the repository says that: try other words, or English and Chinese both")
        return "\n".join(lines) + "\n"
    for kind, found in groups:
        lines.append(kind)
        for rank, f in enumerate(found, 1):
            title = f.page.title if len(f.page.title) <= 100 else f.page.title[:99].rstrip() + "…"
            through = f"  (via {f.via.split(' · ')[0]})" if f.via else ""
            lines.append(f"  {rank}. {_location(f.page)}  {title}{through}")
            at, text = search.snippet(f.query or query, f.page)
            if text.startswith(f.page.title.rstrip("…")):
                text = text[len(f.page.title.rstrip("…")):].strip()
            mark = f"L{at}: " if f.page.end > f.page.line and text else ""
            cited = f"  (cited by {f.cited_by} files)" if f.cited_by > 1 else ""
            if text or cited:
                lines.extend(textwrap.wrap(f"{mark}{text}{cited}", width=110, initial_indent="       ",
                                           subsequent_indent="       ", max_lines=2, placeholder=" …"))
    lines.append("")
    lines.append("Read one at its path and line. --kind concept|doc|rule|code|test lists more of one kind; --json for a program.")
    return "\n".join(lines) + "\n"


def as_json(search: Search, query: str, groups) -> str:
    out = []
    for kind, found in groups:
        for f in found:
            at, text = search.snippet(f.query or query, f.page)
            out.append({"kind": kind, "title": f.page.title, "path": f.page.path, "line": f.page.line,
                        "end_line": f.page.end, "section": f.page.section, "score": round(f.score, 4),
                        "found_in": f.fields, "cited_by": f.cited_by, "snippet": text, "snippet_line": at,
                        **({"via": f.via} if f.via else {})})
    return json.dumps({"query": query, "results": out}, ensure_ascii=False, indent=1) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("words", nargs="+", help="what you are looking for, in your own words, English or Chinese")
    parser.add_argument("--kind", choices=KINDS, default="", help="only this kind, as one list")
    parser.add_argument("--limit", type=int, default=0, help="how many (per kind in the overview; default 2-4, 10 with --kind)")
    parser.add_argument("--lang", choices=sorted(_LANGS), default="en", help="the language of a concept's lines (default en)")
    parser.add_argument("--json", action="store_true", help="the results as JSON")
    args = parser.parse_args()
    query = " ".join(args.words).strip()
    if not bm25f.terms(query, query=True):
        print("nothing to search for: give a word that is not a stop word", file=sys.stderr)
        return 1
    search = Search(args.lang)
    groups = results(search, query, args.kind, max(0, args.limit))
    sys.stdout.write(as_json(search, query, groups) if args.json else render(search, query, groups))
    return 0


if __name__ == "__main__":
    sys.exit(main())
