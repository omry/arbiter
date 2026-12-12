from __future__ import annotations

from pathlib import Path

from omegaconf import OmegaConf
import pytest

from arbiter_server.config import config_for_display, display_config_yaml
from arbiter_server.main import (
    _compose_config_for_env_command,
    _configured_env_file,
    _plugin_data_root,
    _server_data_root,
    _server_tls_configured_files,
    compose_config,
)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_directory_resolvers_follow_selected_config_across_moves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    deployment = tmp_path / "deployment"
    config = deployment / "settings"
    _write(
        config / "profiles" / "main.yaml",
        """# @package _global_
defaults:
  - /arbiter_app_config_schema
  - /tls@arbiter.server.tls: local
  - _self_
arbiter:
  storage:
    server_data_dir: ${arbiter.root:}/state
    plugin_data_dir: ${arbiter.config_dir:}/local
""",
    )
    _write(
        config / "tls" / "local.yaml",
        """source: CERT_FILES
cert_file: ${arbiter.root:}/certs/server.crt
key_file: ${arbiter.config_dir:}/server.key
""",
    )
    _write(deployment / "certs" / "server.crt", "certificate")
    _write(config / "server.key", "key")
    (config / "server.key").chmod(0o600)
    first = compose_config(config_dir=config, config_name="profiles/main")
    moved = deployment.rename(tmp_path / "moved")
    second = compose_config(config_dir=moved / "settings", config_name="profiles/main")

    assert _server_tls_configured_files(second) == (
        moved / "certs" / "server.crt",
        moved / "settings" / "server.key",
    )
    for cfg, root in ((first, deployment), (second, moved)):
        assert _server_data_root(cfg.arbiter.storage) == root / "state"
        assert _plugin_data_root(cfg.arbiter.storage) == root / "settings" / "local"


def test_packaged_group_uses_the_operators_directories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    package = tmp_path / "packages" / "path_test_configs"
    _write(package / "__init__.py", "")
    _write(
        package / "profiles" / "local.yaml",
        "state: ${arbiter.root:}/state\nlocal: ${arbiter.config_dir:}/local\n",
    )
    monkeypatch.syspath_prepend(str(package.parent))
    config = tmp_path / "deployment" / "conf"
    _write(
        config / "main.yaml",
        """defaults:
  - arbiter_app_config_schema
  - profiles@arbiter.etc: local
  - _self_
hydra:
  searchpath: ['pkg://path_test_configs']
""",
    )
    cfg = compose_config(config_dir=config, config_name="main")
    assert Path(cfg.arbiter.etc.state) == config.parent / "state"
    assert Path(cfg.arbiter.etc.local) == config / "local"


def test_reused_mapping_and_secrets_stay_lazy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "literal${missing}" / "conf"
    _write(
        config / "main.yaml",
        """arbiter:
  etc:
    paths:
      server_data_dir: ${arbiter.root:}/${oc.env:ARBITER_TEST_STATE}
      plugin_data_dir: ${arbiter.config_dir:}/plugins
    token: ${secret_file:${arbiter.root:}/token}
  storage: ${arbiter.etc.paths}
""",
    )
    monkeypatch.delenv("ARBITER_TEST_STATE", raising=False)
    cfg = compose_config(config_dir=config, config_name="main")
    with config_for_display(cfg) as display:
        assert "${arbiter.root:}" in display_config_yaml(display, resolve=False)
        rendered = display_config_yaml(display, resolve=True)
        assert "token: <REDACTED>" in rendered
        assert Path(display.arbiter.storage.plugin_data_dir) == config / "plugins"
    _write(config.parent / "token", "synthetic-value\n")
    assert cfg.arbiter.etc.token == "synthetic-value"
    for name in ("one", "two"):
        monkeypatch.setenv("ARBITER_TEST_STATE", name)
        assert _server_data_root(cfg.arbiter.storage) == config.parent / name
    assert OmegaConf.is_interpolation(cfg.arbiter, "storage")


def test_env_file_uses_directory_resolvers_before_composition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "settings"
    _write(
        config / "main.yaml",
        """arbiter:
  env_file: ${arbiter.root:}/local.env
  etc:
    value: ${oc.env:ARBITER_TEST_ENV_FILE}
    local: ${arbiter.config_dir:}
""",
    )
    env = tmp_path / "local.env"
    _write(env, "ARBITER_TEST_ENV_FILE=loaded\n")
    monkeypatch.delenv("ARBITER_TEST_ENV_FILE", raising=False)
    assert _configured_env_file(config_dir=config, config_name="main") == env
    _, selected, env_cfg, references = _compose_config_for_env_command(
        config_dir=str(config), config_name="main", overrides=[]
    )
    assert selected == env
    assert env_cfg.arbiter.etc.local == str(config)
    assert "ARBITER_TEST_ENV_FILE" in references
    cfg = compose_config(config_dir=config, config_name="main")
    assert cfg.arbiter.etc.value == "loaded"


def test_bare_paths_keep_their_existing_bases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "settings"
    monkeypatch.chdir(tmp_path)
    _write(
        config / "main.yaml",
        """arbiter:
  env_file: local.env
  storage:
    server_data_dir: state
    plugin_data_dir: plugins
  etc:
    value: ${secret_file:token}
    literal: '@/unchanged'
""",
    )
    _write(config / "local.env", "")
    _write(tmp_path / "token", "from-cwd")
    cfg = compose_config(
        config_dir=config,
        config_name="main",
        overrides=["arbiter.storage.plugin_data_dir=${arbiter.config_dir:}/override"],
    )
    assert cfg.arbiter.env_file == "local.env"
    assert _server_data_root(cfg.arbiter.storage) == tmp_path / "state"
    assert _plugin_data_root(cfg.arbiter.storage) == config / "override"
    assert cfg.arbiter.etc.value == "from-cwd"
    assert cfg.arbiter.etc.literal == "@/unchanged"
