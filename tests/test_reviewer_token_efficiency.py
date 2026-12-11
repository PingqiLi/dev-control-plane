"""Policy, prompt and scheduler contracts for opt-in reviewer token savings."""

from __future__ import annotations

import json
import re
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from dcp.executors import (
    BATCH_VERDICT_SCHEMA,
    ReviewerCooldownStore,
    ReviewerProfile,
    acceptance_batch_policy,
    build_batch_acceptance_prompt,
    merge_batch_verdicts,
    plan_review_cohorts,
    resolve_effective_task_paths,
    run_per_task_reviewers_parallel,
    select_reviewers_for_task,
)
from dcp.executors import acceptance_reviewer as reviewer


FIRST = ReviewerProfile("first", "agy", "claude", "high", family="claude")
SECOND = ReviewerProfile("second", "agy", "gemini", "high", family="gemini")
THIRD = ReviewerProfile("third", "codex", "gpt", "high", family="gpt")
CATALOG = {p.profile_id: p for p in (FIRST, SECOND, THIRD)}
FINDING = {"severity": "major", "confidence": 0.85, "location": "lib/a:12", "detail": "missing return"}


def task(tid="T-1", **fields):
    return {"task_id": tid, "title": tid, "owned_paths": [], **fields}


def result(tid, verdict="pass", findings=()):
    return {"task_id": tid, "verdict": verdict, "summary": verdict, "findings": list(findings), "questions": []}


def install_reviewer(monkeypatch, respond):
    calls = []

    def run(profile, *, prompt, workdir):
        target = prompt.split("\n<tasks_under_review>\n")[1].split("\n</tasks_under_review>")[0]
        tids = re.findall(r"^### Task `([^`]+)`", target, flags=re.M)
        calls.append((profile.profile_id, tids))
        reply = respond(profile, tids, prompt)
        if isinstance(reply, dict):
            return {"profile": profile.to_dict(), **reply}
        return {"profile": profile.to_dict(), "ok": True, "payload": {"results": reply, "out_of_scope_proposals": []}}

    monkeypatch.setattr(reviewer, "run_reviewer_profile", run)
    return calls


def test_shared_cooldown_store_persistence_expiry_and_cleanup(tmp_path):
    store = ReviewerCooldownStore(tmp_path)
    assert store.active_cooldowns(now=0) == {}
    record = store.record_cooldown("A", "quota_exhausted", now=0, ttl_sec=10, reason="quota")
    assert record["until"] == 10
    store.record_cooldown("B", "cli_unavailable", now=0)
    reopened = ReviewerCooldownStore(tmp_path)
    assert reopened.active_cooldowns(now=4)["A"] == {
        "profile_id": "A", "until": 10, "remaining_sec": 6, "reason": "quota", "category": "quota_exhausted",
    }
    reopened.record_cooldown("B", "quota_exhausted", now=5, ttl_sec=0)
    assert reopened.active_cooldowns(now=10) == {}
    assert store.prune_expired(now=9) == 1
    assert store.clear_profile("A")
    assert not reopened.clear_profile("A")
    assert reopened.prune_expired(now=10) == 0
    assert json.loads((tmp_path / "reviewer_cooldowns.json").read_text()) == {}


def test_cooldown_concurrent_writers_and_atomic_replace_failure(tmp_path, monkeypatch):
    def write(i):
        ReviewerCooldownStore(tmp_path).record_cooldown(str(i), "cli_unavailable", now=1)

    with ThreadPoolExecutor(8) as pool:
        list(pool.map(write, range(16)))
    store = ReviewerCooldownStore(tmp_path)
    before = store.active_cooldowns(now=1)
    assert set(before) == {str(i) for i in range(16)}

    def fail_replace(src, dest):
        raise OSError("disk failure")

    monkeypatch.setattr("dcp.executors.acceptance_checkpoint.os.replace", fail_replace)
    with pytest.raises(OSError, match="disk failure"):
        store.clear_profile("0")
    assert store.active_cooldowns(now=1) == before
    assert not list(tmp_path.glob("*.tmp"))


