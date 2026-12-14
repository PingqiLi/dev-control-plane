"""Profile, diff baseline and timeout contracts through the two review entry points."""
import json
import subprocess
import time
from types import SimpleNamespace

import pytest

from dcp.executors import acceptance_reviewer as review


def test_mixed_batch_keeps_each_profile_and_model_focus_with_its_task():
    common = {
        "author_model": "example-model",
        "description": "Authoritative requirements",
        "issue_body": "Outdated requirements",
        "acceptance": ["Required result"],
        "context": {"goal_alignment": {"unaccepted_items": [{"code": "C", "outcome": "Bound result"}]}},
    }
    prompt = review.build_batch_acceptance_prompt(
        "demo", [
            {**common, "task_id": "A"},
            {**common, "task_id": "B", "context": {**common["context"], "review_profile": "artifact_integrity"}},
        ],
        author_model_review_prompts={"example-model": "Configured model focus"},
    )
    public, tasks = prompt.split("\n<tasks_under_review>\n")
    code, artifact = tasks.split("### Task `B`")
    assert "live CLI/server/runtime" not in public + artifact
    assert "Configured model focus" in code and "Configured model focus" not in artifact
    assert "static import-contracts" in code.replace("\n", " ")
    assert "mocks" in code and "swallowed exceptions" in code
    for block, profile in ((code, "code_strict"), (artifact, "artifact_integrity")):
        assert block.index(profile) < block.index("Full task scope") < block.index("Required result")
        assert block.index("Bound result") < block.index("<severity_and_verdict_rubric>") < block.index("Stop after")
        assert block.count("Authoritative requirements") == 1 and "Outdated requirements" not in block
        assert "Review round: `R1`" in block
    for phrase in ("redline", "spot-checks", "provenance", "downstream consumer", "ordinary minor"):
        assert phrase in artifact


@pytest.fixture
def history(tmp_path):
    git = ["git", "-C", str(tmp_path)]
    subprocess.run([*git, "init", "-q", "-b", "main"], check=True)
    commits = []
    for i, (branch, parent, filename) in enumerate([
        ("main", "", "base.txt"), ("main", "from :1\n", "original.txt"),
        ("main", "from :2\n", "repair.txt"), ("side", "from :1\n", "unrelated.txt"),
    ], 1):
        commits.append(f"commit refs/heads/{branch}\nmark :{i}\ncommitter Test <t@example.org> {i} +0000\n"
                       f"data 1\n{i}\n{parent}M 100644 inline {filename}\ndata 2\nx\n\n")
    subprocess.run([*git, "fast-import", "--quiet"], input="".join(commits), text=True, check=True)
    base, prior, head, tree, side = subprocess.check_output(
        [*git, "rev-parse", "main~2", "main~1", "main", "main^{tree}", "side"], text=True,
    ).splitlines()
    subprocess.run([*git, "read-tree", "--reset", "-u", "main"], check=True)
    return base, prior, head, tree, side


@pytest.mark.parametrize("pre_land", [False, True], ids=["batch", "pre-land"])
@pytest.mark.parametrize("baseline", ["delta", "empty", "unreachable", "incomparable", "changed AC"])
def test_review_uses_exactly_one_pinned_range(tmp_path, monkeypatch, history, pre_land, baseline):
    base, prior, head, tree, side = history
    previous = {"empty": head, "unreachable": "f" * 40, "incomparable": side}.get(baseline, prior)
    packet = {
        "task_id": "T", "project_id": "demo", "review_profile": "artifact_integrity",
        "locked_rework_version": 2, "locked_rework_findings": [{"finding_id": "F", "detail": "Missing total"}],
        "candidate_base_sha": base, "commit_sha": head, "prior_review_sha": previous,
        "bounded_diff": "STALE FULL PATCH", "rereview_delta_diff": "STALE DELTA", "diff_stat": "STALE STAT",
        "context": {"lock_rework_rounds": 1, "review_profile": "code_strict"},
        "rework_rebuttals": [{"finding_id": "F", "commit_sha": head, "evidence": "Recomputed total"}],
    }
    if baseline == "changed AC":
        packet["context"]["rereview_full_fallback_reason"] = "changed AC requires a full audit"
    prompts = []
    timeouts = []

    def reviewer(profile, *, prompt, workdir):
        prompts.append(prompt)
        timeouts.append(profile.timeout_sec)
        return {
            "ok": True, "elapsed_s": 1, "profile": profile.to_dict(), "prompt_sha256": "a" * 16,
            "payload": {"results": [{
                "task_id": "T", "verdict": "pass", "findings": [], "questions": [], "summary": "verified",
                "locked_finding_statuses": [{"finding_id": "F", "status": "closed", "evidence": "total verified"}],
            }], "out_of_scope_proposals": []},
        }

    monkeypatch.setattr(review, "run_reviewer_profile", reviewer)
    if pre_land:
        verdict = review.run_pre_land_candidate_review(
            task_packet=packet, workdir=tmp_path, head_sha=head, candidate_tree_oid=tree, base_sha=base,
            project_config={
                "review": {
                    "pre_land": {"reviewer_timeout_seconds": 900},
                    "post_land": {"default_reviewers": ["claude_opus_high"], "auto_route_by_author": False},
                },
            },
        )
        assert verdict["verdict"] == "pass"
        assert timeouts == [900]
    else:
        review.run_per_task_reviewers_parallel(
            [review.ReviewerProfile("r", "agy", "m", "high")], workdir=tmp_path, project_id="demo", task_packets=[packet],
        )
    prompt, = prompts
    assert "STALE" not in prompt and prompt.count("```diff") == 1
    assert "Review profile: `artifact_integrity`. Review round: `R3+`" in prompt
    assert "Recomputed total" in prompt
    if baseline in ("delta", "empty"):
        assert f"git diff {previous}..{head} -- <path>" in prompt
        assert "original.txt" not in prompt and f"{base}..{head}" not in prompt
        assert "only the frozen findings and metrics directly affected" in prompt
        if baseline == "delta":
            assert "diff --git a/repair.txt" in prompt and "repair.txt |" in prompt
        else:
            assert "(empty)" in prompt and "repair.txt" not in prompt
    else:
        assert f"git diff {base}..{head} -- <path>" in prompt and f"{previous}..{head}" not in prompt
        assert "Full audit fallback" in prompt and baseline in prompt
        assert "diff --git a/original.txt" in prompt and "diff --git a/repair.txt" in prompt


