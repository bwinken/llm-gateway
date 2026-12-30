"""``deploy/host-check.sh``: what stops the service or loses data, told once.

The script is run for real, with stand-ins for what it asks (``curl``,
``docker``, ``df``, ``pgrep``, and ``openssl s_client``; the certificate itself
is a real one, read by the real ``openssl``). What is pinned is when it speaks:
a mail for every run is a mail nobody reads, and "recovered" about something it
could not look at is worse than silence."""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "deploy" / "host-check.sh"

pytestmark = pytest.mark.skipif(
    any(shutil.which(tool) is None for tool in ("openssl", "flock", "timeout")), reason="a Linux host's tools")

_COMMANDS = {
    # down/<port> holds the code that port answers with; without it, 200
    "curl": """url="${{@: -1}}"; port="${{url#http://127.0.0.1:}}"; port="${{port%%/*}}"
echo "$port" >> "$T/asked"
if [ -f "$T/down/$port" ]; then cat "$T/down/$port"; else printf 200; fi""",
    # gateway-container: that container exists, and the file says whether it runs
    "docker": """[ ! -e "$T/no-docker" ] || exit 1
case "$1 ${{@: -1}}" in
    "inspect llm-gateway") cat "$T/gateway-container" 2>/dev/null || exit 1 ;;
    inspect*) if [ -f "$T/stopped/${{@: -1}}" ]; then echo exited; else echo running; fi ;;
    info*) echo /docker ;;
esac""",
    "df": """echo "Filesystem 1024-blocks Used Available Capacity Mounted on"
echo "/dev/x 100000000 1 50000000 $(cat "$T/disk")% /" """,
    "pgrep": """[ -e "$T/deploying" ]""",
    "openssl": """if [ "$1" = s_client ]; then echo "$*" >> "$T/tls"; [ ! -e "$T/no-nginx" ] && cat "$T/cert.pem"; else exec {openssl} "$@"; fi""",
}


class _Host:
    def __init__(self, tmp: Path):
        self.tmp = tmp
        self.app = tmp / "opt" / "llm-gateway"
        self.daily = tmp / "backup" / "llm-gateway" / "daily"
        for d in (self.app / "deploy", self.app / "logs", self.daily, tmp / "bin", tmp / "down", tmp / "stopped"):
            d.mkdir(parents=True)
        shutil.copy(SCRIPT, self.app / "deploy")
        (self.app / "deploy" / ".env").write_text("PG_USER=gw\n", encoding="utf-8")
        (self.app / ".env").write_text("", encoding="utf-8")
        for name, body in _COMMANDS.items():
            path = tmp / "bin" / name
            path.write_text(f'#!/bin/bash\nT="{tmp}"\n{body.format(openssl=shutil.which("openssl"))}\n', encoding="utf-8")
            path.chmod(0o755)
        (tmp / "nginx").write_text(
            "server {\n    listen 80;\n    server_name plain.example;\n}\nserver {\n"
            "    listen 443 ssl http2;\n    server_name gw.example;\n}\n", encoding="utf-8")
        self.disk(40)
        self.cert(90)
        self.backed_up(hours=1)

    def disk(self, pct: int) -> None:
        (self.tmp / "disk").write_text(str(pct), encoding="utf-8")

    def cert(self, days: int) -> None:
        subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
                        "-keyout", "/dev/null", "-out", str(self.tmp / "cert.pem"), "-subj", "/CN=gw.example",
                        "-days", str(days)], check=True, capture_output=True, timeout=30)

    def backed_up(self, *, hours: float) -> None:
        for name in ("llm-gateway-2026-01-01_023000.dump.gpg", "config-2026-01-01_023000.tar.gz.gpg"):
            (self.daily / name).write_text("x", encoding="utf-8")
            os.utime(self.daily / name, (time.time() - hours * 3600,) * 2)

    def down(self, *ports: int, code: str = "000") -> None:
        for port in ports:
            (self.tmp / "down" / str(port)).write_text(code, encoding="utf-8")

    def up(self) -> None:
        for path in (self.tmp / "down").iterdir():
            path.unlink()

    def log(self, message: str, name: str = "gateway_1.log") -> None:
        with (self.app / "logs" / name).open("a", encoding="utf-8") as f:
            f.write(f"2026-01-01 00:00:00.000 | WARNING  | pid=1 | app.x:f:1 | {message}\n")

    def run(self, *args: str, **env: str) -> subprocess.CompletedProcess:
        dropped = ("GATEWAY_", "CHECK_", "BACKUP_", "HOST_CHECK_", "CERT_", "DISK_", "REMIND_")
        given = {k: v for k, v in os.environ.items() if not k.startswith(dropped) and k != "ENV_FILE"}
        given |= {"HOME": str(self.tmp), "NGINX_SITE": str(self.tmp / "nginx"), "CHECK_RETRY_S": "0",
                  "PATH": f"{self.tmp / 'bin'}{os.pathsep}{os.environ['PATH']}", **env}
        return subprocess.run(["bash", str(self.app / "deploy" / "host-check.sh"), *args], env=given, text=True,
                              capture_output=True, stdin=subprocess.DEVNULL, timeout=60)

    def cron(self, **env: str) -> str:
        """One run from cron: what it says, "" when it stays quiet."""
        result = self.run("--notify", **env)
        assert result.returncode in (0, 1), result.stderr
        return result.stdout


