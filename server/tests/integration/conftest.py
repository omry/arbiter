from __future__ import annotations

import os
import platform
import shutil
import socket
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import json
from pathlib import Path

import pytest

from arbiter_server import local_control
from arbiter_server.local_control import enrollment_request
from server.tests.unit.conftest import private_windows_test_parent, tmp_path


_MAX_START_ATTEMPTS = 3
_MAX_LOG_CHARS = 20_000
_GO_CLIENT_SMOKE_OUTDIR_ENV = "ARBITER_GO_CLIENT_SMOKE_OUTDIR"
_GO_CLIENT_SMOKE_REUSE_ENV = "ARBITER_GO_CLIENT_SMOKE_REUSE"
_BUILT_GO_CLIENT: Path | None = None


@dataclass(frozen=True)
class PluginAccount:
    plugin: str
    account: str


@dataclass
class RunningArbiterServer:
    config_dir: Path
    url: str
    process: subprocess.Popen[str]
    stdout_path: Path
    stderr_path: Path
    grants: tuple[str, ...] = ()
    stdout: str = ""
    stderr: str = ""

    def enroll(self, command: Path) -> None:
        """Enroll the client as a person does.

        The product ignores the enrollment until its API needs one.
        """
        directory = self.config_dir.parent / "client"
        root = self.config_dir.parent / "server" / "authority"
        directory.mkdir(mode=0o700)
        # The recovery file needs a private directory, like the one of the test.
        recovery = self.config_dir.parents[1] / f"{self.config_dir.parent.name}.json"
        local_control.request(root, "init", recovery, False)
        enrollment_request(root, "open", {})
        with socket.socket() as listener, ThreadPoolExecutor(1) as pool:
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            listener.settimeout(30)

            def approve() -> None:
                connection, _ = listener.accept()
                with connection, connection.makefile("rwb") as stream:
                    connection.settimeout(20)
                    shown = json.loads(stream.readline(1025))
                    (pending,) = enrollment_request(
                        root, "list", {"selector": shown["selector"]}
                    )["requests"]
                    exact = ("selector", "revision", "request_digest")
                    enrollment_request(
                        root,
                        "approve",
                        {
                            **{field: pending[field] for field in exact},
                            "psk": shown["secret"],
                            "grants": list(self.grants),
                        },
                    )
                    stream.write(b"true\n")
                    stream.flush()

            owner = pool.submit(approve)
            person = {
                "command": str(command),
                "directory": str(directory),
                "url": self.url,
                "control": listener.getsockname()[1],
                "recover": False,
                "identity": "",
            }
            result = subprocess.run(
                [
                    sys.executable,
                    str(Path(__file__).with_name("enrollment_terminal_driver.py")),
                ],
                input=json.dumps(person) + "\n",
                text=True,
                capture_output=True,
                timeout=65,
                creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0),
            )
            owner.result(timeout=35)
            assert result.returncode == 0, "the client did not enroll"

    def run_client(
        self,
        *args: str,
        command: Path,
        env: Mapping[str, str] | None = None,
        timeout: float = 10,
    ) -> subprocess.CompletedProcess[str]:
        if not (self.config_dir.parent / "client" / "enrolled" / "active").exists():
            self.enroll(command)
        client_env = os.environ.copy()
        client_env["ARBITER_URL"] = self.url
        if env is not None:
            client_env.update(env)
        return subprocess.run(
            [
                str(command),
                "--config-dir",
                str(self.config_dir.parent / "client"),
                *args,
            ],
            check=False,
            env=client_env,
            text=True,
            encoding="utf-8",
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
        )

    def stop(self) -> None:
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=5)
        self.refresh_output()

    def refresh_output(self) -> None:
        self.stdout = _read_log_tail(self.stdout_path)
        self.stderr = _read_log_tail(self.stderr_path)

    def diagnostics(self) -> str:
        self.refresh_output()
        return (
            f"stdout ({self.stdout_path}):\n{self.stdout}\n"
            f"stderr ({self.stderr_path}):\n{self.stderr}"
        )


