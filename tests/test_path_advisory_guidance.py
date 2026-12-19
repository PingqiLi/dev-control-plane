"""A candidate preview predicts policy without creating a delivery or an observation."""
from dataclasses import replace
import json

import pytest

from dcp.cli.candidate_checks import preview_candidate, summarize_candidate
from dcp.cli.client import _LocalAppClient
from dcp.cli.main import main
from dcp.core import TaskSpec
from dcp.server.ui.prompt_templates import build_goal_prompt, build_worker_prompt
from test_candidate_checks import example, git


def configure(app, **options):
    spec = app.projects.get("demo").spec
    app.projects.update_config(replace(spec, config={**spec.config, "tasks": options, "protected_paths": ["sensitive"]}))


def inspect(example, capsys):
    assert main(example[2]) == 0
    result = json.loads(capsys.readouterr().out)
    assert not result["authoritative"] and result["evidence"] == "unknown"
    checklist = result["land_checklist"]
    assert checklist["path_evidence"]["verified"] is False
    return result, checklist["path_advisory"], "\n".join(checklist["summary"])


def test_adaptive_rename_add_caller_and_retraction(example, capsys):
    app, repo, args = example
    configure(app, path_mode="adaptive")
    task = app.tasks.get("demo", "T")
    result, hint, summary = inspect(example, capsys)
    assert result["outside_declared_scope"] == hint["automatic"] == ["shared.py"]
    assert result["new_checks"] == ["smoke"]
    assert "复核声明与租约" not in summary and "显式声明" not in summary
    assert "授权" not in summary and hint["authoritative"] is False

    git("checkout", "-qb", "caller", "main")
    (repo / "caller.py").write_text("read()\n")
    git("add", ".")
    git("commit", "-qm", "caller")
    base = git("rev-parse", "HEAD")
    args[args.index("--base") + 1] = base
    (repo / "caller.py").write_text("read(1)\n")
    (repo / "tests").mkdir()
    (repo / "tests/test_new.py").write_text("pass\n")
    git("add", ".")
    git("commit", "-qm", "extended scope")
    result, hint, summary = inspect(example, capsys)
    assert hint["automatic"] == ["caller.py", "tests/test_new.py"]
    assert not {"new_file_exception", "requires_declaration", "conflicts", "unknown"} & hint.keys()
    assert "声明与租约" not in summary and "核对计划外" not in summary
    git("checkout", "HEAD^", "--", "caller.py")
    git("rm", "tests/test_new.py")
    (repo / "service.py").write_text("print(5)\n")
    git("add", ".")
    git("commit", "-qm", "withdraw")
    result, hint, _ = inspect(example, capsys)
    assert result["outside_declared_scope"] == [] and "automatic" not in hint
    assert app.tasks.get("demo", "T") == task
    assert app.tasks.path_observations("demo", "T")["revision"] == 0
    assert not app.ops.list(project_id="demo") and not (repo / "never").exists()


@pytest.mark.parametrize("options,reason", [
    ({"path_mode": "strict"}, "显式声明"), ({"path_mode": "read_only"}, "项目只读"),
    ({"path_mode": "adaptive", "allow_new_sibling_splits": False}, "显式声明"),
    ({"path_mode": "adaptive", "adaptive_paths": ["src"]}, "显式声明"),
    ({"path_mode": "legacy"}, "显式声明"),
])
def test_disabled_exception_or_planning_boundary(example, capsys, options, reason):
    app, _, args = example
    configure(app, **options)
    result, hint, summary = inspect(example, capsys)
    assert "automatic" not in hint and reason in summary
    assert result["new_checks"] == ["smoke"]
    assert main([*args[:-1], "--text"]) == 0
    assert reason in capsys.readouterr().out


def test_protected_and_disallowed_test_additions(example, capsys):
    app, repo, _ = example
    configure(app, path_mode="adaptive", allow_new_test_files=False)
    for name in ("tests/test_new.py", "sensitive/new.py", "other/conftest.py"):
        target = repo / name
        target.parent.mkdir()
        target.write_text("pass\n")
    git("add", ".")
    git("commit", "-qm", "restricted")
    _, hint, summary = inspect(example, capsys)
    assert hint["protected"] == ["other/conftest.py", "sensitive/new.py"]
    assert set(hint["requires_declaration"]) == {"tests/test_new.py", *hint["protected"]}
    assert "受保护" in summary and "授权" in summary and hint["automatic"] == ["shared.py"]


