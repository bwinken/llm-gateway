"""config.toml.example fallback + example-file validity.

config.toml is gitignored (it holds real downstream URLs and API keys), so a
fresh clone and every CI checkout has only config.toml.example. Importing
app.core.config must work there — several test modules import it directly,
outside the conftest patches.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from app.core import config as cfg


class TestActiveConfigPath:
    def test_prefers_real_config_when_present(self, tmp_path):
        real = tmp_path / "config.toml"
        real.write_text("[app]\n", encoding="utf-8")
        with patch.object(cfg, "_CONFIG_PATH", real):
            assert cfg._active_config_path() == real

    def test_falls_back_to_example_when_missing(self, tmp_path):
        with patch.object(cfg, "_CONFIG_PATH", tmp_path / "nope.toml"):
            assert cfg._active_config_path() == cfg._EXAMPLE_CONFIG_PATH

    def test_mtime_is_zero_when_nothing_exists(self, tmp_path):
        with (
            patch.object(cfg, "_CONFIG_PATH", tmp_path / "nope.toml"),
            patch.object(cfg, "_EXAMPLE_CONFIG_PATH", tmp_path / "also-nope.toml"),
        ):
            assert cfg._config_mtime_now() == 0.0


class TestConfigDir:
    """CONFIG_DIR moves config.toml into a directory a container can mount."""

    def test_defaults_to_the_project_root(self, monkeypatch):
        monkeypatch.delenv("CONFIG_DIR", raising=False)
        assert cfg._config_dir() == cfg._PROJECT_ROOT

    def test_blank_means_the_project_root(self, monkeypatch):
        monkeypatch.setenv("CONFIG_DIR", "  ")
        assert cfg._config_dir() == cfg._PROJECT_ROOT

    def test_points_at_the_given_directory(self, monkeypatch, tmp_path):
        monkeypatch.setenv("CONFIG_DIR", str(tmp_path))
        assert cfg._config_dir() == tmp_path

    def test_example_stays_with_the_code(self):
        """The read-only fallback ships in the image, not in the mounted directory."""
        assert cfg._EXAMPLE_CONFIG_PATH == cfg._PROJECT_ROOT / "config.toml.example"

    def test_a_save_replaces_the_file_inside_that_directory(self, tmp_path):
        """The atomic write's temp file lives next to the config, so the rename
        stays inside the mounted directory."""
        path = tmp_path / "config.toml"
        path.write_text("[app]\n", encoding="utf-8")
        with patch.object(cfg, "_CONFIG_PATH", path), patch.object(cfg, "reload_config"):
            cfg.save_config({}, {}, {})
        assert path.exists()
        assert [p.name for p in tmp_path.iterdir()] == ["config.toml"]


class TestExampleConfigIsUsable:
    def test_example_file_ships_with_the_repo(self):
        assert cfg._EXAMPLE_CONFIG_PATH.exists(), (
            "config.toml.example is the fallback every fresh checkout boots "
            "from — it must stay in the repo"
        )

    def test_example_parses_and_builds(self, tmp_path):
        """Guards the example from rotting out of sync with the loader."""
        with patch.object(cfg, "_CONFIG_PATH", tmp_path / "nope.toml"):
            raw = cfg._load_toml()
        (
            app_config, model_routing, pricing_map, fallback_map,
            azure_models, azure_fallback, bedrock_models, bedrock_fallback,
        ) = cfg._build_config(raw)

        assert isinstance(app_config, dict)
        assert model_routing, "the example should configure at least one vLLM model"
        for alias, route in model_routing.items():
            assert route.get("base_url"), f"{alias} is missing base_url"
            assert route.get("real_model"), f"{alias} is missing real_model"
            assert route.get("type"), f"{alias} is missing its injected type tag"
        assert "_default" in pricing_map
        for target in list(fallback_map.values()):
            assert target in model_routing, f"[fallback] points at unknown alias {target}"
        for target in list(azure_fallback.values()):
            assert target in azure_models
        for target in list(bedrock_fallback.values()):
            assert target in bedrock_models

    def test_writes_still_target_the_real_config(self):
        """The fallback is read-only — save_config must never write the example."""
        source = Path(cfg.__file__).read_text(encoding="utf-8")
        assert "os.replace(tmp_path, _EXAMPLE_CONFIG_PATH)" not in source
        assert source.count("os.replace(tmp_path, _CONFIG_PATH)") == 2


class TestAzureApiVersionIsIgnored:
    def test_an_older_entry_still_loads_and_the_field_goes_on_save(self, tmp_path):
        """`api_version` is unused since the move to the v1 Responses API: an
        entry that still has it loads as before, and a save leaves it out."""
        import toml

        raw = {"azure_models": {"az": {
            "type": "llm", "endpoint": "https://x.openai.azure.com", "deployment": "d",
            "api_key": "k", "api_version": "2024-08-01-preview",
        }}}
        azure = cfg._build_config(raw)[4]
        assert azure["az"]["deployment"] == "d" and "api_version" not in azure["az"]

        path = tmp_path / "config.toml"
        path.write_text("")
        with patch.object(cfg, "_CONFIG_PATH", path), patch.object(cfg, "reload_config"):
            cfg.save_config({}, {}, {}, azure_models=raw["azure_models"])
        assert "api_version" not in toml.load(path)["azure_models"]["az"]


class TestBedrockIamCredentials:
    def test_iam_keys_survive_build_and_save(self, tmp_path):
        """aws_access_key_id / aws_secret_access_key load into BEDROCK_MODELS
        and an admin save writes them back (blank ones are left out)."""
        import toml

        raw = {"bedrock_models": {"br": {
            "type": "llm", "region": "ap-northeast-1", "model_id": "anthropic.x",
            "aws_access_key_id": "AKIA", "aws_secret_access_key": "s",
        }}}
        bedrock = cfg._build_config(raw)[6]
        assert bedrock["br"]["aws_access_key_id"] == "AKIA"
        assert bedrock["br"]["aws_secret_access_key"] == "s"

        path = tmp_path / "config.toml"
        path.write_text("")
        with patch.object(cfg, "_CONFIG_PATH", path), patch.object(cfg, "reload_config"):
            cfg.save_config({}, {}, {}, bedrock_models={
                **bedrock, "bearer": {"type": "llm", "model_id": "m", "api_key": "k",
                                      "aws_access_key_id": "", "aws_secret_access_key": ""},
            })
        saved = toml.load(path)["bedrock_models"]
        assert saved["br"]["aws_access_key_id"] == "AKIA"
        assert saved["br"]["aws_secret_access_key"] == "s"
        assert "aws_access_key_id" not in saved["bearer"]
        # No region set → none written, so BEDROCK_REGION keeps applying.
        assert "region" not in saved["bearer"]
        assert "region" not in cfg._build_config({"bedrock_models": {"b": {"model_id": "m"}}})[6]["b"]


class TestBedrockCredentialWarnings:
    """Credentials that can only end in a 403 are flagged at load time."""

    @staticmethod
    def _warnings(models, monkeypatch, env=None):
        from app.core.logger import logger

        for name in ("BEDROCK_AWS_ACCESS_KEY_ID", "BEDROCK_AWS_SECRET_ACCESS_KEY"):
            monkeypatch.delenv(name, raising=False)
        for name, value in (env or {}).items():
            monkeypatch.setenv(name, value)
        lines: list[str] = []
        sink_id = logger.add(lambda m: lines.append(m.record["message"]), level="WARNING")
        try:
            cfg._warn_bedrock_credentials(models)
        finally:
            logger.remove(sink_id)
        return lines

    def test_valid_setups_are_quiet(self, monkeypatch):
        models = {
            "key": {"model_id": "m", "api_key": "k"},
            "iam": {"model_id": "m", "aws_access_key_id": "AKIA", "aws_secret_access_key": "s"},
        }
        assert self._warnings(models, monkeypatch) == []
        shared = {"BEDROCK_AWS_ACCESS_KEY_ID": "AKIA", "BEDROCK_AWS_SECRET_ACCESS_KEY": "s"}
        assert self._warnings({"bare": {"model_id": "m", "api_key": ""}}, monkeypatch, shared) == []

    def test_model_without_any_credential(self, monkeypatch):
        lines = self._warnings({"bare": {"model_id": "m", "api_key": ""}}, monkeypatch)
        assert len(lines) == 1 and "[bedrock_models.bare] has no credentials" in lines[0]

    def test_half_pairs_and_no_secret_in_the_log(self, monkeypatch):
        lines = self._warnings(
            {"half": {"model_id": "m", "api_key": "k", "aws_access_key_id": "AKIAHALF"}},
            monkeypatch, {"BEDROCK_AWS_SECRET_ACCESS_KEY": "top-secret"},
        )
        assert any("BEDROCK_AWS_ACCESS_KEY_ID and BEDROCK_AWS_SECRET_ACCESS_KEY must both be set" in m for m in lines)
        assert any("[bedrock_models.half] needs both" in m for m in lines)
        assert not any("top-secret" in m or "AKIAHALF" in m for m in lines)