@pytest.mark.parametrize("cli", ["agy", "codex", "claude-code"])
@pytest.mark.parametrize(("override", "remaining", "effective"), [(1500, None, 1500), (1500, 60, 60), (None, None, 600)])
def test_effective_timeout_reaches_cli_and_outer_subprocess(tmp_path, monkeypatch, cli, override, remaining, effective):
    calls = []
    payload = json.dumps({"results": [{"task_id": "T", "verdict": "pass", "findings": []}]})

    class Process:
        returncode = 0

        def __init__(self, argv, **kwargs):
            self.argv = argv

        def communicate(self, *, input, timeout):
            calls.append((self.argv, timeout))
            return payload, ""

    def run(argv, **kwargs):
        calls.append((argv, kwargs["timeout"]))
        return subprocess.CompletedProcess(argv, 0, payload, "")

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(subprocess, "Popen", Process)
    runs = review.run_per_task_reviewers_parallel(
        [review.ReviewerProfile("r", cli, "m", "high", binary="review-cli")], project_id="demo",
        workdir=tmp_path, task_packets=[{"task_id": "T"}], per_attempt_timeout_cap_sec=override,
        deadline_monotonic=time.monotonic() + remaining if remaining else None,
    )
    assert runs[0]["ok"]
    assert runs[0]["profile"]["timeout_sec"] == effective
    (argv, outer_timeout), = calls
    if cli == "agy":
        assert outer_timeout == effective + 30
        assert argv[argv.index("--print-timeout") + 1] == f"{effective}s"
    else:
        assert outer_timeout == pytest.approx(effective, abs=0.1)


