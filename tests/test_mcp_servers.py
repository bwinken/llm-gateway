"""The MCP gateway's registry of servers (app/services/mcp_servers.py): the
file ``mcp_servers.toml``, what an entry must be, and how a worker reads it."""

from __future__ import annotations

import ast
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from app.services import mcp_servers

MINIMAL = '''
[servers.app-a]
url = "https://app-a.internal.test/mcp"
audience = "app-a"
'''

FULL = '''
[servers.app-a]
url = "https://app-a.internal.test/mcp"
audience = "app-a-client"
enabled = false
title = "App A 知識庫"
description = "客戶、訂單與出貨紀錄。"
keywords = ["訂單", "order", "order"]
roles = ["viewer", "editor"]
timeout_s = 20
'''


def _entry(**over) -> str:
    fields = {"url": '"https://app-a.internal.test/mcp"', "audience": '"app-a"', **over}
    return "[servers.app-a]\n" + "\n".join(f"{key} = {value}" for key, value in fields.items() if value is not None)


class TestAnEntry:
    def test_the_two_required_fields_and_the_defaults(self):
        (server,) = mcp_servers.parse(MINIMAL)
        assert server == mcp_servers.Server(id="app-a", url="https://app-a.internal.test/mcp", audience="app-a")
        assert server.enabled is True and server.roles == () and server.keywords == ()
        assert server.title == "" and server.description == ""
        assert server.timeout_s == mcp_servers.DEFAULT_TIMEOUT_S == 60

    def test_everything_an_admin_can_say(self):
        (server,) = mcp_servers.parse(FULL)
        assert server.audience == "app-a-client" and server.enabled is False
        assert server.title == "App A 知識庫" and server.description == "客戶、訂單與出貨紀錄。"
        assert server.keywords == ("訂單", "order") and server.roles == ("viewer", "editor")
        assert server.timeout_s == 20.0

    def test_no_file_content_is_no_server(self):
        assert mcp_servers.parse("") == ()
        assert mcp_servers.parse("# nothing yet\n") == ()

    def test_the_files_order_is_kept(self):
        text = MINIMAL + '\n[servers.a0]\nurl = "http://a0.internal.test/mcp"\naudience = "a0"\n'
        assert [server.id for server in mcp_servers.parse(text)] == ["app-a", "a0"]

    @pytest.mark.parametrize("server_id", ["gateway", "App-A", "app_a", "-app", "a" * 33, "app a", "應用"])
    def test_an_id_that_cannot_be_a_tool_prefix(self, server_id):
        text = f'[servers."{server_id}"]\nurl = "https://x.internal.test/mcp"\naudience = "x"\n'
        with pytest.raises(ValueError):
            mcp_servers.parse(text)

    @pytest.mark.parametrize("fields", [
        {"url": None}, {"audience": None}, {"audience": '""'}, {"audience": "7"},
        {"url": '"ftp://app-a.internal.test/mcp"'}, {"url": '"app-a.internal.test/mcp"'}, {"url": '"https:///mcp"'},
        {"url": '"https://user:pw@app-a.internal.test/mcp"'}, {"url": '"https://app-a.internal.test/mcp#x"'},
        {"url": '"https://app-a.internal.test:port/mcp"'},
        {"enabled": '"yes"'}, {"timeout_s": "0"}, {"timeout_s": "241"}, {"timeout_s": "true"}, {"timeout_s": '"60"'},
        {"roles": "[]"}, {"roles": '"viewer"'}, {"roles": '["viewer", ""]'}, {"keywords": "[1]"},
        {"title": '"' + "x" * 81 + '"'}, {"description": '"' + "x" * 301 + '"'},
    ])
    def test_what_is_refused(self, fields):
        with pytest.raises(ValueError) as refused:
            mcp_servers.parse(_entry(**fields))
        assert "app-a" in str(refused.value)

    def test_a_misspelt_key_is_refused_not_ignored(self):
        # ``role`` for ``roles`` would open the server to anyone with any role.
        with pytest.raises(ValueError, match="unknown key role"):
            mcp_servers.parse(_entry(role='["viewer"]'))

    def test_a_timeout_stays_below_the_proxys(self):
        assert mcp_servers.MAX_TIMEOUT_S < 300
        assert mcp_servers.parse(_entry(timeout_s="240"))[0].timeout_s == 240.0

    @pytest.mark.parametrize("text", ["[servers", "servers = 3", "[servers]\napp-a = 3"])
    def test_a_file_that_is_no_registry(self, text):
        with pytest.raises(ValueError):
            mcp_servers.parse(text)

    def test_what_is_wrong_is_said_without_the_value(self):
        with pytest.raises(ValueError) as refused:
            mcp_servers.parse(_entry(url='"https://user:s3cret@app-a.internal.test/mcp"'))
        assert "s3cret" not in str(refused.value)


