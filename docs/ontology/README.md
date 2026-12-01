# The gateway's ontology

What each thing in the gateway *is* (a service account, a tier, a stand-in, a notice …), how the things relate, where each lives in the code, and **who cares about it and why**: as OWL in Turtle, to open in a viewer. Nothing in the gateway reads these files.

## Two layers

1. **Concepts**, each declared once, in the file of its area: what it is, its other and retired names, where it lives (tables, modules, routes, settings), its test and doc section, what is easy to get wrong, what it is confused with.
2. **Views**, one file per role in `views/`: the questions that role asks about the gateway and the concepts each involves. A role is interested in the concepts its questions involve. A question is one of two kinds:
   - a **concern** (`gw:Concern`, as ISO/IEC/IEEE 42010 calls it): its answer is data of the running gateway (what was spent, who changed what), so the view says where it is answered, a route or a file;
   - a **competency question** (`gw:CompetencyQuestion`, as ontology engineering calls it): the ontology answers it itself, with a SPARQL query (`gw:sparql`) and answers it must give (`gw:expects`). The tests run every one, so they are the ontology's own unit tests; `uv run python scripts/ontology.py ask [--role finance]` prints the answers.

The same concept is asked about by several roles (a daily limit: the user wants to know what is left, finance what the caps add up to, the admin how to set it, the auditor who changed it), so a view never redefines a concept: it asks about it.

| Role | Asks about |
|---|---|
| `views/user.ttl` · User 使用者 | which models, what is left, why a request was refused, the key, what to fix |
| `views/integrator.ttl` · Client integrator 前端與工具整合者 | building a GUI or TUI: which routes, how to sign in from a browser or a terminal, what an answer promises, which version, applying settings and fixes, reporting installs, errors |
| `views/admin.ttl` · Admin 管理員 | accounts and access, models, congestion, client rules, announcements, reports |
| `views/operations.ttl` · Operations 維運 | is it up, is it congested, are its jobs and database healthy, backups, moving it |
| `views/governance.ttl` · AI governance AI 治理 | which models for whom, when prompts leave the premises, what is screened and recorded |
| `views/auditor.ttl` · Auditor 稽核 | who changed what, keys shown, exports, mail, whether the usage record holds |
| `views/finance.ttl` · Finance 財務 | where the money goes, the caps, overflow spend, who a service account spends for |
| `views/security.ttl` · Security 資安 | credentials and what they open, the allowlist, leavers, anomalies, the guardrail |
| `views/developer.ttl` · Developer 開發維護者 | where a concept is implemented, how a request flows, versions, jobs |

## Opening it

| Viewer | How |
|---|---|
| **Protégé** | *File → Open* `gateway.ttl`. `catalog-v001.xml` beside it lets Protégé find the files it imports. *OntoGraf* draws the graph; select a class for its annotations, an individual (a question, a route, a check) under *Individuals*. |
| **WebVOWL** | It takes one file and does not follow imports, so merge first: `uv run python scripts/ontology.py merge -o gateway-all.ttl`. **One role's picture:** `--view finance` (or `user`, `integrator`, `admin`, `operations`, `governance`, `auditor`, `security`, `developer`) keeps only the concepts that role asks about, their superclasses and the edges between them. `--format xml` for RDF/XML. Don't commit the output. |
| **GraphDB**, any RDF store | Load every `.ttl` here (`views/` included), or a merged file. |

## The files

| File | What it holds |
|---|---|
| `gateway.ttl` | Imports every other file: what you open |
| `core.ttl` | The annotation properties (`gw:storedIn`, `gw:code`, `gw:route`, `gw:setting`, `gw:test`, `gw:doc`, `gw:caution`, `gw:notToConfuseWith`, `gw:involves`, `gw:answeredAt`, `gw:sparql`, ...) and the classes of the views: `Role`, `Question`, `Concern`, `CompetencyQuestion` |
| `identity.ttl`, `applications.ttl`, `models-and-routing.ttl`, `limits.ttl`, `usage.ttl`, `client-governance.ttl`, `security-and-ops.ttl`, `surfaces.ttl`, `code.ttl` | The concepts (`owl:Class`) of one area each: the nodes. `code.ttl` (packages, modules, tables) is the developer's |
| `relations.ttl` | Every relation (`owl:ObjectProperty`) between two concepts, whichever files they are in: the edges |
| `alignments.ttl` | Where a concept matches a standard vocabulary: schema.org, W3C PROV-O, FOAF, W3C ORG, OWL-Time, Hydra (`rdfs:subClassOf` when every instance of ours is one of theirs, `skos:closeMatch` when it is only close). Only here: the area files stay free of other vocabularies |
| `views/*.ttl` | One role and its questions each |
| `abox.ttl` | **Generated.** The individuals the code fixes, and each concept's links to its modules, tables and routes |

