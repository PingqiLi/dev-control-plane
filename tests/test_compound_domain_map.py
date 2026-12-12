from datetime import datetime, UTC
from pathlib import Path
import subprocess
from types import SimpleNamespace

from dcp.cli import compound
from dcp.core import StateDB, TaskSpec
from dcp.core.projects import ProjectSpec
from dcp.pipeline.compound import load_compound_cards
from dcp.server import ControlPlaneApp


def setup_repo(root):
    folder = root / "docs/solutions"
    folder.mkdir(parents=True)
    (root / "app/api").mkdir(parents=True)
    (root / "app/api/run.py").write_text("def run(): pass\n")
    (folder / "demo.md").write_text(
        "---\nid: demo\nstatus: active\ntitle: Hello\nplain_summary: Text\nowner: reviewer\n"
        "mechanism: missed input\ncheck: verify data\napplies_to_paths: [app/api/]\n"
        'code_anchors: ["app/api/run.py:run"]\ntopics: [dispatch]\n'
        f"verified_at: {datetime.now(UTC).date()}\n---\n")
    mapping = root / ".dcp-domains.toml"
    mapping.write_text('version = 1\n[domains.svc]\npaths = ["app/api/"]\n[domains.web]\npaths = []\n')
    return mapping


def spec(root):
    return ProjectSpec.from_dict({"project": {"id": "demo"},
        "verify": {"repo_path": str(root), "commands": [{"cmd": ["git", "status"]}]},
        "compound": {"enabled": True, "inject_author": True}})


def test_git_and_worktree_resolve_same_snapshot_and_refresh(tmp_path):
    work = tmp_path / "work"
    mapping = setup_repo(work)
    git = lambda *args: subprocess.run(["git", "-C", str(work), *args], check=True, capture_output=True)
    git("init", "-q")
    def snapshot():
        git("add", ".")
        git("-c", "user.name=test", "-c", "user.email=test@example.org", "commit", "-qm", "fixture")
    snapshot()
    bare = tmp_path / "repo.git"
    git("clone", "--bare", ".", str(bare))
    initial = load_compound_cards(spec(bare))
    assert initial["cards"] == load_compound_cards(spec(work))["cards"]
    card, = initial["cards"]
    assert (card.domain, card.owner, card.topics) == ("svc", "reviewer", ("dispatch",))
    assert card.domain_basis == "code_anchors"
    mapping.write_text(mapping.read_text().replace("svc", "api"))
    assert load_compound_cards(spec(work))["cards"][0].domain == "api"
    snapshot()
    git("push", str(bare), "HEAD")
    after = load_compound_cards(spec(bare))
    assert initial["tree_oid"] == after["tree_oid"]
    assert after["cards"][0].domain == "api"
    mapping.unlink()
    assert load_compound_cards(spec(work))["cards"][0].domain is None
    mapping.symlink_to("docs/solutions/demo.md")
    assert "regular file" in load_compound_cards(spec(work))["error"]
    snapshot()
    git("push", str(bare), "HEAD")
    assert "regular file" in load_compound_cards(spec(bare))["error"]


def test_declared_unknown_and_ambiguous(tmp_path):
    mapping = setup_repo(tmp_path)
    card = tmp_path / "docs/solutions/demo.md"
    old = card.read_text().replace("app/api/run.py:run", 'app/api/run.py:run", "web/index.py')
    mapping.write_text(mapping.read_text().replace("[]", '["web/"]'))
    card.write_text(old)
    x, = load_compound_cards(spec(tmp_path))["cards"]
    assert (x.domain, x.related_domains, x.domain_basis) == (None, ("svc", "web"), "ambiguous")
    card.write_text(old.replace("id: demo", "id: demo\ndomain: web"))
    x, = load_compound_cards(spec(tmp_path))["cards"]
    assert (x.domain, x.related_domains) == ("web", ("svc",))
    card.write_text(old.replace("id: demo", "id: demo\nrelated_domains: [missing]"))
    assert "unknown domain" in load_compound_cards(spec(tmp_path))["invalid_cards"][0]["errors"][0]


def test_author_http_and_local_preview_agree(tmp_path, monkeypatch):
    mapping = setup_repo(tmp_path)
    project = spec(tmp_path)
    db = StateDB(tmp_path / "state.db")
    try:
        app = ControlPlaneApp(db)
        app.projects.register(project)
        path = "app/api/run.py"
        app.tasks.add_task("demo", TaskSpec("T-1", "Test", owned_paths=(path,)))
        def get(route, **query):
            r = app.dispatch("GET", "/v1/projects/demo/" + route, query=query)
            assert r.status == 200, r.body
            return r.body
        context = get("tasks/T-1/context", view="author")["context"]
        remote = get("compound/cards", paths=path)
        monkeypatch.setattr(compound, "_project_record", lambda *a: ({"project": {"id": "demo"}}, project.config))
        args = SimpleNamespace(paths=[path], repo_dir=tmp_path, strict=True)
        local, code = compound._cards(args, None, "demo", "", "")
        assert code == 0 and remote["cards"] == local["cards"]
        assert context["path_domains"] == local["path_domains"] == remote["path_domains"]
        assert remote["path_domains"]["domains"] == ["svc"]
        mapping.write_text("version = 99")
        assert compound._cards(args, None, "demo", "", "")[1] != 0
    finally:
        db.close()
