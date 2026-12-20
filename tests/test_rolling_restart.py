"""Restarting without an interruption: the instances of the gateway behind
nginx's ``upstream`` (four by default), restarted one after the other.

``deploy/rolling-restart.sh`` is run for real, with a stand-in ``systemctl``
and ``curl`` that record what was asked of them; the unit template, the nginx
example and the callers are read as text. What is pinned here was measured
(the numbers are in ``docs/architecture.md``): one process per instance and
``max_fails=0`` are what make the restart invisible to a client."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEPLOY = ROOT / "deploy"
SCRIPT = DEPLOY / "rolling-restart.sh"
UNIT = DEPLOY / "llm-gateway@.service"
NGINX = DEPLOY / "llm-gateway-example.nginx.conf"
SETUP = DEPLOY / "setup.sh"

# systemctl: every call is a line of `calls`. A unit is active while its file is
# under active/; a restart makes its port answer /readyz unless never/<port> says
# the new process does not come up.
_SYSTEMCTL = r"""#!/bin/bash
T="{tmp}"
echo "systemctl $*" >> "$T/calls"
[ "$1" = "--user" ] && shift
verb="$1"; shift
units=(); for a in "$@"; do case "$a" in --*) ;; *) units+=("$a");; esac; done
port_of() {{ p="${{1#llm-gateway@}}"; echo "${{p%.service}}"; }}
case "$verb" in
    is-active) for u in "${{units[@]}}"; do [ -e "$T/active/$u" ] && exit 0; done; exit 3 ;;
    restart) touch "$T/active/${{units[0]}}"; p="$(port_of "${{units[0]}}")"
             rm -f "$T/ready/$p"; [ -e "$T/never/$p" ] || touch "$T/ready/$p" ;;
    stop|disable) for u in "${{units[@]}}"; do rm -f "$T/active/$u" "$T/ready/$(port_of "$u")"; done ;;