def test_effective_paths_from_packet_sources_and_diff_stat(monkeypatch, tmp_path):
    def unexpected_git(*args, **kwargs):
        pytest.fail("git called despite available packet evidence")

    monkeypatch.setattr(subprocess, "run", unexpected_git)
    pkt = task(effective_paths=["./lib/a:12", ""], owned_paths=["lib/a", "lib/b"],
               changed_files=[r"lib\c", "lib/b"], context={"completion_summary": {"changed_files": ["src/d"]}},
               diff_stat="unused | 2 +")
    assert resolve_effective_task_paths(pkt, workdir=tmp_path) == ["lib/a", "lib/b", "lib/c", "src/d"]
    assert resolve_effective_task_paths(task(diff_stat="title\n ./a b | 1 +\n a b | 1 +\n c | 2 --\n2 files changed"),
                                        workdir=tmp_path) == ["a b", "c"]
    assert resolve_effective_task_paths(task(), workdir=tmp_path) == []


def test_effective_paths_git_fallback_and_timeout(monkeypatch, tmp_path):
    sha = "abcd123"
    pkt = task(context={"recent_commits": [{"commit_sha": sha}]})

    def git(cmd, **kw):
        assert cmd == ["git", "-C", str(tmp_path), "diff-tree", "--no-commit-id", "--name-only",
                       "-r", "-m", "--first-parent", sha]
        assert kw["timeout"] == 5
        return subprocess.CompletedProcess(cmd, 0, "./a/b\na/b\nc\n")

    monkeypatch.setattr(subprocess, "run", git)
    assert resolve_effective_task_paths(pkt, workdir=tmp_path) == ["a/b", "c"]

    def timeout(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, 5)

    monkeypatch.setattr(subprocess, "run", timeout)
    assert resolve_effective_task_paths(pkt, workdir=tmp_path) == []


def test_policy_defaults_and_normalization():
    defaults = {
        "execution_mode": "parallel", "coalesce_fallback_pack": False, "coalesce_fallback_max_paths": 5,
        "lightweight_single_reviewer": False, "single_reviewer_min_priority": 25, "single_reviewer_max_paths": 4,
        "single_reviewer_labels": ["review:followup", "review:out-of-scope"], "precompute_diff_max_chars": 0,
        "quota_cooldown_sec": 1800,
    }
    assert defaults.items() <= acceptance_batch_policy(None).items()
    cfg = {
        "execution_mode": " eSCALating ", "coalesce_fallback_pack": True, "coalesce_fallback_max_paths": 0,
        "lightweight_single_reviewer": True, "single_reviewer_min_priority": "32", "single_reviewer_max_paths": -1,
        "single_reviewer_labels": [" Review:Small ", ""], "precompute_diff_max_chars": -1, "quota_cooldown_sec": -1,
    }
    normalized = acceptance_batch_policy({"review": {"post_land": cfg}})
    assert {k: normalized[k] for k in cfg} == {
        **cfg, "execution_mode": "escalating", "coalesce_fallback_max_paths": 1,
        "single_reviewer_min_priority": 32, "single_reviewer_max_paths": 1, "single_reviewer_labels": ["review:small"],
        "precompute_diff_max_chars": 0, "quota_cooldown_sec": 0,
    }
    assert acceptance_batch_policy({"review": {"post_land": {"execution_mode": "unknown"}}})["execution_mode"] == "parallel"


@pytest.mark.parametrize(("fields", "single"), [
    ({"changed_files": ["a", "b", "c", "d"], "priority": 25}, True),
    ({"changed_files": list("abcde")}, False),
    ({"labels": [" ReView:Followup "]}, True),
    ({"context": {"source": "acceptance_proposal"}}, True),
    ({"changed_files": ["a"], "priority": 24}, False),
    ({"labels": ["review:followup"], "context": {"review_reject_count": 1}}, False),
    ({"changed_files": ["a"], "context": {"goal_alignment": {"unaccepted_items": [{"id": "x"}]}}}, False),
    ({}, False),
])
def test_risk_tiered_routing(fields, single):
    policy = acceptance_batch_policy({"review": {"post_land": {"lightweight_single_reviewer": True}}})
    assert select_reviewers_for_task(task(**fields), "gpt", CATALOG, policy=policy) == ([FIRST] if single else [FIRST, SECOND])


