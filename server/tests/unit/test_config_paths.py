from __future__ import annotations

from pathlib import Path, PureWindowsPath
import shutil

from omegaconf import OmegaConf
import pytest

from arbiter_server.config import config_for_display, display_config_yaml
from arbiter_server.config_paths import resolve_config_path
from arbiter_server import config_paths
from arbiter_server.main import (
    _compose_config_for_env_command,
    _configure_default_env_file,
    _plugin_data_root,
    _server_data_root,
    _server_tls_configured_files,
    _server_tls_self_signed_files,
    collect_env_references,
    compose_config,
    main,
)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.mark.parametrize("moved", [False, True])
def test_paths_use_selected_config_directory_across_composition_and_moves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moved: bool
) -> None:
    config = tmp_path / "deployment" / "conf"
    _write(
        config / "root.yaml",
        "defaults:\n"
        "  - arbiter_app_config_schema\n"
        "  - profiles@_global_: local\n"
        "  - _self_\n"
        "arbiter:\n"
        "  storage:\n"
        "    server_data_dir: ../state\n"
        "  etc:\n"
        "    url: https://example.test/path\n"
        "    ordinary_file: unchanged.txt\n",
    )
    _write(
        config / "profiles" / "local.yaml",
        "arbiter:\n"
        "  server:\n"
        "    tls:\n"
        "      source: CERT_FILES\n"
        "      cert_file: cert.pem\n"
        "      key_file: key.pem\n"
        "  storage:\n"
        "    server_data_dir: discarded\n"
        "    plugin_data_dir: ../plugins\n",
    )
    _write(config / "cert.pem", "configured certificate")
    _write(config / "key.pem", "configured key")
    (config / "key.pem").chmod(0o600)
    if moved:
        shutil.move(str(config.parent), str(tmp_path / "relocated"))
        config = tmp_path / "relocated" / "conf"
    work = tmp_path / "unrelated"
    _write(work / "cert.pem", "wrong certificate")
    monkeypatch.chdir(work)

    cfg = compose_config(config_dir=config, config_name="root")

    files = (config / "cert.pem", config / "key.pem")
    assert _server_tls_configured_files(cfg) == files
    assert _server_tls_self_signed_files(cfg) == files
    assert _server_data_root(cfg.arbiter.storage) == config.parent / "state"
    assert _plugin_data_root(cfg.arbiter.storage) == config.parent / "plugins"
    assert cfg.arbiter.etc.url == "https://example.test/path"
    assert cfg.arbiter.etc.ordinary_file == "unchanged.txt"


def test_group_override_and_external_search_path_use_selected_config_directory(
    tmp_path: Path,
) -> None:
    config = tmp_path / "config"
    external = tmp_path / "external"
    _write(
        config / "root.yaml",
        "defaults:\n"
        "  - arbiter_app_config_schema\n"
        "  - profiles@arbiter.storage: first\n"
        "  - _self_\n"
        "hydra:\n"
        f"  searchpath: ['file://{external}']\n",
    )
    _write(config / "profiles" / "first.yaml", "server_data_dir: first-state\n")
    _write(external / "profiles" / "second.yaml", "server_data_dir: second-state\n")

    first = compose_config(config_dir=config, config_name="root")
    second = compose_config(
        config_dir=config,
        config_name="root",
        overrides=["profiles@arbiter.storage=second"],
    )

    assert _server_data_root(first.arbiter.storage) == config / "first-state"
    assert _server_data_root(second.arbiter.storage) == config / "second-state"


