#!/usr/bin/env python3
"""The gateway's ontology (docs/ontology/): ask it what a file, table, route, setting
or name is about before changing it, search it in your own words, run its competency
questions, generate its ABox and merge its files for a viewer.

    uv run python scripts/ontology.py abox            # rewrite docs/ontology/abox.ttl from the code
    uv run python scripts/ontology.py abox --check    # exit 1 when abox.ttl is not what the code says
    uv run python scripts/ontology.py ask [--role finance]
                                                      # run the competency questions, print the answers
    uv run python scripts/ontology.py questions [--check]
                                                      # write their list into docs/ontology/README.md
    uv run python scripts/ontology.py merge -o all.ttl [--format xml] [--view finance]
                                                      # every file in one, for a viewer that takes one file (WebVOWL);
                                                      # --view: only what one role is interested in
    uv run python scripts/ontology.py about app/core/deps.py [--full] [--rules] [--lang zh]
                                                      # before changing a file: the concepts that live there, what is
                                                      # easy to get wrong, CLAUDE.md's rules that name it, the tests to run
    uv run python scripts/ontology.py about users.org_code "GET /v1/usage" OVERFLOW_TICK_S "service account"
                                                      # the same for a table or column, a route, a setting, a name
    uv run python scripts/ontology.py about --changed # the same for every file this branch changed
    uv run python scripts/ontology.py search why is the key replaced [--lang zh] [--limit 8]
                                                      # in your own words, English or Chinese: the concepts best first,
                                                      # each with the sentence that holds the words

The ABox holds only what the code itself fixes: the backends, tiers, cloud access, pools,
client checks, scheduled jobs, anomaly rules, client event vocabularies, model
types, the applications it knows by name, API versions, the MCP gateway's
methods, protocol versions, tools and own data source, routes and the
endpoints they make up, tables, packages and modules. Never an account, a key or
anything else from a database: those do not belong in the repository.

It is generated, never edited by hand: what it lists would otherwise drift
from the code. tests/test_ontology.py runs the same generation and fails
when the committed file differs.
"""

from __future__ import annotations

import argparse
import importlib
import inspect
import pkgutil
import re
import sys
from pathlib import Path
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[1]
DIR = ROOT / "docs" / "ontology"
ABOX = DIR / "abox.ttl"
NS = "https://github.com/bwinken/llm-gateway/tree/HEAD/docs/ontology#"
BASE = "https://github.com/bwinken/llm-gateway/tree/HEAD/docs/ontology/"

# Which surface a route belongs to, by the module that serves it. A router
# module missing here stops the generation: say where its routes belong.
SURFACE_OF_MODULE = {
    "app.routers.v1_api": "ModelApi",
    "app.routers.azure_api": "ModelApi",
    "app.routers.aws_api": "ModelApi",
    "app.routers.account_api": "AccountEndpoints",
    "app.routers.auth_api": "KeyForToken",
    "app.routers.mcp_api": "McpGateway",
    "app.routers.web_ui": "WelcomePages",
    "app.routers.health_api": "HealthAndVersion",
    "app.routers.dashboard": "Dashboard",
    "app.routers.admin": "AdminPanel",
    "fastapi.applications": "ApiDocs",  # /docs and /openapi.json, switched on in app/main.py
}

# What an API version covers (api_docs / CLAUDE.md: /v1/*, /auth/api-key, /dashboard/api/*).
VERSIONED_SURFACES = ("ModelApi", "AccountEndpoints", "KeyForToken", "Dashboard")


# ---------------------------------------------------------------------------
# Writing Turtle by hand: the output has to be byte-for-byte stable
# ---------------------------------------------------------------------------

_LOCAL = re.compile(r"^[A-Za-z][A-Za-z0-9_\-]*(\.[A-Za-z0-9_\-]+)*$")


def _iri(local: str) -> str:
    return f"gw:{local}" if _LOCAL.match(local) else f"<{NS}{quote(local, safe='/_-.:')}>"


def _lit(text: str, lang: str = "") -> str:
    escaped = text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")
    return f'"{escaped}"' + (f"@{lang}" if lang else "")


class _Writer:
    def __init__(self) -> None:
        self.blocks: dict[str, list[tuple[str, str]]] = {}

    def add(self, subject: str, predicate: str, obj: str) -> None:
        self.blocks.setdefault(subject, [])
        if (predicate, obj) not in self.blocks[subject]:
            self.blocks[subject].append((predicate, obj))

    def individual(self, local: str, cls: str, label: str) -> str:
        s = _iri(local)
        self.add(s, "a", "owl:NamedIndividual")
        self.add(s, "a", f"gw:{cls}")
        self.add(s, "rdfs:label", _lit(label))
        return s

    def text(self) -> str:
        out = []
        for subject in sorted(self.blocks):
            by_predicate: dict[str, list[str]] = {}
            for p, o in self.blocks[subject]:
                by_predicate.setdefault(p, []).append(o)
            order = sorted(by_predicate, key=lambda p: (p != "a", p))
            lines = [f"{p} {' , '.join(sorted(by_predicate[p]))}" for p in order]
            out.append(f"{subject} " + " ;\n    ".join(lines) + " .")
        return "\n\n".join(out)


# ---------------------------------------------------------------------------
# What the code fixes
# ---------------------------------------------------------------------------

def _modules_and_packages(w: _Writer) -> dict[str, str]:
    """Every package (a directory with .py files) and module under app/.
    Returns repo path -> individual, for linking concepts to them."""
    nodes: dict[str, str] = {}
    files = sorted(p for p in (ROOT / "app").rglob("*.py") if "__pycache__" not in p.parts)
    packages = sorted({f.parent for f in files})
    for pkg in packages:
        rel = pkg.relative_to(ROOT).as_posix()
        s = w.individual("pkg." + rel.replace("/", "."), "Package", rel)
        w.add(s, "gw:path", _lit(rel))
        nodes[rel] = s
        if pkg.parent in packages:
            w.add(s, "gw:subPackageOf", _iri("pkg." + pkg.parent.relative_to(ROOT).as_posix().replace("/", ".")))
    for f in files:
        if f.name == "__init__.py":
            continue
        rel = f.relative_to(ROOT).as_posix()
        s = w.individual("mod." + rel[:-3].replace("/", "."), "Module", rel)
        w.add(s, "gw:path", _lit(rel))
        w.add(s, "gw:inPackage", nodes[f.parent.relative_to(ROOT).as_posix()])
        nodes[rel] = s
    return nodes


def _tables(w: _Writer, nodes: dict[str, str]) -> dict[str, str]:
    import app.models.schema  # noqa: F401 - registers the tables
    from sqlmodel import SQLModel

    out = {}
    for name in sorted(SQLModel.metadata.tables):
        s = w.individual("table." + name, "Table", name)
        w.add(s, "gw:definedIn", nodes["app/models/schema.py"])
        out[name] = s
    return out