def test_routing_cooldown_fallback_preserves_disabled_profiles():
    pkt = task(changed_files=["a"])
    assert select_reviewers_for_task(pkt, "gpt", CATALOG) == [FIRST, SECOND]
    # One heterogeneous reviewer remains healthy -> stay strictly heterogeneous.
    assert select_reviewers_for_task(pkt, "gpt", CATALOG, cooldown_profiles=["first"]) == [SECOND]
    # All heterogeneous reviewers unavailable (disabled/cooling) -> fall back to healthy same-family reviewer by default.
    assert select_reviewers_for_task(pkt, "gpt", CATALOG, cooldown_profiles=["second"], disabled_profiles=["first"]) == [THIRD]
    assert select_reviewers_for_task(pkt, "gpt", CATALOG, disabled_profiles=["first", "second"]) == [THIRD]
    # Explicit strict opt-out preserves no-same-family routing and never picks disabled profiles.
    no_same = {"allow_same_family_failover": False}
    assert select_reviewers_for_task(
        pkt, "gpt", CATALOG, policy=no_same, cooldown_profiles=["second"], disabled_profiles=["first"]
    ) == [SECOND]
    assert select_reviewers_for_task(
        pkt, "gpt", CATALOG, policy=no_same, disabled_profiles=["first", "second"]
    ) == []
    # Disabled same-family reviewer is still never picked.
    assert select_reviewers_for_task(pkt, "gpt", CATALOG, disabled_profiles=["first", "second", "third"]) == []


def test_fallback_packing_prefers_affinity_and_respects_caps():
    a = task("T-1", effective_paths=["pkg/x/a"])
    b = task("T-2", effective_paths=["other/b"])
    c = task("T-3", effective_paths=["pkg/x/c"])
    assert plan_review_cohorts([b, a, c]) == [[b], [a, c]]
    assert plan_review_cohorts([b, a], fallback_pack_enabled=True) == [[b, a]]
    pack = {"fallback_pack_enabled": True, "fallback_pack_max_paths": 1}
    # A later affinity match outranks an earlier unrelated candidate.
    related = task("T-4", effective_paths=["pkg/x/a"], review_reject_count=1)
    assert plan_review_cohorts([b, related, c], **pack) == [[b], [related, c]]
    assert plan_review_cohorts([a, b], max_paths=1, **pack) == [[a], [b]]
    assert plan_review_cohorts([a, b, c], max_tasks=2, **pack) == [[a, b], [c]]
    long_a, long_b = ({**p, "description": "x" * 1100} for p in (a, b))
    assert plan_review_cohorts([long_a, long_b], max_prompt_chars=2000, **pack) == [[long_a], [long_b]]
    for other in [task(), {**b, "review_reject_count": 1}, {**b, "locked_rework_findings": ["x"]},
                  {**b, "effective_paths": ["other/b", "other/c"]}]:
        assert plan_review_cohorts([a, other], **pack) == [[a], [other]]
    large = task("T-5", effective_paths=["one", "two"])
    assert plan_review_cohorts([large, a], **pack) == [[large], [a]]


