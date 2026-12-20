from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[3]


def test_python_support_matches_packages_and_test_matrices() -> None:
    supported = {"3.11", "3.12", "3.13", "3.14", "3.15"}
    projects = [
        ROOT / "server/pyproject.toml",
        ROOT / "client/pyproject.toml",
        ROOT / "skill/pyproject.toml",
        ROOT / "meta/arbiter-suite/pyproject.toml",
        *sorted((ROOT / "plugins").glob("*/pyproject.toml")),
    ]
    for metadata in projects:
        project = tomllib.loads(metadata.read_text(encoding="utf-8"))["project"]
        assert project["requires-python"] == ">=3.11,<3.16", metadata
        prefix = "Programming Language :: Python :: 3."
        versions = {
            tag.split()[-1] for tag in project["classifiers"] if tag.startswith(prefix)
        }
        assert versions == supported, metadata

    for name, job in (("ci.yml", "tests"), ("publish.yml", "platform-tests")):
        workflow = yaml.safe_load((ROOT / ".github/workflows" / name).read_text())
        rows = workflow["jobs"][job]["strategy"]["matrix"]["include"]
        assert {row["python_version"] for row in rows} == supported, name
        for row in rows:
            if not row.get("platform_id"):
                assert row["nox_session"] == f"compat-{row['python_version']}", name


def _approved_reusable_workflow(reference: str, filename: str) -> bool:
    approved_callers = {
        "dependency-audit.yml": (
            "hydra-ecosystem/github-actions/.github/workflows/node-maintenance.yml@v2"
        ),
        "dependency-repair.yml": (
            "hydra-ecosystem/github-actions/.github/workflows/node-repair.yml@v2"
        ),
    }
    if reference == approved_callers.get(filename):
        return True
    return (
        re.fullmatch(
            r"[\w-]+/[\w.-]+/\.github/workflows/[\w.-]+\.ya?ml@[0-9a-f]{40}",
            reference,
        )
        is not None
    )


def test_external_workflow_actions_follow_reference_policy() -> None:
    for path in (ROOT / ".github" / "workflows").glob("*.yml"):
        for line in path.read_text().splitlines():
            if "uses:" not in line:
                continue
            reference = line.split("uses:", 1)[1].strip()
            if reference.startswith("./"):
                continue
            if "/.github/workflows/" in reference:
                assert _approved_reusable_workflow(reference, path.name), (path, line)
            else:
                assert re.fullmatch(
                    r"[\w-]+/[\w./-]+@[0-9a-f]{40} # v\d+\.\d+\.\d+", reference
                ), (path, line)


def test_release_jobs_install_hashed_binary_toolchain_and_disable_build_isolation() -> (
    None
):
    for name in ("prepare-release.yml", "publish.yml"):
        workflow = yaml.safe_load((ROOT / ".github" / "workflows" / name).read_text())
        for job in workflow["jobs"].values():
            steps = job.get("steps", [])
            installed_lock = False
            for step in steps:
                command = step.get("run", "")
                if "python -m pip install" in command:
                    assert "--require-hashes" in command
                    assert "--only-binary=:all:" in command
                    assert "-r .github/requirements-release.txt" in command
                    installed_lock = True
                if "tools/build_release_dists" in command:
                    assert installed_lock
                    assert "--no-isolation" in command


def test_actions_dependency_updates_are_configured() -> None:
    config = yaml.safe_load((ROOT / ".github" / "dependabot.yml").read_text())
    assert any(
        update["package-ecosystem"] == "github-actions"
        and update["directory"] == "/"
        and update["schedule"]["interval"] == "monthly"
        for update in config["updates"]
    )


@pytest.mark.parametrize(
    "filename,reference,allowed",
    [
        (
            "dependency-audit.yml",
            "hydra-ecosystem/github-actions/.github/workflows/node-maintenance.yml@v1",
            False,
        ),
        (
            "dependency-audit.yml",
            "hydra-ecosystem/github-actions/.github/workflows/node-maintenance.yml@v2",
            True,
        ),
        (
            "dependency-repair.yml",
            "hydra-ecosystem/github-actions/.github/workflows/node-repair.yml@v2",
            True,
        ),
        (
            "dependency-audit.yml",
            "hydra-ecosystem/github-actions/.github/workflows/node-repair.yml@v2",
            False,
        ),
        (
            "dependency-repair.yml",
            "hydra-ecosystem/github-actions/.github/workflows/node-maintenance.yml@v2",
            False,
        ),
        (
            "publish.yml",
            "hydra-ecosystem/github-actions/.github/workflows/node-maintenance.yml@v2",
            False,
        ),
        (
            "dependency-repair.yml",
            "hydra-ecosystem/github-actions/.github/workflows/node-repair.yml@v1",
            False,
        ),
        (
            "dependency-repair.yml",
            "hydra-ecosystem/github-actions/.github/workflows/node-repair.yml@main",
            False,
        ),
        (
            "dependency-repair.yml",
            "other/actions/.github/workflows/node-repair.yml@v2",
            False,
        ),
        (
            "dependency-audit.yml",
            "other/actions/.github/workflows/node-maintenance.yml@v1",
            False,
        ),
        (
            "publish.yml",
            "hydra-ecosystem/github-actions/.github/workflows/node-maintenance.yml@v1",
            False,
        ),
        (
            "dependency-audit.yml",
            "hydra-ecosystem/github-actions/.github/workflows/node-audit.yml@v1",
            False,
        ),
        (
            "dependency-audit.yml",
            "hydra-ecosystem/github-actions/.github/workflows/node-publish.yml@v1",
            False,
        ),
        (
            "publish.yml",
            "hydra-ecosystem/github-actions/.github/workflows/node-audit.yml@v1",
            False,
        ),
        (
            "dependency-audit.yml",
            "hydra-ecosystem/github-actions/.github/workflows/node-audit.yml@v2",
            False,
        ),
        (
            "dependency-audit.yml",
            "hydra-ecosystem/github-actions/.github/workflows/node-audit.yml@main",
            False,
        ),
        (
            "dependency-audit.yml",
            "hydra-ecosystem/github-actions/.github/workflows/node-audit.yml@v1.2.3",
            False,
        ),
        (
            "dependency-audit.yml",
            "other/actions/.github/workflows/node-audit.yml@v1",
            False,
        ),
        (
            "dependency-audit.yml",
            "hydra-ecosystem/github-actions/.github/workflows/other.yml@v1",
            False,
        ),
        (
            "publish.yml",
            "other/actions/.github/workflows/publish.yml@" + "a" * 40,
            True,
        ),
        (
            "dependency-audit.yml",
            "hydra-ecosystem/github-actions/.github/workflows/node-audit.yml@"
            + "a" * 40,
            True,
        ),
    ],
)
def test_reusable_workflow_reference_policy_boundary(
    filename: str, reference: str, allowed: bool
) -> None:
    assert _approved_reusable_workflow(reference, filename) is allowed