@pytest.fixture
def host(tmp_path):
    return _Host(tmp_path)


class TestByHand:
    def test_a_sound_host(self, host):
        result = host.run()
        assert result.returncode == 0, result.stdout + result.stderr
        assert "✘" not in result.stdout and "gw.example" in result.stdout
        assert (host.tmp / "asked").read_text().split() == ["8050", "8051", "8052", "8053"]
        assert "-servername gw.example" in (host.tmp / "tls").read_text()

    def test_it_writes_nothing(self, host):
        before = {p for p in host.tmp.rglob("*")}
        host.run()
        assert {p for p in host.tmp.rglob("*")} - before == {host.tmp / "asked", host.tmp / "tls"}

    @pytest.mark.parametrize("break_it, told", [
        (lambda h: h.down(8051), ":8051 沒有回應"),
        (lambda h: h.down(8050, 8051, 8052, 8053, code="503"), "服務中斷"),
        (lambda h: (h.tmp / "stopped" / "llm-gateway-pg").touch(), "llm-gateway-pg"),
        (lambda h: (h.tmp / "no-docker").touch(), "Docker 沒有回應"),
        (lambda h: h.cert(10), "憑證剩"),
        (lambda h: (h.tmp / "no-nginx").touch(), "nginx 沒在跑"),
        (lambda h: (h.tmp / "nginx").unlink(), "CHECK_TLS"),
        (lambda h: h.disk(90), "用了 90%"),
        (lambda h: h.backed_up(hours=30), "30 小時前"),
        (lambda h: [p.unlink() for p in h.daily.glob("llm-gateway-*")], "沒有資料庫備份"),
        (lambda h: [p.unlink() for p in h.daily.glob("config-*")], "BACKUP_GPG_RECIPIENT_FILE"),
        (lambda h: shutil.rmtree(h.app / "logs"), "找不到 log 目錄"),
    ])
    def test_each_thing_it_looks_at(self, host, break_it, told):
        break_it(host)
        result = host.run()
        assert result.returncode == 1
        assert any("✘" in line and told in line for line in result.stdout.splitlines()), result.stdout

    def test_what_the_site_does_not_have_can_be_left_out(self, host):
        (host.tmp / "nginx").unlink()
        shutil.rmtree(host.daily)
        assert host.run(CHECK_TLS="0", CHECK_BACKUP="0").returncode == 0

    def test_the_container_deployment_has_one_port(self, host):
        (host.tmp / "gateway-container").write_text("true\n", encoding="utf-8")
        assert host.run().returncode == 0
        assert (host.tmp / "asked").read_text().split() == ["8050"]