@pytest.mark.parametrize("shared", [False, True])
def test_only_live_relevant_conflicts_appear(example, capsys, shared):
    app, _, _ = example
    configure(app, path_mode="adaptive", shared_non_exclusive_paths=["shared.py"] if shared else [])
    for name in ("shared.py", "irrelevant.py"):
        app.tasks.add_task("demo", TaskSpec(name, name, owned_paths=(name,)))
        app.tasks.claim_task("demo", name, owner_thread="privileged-peer-session", harness="codex")
    result, hint, summary = inspect(example, capsys)
    assert hint["conflicts"] == [{"path": "shared.py", "holder_task_id": "shared.py"}]
    assert "跟踪原操作" in summary and "privileged-peer-session" not in json.dumps(result)
    assert "irrelevant.py" not in json.dumps(result) and "automatic" not in hint
    app.tasks.requeue_task("demo", "shared.py")
    _, hint, summary = inspect(example, capsys)
    assert "conflicts" not in hint and "跟踪原操作" not in summary


def test_older_core_and_missing_evidence_never_imply_permission(example):
    app, _, args = example
    configure(app, path_mode="adaptive")
    current = _LocalAppClient(app)

    class EarlierCore:
        def request(self, method, url):
            result = current.request(method, url)
            result["context"]["candidate_checklist"].pop("path_advisory")
            return result

    base = args[args.index("--base") + 1]
    old = preview_candidate(EarlierCore(), "demo", "T", base, "HEAD")
    assert old["outside_declared_scope"] == ["shared.py"] and old["new_checks"] == ["smoke"]
    assert "项目指南" in " ".join(old["land_checklist"]["summary"])
    assert old["authoritative"] is False
    query = {"view": "candidate", "files": '["shared.py"]', "base_sha": base, "commit_sha": git("rev-parse", "HEAD")}
    path = "/v1/projects/demo/tasks/T/context"
    response = app.dispatch("GET", path, query=query)
    assert response.status == 200
    packet = response.body["context"]
    info = packet["candidate_checklist"]["path_advisory"]
    assert info["unknown"] == ["shared.py"] and "automatic" not in info
    info.update(inputs_complete=True, automatic=["shared.py"])
    stale = summarize_candidate(packet, ["shared.py"], base, "0"*40, None)
    assert "信息不完整" in " ".join(stale["land_checklist"]["summary"])
    for bad in ("true", "null", "[true]", "[-1]", "[2]", "[0,0]"):
        invalid = app.dispatch("GET", path, query={**query, "added_indices": bad})
        assert invalid.status == 400, (bad, invalid.status)
    assert "path_advisory" not in app.dispatch("GET", path, query={"view": "author"}).body["context"]


@pytest.mark.parametrize("mode", ["adaptive", "strict", "legacy"])
def test_copyable_prompts_and_guides_distinguish_recovery_from_an_operator_decision(example, mode):
    app, _, _ = example
    configure(app, path_mode=mode)
    route = "/v1/projects/demo/guide"
    for compact in ("true", "false"):
        guide = app.dispatch("GET", route, query={"compact": compact}).body
        for text in ("path wait", "base advances", "merge conflicts", "Reproduce review findings",
                     "infrastructure failures", "within budget", "uncertain operation", "mandatory signoff"):
            assert text in guide["markdown"]
    caps = guide["path_capabilities"]
    for prompt in (build_worker_prompt("demo", path_capabilities=caps),
                   build_worker_prompt("demo", task_id="T", path_capabilities=caps),
                   build_goal_prompt("demo", anchor_task_ids=("T",), path_capabilities=caps)):
        assert "重试仍失败" not in prompt
        for text in ("等待超时", "主干推进", "并行合并冲突", "对端任务契约", "可复现的返工", "基础设施", "按预算", "停止重试",
                     "需求矛盾", "授权", "人工签收", "uncertain", "dcp status --project demo --operation"):
            assert text in prompt
        assert ("DCP 在交付时自动检查" in prompt) == (mode == "adaptive")


def test_many_conflicts_report_the_limit_without_granting_the_rest(example):
    app, _, args = example
    configure(app, path_mode="adaptive")
    files = [f"private/file-{n}.py" for n in range(20)]
    app.tasks.add_task("demo", TaskSpec("peer", "Other writer", owned_paths=("private",)))
    app.tasks.claim_task("demo", "peer", owner_thread="other", harness="codex")
    base, head = args[args.index("--base") + 1], git("rev-parse", "HEAD")
    response = app.dispatch("GET", "/v1/projects/demo/tasks/T/context", query={
        "view": "candidate", "files": json.dumps(files), "added_indices": "[]", "base_sha": base, "commit_sha": head,
    })
    assert response.status == 200
    preview = summarize_candidate(response.body["context"], files, base, head, None)["land_checklist"]
    hint = preview["path_advisory"]
    assert hint["conflicts_truncated"] and len(hint["conflicts"]) == 16
    assert not hint["inputs_complete"] and "automatic" not in hint
    assert "仅列出前 16 项" in " ".join(preview["summary"])