@pytest.mark.parametrize(("verdict", "finding", "fields", "skip"), [
    ("pass", FINDING, {}, False),
    ("needs_human", FINDING, {}, False),
    ("reject", {**FINDING, "severity": "minor"}, {}, False),
    ("reject", {**FINDING, "confidence": 0.849}, {}, False),
    ("reject", {**FINDING, "confidence": None}, {}, False),
    ("reject", {**FINDING, "location": " "}, {}, False),
    ("reject", {**FINDING, "location": "", "evidence_quote": "return None"}, {}, True),
    ("reject", FINDING, {}, True),
    ("reject", {**FINDING, "scope": "edge_case"}, {"review_reject_count": 2}, False),
    ("reject", {**FINDING, "severity": "blocker"}, {"review_reject_count": 2}, False),
    ("reject", {**FINDING, "scope": "direct_regression"}, {"review_reject_count": 2}, False),
    ("reject", {**FINDING, "scope": "direct_regression", "evidence_quote": "return None", "regression_cause": "latest diff removed guard"}, {"review_reject_count": 2}, True),
    ("reject", FINDING, {"locked_rework_findings": [{"location": "lib/a:99"}]}, False),
    ("reject", {**FINDING, "finding_id": "f-exact"}, {"locked_rework_findings": [{"finding_id": "f-exact", "location": "lib/a:1", "detail": "broken"}]}, True),
])
def test_escalation_quorum(monkeypatch, tmp_path, verdict, finding, fields, skip):
    def respond(profile, tids, prompt):
        return [result(tid, verdict, [finding]) if profile == FIRST else result(tid) for tid in tids]

    calls = install_reviewer(monkeypatch, respond)
    settled = []
    saved = {}
    runs = run_per_task_reviewers_parallel(
        [FIRST, SECOND, THIRD], workdir=tmp_path, project_id="demo", task_packets=[task(**fields)],
        execution_mode="escalating", min_reject_confidence=0.85,
        on_task_complete=lambda tid, runs, expected: settled.append((tid, expected)),
        on_slot_complete=lambda tid, pid, origin, run: saved.update({pid: run}),
    )
    expected = ["first"] if skip else ["first", "second", "third"]
    assert calls[0] == ("first", ["T-1"])
    assert sorted(pid for pid, _ in calls) == expected
    assert settled == [("T-1", expected)]
    original = {"T-1": ["first", "second", "third"]}
    assert reviewer.resolve_effective_expected_reviewers(original, runs) == {"T-1": expected}
    if skip:
        assert saved["first"]["short_circuited_profiles"] == ["second", "third"]
        assert reviewer.resolve_effective_expected_reviewers(original, [saved["first"]]) == {"T-1": expected}


def test_escalation_releases_only_needed_tasks_in_cohort(monkeypatch, tmp_path):
    def respond(profile, tids, prompt):
        return [result(t, "reject", [FINDING]) if t == "T-1" else result(t) for t in tids]

    calls = install_reviewer(monkeypatch, respond)
    packets = [task(f"T-{i}", changed_files=[f"module{i}/a"]) for i in range(1, 4)]
    plans = []
    runs = run_per_task_reviewers_parallel(
        [FIRST, SECOND], workdir=tmp_path, project_id="demo", task_packets=packets, execution_mode="escalating",
        coalesce_enabled=True, coalesce_fallback_pack=True, cohort_plan_out=plans,
    )
    assert calls == [("first", ["T-1", "T-2", "T-3"]), ("second", ["T-2", "T-3"])]
    assert [(p["profile_id"], p["task_ids"]) for p in plans] == calls
    assert all("effective_paths" not in p for p in packets)
    expected = {p["task_id"]: ["first", "second"] for p in packets}
    assert reviewer.resolve_effective_expected_reviewers(expected, runs) == {**expected, "T-1": ["first"]}


def test_escalation_omitted_task_retries_before_deciding_its_quorum(monkeypatch, tmp_path):
    def respond(profile, tids, prompt):
        if profile == FIRST and len(tids) > 1:
            return [result(tids[0])]
        return [result(t, "reject", [FINDING]) if profile == FIRST else result(t) for t in tids]

    calls = install_reviewer(monkeypatch, respond)
    settled = {}
    run_per_task_reviewers_parallel(
        [FIRST, SECOND], workdir=tmp_path, project_id="demo", execution_mode="escalating", coalesce_enabled=True,
        task_packets=[task(t, changed_files=["common.py"]) for t in ("T-1", "T-2")],
        on_task_complete=lambda tid, runs, expected: settled.update({tid: expected}),
    )
    assert calls[0] == ("first", ["T-1", "T-2"])
    assert sorted(calls[1:]) == [("first", ["T-2"]), ("second", ["T-1"])]
    assert settled == {"T-1": ["first", "second"], "T-2": ["first"]}