class TestWhenItSpeaks:
    def test_nothing_wrong_is_silence(self, host):
        assert host.cron() == "" and host.cron() == ""

    def test_once_when_it_starts_and_once_when_it_ends(self, host):
        assert host.cron() == ""
        host.disk(90)
        assert "新的問題" in host.cron()
        host.disk(91)                       # the same problem, another number
        assert host.cron() == ""
        host.disk(40)
        told = host.cron()
        assert "已經恢復" in told and "新的問題" not in told
        assert host.cron() == ""

    def test_what_is_not_solved_is_said_again_after_a_while(self, host):
        host.disk(90)
        assert host.cron()
        assert host.cron() == "" and "還沒解決" in host.cron(REMIND_HOURS="0")

    def test_from_some_to_all_is_not_a_recovery(self, host):
        host.down(8051)
        assert ":8051" in host.cron()
        host.down(8050, 8052, 8053)
        told = host.cron()
        assert "服務中斷" in told and "已經恢復" not in told
        host.up()
        assert "已經恢復" in host.cron()

    def test_what_it_could_not_look_at_has_not_recovered(self, host):
        """nginx down hides the certificate, Docker down hides the containers."""
        host.cert(10)
        (host.tmp / "stopped" / "llm-gateway-pg").touch()
        assert "憑證剩" in host.cron()
        (host.tmp / "no-nginx").touch()
        (host.tmp / "no-docker").touch()
        assert "已經恢復" not in host.cron()
        (host.tmp / "no-nginx").unlink()
        (host.tmp / "no-docker").unlink()
        host.cert(90)
        (host.tmp / "stopped" / "llm-gateway-pg").unlink()
        told = host.cron()
        assert "憑證" in told.split("已經恢復")[1] and "llm-gateway-pg" in told.split("已經恢復")[1]

    def test_an_instance_being_restarted_is_not_a_problem(self, host):
        host.down(8051)
        (host.tmp / "deploying").touch()
        assert host.cron() == ""
        host.down(8050, 8052, 8053)
        assert "服務中斷" in host.cron(), "a deployment that takes all of them down is one"


class TestTheLog:
    def test_only_what_is_new_since_the_last_run(self, host):
        host.log("Failed to log usage for user=a: old")
        assert host.cron() == "", "what happened before the first run is not news"
        host.log("Failed to log usage for user=secret-name: boom")
        host.log("Scheduled job client_rule_mail failed | error=x")
        host.log("Usage rollup failed | error=x", name="gateway_2.log")
        host.log("Slow request | user=a")
        told = host.cron()
        assert "有 1 個請求" in told and "失敗 2 次" in told
        assert "secret-name" not in told, "the log's own text stays on the host"
        assert host.cron() == ""

    def test_a_rotated_file_is_read_from_its_start(self, host):
        host.log("x" * 500)
        host.cron()
        (host.app / "logs" / "gateway_1.log").unlink()
        host.log("Failed to log usage for user=a: boom")
        assert "有 1 個請求" in host.cron()

    def test_the_lines_it_looks_for_are_the_ones_the_gateway_writes(self):
        written = "".join((ROOT / "app" / "services" / name).read_text(encoding="utf-8")
                          for name in ("billing.py", "scheduler.py", "usage_rollup.py"))
        for line in ('"Failed to log usage for ', '"Scheduled job {} failed | ', '"Usage rollup failed | '):
            assert line in written


class TestTheNotifyCommand:
    def test_it_gets_the_message(self, host):
        host.disk(90)
        host.cron(HOST_CHECK_NOTIFY=f'cat > "{host.tmp}/sent"')
        assert "用了 90%" in (host.tmp / "sent").read_text(encoding="utf-8")

    def test_one_that_was_not_sent_is_sent_the_next_time(self, host):
        host.cron()
        host.disk(90)
        host.log("Failed to log usage for user=a: boom")
        assert host.run("--notify", HOST_CHECK_NOTIFY="exit 1").returncode == 2
        told = host.cron()
        assert "新的問題" in told and "有 1 個請求" in told


def test_a_run_that_hangs_is_not_passed_over_in_silence(host):
    host.cron()
    lock = host.tmp / ".local" / "state" / "llm-gateway" / "host-check.lock"
    holder = subprocess.Popen(["flock", str(lock), "sleep", "30"])
    try:
        for _ in range(100):
            if subprocess.run(["flock", "-n", str(lock), "true"]).returncode:
                break
            time.sleep(0.05)
        result = host.run("--notify")
        assert result.returncode == 2 and "還沒跑完" in result.stderr
    finally:
        subprocess.run(["pkill", "-P", str(holder.pid)])
        holder.wait(timeout=10)


def test_the_default_ports_are_the_ones_the_deployment_restarts():
    ports = '"8050 8051 8052 8053"'
    assert ports.strip('"') in SCRIPT.read_text(encoding="utf-8")
    assert ports.strip('"') in (ROOT / "deploy" / "rolling-restart.sh").read_text(encoding="utf-8")