@pytest.fixture
def registry(tmp_path):
    path = tmp_path / "mcp_servers.toml"
    with patch.object(mcp_servers, "SERVERS_PATH", path):
        mcp_servers.reset_cache()
        yield path
    mcp_servers.reset_cache()


def _write(path: Path, text: str, tick: int) -> None:
    path.write_text(text, encoding="utf-8")
    os.utime(path, ns=(tick * 10**9, tick * 10**9))   # a change a worker cannot miss


class TestTheFileInForce:
    def test_no_file_is_no_server(self, registry):
        assert mcp_servers.load() == () and mcp_servers.enabled() == ()
        assert mcp_servers.status() == {
            "path": str(registry), "exists": False, "error": "", "servers": 0, "enabled": 0,
        }

    def test_it_is_read_and_read_again_when_it_changes(self, registry):
        _write(registry, MINIMAL, 1)
        assert [server.id for server in mcp_servers.load()] == ["app-a"]
        _write(registry, MINIMAL + '\n[servers.app-b]\nurl = "http://b.internal.test/mcp"\naudience = "app-b"\n', 2)
        assert [server.id for server in mcp_servers.load()] == ["app-a", "app-b"]
        assert mcp_servers.get("app-b").audience == "app-b" and mcp_servers.get("nowhere") is None
        registry.unlink()
        assert mcp_servers.load() == ()   # taken away: no server

    def test_it_is_not_read_again_while_it_is_the_same(self, registry):
        _write(registry, MINIMAL, 1)
        mcp_servers.load()
        with patch.object(mcp_servers, "parse", side_effect=AssertionError("read again")):
            assert [server.id for server in mcp_servers.load()] == ["app-a"]

    def test_a_bad_edit_keeps_the_last_good_servers(self, registry):
        _write(registry, MINIMAL, 1)
        mcp_servers.load()
        _write(registry, _entry(url='"not a url"'), 2)
        assert [server.id for server in mcp_servers.load()] == ["app-a"]   # never raises, never empties
        status = mcp_servers.status()
        assert "url" in status["error"] and status["servers"] == 1
        _write(registry, MINIMAL, 3)
        assert mcp_servers.status()["error"] == ""

    def test_one_bad_entry_refuses_the_file(self, registry):
        _write(registry, MINIMAL + '\n[servers.gateway]\nurl = "http://g.internal.test/mcp"\naudience = "g"\n', 1)
        assert mcp_servers.load() == () and "gateway" in mcp_servers.status()["error"]

    def test_a_switched_off_server_is_registered_and_not_in_use(self, registry):
        _write(registry, FULL, 1)
        assert len(mcp_servers.load()) == 1 and mcp_servers.enabled() == ()
        assert mcp_servers.status()["servers"] == 1 and mcp_servers.status()["enabled"] == 0

    def test_the_tests_see_no_file(self):
        # conftest points the path away from a developer's own file.
        assert not mcp_servers.SERVERS_PATH.exists() and mcp_servers.load() == ()