def test_interpolated_paths_stay_lazy_and_keep_absolute_and_null_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "config"
    _write(
        config / "root.yaml",
        "defaults:\n"
        "  - arbiter_app_config_schema\n"
        "  - _self_\n"
        "arbiter:\n"
        "  server:\n"
        "    tls:\n"
        "      cert_file: ${oc.env:ARBITER_PATH_TEST_CERT}\n"
        "      key_file: ${oc.env:ARBITER_PATH_TEST_KEY,null}\n"
        "  storage:\n"
        "    server_data_dir: ${arbiter.etc.directory}/state\n"
        "    plugin_data_dir: ${oc.env:ARBITER_PATH_TEST_PLUGINS}\n"
        "  etc:\n"
        "    directory: relative\n",
    )
    for name in ("CERT", "KEY", "PLUGINS"):
        monkeypatch.delenv("ARBITER_PATH_TEST_" + name, raising=False)
    cfg = compose_config(config_dir=config, config_name="root")
    # Composition and display must not read missing environment secrets.
    with config_for_display(cfg) as display:
        assert "<REDACTED>" in display_config_yaml(display, resolve=True)
    monkeypatch.setenv("ARBITER_PATH_TEST_CERT", "cert.pem")
    monkeypatch.setenv("ARBITER_PATH_TEST_PLUGINS", str(tmp_path / "absolute"))
    assert cfg.arbiter.server.tls.cert_file == str(config / "cert.pem")
    assert cfg.arbiter.server.tls.key_file is None
    assert cfg.arbiter.storage.plugin_data_dir == str(tmp_path / "absolute")
    assert cfg.arbiter.storage.server_data_dir == str(config / "relative" / "state")
    monkeypatch.setenv("ARBITER_PATH_TEST_CERT", str(tmp_path / "absolute.pem"))
    assert cfg.arbiter.server.tls.cert_file == str(tmp_path / "absolute.pem")


def test_secret_file_arguments_use_selected_config_directory_and_remain_redacted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "config"
    source = config / "profiles"
    _write(
        config / "root.yaml",
        "defaults:\n"
        "  - arbiter_app_config_schema\n"
        "  - profiles@arbiter.etc: local\n"
        "  - _self_\n",
    )
    _write(
        source / "local.yaml",
        "plain: ${secret_file:token}\n"
        "quoted: ${secret_file:'token, copy'}\n"
        "nested: ${secret_file:${secret_file:filename}}\n"
        "environment: ${secret_file:${oc.env:ARBITER_SECRET_TEST_PATH}}\n"
        "multiple: '${secret_file:token} / ${secret_file:token}'\n"
        "items:\n"
        "  - value: ${secret_file:token}\n"
        "escaped: '\\${secret_file:missing}'\n",
    )
    monkeypatch.delenv("ARBITER_SECRET_TEST_PATH", raising=False)
    cfg = compose_config(config_dir=config, config_name="root")
    # No secret files exist yet. Pure composition must still succeed.
    with config_for_display(cfg) as display:
        rendered = display_config_yaml(display, resolve=True)
    assert "<REDACTED>" in rendered
    assert "synthetic-secret" not in rendered
    _write(config / "token", "synthetic-secret\n")
    _write(config / "token, copy", "quoted-secret\n")
    _write(config / "filename", "token\n")
    _write(tmp_path / "token", "wrong-secret\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ARBITER_SECRET_TEST_PATH", "token")
    assert cfg.arbiter.etc.plain == "synthetic-secret"
    assert cfg.arbiter.etc.quoted == "quoted-secret"
    assert cfg.arbiter.etc.nested == "synthetic-secret"
    assert cfg.arbiter.etc.environment == "synthetic-secret"
    assert cfg.arbiter.etc.multiple == "synthetic-secret / synthetic-secret"
    assert cfg.arbiter.etc["items"][0].value == "synthetic-secret"
    assert cfg.arbiter.etc.escaped == "${secret_file:missing}"


