"""The settings files in the daily backup (``deploy/backup-db.sh``) and their
check in the restore drill (``deploy/restore-drill.sh``).

Both scripts are run for real, with the real ``gpg`` and ``tar`` and a stand-in
``docker`` that plays PostgreSQL. What is pinned: these files hold the
downstream keys, so they are never written unencrypted; and a failure of theirs
costs neither the database's backup nor its copy off the host, yet is not
silent."""

from __future__ import annotations

import io
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SECRET = "downstream-secret-marker"

pytestmark = pytest.mark.skipif(shutil.which("gpg") is None, reason="gpg is not installed")

# PostgreSQL's container runs; the gateway's does only when container-config
# names the directory it mounts. The queries get the answers a sound database gives.
_DOCKER = r"""#!/bin/bash
T="{tmp}"
case "$1" in
    inspect)
        if [ "${{@: -1}}" = "llm-gateway" ]; then
            [ -f "$T/container-config" ] || exit 1
            case "$3" in *Mounts*) cat "$T/container-config" ;; *) echo true ;; esac
        else
            case "$3" in *Image*) echo postgres:16 ;; *) echo true ;; esac
        fi ;;
    exec)
        case "$*" in
            *pg_dump*) echo "a dump" ;;
            *pg_restore*) cat > /dev/null ;;
            *to_regclass*) echo t ;;
            *pg_trigger*) echo 2 ;;
            *) echo 1 ;;
        esac ;;
esac
exit 0
"""


@pytest.fixture(scope="module")
def keys():
    """A key pair, in a short directory: gpg-agent's socket path has a limit."""
    home = Path(tempfile.mkdtemp(prefix="gw-gpg-"))
    gpg = ["gpg", "--homedir", str(home), "--batch", "--quiet"]
    try:
        subprocess.run([*gpg, "--passphrase", "", "--quick-gen-key", "Backup <b@example.com>",
                        "default", "default", "never"], check=True, capture_output=True, timeout=60)
        for name, export in (("public.asc", "--export"), ("private.asc", "--export-secret-keys")):
            out = subprocess.run([*gpg, "--armor", export], check=True, capture_output=True, timeout=60)
            (home / name).write_bytes(out.stdout)
        yield home
    finally:
        subprocess.run(["gpgconf", "--homedir", str(home), "--kill", "gpg-agent"], capture_output=True)
        shutil.rmtree(home, ignore_errors=True)


class _Host:
    """A gateway host: the installed directory, the backups, and no private key."""

    def __init__(self, tmp: Path, keys: Path):
        self.tmp, self.keys = tmp, keys
        self.app, self.backups = tmp / "app", tmp / "backup"
        (self.app / "deploy").mkdir(parents=True)
        for name in ("backup-db.sh", "restore-drill.sh"):
            shutil.copy(ROOT / "deploy" / name, self.app / "deploy" / name)
        (self.app / "deploy" / ".env").write_text("PG_USER=gw\nPG_DB=gw\n", encoding="utf-8")
        (self.app / ".env").write_text(f"KEYCLOAK_CLIENT_SECRET={SECRET}\n", encoding="utf-8")
        self.settings(self.app)
        (tmp / "gnupg").mkdir(mode=0o700)
        (tmp / "bin").mkdir()
        # pgrep: another process on the machine that runs the tests is not this host's
        for name, body in (("docker", _DOCKER.format(tmp=tmp)), ("pgrep", "#!/bin/bash\nexit 1\n")):
            (tmp / "bin" / name).write_text(body, encoding="utf-8")
            (tmp / "bin" / name).chmod(0o755)

    @staticmethod
    def settings(directory: Path, name: str = "here") -> None:
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "config.toml").write_text(f'name = "{name}"\nkey = "{SECRET}"\n', encoding="utf-8")

    def _run(self, script: str, *args: str, **env: str) -> subprocess.CompletedProcess:
        given = {k: v for k, v in os.environ.items() if not k.startswith(("BACKUP_", "KEEP_", "DRILL_"))}
        given.pop("CONFIG_DIR", None)
        given |= {"HOME": str(self.tmp), "GNUPGHOME": str(self.tmp / "gnupg"), "BACKUP_DIR": str(self.backups),
                  "PATH": f"{self.tmp / 'bin'}{os.pathsep}{os.environ['PATH']}", **env}
        return subprocess.run(["bash", str(self.app / "deploy" / script), *args], env=given, text=True,
                              capture_output=True, stdin=subprocess.DEVNULL, timeout=60)

    def backup(self, *args: str, key: bool = True, **env: str) -> subprocess.CompletedProcess:
        if key:
            env["BACKUP_GPG_RECIPIENT_FILE"] = str(self.keys / "public.asc")
        return self._run("backup-db.sh", *args, **env)

    def drill(self) -> subprocess.CompletedProcess:
        return self._run("restore-drill.sh", DRILL_GPG_KEY=str(self.keys / "private.asc"))

    def files(self, pattern: str, where: str = "daily") -> list[str]:
        return sorted(p.name for p in (self.backups / where).glob(pattern))

    def contents(self) -> dict[str, str]:
        """What the newest settings backup holds, opened with the private key."""
        newest = self.backups / "daily" / self.files("config-*")[-1]
        plain = subprocess.run(["gpg", "--homedir", str(self.keys), "--batch", "--quiet", "--decrypt", str(newest)],
                               check=True, capture_output=True, timeout=60).stdout
        with tarfile.open(fileobj=io.BytesIO(plain)) as tar:
            return {m.name: tar.extractfile(m).read().decode() for m in tar.getmembers()}


