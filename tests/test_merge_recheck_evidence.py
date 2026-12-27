"""Real Git races after a full integration has already covered a global trigger."""
from dataclasses import replace
import sys

import pytest

from dcp.core.contracts import CheckCommand
from test_land_fencing import _git, _push_branch_commit
from test_parallel_merge_preview import _all_runs, execute
from test_pipe_352_optimizations import _disjoint_app


@pytest.mark.parametrize("case", [
    "unrelated", "overlap", "regression", "global", "missing", "superseded", "candidate_failed",
    "no_reuse", "changed_image", "changed_command", "new_lane", "conflict", "twice", "stopped", "missing_log",
])
def test_recheck_after_main_advances(tmp_path, monkeypatch, case):
    app, bare, work, claim, head, live = _disjoint_app(
        tmp_path, main_change={"tests/conftest.py": "# global\n"},
        commands=[
            {"name": "stable", "cmd": [sys.executable, "-c", "print('done')"], "input_paths": ["src/a"]},
            {"name": "other", "cmd": [sys.executable, "-c",
                "from pathlib import Path; assert 'bad' not in Path('src/b/other.py').read_text()"],
             "input_paths": ["src/b"]},
        ],
    )
    svc = app.verifier
    provider = app.plugins.get(app.projects.get("demo").spec.adapter).verify
    verify, build, find = svc.execute_spec, provider.build_run_spec, svc.latest_for_commit
    integrations, moved = [], []

    def advance(spec, plan, **options):
        result = verify(spec, plan, **options)
        if plan.commit_sha == head:
            return result
        integrations.append(result)
        if len(integrations) == 1:
            changes = {
                "overlap": {"src/b/other.py": "OTHER = 2\n"},
                "regression": {"src/b/other.py": "# bad\n"},
                "twice": {"src/b/other.py": "OTHER = 3\n"},
                "global": {"tests/conftest.py": "# global again\n"},
                "conflict": {"src/a/mod.py": "VAL = 3\n"},
            }.get(case, {"docs/note.md": "unrelated\n"})
            moved.append(_push_branch_commit(work, live, "main", changes, "second base"))
        elif case == "twice" and len(integrations) == 2:
            moved.append(_push_branch_commit(work, moved[0], "main", {"docs/note.md": "note\n"}, "third base"))
        return result

    def select(*args, **kw):
        plan = build(*args, **kw)
        if not moved:
            return plan
        if case == "changed_image":
            return replace(plan, shared_cache_key="new-environment")
        if case == "changed_command":
            return replace(plan, commands=(plan.commands[0], replace(plan.commands[1], argv=("false",))))
        if case == "new_lane":
            return replace(plan, commands=(*plan.commands, CheckCommand("new", ("false",), input_paths=("src/a",))))
        return plan

    def lookup(*args, **kw):
        result = find(*args, **kw)
        if result and moved:
            if case == "candidate_failed" and result.commit_sha == head:
                return replace(result, status="failed")
            if result.run_id == integrations[0].run_id:
                if case == "superseded":
                    return replace(result, status="failed")
                if case == "missing":
                    return replace(result, evidence_cas_sha256="0" * 64)
                stable, other = result.steps
                if case == "stopped":
                    return replace(result, steps=(stable, replace(other, stop_reason="fail_fast")))
                if case == "missing_log":
                    return replace(result, steps=(stable, replace(other, stdout_cas_sha256="0" * 64)))
        return result

    monkeypatch.setattr(svc, "execute_spec", advance)
    monkeypatch.setattr(provider, "build_run_spec", select)
    monkeypatch.setattr(svc, "latest_for_commit", lookup)
    try:
        op = execute(app, claim, head, **({"allow_reuse": False} if case == "no_reuse" else {}))
        assert integrations[0].status == "passed" and not any(s.cached for s in integrations[0].steps)
        if case in ("regression", "new_lane", "changed_command", "candidate_failed", "conflict"):
            assert op.state == "failed" and _git(bare, "rev-parse", "main") == moved[-1]
            if case in ("conflict", "candidate_failed"):
                assert len(integrations) == 1
                return
            assert integrations[-1].status == "failed"
        else:
            assert op.state == "succeeded", op.error
            assert _git(bare, "rev-parse", "main^") == moved[-1]
        proof = op.result["merge_preview"]
        if case in ("unrelated", "twice"):
            assert len(integrations) == (1 if case == "unrelated" else 2)
            assert proof["basis"] == "disjoint_merge"
            assert proof["previous_integration_run_id"] == proof["reused_from_run_id"] == integrations[-1].run_id
        else:
            assert len(_all_runs(app)) == 3
            cached = {s.name for s in integrations[1].steps if s.cached}
            if case in ("overlap", "regression", "changed_command", "new_lane", "missing_log"):
                assert cached == ({"stable", "other"} if case == "new_lane" else {"stable"})
                assert proof["reused_from_run_id"] == integrations[0].run_id
            else:
                assert not cached
    finally:
        app.workspaces.close()
        app.db.close()