esac
exit 0
"""

_CURL = r"""#!/bin/bash
T="{tmp}"
url="${{@: -1}}"
echo "curl $url" >> "$T/calls"
port="${{url#http://127.0.0.1:}}"; port="${{port%%/*}}"
[ -e "$T/ready/$port" ]
"""


class _Host:
    """A host as the script sees it: a home with the installed units, and the
    two commands it runs."""

    def __init__(self, tmp_path: Path):
        self.tmp = tmp_path
        self.units = tmp_path / "home" / ".config" / "systemd" / "user"
        self.units.mkdir(parents=True)
        (self.units / "llm-gateway@.service").write_text(UNIT.read_text(encoding="utf-8"), encoding="utf-8")
        for name in ("bin", "active", "ready", "never"):
            (tmp_path / name).mkdir()
        for name, body in (("systemctl", _SYSTEMCTL), ("curl", _CURL)):
            command = tmp_path / "bin" / name
            command.write_text(body.format(tmp=tmp_path), encoding="utf-8")
            command.chmod(0o755)
        self.site = tmp_path / "nginx-site"          # not there: the script does not guess

    def runs(self, unit: str) -> None:
        (self.tmp / "active" / unit).touch()

    def never_ready(self, port: int) -> None:
        (self.tmp / "never" / str(port)).touch()

    def legacy(self, *, active: bool) -> None:
        (self.units / "llm-gateway.service").write_text("[Service]\n", encoding="utf-8")
        if active:
            self.runs("llm-gateway.service")

    def run(self, **env: str | None) -> subprocess.CompletedProcess:
        """Two instances unless the test says otherwise: what is pinned below
        is the order between one instance and the next, which two show.
        ``GATEWAY_PORTS=None`` leaves the variable out, for the script's own
        default."""
        given = {**os.environ, "HOME": str(self.tmp / "home"), "NGINX_SITE": str(self.site),
                 "PATH": f"{self.tmp / 'bin'}{os.pathsep}{os.environ['PATH']}",
                 "GATEWAY_READY_TIMEOUT": "0", "GATEWAY_PORTS": "8050 8051", **env}
        return subprocess.run(
            ["bash", str(SCRIPT)], capture_output=True, text=True, timeout=60, cwd=self.tmp,
            env={name: value for name, value in given.items() if value is not None},
        )

    @property
    def calls(self) -> list[str]:
        path = self.tmp / "calls"
        return path.read_text(encoding="utf-8").splitlines() if path.exists() else []

    def changes(self) -> list[str]:
        """What was done to a unit, in order, and each port asked for readiness."""
        out = []
        for line in self.calls:
            if match := re.match(r"systemctl --user (restart|stop|disable)(?: --now)? (\S+)$", line):
                out.append(f"{match.group(1)} {match.group(2)}")
            elif match := re.match(r"curl http://127\.0\.0\.1:(\d+)/readyz$", line):
                out.append(f"ready? {match.group(1)}")
        return out


class TestOneAtATime:
    def test_the_second_is_restarted_only_when_the_first_answers(self, tmp_path):
        host = _Host(tmp_path)
        result = host.run()
        assert result.returncode == 0, result.stderr
        assert host.changes() == [
            "restart llm-gateway@8050.service", "ready? 8050",
            "restart llm-gateway@8051.service", "ready? 8051",
        ]

    def test_without_the_variable_it_is_the_four_of_the_nginx_example(self, tmp_path):
        """The default is what a host runs when nobody says otherwise: a
        script that restarted fewer than nginx sends to would leave the rest
        serving the previous version, and say the deployment was done."""
        host = _Host(tmp_path)
        result = host.run(GATEWAY_PORTS=None)
        assert result.returncode == 0, result.stderr
        assert host.changes() == [
            step for port in (8050, 8051, 8052, 8053)
            for step in (f"restart llm-gateway@{port}.service", f"ready? {port}")
        ]

    def test_coming_from_the_single_unit_the_other_three_are_up_first(self, tmp_path):
        host = _Host(tmp_path)
        host.legacy(active=True)
        result = host.run(GATEWAY_PORTS=None)
        assert result.returncode == 0, result.stderr
        changes = host.changes()
        assert changes.index("disable llm-gateway.service") == 6           # after 8051, 8052 and 8053 answered
        assert changes[-2:] == ["restart llm-gateway@8050.service", "ready? 8050"]

    def test_each_instance_is_enabled_so_it_starts_at_boot(self, tmp_path):
        host = _Host(tmp_path)
        host.run()
        for port in (8050, 8051):
            assert f"systemctl --user enable --quiet llm-gateway@{port}.service" in host.calls

    def test_readiness_is_asked_of_the_instance_itself_not_through_a_proxy(self):
        text = SCRIPT.read_text(encoding="utf-8")
        assert "--noproxy '*'" in text and 'http://127.0.0.1:$1/readyz' in text

    def test_the_ports_are_the_sites_to_change(self, tmp_path):
        host = _Host(tmp_path)
        result = host.run(GATEWAY_PORTS="9001 9002 9003")
        assert result.returncode == 0
        assert [c for c in host.changes() if c.startswith("restart")] == [
            f"restart llm-gateway@{port}.service" for port in (9001, 9002, 9003)]

    def test_a_port_that_is_none_is_refused_before_anything_is_touched(self, tmp_path):
        host = _Host(tmp_path)
        result = host.run(GATEWAY_PORTS="8050 ';reboot'")
        assert result.returncode == 2 and host.changes() == []

    def test_without_the_installed_template_nothing_is_touched(self, tmp_path):
        host = _Host(tmp_path)
        (host.units / "llm-gateway@.service").unlink()
        result = host.run()
        assert result.returncode == 2 and "setup.sh" in result.stderr and host.changes() == []


class TestTheNewProcessDoesNotComeUp:
    def test_it_stops_there_and_the_other_instance_is_not_touched(self, tmp_path):
        host = _Host(tmp_path)
        host.runs("llm-gateway@8051.service")
        host.never_ready(8050)
        result = host.run()
        assert result.returncode == 1
        assert not any("8051" in change for change in host.changes())
        assert (tmp_path / "active" / "llm-gateway@8051.service").exists()

    def test_what_did_not_come_up_is_taken_out_of_nginxs_rotation(self, tmp_path):
        """A process that holds its port and cannot answer would be sent half
        of the requests: it is stopped, and nginx sends them all to the other."""
        host = _Host(tmp_path)
        host.never_ready(8050)
        result = host.run()
        assert host.changes() == ["restart llm-gateway@8050.service", "ready? 8050", "stop llm-gateway@8050.service"]
        assert "journalctl --user -u llm-gateway@8050.service" in result.stderr

    def test_the_second_failing_leaves_the_first_serving(self, tmp_path):
        host = _Host(tmp_path)
        host.never_ready(8051)
        result = host.run()
        assert result.returncode == 1
        assert (tmp_path / "active" / "llm-gateway@8050.service").exists()
        assert host.changes()[-1] == "stop llm-gateway@8051.service"

    def test_the_deploy_script_stops_with_it(self):
        """``setup.sh`` runs under ``set -e`` and calls the script bare: a
        failed restart ends the deployment there."""
        text = SETUP.read_text(encoding="utf-8")
        assert re.search(r'^bash "\$DEPLOY_DIR/rolling-restart\.sh"$', text, re.M)
        assert re.search(r"^set -e$", text, re.M)


class TestComingFromTheSingleUnit:
    """A host that still runs the one ``llm-gateway.service`` on the first port."""

    def test_the_other_port_is_up_before_the_old_unit_is_stopped(self, tmp_path):
        host = _Host(tmp_path)
        host.legacy(active=True)
        result = host.run()
        assert result.returncode == 0, result.stderr
        assert host.changes() == [
            "restart llm-gateway@8051.service", "ready? 8051",
            "disable llm-gateway.service",
            "restart llm-gateway@8050.service", "ready? 8050",
        ]
        assert not (host.units / "llm-gateway.service").exists()

    def test_the_old_unit_stays_when_the_other_port_does_not_come_up(self, tmp_path):
        host = _Host(tmp_path)
        host.legacy(active=True)
        host.never_ready(8051)
        result = host.run()
        assert result.returncode == 1
        assert (tmp_path / "active" / "llm-gateway.service").exists() and (host.units / "llm-gateway.service").exists()
        assert "disable llm-gateway.service" not in host.changes()

    def test_an_old_unit_that_is_not_running_is_removed_first(self, tmp_path):
        """Left installed it could be started later and take the first port."""
        host = _Host(tmp_path)
        host.legacy(active=False)
        result = host.run()
        assert result.returncode == 0
        assert host.changes()[0] == "disable llm-gateway.service"
        assert not (host.units / "llm-gateway.service").exists()

    def test_the_next_run_is_an_ordinary_one(self, tmp_path):
        host = _Host(tmp_path)
        host.legacy(active=True)
        host.run()
        (tmp_path / "calls").unlink()
        host.run()
        assert host.changes() == [
            "restart llm-gateway@8050.service", "ready? 8050",
            "restart llm-gateway@8051.service", "ready? 8051",
        ]


class TestNginxMustKnowBothPorts:
    """The restart is done either way; it is only invisible when nginx can
    send a request to the other instance."""

    def _site(self, host: _Host, *ports: int, commented: tuple[int, ...] = ()) -> None:
        lines = [f"    server 127.0.0.1:{port} max_fails=0;" for port in ports]
        lines += [f"    # server 127.0.0.1:{port} max_fails=0;" for port in commented]
        host.site.write_text("upstream llm_gateway {\n" + "\n".join(lines) + "\n}\n", encoding="utf-8")

    def test_it_says_so_when_nginx_names_one_port_only(self, tmp_path):
        host = _Host(tmp_path)
        self._site(host, 8050, commented=(8051,))
        result = host.run()
        assert result.returncode == 0 and "upstream" in result.stdout and "中斷" in result.stdout
        assert len([c for c in host.changes() if c.startswith("restart")]) == 2

    def test_nothing_is_said_when_nginx_names_both(self, tmp_path):
        host = _Host(tmp_path)
        self._site(host, 8050, 8051)
        assert "中斷" not in host.run().stdout

    def test_nothing_is_guessed_when_the_site_cannot_be_read(self, tmp_path):
        assert "中斷" not in _Host(tmp_path).run().stdout

    def test_one_instance_alone_is_said_to_interrupt(self, tmp_path):
        result = _Host(tmp_path).run(GATEWAY_PORTS="8050")
        assert result.returncode == 0 and "中斷" in result.stdout


def _exec_start() -> str:
    """The unit's command with its continuation lines joined, comments left out."""
    lines = [line for line in UNIT.read_text(encoding="utf-8").splitlines() if not line.lstrip().startswith("#")]
    start = next(i for i, line in enumerate(lines) if line.startswith("ExecStart="))
    command = []
    for line in lines[start:]:
        command.append(line.rstrip("\\").strip())
        if not line.endswith("\\"):
            break
    return " ".join(command)