def _vocabularies(w: _Writer) -> None:
    from app.services import client_events, client_settings, concurrency, stats

    for backend in stats.SPEND_BACKENDS:
        w.individual("backend." + backend, "Backend", backend)
    for tier in client_settings.TIERS:
        w.individual("tier." + tier, "Tier", tier)
    # An account's cloud access, and the layers of a per-tier value it reads:
    # a layer applies when client_settings.pick would take a value from it.
    for name, azure, aws in client_settings.ACCOUNTS:
        s = w.individual("access." + name, "CloudAccess", name)
        for tier in client_settings.TIERS:
            if client_settings.pick({tier: tier}, azure, aws) is not None:
                w.add(s, "gw:readsLayer", _iri("tier." + tier))
    for pool in (concurrency.POOL_LOCAL, concurrency.POOL_CLOUD):
        w.individual("pool." + pool, "ConcurrencyPool", pool)
    for event in client_events.EVENTS:
        w.individual("event." + event, "ClientEventType", event)
    for kind in client_events.KINDS:
        w.individual("kind." + kind, "ComponentKind", kind)
    for family in client_events.OS_FAMILIES:
        w.individual("os." + family, "OsFamily", family)
    from app.services import model_order, observability

    for model_type in model_order.TYPE_ORDER:
        w.individual("type." + model_type, "ModelType", model_type)
    # The applications the gateway knows by name (observability.classify_client);
    # any other is recorded under its own User-Agent product, so this is not all.
    known = {label for _, label in observability._UA_MARKERS} | set(observability._CLIENT_ALIASES.values())
    for name in sorted(known):
        w.individual("app." + name, "Application", name)


def _client_checks(w: _Writer) -> None:
    from app.services.client_checks import CHECKS

    for check in CHECKS:
        s = w.individual("check." + check.id, "ClientCheck", f"{check.id} {check.name}")
        w.add(s, "rdfs:comment", _lit(check.description, "en"))
        stage = "retired" if check.retired else "deprecated" if check.deprecated else "active"
        w.add(s, "gw:status", _lit(stage))


def _jobs(w: _Writer) -> None:
    import app.services as services
    from app.services.scheduler import Job

    for info in sorted(pkgutil.iter_modules(services.__path__), key=lambda m: m.name):
        module = importlib.import_module(f"app.services.{info.name}")
        for value in vars(module).values():
            if isinstance(value, Job) and inspect.getmodule(value.run) is module:
                s = w.individual("job." + value.name, "ScheduledJob", value.name)
                w.add(s, "gw:code", _lit(f"app/services/{info.name}.py"))


def _anomaly_rules(w: _Writer) -> None:
    from app.services import anomaly_scan

    for name, fn in sorted(vars(anomaly_scan).items()):
        if name.startswith("detect_") and name != "detect_all" and callable(fn):
            rule = name.removeprefix("detect_")
            s = w.individual("rule." + rule, "AnomalyRule", rule)
            w.add(s, "gw:code", _lit("app/services/anomaly_scan.py"))


def _api_versions(w: _Writer) -> None:
    from app.core.api_versions import VERSIONS

    for v in VERSIONS:
        s = w.individual("api." + v.version, "ApiVersion", v.version)
        w.add(s, "gw:status", _lit(v.status))
        for surface in VERSIONED_SURFACES:
            w.add(s, "gw:covers", f"gw:{surface}")


def _mcp(w: _Writer) -> None:
    """The MCP gateway as the code fixes it: the methods it answers, the
    protocol versions it speaks, the tools a client is listed, and its own
    data source with that source's tools. An application registered behind
    it is configuration, not code, and is never here."""
    from app.services import mcp_gateway

    for method in mcp_gateway.METHODS:
        w.individual("mcp.method." + method.replace("/", "."), "McpMethod", method)
    for version in mcp_gateway.PROTOCOL_VERSIONS:
        w.individual("mcp.protocol." + version, "McpProtocolVersion", version)
    # What tools/list answers, for a caller with no role anywhere: the names
    # and titles are the same for everyone.
    nobody = mcp_gateway.Caller(username="", client="", audiences=(), roles={}, expires_at=0, token="")
    for tool in mcp_gateway.tools_for(nobody):
        s = w.individual("mcp.tool." + tool.name, "McpMetaTool", tool.name)
        w.add(s, "rdfs:comment", _lit(tool.title, "en"))
    source = mcp_gateway.OWN_SOURCE
    s = w.individual("mcp.source." + source.id, "McpSource", source.id)
    w.add(s, "rdfs:comment", _lit(source.description, "en"))
    for tool in mcp_gateway.DIAGNOSTIC_TOOLS:
        s = w.individual("mcp.tool." + tool.name, "McpSourceTool", tool.name)
        w.add(s, "rdfs:comment", _lit(tool.title, "en"))
        w.add(s, "gw:ofSource", _iri("mcp.source." + tool.source))


def _surface_of(module: str) -> str:
    for prefix, surface in SURFACE_OF_MODULE.items():
        if module == prefix or module.startswith(prefix + "."):
            return surface
    raise SystemExit(f"scripts/ontology.py: no surface for routes of {module}: add it to SURFACE_OF_MODULE")


# The prefixes one model API operation is served under, longest first.
MODEL_API_PREFIXES = ("/azure/v1", "/aws/v1", "/azure", "/aws", "/v1", "")


def _takes_a_lease(dependant) -> bool:
    """Whether a route's dependencies hold a concurrency slot (deps.limited
    names its dependency limited_<auth>)."""
    stack = list(dependant.dependencies)
    while stack:
        dep = stack.pop()
        if getattr(dep.call, "__name__", "").startswith("limited_"):
            return True
        stack.extend(dep.dependencies)
    return False


def _routes(w: _Writer, nodes: dict[str, str]) -> dict[str, str]:
    from fastapi.routing import iter_route_contexts

    from app.main import app

    out = {}
    limited: dict[str, set[bool]] = {}
    for context in iter_route_contexts(app.routes):
        if not context.methods:
            continue  # the /static mount
        module = context.route.endpoint.__module__
        surface = _surface_of(module)
        path = "app/main.py" if module == "fastapi.applications" else module.replace(".", "/") + ".py"
        for method in sorted(m for m in context.methods if m != "HEAD"):
            label = f"{method} {context.path}"
            s = w.individual(f"route/{method}{context.path}", "Route", label)
            w.add(s, "gw:path", _lit(context.path))
            w.add(s, "gw:onSurface", f"gw:{surface}")
            w.add(s, "gw:handledBy", nodes[path])
            out[label] = s
            if surface == "ModelApi":
                prefix = next(p for p in MODEL_API_PREFIXES if context.path.startswith(p + "/"))
                operation = f"{method} {context.path[len(prefix) + 1:]}"
                e = w.individual(f"endpoint/{operation.replace(' ', '/')}", "Endpoint", operation)
                w.add(e, "gw:availableUnder", _lit(prefix))  # "" = served without a prefix
                w.add(s, "gw:partOfEndpoint", e)
                limited.setdefault(e, set()).add(_takes_a_lease(context.dependant))
    for e, seen in limited.items():
        w.add(e, "gw:concurrencyLimited", "true" if any(seen) else "false")  # Turtle's xsd:boolean
    return out


