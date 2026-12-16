"""Keep the public navigation, manifests and release metadata executable."""
import json
import re
import subprocess
import sys
import tomllib
from pathlib import Path
from urllib.parse import unquote, urlsplit

import pytest

from dcp import __version__
from dcp.cli.main import main
from dcp.core.contracts import RunSpec
from dcp.core.projects import ProjectSpec
from dcp.core.review_policy import review_cfg
from dcp.executors.reviewer_profiles import resolve_reviewer_profiles
from dcp.harnesses import HarnessRegistry
from dcp.pipeline.compound.cards import load_compound_cards, parse_compound_card_markdown
from dcp.pipeline.goal_catalog import parse_goal_catalog
from dcp.plugins import default_registry


ROOT = Path(__file__).resolve().parents[1]
DOCS = [ROOT / name for name in ("README.md", "AGENTS.md", "CONTRIBUTING.md", "SECURITY.md", "CHANGELOG.md")]
DOCS += sorted((ROOT / "docs").rglob("*.md")) + sorted((ROOT / "examples").rglob("*.md"))
MANIFESTS = sorted((ROOT / "examples").rglob("*.toml"))
INLINE_LINK = re.compile(r"""\]\(\s*(?:<([^>]+)>|([^\s)]+))(?:\s+["'][^\n]*?["'])?\s*\)""")
REFERENCE = re.compile(r"^\s*\[[^\]]+\]:\s*(?:<([^>]+)>|(\S+))", re.M)


def prose(path):
    return re.sub(r"^\s*```[^\n]*\n.*?^\s*```[^\n]*$", "", path.read_text(), flags=re.M | re.S)


def anchors(path):
    names = set()
    for heading in re.findall(r"^#{1,6}\s+(.+)$", prose(path), re.M):
        base = re.sub(r"[^\w\- ]", "", heading.strip().lower()).replace(" ", "-")
        name = base
        index = 0
        while name in names:
            index += 1
            name = f"{base}-{index}"
        names.add(name)
    return names


@pytest.mark.parametrize("doc", DOCS, ids=lambda p: str(p.relative_to(ROOT)))
def test_local_links(doc):
    body = prose(doc)
    for pattern in (INLINE_LINK, REFERENCE):
        for match in pattern.finditer(body):
            href = match[1] or match[2]
            url = urlsplit(href)
            if url.scheme or url.netloc:
                continue
            path = unquote(url.path)
            if path.startswith("/"):
                target = ROOT / path.lstrip("/")
            else:
                target = (doc.parent / path) if path else doc
            assert target.resolve().is_relative_to(ROOT) and target.is_file(), (doc, href)
            if url.fragment and target.suffix == ".md":
                assert unquote(url.fragment) in anchors(target), (doc, href)


@pytest.mark.parametrize("manifest", MANIFESTS, ids=lambda p: str(p.relative_to(ROOT)))
def test_example_builds_runnable_plan(manifest):
    # from_file uses the same project-config validator as registration and update.
    project = ProjectSpec.from_file(manifest)
    review_cfg(project.config)
    adapter = default_registry(load_entry_points=False).get(project.adapter)
    plan = adapter.verify.build_run_spec(
        project, aggregate_key="example", commit_sha="a" * 40,
        changed_files=("pyproject.toml",), mode="full",
    )
    assert plan.commands and all(command.argv for command in plan.commands)
    assert RunSpec.from_dict(plan.to_dict()).commands == plan.commands
    if manifest.parent.name == "docker-postgres":
        lanes = {cmd.name: cmd for cmd in plan.commands}
        assert plan.executor == "docker_host" and lanes.keys() == {"database", "node", "go", "rust"}
        postgres, = lanes["database"].effective_services()
        assert (postgres.kind, postgres.image, postgres.url_env) == ("postgres", "postgres:16-alpine", "DATABASE_URL")


def test_local_example_executes_its_declared_suite():
    folder = ROOT / "examples/local-demo"
    project = ProjectSpec.from_file(folder / "project.toml")
    executable, *args = project.config["verify"]["commands"][0]["cmd"]
    assert executable == "python3"
    run = subprocess.run([sys.executable, *args], cwd=folder, capture_output=True, text=True, check=True)
    assert "test_greets_the_named_person" in run.stderr