def test_infra_failure_releases_secondary_while_standby_is_still_running(monkeypatch, tmp_path):
    secondary_started = threading.Event()

    def respond(profile, tids, prompt):
        if profile == FIRST:
            return {"ok": False, "error": "quota exhausted"}
        if profile == THIRD:
            assert secondary_started.wait(timeout=2)
        else:
            secondary_started.set()
        return [result(t) for t in tids]

    install_reviewer(monkeypatch, respond)
    runs = run_per_task_reviewers_parallel(
        [FIRST, SECOND], workdir=tmp_path, project_id="demo", execution_mode="escalating",
        task_packets=[task()], standby_profiles=[THIRD],
    )
    assert reviewer.resolve_effective_expected_reviewers({"T-1": ["first", "second"]}, runs) == {
        "T-1": ["third", "second"],
    }


def test_escalation_resume_and_parallel_mode(monkeypatch, tmp_path):
    calls = install_reviewer(monkeypatch, lambda p, tids, prompt: [result(t) for t in tids])
    cached = {
        "ok": True, "payload": {"results": [result("T-1", "reject", [FINDING])]},
        "short_circuited_profiles": ["second"],
    }
    kwargs = dict(workdir=tmp_path, project_id="demo", task_packets=[task()],
                  initial_slot_runs={"T-1": {"first": {"run": cached}}})
    settled = []
    run_per_task_reviewers_parallel([FIRST, SECOND], execution_mode="escalating", **kwargs,
                                   on_task_complete=lambda tid, runs, expected: settled.append(expected))
    assert not calls
    assert settled == [["first"]]
    for overrides in ({}, {"execution_mode": "escalating", "min_reject_confidence": 0.99}):
        calls.clear()
        runs = run_per_task_reviewers_parallel([FIRST, SECOND], **kwargs, **overrides)
        assert calls == [("second", ["T-1"])]
        assert "short_circuited_profiles" not in runs[0]


@pytest.mark.parametrize(("category", "all_cooling", "replacement"), [
    ("quota_exhausted", False, "alternate"), ("cli_unavailable", True, "third"), ("timeout", False, "alternate"),
])
def test_infra_failure_releases_secondary_and_routes_failover(monkeypatch, tmp_path, category, all_cooling, replacement):
    store = ReviewerCooldownStore(tmp_path)
    store.record_cooldown("third", "quota_exhausted")
    alternate = ReviewerProfile("alternate", "codex", "gpt", "high", family="gpt")
    if all_cooling:
        store.record_cooldown("alternate", "cli_unavailable")
    error = "test failure " * 30

    def respond(profile, tids, prompt):
        if profile == FIRST:
            return {"ok": False, "error": error, "error_info": {"category": category, "summary_zh": error, "retryable": True}}
        return [result(t) for t in tids]

    calls = install_reviewer(monkeypatch, respond)
    settled = []
    run_per_task_reviewers_parallel(
        [FIRST, SECOND], workdir=tmp_path, project_id="demo", task_packets=[task()], execution_mode="escalating",
        standby_profiles=[THIRD, alternate], cooldown_store=store, cooldown_ttl_sec=100,
        on_task_complete=lambda tid, runs, expected: settled.append(expected),
    )
    assert sorted(p for p, _ in calls) == sorted(["first", "second", replacement])
    assert settled == [[replacement, "second"]]
    active = store.active_cooldowns()
    if category == "timeout":
        assert "first" not in active
    else:
        assert active["first"]["category"] == category
        assert active["first"]["reason"] == error[:200]
        assert 0 < active["first"]["remaining_sec"] <= 100


