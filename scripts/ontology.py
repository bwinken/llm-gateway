#!/usr/bin/env python3
"""The gateway's ontology (docs/ontology/): generate its ABox, merge its files.

    uv run python scripts/ontology.py abox            # rewrite docs/ontology/abox.ttl from the code
    uv run python scripts/ontology.py abox --check    # exit 1 when abox.ttl is not what the code says
    uv run python scripts/ontology.py ask [--role finance]
                                                      # run the competency questions, print the answers
    uv run python scripts/ontology.py questions [--check]
                                                      # write their list into docs/ontology/README.md
    uv run python scripts/ontology.py merge -o all.ttl [--format xml] [--view finance]
                                                      # every file in one, for a viewer that takes one file (WebVOWL);
                                                      # --view: only what one role is interested in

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
    args = parser.parse_args()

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