def test_advanced_policy_binds_reviewer_and_goal(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("DCP_HARNESSES_FILE", raising=False)
    folder = ROOT / "examples/advanced-policy"
    project = ProjectSpec.from_file(folder / "project.toml")
    reviewer = review_cfg(project.config)["post_land"]["reviewers"]["orchard_review"]
    registry = HarnessRegistry(project.config)
    harness = registry.resolve(reviewer["harness"])
    assert registry.resolve("orchard-reviewer") is harness
    assert registry.family_for(harness.name) == reviewer["family"]
    assert harness.identity.resolve_session_from_env({"ORCHARD_SESSION_ID": "example-session"}) == "example-session"

    catalog = parse_goal_catalog(json.loads((folder / project.config["goal_catalog"]["repo_relpath"]).read_text()))
    assert catalog.groups[0].nodes[0].tasks == ("PLAT-1",)


def test_advanced_policy_lints_cleanly_without_local_harnesses_and_rejects_unknown_profiles(
    tmp_path, monkeypatch, capsys,
):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("DCP_HARNESSES_FILE", raising=False)
    monkeypatch.delenv("DCP_CONFIG", raising=False)

    manifest = ROOT / "examples/advanced-policy/project.toml"
    assert main(["project", "lint", str(manifest), "--json"]) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt == {"valid": True, "project_id": "orchard"}

    # Runtime reviewer resolution still excludes metadata-only custom harnesses without local executables.
    project = ProjectSpec.from_file(manifest)
    assert "orchard_review" not in resolve_reviewer_profiles(project.config)

    # All shipped example manifests must lint cleanly in an unconfigured HOME.
    for example_manifest in MANIFESTS:
        assert main(["project", "lint", str(example_manifest), "--json"]) == 0, example_manifest
        assert json.loads(capsys.readouterr().out)["valid"] is True

    # Misspelled or undeclared reviewer profiles must still fail lint.
    source = manifest.read_text(encoding="utf-8")
    typo_profile = tmp_path / "typo-profile.toml"
    typo_profile.write_text(source.replace('default_reviewers = ["orchard_review"]', 'default_reviewers = ["orchard_typo"]'), encoding="utf-8")
    assert main(["project", "lint", str(typo_profile), "--json"]) == 1
    assert "unknown reviewer profile 'orchard_typo'" in json.loads(capsys.readouterr().err)["message"]

    # A reviewer profile pointing to an undeclared custom harness must also fail lint.
    undeclared_harness = tmp_path / "undeclared-harness.toml"
    undeclared_harness.write_text(source.replace('harness = "orchard_reader"', 'harness = "undeclared_reader"'), encoding="utf-8")
    assert main(["project", "lint", str(undeclared_harness), "--json"]) == 1
    assert "unknown reviewer profile 'orchard_review'" in json.loads(capsys.readouterr().err)["message"]

    # An unknown profile in review.pre_land overrides must still fail lint.
    typo_pre_land = tmp_path / "typo-pre-land.toml"
    typo_pre_land.write_text(
        source.replace('[review.pre_land]\nmode = "shadow"', '[review.pre_land]\nmode = "shadow"\ndefault_reviewers = ["missing_pre"]'),
        encoding="utf-8",
    )
    assert main(["project", "lint", str(typo_pre_land), "--json"]) == 1
    assert "unknown reviewer profile 'missing_pre'" in json.loads(capsys.readouterr().err)["message"]


def test_release_metadata():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    assert project["version"] == __version__ == "1.0.0"
    license_text = (ROOT / "LICENSE").read_text()
    assert "MIT License" in license_text and "Permission is hereby granted, free of charge" in license_text
    assert project["readme"] == "README.md" and project["dependencies"] == []


def test_solution_directory_contains_only_valid_indexed_cards():
    folder = ROOT / "docs/solutions"
    files = sorted(p for p in folder.rglob("*") if p.is_file())
    guide = (ROOT / "docs/extending/solution-cards.md").read_text()
    assert len(files) >= 6
    ids = set()
    for path in files:
        assert path.suffix == ".md" and path.name.lower() != "readme.md"
        card, issues = parse_compound_card_markdown(
            path.read_text(encoding="utf-8"),
            rel_path=str(path.relative_to(ROOT)),
            require_human_summary=True,
        )
        assert card and not issues, (path, issues)
        assert card.missing_human_fields() == [], path
        assert card.card_id not in ids
        ids.add(card.card_id)
        assert f"../solutions/{path.relative_to(folder)}" in guide

    spec = ProjectSpec.from_dict({
        "id": "dcp",
        "verify": {"repo_path": str(ROOT), "commands": [{"name": "ok", "cmd": ["true"]}]},
        "compound": {"enabled": True},
    })
    loaded = load_compound_cards(spec, repo_dir=ROOT, require_human_summary=True)
    assert loaded["error"] is None
    assert loaded["invalid_cards"] == []
    assert loaded["missing_human_summary_cards"] == []
    assert len(loaded["cards"]) == len(files)
