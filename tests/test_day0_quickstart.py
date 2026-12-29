"""Day-zero CLI contracts through real Git, transport, verification and task settlement."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import socket
import subprocess
import sys
from threading import Barrier
import tomllib

import pytest

from dcp.cli import main
from dcp.cli import quickstart
from dcp.cli.onboarding import detect_commands
from dcp.cli.workspace_guard import read_local_claim_state
from dcp.pipeline import merge

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def clean(tmp_path, monkeypatch):
    for key in list(os.environ):
        if key.startswith(("DCP_", "GIT_")):
            monkeypatch.delenv(key)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USER", "developer")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.chdir(tmp_path)
    return tmp_path


def cli(cwd, *argv, rc=0):
    p = subprocess.run([sys.executable, "-m", "dcp", *map(str, argv)], cwd=cwd, capture_output=True,
                       text=True, timeout=100, env={**os.environ, "PYTHONPATH": str(ROOT / "src")})
    assert p.returncode == rc, p.stderr or p.stdout
    assert not (p.stdout if rc else p.stderr), (p.stdout, p.stderr)
    return json.loads(p.stderr if rc else p.stdout)


def git(root, *argv):
    return subprocess.run(["git", "-C", str(root), *argv], capture_output=True, text=True,
                          check=True).stdout.strip()


def checkout(folder):
    root = folder / "sample repo"
    root.mkdir()
    git(root, "init", "-b", "master")
    git(root, "config", "user.name", "Developer")
    git(root, "config", "user.email", "demo@localhost")
    (root / "tests").mkdir()
    (root / "tests/test_small.py").write_text(
        "import unittest\nclass Small(unittest.TestCase):\n    def test_add(self): self.assertEqual(2 + 3, 5)\n")
    git(root, "add", ".")
    git(root, "commit", "-m", "Initial test suite")
    return root


def test_demo_delivers_with_real_receipts(clean):
    result = cli(clean, "demo", "--run", "--json", "--dir", clean / "demo space")
    broken, fixed = result["broken"], result["fixed"]
    assert broken["state"] == "failed"
    bad_step, = broken["verification"]["steps"]
    assert "AssertionError: 5 != 6" in bad_step["tail_excerpt"]
    assert bad_step["exit_code"] == 1
    assert broken["main_before"] == broken["main_after"] == fixed["main_before"]
    assert fixed["main_after"] != broken["main_after"]
    assert fixed["main_after"] == git(result["canonical_repo"], "rev-parse", "main")
    good_step, = fixed["verification"]["steps"]
    assert good_step["argv"] == bad_step["argv"] and good_step["passed"]
    assert result["tasks_before"] == {"T-1": "ready", "T-2": "pending"}
    assert result["tasks_after"] == {"T-1": "done", "T-2": "ready"}
    assert not (clean / ".local/state/dcp/state.sqlite3").exists()
    ops = cli(result["checkout"], "--db", result["db"], "operations", "list", "--state", "failed", "--kind", "deliver",
              "--limit", "1")["operations"]
    assert [o["operation_id"] for o in ops] == [broken["operation_id"]]
    status = cli(result["checkout"], "--db", result["db"], "status")
    assert status["status"] == "ok" and status["project_overview"]["tasks"]["ready"] == 1
    assert status["project_overview"]["tasks"]["done"] == 1
    assert not status["project_overview"]["queued_operations"]
    assert status["project_overview"]["ui_url"] is None


def test_demo_without_service_never_probes_localhost(clean, monkeypatch, capsys):
    monkeypatch.setattr(quickstart, "urlopen", lambda url, **kw: pytest.fail(f"unexpected HTTP probe: {url}"))
    folder = clean / "isolated"
    assert main(["demo", "--setup-only", "--json", "--dir", str(folder)]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["db"] == str(folder / "state.sqlite3") and Path(result["db"]).is_file()
    assert result["ui_url"] is None


def test_demo_validates_presence_before_probing_advertised_service(clean, monkeypatch):
    from dcp.cli import demo

    db = clean / "service.db"
    advertised = {"db": str(db), "url": "http://127.0.0.1:9944", "workers": 1}
    probes = []
    health = None

    def probe(url):
        probes.append(url)
        return health

    monkeypatch.setattr(demo, "probe", probe)
    for override in ({"db": None}, {"db": "other"}, {"workers": 0}, {"url": None}, {"requires_auth": True}):
        monkeypatch.setattr(demo, "live_service", lambda _, info=advertised | override: info)
        assert demo._running_demo_client(db) is None
    assert not probes
    monkeypatch.setattr(demo, "live_service", lambda _: advertised)
    for health in (None, {"service": advertised | {"db": "other"}}, {"service": advertised | {"workers": 0}}):
        assert demo._running_demo_client(db) is None
    health = {"service": advertised}
    assert demo._running_demo_client(db).base_url == advertised["url"]
    assert probes == [advertised["url"]] * 4


def test_demo_serve_uses_port_published_by_its_own_server(clean, monkeypatch, capsys):
    from types import SimpleNamespace
    from dcp.cli import demo
    from dcp.cli.client import _LocalAppClient
    from dcp.core import StateDB
    from dcp.server import ControlPlaneApp

    folder = clean / "served"
    db = folder / "state.sqlite3"
    url = "http://127.0.0.1:39982"
    info = {"pid": 4499, "workers": 4, "url": url, "db": str(db)}
    started = []
    def start(argv, **kwargs):
        assert argv[argv.index("--port") + 1] == "0"
        assert argv[argv.index("--db") + 1] == str(db)
        started.append(info)
        return SimpleNamespace(pid=info["pid"])

    def live_service(path):
        assert path == db and started
        return info

    def probe(target):
        assert target == url
        return {"service": info}

    # Keep Git subprocesses real while intercepting just the detached server launch.
    monkeypatch.setattr(quickstart, "subprocess", SimpleNamespace(Popen=start, DEVNULL=subprocess.DEVNULL))
    monkeypatch.setattr(quickstart, "live_service", live_service)
    monkeypatch.setattr(quickstart, "probe", probe)
    def http_client(target):
        assert target == url
        client = _LocalAppClient(ControlPlaneApp(StateDB(db)))
        client.base_url = target
        return client

    monkeypatch.setattr(demo, "_HttpClient", http_client)
    assert main(["demo", "--serve", "--dir", str(folder), "--setup-only", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["db"] == str(db) and result["ui_url"] == f"{url}/ui/projects/{result['project_id']}"


def test_setup_only_and_active_lease_recovery(clean):
    setup = cli(clean, "demo", "--setup-only", "--dir", clean / "manual demo", "--json")
    cmds = [shlex.split(cmd) for cmd in setup["next_commands"]]
    root = Path(cmds[0][1])
    bare_claim = cmds[1][1:cmds[1].index("--worktree")]
    assert "--owner is required" in cli(root, *bare_claim, rc=1)["message"]
    dest = Path(cmds[2][1])
    dest.mkdir(parents=True)
    failure = cli(root, *cmds[1][1:], rc=1)
    assert failure["claim_active"] and "claim_token" not in json.dumps(failure)
    checked = cli(root, *shlex.split(failure["next_action"])[1:])
    assert checked["task"]["state"] == "claimed" and "claim_token" not in json.dumps(checked)
    recovery = clean / "recovery"
    git(root, "worktree", "add", "--detach", str(recovery))
    bind = shlex.split(failure["recovery"]["bind_in_verified_checkout"])
    cli(recovery, *bind[1:])
    assert read_local_claim_state(recovery)["claim_token"]
    cli(recovery, *bind[1:bind.index("task")], "task", "requeue", "--bound", "--id", "T-1")
    dest.rmdir()
    claim = cli(root, *cmds[1][1:])
    assert claim["context"]["task_id"] == "T-1"
    assert claim["task"]["owner_thread"] == "developer"
    assert shlex.split(claim["cd_command"]) == ["cd", str(dest)]
    assert read_local_claim_state(dest)["claim_token"] not in json.dumps(claim)


@pytest.mark.parametrize("origin", [False, True])
def test_init_preserves_dirty_checkout_and_reruns(clean, origin):
    root = checkout(clean)
    if origin:
        (root / ".dcp.toml").write_text('project = "sample-repo"\n# Preserve this comment.\n[editor]\nindent = 2\n')
        git(root, "remote", "add", "origin", str(clean / "upstream.git"))
    test = root / "tests/test_small.py"
    test.write_text("uncommitted invalid python!\n")
    (root / "notes").write_bytes(b"untracked\x00")
    sha = git(root, "rev-parse", "HEAD")
    args = ("--db", clean / "state/db", "init")
    result = cli(root, *args, "--verify-cmd", shlex.join([sys.executable, "-m", "unittest", "discover", "-s", "tests"]))
    assert result["commit_sha"] == sha and result["default_branch"] == "master"
    step, = result["verification"]["steps"]
    assert step["passed"] and "Ran 1 test" in step["tail_excerpt"]
    again = cli(root, *args)
    assert result["repo_path"] == again["repo_path"] == git(root, "remote", "get-url", "dcp-local")
    assert again["anchor"]["status"] == "unchanged"
    assert git(root, "rev-parse", "HEAD") == git(result["repo_path"], "rev-parse", "master") == sha
    assert test.read_text() == "uncommitted invalid python!\n" and (root / "notes").read_bytes() == b"untracked\x00"
    if origin:
        assert "# Preserve this comment." in (root / ".dcp.toml").read_text()
        assert git(root, "remote", "get-url", "origin") == str(clean / "upstream.git")
    assert tomllib.loads((root / ".dcp.toml").read_text())["land_remote"] == "dcp-local"


@pytest.mark.parametrize(("file", "content", "exe", "argv"), [
    ("package.json", '{"scripts":{"test":"node --test"}}', "npm", ["npm", "test"]),
    ("go.mod", "", "go", ["go", "test", "./..."]),
    ("Cargo.toml", "", "cargo", ["cargo", "test"]),
    ("package.json", '{"scripts":{"test":"echo no test specified && exit 1"}}', "npm", None),
    ("pyproject.toml", "", "pytest", ["/bin/pytest", "-q"]),
])
def test_detection(clean, monkeypatch, file, content, exe, argv):
    (clean / file).write_text(content)
    monkeypatch.setattr(shutil, "which", lambda name: f"/bin/{name}" if name == exe else None)
    assert detect_commands(clean) == ([argv] if argv else [])


@pytest.mark.parametrize("content", ['{"scripts": null}', '{"scripts": {"test": null}}', '[]', '{bad json'])
def test_invalid_package_json_falls_through(clean, monkeypatch, content):
    (clean / "package.json").write_text(content)
    monkeypatch.setattr(shutil, "which", lambda name: f"/bin/{name}")
    assert detect_commands(clean) == []
    (clean / "go.mod").touch()
    assert detect_commands(clean) == [["go", "test", "./..."]]


@pytest.mark.parametrize("anchor", ['project_id = "sample"', '[project]\nid = "sample"'])
def test_stage_local_uses_project_anchor_forms(clean, anchor):
    from dcp.cli.local_delivery import stage_local

    root = checkout(clean)
    (root / ".dcp.toml").write_text(anchor + "\n")
    result = cli(root, "--db", clean / "db", "init", "--no-verify")
    linked = clean / "candidate"
    git(root, "worktree", "add", "--detach", str(linked))
    sha = git(linked, "rev-parse", "HEAD")
    assert result["project_id"] == "sample"
    assert stage_local(linked, "sample", "T-1", sha)
    assert git(result["repo_path"], "rev-parse", "refs/staging/T-1") == sha


def test_init_rejects_linked_worktree_before_registration(clean):
    root = checkout(clean)
    linked = clean / "linked"
    git(root, "worktree", "add", "--detach", str(linked))
    failure = cli(linked, "--db", clean / "state/db", "init", rc=1)
    assert failure["code"] == "validation_error"
    assert f"primary repository checkout at {root}" in failure["message"]
    assert not (linked / ".dcp.toml").exists() and not (clean / "state/canonical").exists()
    assert "dcp-local" not in git(root, "remote").splitlines()


def test_doctor_validates_local_delivery(clean):
    root = checkout(clean)
    target = ["--db", clean / "state/db"]
    init = cli(root, *target, "init", "--verify-cmd", f"{sys.executable} -m unittest", "--no-verify")
    healthy = cli(root, *target, "doctor")
    assert healthy["ok"] and not healthy["warnings"]
    assert all("hook" not in c["name"] and "mirror" not in c["name"] for c in healthy["checks"])
    cli(root, *target, "init", "--verify-cmd", "missing-quickstart-executable", "--no-verify")
    git(init["repo_path"], "update-ref", "-d", "refs/heads/master")
    unhealthy = cli(root, *target, "doctor", rc=1)
    assert not unhealthy["ok"]
    assert {"canonical_ref", "verify:test-1"} <= {c["name"] for c in unhealthy["checks"] if not c["ok"]}


def test_merge_tree_diagnostics(clean, monkeypatch):
    root = checkout(clean)
    base = git(root, "rev-parse", "HEAD")
    with pytest.raises(merge.GitRefMissing) as missing:
        merge.merged_tree(root, base, "a" * 40)
    assert missing.value.code == "git_ref_missing"
    with pytest.raises(merge.GitRefMissing, match="missing tree"):
        merge._merge_tree(root, base, base, merge_base="a" * 40)
    git(root, "checkout", "-b", "other")
    file = root / "tests/test_small.py"
    file.write_text("other\n")
    git(root, "commit", "-am", "Other change")
    git(root, "checkout", "master")
    file.write_text("ours\n")
    git(root, "commit", "-am", "Our change")
    with pytest.raises(merge.MergeConflict, match="tests/test_small.py") as conflict:
        merge.merged_tree(root, "master", "other")
    assert conflict.value.code == "merge_conflict"
    monkeypatch.setattr(merge, "_git", lambda *_: subprocess.CompletedProcess([], 129, "", "usage: git merge-tree"))
    with pytest.raises(merge.GitMergeTreeUnsupported) as old_git:
        merge.merged_tree(root, base, base)
    assert old_git.value.code == "git_merge_tree_unsupported"


def test_rebase_second_commit_conflict_preserves_git_diagnostics(clean):
    root = checkout(clean)
    git(root, "checkout", "-b", "candidate")
    (root / "first").touch()
    git(root, "add", "first")
    git(root, "commit", "-m", "Clean first commit")
    path = root / "tests/test_small.py"
    path.write_text("candidate\n")
    git(root, "commit", "-am", "Conflicting second commit")
    second = git(root, "rev-parse", "HEAD")
    git(root, "checkout", "master")
    path.write_text("target\n")
    git(root, "commit", "-am", "Change target")
    with pytest.raises(merge.MergeConflict, match=f"cannot rebase {second[:10]}.*tests/test_small.py"):
        merge.projected_pr_tree(root, "master", second, "rebase")


def test_example_sidecar_and_local_topbar():
    example = (ROOT / "examples/generic-project.toml").read_text()
    start = example.index("# [[verify.commands]]")
    end = example.index("\n\n", start)
    rows = tomllib.loads(example[:start] + example[start:end].replace("# ", "") + example[end:])["verify"]["commands"]
    assert [row["name"] for row in rows] == ["unit", "lint", "integration"]
    assert rows[-1]["services"][0]["kind"] == "postgres"
    from dcp.server.ui.board import render_board_page
    project = {"project_id": "demo", "provider": "local"}
    page = render_board_page(projects=[project], active_project=project, tasks=[], progress=None, ready_next_ids=set(),
                             operations=[], health={})
    assert "模式：local_main" in page and "项目已接入" in page and "dcp init" not in page


def test_up_reuses_service_and_checks_targets(clean, monkeypatch, capsys):
    db = clean / "state.db"
    monkeypatch.setattr(quickstart, "probe", lambda url: {"service": {"db": str(db), "pid": 123, "workers": 3}})
    assert main(["up", "--db", str(db), "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "reused" and result["workers"] == 3 and result["db"] == str(db)
    assert result["ui_url"] == "http://127.0.0.1:8780/"
    assert main(["--core-url", "http://invalid.example", "up"]) == 2
    assert json.loads(capsys.readouterr().err)["code"] == "usage_error"


@pytest.mark.parametrize(("explicit_db", "service"), [(False, {"db": "other.db"}), (True, {})])
def test_up_rejects_different_or_unknown_database(clean, monkeypatch, capsys, explicit_db, service):
    monkeypatch.setattr(quickstart, "probe", lambda _: {"service": service})
    flags = ["--db", str(clean / "selected.db")] if explicit_db else []
    assert main([*flags, "up", "--json"]) == 1
    failure = json.loads(capsys.readouterr().err)
    assert failure["code"] == "validation_error"
    assert str(clean / "selected.db" if explicit_db else quickstart._default_db_path()) in failure["message"]


def test_operations_state_filter_in_http_and_cli(clean, capsys):
    from dcp.core import StateDB
    from dcp.server import ControlPlaneApp

    db = clean / "db"
    app = ControlPlaneApp(StateDB(db))
    path = "/v1/projects/demo/operations"
    invalid = app.dispatch("GET", path, query={"state": "invalid"})
    assert invalid.status == 400 and invalid.body["error"] == "validation_error"
    accepted = app.dispatch("GET", path, query={"state": "cancel_requested"})
    assert accepted.status == 200
    assert main(["--db", str(db), "operations", "list", "--project", "demo", "--state", "cancel_requested"]) == 0
    assert json.loads(capsys.readouterr().out) == accepted.body


def test_up_starts_and_reuses_server(clean):
    with socket.socket() as reservation:
        try:
            reservation.bind(("127.0.0.1", 0))
        except PermissionError:
            pytest.skip("sandbox prohibits binding loopback sockets")
        port = reservation.getsockname()[1]
    args = ["--db", clean / "db", "up", "--port", port, "--workers", 2, "--detach", "--json"]
    started = cli(clean, *args)
    try:
        reused = cli(clean, *args)
        assert started["status"] == "started" and reused["status"] == "reused"
        assert reused["pid"] == started["pid"] and reused["workers"] == 2
        assert reused["ui_url"] == f"http://127.0.0.1:{port}/"
        demo = cli(clean, "--core-url", reused["listen_url"], "demo", "--dir", clean / "served demo", "--json")
        assert demo["ui_url"].startswith(reused["ui_url"])
        assert demo["tasks_after"] == {"T-1": "done", "T-2": "ready"}
    finally:
        os.kill(started["pid"], signal.SIGTERM)


def test_up_foreground_wires_serve_without_socket(clean, capsys, monkeypatch):
    import importlib
    from types import SimpleNamespace
    from dcp.core.service_presence import live_service

    entry = importlib.import_module("dcp.cli.main")
    signals_mod = importlib.import_module("dcp.cli.shutdown_signals")
    db = clean / "state/db"
    monkeypatch.setattr(quickstart, "probe", lambda _: None)
    monkeypatch.setattr(signals_mod.signal, "signal", lambda *_: None)

    def server(app, host, port, access_logger):
        def serve_forever(poll_interval):
            service = live_service(db)
            assert app.dispatch("GET", "/health").body["service"] == {
                **service, "standalone_worker": False, "maintenance_requeue": True,
            }
            assert service["url"] == "http://127.0.0.1:8780" and service["workers"] == 4
        return SimpleNamespace(
            server_port=port,
            serve_forever=serve_forever,
            server_close=lambda *_: None,
            stop_accepting=lambda *_: None,
            shutdown=lambda *_: None,
        )

    monkeypatch.setattr(entry, "create_http_server", server)
    assert main(["--db", str(db), "up", "--foreground", "--json"]) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["status"] == "started" and receipt["db"] == str(db) and receipt["workers"] == 4
    assert live_service(db) == {}


def test_initial_failure_keeps_registration_and_retry_uses_new_command(clean):
    root = checkout(clean)
    target = ["--db", clean / "db"]
    failure = cli(root, *target, "init", "--verify-cmd", f"{sys.executable} -c 'raise SystemExit(9)'", rc=1)
    assert failure["code"] == "verification_failed" and failure["verification"]["steps"][0]["exit_code"] == 9
    repaired = cli(root, *target, "init", "--verify-cmd", f"{sys.executable} -m unittest discover -s tests")
    assert repaired["verification"]["status"] == "passed" and repaired["commit_sha"] == failure["commit_sha"]
    assert repaired["repo_path"] == failure["repo_path"]


def test_local_worker_presence_expires_with_process_lock(clean):
    from dcp.core.service_presence import has_standalone_worker, worker_presence
    db = clean / "db"
    assert not has_standalone_worker(db)
    with worker_presence(db):
        with worker_presence(db):
            assert len(list(clean.glob("db.worker.*.lock"))) == 2
            assert has_standalone_worker(db)
        assert has_standalone_worker(db)
    assert not has_standalone_worker(db)
    assert not list(clean.glob("db.worker.*.lock"))


def test_concurrent_readers_never_report_dead_service_or_worker(clean):
    from dcp.core.service_presence import has_standalone_worker, live_service, publish_service

    db = clean / "db"
    info = {"db": str(db), "pid": 1234}
    with publish_service(db, info):
        assert live_service(db) == info
        with pytest.raises(BlockingIOError), publish_service(db, {"pid": 5678}):
            pytest.fail("two publishers acquired the same service file")
        assert live_service(db) == info
    (clean / "db.worker.1234.abandoned.lock").touch()
    barrier = Barrier(4)

    def scan():
        barrier.wait()
        for _ in range(200):
            assert live_service(db) == {}
            assert not has_standalone_worker(db)

    with ThreadPoolExecutor(max_workers=4) as pool:
        workers = [pool.submit(scan) for _ in range(4)]
        for worker in workers:
            worker.result()


def test_retry_after_remote_creation_and_git_only_mode(clean, monkeypatch, capsys):
    from dcp.cli.client import _LocalAppClient
    root = checkout(clean)
    git(root, "mv", "tests", "examples")
    git(root, "commit", "-m", "Move the example")
    db = clean / "state/db"
    monkeypatch.chdir(root)
    send = _LocalAppClient.request
    def interrupted(client, method, path, payload=None):
        if method == "POST" and path == "/v1/projects":
            raise OSError("simulated interruption during registration")
        return send(client, method, path, payload)
    with monkeypatch.context() as patch:
        patch.setattr(_LocalAppClient, "request", interrupted)
        assert main(["--db", str(db), "init"]) == 1
        assert "interruption" in json.loads(capsys.readouterr().err)["message"]
    canonical = git(root, "remote", "get-url", "dcp-local")
    assert not (root / ".dcp.toml").exists()
    result = cli(root, "--db", db, "init")
    assert result["repo_path"] == canonical and "git-only" in result["verify_mode"]
    assert result["verification"]["steps"][0]["argv"][0] == "git"


def test_remote_demo_uses_selected_core_and_bound_claim(clean, capsys, monkeypatch):
    """Run both client transports against the same project routes without opening a socket."""
    from dcp.cli import demo
    from dcp.cli.client import _LocalAppClient
    from dcp.core import StateDB
    from dcp.server import ControlPlaneApp, CoreHttpClient, WorkerPool

    app = ControlPlaneApp(StateDB(clean / "core/state.db"))
    router = _LocalAppClient(app)
    pool = WorkerPool(app, concurrency=1)
    def request(client, method, path, payload=None, **options):
        assert client.base_url == "http://localhost:9987"
        receipt = router.request(method, path, payload)
        if method == "POST" and path.endswith("/land"):
            assert payload["task_id"] == "T-1" and payload["claim_token"]
            assert pool.run_once(run_maintenance=False)
        return receipt

    def invoke(cwd, flags, words, *, expected=0):
        with monkeypatch.context() as patch:
            patch.chdir(cwd)
            assert main([*flags, *words]) == expected
            captured = capsys.readouterr()
            return json.loads(captured.err if expected else captured.out)

    monkeypatch.setattr(CoreHttpClient, "request", request)
    monkeypatch.setattr(demo, "_cli", invoke)
    try:
        assert main(["--core-url", "http://localhost:9987", "demo", "--json", "--dir", str(clean / "demo")]) == 0
        out = json.loads(capsys.readouterr().out)
        assert out["ui_url"] == f"http://localhost:9987/ui/projects/{out['project_id']}"
        assert out["tasks_after"] == {"T-1": "done", "T-2": "ready"}
        assert not (clean / "demo/state.sqlite3").exists()
    finally:
        app.workspaces.drain_warm_pool()


@pytest.mark.parametrize(("source", "status", "message"), [
    ("def test_bad(): assert False", "failed", "pip install pytest"),
    ("import unittest\nclass Case(unittest.TestCase):\n    def test_one(self): pass", "passed", "Ran 1 test"),
    ("# no collected tests", "failed", "collected zero tests"),
])
def test_init_without_pytest(clean, source, status, message):
    import venv
    root = checkout(clean)
    (root / "tests/test_small.py").write_text(source + "\n")
    git(root, "add", "tests")
    git(root, "commit", "-m", "set suite")
    isolated = clean / "no-pytest"
    venv.EnvBuilder(with_pip=False, symlinks=True).create(isolated)
    env = {**os.environ, "PATH": "/usr/bin:/bin", "PYTHONPATH": str(ROOT / "src")}
    proc = subprocess.run([str(isolated / "bin/python"), "-m", "dcp", "--db", str(clean / "state/db"), "init"],
                          cwd=root, env=env, capture_output=True, text=True, timeout=60)
    assert proc.returncode == (0 if status == "passed" else 1), proc.stderr
    result = json.loads(proc.stdout or proc.stderr)
    assert result["verification"]["status"] == status
    assert message in result.get("message", result["verification"]["steps"][0]["tail_excerpt"])


@pytest.mark.parametrize(("name", "content"), [
    ("pyproject.toml", "[tool.pytest.ini_options]\ntestpaths = ['spec']"),
    ("pytest.ini", "[pytest]"), ("conftest.py", ""), ("test_lone.py", "def test_bad(): assert False"),
    ("src/module_test.py", "def test_bad(): assert False"),
])
def test_pytest_markers_select_module_when_launcher_is_missing(clean, monkeypatch, name, content):
    if "/" in name:
        (clean / "pyproject.toml").touch()
        (clean / name).parent.mkdir()
    (clean / name).write_text(content)
    monkeypatch.setattr(shutil, "which", lambda _: None)
    assert detect_commands(clean) == [[sys.executable, "-m", "pytest", "-q"]]


def test_demo_resolves_symlinked_tempdir_without_dir_flag(clean, monkeypatch, capsys):
    from dcp.cli import demo as demo_mod
    real_dir = clean / "real-tmp"
    real_dir.mkdir()
    link_dir = clean / "link-tmp"
    link_dir.symlink_to(real_dir)
    demo_dir = link_dir / "dcp-demo-symlink"
    demo_dir.mkdir()
    real_mkdtemp = demo_mod.tempfile.mkdtemp
    used = {"done": False}
    def fake_mkdtemp(*args, **kwargs):
        if not used["done"] and str(kwargs.get("prefix", "")).startswith("dcp-demo-"):
            used["done"] = True
            return str(demo_dir)
        return real_mkdtemp(*args, **kwargs)
    monkeypatch.setattr(demo_mod.tempfile, "mkdtemp", fake_mkdtemp)
    assert main(["demo", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["broken"]["state"] == "failed"
    assert out["fixed"]["state"] == "succeeded"
    assert out["tasks_after"] == {"T-1": "done", "T-2": "ready"}


def test_init_rerun_preserves_verify_policy_and_skips_noop_patch(clean, monkeypatch, capsys):
    from dcp.cli.client import _LocalAppClient
    from dcp.core import ProjectSpec, StateDB
    from dcp.core.verify_policy import verify_executor
    from dcp.server import ControlPlaneApp

    root = checkout(clean)
    db = clean / "state/db"
    monkeypatch.chdir(root)
    assert main(["--db", str(db), "init", "--no-verify"]) == 0
    first = json.loads(capsys.readouterr().out)
    pid, repo_path = first["project_id"], first["repo_path"]

    def set_verify(verify_cfg):
        app = ControlPlaneApp(StateDB(db))
        cur = app.projects.get(pid).spec
        cfg = {**cur.config, "verify": verify_cfg}
        app.projects.update_config(ProjectSpec.from_dict({**cur.to_dict(), "config": cfg}))

    docker_verify = {
        "executor": "docker_host",
        "docker_image": "python:3.12",
        "repo_path": repo_path,
        "commands": [{"name": "unit", "cmd": ["pytest", "-q"]}],
    }
    set_verify(docker_verify)

    calls = []
    orig_request = _LocalAppClient.request

    def spy_request(client, method, path, payload=None):
        calls.append((method, path))
        return orig_request(client, method, path, payload)

    monkeypatch.setattr(_LocalAppClient, "request", spy_request)

    # Re-running `dcp init --no-verify` preserves docker_host config and issues no PATCH.
    assert main(["--db", str(db), "init", "--no-verify"]) == 0
    capsys.readouterr()
    assert not any(method == "PATCH" for method, _ in calls)
    stored = ControlPlaneApp(StateDB(db)).projects.get(pid).spec.config["verify"]
    assert stored == docker_verify

    # Strategy-inferred executor (no explicit `executor` or `commands`) is also preserved with no PATCH.
    strategy_verify = {"strategy": "python_monorepo", "repo_path": repo_path}
    set_verify(strategy_verify)
    calls.clear()
    assert main(["--db", str(db), "init", "--no-verify"]) == 0
    rerun_strategy = json.loads(capsys.readouterr().out)
    assert rerun_strategy["commands"] == []
    assert not any(method == "PATCH" for method, _ in calls)
    stored_strategy = ControlPlaneApp(StateDB(db)).projects.get(pid).spec.config["verify"]
    assert stored_strategy == strategy_verify
    assert "executor" not in stored_strategy
    assert verify_executor(stored_strategy) == "docker_host"

    # Explicit `--verify-cmd` updates only verify.commands while preserving executor & other verify keys.
    set_verify(docker_verify)
    calls.clear()
    assert main(["--db", str(db), "init", "--no-verify", "--verify-cmd", "python3 -m unittest"]) == 0
    capsys.readouterr()
    assert sum(1 for method, _ in calls if method == "PATCH") == 1
    stored_updated = ControlPlaneApp(StateDB(db)).projects.get(pid).spec.config["verify"]
    assert stored_updated["executor"] == "docker_host"
    assert stored_updated["docker_image"] == "python:3.12"
    assert stored_updated["commands"] == [{"name": "test-1", "cmd": ["python3", "-m", "unittest"]}]


def test_init_non_main_default_branch_and_scoped_worktree_gc(clean):
    root = clean / "trunk-repo"
    root.mkdir()
    git(root, "init", "-b", "trunk")
    git(root, "config", "user.name", "Developer")
    git(root, "config", "user.email", "demo@localhost")
    (root / "README.md").write_text("# Trunk\n")
    (root / "tests").mkdir()
    (root / "tests/test_trunk.py").write_text(
        "import unittest\nclass Trunk(unittest.TestCase):\n    def test_ok(self): self.assertEqual(1 + 1, 2)\n"
    )
    git(root, "add", ".")
    git(root, "commit", "-m", "Initial trunk commit")

    other = clean / "other-repo"
    other.mkdir()
    git(other, "init", "-b", "main")
    git(other, "config", "user.name", "Developer")
    git(other, "config", "user.email", "demo@localhost")
    (other / "README.md").write_text("# Other\n")
    git(other, "add", ".")
    git(other, "commit", "-m", "Initial other commit")

    db = clean / "state/db"
    mirrors = db.parent / "local_mirrors.json"
    init_trunk = cli(
        root, "--db", db, "init", "--verify-cmd",
        shlex.join([sys.executable, "-m", "unittest", "discover", "-s", "tests"]),
    )
    assert init_trunk["default_branch"] == "trunk"
    assert tomllib.loads((root / ".dcp.toml").read_text())["default_branch"] == "trunk"
    pid = init_trunk["project_id"]

    init_other = cli(other, "--db", db, "init", "--no-verify")
    other_wt = clean / "other-merged-wt"
    git(other, "worktree", "add", "--detach", str(other_wt), "dcp-local/main")

    added = cli(root, "--db", db, "task", "add", "--title", "Update README", "--paths", "README.md", "--ac", "Updated")
    tid = added["task"]["task_id"]
    claimed = cli(root, "--db", db, "task", "claim", "--id", tid, "--harness", "human", "--worktree",
                  "--worktree-dir", clean / "wts")
    wt = Path(claimed["worktree_path"])
    (wt / "README.md").write_text("# Trunk updated\n")
    git(wt, "commit", "-am", "Update README on trunk")
    landed = cli(wt, "--db", db, "land", "--wait")
    assert landed["operation"]["state"] == "succeeded"

    # Primary checkout fast-forwards from dcp-local <DEFAULT_BRANCH> (`trunk`).
    git(root, "pull", "--ff-only", "dcp-local", init_trunk["default_branch"])
    assert (root / "README.md").read_text() == "# Trunk updated\n"

    # Create an ancestor-merged clean worktree for trunk-repo alongside the recently squash-merged task worktree.
    merged_wt = clean / "trunk-merged-wt"
    git(root, "worktree", "add", "--detach", str(merged_wt), "dcp-local/trunk")

    gc = cli(root, "--db", db, "worktree", "gc", "--project", pid, "--apply", "--mirrors-file", mirrors)
    assert [p["project_id"] for p in gc["projects"]] == [pid]
    assert not merged_wt.exists()
    # Recently squash-merged worktree is not yet ancestor-merged or stale, so GC retains it safely.
    assert wt.exists()
    # Scoped GC must never touch the other registered project's eligible worktree.
    assert init_other["project_id"] != pid and other_wt.exists()

