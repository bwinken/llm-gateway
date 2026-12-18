"""``scripts/preflight_all.py`` and the part of ``deploy/setup.sh`` that shows
it before the restart.

One list of the three preflights: which module is on, and whether what it
depends on is in order. It adds no check of its own, a module that is off
is not run, and nothing about it may stop a deployment by itself: the
deploy script asks, and only when a module in use failed."""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy.exc import OperationalError

from app.services import ad_detector_preflight, mcp_preflight, sso_preflight
from app.services.sso_preflight import FAIL, OK, SKIP, WARN, Check

ROOT = Path(__file__).resolve().parent.parent
SETUP = ROOT / "deploy" / "setup.sh"


def _load_script():
    """The script is the module: nothing of a preflight is under ``app/``."""
    spec = importlib.util.spec_from_file_location("preflight_all_script", ROOT / "scripts" / "preflight_all.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module        # a dataclass looks its module up by name
    spec.loader.exec_module(module)
    return module


preflight_all = _load_script()
ON, PREPARED, OFF = preflight_all.ON, preflight_all.PREPARED, preflight_all.OFF


class Preflights:
    """The three preflights' ``run``, replaced: what each was called with, and what it answers."""

    def __init__(self, monkeypatch):
        self.calls: dict[str, list[tuple[tuple, dict]]] = {"keycloak": [], "mcp": [], "ad-detector": []}
        self.answers: dict[str, object] = {key: [Check("settings", "a setting", OK, "set")] for key in self.calls}
        for key, module in (("keycloak", sso_preflight), ("mcp", mcp_preflight), ("ad-detector", ad_detector_preflight)):
            monkeypatch.setattr(module, "run", self._run(key))

    def _run(self, key):
        def run(*args, **kwargs):
            self.calls[key].append((args, kwargs))
            answer = self.answers[key]
            if isinstance(answer, Exception):
                raise answer
            return answer
        return run


@pytest.fixture
def preflights(monkeypatch):
    for name in ("SSO_PROVIDER", "KEYCLOAK_ISSUER_URL", "MCP_GATEWAY_ENABLED", "AD_DETECTOR_ENABLED"):
        monkeypatch.delenv(name, raising=False)
    return Preflights(monkeypatch)


def _by_key(results):
    return {result.key: result for result in results}


class TestWhichAreOn:
    def test_a_module_that_is_off_is_listed_and_not_run(self, preflights):
        results = preflight_all.run()
        assert [(r.key, r.state) for r in results] == [("keycloak", OFF), ("mcp", OFF), ("ad-detector", OFF)]
        assert preflights.calls == {"keycloak": [], "mcp": [], "ad-detector": []}
        assert preflight_all.holds_up(results) == []
        assert "AD_DETECTOR_ENABLED" in _by_key(results)["ad-detector"].why

    def test_each_switch_runs_its_own_preflight_and_no_other(self, preflights, monkeypatch):
        monkeypatch.setenv("AD_DETECTOR_ENABLED", "true")
        by = _by_key(preflight_all.run())
        assert (by["keycloak"].state, by["mcp"].state, by["ad-detector"].state) == (OFF, OFF, ON)
        assert [len(calls) for calls in preflights.calls.values()] == [0, 0, 1]

        monkeypatch.setenv("MCP_GATEWAY_ENABLED", "true")
        monkeypatch.setenv("SSO_PROVIDER", "keycloak")
        by = _by_key(preflight_all.run())
        assert (by["keycloak"].state, by["mcp"].state, by["ad-detector"].state) == (ON, ON, ON)
        assert all(result.ran and not result.failed for result in by.values())

    def test_keycloak_set_up_and_not_switched_to_is_run_and_holds_nothing_up(self, preflights, monkeypatch):
        monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/corp")
        preflights.answers["keycloak"] = [Check("realm", "the issuer", FAIL, "does not match")]
        [keycloak, *_] = results = preflight_all.run()
        assert keycloak.state == PREPARED and "authcenter" in keycloak.why
        assert keycloak.failed and not keycloak.holds_up
        assert preflight_all.holds_up(results) == []

        monkeypatch.setenv("SSO_PROVIDER", "keycloak")
        [keycloak, *_] = results = preflight_all.run()
        assert keycloak.state == ON and preflight_all.holds_up(results) == [keycloak]


class TestWhatIsSaidOfEach:
    def test_a_failure_in_a_module_in_use_holds_up_and_a_warning_does_not(self, preflights, monkeypatch):
        monkeypatch.setenv("AD_DETECTOR_ENABLED", "true")
        preflights.answers["ad-detector"] = [Check("client", "sign-in", WARN, "x"), Check("api", "users", SKIP, "y")]
        assert preflight_all.holds_up(preflight_all.run()) == []

        preflights.answers["ad-detector"] = [Check("client", "sign-in", FAIL, "HTTP 401", "the secret"),
                                             Check("settings", "the switch", OK, "on")]
        [result] = preflight_all.holds_up(preflight_all.run())
        assert (result.key, result.count(FAIL), result.count(OK)) == ("ad-detector", 1, 1)
        assert result.script == "scripts/ad_detector_preflight.py"

    def test_a_preflight_that_raises_is_a_module_not_checked_and_the_others_still_run(self, preflights, monkeypatch):
        monkeypatch.setenv("AD_DETECTOR_ENABLED", "true")
        monkeypatch.setenv("MCP_GATEWAY_ENABLED", "true")
        preflights.answers["mcp"] = RuntimeError("https://keycloak.internal.test said something")
        by = _by_key(preflight_all.run())
        assert by["mcp"].error == "RuntimeError" and by["mcp"].failed and not by["mcp"].ran
        assert by["ad-detector"].ran and not by["ad-detector"].failed
        # A type, never the text: an exception's text is a host or a URL.
        assert "internal" not in by["mcp"].error

    def test_a_database_that_cannot_be_read_leaves_the_rest_checked(self, preflights, monkeypatch, db_session):
        monkeypatch.setenv("AD_DETECTOR_ENABLED", "true")
        sessions = []

        def run(session, **kwargs):
            sessions.append(session)
            if session is not None:
                raise OperationalError("select 1", {}, Exception("down"))
            return [Check("database", "the module's tables", SKIP, "not read")]

        monkeypatch.setattr(ad_detector_preflight, "run", run)
        by = _by_key(preflight_all.run(db_session.get_bind()))
        assert sessions[0] is not None and sessions[1] is None
        assert by["ad-detector"].ran and not by["ad-detector"].failed

    def test_each_preflight_is_run_as_it_is_without_its_options(self, preflights, monkeypatch, db_session):
        for name in ("AD_DETECTOR_ENABLED", "MCP_GATEWAY_ENABLED"):
            monkeypatch.setenv(name, "true")
        monkeypatch.setenv("SSO_PROVIDER", "keycloak")
        preflight_all.run(db_session.get_bind(), repo_root=ROOT, before_restart=True)
        [(args, kwargs)] = preflights.calls["ad-detector"]
        # No --url: before a restart the address is answered by the gateway that was running.
        assert len(args) == 1 and kwargs == {}
        [(args, kwargs)] = preflights.calls["mcp"]
        assert len(args) == 1 and kwargs == {}
        [(args, kwargs)] = preflights.calls["keycloak"]
        assert kwargs == {"repo_root": ROOT}    # deploy/.env is read from there; no token


class TestBeforeTheRestart:
    """The gateway that answers is still the old process: what asks it over
    the network cannot be a reason not to restart."""

    def test_the_endpoint_as_the_running_gateway_answers_it_is_to_look_at(self, preflights, monkeypatch):
        monkeypatch.setenv("MCP_GATEWAY_ENABLED", "true")
        preflights.answers["mcp"] = [Check("endpoint", "without a token", FAIL, "HTTP 404"),
                                     Check("settings", "the switch", OK, "on")]
        [_, mcp, _] = results = preflight_all.run(before_restart=True)
        [endpoint, _] = mcp.checks
        assert endpoint.status == WARN and "before the restart" in endpoint.detail
        assert preflight_all.holds_up(results) == []

        [_, mcp, _] = preflight_all.run()          # run by hand, it is the failure the preflight says it is
        assert mcp.checks[0].status == FAIL and mcp.holds_up

    def test_what_does_not_ask_the_running_gateway_still_fails(self, preflights, monkeypatch):
        monkeypatch.setenv("MCP_GATEWAY_ENABLED", "true")
        preflights.answers["mcp"] = [Check("secret", "the gateway's client", FAIL, "HTTP 401")]
        assert [r.key for r in preflight_all.holds_up(preflight_all.run(before_restart=True))] == ["mcp"]


class TestTheList:
    def test_a_line_per_module_and_the_lines_that_failed_under_it(self, preflights, monkeypatch):
        monkeypatch.setenv("AD_DETECTOR_ENABLED", "true")
        preflights.answers["ad-detector"] = [
            Check("client", "sign-in of gw-directory", FAIL, "HTTP 401", "Check the client's secret"),
            Check("settings", "the leavers' unit", WARN, "not set"),
            Check("settings", "the switch", OK, "on"),
            Check("api", "a resync", SKIP, "not asked"),
        ]
        text = "\n".join(preflight_all.render(preflight_all.run()))
        assert "MCP gateway" in text and "MCP_GATEWAY_ENABLED is not on" in text
        assert "FAILED" in text and "1 failed, 1 to look at, 0 to do, 1 not checked, 1 ok" in text
        assert "[ FAIL ] sign-in of gw-directory: HTTP 401" in text and "→ Check the client's secret" in text
        assert "[ WARN ] the leavers' unit: not set" in text
        assert "a resync" not in text and "the switch" not in text      # the rest is the preflight's own script

    def test_nothing_of_it_is_in_the_gateway(self):
        named = [path for path in (ROOT / "app").rglob("*.py") if "preflight_all" in path.read_text(encoding="utf-8")]
        assert named == []


# ---------------------------------------------------------------------------
# deploy/setup.sh
# ---------------------------------------------------------------------------

_BEGIN = "# ── 重啟前檢查"
_END = "# ── Checkpoint: 可以手動測試 Gateway ──"


def _block() -> str:
    text = SETUP.read_text(encoding="utf-8")
    assert text.count(_BEGIN) == 1 and text.count(_END) == 1
    return text[text.index(_BEGIN):text.index(_END)]


class TestTheDeployScript:
    """The block of ``setup.sh``, run for real with a stand-in ``uv``: the
    script's own ``set -e``, its own helpers, and what comes after it."""

    def _run(self, tmp_path, *, rc: int, answer: str = "", env: dict | None = None):
        text = SETUP.read_text(encoding="utf-8")
        prelude = text[:text.index("# ╔")]                      # set -e, the colours, info / ok / confirm_no
        assert "set -e" in prelude and "confirm_no()" in prelude
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir(exist_ok=True)
        uv = bin_dir / "uv"
        uv.write_text(f'#!/bin/bash\necho "$@" >> "{tmp_path}/uv.calls"\necho "the list"\nexit {rc}\n')
        uv.chmod(0o755)
        script = tmp_path / "block.sh"
        script.write_text(prelude + _block() + '\necho "RESTART WOULD FOLLOW"\n', encoding="utf-8")
        result = subprocess.run(
            ["bash", str(script)], input=answer, capture_output=True, text=True, timeout=60, cwd=tmp_path,
            env={**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", **(env or {})},
        )
        calls = (tmp_path / "uv.calls").read_text() if (tmp_path / "uv.calls").exists() else ""
        return result, calls

    def test_it_is_after_the_migration_and_before_the_restart(self):
        text = SETUP.read_text(encoding="utf-8")
        assert text.index("uv run alembic upgrade head") < text.index(_BEGIN) < text.index('bash "$DEPLOY_DIR/rolling-restart.sh"')
        assert "scripts/preflight_all.py --before-restart" in _block()

    def test_nothing_failed_and_the_deployment_goes_on_unasked(self, tmp_path):
        result, calls = self._run(tmp_path, rc=0)
        assert result.returncode == 0 and "RESTART WOULD FOLLOW" in result.stdout
        assert "the list" in result.stdout and "仍要繼續" not in result.stdout
        assert calls.strip() == "run python scripts/preflight_all.py --before-restart"

    @pytest.mark.parametrize("answer", ["\n", "n\n"])
    def test_a_failure_asks_and_the_default_is_not_to_go_on(self, tmp_path, answer):
        result, _ = self._run(tmp_path, rc=1, answer=answer)
        assert result.returncode == 0                      # stopped on purpose, not an error
        assert "RESTART WOULD FOLLOW" not in result.stdout and "沒有重啟" in result.stdout

    def test_a_failure_and_a_yes_goes_on(self, tmp_path):
        result, _ = self._run(tmp_path, rc=1, answer="y\n")
        assert result.returncode == 0 and "RESTART WOULD FOLLOW" in result.stdout

    def test_a_check_that_did_not_finish_is_said_as_that_and_asks_too(self, tmp_path):
        result, _ = self._run(tmp_path, rc=124, answer="\n")          # what `timeout` answers
        assert result.returncode == 0 and "RESTART WOULD FOLLOW" not in result.stdout
        assert "沒有跑完" in result.stdout + result.stderr

    def test_it_can_be_left_out(self, tmp_path):
        result, calls = self._run(tmp_path, rc=1, env={"SKIP_PREFLIGHT": "1"})
        assert result.returncode == 0 and "RESTART WOULD FOLLOW" in result.stdout and calls == ""
