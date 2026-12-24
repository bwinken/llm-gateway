---
paths:
  - "app/services/tool_review*.py"
  - "app/routers/hooks_api.py"
  - "tests/test_tool_review.py"
---
# Auto mode review

Claude Code loads this file when it reads a file its `paths` name; any other agent reads it before changing one (the index is in `AGENTS.md`, which holds the rules for every file). The overview links the section of `docs/architecture.md` to read before changing how this works.

## Overview

- **[Auto mode review](../../docs/architecture.md#auto-mode-review-appservicestool_reviewpy)**: an on-prem model decides which shell commands and web fetches of Claude Code's auto mode run without asking the person. A `PreToolUse` hook on the user's machine posts each to `POST /v1/hooks/tool-review` (their API key), and is answered `allow`, `ask`, `deny` or nothing. Admin *Auto mode review* card (Security tab): mode (`off` default / `monitor` / `on`), the model (an on-prem alias), the instructions (built-in, or the site's own), *Try a command*; `[app].tool_review_*` in `config.toml`. The user adds the hook with a script (`GET /dashboard/auto-mode-review/hook.{bat,sh}`, offered in the *My API Key* window while the mode is `on`); the Windows installer the gateway serves adds it too while the mode is `on`. `tool_review_users` records whose hook has called: until then the dashboard's attention card asks people who use Claude Code to add it, and the admin card counts them.

## Rules

Each of these has broken production or a test before. The parenthesized test pins it.

**Auto mode review**
- It is the gateway's own review and never claims to be Claude Code's server-side check: no route writes `safeguard_results` or anything a client would take for that check (`test_it_never_claims_to_be_the_server_side_check`).
- Only a verdict read in full allows anything. No model, a server that is down, a timeout, a reply that is not exactly the object asked for, an action too long to be shown whole: `{}`, and Claude Code asks the person. Never guess a decision from a reply, never cut an action to fit, never let another model stand in for the one the admin chose (`TestNothingUnreadAllows`).
- Only `PreToolUse` in `permission_mode` `auto`. In every other mode the person chose what they are asked about, and an `allow` in plan mode would run what they asked not to run (`test_anything_but_an_action_of_auto_mode_decides_nothing`).
- `ASK_FIRST` is asked before the model and the model cannot overrule it: a command can carry text written to persuade the model. It reads the command's text, so it is a safety net and not a wall: say so wherever it is described. A new pattern gets a line in `test_these_are_the_persons_whatever_the_model_would_say`.
- Only what is dangerous is asked about (the owner's decision, 2026-12): a plain `git push`, deleting a build folder or reading a cluster's state is the model's, and the built-in instructions say to allow unless there is a harm to name. Don't widen a pattern to a whole program or verb, nor match a program's name where no command starts (`git commit -m "fix ssh"`) (`test_ordinary_work_is_the_models`, `test_the_built_in_instructions_allow_unless_it_is_dangerous`).
- `deny` leaves the person no way to let the action run, so the built-in instructions keep it for what nobody should approve: sending a secret is `deny`, only reading one is `ask` (the owner's decision, 2026-12) (`test_the_built_in_instructions_ask_about_reading_a_secret_and_deny_sending_one`).
- The tool's own `description` is never shown to the model: the agent whose action it is wrote it. The reply format is the gateway's, after the instructions whoever wrote them (`test_the_model_sees_the_action_and_not_the_agents_case_for_it`, `test_the_admins_instructions_replace_the_built_in_ones_and_never_the_format`).
- The hook is a command, not `type: "http"`: Claude Code leaves `ANTHROPIC_AUTH_TOKEN` empty in an http hook's headers, and a second copy of the key goes stale on the next regenerate. It reads the key and the address from the variables Claude Code has; neither is in the script (`test_neither_hook_holds_a_key_or_an_address`).
- A hook that fails exits with 1, never 2: 2 is Claude Code's "block this action", and `sh` exits with 2 on a syntax error, so `HOOK_SH` is plain POSIX (a bash-only `<( )` there blocked every command) (`test_a_failure_exits_with_1_and_says_nothing_on_stdout`).
- The scripts touch the review's own entry under `hooks.PreToolUse` and nothing else, and refuse a file they do not understand. They carry nothing an admin typed; they are not a settings patch, so don't move them into `client_patch`, and don't widen its patches to hooks. The PowerShell part is tested only where `pwsh` is installed (CI has it), and never on Windows PowerShell 5.1: change it with care (`TestTheScript`, `TestThePowerShellPart`).
- The installer gets the hook when it is downloaded, only in mode `on` (`off` answers the hook with a 404 at every command), by `into_installer` in place of its own marker line: never write the hook into `setup/install-claude-code-example.bat`, where it would go in whatever the mode and stay as it was then. The step is the stand-alone `.bat`'s (`_BAT_STEP`) and runs under the installer's delayed expansion: no `!` on a line cmd reads (`TestTheInstaller`).
- What is recorded of a hook's call is the account and the time of its first one, nothing of the action, and a record that fails never fails the answer. It is an account and not a machine: never say a machine has the hook, and never decide a review by the table (`TestWhoHasTheHook`).
- Its settings are its own (`tool_review_*`): never read Guardrails' judge or default to it. A mode that is not one of the three is off.
- Never billed, never through `_log_usage`; a log line has the account, the tool, the decision and the time, never the command or the model's reason (`test_the_command_is_never_logged_and_nothing_is_billed`).
- Each verdict is one Langfuse observation (`observability.record_tool_review`; the owner's decision, 2026-12), in `monitor` too. It is a `guardrail` and never a generation, and never sets `model`: the weekly report takes latency and error rate per model over every observation and skips those without one, so a model there would mix the review's short calls into that model's figures. The action and the reason go only while `LANGFUSE_CAPTURE_IO` is on (a command can carry a password, and a reason can quote it); the agent's `description` never does. Which of the gateway's own rules asked goes always (`Verdict.rule`): it is the rule's fixed text, so never put a piece of the command in it. A plain read, another permission mode and *Try a command* were not reviews and are not recorded (`TestLangfuse`, `test_an_observation_without_a_model_is_no_request`).
