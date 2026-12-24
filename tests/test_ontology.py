"""``docs/ontology/`` says what each concept of the gateway is and where it
lives. It is only worth opening while that is true, so everything it names
is checked here against the code: the files, tables, columns, routes,
settings, tests and doc anchors; every table belongs to a concept; each
term is declared in the file it belongs to; and the generated ``abox.ttl``
is what the code says now.

rdflib is a dev dependency: nothing in the gateway reads these files."""

from __future__ import annotations

import importlib.util
import re
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
DIR = ROOT / "docs" / "ontology"
NS = "https://github.com/bwinken/llm-gateway/tree/HEAD/docs/ontology#"
BASE = "https://github.com/bwinken/llm-gateway/tree/HEAD/docs/ontology/"
AREAS = {"identity", "applications", "models-and-routing", "limits", "usage", "client-governance", "security-and-ops",
         "surfaces", "mcp", "code", "core"}
ROLES = {"user", "integrator", "admin", "operations", "governance", "auditor", "finance", "security", "developer"}
ALIGNED = {  # the standard vocabularies alignments.ttl may point at
    "https://schema.org/", "http://www.w3.org/ns/prov#", "http://xmlns.com/foaf/0.1/",
    "http://www.w3.org/ns/org#", "http://www.w3.org/2006/time#", "http://www.w3.org/ns/hydra/core#",
}
LANGS = {"en", "zh-TW"}

rdflib = pytest.importorskip("rdflib")
from rdflib import OWL, RDF, RDFS, SKOS, BNode, Literal, Namespace, URIRef  # noqa: E402
from rdflib.compare import isomorphic  # noqa: E402

GW = Namespace(NS)


def _parse(*paths: Path):
    g = rdflib.Graph()
    for p in paths:
        g.parse(p, format="turtle")
    return g


@pytest.fixture(scope="module")
def files() -> dict[str, object]:
    return {p.relative_to(DIR).as_posix(): _parse(p) for p in sorted(DIR.rglob("*.ttl"))}


@pytest.fixture(scope="module")
def graph():
    return _parse(*sorted(DIR.rglob("*.ttl")))


def _ours(g, kind) -> set[URIRef]:
    return {s for s in g.subjects(RDF.type, kind) if isinstance(s, URIRef) and str(s).startswith(NS)}


def _values(g, prop) -> list[tuple[URIRef, str]]:
    return [(s, str(o)) for s, o in g.subject_objects(GW[prop])]


def _langs(g, subject, prop) -> set[str]:
    return {o.language for o in g.objects(subject, prop) if isinstance(o, Literal)}