def _links(w: _Writer, nodes: dict[str, str], tables: dict[str, str], routes: dict[str, str]) -> None:
    """Each concept's gw:code / gw:storedIn / gw:route literals, as links to
    the individuals above, so a graph store can walk from a concept to its code."""
    import rdflib

    g = rdflib.Graph()
    for f in _hand_written():
        g.parse(f, format="turtle")
    gw = rdflib.Namespace(NS)
    for subject, path in g.subject_objects(gw.code):
        if str(path) in nodes:
            w.add(_iri(str(subject).removeprefix(NS)), "gw:implementedIn", nodes[str(path)])
    for subject, where in g.subject_objects(gw.storedIn):
        table = str(where).partition(".")[0]
        if table in tables:
            w.add(_iri(str(subject).removeprefix(NS)), "gw:inTable", tables[table])
    for subject, route in g.subject_objects(gw.route):
        if str(route) in routes:
            w.add(_iri(str(subject).removeprefix(NS)), "gw:atRoute", routes[str(route)])


def _hand_written() -> list[Path]:
    return sorted(p for p in DIR.glob("*.ttl") if p.name not in ("abox.ttl", "gateway.ttl"))


def all_files() -> list[Path]:
    return sorted(DIR.rglob("*.ttl"))


HEADER = f"""# GENERATED by scripts/ontology.py abox from the code: do not edit by hand.
# The individuals the code fixes (backends, tiers, cloud access, pools, client checks, jobs,
# anomaly rules, client event vocabularies, API versions, the MCP gateway's
# methods, protocol versions, tools and own data source, routes, tables,
# packages, modules), and each concept's links to its modules, tables and
# routes. Never an account, a key or anything else from a database.
# Part of the gateway's ontology: open gateway.ttl (README.md says how).

@prefix gw:   <{NS}> .
@prefix owl:  <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .

<{BASE}abox.ttl> a owl:Ontology ;
    rdfs:label "LLM Gateway: individuals"@en , "LLM Gateway：實例"@zh-TW ;
    rdfs:comment "Generated from the code by scripts/ontology.py."@en , "由 scripts/ontology.py 從程式碼產生。"@zh-TW ;
    owl:imports <{BASE}core.ttl> .
"""


def build_abox() -> str:
    sys.path.insert(0, str(ROOT))
    w = _Writer()
    nodes = _modules_and_packages(w)
    tables = _tables(w, nodes)
    _vocabularies(w)
    _client_checks(w)
    _jobs(w)
    _anomaly_rules(w)
    _api_versions(w)
    _mcp(w)
    routes = _routes(w, nodes)
    _links(w, nodes, tables, routes)
    return HEADER + "\n" + w.text() + "\n"


# ---------------------------------------------------------------------------
# One file for a viewer that takes one file
# ---------------------------------------------------------------------------

def merge(view: str = ""):
    """Every file of docs/ontology as one graph, under one ontology header
    (WebVOWL takes a single file and cannot follow local imports).

    With ``view`` (user, integrator, admin, operations, governance, auditor,
    finance, security, developer): only
    what that role is interested in, the concepts its questions involve, their
    superclasses and the relations between them, so a viewer draws the
    role's own picture."""
    import rdflib
    from rdflib import OWL, RDF

    g = rdflib.Graph()
    for f in all_files():
        g.parse(f, format="turtle")
    top = rdflib.URIRef(BASE + "gateway.ttl")
    for onto in list(g.subjects(RDF.type, OWL.Ontology)):
        if onto != top:
            g.remove((onto, None, None))
    g.remove((top, OWL.imports, None))
    g.bind("gw", NS)
    return _view(g, view) if view else g


def _view(g, view: str):
    import rdflib
    from rdflib import OWL, RDF, RDFS, BNode

    gw = rdflib.Namespace(NS)
    role = gw["role." + view]
    if (role, RDF.type, gw.Role) not in g:
        roles = sorted(str(r).removeprefix(NS + "role.") for r in g.subjects(RDF.type, gw.Role))
        raise SystemExit(f"no role {view!r}: one of {', '.join(roles)}")
    questions = set(g.subjects(gw.askedBy, role))
    concepts = {c for q in questions for c in g.objects(q, gw.involves)}
    for c in list(concepts):  # and every superclass, so a subclass hangs on its parent
        concepts |= {x for x in g.transitive_objects(c, RDFS.subClassOf) if not isinstance(x, BNode)}
    props = {p for p in g.subjects(RDF.type, OWL.ObjectProperty)
             if set(g.objects(p, RDFS.domain)) <= concepts and set(g.objects(p, RDFS.range)) <= concepts}
    keep = concepts | props | {role} | questions | set(g.subjects(RDF.type, OWL.AnnotationProperty))
    keep |= {gw.Role, gw.Question, gw.Concern, gw.CompetencyQuestion, gw.askedBy}
    out = rdflib.Graph()
    out.bind("gw", NS)
    top = rdflib.URIRef(BASE + "gateway.ttl")
    for t in g.triples((top, None, None)):
        out.add(t)
    for s, p, o in g:
        if s not in keep:
            continue
        if isinstance(o, BNode):
            # A restriction, a union or a list on a kept class: all of it, and
            # only when every term of ours it names is in the view (a
            # restriction on a relation or a class left out would draw a node
            # the view does not declare).
            closure = _bnode_closure(g, o)
            if all(t in keep for triple in closure for t in triple
                   if isinstance(t, rdflib.URIRef) and str(t).startswith(NS)):
                out.add((s, p, o))
                for t in closure:
                    out.add(t)
        elif not isinstance(o, rdflib.URIRef) or not str(o).startswith(NS) or o in keep:
            out.add((s, p, o))
    return out


def _bnode_closure(g, node) -> list:
    """Every triple reachable from a blank node through blank nodes: a
    restriction, a union and its RDF list."""
    from rdflib import BNode

    out, todo, seen = [], [node], set()
    while todo:
        n = todo.pop()
        if n in seen:
            continue
        seen.add(n)
        for t in g.triples((n, None, None)):
            out.append(t)
            if isinstance(t[2], BNode):
                todo.append(t[2])
    return out


# ---------------------------------------------------------------------------
# Competency questions: what the ontology answers itself
# ---------------------------------------------------------------------------

SPARQL_PREFIXES = f"""PREFIX gw: <{NS}>
PREFIX owl: <http://www.w3.org/2002/07/owl#>
PREFIX rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#>
PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
PREFIX skos: <http://www.w3.org/2004/02/skos/core#>
"""


def answer(graph, query: str) -> list[str]:
    """Run a competency question's query; its ?answer values, sorted."""
    return sorted({str(row.answer) for row in graph.query(SPARQL_PREFIXES + query) if row.answer is not None})


def competency_questions(graph, role: str = "") -> list[tuple]:
    """(question, role, label, query, expected) for each competency question."""
    import rdflib
    from rdflib import RDF

    gw = rdflib.Namespace(NS)
    out = []
    for q in sorted(graph.subjects(RDF.type, gw.CompetencyQuestion)):
        asker = next(graph.objects(q, gw.askedBy))
        if role and asker != gw["role." + role]:
            continue
        labels = {o.language: str(o) for o in graph.objects(q, rdflib.RDFS.label)}
        out.append((q, str(asker).removeprefix(NS + "role."), labels, str(next(graph.objects(q, gw.sparql))),
                    sorted(str(o) for o in graph.objects(q, gw.expects))))
    return out


# ---------------------------------------------------------------------------
# The list of competency questions in README.md
# ---------------------------------------------------------------------------