class TestTheUnit:
    def test_an_instance_is_one_process_on_its_own_port(self):
        """With more than one worker uvicorn's parent keeps the port open
        while the workers finish: nginx takes the instance for alive and the
        requests it sends there fail (measured: 7 of 589)."""
        command = _exec_start()
        assert "--port %i" in command and "--workers" not in command

    def test_it_listens_on_loopback_only(self):
        assert "--host 127.0.0.1" in _exec_start()

    def test_the_requests_it_holds_are_given_time_to_finish(self):
        """Without it systemd kills what is still streaming after 90 s."""
        match = re.search(r"^TimeoutStopSec=(\d+)$", UNIT.read_text(encoding="utf-8"), re.M)
        assert match and int(match.group(1)) >= 120

    def test_the_single_unit_is_gone_from_the_repository(self):
        assert not (DEPLOY / "llm-gateway.service").exists()

    def test_the_deploy_script_installs_the_template_and_restarts_through_the_script(self):
        text = SETUP.read_text(encoding="utf-8")
        install = text.index('cp "$DEPLOY_DIR/llm-gateway@.service" "$HOME/.config/systemd/user/"')
        assert install < text.index('bash "$DEPLOY_DIR/rolling-restart.sh"')
        assert not re.search(r"systemctl --user (re)?start ['\"]?llm-gateway", text), "both at once is an interruption"