def _script():
    spec = importlib.util.spec_from_file_location("ontology_script", ROOT / "scripts" / "ontology.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ── the files and what goes in which ──

def test_it_parses_and_has_concepts_relations_and_individuals(graph):
    assert len(_ours(graph, OWL.Class)) >= 50
    assert len(_ours(graph, OWL.ObjectProperty)) >= 40
    assert len(_ours(graph, OWL.NamedIndividual)) >= 250  # routes alone are more


def test_gateway_ttl_imports_every_file_and_the_catalog_finds_each(files):
    names = sorted(n for n in files if n != "gateway.ttl")
    imported = {str(o) for o in files["gateway.ttl"].objects(None, OWL.imports)}
    assert imported == {BASE + n for n in names}
    catalog = ET.parse(DIR / "catalog-v001.xml").getroot()
    mapped = {e.get("name"): e.get("uri") for e in catalog}
    assert mapped == {BASE + n: n for n in files}
    for name, g in files.items():  # each file is the ontology its IRI says
        assert (URIRef(BASE + name), RDF.type, OWL.Ontology) in g, name


def test_each_term_is_declared_once_in_the_file_it_belongs_to(files):
    where: dict[URIRef, list[str]] = {}
    for name, g in files.items():
        for kind in (OWL.Class, OWL.ObjectProperty, OWL.AnnotationProperty, OWL.NamedIndividual):
            for term in _ours(g, kind):
                where.setdefault(term, []).append(name)
    assert {t: n for t, n in where.items() if len(n) != 1} == {}
    for name, g in files.items():
        for cls in _ours(g, OWL.Class):
            area = str(next(g.objects(cls, GW.area)))
            assert name == f"{area}.ttl", f"{cls} is in {name}, its area is {area}"
        assert not _ours(g, OWL.ObjectProperty) or name == "relations.ttl", f"a relation in {name}"
        assert not _ours(g, OWL.AnnotationProperty) or name == "core.ttl", f"an annotation property in {name}"
        individuals = _ours(g, OWL.NamedIndividual)
        if name.startswith("views/"):  # one role and its questions
            kinds = {t for i in individuals for t in g.objects(i, RDF.type)}
            assert kinds <= {OWL.NamedIndividual, GW.Role, GW.Concern, GW.CompetencyQuestion}, name
        else:
            assert not individuals or name == "abox.ttl", f"an individual in {name}"


def test_every_term_it_uses_is_declared(graph):
    # A typo (gw:SeviceAccount) would otherwise be a new, silent node.
    declared = set()
    for kind in (OWL.Class, OWL.ObjectProperty, OWL.AnnotationProperty, OWL.NamedIndividual):
        declared |= _ours(graph, kind)
    used = {t for triple in graph for t in triple if isinstance(t, URIRef) and str(t).startswith(NS)}
    assert sorted(used - declared) == []


def test_every_term_is_labelled_and_explained_in_both_languages(graph):
    for term in _ours(graph, OWL.Class) | _ours(graph, OWL.ObjectProperty) | _ours(graph, OWL.AnnotationProperty):
        assert _langs(graph, term, RDFS.label) >= LANGS, term
    for cls in _ours(graph, OWL.Class):
        assert _langs(graph, cls, RDFS.comment) >= LANGS, cls
        if (cls, GW.caution, None) in graph:
            assert _langs(graph, cls, GW.caution) >= LANGS, cls
    for ind in _ours(graph, OWL.NamedIndividual):
        assert list(graph.objects(ind, RDFS.label)), ind


def test_every_concept_has_its_area_and_its_code(graph):
    for cls in _ours(graph, OWL.Class):
        areas = {str(o) for o in graph.objects(cls, GW.area)}
        assert len(areas) == 1 and areas <= AREAS, cls
        assert list(graph.objects(cls, GW.code)), f"{cls} names no code"


def test_every_relation_is_an_edge_between_two_concepts(graph):
    # One domain and one range, both concepts here: that is what a viewer
    # draws as an edge, whichever files the two concepts are in.
    classes = _ours(graph, OWL.Class)
    for prop in _ours(graph, OWL.ObjectProperty):
        domains, ranges = list(graph.objects(prop, RDFS.domain)), list(graph.objects(prop, RDFS.range))
        assert len(domains) == 1 and domains[0] in classes, prop
        assert len(ranges) == 1 and ranges[0] in classes, prop


def test_an_individual_is_of_a_concept_and_its_links_fit_their_ends(graph):
    classes = _ours(graph, OWL.Class)
    for ind in _ours(graph, OWL.NamedIndividual):
        types = {t for t in graph.objects(ind, RDF.type) if t != OWL.NamedIndividual}
        assert len(types) == 1 and types <= classes, ind
    for prop in _ours(graph, OWL.ObjectProperty):
        domain, rng = next(graph.objects(prop, RDFS.domain)), next(graph.objects(prop, RDFS.range))
        for s, o in graph.subject_objects(prop):
            assert domain in _kinds(graph, s) and rng in _kinds(graph, o), (s, prop, o)


def _kinds(graph, individual) -> set[URIRef]:
    """An individual's classes and all their superclasses (no reasoner here)."""
    out = set()
    for t in graph.objects(individual, RDF.type):
        out |= set(graph.transitive_objects(t, RDFS.subClassOf))
    return out


def _supers(graph, cls) -> set:
    return {c for c in graph.transitive_objects(cls, RDFS.subClassOf) if not isinstance(c, BNode)}


def test_a_restriction_fits_its_relation(graph):
    # A restriction says what a relation does for one class (a usage row is
    # billed to exactly one account): it must be on a class of the relation's
    # domain and name a class of its range, or it says something the edge
    # does not allow.
    restrictions = list(graph.subjects(RDF.type, OWL.Restriction))
    assert len(restrictions) >= 15
    for r in restrictions:
        prop = next(graph.objects(r, OWL.onProperty))
        domain, rng = next(graph.objects(prop, RDFS.domain)), next(graph.objects(prop, RDFS.range))
        owners = list(graph.subjects(RDFS.subClassOf, r))
        assert len(owners) == 1, r
        assert domain in _supers(graph, owners[0]), (owners[0], prop)
        fillers = [o for p in (OWL.someValuesFrom, OWL.allValuesFrom, OWL.onClass) for o in graph.objects(r, p)]
        assert len(fillers) == 1 and rng in _supers(graph, fillers[0]), (owners[0], prop, fillers)


def test_an_account_is_a_personal_account_or_a_service_account(graph):
    union = next(graph.objects(GW.Account, OWL.disjointUnionOf))
    assert set(rdflib.collection.Collection(graph, union)) == {GW.PersonalAccount, GW.ServiceAccount}
    # The account of a human is an account, not the human.
    assert not {str(c) for c in _supers(graph, GW.PersonalAccount)} & {
        "http://www.w3.org/ns/prov#Person", "https://schema.org/Person", "http://xmlns.com/foaf/0.1/Person"}


def test_cloud_access_reads_the_layers_pick_reads():
    from app.services import client_settings

    g = rdflib.Graph().parse(DIR / "abox.ttl", format="turtle")
    for name, azure, aws in client_settings.ACCOUNTS:
        layers = {str(next(g.objects(t, RDFS.label))) for t in g.objects(GW["access." + name], GW.readsLayer)}
        assert layers == {t for t in client_settings.TIERS if client_settings.pick({t: t}, azure, aws)}, name
    assert {str(next(g.objects(t, RDFS.label))) for t in g.objects(GW["access.local"], GW.readsLayer)} == {"everyone"}


def test_not_to_confuse_with_points_at_a_concept(graph):
    classes = _ours(graph, OWL.Class)
    pairs = list(graph.subject_objects(GW.notToConfuseWith))
    assert pairs
    for a, b in pairs:
        assert a in classes and b in classes and a != b


# ── what it names exists ──

def test_every_path_exists(graph):
    for subject, path in _values(graph, "code") + _values(graph, "test"):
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
    assert sorted(set(_tables()) - named) == [], "a table no concept in docs/ontology stores"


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
        ROOT / "config.toml.example", ROOT / "guardrails.toml.example", ROOT / ".env.example",
        ROOT / "deploy" / "docker-compose.yml",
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
    # The slugs the rule files already link to.
    assert _slug("Account endpoints (`/v1/me`, `/v1/status`)") == "account-endpoints-v1me-v1status"
    assert _slug("Unified `/v1/*` dispatch") == "unified-v1-dispatch"


# ── why: gw:rationale, gw:history ──

def test_a_reason_is_in_both_languages_and_says_where_it_was_said(graph):
    # A reason comes from the history: the pull request or commit that said it is named,
    # so a reader can open it. A source without a reason, or a reason without one, is a slip.
    with_reason = {s for s in graph.subjects(GW.rationale, None)}
    with_history = {s for s in graph.subjects(GW.history, None)}
    assert len(with_reason) >= 40, "the reasons taken from the history are gone"
    assert with_reason == with_history, sorted(with_reason ^ with_history)
    for s in with_reason:
        assert (s, RDF.type, OWL.Class) in graph, f"{s}: a reason is a concept's"
        assert _langs(graph, s, GW.rationale) == LANGS, s
        for lang in LANGS:
            assert len([o for o in graph.objects(s, GW.rationale) if o.language == lang]) == 1, (s, lang)
    for s, source in _values(graph, "history"):
        assert re.fullmatch(r"#[1-9]\d*|[0-9a-f]{7}", source), f"{s}: {source} is not #<pull request> or a commit"


def test_a_reason_is_not_the_what_or_the_caution_again(graph):
    for s in graph.subjects(GW.rationale, None):
        said = {str(o) for p in (RDFS.comment, GW.caution) for o in graph.objects(s, p)}
        for reason in graph.objects(s, GW.rationale):
            assert str(reason) not in said, s


def test_about_prints_the_reason_with_its_sources(graph):
    script = _script()
    text = script.render_about(graph, [script.about(graph, "app/services/overflow.py")])
    assert "WHY:" in text and "#169" in text
    assert "WHY:" in script.render_about(graph, [script.about(graph, "app/services/overflow.py")], lang="zh")


# ── asked from the code: scripts/ontology.py about ──

# Modules no concept names, each with why: what they hold is a rule, not a thing people talk
# about. `about` still answers for them with the rules and their test file.
PLUMBING = {
    "app/core/logger.py": "where the log files go; what a line may hold is AGENTS.md's Security and logs",
    "app/core/util.py": "small helpers with several users, each explained where it is used",
    "app/services/redact.py": "what a log line and an error shown to a client may hold: rules, no concept of its own",
}


def _app_files() -> list[str]:
    modules = [p for p in (ROOT / "app").rglob("*.py") if p.name != "__init__.py" and "__pycache__" not in p.parts]
    templates = list((ROOT / "app" / "templates").glob("*.html"))
    return sorted(p.relative_to(ROOT).as_posix() for p in modules + templates)


def test_every_module_and_template_leads_to_a_concept(graph):
    # A new module or template is named by the gw:code of the concept it implements, in the
    # change that adds it: otherwise `scripts/ontology.py about <file>` answers nothing for it.
    script = _script()
    files = _app_files()
    assert len(files) > 100
    lost = [f for f in files if f not in PLUMBING and not script.about(graph, f)["hits"]]
    assert lost == [], "no concept in docs/ontology names these (gw:code)"
    for path in PLUMBING:  # an exemption that is no longer one is taken out
        assert path in files and not script.about(graph, path)["hits"], path


def test_a_file_leads_to_its_concepts_what_to_watch_and_the_tests_to_run(graph):
    script = _script()
    found = script.about(graph, "app/services/overflow.py")
    assert found["kind"] == "path" and {GW.PeakOverflow, GW.OverflowBudget} <= set(found["hits"])
    assert GW.ScheduledJob in found["hits"]  # through the job the code fixes there
    assert "tests/test_overflow.py" in script.tests_for(graph, [found])
    text = script.render_about(graph, [found])
    assert "Peak overflow · 尖峰溢出" in text and "CAUTION: A stay is a lease" in text
    assert "uv run pytest" in text and "tests/test_overflow.py" in text
    assert "stored:" not in text and "stored:" in script.render_about(graph, [found], full=True)
    assert "租約" in script.render_about(graph, [found], lang="zh")
    # A router is found through the routes it serves as well.
    served = script.about(graph, "app/routers/account_api.py")
    assert GW.AccountEndpoints in served["hits"] and GW.ServiceAccount in served["hits"]
    assert any("GET /v1/me" in fact for fact in served["facts"])
    # A test file, a directory, and a file a question is answered by.
    assert GW.PeakOverflow in script.about(graph, "tests/test_overflow.py")["hits"]
    assert GW.Dashboard in script.about(graph, "app/routers/dashboard")["hits"]
    assert GW["q.developer.jobs"] in script.about(graph, "app/services/scheduler.py")["hits"]


def test_a_path_is_found_however_it_is_written(graph):
    script = _script()
    expected = set(script.about(graph, "app/core/deps.py")["hits"])
    assert GW.ApiKey in expected
    for spelling in ("./app/core/deps.py", str(ROOT / "app" / "core" / "deps.py")):
        assert set(script.about(graph, spelling)["hits"]) == expected, spelling
    assert set(script.about(graph, "app/routers/admin/")["hits"]) == set(script.about(graph, "app/routers/admin")["hits"])


def test_a_table_a_route_a_setting_and_a_name_are_found_too(graph):
    script = _script()

    def hits(what):
        return set(script.about(graph, what)["hits"])

    assert {GW.Department, GW.inDepartment, GW.Account} <= hits("users.org_code")
    assert GW.ServiceAccount not in hits("users.org_code") and GW.ServiceAccount in hits("users")
    for route in ("GET /v1/usage", "/v1/usage", "get /v1/usage"):
        found = script.about(graph, route)
        assert found["kind"] == "route" and GW.AccountEndpoints in found["hits"], route
        assert found["facts"] == ["GET /v1/usage is handled by app/routers/account_api.py"]
    assert GW.AccountEndpoints not in hits("POST /v1/usage")
    for setting in ("[app].overflow_mode", "overflow_mode", "KEYCLOAK_ISSUER_URL"):
        assert script.about(graph, setting)["kind"] == "setting", setting
    assert GW.PeakOverflow in hits("overflow_mode") and GW.SsoSignIn in hits("keycloak_issuer_url")
    # A name: the label in either language, the class's own name, a name it had before, an individual.
    for name in ("Service account", "service account", "服務帳號", "ServiceAccount", "app account"):
        assert hits(name) == {GW.ServiceAccount}, name
    assert GW.ClientCheck in hits("CC001")
    assert "edges:" in script.render_about(graph, [script.about(graph, "Service account")], full=True)


def test_what_is_not_there_is_said_not_guessed(graph):
    script = _script()
    for what, said in (("app/services/no_such_module.py", "no such file or directory"), ("/no/such/route", "no such route")):
        found = script.about(graph, what)
        assert not found["hits"] and any(said in fact for fact in found["facts"]), what
    assert not script.about(graph, "no-such-thing-at-all")["hits"]
    assert "nothing in docs/ontology" in script.render_about(graph, [script.about(graph, "no-such-thing-at-all")])


def test_the_rules_that_name_it_are_found():
    script = _script()
    rules = script.rule_sections()
    sections = {section for section, _ in rules}
    # The parser reads the rule files' layout (## Rules, a bold line per section, a bullet per rule):
    # AGENTS.md's for every file, an area's in .claude/rules/.
    assert len(rules) > 200 and {"Streams", "Peak overflow", "Audit log", "Lint and config"} <= sections
    assert {s for s, _ in script.rules_naming("path", "app/services/overflow.py")} == {"Peak overflow"}
    assert script.section_files()["Peak overflow"] == ".claude/rules/peak-overflow.md"
    assert script.section_files()["Streams"] == "AGENTS.md"
    # And the area files written for a path: what Claude Code loads with it.
    assert script.area_files_for("app/services/overflow.py") == [".claude/rules/peak-overflow.md"]
    assert ".claude/rules/dashboard.md" in script.area_files_for("app/routers/dashboard")
    # A module in a package under the routers is named with its package: the users table is not it.
    named = script.rules_naming("path", "app/routers/admin/users.py")
    assert named and all("admin.users" in rule for _, rule in named)
    assert any("users.org_code" in rule for _, rule in script.rules_naming("table", "users.org_code"))
    assert any("_admin_user_table.html" in rule
               for _, rule in script.rules_naming("path", "app/templates/_admin_user_table.html"))
    assert script.rules_naming("route", "/v1/usage") and script.rules_naming("setting", "UNUSED_KEY_MODE")
    # A module with no concept of its own still has its rules and its test file.
    found = script.about(script.merge(), "app/services/redact.py")
    assert {s for s, _ in found["rules"]} == {"Security and logs"}
    assert "tests/test_redact.py" in script.tests_for(script.merge(), [found])


def test_the_command_prints_it(monkeypatch, capsys):
    script = _script()
    monkeypatch.setattr("sys.argv", ["ontology.py", "about", "app/services/overflow.py", "users.org_code", "--rules"])
    assert script.main() == 0
    out = capsys.readouterr().out
    assert "== app/services/overflow.py ==" in out and "== users.org_code ==" in out
    assert "app/services/overflow.py: names it" in out and "overflow.target_for" in out
    monkeypatch.setattr("sys.argv", ["ontology.py", "about"])
    assert script.main() == 1 and "nothing to look up" in capsys.readouterr().err


# ── searched in words: scripts/ontology.py search ──

# What people type, and the concept that must come up in the first three. A search that stops
# finding one is a regression of the ranking, or a concept that lost the words it is known by:
# give it them back as a skos:altLabel, never as a synonym list in the script.
SEARCHES = {
    "unused key": "UnusedKeyReplacement",
    "why is the key replaced": "UnusedKeyReplacement",
    "金鑰 替換": "UnusedKeyReplacement",
    "service account": "ServiceAccount",
    "服務帳號": "ServiceAccount",
    "lease": "ConcurrencyLimit",
    "併發限制": "ConcurrencyLimit",
    "overflow budget": "OverflowBudget",
    "誰離職了": "OffboardingMark",
    "on behalf lookup keycloak": "OnBehalfLookup",
    "status lights": "StatusCheck",
    "weekly report mail": "WeeklyReport",
}


def test_what_people_type_finds_the_concept(graph):
    script = _script()
    for query, expected in SEARCHES.items():
        top = [str(s).removeprefix(NS) for _, s, _ in script.search(graph, query)[:3]]
        assert expected in top, f"{query!r}: {top}"


def _bm25f():
    spec = importlib.util.spec_from_file_location("bm25f", ROOT / "scripts" / "bm25f.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_words_are_cut_and_stemmed_alike_in_a_text_and_a_query():
    bm25f = _bm25f()
    # snake_case, camelCase, dots and slashes cut words; inflections meet at one stem.
    assert {"unus", "key"} <= set(bm25f.terms("unused_keys.py"))
    assert set(bm25f.terms("ConcurrencyLease")) == set(bm25f.terms("concurrency leases"))
    assert bm25f.stem("replaced") == bm25f.stem("replaces") == bm25f.stem("replace")
    assert bm25f.stem("policies") == bm25f.stem("policy") and bm25f.stem("process") == bm25f.stem("processes")
    # Stop words are not terms; Chinese is pairs in a query, pairs and characters in a text.
    assert bm25f.terms("why is the", query=True) == [] and bm25f.terms("為什麼", query=True) == []
    assert bm25f.terms("汰換", query=True) == ["汰換"] and {"汰", "換", "汰換"} <= set(bm25f.terms("汰換"))


def test_a_pair_no_text_holds_falls_back_to_its_characters(graph):
    index = _script().search_index(graph)["index"]
    # No text says 鑰匙 or 替換; 鑰 (金鑰) and 換 (汰換) are said, and count at a third.
    assert index.df("鑰匙") == 0 and index.df("替換") == 0
    assert index.query_terms("鑰匙") == [(("鑰",), 1 / 3)]
    assert (("換",), 1 / 3) in index.query_terms("替換")
    # An English word nobody wrote whole is the start of the words that begin with it.
    (stands_for, weight), = index.query_terms("overfl")
    assert weight == 0.5 and "overflow" in stands_for


def test_the_order_is_the_same_every_run_and_nothing_is_not_guessed(graph):
    script = _script()
    first = [s for _, s, _ in script.search(graph, "key")]
    assert first and first == [s for _, s, _ in script.search(graph, "key")]
    assert script.search(graph, "zzqx") == [] and script.search(graph, "the why") == []
    kinds = script.search_index(graph)["kind"]
    assert {kinds[s] for _, s, _ in script.search(graph, "key", ("concept", "relation"))} <= {"concept", "relation"}


def test_a_field_without_a_weight_is_refused():
    index = _bm25f().Index({"title": 2.0})
    with pytest.raises(ValueError):
        index.add("a", {"titel": "typo"})


def test_what_the_code_fixes_is_found_under_its_concept(graph):
    script = _script()
    # CC001 is an individual of the client checks: its concept comes up, not the individual.
    top = [str(s).removeprefix(NS) for _, s, f in script.search(graph, "CC001")[:3]]
    assert top and all("#" not in t for t in top)
    found = {str(s).removeprefix(NS): f for _, s, f in script.search(graph, "CC001")}
    assert any("members" in f for f in found.values())


def test_about_names_the_closest_when_nothing_is_called_that(graph):
    script = _script()
    text = script.render_about(graph, [script.about(graph, "unused keys")])
    assert "nothing in docs/ontology is called that" in text
    assert "closest by search: Unused-key replacement" in text


def test_the_search_command_prints_it(monkeypatch, capsys):
    script = _script()
    monkeypatch.setattr("sys.argv", ["ontology.py", "search", "why", "is", "the", "key", "replaced"])
    assert script.main() == 0
    out = capsys.readouterr().out
    assert out.startswith("== search: why is the key replaced ==") and "Unused-key replacement" in out
    assert "More of one: uv run python scripts/ontology.py about" in out
    monkeypatch.setattr("sys.argv", ["ontology.py", "search", "金鑰", "替換", "--lang", "zh", "--limit", "2"])
    assert script.main() == 0
    out = capsys.readouterr().out
    assert "閒置 key 汰換" in out and "(--limit)" in out
    monkeypatch.setattr("sys.argv", ["ontology.py", "search", "zzqx"])
    assert script.main() == 0 and "nothing in docs/ontology says that" in capsys.readouterr().out
    monkeypatch.setattr("sys.argv", ["ontology.py", "search", "the", "why"])
    assert script.main() == 1 and "nothing to search for" in capsys.readouterr().err


# ── the generated part ──

def test_abox_is_what_the_code_says_now():
    # A new check, job, route or table changes it: run
    # uv run python scripts/ontology.py abox, and commit docs/ontology/abox.ttl.
    assert (DIR / "abox.ttl").read_text(encoding="utf-8") == _script().build_abox()


def test_the_readme_lists_every_competency_question():
    # A question added, changed or removed in a view changes the table: run
    # uv run python scripts/ontology.py questions, and commit README.md.
    script = _script()
    text = (DIR / "README.md").read_text(encoding="utf-8")
    table = script.questions_table()
    assert script.readme_with_questions(text, table) == text
    ids = {str(q).removeprefix(NS) for q, *_ in script.competency_questions(script.merge())}
    assert ids and all(f"`{i}`" in table for i in ids)


def test_abox_has_what_the_code_fixes_and_no_account(graph):
    from app.services.client_checks import CHECKS

    labels = {str(o) for ind in _ours(graph, OWL.NamedIndividual) for o in graph.objects(ind, RDFS.label)}
    assert {"vllm", "azure", "bedrock", "everyone", "both", "local", "cloud", "v1"} <= labels
    assert {c.id for c in CHECKS} <= {label.split()[0] for label in labels}
    assert {"anomaly_scan", "cost_spike", "users", "GET /v1/me", "app/services/overflow.py"} <= labels
    # Nothing from a database: the only things typed as an account are none.
    for cls in (GW.Account, GW.PersonalAccount, GW.ServiceAccount, GW.ApiKey, GW.Department, GW.Actor):
        assert list(graph.subjects(RDF.type, cls)) == [], cls


def test_a_concept_is_linked_to_its_modules_tables_and_routes(graph):
    assert (GW.ServiceAccount, GW.implementedIn, GW["mod.app.services.stats"]) in graph
    assert (GW.ServiceAccount, GW.inTable, GW["table.users"]) in graph
    assert (GW.AccountEndpoints, GW.atRoute, URIRef(NS + "route/GET/v1/me")) in graph
    route = URIRef(NS + "route/GET/v1/me")
    assert (route, GW.onSurface, GW.AccountEndpoints) in graph
    assert (route, GW.handledBy, GW["mod.app.routers.account_api"]) in graph


def test_every_route_has_a_surface(graph):
    surfaces = {c for c in _ours(graph, OWL.Class) if (c, RDFS.subClassOf, GW.Surface) in graph}
    routes = list(graph.subjects(RDF.type, GW.Route))
    assert len(routes) == len({r for r in _registered_routes() if not r.startswith("HEAD ")})
    for route in routes:
        assert set(graph.objects(route, GW.onSurface)) <= surfaces and list(graph.objects(route, GW.onSurface)), route


def test_merge_is_one_file_with_everything(graph):
    merged = _script().merge()
    onto = list(merged.subjects(RDF.type, OWL.Ontology))
    assert onto == [URIRef(BASE + "gateway.ttl")]
    assert list(merged.objects(None, OWL.imports)) == []
    headers = {URIRef(BASE + p.relative_to(DIR).as_posix()) for p in DIR.rglob("*.ttl")} - {URIRef(BASE + "gateway.ttl")}
    kept = rdflib.Graph()
    for t in graph:
        if t[0] not in headers and t[1] != OWL.imports:
            kept.add(t)
    # Only the per-file headers and the imports are gone (blank nodes differ
    # between two parses, so compared as graphs).
    assert isomorphic(merged, kept)


# ── the views: who asks what ──

def _questions(graph, role: str) -> set[URIRef]:
    return set(graph.subjects(GW.askedBy, GW["role." + role]))


def test_each_role_has_its_own_file_and_its_questions(files, graph):
    assert {str(r).removeprefix(NS + "role.") for r in graph.subjects(RDF.type, GW.Role)} == ROLES
    for role in ROLES:
        g = files[f"views/{role}.ttl"]
        assert set(g.subjects(RDF.type, GW.Role)) == {GW["role." + role]}
        assert len(_questions(graph, role)) >= 5, role
        asked = set(g.subjects(RDF.type, GW.Concern)) | set(g.subjects(RDF.type, GW.CompetencyQuestion))
        assert _questions(graph, role) == asked, role
        assert set(g.subjects(RDF.type, GW.CompetencyQuestion)), f"{role} has no competency question"
        assert _langs(graph, GW["role." + role], RDFS.comment) >= LANGS


def _all_questions(graph) -> set[URIRef]:
    return set(graph.subjects(RDF.type, GW.Concern)) | set(graph.subjects(RDF.type, GW.CompetencyQuestion))


def test_every_question_says_what_it_is_about_and_where_it_is_answered(graph):
    classes = _ours(graph, OWL.Class)
    for q in _all_questions(graph):
        assert _langs(graph, q, RDFS.label) >= LANGS, q
        assert len(list(graph.objects(q, GW.askedBy))) == 1, q
        involved = set(graph.objects(q, GW.involves))
        assert involved and involved <= classes, q
        if (q, RDF.type, GW.Concern) in graph:  # answered by the running gateway: say where
            assert list(graph.objects(q, GW.answeredAt)) or list(graph.objects(q, GW.answeredBy)), f"{q} is answered nowhere"
        else:  # answered by the ontology: its query and what it must answer
            assert len(list(graph.objects(q, GW.sparql))) == 1 and list(graph.objects(q, GW.expects)), q
        if (q, GW.caution, None) in graph:
            assert _langs(graph, q, GW.caution) >= LANGS, q


def test_every_answer_is_there(graph):
    routes = _registered_routes()
    for q, route in _values(graph, "answeredAt"):
        assert route in routes, f"{q}: {route} is not registered"
    for q, path in _values(graph, "answeredBy"):
        assert (ROOT / path).exists(), f"{q}: {path}"


def test_every_concept_is_of_interest_to_some_role(graph):
    # A concept no role asks about has no reason to be here. A class counts
    # when a question involves it or one of its subclasses.
    involved = set(graph.objects(None, GW.involves))
    for cls in _ours(graph, OWL.Class) - {GW.Role, GW.Question, GW.Concern, GW.CompetencyQuestion}:
        family = {cls} | set(graph.transitive_subjects(RDFS.subClassOf, cls))
        assert family & involved, f"no role asks about {cls}"


def test_a_view_is_the_roles_concepts_and_the_edges_between_them(graph):
    script = _script()
    for role in ROLES:
        view = script.merge(role)
        involved = {c for q in _questions(graph, role) for c in graph.objects(q, GW.involves)}
        assert involved <= _ours(view, OWL.Class), role
        assert (GW["role." + role], RDF.type, GW.Role) in view
        assert not _ours(view, OWL.NamedIndividual) - {GW["role." + role]} - _questions(graph, role)
        for prop in _ours(view, OWL.ObjectProperty):  # an edge only between two concepts drawn
            for end in (*view.objects(prop, RDFS.domain), *view.objects(prop, RDFS.range)):
                assert end in _ours(view, OWL.Class), (role, prop, end)
    finance = script.merge("finance")
    assert GW.Package not in _ours(finance, OWL.Class) and GW.UsageRow in _ours(finance, OWL.Class)
    assert GW.Package in _ours(script.merge("developer"), OWL.Class)


def test_an_endpoint_is_its_routes_under_every_prefix(graph):
    chat = URIRef(NS + "endpoint/POST/chat/completions")
    routes = {str(r) for r in graph.subjects(GW.partOfEndpoint, chat)}
    for path in ("/v1/chat/completions", "/chat/completions", "/azure/v1/chat/completions", "/aws/v1/chat/completions"):
        assert NS + "route/POST" + path in routes
    # The rule (.claude/rules/routing-and-config.md): leases on chat completions, responses and messages only.
    limited = {str(o) for o in graph.objects(None, GW.concurrencyLimited)}
    assert limited == {"true", "false"}
    taking = {str(next(graph.objects(e, RDFS.label))) for e in graph.subjects(GW.concurrencyLimited, Literal(True))}
    assert {str(o.datatype) for o in graph.objects(None, GW.concurrencyLimited)} == {"http://www.w3.org/2001/XMLSchema#boolean"}
    # Served without a prefix is the empty string, not a made-up word.
    assert Literal("") in set(graph.objects(URIRef(NS + "endpoint/POST/chat/completions"), GW.availableUnder))
    assert taking == {"POST chat/completions", "POST responses", "POST messages"}


def test_every_competency_question_is_answered_by_the_ontology():
    # Each runs over the merged ontology and must still give every answer it
    # expects: a rename, a removed route or a lost link fails here.
    script = _script()
    merged = script.merge()
    questions = script.competency_questions(merged)
    assert len(questions) >= len(ROLES)
    for q, role, _, query, expected in questions:
        got = script.answer(merged, query)
        assert got, f"{q} answers nothing"
        assert set(expected) <= set(got), f"{q}: expected {sorted(set(expected) - set(got))}, got {got}"
        if script.is_exact(merged, q):  # gw:exact: nothing more either
            assert set(got) == set(expected), f"{q} must answer exactly its gw:expects; also got {sorted(set(got) - set(expected))}"


def test_the_questions_about_access_and_what_a_client_sends_are_exact():
    # A new route open without signing in, a surface taking another
    # credential, or a value a client must send is a failing test, not an
    # extra answer nobody reads.
    script = _script()
    merged = script.merge()
    exact = {str(q).removeprefix(NS) for q, *_ in script.competency_questions(merged) if script.is_exact(merged, q)}
    for role in ("security", "integrator"):
        mine = {str(q).removeprefix(NS) for q, r, *_ in script.competency_questions(merged) if r == role}
        assert mine <= exact, sorted(mine - exact)


def test_alignments_point_our_concepts_at_standard_vocabularies(files, graph):
    g = files["alignments.ttl"]
    classes = _ours(graph, OWL.Class)
    pairs = [(s, o) for p in (RDFS.subClassOf, SKOS.closeMatch) for s, o in g.subject_objects(p)]
    assert len(pairs) >= 10
    for ours, theirs in pairs:
        assert ours in classes, ours
        assert any(str(theirs).startswith(v) for v in ALIGNED), theirs
        assert (theirs, RDF.type, OWL.Class) in g, f"{theirs} is not declared for viewers"
    # The area files stay free of other vocabularies: alignments live here only.
    for name, other in files.items():
        if name != "alignments.ttl":
            for t in other:
                for term in t:
                    assert not any(str(term).startswith(v) for v in ALIGNED), (name, term)