README = DIR / "README.md"
ROLE_ORDER = ("user", "integrator", "admin", "operations", "governance", "auditor", "finance", "security", "developer")
QUESTIONS_START = "<!-- competency-questions: generated by `scripts/ontology.py questions`, do not edit by hand -->"
QUESTIONS_END = "<!-- /competency-questions -->"


def _cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ").strip()


def questions_table(graph=None) -> str:
    """Every competency question as a Markdown table, by role (the README's
    order) and id: the question in both languages, the concepts it involves
    and the answers it must give. Only what the views say, so it changes when
    a question does, never when the code does."""
    import rdflib

    graph = graph if graph is not None else merge()
    gw = rdflib.Namespace(NS)

    def label(term, lang="en"):
        labels = {o.language: str(o) for o in graph.objects(term, rdflib.RDFS.label)}
        return labels.get(lang) or labels.get(None) or str(term).removeprefix(NS)

    rows = ["| Role | Question | 問題 | Involves | Answers |", "|---|---|---|---|---|"]
    questions = competency_questions(graph)
    order = {role: i for i, role in enumerate(ROLE_ORDER)}
    for q, role, labels, _, expected in sorted(questions, key=lambda t: (order.get(t[1], 99), str(t[0]))):
        qid = str(q).removeprefix(NS)
        involves = ", ".join(sorted(label(c) for c in graph.objects(q, gw.involves)))
        rows.append(
            f"| [{label(gw['role.' + role])}](views/{role}.ttl) "
            f"| {_cell(labels.get('en', ''))}<br>`{qid}` "
            f"| {_cell(labels.get('zh-TW', ''))} "
            f"| {_cell(involves)} "
            f"| {'**exactly**' if is_exact(graph, q) else 'at least'}: {_cell(', '.join(f'`{e}`' for e in expected))} |"
        )
    return "\n".join(rows)


def readme_with_questions(text: str, table: str) -> str:
    """README.md's text with the block between the two markers replaced."""
    start, end = text.find(QUESTIONS_START), text.find(QUESTIONS_END)
    if start < 0 or end < start:
        raise SystemExit("docs/ontology/README.md: the competency-questions markers are missing")
    return text[: start + len(QUESTIONS_START)] + "\n\n" + table + "\n\n" + text[end:]


def is_exact(graph, question) -> bool:
    """Whether a competency question must give exactly its gw:expects (gw:exact true)."""
    import rdflib

    return any(o.toPython() is True for o in graph.objects(question, rdflib.URIRef(NS + "exact")))


# ---------------------------------------------------------------------------
# What a file, a table, a route, a setting or a name is about
# ---------------------------------------------------------------------------

RULES_FILE = ROOT / "CLAUDE.md"
_ROUTE = re.compile(r"^(GET|POST|PUT|PATCH|DELETE|HEAD)\s+(/\S*)$", re.IGNORECASE)
_TOP_PACKAGES = {"app", "app/core", "app/services", "app/routers", "app/models"}
_LANGS = {"en": "en", "zh": "zh-TW", "zh-TW": "zh-TW"}


def _as_route(what: str) -> tuple[str, str] | None:
    """(method, path) when `what` is a route: `GET /v1/usage`, or `/v1/usage` for any method."""
    found = _ROUTE.match(what)
    if found:
        return found.group(1).upper(), found.group(2)
    if what.startswith("/") and not Path(what).exists():
        return "", what
    return None


def _as_path(what: str) -> str:
    """A path as the ontology writes it: from the repository's root, no `./`, no trailing slash."""
    path = Path(what)
    for base in (None, Path.cwd()):
        candidate = path if base is None else base / path
        if candidate.is_absolute() and candidate.exists():
            try:
                return candidate.resolve().relative_to(ROOT).as_posix()
            except ValueError:
                pass
    text = what
    while text.startswith("./"):
        text = text[2:]
    return text.rstrip("/")


def rule_sections() -> list[tuple[str, str]]:
    """(section, rule) for every rule under `## Rules` in CLAUDE.md, in order."""
    out, section, inside = [], "", False
    for line in RULES_FILE.read_text(encoding="utf-8").splitlines():
        if line.startswith("## "):
            inside = line.strip() == "## Rules"
            continue
        if not inside:
            continue
        heading = re.match(r"^\*\*(.+)\*\*\s*$", line)
        if heading:
            section = heading.group(1).replace("`", "")
        elif line.startswith("- ") and section:
            out.append((section, line[2:].strip()))
    return out


def _rule_patterns(kind: str, name: str) -> list[str]:
    """How a rule would name it. A rule says `deps._authenticate`, `admin.users._owners`,
    `_admin_user_table.html`, `users.org_code`, `OVERFLOW_TICK_S`: never a full path."""
    if kind == "route":
        return [] if name == "/" else [rf"(?<![\w/]){re.escape(name)}(?![\w/-])"]
    if kind != "path":
        return [rf"(?<=[`.]){re.escape(name)}(?![\w-])"]
    patterns = [rf"(?<![\w./-]){re.escape(name)}(?![\w-])"]
    path = Path(name)
    if path.suffix == ".py" and name.startswith("app/"):
        parent = path.parent.as_posix()
        dotted = path.stem if parent in _TOP_PACKAGES else f"{path.parent.name}.{path.stem}"
        patterns.append(rf"(?<![\w.-]){re.escape(dotted)}\.[A-Za-z_]")
    elif path.suffix and path.name not in ("README.md", "__init__.py", "Dockerfile"):
        patterns.append(rf"(?<![\w./-]){re.escape(path.name)}(?![\w-])")
    return patterns


def rules_naming(kind: str, name: str) -> list[tuple[str, str]]:
    """The rules of CLAUDE.md that name it, as (section, rule)."""
    patterns = [re.compile(p) for p in _rule_patterns(kind, name)]
    return [(section, rule) for section, rule in rule_sections() if any(p.search(rule) for p in patterns)]