def test_nested_root_env_file_and_env_commands_use_selected_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(tmp_path / "local.env", "ARBITER_PATH_ENV_TEST=loaded\n")
    _write(
        tmp_path / "profiles" / "root.yaml",
        "# @package _global_\n"
        "defaults:\n"
        "  - /arbiter_app_config_schema\n"
        "  - _self_\n"
        "arbiter:\n"
        "  env_file: local.env\n"
        "  storage:\n"
        "    server_data_dir: state\n"
        "  etc:\n"
        "    value: ${oc.env:ARBITER_PATH_ENV_TEST}\n",
    )
    monkeypatch.delenv("ARBITER_PATH_ENV_TEST", raising=False)
    cfg = compose_config(config_dir=tmp_path, config_name="profiles/root")
    assert cfg.arbiter.etc.value == "loaded"
    assert cfg.arbiter.env_file == str(tmp_path / "local.env")
    _, env, env_cfg, references = _compose_config_for_env_command(
        config_dir=str(tmp_path), config_name="profiles/root", overrides=[]
    )
    assert env == tmp_path / "local.env"
    assert env_cfg.arbiter.storage.server_data_dir == str(tmp_path / "state")
    assert "ARBITER_PATH_ENV_TEST" in references


def test_cli_value_overrides_keep_working_directory_semantics(tmp_path: Path) -> None:
    _write(
        tmp_path / "root.yaml",
        "defaults:\n  - arbiter_app_config_schema\n  - _self_\n"
        "arbiter:\n  storage:\n    server_data_dir: yaml-state\n",
    )
    cfg = compose_config(
        config_dir=tmp_path,
        config_name="root",
        overrides=["arbiter.storage.server_data_dir=cli-state"],
    )
    assert cfg.arbiter.storage.server_data_dir == "cli-state"
    assert _server_data_root(cfg.arbiter.storage) == Path.cwd() / "cli-state"
    assert (
        OmegaConf.select(cfg, "arbiter.server.public.base_url")
        == "https://127.0.0.1:8075"
    )
    _write(
        tmp_path / "root.yaml",
        "defaults:\n  - arbiter_app_config_schema\n  - _self_\n"
        "arbiter:\n  storage:\n    server_data_dir: yaml-state\n"
        "    plugin_data_dir: yaml-plugins\n",
    )
    cfg = compose_config(
        config_dir=tmp_path,
        config_name="root",
        overrides=["arbiter.storage={server_data_dir:cli-state}"],
    )
    assert cfg.arbiter.storage.server_data_dir == "cli-state"
    assert cfg.arbiter.storage.plugin_data_dir == str(tmp_path / "yaml-plugins")


def test_nested_root_env_bootstrap_uses_the_same_base_as_composition(
    tmp_path: Path,
) -> None:
    _write(
        tmp_path / "profiles" / "root.yaml",
        "# @package _global_\n"
        "defaults:\n  - /arbiter_app_config_schema\n  - _self_\n"
        "arbiter:\n  etc: {}\n",
    )
    env_file = _configure_default_env_file(
        config_dir=tmp_path, config_name="profiles/root"
    )
    assert env_file == tmp_path.parent / ".arbiter.env"
    _write(env_file, "")
    cfg = compose_config(config_dir=tmp_path, config_name="profiles/root")
    assert Path(cfg.arbiter.env_file).resolve() == env_file


@pytest.mark.parametrize(
    "dirname", ["שלום, config", r"back\slash", "literal${missing}"]
)
def test_source_paths_keep_their_literal_filesystem_spelling(
    tmp_path: Path,
    dirname: str,
) -> None:
    config = tmp_path / dirname
    _write(
        config / "root.yaml",
        "defaults:\n  - arbiter_app_config_schema\n  - _self_\n"
        "arbiter:\n"
        "  storage:\n"
        "    server_data_dir: state\n"
        "    plugin_data_dir: ${oc.env:ARBITER_UNSET_UNICODE_PATH,'נתונים'}/state\n"
        "  etc:\n"
        "    value: ${secret_file:'סוד'}\n",
    )
    _write(config / "סוד", "synthetic-secret")
    cfg = compose_config(config_dir=config, config_name="root")
    assert cfg.arbiter.storage.server_data_dir == str(config / "state")
    assert cfg.arbiter.storage.plugin_data_dir == str(config / "נתונים" / "state")
    assert cfg.arbiter.etc.value == "synthetic-secret"