def _upstream() -> str:
    text = NGINX.read_text(encoding="utf-8")
    return re.search(r"^upstream llm_gateway \{(.*?)^\}", text, re.S | re.M).group(1)


class TestTheNginxExample:
    def test_every_instance_and_none_is_ever_marked_down(self):
        """The default (``max_fails=1 fail_timeout=10s``) marks an instance
        down for ten seconds after one refused connection, so a rolling restart
        leaves nginx with none it takes for alive and it answers 502 itself
        (measured with two: 69 of 1124)."""
        servers = re.findall(r"^\s*server\s+(\S+)\s*(.*?);", _upstream(), re.M)
        assert [address for address, _ in servers] == [f"127.0.0.1:{port}" for port in (8050, 8051, 8052, 8053)]
        assert all(options.split() == ["max_fails=0"] for _, options in servers)

    def test_no_kept_connections_to_an_instance(self):
        """An instance being restarted closes its idle connections, and a
        POST nginx had just sent into one is not passed to the other."""
        active = "\n".join(line for line in _upstream().splitlines() if not line.lstrip().startswith("#"))
        assert "keepalive" not in active

    def test_every_location_goes_through_the_upstream(self):
        text = NGINX.read_text(encoding="utf-8")
        targets = re.findall(r"^\s*#?\s*proxy_pass\s+(\S+);", text, re.M)
        gateway = [target for target in targets if "4180" not in target]      # 4180 is oauth2-proxy
        assert len(gateway) >= 10
        assert all(target.startswith("http://llm_gateway") for target in gateway), gateway

    def test_http2_is_written_the_way_every_nginx_takes(self):
        """``http2 on;`` is nginx 1.25.1's: an older one (Ubuntu 24.04 has
        1.24) answers `unknown directive "http2"` and the site is not
        installed. ``listen ... http2`` is taken by both."""
        text = NGINX.read_text(encoding="utf-8")
        active = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
        assert not re.search(r"^\s*http2\s", active, re.M)
        assert re.findall(r"^\s*listen\s+(.*);", active[active.index("listen 443"):], re.M) == ["443 ssl http2", "[::]:443 ssl http2"]

    def test_a_post_is_never_sent_twice(self):
        """``non_idempotent`` would let nginx repeat a request an instance
        had already begun to answer: a second completion, billed twice."""
        text = NGINX.read_text(encoding="utf-8")
        active = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
        assert "non_idempotent" not in active

    def test_the_script_restarts_the_ports_nginx_names(self):
        text = SCRIPT.read_text(encoding="utf-8")
        default = re.search(r'\$\{GATEWAY_PORTS:-([0-9 ]+)\}', text).group(1).split()
        assert [f"127.0.0.1:{port}" for port in default] == re.findall(r"^\s*server\s+(\S+)", _upstream(), re.M)


class TestWhatElseKnowsTheUnitByName:
    def test_the_guards_see_an_instance_as_a_running_gateway(self):
        """The drill and ``load-backup.sh`` refuse beside a systemd gateway:
        they must go on refusing now that it is ``llm-gateway@<port>``."""
        for path in (DEPLOY / "migration" / "lib.sh", DEPLOY / "migration" / "load-backup.sh"):
            line = next(line for line in path.read_text(encoding="utf-8").splitlines() if "is-active" in line)
            for unit in ("llm-gateway ", "llm-gateway@8050", "llm-gateway@8051", "llm-gateway@8052", "llm-gateway@8053",
                         "'llm-gateway@*'"):
                assert unit in line, (path.name, unit)