def about(graph, what: str) -> dict:
    """Everything the ontology says of a file or directory, a table or `table.column`,
    a route, a setting or a concept's name (a label in either language, an older name).

    Returns `kind`, `name`, `hits` (the concepts, relations and questions, each with why
    it was found), `facts` (what the code fixes of it) and `rules` (CLAUDE.md's)."""
    import rdflib
    from rdflib import OWL, RDF, RDFS, SKOS

    gw = rdflib.Namespace(NS)
    hits: dict = {}
    facts: list[str] = []

    def hit(subject, why: str) -> None:
        if not str(subject).startswith(NS):
            return
        if (subject, RDF.type, OWL.Class) in graph or (subject, RDF.type, OWL.ObjectProperty) in graph \
                or (subject, gw.askedBy, None) in graph:
            reasons = hits.setdefault(subject, [])
            if why not in reasons:
                reasons.append(why)
            return
        # An individual the code fixes (a check, a job, a route): what it is one of.
        for cls in graph.objects(subject, RDF.type):
            if cls != OWL.NamedIndividual:
                hit(cls, f"{_label(graph, subject)} is one")

    def literals(prop):
        return [(s, str(o)) for s, o in graph.subject_objects(gw[prop])]

    what = what.strip()
    route = _as_route(what)
    if route:
        kind, (method, path) = "route", route
        name = path

        def same(literal: str) -> bool:
            m, _, p = literal.partition(" ")
            return p == path and method in ("", m)

        for s, o in literals("route"):
            if same(o):
                hit(s, f"at {o}")
        for s, o in literals("answeredAt"):
            if same(o):
                hit(s, f"answered at {o}")
        for r in graph.subjects(RDF.type, gw.Route):
            label = _label(graph, r)
            if same(label):
                modules = sorted(str(p) for m in graph.objects(r, gw.handledBy) for p in graph.objects(m, gw.path))
                facts.append(f"{label} is handled by {', '.join(modules)}")
                for surface in graph.objects(r, gw.onSurface):
                    hit(surface, f"the surface of {label}")
        if not facts:
            facts.append("no such route is registered")
    else:
        name = _as_path(what)
        tables = {_label(graph, t) for t in graph.subjects(RDF.type, gw.Table)}
        if "/" in name or (ROOT / name).exists():
            kind = "path"
            for s, o in literals("code"):
                if o == name:
                    hit(s, "names it")
                elif name.startswith(o + "/") and o != "app":
                    hit(s, f"names {o}/")
                elif o.startswith(name + "/"):
                    hit(s, f"names {o}")
            for s, o in literals("test"):
                if o == name or o.startswith(name + "/"):
                    hit(s, "its test" if o == name else f"its test {o}")
            for s, o in literals("doc"):
                if o == name or ("#" not in name and o.partition("#")[0] == name):
                    hit(s, f"documented at {o}")
            for s, o in literals("answeredBy"):
                if o == name:
                    hit(s, "answered there")
            for module in graph.subjects(gw.path, rdflib.Literal(name)):
                served = sorted(graph.subjects(gw.handledBy, module), key=lambda r: _label(graph, r))
                if served:
                    labels = [_label(graph, r) for r in served]
                    facts.append(f"serves {len(labels)} route{'s' if len(labels) > 1 else ''}: "
                                 + ", ".join(labels[:8]) + (" ..." if len(labels) > 8 else ""))
                for r in served:
                    for surface in graph.objects(r, gw.onSurface):
                        hit(surface, "the surface of the routes it serves")
                    for concept in graph.subjects(gw.atRoute, r):
                        hit(concept, f"at {_label(graph, r)}, which it serves")
            if not (ROOT / name).exists():
                facts.append("no such file or directory in the repository")
        else:
            table, _, column = name.partition(".")
            kind = "table" if table in tables else "name"
            if table in tables:
                for s, o in literals("storedIn"):
                    if o == name or (not column and o.startswith(name + ".")):
                        hit(s, f"stored in {o}")
                    elif column and o == table:
                        hit(s, f"stored in {table}, the table")
            for s, o in literals("setting"):
                if o.lower() == name.lower() or o.lower().endswith("." + name.lower()):
                    kind = "setting" if kind == "name" else kind
                    hit(s, f"changed by {o}")
            if kind == "name":
                wanted = name.lower()

                def names(s) -> set[str]:
                    said = {str(o).lower() for p in (RDFS.label, SKOS.altLabel) for o in graph.objects(s, p)}
                    return said | {str(s).removeprefix(NS).lower()}

                ours = sorted({s for s in graph.subjects(RDFS.label, None) if str(s).startswith(NS)})
                for s in ours:
                    if wanted in names(s):
                        hit(s, "its name")
                if not hits and len(wanted) >= 3:
                    for s in ours:
                        if any(wanted in n for n in names(s)):
                            hit(s, "its name has it")

    rules = rules_naming(kind, name) if kind != "name" else []
    return {"what": what, "kind": kind, "name": name, "hits": hits, "facts": facts, "rules": rules}


def _label(graph, node, lang: str = "en") -> str:
    from rdflib import RDFS

    labels = {o.language: str(o) for o in graph.objects(node, RDFS.label)}
    return labels.get(lang) or labels.get("en") or next(iter(labels.values()), str(node).removeprefix(NS))


def _said(graph, node, prop, lang: str) -> list[str]:
    values = {}
    for o in graph.objects(node, prop):
        values.setdefault(getattr(o, "language", None), []).append(str(o))
    return sorted(values.get(lang) or values.get("en") or values.get(None) or [])


def _history_order(source: str):
    """Pull requests by number, then commits."""
    return (0, int(source[1:])) if source.startswith("#") else (1, source)


def restrictions(graph, cls, lang: str = "en") -> list[str]:
    """A class's rules, as `<relation> <only | some | exactly n | at most n | at least n> <class>`."""
    from rdflib import OWL, RDF, RDFS

    out = []
    for r in graph.objects(cls, RDFS.subClassOf):
        if (r, RDF.type, OWL.Restriction) not in graph:
            continue
        relation = _label(graph, graph.value(r, OWL.onProperty), lang)
        for prop, word in ((OWL.allValuesFrom, "only"), (OWL.someValuesFrom, "some")):
            if (target := graph.value(r, prop)) is not None:
                out.append(f"{relation} {word} {_label(graph, target, lang)}")
        for prop, word in ((OWL.qualifiedCardinality, "exactly"), (OWL.maxQualifiedCardinality, "at most"),
                           (OWL.minQualifiedCardinality, "at least")):
            if (n := graph.value(r, prop)) is not None:
                out.append(f"{relation} {word} {n} {_label(graph, graph.value(r, OWL.onClass), lang)}")
    return sorted(out)


def tests_for(graph, results: list[dict]) -> list[str]:
    """The test files to run after a change to what was asked about: the tests of everything
    found, the test files the matching rules name, a test file that was itself asked about
    and the one named after a module (tests/test_<module>.py)."""
    import rdflib

    gw = rdflib.Namespace(NS)
    out = set()
    for result in results:
        for subject in result["hits"]:
            out |= {str(o) for o in graph.objects(subject, gw.test)}
        for _, rule in result["rules"]:
            out |= {t for t in re.findall(r"tests/test_\w+\.py", rule) if (ROOT / t).exists()}
        if result["kind"] == "path":
            # A test file that was itself asked about, and the test file named after a module.
            own = result["name"] if result["name"].startswith("tests/") else f"tests/test_{Path(result['name']).stem}.py"
            if re.fullmatch(r"tests/test_\w+\.py", own) and (ROOT / own).is_file():
                out.add(own)
    return sorted(out)