def test_git_precomputation_respects_budgets_and_rereview_boundaries(monkeypatch, tmp_path):
    # Import three small revisions so the latest commit and the re-review range have distinct content.
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    history = []
    for i, (path, content) in enumerate([("base", "old\n"), ("prior-change", "range only\n"),
                                          ("z-large", "new line\n" * 1200)], 1):
        history.append(f"commit refs/heads/main\ncommitter Test <test@example.org> {i} +0000\n"
                       f"data 1\n{i}\nM 100644 inline {path}\ndata {len(content)}\n{content}\n")
    subprocess.run(["git", "-C", str(tmp_path), "fast-import", "--quiet"], input="".join(history), text=True, check=True)
    sha, previous = subprocess.check_output(
        ["git", "-C", str(tmp_path), "rev-parse", "main", "main~2"], text=True,
    ).splitlines()
    prompts = []

    def respond(profile, tids, prompt):
        prompts.append(prompt.split("\n<tasks_under_review>\n")[1])
        return [result(t) for t in tids]

    install_reviewer(monkeypatch, respond)
    pkt = task(context={"completion_summary": {"commit_sha": sha}, "last_acceptance_review": {"commit_sha": previous}},
               review_reject_count=1)
    kwargs = dict(project_id="demo", workdir=tmp_path)
    assert resolve_effective_task_paths(pkt, workdir=tmp_path) == ["z-large"]
    run_per_task_reviewers_parallel([FIRST], task_packets=[pkt], precompute_diff_max_chars=7000, **kwargs)
    delta, commit_diff = re.findall(r"```diff\n(.*?)\n```", prompts[-1], re.S)
    assert "a/z-large" in commit_diff and "a/prior-change" not in commit_diff
    assert "a/prior-change" in delta
    for patch, cap in [(delta, 6000), (commit_diff, 1000)]:
        assert cap - 2 <= len(patch) <= cap
        assert patch.endswith("[TRUNCATED]")
    for packet in [{**pkt, "review_reject_count": 0},
                   task(commit_sha=sha, review_reject_count=1, last_acceptance_review={"commit_sha": sha})]:
        run_per_task_reviewers_parallel([FIRST], task_packets=[packet], precompute_diff_max_chars=70, **kwargs)
        assert prompts[-1].count("```diff") == 1
    run_per_task_reviewers_parallel([FIRST], task_packets=[pkt], **kwargs)
    assert "```diff" not in prompts[-1]
    run_per_task_reviewers_parallel([FIRST], task_packets=[task(commit_sha="unknown-revision")],
                                   precompute_diff_max_chars=70, **kwargs)
    assert "```diff" not in prompts[-1]


def test_batch_context_focus_and_proposal_files_contract():
    target = task("T-1", effective_paths=["src/pkg/core/a"], depends_on=["T-2"], bounded_diff="TARGET PATCH")
    siblings = [
        task("T-2"), task("T-3", depends_on=["T-1"]), task("T-4", changed_files=["src/pkg/core/b"]),
        task("T-5", owned_paths=["./src/pkg/core/a"]), task("T-6", labels=["domain:shared"], commit_sha="abc1234"),
    ]
    for p in siblings:
        p.update(acceptance=["criteria for " + p["task_id"]], bounded_diff="SIBLING PATCH", rereview_delta_diff="SIBLING DELTA")
    prompt = build_batch_acceptance_prompt("demo", [target], batch_context_packets=[target, *siblings])
    context = prompt.split("\n<batch_context>\n")[1].split("\n</batch_context>")[0]
    for p in siblings[:-1]:
        assert p["acceptance"][0] in context
    assert "criteria for T-6" not in context
    assert "- `T-6`: T-6 (commit `abc1234`)" in context
    assert "TARGET PATCH" in prompt and "TARGET PATCH" not in context
    assert "SIBLING PATCH" not in prompt and "SIBLING DELTA" not in prompt
    rules = prompt.split("<anti_false_positive_rules>")[1].split("</anti_false_positive_rules>")[0]
    assert "`files`" in rules
    schema = BATCH_VERDICT_SCHEMA["properties"]["out_of_scope_proposals"]["items"]
    assert "files" in schema["required"]
    assert schema["properties"]["files"] == {"type": "array", "items": {"type": "string"}}
    run = {"ok": True, "profile": FIRST.to_dict(), "payload": {
        "results": [result("T-1")],
        "out_of_scope_proposals": [{"title": "A", "files": ["./app/a:42", "", r"src\b"]}, {"title": "B"}],
    }}
    proposals = merge_batch_verdicts([run], task_ids=["T-1"])["out_of_scope_proposals"]
    assert [p["files"] for p in proposals] == [["app/a", "src/b"], []]