class TestWrittenByThePage:
    """The admin page's card writes the same file a hand edit does."""

    ENTRY = {"url": "https://app-a.internal.test/mcp", "audience": "app-a"}

    def test_what_is_written_reads_back_as_it_was(self, registry):
        servers = mcp_servers.parse(FULL) + (
            mcp_servers.entry("b-2", {
                "url": "http://127.0.0.1:9000/mcp?x=1", "audience": "app b",
                "title": 'He said "hi" \\ back', "description": "tab\there \x7f del 訂單",
                "keywords": ["a,b", "é"], "timeout_s": 2.5,
            }),
        )
        text = mcp_servers.dump(servers)
        assert mcp_servers.parse(text) == servers
        assert "\x7f" not in text                      # TOML refuses a raw DEL
        assert text.startswith("#") and "comments are not kept" in text
        # A key is written only where it says something.
        assert "timeout_s = 20" in text and "timeout_s = 2.5" in text
        assert mcp_servers.dump(mcp_servers.parse(MINIMAL)).count("=") == 3

    def test_adding_creates_the_file_and_every_worker_reads_it(self, registry):
        assert mcp_servers.load() == ()
        added = mcp_servers.put("app-a", {**self.ENTRY, "enabled": False}, new=True)
        assert added.enabled is False and registry.exists()
        assert mcp_servers.load() == (added,) and mcp_servers.enabled() == ()
        mcp_servers.put("app-b", {"url": "https://app-b.internal.test/mcp", "audience": "app-b"}, new=True)
        assert [server.id for server in mcp_servers.load()] == ["app-a", "app-b"]   # the file's order
        assert [path.name for path in registry.parent.iterdir()] == ["mcp_servers.toml"]   # no temp file left

    def test_an_id_is_added_once(self, registry):
        mcp_servers.put("app-a", dict(self.ENTRY), new=True)
        before = registry.read_text(encoding="utf-8")
        with pytest.raises(ValueError, match="already registered"):
            mcp_servers.put("app-a", {"url": "https://other.internal.test/mcp", "audience": "other"}, new=True)
        assert registry.read_text(encoding="utf-8") == before

    def test_an_edit_keeps_the_switch_and_replaces_the_rest(self, registry):
        mcp_servers.put("app-a", {**self.ENTRY, "enabled": False, "title": "Old", "roles": ["viewer"]}, new=True)
        edited = mcp_servers.put("app-a", {"url": "https://new.internal.test/mcp", "audience": "app-a"}, new=False)
        assert edited.enabled is False and edited.url == "https://new.internal.test/mcp"
        assert edited.title == "" and edited.roles == ()     # what the form left empty is gone
        assert mcp_servers.load() == (edited,)
        with pytest.raises(ValueError, match="no server 'nope'"):
            mcp_servers.put("nope", dict(self.ENTRY), new=False)

    @pytest.mark.parametrize("server_id, raw, said", [
        ("App_A", ENTRY, "id must be"),
        ("gateway", ENTRY, "the gateway's own"),
        ("app-a", {"url": "ftp://x/mcp", "audience": "app-a"}, "http:// or https://"),
        ("app-a", {"url": "https://u:p@x.test/mcp", "audience": "app-a"}, "user or a password"),
        ("app-a", {"url": "https://x.test/mcp", "audience": ""}, "'audience' is empty"),
        ("app-a", {**ENTRY, "timeout_s": 0}, "timeout_s"),
        ("app-a", {**ENTRY, "roels": ["viewer"]}, "unknown key"),
    ])
    def test_what_the_file_would_refuse_is_not_written(self, registry, server_id, raw, said):
        with pytest.raises(ValueError, match=said):
            mcp_servers.put(server_id, dict(raw), new=True)
        assert not registry.exists()

    def test_the_switch_and_removing(self, registry):
        mcp_servers.put("app-a", {**self.ENTRY, "enabled": False, "title": "A"}, new=True)
        mcp_servers.put("app-b", {"url": "https://app-b.internal.test/mcp", "audience": "app-b"}, new=True)
        on = mcp_servers.set_enabled("app-a", True)
        assert on.enabled is True and on.title == "A"
        assert [server.id for server in mcp_servers.enabled()] == ["app-a", "app-b"]
        assert mcp_servers.set_enabled("app-b", False).enabled is False
        assert [server.id for server in mcp_servers.enabled()] == ["app-a"]
        assert [server.id for server in mcp_servers.remove("app-a")] == ["app-b"]
        assert mcp_servers.remove("app-b") == ()
        # The last one removed leaves a file with no server, not a missing file.
        assert registry.exists() and mcp_servers.load() == ()
        for change in (lambda: mcp_servers.set_enabled("app-a", True), lambda: mcp_servers.remove("app-a")):
            with pytest.raises(ValueError, match="no server 'app-a'"):
                change()

    def test_a_file_that_does_not_validate_is_never_overwritten(self, registry):
        # A hand edit gone wrong: a worker may hold older servers, or none.
        # Writing from those would replace the admin's half-done edit.
        mcp_servers.put("app-a", dict(self.ENTRY), new=True)
        assert len(mcp_servers.load()) == 1
        broken = registry.read_text(encoding="utf-8") + "\n[servers.app-b]\nurl = \"https://app-b.internal.test/mcp\"\n"
        _write(registry, broken, 5)
        assert len(mcp_servers.load()) == 1 and mcp_servers.status()["error"]     # the last good stays in force
        for change in (
            lambda: mcp_servers.put("app-c", {"url": "https://c.internal.test/mcp", "audience": "c"}, new=True),
            lambda: mcp_servers.put("app-a", dict(self.ENTRY), new=False),
            lambda: mcp_servers.set_enabled("app-a", False),
            lambda: mcp_servers.remove("app-a"),
        ):
            with pytest.raises(ValueError, match="does not validate.*Correct the file by hand"):
                change()
        assert registry.read_text(encoding="utf-8") == broken

    def test_no_more_than_the_file_takes(self, registry):
        many = tuple(
            mcp_servers.entry(f"s{n}", {"url": f"https://s{n}.internal.test/mcp", "audience": f"s{n}"})
            for n in range(mcp_servers.MAX_SERVERS)
        )
        mcp_servers.save(many)
        with pytest.raises(ValueError, match="more than"):
            mcp_servers.put("one-more", dict(self.ENTRY), new=True)
        assert len(mcp_servers.read_file()) == mcp_servers.MAX_SERVERS

    def test_a_directory_that_cannot_be_written_is_said_without_its_path(self, registry):
        with patch.object(mcp_servers.tempfile, "mkstemp", side_effect=PermissionError(13, "denied", "/srv/secret/dir")):
            with pytest.raises(ValueError) as refused:
                mcp_servers.put("app-a", dict(self.ENTRY), new=True)
        assert "PermissionError" in str(refused.value) and "/srv" not in str(refused.value)
        assert not registry.exists()


class TestWiring:
    ROOT = Path(__file__).resolve().parents[1]

    def test_it_knows_no_request_no_token_and_no_other_part_of_the_gateway(self):
        tree = ast.parse((self.ROOT / "app/services/mcp_servers.py").read_text(encoding="utf-8"))
        names = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names |= {alias.name for alias in node.names}
            elif isinstance(node, ast.ImportFrom) and node.module:
                names.add(node.module)
        assert not {n for n in names if n.split(".")[0] in ("fastapi", "starlette", "httpx", "sqlmodel")}
        assert {n for n in names if n.startswith("app.")} == {"app.core", "app.core.logger"}

    def test_there_is_no_example_to_fall_back_on(self):
        # An example's server must never be connected to: no file is no server.
        source = (self.ROOT / "app/services/mcp_servers.py").read_text(encoding="utf-8")
        assert "EXAMPLE_PATH" not in source
        example = self.ROOT / "mcp_servers.toml.example"
        assert example.exists() and mcp_servers.parse(example.read_text(encoding="utf-8")) == ()