def render_about(graph, results: list[dict], lang: str = "en", full: bool = False, show_rules: bool = False) -> str:
    """What `about` found, as text: per thing asked about what the code fixes of it, then each
    concept once (what it is, why it was built this way and where that was said, what is easy
    to get wrong, its tests and doc; with `full` also
    where it lives and its relations), the questions answered there, CLAUDE.md's rules that
    name it, and the tests to run."""
    import textwrap

    import rdflib
    from rdflib import OWL, RDF, RDFS, SKOS

    gw = rdflib.Namespace(NS)
    lang = _LANGS.get(lang, "en")
    lines: list[str] = []

    def kind_of(s) -> str:
        if (s, gw.askedBy, None) in graph:
            return "question"
        return "concept" if (s, RDF.type, OWL.Class) in graph else "relation"

    def wrapped(text: str, first: str = "    ") -> list[str]:
        return textwrap.wrap(text, width=100, initial_indent=first, subsequent_indent=" " * len(first)) or [first]

    def row(title: str, values) -> None:
        values = list(values)
        if values:
            lines.extend(wrapped(", ".join(values), first=f"    {title:<9}"))

    why: dict = {}
    for result in results:
        things = [s for s in result["hits"] if kind_of(s) != "question"]
        lines.append(f"== {result['what']} ==")
        for fact in result["facts"]:
            lines.extend(wrapped(fact, first="  "))
        if things:
            named = sorted(_label(graph, s, lang) for s in things)
            lines.extend(wrapped(", ".join(named), first=f"  {len(named)} in the ontology: "))
        elif result["kind"] == "path":
            lines.append("  no concept of docs/ontology names it")
        else:
            lines.append("  nothing in docs/ontology is called that, stored there or changed by it")
            closest = [_label(graph, s, lang) for _, s, _ in search(graph, result["what"], kinds=("concept", "relation"))[:3]]
            if closest:
                lines.extend(wrapped(", ".join(closest), first="  closest by search: "))
        if result["rules"]:
            lines.append(f"  {len(result['rules'])} rules of CLAUDE.md name it" if len(result["rules"]) > 1
                         else "  1 rule of CLAUDE.md names it")
        lines.append("")
        for subject, reasons in result["hits"].items():
            seen = why.setdefault(subject, [])
            for reason in reasons:
                text = reason if len(results) == 1 else f"{result['what']}: {reason}"
                if text not in seen:
                    seen.append(text)

    order = sorted(why, key=lambda s: (kind_of(s) != "concept", kind_of(s) == "question", _label(graph, s).lower()))
    questions = [s for s in order if kind_of(s) == "question"]
    for s in order:
        if kind_of(s) == "question":
            continue
        en, zh = _label(graph, s, "en"), _label(graph, s, "zh-TW")
        title = en if zh == en else f"{en} · {zh}"
        where = "relations.ttl" if kind_of(s) == "relation" else f"{next(iter(graph.objects(s, gw.area)), 'core')}.ttl"
        lines.append(f"{title}   [{kind_of(s)}, {where}]")
        lines.extend(wrapped("; ".join(why[s]), first="    found:   "))
        if kind_of(s) == "relation":
            ends = [_label(graph, graph.value(s, p), lang) for p in (RDFS.domain, RDFS.range)]
            lines.append(f"    {ends[0]} -> {ends[1]}")
        for text in _said(graph, s, RDFS.comment, lang):
            lines.extend(wrapped(text))
        said_in = ", ".join(sorted((str(o) for o in graph.objects(s, gw.history)), key=_history_order))
        for text in _said(graph, s, gw.rationale, lang):
            lines.extend(wrapped(f"{text} ({said_in})", first="    WHY:     "))
        for text in _said(graph, s, gw.caution, lang):
            lines.extend(wrapped(text, first="    CAUTION: "))
        row("not:", (_label(graph, o, lang) for o in sorted(graph.objects(s, gw.notToConfuseWith))))
        if full:
            row("also:", _said(graph, s, SKOS.altLabel, lang))
            row("kind of:", (_label(graph, o, lang) for o in sorted(graph.objects(s, RDFS.subClassOf))
                             if str(o).startswith(NS)))
            row("kinds:", sorted(_label(graph, o, lang) for o in graph.subjects(RDFS.subClassOf, s)))
            row("rules:", restrictions(graph, s, lang))
            edges = []
            for p in sorted(graph.subjects(RDF.type, OWL.ObjectProperty)):
                domain, target = graph.value(p, RDFS.domain), graph.value(p, RDFS.range)
                if s in (domain, target):
                    edges.append(f"{_label(graph, domain, lang)} -{_label(graph, p, lang)}-> {_label(graph, target, lang)}")
            row("edges:", edges)
            row("stored:", sorted(str(o) for o in graph.objects(s, gw.storedIn)))
            row("code:", sorted(str(o) for o in graph.objects(s, gw.code)))
            row("routes:", sorted(str(o) for o in graph.objects(s, gw.route)))
            row("settings:", sorted(str(o) for o in graph.objects(s, gw.setting)))
            family = {s} | set(graph.transitive_subjects(RDFS.subClassOf, s))
            row("asked by:", sorted({str(role).removeprefix(NS + "role.") for q in graph.subjects(gw.involves, None)
                                     if set(graph.objects(q, gw.involves)) & family
                                     for role in graph.objects(q, gw.askedBy)}))
        row("tests:", sorted(str(o) for o in graph.objects(s, gw.test)))
        row("doc:", sorted(str(o) for o in graph.objects(s, gw.doc)))
        lines.append("")

    if questions:
        lines.append("Questions answered there")
        for q in questions:
            role = str(next(graph.objects(q, gw.askedBy))).removeprefix(NS + "role.")
            lines.extend(wrapped(_label(graph, q, lang), first=f"    [{role}] "))
        lines.append("")

    rules: dict[str, list[str]] = {}
    for result in results:
        for section, rule in result["rules"]:
            if rule not in rules.setdefault(section, []):
                rules[section].append(rule)
    if rules:
        lines.append("Rules that name it (CLAUDE.md, under Rules)" + ("" if show_rules else "; --rules prints them"))
        for section, found in rules.items():
            lines.append(f"    {section}: {len(found)}")
            if show_rules:
                for rule in found:
                    lines.extend(wrapped(rule, first="      - "))
        lines.append("")

    tests = tests_for(graph, results)
    if tests:
        lines.append("Tests to run")
        lines.append("    " + " ".join(["uv run pytest", *tests, "-q"]))  # one line: it is pasted into a shell
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def changed_files(base: str = "") -> list[str]:
    """The files this branch changed since `base` (default origin/main, else main), with what is
    changed and not committed yet and the new files git does not ignore. Deleted files are left out."""
    import subprocess

    def git(*args: str) -> list[str]:
        done = subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True)
        return [line for line in done.stdout.splitlines() if line.strip()] if done.returncode == 0 else []

    if not base:
        base = next((b for b in ("origin/main", "main") if git("rev-parse", "--verify", "--quiet", b)), "HEAD")
    names = git("diff", "--name-only", "--diff-filter=d", f"{base}...HEAD") + git("diff", "--name-only", "--diff-filter=d", "HEAD")
    names += git("ls-files", "--others", "--exclude-standard")
    return sorted({n for n in names if (ROOT / n).exists()})


# ---------------------------------------------------------------------------
# search: words in, concepts out, ranked
# ---------------------------------------------------------------------------
#
# Each concept, relation and role question is a document with fields of their own weight:
# its names, where it lives in the code, what it is, what is easy to get wrong, why it was
# built so. Ranked by BM25F over those fields. English words are cut at snake_case, camelCase,
# dots and slashes and brought to a rough stem (replaced, replaces, replace are one word);
# Chinese is compared two characters at a time, and a pair that nothing in the ontology holds
# is compared again character by character (替換 still finds 汰換, at a discount). Nothing but
# the ontology's own text is read: a word that finds nothing is fixed by giving the concept that
# word as a skos:altLabel, never by a list of synonyms here.