**Edges across files.** A concept is one IRI wherever it is mentioned: `relations.ttl` points at `gw:Backend` in `models-and-routing.ttl` the way a link points at a page, and a question in `views/finance.ttl` involves `gw:UsageRow` in `usage.ttl` the same way. Which file declares a thing only decides where it is edited; once `gateway.ttl` is loaded it is one graph.

**Edges and rules.** A relation in `relations.ttl` has one domain and one range: that is the edge a viewer draws, and in OWL it says only what kind of thing may stand at each end. What a relation *does* for one class is a restriction on that class, in its area file, so a reasoner and a SPARQL query can read it too:

| Restriction | Says | Example |
|---|---|---|
| `owl:someValuesFrom` | at least one | the account endpoints accept an API key (and an SSO sign-in) |
| `owl:allValuesFrom` | only these | the model API accepts only an API key; peak overflow moves only personal accounts |
| `owl:qualifiedCardinality` / `owl:maxQualifiedCardinality` with `owl:onClass` | exactly / at most so many | a usage row is billed to exactly one account and sent via at most one service account |

A restriction sits on a class of its relation's domain and names a class of its range (the test checks it). `gw:Account` is `owl:disjointUnionOf` a personal account and a service account: every account is exactly one of the two.

**Names that are easy to mix up.** `gw:PersonalAccount` is the account of a human, not the human (the code says *person*; the old name is its `skos:altLabel`); it is a `foaf:OnlineAccount` and never a `prov:Person`. `gw:CloudAccess` is what an account may pick (local, azure, aws, both: `client_settings.ACCOUNTS`); `gw:Tier` is a layer of a value written per tier (everyone, azure, aws, both: `client_settings.TIERS`); `gw:readsLayer` says which layers each access reads. `gw:DailyUsageRow` is a row of `usage_daily`; `gw:DailyRollup` is the loop that writes them.

**IRIs.** Every term is `https://github.com/bwinken/llm-gateway/tree/HEAD/docs/ontology#<name>`: `HEAD` is the repository's default branch, so an IRI does not change when the branch is renamed and still opens this folder in a browser.

## What `abox.ttl` holds

Only what the code itself fixes, generated by `uv run python scripts/ontology.py abox`:

- the backends (`stats.SPEND_BACKENDS`: `vllm` is what the pages call local), tiers (`client_settings.TIERS`), the kinds of cloud access with the tiers each reads (`client_settings.ACCOUNTS`, `client_settings.pick`), concurrency pools, model types (`model_order.TYPE_ORDER`), client event types, component kinds and OS families (`client_events`), the applications the gateway knows by name (`observability`; any other is recorded under its own User-Agent product);
- the client checks with their stage (`client_checks.CHECKS`), the scheduled jobs (every `Job` in `app/services`), the anomaly rules (the `detect_*` functions), the API versions (`api_versions.VERSIONS`);
- every route, with the module that serves it and its surface; the model API's routes grouped into **endpoints** (one operation under every prefix: `POST chat/completions` is `/v1/chat/completions`, `/chat/completions`, `/azure/v1/...`, `/aws/v1/...`), each with the prefixes it is served under and whether it takes a concurrency lease; every table, package and module under `app/`;
- per concept, `gw:implementedIn` (from `gw:code`), `gw:inTable` (from `gw:storedIn`) and `gw:atRoute` (from `gw:route`).

**Never** an account, a key, a department or anything else from a database: those do not belong in the repository.

## Keeping it true

`tests/test_ontology.py` fails when:

- a file, table, column, route, setting, test or doc anchor named here no longer exists, or a table belongs to no concept;
- a concern's answer (`gw:answeredAt`, `gw:answeredBy`) no longer exists, a question names no concept, **a competency question no longer gives an answer it expects**, a role has no competency question, or **a concept is asked about by no role** (it has no reason to be here);
- an alignment points at a vocabulary other than the six, or another vocabulary appears in an area file;
- a restriction is on a class outside its relation's domain or names a class outside its range, `gw:Account` stops being the disjoint union of its two kinds, or the cloud access in `abox.ttl` reads other tiers than `client_settings.pick`;
- a term is used but not declared, declared in the wrong file (a class outside its area's file, a relation outside `relations.ttl`, an individual outside `abox.ttl` and `views/`), or lacks its English and Chinese label;
- `gateway.ttl` or `catalog-v001.xml` misses a file;
- `abox.ttl` is not what the code generates now (run `uv run python scripts/ontology.py abox` and commit it).

A new table, or a new concept people will talk about, gets its class in the same change, and a question in the view of each role that cares. A rename keeps the old name as `skos:altLabel`.