class ArbiterServerStartError(RuntimeError):
    def __init__(self, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.retryable = retryable


class LocalArbiterServerFactory:
    def __init__(self, tmp_path: Path) -> None:
        self._tmp_path = tmp_path
        self._servers: list[RunningArbiterServer] = []

    def start(
        self,
        *,
        plugin_accounts: Sequence[PluginAccount] = (PluginAccount("smtp", "primary"),),
        env: Mapping[str, str] | None = None,
        overrides: Sequence[str] = (),
    ) -> RunningArbiterServer:
        config_dir = self._tmp_path / f"arbiter-server-{len(self._servers)}" / "conf"
        server_env = _server_env(plugin_accounts, env)
        _bootstrap_server_config(config_dir, plugin_accounts, env=server_env)
        last_error: ArbiterServerStartError | None = None
        for attempt in range(1, _MAX_START_ATTEMPTS + 1):
            server = self._start_process(
                config_dir=config_dir,
                server_env=server_env,
                overrides=overrides,
                attempt=attempt,
            )
            server.grants = tuple(f"{a.plugin}/{a.account}" for a in plugin_accounts)
            try:
                self._wait_until_ready(server)
            except ArbiterServerStartError as exc:
                last_error = exc
                server.stop()
                if exc.retryable and attempt < _MAX_START_ATTEMPTS:
                    continue
                pytest.fail(str(exc))
            self._servers.append(server)
            return server

        assert last_error is not None
        pytest.fail(str(last_error))

    def close(self) -> None:
        for server in reversed(self._servers):
            server.stop()

    def _start_process(
        self,
        *,
        config_dir: Path,
        server_env: Mapping[str, str],
        overrides: Sequence[str],
        attempt: int,
    ) -> RunningArbiterServer:
        port = _free_tcp_port()
        stdout_path = config_dir / f"server-{attempt}.stdout.log"
        stderr_path = config_dir / f"server-{attempt}.stderr.log"
        with (
            stdout_path.open("w", encoding="utf-8") as stdout_file,
            stderr_path.open("w", encoding="utf-8") as stderr_file,
        ):
            process = subprocess.Popen(
                [
                    str(_arbiter_server_command()),
                    "--config-dir",
                    str(config_dir),
                    "--unsafe-skip-runtime-permission-checks",
                    "serve",
                    "arbiter.server.bind.host=127.0.0.1",
                    f"arbiter.server.bind.port={port}",
                    f"arbiter.storage.server_data_dir={config_dir.parent / 'server'}",
                    f"arbiter.storage.plugin_data_dir={config_dir.parent / 'plugins'}",
                    *overrides,
                ],
                env=server_env,
                text=True,
                stdout=stdout_file,
                stderr=stderr_file,
            )
        return RunningArbiterServer(
            config_dir=config_dir,
            url=f"https://127.0.0.1:{port}",
            process=process,
            stdout_path=stdout_path,
            stderr_path=stderr_path,
        )

    def _wait_until_ready(self, server: RunningArbiterServer) -> None:
        deadline = time.monotonic() + 15
        last_error: str | None = None
        last_timeout: subprocess.TimeoutExpired | None = None
        while time.monotonic() < deadline:
            if server.process.poll() is not None:
                server.stop()
                raise ArbiterServerStartError(
                    "arbiter-server exited before it became ready\n"
                    f"{server.diagnostics()}",
                    retryable=_looks_like_address_in_use(server.stderr),
                )
            try:
                with urllib.request.urlopen(
                    f"{server.url}/_health_",
                    timeout=5,
                    context=ssl._create_unverified_context(),
                ) as response:
                    if response.status == 200:
                        return
                    last_error = f"HTTP {response.status}"
                last_timeout = None
            except urllib.error.URLError as exc:
                last_error = str(exc)
                time.sleep(0.25)
                continue
            except subprocess.TimeoutExpired as exc:
                last_timeout = exc
                time.sleep(0.25)
                continue
            time.sleep(0.25)

        server.stop()
        last_error_text = "" if last_error is None else f"{last_error}\n"
        last_timeout_text = "" if last_timeout is None else f"{last_timeout}\n"
        raise ArbiterServerStartError(
            "arbiter-server did not become ready\n"
            f"last client timeout:\n{last_timeout_text}"
            f"last health error:\n{last_error_text}"
            f"{server.diagnostics()}",
            retryable=_looks_like_address_in_use(server.stderr),
        )


@pytest.fixture
def local_arbiter_server_factory(
    tmp_path: Path, private_windows_test_parent: None
) -> Iterator[LocalArbiterServerFactory]:
    factory = LocalArbiterServerFactory(tmp_path)
    try:
        yield factory
    finally:
        factory.close()


def _arbiter_server_command() -> Path:
    command = os.environ.get("ARBITER_SERVER_COMMAND")
    if command:
        return Path(command)
    command_path = Path(sys.executable).with_name("arbiter-server")
    if os.name == "nt" and not command_path.exists():
        command_path = command_path.with_suffix(".exe")
    if not command_path.exists():
        raise AssertionError(f"arbiter-server console script not found: {command_path}")
    return command_path


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


def _current_go_target() -> tuple[str, str, str]:
    goos_by_platform = {
        "darwin": "darwin",
        "linux": "linux",
        "win32": "windows",
    }
    goarch_by_machine = {
        "amd64": "amd64",
        "x86_64": "amd64",
        "aarch64": "arm64",
        "arm64": "arm64",
    }
    try:
        goos = goos_by_platform[sys.platform]
        goarch = goarch_by_machine[platform.machine().lower()]
    except KeyError:
        pytest.skip(
            f"unsupported Go client smoke platform: "
            f"{sys.platform}/{platform.machine()}"
        )
    binary_name = "arbiter.exe" if goos == "windows" else "arbiter"
    return goos, goarch, binary_name


def _build_current_go_client() -> Path:
    global _BUILT_GO_CLIENT
    if _BUILT_GO_CLIENT is not None:
        return _BUILT_GO_CLIENT
    if shutil.which("go") is None:
        pytest.skip("go is not installed")
    goos, goarch, binary_name = _current_go_target()
    configured_outdir = os.environ.get(_GO_CLIENT_SMOKE_OUTDIR_ENV)
    if os.environ.get("CI") == "true" and not configured_outdir:
        pytest.skip(f"{_GO_CLIENT_SMOKE_OUTDIR_ENV} is required in CI")
    outdir = (
        Path(configured_outdir)
        if configured_outdir
        else Path(os.environ.get("TMPDIR", "/tmp")) / "arbiter-go-client-smoke"
    )
    if not outdir.is_absolute():
        outdir = _repo_root() / outdir
    binary = outdir / f"{goos}-{goarch}" / binary_name
    if os.environ.get(_GO_CLIENT_SMOKE_REUSE_ENV) == "1" and binary.exists():
        return binary

    env = os.environ.copy()
    go_cache = outdir / ".gocache"
    go_cache.mkdir(parents=True, exist_ok=True)
    env.setdefault("GOCACHE", str(go_cache))
    result = subprocess.run(
        [
            sys.executable,
            str(_repo_root() / "tools" / "build_go_client"),
            "--root",
            str(_repo_root()),
            "--outdir",
            str(outdir),
            "--target",
            f"{goos}-{goarch}",
            "--skip-generate",
        ],
        check=False,
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert result.returncode == 0, (
        f"go client build failed with exit code {result.returncode}\n"
        f"stdout:\n{result.stdout}\n"
        f"stderr:\n{result.stderr}"
    )
    assert binary.exists()
    _BUILT_GO_CLIENT = binary
    return binary


def _free_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _read_log_tail(path: Path) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return ""
    if len(text) <= _MAX_LOG_CHARS:
        return text
    return f"... truncated to last {_MAX_LOG_CHARS} chars ...\n{text[-_MAX_LOG_CHARS:]}"


def _looks_like_address_in_use(stderr: str) -> bool:
    lower = stderr.lower()
    return any(
        marker in lower
        for marker in (
            "address already in use",
            "eaddrinuse",
            "errno 98",
            "winerror 10048",
            "only one usage of each socket address",
        )
    )


def _run_arbiter_server(
    *args: str,
    env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(_arbiter_server_command()), *args],
        check=False,
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


def _bootstrap_server_config(
    config_dir: Path,
    plugin_accounts: Sequence[PluginAccount],
    *,
    env: Mapping[str, str],
) -> None:
    bootstrap = _run_arbiter_server(
        "--config-dir",
        str(config_dir),
        "bootstrap",
        "--server",
    )
    _assert_ok(bootstrap)
    for plugin_account in plugin_accounts:
        account = _run_arbiter_server(
            "--config-dir",
            str(config_dir),
            "bootstrap",
            "--plugin",
            plugin_account.plugin,
            "--account",
            plugin_account.account,
        )
        _assert_ok(account)
        activate = _run_arbiter_server(
            "--config-dir",
            str(config_dir),
            "config",
            "activate",
            "--plugin",
            plugin_account.plugin,
            "--account",
            plugin_account.account,
        )
        _assert_ok(activate)
    env_bootstrap = _run_arbiter_server(
        "--config-dir",
        str(config_dir),
        "env",
        "bootstrap",
        env=env,
    )
    _assert_ok(env_bootstrap)
    check = _run_arbiter_server(
        "--config-dir",
        str(config_dir),
        "config",
        "check",
        env=env,
    )
    _assert_ok(check)


def _server_env(
    plugin_accounts: Sequence[PluginAccount],
    env: Mapping[str, str] | None,
) -> dict[str, str]:
    server_env = os.environ.copy()
    for plugin_account in plugin_accounts:
        if plugin_account.plugin == "smtp":
            suffix = plugin_account.account.upper().replace("-", "_")
            if not suffix.endswith("_ACCOUNT"):
                suffix = f"{suffix}_ACCOUNT"
            server_env.setdefault(f"SMTP_{suffix}_USERNAME", "test-user")
            server_env.setdefault(f"SMTP_{suffix}_PASSWORD", "test-password")
    if env is not None:
        server_env.update(env)
    return server_env


def _assert_ok(result: subprocess.CompletedProcess[str]) -> None:
    assert result.returncode == 0, (
        f"command failed with exit code {result.returncode}\n"
        f"stdout:\n{result.stdout}\n"
        f"stderr:\n{result.stderr}"
    )