SEARCH_FIELDS = {"name": 3.0, "code": 1.5, "members": 1.5, "what": 1.0, "caution": 1.0, "why": 0.8}
_BM25_K1, _BM25_B = 1.2, 0.75
_STOP_EN = frozenset(
    "a an and are as at be by can could did do does for from has have how i if in into is it its "
    "me my no not of on or our should so than that the their then there this to was we were what "
    "when where which who why will with would you your".split())
_STOP_ZH = frozenset("的 是 了 在 和 與 或 不 有 會 要 為 什 麼 怎 樣 嗎 呢 一 個 這 那 也 就 都 被 把 它 什麼 為什 怎麼 如何 為何 哪些 是否 可以".split())
_CJK = re.compile(r"[㐀-鿿豈-﫿]+")
_STRUCTURE = ("Route", "Module", "Package", "Table", "Endpoint", "Role", "Concern", "CompetencyQuestion")


def _stem(word: str) -> str:
    """A rough English stem, the same for a word and its inflections: enough to rank, not a lemma."""
    if len(word) <= 3 or not word.isalpha():
        return word
    if word.endswith("ies") and len(word) > 4:
        return word[:-3] + "y"
    for suffix in ("ing", "ed", "es", "s"):
        if word.endswith(suffix) and not word.endswith("ss") and len(word) - len(suffix) >= (3 if suffix == "ing" else 2):
            word = word[: -len(suffix)]
            break
    return word[:-1] if word.endswith("e") and len(word) > 3 else word


def _terms(text: str, query: bool = False) -> list[str]:
    """The terms of a text: English stems, and Chinese as pairs of characters (in a document
    also single characters, which a query falls back to). Stop words are left out."""
    import unicodedata

    text = unicodedata.normalize("NFKC", text)
    out: list[str] = []
    for run in _CJK.findall(text):
        pairs = [run[i:i + 2] for i in range(len(run) - 1)] or [run]
        out += [t for t in pairs if t not in _STOP_ZH]
        if not query:
            out += [c for c in run if c not in _STOP_ZH] if len(run) > 1 else []
    latin = _CJK.sub(" ", text)
    latin = re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", " ", latin)
    for word in re.findall(r"[a-z0-9]+", latin.lower()):
        if word not in _STOP_EN:
            out.append(_stem(word))
    return out


_INDEX: dict = {}


def search_index(graph) -> dict:
    """The documents to search, built once per graph: per subject its kind and its terms per field."""
    import rdflib
    from rdflib import OWL, RDF, RDFS, SKOS

    if id(graph) in _INDEX:
        return _INDEX[id(graph)]
    gw = rdflib.Namespace(NS)
    docs: dict = {}

    def add(subject, field: str, text) -> None:
        if text:
            docs[subject]["fields"].setdefault(field, []).extend(_terms(str(text)))

    subjects = [(s, "concept") for s in sorted(set(graph.subjects(RDF.type, OWL.Class))) if str(s).startswith(NS)]
    subjects += [(s, "relation") for s in sorted(set(graph.subjects(RDF.type, OWL.ObjectProperty))) if str(s).startswith(NS)]
    subjects += [(s, "question") for s in sorted(set(graph.subjects(gw.askedBy, None)))]
    for s, kind in subjects:
        docs[s] = {"kind": kind, "fields": {}}
        local = str(s).removeprefix(NS)
        for text in [local if kind != "question" else "", *graph.objects(s, RDFS.label), *graph.objects(s, SKOS.altLabel)]:
            add(s, "name" if kind != "question" else "what", text)
        for prop in (gw.code, gw.storedIn, gw.setting, gw.route):
            for text in graph.objects(s, prop):
                add(s, "code", text)
        for prop, field in ((RDFS.comment, "what"), (gw.caution, "caution"), (gw.rationale, "why")):
            for text in graph.objects(s, prop):
                add(s, field, text)
    # What the code fixes of a concept (its checks, jobs, rules, tools) is found under it.
    structure = {gw[name] for name in _STRUCTURE}
    for individual in set(graph.subjects(RDF.type, OWL.NamedIndividual)):
        for cls in graph.objects(individual, RDF.type):
            if cls in docs and cls not in structure:
                for text in [*graph.objects(individual, RDFS.label), *graph.objects(individual, RDFS.comment)]:
                    add(cls, "members", text)
    df: dict = {}
    lengths: dict = {}
    for doc in docs.values():
        for term in {t for terms in doc["fields"].values() for t in terms}:
            df[term] = df.get(term, 0) + 1
        for field, terms in doc["fields"].items():
            lengths.setdefault(field, []).append(len(terms))
    _INDEX[id(graph)] = index = {
        "docs": docs, "df": df, "n": len(docs),
        "avg": {f: (sum(v) / len(v)) for f, v in lengths.items()},
    }
    return index


def _query_terms(index: dict, query: str) -> list[tuple[str, float]]:
    """The query's terms with their weight. A Chinese pair that no document holds is replaced
    by its characters at a third of the weight; an English word of four letters or more that no
    document holds also counts as the start of a word."""
    out: list[tuple[str, float]] = []
    for term in dict.fromkeys(_terms(query, query=True)):
        if term in index["df"]:
            out.append((term, 1.0))
        elif _CJK.fullmatch(term):
            out += [(c, 1 / 3) for c in term if c not in _STOP_ZH and c in index["df"]]
        elif len(term) >= 4:
            out.append((term + "*", 0.5))
    return out


def search(graph, query: str, kinds=("concept", "relation", "question")) -> list[tuple[float, object, list[str]]]:
    """The subjects that match `query`, best first, as (score, subject, the fields it matched in).
    Ties go by label, so the order is the same every run."""
    import math

    index = search_index(graph)
    terms = _query_terms(index, query)
    n = index["n"]
    out = []
    for subject, doc in index["docs"].items():
        if doc["kind"] not in kinds:
            continue
        score, matched = 0.0, set()
        for term, weight in terms:
            prefix = term.endswith("*")
            stem = term.rstrip("*")
            df = sum(1 for d in index["docs"].values() if any(t.startswith(stem) for ts in d["fields"].values() for t in ts)) \
                if prefix else index["df"].get(term, 0)
            if not df:
                continue
            idf = math.log(1 + (n - df + 0.5) / (df + 0.5))
            tf = 0.0
            for field, terms_of in doc["fields"].items():
                count = sum(1 for t in terms_of if t.startswith(stem)) if prefix else terms_of.count(term)
                if count:
                    matched.add(field)
                    norm = 1 - _BM25_B + _BM25_B * len(terms_of) / index["avg"][field]
                    tf += SEARCH_FIELDS[field] * count / norm
            if tf:
                score += weight * idf * tf / (_BM25_K1 + tf)
        if score > 0:
            out.append((score, subject, [f for f in SEARCH_FIELDS if f in matched]))
    out.sort(key=lambda r: (-r[0], _label(graph, r[1]).lower()))
    return out