def test_pre_land_timeout_override_applies_to_http_custom_cmd_and_acp(tmp_path, monkeypatch):
    import io
    from urllib import request
    from dcp.executors.reviewer_profiles import resolve_reviewer_profiles
    from dcp.harnesses import acp as acp_mod

    verdict = {"results": [{"task_id": "T", "verdict": "pass", "findings": []}], "out_of_scope_proposals": []}
    local = tmp_path / "harnesses.toml"
    local.write_text(
        '[harnesses.http-rev.http_llm]\n'
        'api_base = "https://mock.invalid/v1"\n'
        'api_key_env = "MOCK_KEY"\n'
        'wire_format = "openai"\n'
        'timeout_sec = 30\n'
        '[harnesses.cmd-rev]\n'
        'family = "custom"\n'
        'timeout_sec = 30\n'
        'readonly_cmd = ["custom-cli", "--timeout", "{timeout_sec}"]\n'
        '[harnesses.acp-rev]\n'
        'family = "acp-fam"\n'
        'timeout_sec = 30\n'
        'acp_cmd = ["acp-cli", "--timeout", "{timeout_sec}"]\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("DCP_HARNESSES_FILE", str(local))
    monkeypatch.setenv("MOCK_KEY", "k")
    cfg = {
        "review": {
            "post_land": {
                "reviewers": {
                    "r_http": {"cli": "http-rev", "model": "m-http", "family": "http"},
                    "r_cmd": {"cli": "cmd-rev", "model": "m-cmd", "family": "custom"},
                    "r_acp": {"cli": "acp-rev", "model": "m-acp", "family": "acp-fam"},
                },
            },
        },
    }
    profiles = resolve_reviewer_profiles(cfg)

    # 1. HTTPReviewer preserves harness timeout_sec without override, honors 1500s override, and respects deadline.
    http_timeouts = []
    reply = json.dumps({"choices": [{"message": {"content": json.dumps(verdict)}}]}).encode()
    monkeypatch.setattr(
        request, "build_opener",
        lambda *_: SimpleNamespace(open=lambda req, *, timeout: (http_timeouts.append(timeout), io.BytesIO(reply))[1]),
    )
    no_override = review.run_per_task_reviewers_parallel(
        [profiles["r_http"]], project_id="demo", workdir=tmp_path, task_packets=[{"task_id": "T"}],
    )
    assert no_override[0]["ok"] and http_timeouts == [30]

    overridden = review.run_per_task_reviewers_parallel(
        [profiles["r_http"]], project_id="demo", workdir=tmp_path, task_packets=[{"task_id": "T"}],
        per_attempt_timeout_cap_sec=1500,
    )
    assert overridden[0]["ok"] and overridden[0]["profile"]["timeout_sec"] == 1500 and http_timeouts[-1] == 1500

    clamped = review.run_per_task_reviewers_parallel(
        [profiles["r_http"]], project_id="demo", workdir=tmp_path, task_packets=[{"task_id": "T"}],
        per_attempt_timeout_cap_sec=1500, deadline_monotonic=time.monotonic() + 45,
    )
    assert clamped[0]["ok"] and clamped[0]["profile"]["timeout_sec"] == 45 and http_timeouts[-1] == 45

    # 2. Custom readonly_cmd receives 1500s in template placeholder and outer subprocess timeout.
    cmd_calls = []

    class Process:
        returncode = 0

        def __init__(self, argv, **kwargs):
            self.argv = argv

        def communicate(self, *, input, timeout):
            cmd_calls.append((self.argv, timeout))
            return json.dumps(verdict), ""

    monkeypatch.setattr(subprocess, "Popen", Process)
    cmd_runs = review.run_per_task_reviewers_parallel(
        [profiles["r_cmd"]], project_id="demo", workdir=tmp_path, task_packets=[{"task_id": "T"}],
        per_attempt_timeout_cap_sec=1500,
    )
    assert cmd_runs[0]["ok"] and cmd_runs[0]["profile"]["timeout_sec"] == 1500
    (cmd_argv, cmd_timeout), = cmd_calls
    assert cmd_argv == ["custom-cli", "--timeout", "1500"]
    assert cmd_timeout == pytest.approx(1500, abs=0.1)

    # 3. ACPHeadlessRunner receives 1500s timeout in both argv and client deadline and reports it in reviewer_runs.
    acp_calls = []

    def fake_run(self, argv, env, cwd, prompt, target=None):
        acp_calls.append((argv, self.deadline - time.monotonic()))
        self.chunks.append(json.dumps(verdict))
        self.returncode = 0
        return {"stopReason": "end_turn"}

    monkeypatch.setattr(acp_mod._Client, "run", fake_run)
    acp_runs = review.run_per_task_reviewers_parallel(
        [profiles["r_acp"]], project_id="demo", workdir=tmp_path, task_packets=[{"task_id": "T"}],
        per_attempt_timeout_cap_sec=1500,
    )
    assert acp_runs[0]["ok"] and acp_runs[0]["profile"]["timeout_sec"] == 1500
    (acp_argv, acp_remaining), = acp_calls
    assert acp_argv == ["acp-cli", "--timeout", "1500"]
    assert acp_remaining == pytest.approx(1500, abs=5)


def test_codex_gets_full_attempt_before_termination_grace(tmp_path, monkeypatch):
    from dcp.harnesses import headless as reviewer_harnesses

    now = [0.0]
    events = []

    class Process:
        returncode = 0

        def __init__(self, *args, **kwargs):
            pass

        def communicate(self, *, input, timeout):
            events.append(("wait", timeout))
            if now[0] == 0:
                now[0] += timeout
                raise subprocess.TimeoutExpired("review-cli", timeout)
            return "", ""

        def terminate(self):
            events.append(("terminate", now[0]))

    monkeypatch.setattr(reviewer_harnesses, "time", SimpleNamespace(time=time.time, monotonic=lambda: now[0]))
    monkeypatch.setattr(subprocess, "Popen", Process)
    run = reviewer_harnesses.run_readonly_harness_json(
        review.ReviewerProfile("r", "codex", "m", "high", timeout_sec=900, binary="review-cli"),
        prompt="check", schema={}, workdir=tmp_path,
    )
    assert events == [("wait", 900), ("terminate", 900), ("wait", 30)]
    assert not run["ok"] and run["error"] == "timeout after 900s"


def test_delta_baseline_uses_latest_rejection_and_skips_non_reject_verdicts():
    packet = {"context": {"review_feedback": {"at": 1, "commit_sha": "older", "verdict": "reject"},
                          "last_acceptance_review": {"at": 2, "commit_sha": "latest", "verdict": "reject"}}}
    assert review.extract_task_rereview_meta(packet)["prior_review_sha"] == "latest"
    packet["context"]["last_acceptance_review"]["verdict"] = "needs_human"
    assert review.extract_task_rereview_meta(packet)["prior_review_sha"] == "older"
