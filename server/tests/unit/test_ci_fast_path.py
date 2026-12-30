from __future__ import annotations

from pathlib import Path
import subprocess
import sys

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
TOOL = ROOT / "tools/ci_needs_tests"
CODE = "server/code.py"
PAGE = "website/docs/page.md"


def _git(root: Path, *arguments: str) -> str:
    identity = ["-c", "user.name=test", "-c", "user.email=test@example.com"]
    return subprocess.run(
        ["git", *identity, *arguments],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _commit(root: Path, files: dict[str, str | None]) -> str:
    for name, content in files.items():
        path = root / name
        if content is None:
            path.unlink()
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
    _git(root, "add", "--all")
    _git(root, "commit", "--allow-empty", "--quiet", "--message", "change")
    return _git(root, "rev-parse", "HEAD")


def _answer(root: Path, base: str, head: str) -> str:
    return subprocess.run(
        [sys.executable, str(TOOL), base, head],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.fixture
def repository(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "--quiet")
    _commit(tmp_path, {CODE: "code\n" * 20, PAGE: "page\n"})
    return tmp_path


@pytest.mark.parametrize(
    ("files", "expected"),
    [
        ({PAGE: "new"}, "false"),
        ({PAGE: None}, "false"),
        (
            {
                (
                    'website/docs/ü "x".md'
                    if sys.platform != "win32"
                    else "website/ü.md"
                ): ""
            },
            "false",
        ),
        ({"examples/whatsapp-agent/run.sh": "new"}, "false"),
        ({PAGE: "new", CODE: "new"}, "true"),
        ({"website.md": "new"}, "true"),
        ({"examples/plugins/echo/x.py": "new"}, "true"),
        ({".github/workflows/ci.yml": "new"}, "true"),
        # A file that moves out of the code is a code change.
        ({CODE: None, "website/code.py": "code\n" * 20}, "true"),
        ({}, "true"),
    ],
)
def test_only_website_and_example_changes_skip_the_tests(
    repository: Path, files: dict[str, str | None], expected: str
) -> None:
    base = _git(repository, "rev-parse", "HEAD")
    assert _answer(repository, base, _commit(repository, files)) == expected


def test_a_push_of_several_commits_is_judged_as_a_whole(repository: Path) -> None:
    base = _git(repository, "rev-parse", "HEAD")
    _commit(repository, {CODE: "new"})
    head = _commit(repository, {PAGE: "new"})
    assert _answer(repository, base, head) == "true"


@pytest.mark.parametrize("base", ["0" * 40, "1" * 40, "HEAD^5", ""])
def test_unknown_changes_need_the_tests(repository: Path, base: str) -> None:
    assert _answer(repository, base, "HEAD") == "true"


def test_the_workflow_keeps_every_run_on_main_and_deploys_only_after_checks() -> None:
    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
    assert "github.ref == 'refs/heads/main' && github.sha" in (
        workflow["concurrency"]["group"]
    )
    jobs = workflow["jobs"]
    # An empty or missing answer must run the tests.
    assert "needs.changes.outputs.tests != 'false'" in jobs["tests"]["if"]
    deploy = jobs["deploy-website"]
    assert set(deploy["needs"]) == {"changes", "lint", "tests", "website"}
    for job in ("lint", "website"):
        assert f"needs.{job}.result == 'success'" in deploy["if"]
    assert (
        "needs.tests.result == 'skipped' && needs.changes.outputs.tests == 'false'"
        in deploy["if"]
    )