def render_search(graph, query: str, lang: str = "en", limit: int = 8) -> str:
    """What `search` found, as text: the concepts and relations best first, each with what it is
    (or, where the words were found elsewhere, the sentence that holds most of them), then the
    role questions that ask about it."""
    import textwrap

    import rdflib
    from rdflib import RDFS

    gw = rdflib.Namespace(NS)
    lang = _LANGS.get(lang, "en")
    wanted = {t for t, _ in _query_terms(search_index(graph), query)}
    lines = [f"== search: {query} =="]
    found = search(graph, query, kinds=("concept", "relation"))
    if not found:
        lines.append("  nothing in docs/ontology says that: try other words, or English and Chinese both")
        return "\n".join(lines) + "\n"

    def hits(sentence: str) -> int:
        have = set(_terms(sentence))
        return sum(1 for w in wanted if w in have or (w.endswith("*") and any(h.startswith(w[:-1]) for h in have)))

    def sentences(subject, in_lang: str) -> list[tuple[str, str]]:
        props = {"what": RDFS.comment, "caution": gw.caution, "why": gw.rationale}
        return [(field, part) for field, prop in props.items() for text in _said(graph, subject, prop, in_lang)
                for part in re.split(r"(?<=[.;])\s+|(?<=[。；])", text) if part.strip()]

    def best_sentence(subject) -> str:
        """The sentence that holds most of the words, in the language asked for, else in the
        other one (English words asked in a Chinese listing), else what the concept is."""
        for in_lang in dict.fromkeys((lang, "en", "zh-TW")):
            said = sentences(subject, in_lang)
            if said and (best := max(said, key=lambda fs: (hits(fs[1]), fs[0] == "what")))[1] and hits(best[1]):
                field, sentence = best
                return {"what": "", "caution": "CAUTION: ", "why": "WHY: "}[field] + sentence.strip()
        said = sentences(subject, lang)
        return said[0][1].strip() if said else ""

    top = found[0][0]
    for rank, (score, subject, fields) in enumerate(found[:limit], 1):
        en, zh = _label(graph, subject, "en"), _label(graph, subject, "zh-TW")
        title = en if zh == en else f"{en} · {zh}"
        kind = search_index(graph)["docs"][subject]["kind"]
        where = "relations.ttl" if kind == "relation" else f"{next(iter(graph.objects(subject, gw.area)), 'core')}.ttl"
        lines.append(f"{rank:>2}. {title}   [{kind}, {where}]")
        lines.append(f"      found in: {', '.join(fields)}   ({score / top:.0%})")
        sentence = best_sentence(subject)
        if sentence:
            lines.extend(textwrap.wrap(sentence, width=100, initial_indent="      ", subsequent_indent="      ",
                                       max_lines=3, placeholder=" …"))
    if len(found) > limit:
        lines.append(f"    ... {len(found) - limit} more (--limit)")
    questions = search(graph, query, kinds=("question",))[:3]
    if questions:
        lines.append("")
        lines.append("Questions that ask it")
        for _, q, _ in questions:
            role = str(next(graph.objects(q, gw.askedBy))).removeprefix(NS + "role.")
            lines.extend(textwrap.wrap(_label(graph, q, lang), width=100, initial_indent=f"    [{role}] ",
                                       subsequent_indent="    "))
    lines.append("")
    first = _label(graph, found[0][1], "en")
    lines.append(f'More of one: uv run python scripts/ontology.py about "{first}"')
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    a = sub.add_parser("abox", help="generate docs/ontology/abox.ttl from the code")
    a.add_argument("--check", action="store_true", help="only say whether the committed file is current")
    m = sub.add_parser("merge", help="write every file as one, for a viewer")
    m.add_argument("-o", "--output", help="file to write (default: stdout)")
    m.add_argument("--format", choices=("turtle", "xml"), default="turtle")
    m.add_argument("--view", default="", help="only one role's view: user, integrator, admin, operations, governance, auditor, finance, security, developer")
    k = sub.add_parser("ask", help="run the competency questions and print their answers")
    k.add_argument("--role", default="", help="only this role's questions")
    t = sub.add_parser("questions", help="write the list of competency questions into docs/ontology/README.md")
    t.add_argument("--check", action="store_true", help="only say whether README.md's list is current")
    b = sub.add_parser("about", help="what the ontology and CLAUDE.md's rules say of a file, a table, a route, a setting or a name")
    b.add_argument("what", nargs="*", help="a file or directory, a table or table.column, a route (\"GET /v1/usage\" or "
                                           "/v1/usage), a setting, or a concept's name in either language")
    b.add_argument("--changed", nargs="?", const="", metavar="BASE",
                   help="the files this branch changed since BASE (default origin/main), committed or not")
    b.add_argument("--full", action="store_true", help="also where each concept lives, its relations and who asks about it")
    b.add_argument("--rules", action="store_true", help="print the rules of CLAUDE.md that name it, not only their sections")
    b.add_argument("--lang", choices=sorted(_LANGS), default="en", help="the language of the explanations (default en)")
    f = sub.add_parser("search", help="the concepts that words describe, best first, in English or Chinese")
    f.add_argument("words", nargs="+", help="what you are looking for, in your own words (\"why is the key replaced\", 金鑰 汰換)")
    f.add_argument("--lang", choices=sorted(_LANGS), default="en", help="the language of the explanations (default en)")
    f.add_argument("--limit", type=int, default=8, help="how many to show (default 8)")
    args = parser.parse_args()

    if args.command == "search":
        query = " ".join(args.words).strip()
        if not _terms(query, query=True):
            print("nothing to search for: give a word that is not a stop word", file=sys.stderr)
            return 1
        sys.stdout.write(render_search(merge(), query, lang=args.lang, limit=max(1, args.limit)))
        return 0

    if args.command == "about":
        targets = list(args.what) + (changed_files(args.changed) if args.changed is not None else [])
        if not targets:
            print("nothing to look up: name a file, a table, a route, a setting or a concept, or pass --changed",
                  file=sys.stderr)
            return 1
        graph = merge()
        results = [about(graph, what) for what in targets]
        full = args.full or all(r["kind"] == "name" for r in results)
        sys.stdout.write(render_about(graph, results, lang=args.lang, full=full, show_rules=args.rules))
        return 0

    if args.command == "questions":
        current = README.read_text(encoding="utf-8")
        text = readme_with_questions(current, questions_table())
        if args.check:
            if text == current:
                return 0
            print("docs/ontology/README.md's question list is not current: run uv run python scripts/ontology.py questions",
                  file=sys.stderr)
            return 1
        README.write_text(text, encoding="utf-8")
        print(f"wrote {README.relative_to(ROOT)}")
        return 0

    if args.command == "ask":
        graph = merge()
        for _, role, labels, query, _ in competency_questions(graph, args.role):
            print(f"[{role}] {labels.get('zh-TW', '')}  /  {labels.get('en', '')}")
            for value in answer(graph, query):
                print(f"    {value}")
            print()
        return 0

    if args.command == "abox":
        text = build_abox()
        if args.check:
            if ABOX.exists() and ABOX.read_text(encoding="utf-8") == text:
                return 0
            print("docs/ontology/abox.ttl is not what the code says: run uv run python scripts/ontology.py abox",
                  file=sys.stderr)
            return 1
        ABOX.write_text(text, encoding="utf-8")
        print(f"wrote {ABOX.relative_to(ROOT)}")
        return 0

    data = merge(args.view).serialize(format=args.format)
    if args.output:
        Path(args.output).write_text(data, encoding="utf-8")
        print(f"wrote {args.output}", file=sys.stderr)
    else:
        sys.stdout.write(data)
    return 0


if __name__ == "__main__":
    sys.exit(main())