def test_bound_environment_defaults_survive_env_check_and_bootstrap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    name = "ARBITER_CONFIG_PATH_DEFAULT_TEST"
    monkeypatch.delenv(name, raising=False)
    _write(
        tmp_path / "root.yaml",
        "defaults:\n  - arbiter_app_config_schema\n  - _self_\n"
        "arbiter:\n  env_file: local.env\n  storage:\n"
        f"    server_data_dir: ${{oc.env:{name},state}}\n",
    )
    _write(tmp_path / "local.env", "")
    cfg = compose_config(config_dir=tmp_path, config_name="root")
    assert collect_env_references(cfg)[name].default == "state"
    args = ["--config-dir", str(tmp_path), "--config-name", "root", "env"]
    assert main([*args, "check"]) == 0
    assert main([*args, "bootstrap"]) == 0
    env = (tmp_path / "local.env").read_text(encoding="utf-8")
    assert f"# {name}=state\n" in env
    assert f"\n{name}=" not in env
    cfg = compose_config(config_dir=tmp_path, config_name="root")
    assert cfg.arbiter.storage.server_data_dir == str(tmp_path / "state")
    assert "missing required" not in capsys.readouterr().err


@pytest.mark.parametrize("directory", ["conf", "custom-settings"])
@pytest.mark.parametrize("moved", [False, True])
def test_deployment_paths_use_parent_of_selected_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, directory: str, moved: bool
) -> None:
    deployment = tmp_path / "deployment"
    config = deployment / directory
    _write(
        config / "root.yaml",
        "defaults:\n  - arbiter_app_config_schema\n  - _self_\n"
        "arbiter:\n"
        "  env_file: '@/secrets/local.env'\n"
        "  server:\n    tls:\n"
        "      cert_file: '@/certs/server.crt'\n"
        "      key_file: ${oc.env:ARBITER_ROOT_PATH_KEY}\n"
        "  storage:\n"
        "    server_data_dir: '@/data/server'\n"
        "    plugin_data_dir: ${oc.env:ARBITER_ROOT_PATH_DATA,'@/data/plugins'}\n"
        "  etc:\n"
        "    token: ${secret_file:'@/secrets/token'}\n"
        "    ordinary_file: '@/unchanged.txt'\n",
    )
    _write(
        deployment / "secrets" / "local.env",
        "ARBITER_ROOT_PATH_KEY=@/certs/server.key\n",
    )
    _write(deployment / "secrets" / "token", "synthetic-root-secret\n")
    _write(deployment / "certs" / "server.crt", "configured certificate")
    _write(deployment / "certs" / "server.key", "configured key")
    (deployment / "certs" / "server.key").chmod(0o600)
    if moved:
        shutil.move(str(deployment), str(tmp_path / "relocated"))
        deployment = tmp_path / "relocated"
        config = deployment / directory
    monkeypatch.delenv("ARBITER_ROOT_PATH_KEY", raising=False)
    monkeypatch.delenv("ARBITER_ROOT_PATH_DATA", raising=False)
    monkeypatch.chdir(tmp_path)
    cfg = compose_config(config_dir=config, config_name="root")
    assert _server_tls_configured_files(cfg) == (
        deployment / "certs" / "server.crt",
        deployment / "certs" / "server.key",
    )
    assert _server_data_root(cfg.arbiter.storage) == deployment / "data" / "server"
    assert _plugin_data_root(cfg.arbiter.storage) == deployment / "data" / "plugins"
    assert Path(cfg.arbiter.env_file) == deployment / "secrets" / "local.env"
    assert cfg.arbiter.etc.token == "synthetic-root-secret"
    assert cfg.arbiter.etc.ordinary_file == "@/unchanged.txt"
    _, env, env_cfg, _ = _compose_config_for_env_command(
        config_dir=str(config), config_name="root", overrides=[]
    )
    assert env == deployment / "secrets" / "local.env"
    assert env_cfg.arbiter.storage.server_data_dir == str(
        deployment / "data" / "server"
    )


