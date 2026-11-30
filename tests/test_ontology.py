"""``docs/ontology.ttl`` says what each concept of the gateway is and where
it lives. It is only worth opening while that is true, so everything it
names is checked here against the code: the files, tables, columns, routes,
settings, tests and doc anchors, and every table belongs to a concept.

rdflib is a dev dependency: nothing in the gateway reads the file."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TTL = ROOT / "docs" / "ontology.ttl"
NS = "https://github.com/bwinken/llm-gateway/blob/main/docs/ontology.ttl#"
AREAS = {"identity", "models-and-routing", "limits", "usage", "client-governance", "security-and-ops", "surfaces"}
LANGS = {"en", "zh-TW"}

rdflib = pytest.importorskip("rdflib")
from rdflib import OWL, RDF, RDFS, Literal, Namespace, URIRef  # noqa: E402

GW = Namespace(NS)


@pytest.fixture(scope="module")
def graph():
    g = rdflib.Graph()
    g.parse(TTL, format="turtle")
    return g


def _ours(g, kind) -> set[URIRef]:
    return {s for s in g.subjects(RDF.type, kind) if isinstance(s, URIRef) and str(s).startswith(NS)}


def _values(g, prop) -> list[tuple[URIRef, str]]:
    return [(s, str(o)) for s, o in g.subject_objects(GW[prop])]


def _langs(g, subject, prop) -> set[str]:
    return {o.language for o in g.objects(subject, prop) if isinstance(o, Literal)}


# ── the file itself ──

def test_it_parses_and_has_concepts_and_relations(graph):
    assert len(_ours(graph, OWL.Class)) >= 30
    assert len(_ours(graph, OWL.ObjectProperty)) >= 20


def test_every_term_it_uses_is_declared(graph):
    # A typo (gw:SeviceAccount) would otherwise be a new, silent node.
    declared = _ours(graph, OWL.Class) | _ours(graph, OWL.ObjectProperty) | _ours(graph, OWL.AnnotationProperty)
    used = {t for triple in graph for t in triple if isinstance(t, URIRef) and str(t).startswith(NS)}
    assert sorted(used - declared) == []


def test_every_term_is_labelled_and_explained_in_both_languages(graph):
    for term in _ours(graph, OWL.Class) | _ours(graph, OWL.ObjectProperty) | _ours(graph, OWL.AnnotationProperty):
        assert _langs(graph, term, RDFS.label) >= LANGS, term
    for cls in _ours(graph, OWL.Class):
        assert _langs(graph, cls, RDFS.comment) >= LANGS, cls
        for prop in ("caution",):
            if (cls, GW[prop], None) in graph:
                assert _langs(graph, cls, GW[prop]) >= LANGS, (cls, prop)


def test_every_concept_has_its_area_and_its_code(graph):
    for cls in _ours(graph, OWL.Class):
        areas = {str(o) for o in graph.objects(cls, GW.area)}
        assert len(areas) == 1 and areas <= AREAS, cls
        assert list(graph.objects(cls, GW.code)), f"{cls} names no code"


def test_every_relation_is_an_edge_between_two_concepts(graph):
    # One domain and one range, both concepts here: that is what a viewer
    # draws as an edge.
    classes = _ours(graph, OWL.Class)
    for prop in _ours(graph, OWL.ObjectProperty):
        domains, ranges = list(graph.objects(prop, RDFS.domain)), list(graph.objects(prop, RDFS.range))
        assert len(domains) == 1 and domains[0] in classes, prop
        assert len(ranges) == 1 and ranges[0] in classes, prop


def test_not_to_confuse_with_points_at_a_concept(graph):
    classes = _ours(graph, OWL.Class)
    pairs = list(graph.subject_objects(GW.notToConfuseWith))
    assert pairs
    for a, b in pairs:
        assert a in classes and b in classes and a != b


# ── what it names exists ──

def test_every_path_exists(graph):
    for subject, path in _values(graph, "code") + [(s, p) for s, p in _values(graph, "test")]:
        assert (ROOT / path).exists(), f"{subject}: {path}"
    for _, path in _values(graph, "test"):
        assert path.startswith("tests/test_") and path.endswith(".py"), path


def _tables() -> dict[str, set[str]]:
    import app.models.schema  # noqa: F401 - registers the tables
    from sqlmodel import SQLModel

    return {name: set(table.columns.keys()) for name, table in SQLModel.metadata.tables.items()}


def test_every_table_and_column_exists(graph):
    tables = _tables()
    for subject, where in _values(graph, "storedIn"):
        table, _, column = where.partition(".")
        assert table in tables, f"{subject}: no table {table}"
        if column:
            assert column in tables[table], f"{subject}: no column {where}"


def test_every_table_belongs_to_a_concept(graph):
    named = {where.partition(".")[0] for _, where in _values(graph, "storedIn")}
    assert sorted(set(_tables()) - named) == [], "a table no concept in docs/ontology.ttl stores"


def _registered_routes() -> set[str]:
    from fastapi.routing import iter_route_contexts

    from app.main import app

    return {
        f"{method} {context.path}"
        for context in iter_route_contexts(app.routes)
        for method in (context.methods or ())
    }


def test_every_route_is_registered(graph):
    routes = _registered_routes()
    assert len(routes) > 100
    for subject, route in _values(graph, "route"):
        assert route in routes, f"{subject}: {route} is not registered"


def _setting_sources() -> str:
    files = list((ROOT / "app").rglob("*.py")) + [
        ROOT / "config.toml.example", ROOT / ".env.example", ROOT / "deploy" / "docker-compose.yml",
    ]
    return "\n".join(f.read_text(encoding="utf-8") for f in files if f.exists())


def test_every_setting_is_read_somewhere(graph):
    text = _setting_sources()
    for subject, setting in _values(graph, "setting"):
        name = re.findall(r"[A-Za-z_][A-Za-z0-9_]*", setting)[-1]  # [app].overflow_mode -> overflow_mode
        assert re.search(rf"\b{re.escape(name)}\b", text), f"{subject}: {setting} is read nowhere"


def _slug(heading: str) -> str:
    # GitHub's anchor for a heading: lower case, punctuation dropped, spaces to hyphens.
    text = heading.strip().lower()
    text = re.sub(r"[^\w\- ]", "", text)
    return text.replace(" ", "-")


def test_every_doc_anchor_is_a_heading(graph):
    for subject, ref in _values(graph, "doc"):
        path, _, anchor = ref.partition("#")
        doc = ROOT / path
        assert doc.exists(), f"{subject}: {path}"
        if anchor:
            headings = re.findall(r"^#{1,6} (.+)$", doc.read_text(encoding="utf-8"), re.M)
            assert anchor in {_slug(h) for h in headings}, f"{subject}: no heading #{anchor} in {path}"


def test_the_anchor_slug_is_githubs():
    # The slugs CLAUDE.md already links to.
    assert _slug("Account endpoints (`/v1/me`, `/v1/status`)") == "account-endpoints-v1me-v1status"
    assert _slug("Unified `/v1/*` dispatch") == "unified-v1-dispatch"
