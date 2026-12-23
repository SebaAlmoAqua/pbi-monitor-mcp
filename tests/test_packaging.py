"""Packaging, release-hygiene, and seed-playbook integrity tests for v1.0.0."""

from __future__ import annotations

import tomllib
from pathlib import Path

import pbi_monitor_reader
from pbi_monitor_reader.playbook import (
    PLAYBOOK_SEED_META,
    seed_playbook_body,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_pyproject() -> dict:
    with (REPO_ROOT / "pyproject.toml").open("rb") as fh:
        return tomllib.load(fh)


def test_version_is_single_source_of_truth() -> None:
    assert pbi_monitor_reader.__version__ == "1.1.0"


def test_pyproject_uses_dynamic_version_from_package() -> None:
    data = _load_pyproject()
    project = data["project"]
    assert "version" not in project, "project.version must not be hardcoded"
    assert "version" in project["dynamic"]
    attr = data["tool"]["setuptools"]["dynamic"]["version"]["attr"]
    assert attr == "pbi_monitor_reader.__version__"


def test_console_scripts_map_to_real_modules() -> None:
    scripts = _load_pyproject()["project"]["scripts"]
    assert scripts["pbi-monitor"] == "pbi_monitor_reader.cli:main"
    assert scripts["pbi-monitor-mcp"] == "pbi_monitor_reader.server:main"
    assert scripts["pbi-monitor-reader"] == "pbi_monitor_reader.server:main"
    assert scripts["pbimon"] == "pbi_monitor_reader.__main__:main"


def test_license_and_distribution_files_declared_and_present() -> None:
    data = _load_pyproject()
    assert data["project"]["license"] == "MIT"
    for name in ("LICENSE", "CHANGELOG.md", "MANIFEST.in"):
        path = REPO_ROOT / name
        assert path.is_file(), f"{name} must exist"
        assert path.read_text(encoding="utf-8").strip(), f"{name} must be non-empty"


def test_metadata_keywords_and_classifiers() -> None:
    project = _load_pyproject()["project"]
    assert {"powerbi", "fabric", "mcp", "monitoring", "knowledge-graph"} <= set(
        project["keywords"]
    )
    classifiers = project["classifiers"]
    for minor in (11, 12, 13, 14):
        assert f"Programming Language :: Python :: 3.{minor}" in classifiers


def test_ruff_configuration_present() -> None:
    ruff = _load_pyproject()["tool"]["ruff"]
    assert ruff["target-version"] == "py311"
    assert ruff["line-length"] == 100


def test_manifest_includes_distribution_files() -> None:
    manifest = (REPO_ROOT / "MANIFEST.in").read_text(encoding="utf-8")
    for token in (
        "LICENSE",
        "CHANGELOG.md",
        "README.md",
        "README.en.md",
        "AGENTS.md",
        "pbi_monitor_reader/assets",
        "skills",
        "playbooks",
        "tests",
    ):
        assert token in manifest, f"MANIFEST.in must reference {token}"


def test_every_seeded_playbook_file_exists_with_nonempty_body() -> None:
    """Catch the silent empty-body fallback in seed_requests()."""
    assets_dir = REPO_ROOT / "pbi_monitor_reader" / "assets" / "playbooks"
    assert PLAYBOOK_SEED_META, "at least one seeded playbook expected"
    for meta in PLAYBOOK_SEED_META:
        file_name = str(meta["file"])
        path = assets_dir / file_name
        assert path.is_file(), f"seeded playbook file missing: {file_name}"
        body = seed_playbook_body(file_name)
        assert body.strip(), (
            f"seeded playbook {meta['playbook_key']} loaded an empty body_md "
            "(silent fallback would mask the missing file)"
        )


def test_changelog_documents_release_history() -> None:
    changelog = (REPO_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    for version in ("1.0.0", "0.2.0", "0.1.0"):
        assert version in changelog, f"CHANGELOG.md must document {version}"
