---
name: find-in-repo
description: Find where something lives in this repository, and what to know before changing it. Ranks the concepts, doc passages, rules, code and tests by your own words (English or Chinese), each as path:line. Use when you need the code, rule, doc or test behind a behavior, setting, route, table or term and do not know the file yet, before grepping blind; and before changing a file you have not read, to get its concepts, cautions, area rules and tests.
argument-hint: "<words> | about <file|table|route|setting|name>"
allowed-tools: Bash(uv run python scripts/search.py *) Bash(uv run python scripts/ontology.py about *) Bash(uv run python scripts/ontology.py search *)
---

# Find it in this repository

Two read-only scripts answer "where is it" and "what must I know before changing it". They read the files only (no model, no network, no database) and give the same order every run.

If this skill was called with words (`$ARGUMENTS`), run the matching command below with them first.

## Where is it: `scripts/search.py`

```bash
uv run python scripts/search.py <words>                     # an overview: a few of each kind
uv run python scripts/search.py <words> --kind rule         # more of one kind: concept|doc|rule|code|test
uv run python scripts/search.py <words> --limit 10 --json   # for a longer list or a program
uv run python scripts/search.py 雲端預算 --lang zh            # Chinese: concepts in Chinese, and the English rules,
                                                            # code and tests through them, marked (via <concept>)
```

- Write what you are looking for as a person would say it ("who may use mcp", "why must stream teardown be shielded", "金鑰 替換"), not a regex. Names work too (`_release_stream`, `X-On-Behalf-Of`, `OVERFLOW_TICK_S`).
- Each result is `path:line` with the line that holds most of the words: read those lines (Read with an offset), not the whole file.
- `rule` results are the rules (`AGENTS.md`, `.claude/rules/*.md`): a rule's parenthesized test pins it, so run that test after changing what it is about.
- When it finds nothing useful, fall back to Grep for an exact name. If people would type the words you used, the text is what is missing: say so (a better docstring first line, a heading, a `skos:altLabel`), and add the search to `tests/test_search.py`'s `SEARCHES` when you fix it. Never add a synonym list to the script.

## Before changing a file: `scripts/ontology.py about`

```bash
uv run python scripts/ontology.py about <file>                     # e.g. app/services/overflow.py
uv run python scripts/ontology.py about users.org_code "GET /v1/usage" OVERFLOW_TICK_S "service account"
uv run python scripts/ontology.py about <file> --rules             # print the rules that name it in full
uv run python scripts/ontology.py about --changed                  # every file this branch changed
uv run python scripts/ontology.py search <words>                   # only the concepts, best first
```

It prints the concepts that live there (what each is, why it was built so, `CAUTION`: what is easy to get wrong), `rules written for it` (the area files of `.claude/rules/` for that path: read them before writing it), the rule sections that name it, and one `uv run pytest ...` line with the tests to run.

Use it on a file you are about to create or move as well: the area files load by themselves only when a matching file is read, and a new file has not been read yet.
