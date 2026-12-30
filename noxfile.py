from __future__ import annotations

import platform
from pathlib import Path

import nox


nox.options.sessions = ["unit", "lint"]

SERVER_PYPROJECT = nox.project.load_toml("server/pyproject.toml")

BLACK_TARGETS = [
    "client/hatch_build.py",
    "server/src",
    "server/tests",
    "plugins/smtp/src",
    "plugins/smtp/tests",
    "plugins/imap/src",
    "plugins/imap/tests",
    "plugins/whatsapp/src",
    "plugins/whatsapp/tests",
    "examples/plugins/echo/src",
    "examples/plugins/echo/tests",
    "examples/whatsapp-agent",
    "noxfile.py",
    "skill/arbiter_skill_build.py",
    "tools/bump_release_version",
    "tools/build_release_dists",
    "tools/ci_needs_tests",
    "tools/extract_release_notes",
    "tools/plan_pypi_publish",
    "tools/release_packages.py",
    "tools/sl_precommit_lint",
    "tools/smoke_release_install",
    "tools/upgrade_release_line",
]
TEST_TARGETS = [
    "server/tests",
    "plugins/smtp/tests",
    "plugins/imap/tests",
    "examples/plugins/echo/tests",
]
UNIT_TEST_TARGETS = [
    "server/tests/unit",
    "plugins/smtp/tests/unit",
    "plugins/imap/tests/unit",
    "plugins/whatsapp/tests/unit",
    "examples/plugins/echo/tests",
]
SERVER_INTEGRATION_TEST_TARGETS = ["server/tests/integration"]
WHATSAPP_TESTS = Path("plugins/whatsapp/tests")
PLUGIN_INTEGRATION_TEST_TARGETS = [
    str(path)
    for path in sorted(Path("plugins").glob("*/tests/integration"))
    if path.is_dir() and path.parent != WHATSAPP_TESTS
]
INTEGRATION_TEST_TARGETS = [
    *SERVER_INTEGRATION_TEST_TARGETS,
    *PLUGIN_INTEGRATION_TEST_TARGETS,
]
SUPPORTED_PYTHONS = nox.project.python_versions(SERVER_PYPROJECT)
PYREFLY_TARGETS = [
    "client/hatch_build.py",
    "server/src",
    "server/tests",
    "plugins/smtp/src",
    "plugins/smtp/tests",
    "plugins/imap/src",
    "plugins/imap/tests",
    "plugins/whatsapp/src",
    "plugins/whatsapp/tests",
    "examples/plugins/echo/src",
    "examples/plugins/echo/tests",
    "examples/whatsapp-agent",
    "noxfile.py",
    "skill/arbiter_skill_build.py",
    "tools/bump_release_version",
    "tools/build_release_dists",
    "tools/release_packages.py",
    "tools/smoke_release_install",
]


def install_project(session: nox.Session, *, whatsapp: bool = True) -> None:
    session.install(
        "aiosmtpd>=1.4.6,<2.0",
        "black>=25.0,<26.0",
        "build>=1.2,<2.0",
        "editables>=0.5,<1.0",
        "hatchling>=1.24,<2.0",
        "nox>=2024.10,<2026.0",
        "pyrefly>=0.39,<0.40",
        "Pillow>=12,<14",
        "pytest>=7.4,<9.0",
        "setuptools>=68",
        "wheel",
    )
    session.install("-e", "server[tui]")
    session.install("-e", "plugins/smtp")
    session.install("-e", "plugins/imap")
    if whatsapp:
        session.install("-e", "plugins/whatsapp")


@nox.session(name="whatsapp-installed")
def whatsapp_installed(session: nox.Session) -> None:
    """Run the real entry points without editable installs or pytest source paths."""
    session.install(
        "./server",
        "./plugins/imap",
        "./plugins/smtp",
        "./plugins/whatsapp",
        "pytest>=7.4,<9",
    )
    session.run("python", "-m", "pip", "check")
    session.run(
        "python",
        "-m",
        "pytest",
        "-o",
        "pythonpath=",
        *(session.posargs or [str(WHATSAPP_TESTS / "integration")]),
        env={"PYTHONPATH": ""},
    )


def install_reploy_if_supported(session: nox.Session) -> None:
    if platform.system() == "Linux":
        session.install("reploy==0.8.0.dev2")


def selects_whatsapp(session: nox.Session) -> bool:
    # The release matrix supplies a plugin test directory as a pytest argument.
    return any(
        Path(arg.split("::", 1)[0]).is_relative_to(WHATSAPP_TESTS)
        for arg in session.posargs
    )


@nox.session
def unit(session: nox.Session) -> None:
    install_project(session)
    session.run("pytest", *(session.posargs or UNIT_TEST_TARGETS))


@nox.session
def integration(session: nox.Session) -> None:
    if selects_whatsapp(session):
        session.notify("whatsapp-installed", posargs=session.posargs)
        return
    # Server CLI integration asserts the exact two-plugin mail installation.
    install_project(session, whatsapp=False)
    install_reploy_if_supported(session)
    session.run("pytest", *(session.posargs or INTEGRATION_TEST_TARGETS))
    if not session.posargs:
        session.notify("whatsapp-installed")


@nox.session(name="server-integration")
def server_integration(session: nox.Session) -> None:
    install_project(session, whatsapp=False)
    install_reploy_if_supported(session)
    session.run("pytest", *(session.posargs or SERVER_INTEGRATION_TEST_TARGETS))


@nox.session
def tests(session: nox.Session) -> None:
    if selects_whatsapp(session):
        session.notify("whatsapp-installed", posargs=session.posargs)
        return
    install_project(session, whatsapp=False)
    session.run("pytest", *(session.posargs or TEST_TARGETS))
    if not session.posargs:
        session.notify("whatsapp-installed", posargs=[str(WHATSAPP_TESTS)])


@nox.session(
    python=SUPPORTED_PYTHONS,
    download_python="auto",
)
def compat(session: nox.Session) -> None:
    install_project(session)
    session.run("pytest", *(session.posargs or UNIT_TEST_TARGETS))


@nox.session
def lint(session: nox.Session) -> None:
    install_project(session)
    session.run(
        "black",
        "--check",
        "--target-version",
        "py311",
        "--workers",
        "1",
        *BLACK_TARGETS,
    )
    session.run("pyrefly", "check", "--config", "pyrefly.toml", *PYREFLY_TARGETS)


@nox.session(name="lint-fix")
def lint_fix(session: nox.Session) -> None:
    install_project(session)
    session.run(
        "black",
        "--target-version",
        "py311",
        "--workers",
        "1",
        *(session.posargs or BLACK_TARGETS),
    )
    session.notify("lint")