@pytest.fixture
def host(tmp_path, keys):
    return _Host(tmp_path, keys)


class TestWhatIsKept:
    def test_every_settings_file_is_in_it_beside_the_database(self, host):
        for name in ("guardrails.toml", "client_settings.json", "mcp_servers.toml"):
            (host.app / name).write_text("{}" if name.endswith(".json") else "", encoding="utf-8")
        (host.app / "deploy" / "llm-gateway.nginx.conf").write_text("server {}\n", encoding="utf-8")
        result = host.backup()
        assert result.returncode == 0, result.stderr
        assert set(host.contents()) == {
            "config/config.toml", "config/guardrails.toml", "config/client_settings.json", "config/mcp_servers.toml",
            ".env", "deploy/.env", "deploy/llm-gateway.nginx.conf"}
        assert SECRET in host.contents()[".env"] and "PG_USER" in host.contents()["deploy/.env"]
        # the same time in both names: the drill finds one by the other
        [dump], [config] = host.files("llm-gateway-*"), host.files("config-*")
        assert dump.removeprefix("llm-gateway-").removesuffix(".dump.gpg") \
            == config.removeprefix("config-").removesuffix(".tar.gz.gpg")
        assert host.files("config-*", "monthly") == [config]

    def test_a_file_the_site_does_not_have_is_named_not_a_failure(self, host):
        result = host.backup()
        assert result.returncode == 0, result.stderr
        assert "mcp_servers.toml" in result.stdout
        assert set(host.contents()) == {"config/config.toml", ".env", "deploy/.env"}

    def test_a_link_is_kept_as_what_it_points_to(self, host):
        (host.app / ".env").rename(host.tmp / "real.env")
        (host.app / ".env").symlink_to(host.tmp / "real.env")
        assert host.backup().returncode == 0
        assert SECRET in host.contents()[".env"]


class TestWhichDirectory:
    """The files the gateway reads, not a copy left where it used to read them."""

    @pytest.mark.parametrize("written", ["elsewhere", "{tmp}/elsewhere", "~/elsewhere"])
    def test_the_env_file_names_it(self, host, written):
        at = host.app / "elsewhere" if written == "elsewhere" else host.tmp / "elsewhere"
        host.settings(at, "elsewhere")
        with (host.app / ".env").open("a", encoding="utf-8") as env:
            env.write(f"CONFIG_DIR={written.format(tmp=host.tmp)}\n")
        assert host.backup().returncode == 0
        assert '"elsewhere"' in host.contents()["config/config.toml"]

    def test_a_running_container_says_which_it_mounts(self, host):
        """compose overrides the .env file's CONFIG_DIR, so the mount wins."""
        host.settings(host.tmp / "mounted", "mounted")
        (host.tmp / "container-config").write_text(str(host.tmp / "mounted"), encoding="utf-8")
        with (host.app / ".env").open("a", encoding="utf-8") as env:
            env.write("CONFIG_DIR=/app/config\n")
        assert host.backup().returncode == 0
        assert '"mounted"' in host.contents()["config/config.toml"]

    def test_the_containers_directory_while_it_is_stopped(self, host):
        host.settings(host.app / "config", "container")
        assert host.backup().returncode == 0
        assert '"container"' in host.contents()["config/config.toml"]


