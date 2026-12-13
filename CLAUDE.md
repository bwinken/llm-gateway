# CLAUDE.md

Guidance for Claude Code (claude.ai/code) in this repository. What every agent needs is in `AGENTS.md`, imported here:

@AGENTS.md

## Claude Code

- The files in `.claude/rules/` load by themselves when you read a file their `paths` name. Before you write a file you have not read in this session (a new module, a move, a template), run `uv run python scripts/ontology.py about <file>`: it names the area files written for that path, and you read those first.
- To find where something is, or what to know before changing a file, use the `find-in-repo` skill (`.claude/skills/find-in-repo/SKILL.md`): it runs `scripts/search.py` and `scripts/ontology.py about`, both read-only.
- This file holds only what is Claude Code's own. A rule goes in `AGENTS.md` when it holds for every file, else in the area's file under `.claude/rules/`; neither is copied here.
