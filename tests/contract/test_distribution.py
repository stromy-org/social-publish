"""The `social-publish` distribution keeps every LinkedIn caller working (ORG-PLAN-652 C5b).

The distribution, the repository and the canonical CLI were renamed from
`linkedin-publish` in v0.12.0. These tests pin what a consumer depends on: the
distribution name and version, both console commands resolving to ONE program,
the compatibility imports, and the migrations shipped as package data.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest
from click.testing import CliRunner

import linkedin_publish
import social_publish

pytestmark = [pytest.mark.contract]

ROOT = Path(__file__).parents[2]
PYPROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text())


def test_the_distribution_is_social_publish() -> None:
    project = PYPROJECT["project"]
    assert project["name"] == "social-publish"
    # The `all` extra must name the distribution itself, or it resolves a second wheel.
    assert project["optional-dependencies"]["all"] == ["social-publish[postgres,azure,meta]"]


def test_both_commands_are_installed_and_are_one_program() -> None:
    scripts = PYPROJECT["project"]["scripts"]
    assert scripts == {
        "social-publish": "social_publish.cli:main",
        "linkedin-publish": "linkedin_publish.cli:main",
    }
    from linkedin_publish.cli import main as legacy
    from social_publish.cli import main as canonical

    assert canonical is legacy


@pytest.mark.parametrize("prog", ["social-publish", "linkedin-publish"])
def test_each_command_prints_help_and_the_released_version(prog: str) -> None:
    from social_publish.cli import main

    runner = CliRunner()
    helped = runner.invoke(main, ["--help"], prog_name=prog)
    assert helped.exit_code == 0, helped.output
    assert f"Usage: {prog}" in helped.output
    for group in ("account", "db", "meta", "publication"):
        assert group in helped.output
    versioned = runner.invoke(main, ["--version"], prog_name=prog)
    assert versioned.exit_code == 0
    assert PYPROJECT["project"]["version"] in versioned.output


def test_the_wheel_packages_both_namespaces_and_the_migrations() -> None:
    packages = PYPROJECT["tool"]["hatch"]["build"]["targets"]["wheel"]["packages"]
    assert packages == ["src/linkedin_publish", "src/social_publish"]
    from linkedin_publish.postgres import migration_files

    versions = [path.stem for path in migration_files()]
    assert versions[:8] == [
        "0001_initial",
        "0002_roles",
        "0003_writer_reconcile",
        "0004_roles_read_schema_version",
        "0005_token_health",
        "0006_social_platforms",
        "0007_meta_commissioning",
        "0008_publication_removed",
    ]


def test_the_database_identity_does_not_follow_the_rename() -> None:
    """Schema and role names are live database facts, not packaging."""
    from linkedin_publish.postgres import migration_files

    sql = "\n".join(path.read_text() for path in migration_files())
    for name in ("linkedin_publish_runtime", "linkedin_publish_writer", "linkedin_publish_commissioner"):
        assert name in sql
    assert "social_publish_" not in sql
    assert linkedin_publish.__version__ == social_publish.__version__ == PYPROJECT["project"]["version"]
