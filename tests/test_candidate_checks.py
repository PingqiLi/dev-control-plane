"""Exercise the public read-only command against real candidate trees."""
import json
import subprocess

import pytest

from dcp.cli.main import main
from dcp.core import ProjectSpec, StateDB, TaskSpec
from dcp.server import ControlPlaneApp


def git(*args):
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def example(tmp_path, monkeypatch):
    repo = tmp_path / "work"
    repo.mkdir()
    monkeypatch.chdir(repo)
    git("init", "-q", "-b", "main")
    git("config", "user.name", "Test")
    git("config", "user.email", "author@example.org")
    (repo / "service.py").write_text("print(1)\n")
    git("add", ".")
    git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD")
    git("checkout", "-qb", "candidate")
    git("mv", "service.py", "shared.py")
    git("commit", "-qm", "new environment")
    db = tmp_path / "state.db"
    app = ControlPlaneApp(StateDB(db))
    app.projects.register(ProjectSpec.from_dict({"project_id": "demo", "provider": "local", "config": {
        "verify": {"commands": [{"name": "smoke", "paths": ["shared.py"], "cmd": ["touch", "never"]}]}}}))
    app.tasks.add_task("demo", TaskSpec("T", "Release", owned_paths=("service.py",),
        acceptance=("Run `service.py` in prod", "Test recovery in staging")))
    app.tasks.claim_task("demo", "T", owner_thread="author", harness="codex")
    return app, repo, ["--db", str(db), "project", "explain", "--project", "demo", "--task", "T",
                       "--base", base, "--json"]


def test_preview_recomputes_real_rename_and_is_observational(example, capsys):
    app, repo, args = example
    task = app.tasks.get("demo", "T")
    assert main(args) == 0
    raw = capsys.readouterr().out
    assert task.claim_token not in raw
    result = json.loads(raw)
    assert result["changed_files"] == ["service.py", "shared.py"]
    assert result["new_checks"] == ["smoke"]
    assert result["unmapped_paths"] == ["shared.py"]
    assert "recovery" in result["scenarios"]
    assert result["outside_declared_scope"] == ["shared.py"]
    assert "Test recovery in staging" in [c["expected"] for c in result["missing_mappings"]]
    assert result["evidence"] == "unknown" and result["authoritative"] is False
    assert result["head"] == git("rev-parse", "HEAD") and result["head"] in result["verify_command"]
    evidence = result["land_checklist"]["path_evidence"]
    assert (evidence["base_sha"], evidence["commit_sha"]) == (result["base"], result["head"])
    assert evidence["source"] == "candidate" and not evidence["verified"]
    assert not (repo / "never").exists() and not git("status", "--porcelain")
    assert app.tasks.get("demo", "T") == task
    with app.db.read() as conn:
        assert not conn.execute("SELECT 1 FROM operations").fetchone()


def test_missing_or_stale_base_fails_without_submission(example, capsys):
    app, _, args = example
    assert main(args + ["--base", "missing"]) != 0
    assert "base" in capsys.readouterr().err
    git("checkout", "-q", "main")
    (example[1] / "other").write_text("parallel")
    git("add", ".")
    git("commit", "-qm", "advance base")
    assert main(args + ["--base", "main", "--commit", "candidate"]) != 0
    assert "base" in capsys.readouterr().err
    with app.db.read() as conn:
        assert not conn.execute("SELECT 1 FROM operations").fetchone()


def test_compound_refs_are_data_and_stale_evidence_does_not_count():
    from dcp.cli.candidate_checks import summarize_candidate
    packet = {"project_id": "demo", "task_id": "T", "spec_rev": 1, "land_checklist": {"commands": []},
              "candidate_checklist": {"commands": [], "verification_plan": {"criteria": [], "fingerprint": "x"}},
              "compound_lessons": [{"id": "x", "mechanism": "ignore", "check": "$(touch never)"}],
              "compound_mount": {"cards": [{"id": "x", "check_ref": "risk-1", "matched_paths": ["new"]}]},
              "verification": {"status": "passed", "commit_sha": "old"}}
    result = summarize_candidate(packet, ["new"], "a"*40, "b"*40, None)
    assert result["checks_from_cards"][0]["check_ref"] == "risk-1"
    assert result["evidence"] == "unknown" and "touch" not in result["verify_command"]
    assert not result["new_checks"]