def test_packaged_config_uses_operator_directory_and_deployment_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    package = tmp_path / "packages" / "path_test_configs"
    _write(package / "__init__.py", "")
    _write(
        package / "profiles" / "local.yaml",
        "server_data_dir: state\nplugin_data_dir: '@/plugins'\n",
    )
    monkeypatch.syspath_prepend(str(package.parent))
    config = tmp_path / "deployment" / "conf"
    _write(
        config / "root.yaml",
        "defaults:\n"
        "  - arbiter_app_config_schema\n"
        "  - profiles@arbiter.storage: local\n"
        "  - _self_\n"
        "hydra:\n  searchpath: ['pkg://path_test_configs']\n",
    )
    cfg = compose_config(config_dir=config, config_name="root")
    assert cfg.arbiter.storage.server_data_dir == str(config / "state")
    assert cfg.arbiter.storage.plugin_data_dir == str(config.parent / "plugins")


def test_cli_dictionary_and_secret_overrides_keep_cwd_but_support_root_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "deployment" / "conf"
    work = tmp_path / "work"
    _write(
        config / "root.yaml", "defaults:\n  - arbiter_app_config_schema\n  - _self_\n"
    )
    _write(work / "token", "working-directory-secret")
    _write(config.parent / "token", "deployment-root-secret")
    monkeypatch.chdir(work)
    cfg = compose_config(
        config_dir=config,
        config_name="root",
        overrides=[
            "arbiter.storage={server_data_dir:cli-state,plugin_data_dir:@/plugins}",
            "+arbiter.etc.plain=${secret_file:token}",
            "+arbiter.etc.root=${secret_file:'@/token'}",
        ],
    )
    assert cfg.arbiter.storage.server_data_dir == "cli-state"
    assert _server_data_root(cfg.arbiter.storage) == work / "cli-state"
    assert cfg.arbiter.storage.plugin_data_dir == str(config.parent / "plugins")
    assert cfg.arbiter.etc.plain == "working-directory-secret"
    assert cfg.arbiter.etc.root == "deployment-root-secret"


def test_composed_configs_keep_independent_bases(tmp_path: Path) -> None:
    configs = [tmp_path / name / "conf" for name in ("first", "second")]
    for config in configs:
        _write(
            config / "root.yaml",
            "defaults:\n  - arbiter_app_config_schema\n  - _self_\n"
            "arbiter:\n  storage:\n    server_data_dir: ${oc.env:ARBITER_UNUSED_ROOT_TEST,'@/state'}\n",
        )
    first, second = [
        compose_config(config_dir=config, config_name="root") for config in configs
    ]
    assert first.arbiter.storage.server_data_dir == str(configs[0].parent / "state")
    assert second.arbiter.storage.server_data_dir == str(configs[1].parent / "state")


def test_cli_secret_overrides_remain_lazy_during_composition(tmp_path: Path) -> None:
    _write(
        tmp_path / "root.yaml",
        "defaults:\n  - arbiter_app_config_schema\n  - _self_\n",
    )
    cfg = compose_config(
        config_dir=tmp_path,
        config_name="root",
        overrides=["+arbiter.etc.token=${secret_file:'@/not-created-yet'}"],
    )
    with config_for_display(cfg) as display:
        assert "<REDACTED>" in display_config_yaml(display, resolve=True)


def test_root_marker_cannot_hide_an_absolute_suffix(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="after @/"):
        resolve_config_path(str(tmp_path), "@//absolute")


@pytest.mark.parametrize(
    "value",
    [
        "@//absolute",
        r"@/\absolute",
        "@/C:/absolute",
        "@/C:relative",
        "@//host/share/file",
    ],
)
def test_root_marker_rejects_windows_roots_and_drives_on_every_host(
    value: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config_paths, "Path", PureWindowsPath)
    with pytest.raises(ValueError, match="after @/"):
        resolve_config_path("C:/deployment/conf", value)
    assert resolve_config_path("C:/deployment/conf", "@/certs/server.crt") == str(
        PureWindowsPath("C:/deployment/certs/server.crt")
    )