class TestNeverInTheClear:
    def test_without_a_key_the_database_is_backed_up_and_the_settings_are_not(self, host):
        result = host.backup(key=False)
        assert result.returncode == 0, result.stderr
        assert host.files("llm-gateway-*.dump") and not host.files("*config*")
        assert "設定檔沒有備份" in result.stdout

    def test_no_file_and_no_line_carries_a_secret(self, host):
        result = host.backup()
        assert SECRET not in result.stdout + result.stderr
        written = [p for p in host.backups.rglob("*") if p.is_file()]
        assert written and all(SECRET.encode() not in p.read_bytes() for p in written)
        assert all(p.stat().st_mode & 0o077 == 0 for p in written)

    def test_tar_writes_to_gpg_and_to_no_file(self):
        script = (ROOT / "deploy" / "backup-db.sh").read_text(encoding="utf-8")
        assert re.findall(r"tar -c\S* (\S+)", script) == ["-"]


class TestAFailure:
    def test_it_keeps_and_copies_the_database_and_ends_non_zero(self, host):
        (host.app / "config.toml").unlink()
        rsync = host.tmp / "bin" / "rsync"
        rsync.write_text(f'#!/bin/bash\necho "$*" >> "{host.tmp}/copied"\n', encoding="utf-8")
        rsync.chmod(0o755)
        result = host.backup(BACKUP_COPY_TO="nas:/backup/")
        assert result.returncode != 0 and "config.toml" in result.stderr
        [dump] = host.files("llm-gateway-*")
        assert dump in (host.tmp / "copied").read_text(encoding="utf-8")
        assert not list(host.backups.rglob("*config-*")), "nothing half made is left"

    def test_both_are_copied_off_the_host(self, host):
        rsync = host.tmp / "bin" / "rsync"
        rsync.write_text(f'#!/bin/bash\necho "$*" >> "{host.tmp}/copied"\n', encoding="utf-8")
        rsync.chmod(0o755)
        assert host.backup(BACKUP_COPY_TO="nas:/backup/").returncode == 0
        copied = (host.tmp / "copied").read_text(encoding="utf-8")
        assert host.files("config-*")[0] in copied and host.files("llm-gateway-*")[0] in copied

    def test_a_host_without_a_gateway_can_say_so(self, host):
        (host.app / "config.toml").unlink()
        result = host.backup(BACKUP_CONFIG="0")
        assert result.returncode == 0, result.stderr
        assert host.files("llm-gateway-*") and not host.files("config-*")


def test_each_kind_is_pruned_by_its_own_count(host):
    """A run of failures of one kind must not push out what is left of it."""
    daily = host.backups / "daily"
    daily.mkdir(parents=True)
    for day in ("01", "02", "03"):
        (daily / f"llm-gateway-2026-01-{day}_000000.dump").touch()
    (daily / "config-2026-01-01_000000.tar.gz.gpg").touch()
    assert host.backup(KEEP_DAILY="2").returncode == 0
    assert len(host.files("llm-gateway-*")) == 2 and "llm-gateway-2026-01-03_000000.dump" in host.files("*")
    assert len(host.files("config-*")) == 2


class TestTheDrill:
    def _log(self, host) -> str:
        return (host.backups / "restore-drill.log").read_text(encoding="utf-8").splitlines()[-1]

    def test_it_opens_the_settings_of_the_same_backup(self, host):
        assert host.backup().returncode == 0
        result = host.drill()
        assert result.returncode == 0, result.stderr
        assert "result=OK" in self._log(host) and "config=3files" in self._log(host)

    def test_settings_that_do_not_parse_fail_it_without_showing_them(self, host):
        (host.app / "config.toml").write_text(f"key = = {SECRET}\n", encoding="utf-8")
        assert host.backup().returncode == 0
        result = host.drill()
        assert result.returncode != 0
        assert "result=FAIL" in self._log(host) and "config/config.toml" in self._log(host)
        assert SECRET not in result.stdout + result.stderr + self._log(host)

    def test_a_backup_without_settings_is_said_and_passes(self, host):
        assert host.backup(BACKUP_CONFIG="0").returncode == 0
        result = host.drill()
        assert result.returncode == 0, result.stderr
        assert "config=missing" in self._log(host)


def test_check_opens_a_settings_backup_without_postgresql(host, keys):
    """On a new host, before anything runs, the settings come first."""
    assert host.backup().returncode == 0
    (host.tmp / "bin" / "docker").write_text("#!/bin/bash\nexit 1\n", encoding="utf-8")
    file = str(host.backups / "daily" / host.files("config-*")[0])
    assert host.backup("--check", file).returncode != 0, "this host has no private key"
    result = host.backup("--check", file, GNUPGHOME=str(keys))
    assert result.returncode == 0 and "config/config.toml" in result.stdout
