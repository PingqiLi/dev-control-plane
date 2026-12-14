"""Compound overview, scoped browser feeds, and task board integration."""

import html
import json
import re
import subprocess
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from dcp.core import StateDB, TaskSpec
from dcp.core.auth import Authenticator
from dcp.core.projects import ProjectSpec
from dcp.pipeline.compound import (
    build_compound_distill_dossier, build_compound_global_overview, collect_compound_signals, load_compound_state, record_compound_distill_run,
)
from dcp.server import ControlPlaneApp
from dcp.server.proxy_access import TrustedProxyConfig
from dcp.server.ui import UI_JS, compound_nav_counts, render_board_page
from dcp.server.ui.compound import render_compound_inner_html

NOW = datetime(2026, 12, 8, tzinfo=UTC).timestamp()
DAY = 86400
XSS = '<script>alert(1)</script>'
SCOPES = {"reader": (["proj-a"], ["projects:read", "tasks:read"]),
          "writer": (["proj-a", "proj-b"], ["tasks:write"]),
          "all": (["*"], ["projects:read", "tasks:read"])}
TOKENS = {name: f"test-only-{name}-credential" for name in SCOPES}


def headers(name):
    return {"Authorization": f"Bearer {TOKENS[name]}", "Content-Type": "application/json"}


def write_card(root, card_id, *, verified="2026-12-06", status="active"):
    root.mkdir(parents=True, exist_ok=True)
    (root / f"{card_id}.md").write_text(
        f"---\nid: {card_id}\nstatus: {status}\nmechanism: {XSS}\ncheck: Check inputs\n"
        f"verified_at: {verified}\napplies_to_paths: [src/parser.py]\nevidence_tasks: [T-1]\n"
        "guard_test: tests/test_parser.py\n---\nCheck boundaries.\n", encoding="utf-8",
    )


def record(db, spec, when, label):
    db.append_audit(project_id=spec.project_id, entity_type="task", entity_id="T-1", action="review_rejected",
                    actor="test", diff={}, now=when)
    collect_compound_signals(db, spec, now=when, require_enabled=False)
    digest = build_compound_distill_dossier(db, spec, mode="fast", now=when)["dossier_sha256"]
    return record_compound_distill_run(db, spec, {
        "mode": "fast", "summary": "run-" + label, "retire_candidates": [
            {"card_id": "old-card", "recommended_status": "superseded", "reason": "covered", "superseded_by": "new-card"},
        ], "proposals": [{"kind": "guard_test", "title": "proposal-" + label + XSS,
                          "plain_summary": "Prevent parser failures on edge inputs.",
                          "mechanism": XSS,
                          "check": "Check boundaries", "target_paths": ["src/parser.py"],
                          "evidence_tasks": ["T-1"], "rationale": "Prevent recurrence"}],
    }, dossier_sha256=digest, now=when)


@pytest.fixture
def board(tmp_path):
    auth = Authenticator.from_dict({"principals": [
        {"name": n, "token_env": n.upper(), "projects": projects, "scopes": scopes}
        for n, (projects, scopes) in SCOPES.items()
    ]}, environ={n.upper(): v for n, v in TOKENS.items()})
    db = StateDB(tmp_path / "state.db")
    app = ControlPlaneApp(db, auth=auth)
    for pid in ("proj-c", "proj-b", "proj-a"):
        spec = ProjectSpec.from_dict({
            "project": {"id": pid}, "verify": {"repo_path": str(tmp_path / pid), "commands": [{"cmd": ["git", "show", "--check", "HEAD"]}]},
            "private": {"secret": "private-project-setting"},
            "compound": {"enabled": True, "collect": True, "distill": True},
        })
        app.projects.register(spec)
        root = tmp_path / pid / "docs/solutions"
        write_card(root, "card-" + pid)
        if pid == "proj-b":
            app.tasks.add_task(pid, TaskSpec("T-1", "Source case"))
        if pid == "proj-a":
            write_card(root, "expired-a", verified="2025-01-01")
            (root / "broken.md").write_text("no frontmatter")
            app.tasks.add_task(pid, TaskSpec("T-1", "Parser work", owned_paths=("src/parser.py",),
                                             context={"private": "private-task-context"}))
            app.tasks.claim_task(pid, "T-1", owner_thread="tester", harness="codex")
            record(db, spec, NOW - DAY, "older-a")
        collect_compound_signals(db, spec, now=NOW - (10 if pid == "proj-c" else 2) * DAY)
        if pid != "proj-c":
            record(db, spec, NOW, pid)
        if pid == "proj-b":
            app.projects.update_config(replace(spec, config={**spec.config, "compound": {"enabled": False}}))
            app.projects.set_state(pid, "paused")
    yield app
    db.close()


def test_global_aggregation(board):
    records = board.projects.list()
    overview = build_compound_global_overview(board.db, records[::-1], now=NOW)
    assert overview["generated_at"] == NOW
    a, b, c = overview["projects"]
    assert [p["project_id"] for p in (a, b, c)] == ["proj-a", "proj-b", "proj-c"]
    assert b["state"] == "paused" and not b["enabled"] and b["cards"]
    assert a["effective"]["collect"] and a["config"]["card_review_days"] > 0
    assert a["invalid_cards"][0]["path"] == "docs/solutions/broken.md"
    assert a["card_health"]["expired"] == 1
    assert "slow_max_interval" in c["triggers"]["reasons"]
    assert overview["summary"]["total_projects"] == 3
    assert overview["summary"]["enabled_projects"] == 2
    assert overview["summary"]["total_active_cards"] == 4
    assert overview["summary"]["total_expired_cards"] == 1
    assert overview["summary"]["total_invalid_cards"] == 1
    assert overview["summary"]["total_cards"] == 4
    assert overview["summary"]["total_pending_proposals"] == 3
    assert overview["summary"]["total_recent_runs"] == 3
    assert overview["summary"]["total_retire_candidates"] == 3
    assert overview["summary"]["total_broken_anchors"] >= 1
    assert isinstance(overview["summary"]["roi_summary"], dict)
    due_by_pid = {item["project_id"]: item for item in overview["summary"]["projects_due"]}
    assert "proj-c" in due_by_pid and due_by_pid["proj-c"]["recommended_mode"] == "slow"
    assert "slow_max_interval" in due_by_pid["proj-c"]["reasons"]
    assert "proj-a" in due_by_pid and "invalid_cards" in due_by_pid["proj-a"]["reasons"]
    for feed in ("global_proposals", "global_runs"):
        assert [(r["recorded_at"], r["project_id"]) for r in overview[feed]] == [
            (NOW, "proj-a"), (NOW, "proj-b"), (NOW - DAY, "proj-a")]
    for feed in ("recent_runs", "pending_proposals"):
        assert [r["recorded_at"] for r in a[feed]] == [NOW, NOW - DAY]
    assert [card["card_id"] for card in overview["global_cards"]] == ["expired-a", "card-proj-a", "card-proj-b", "card-proj-c"]
    assert compound_nav_counts(overview, "proj-a") == (2, 2, True)
    serialized = json.dumps(overview)
    for private in ("claim_token", board.tasks.get("proj-a", "T-1").claim_token, "private-task-context", "private-project-setting"):
        assert private not in serialized
    assert build_compound_global_overview(board.db, [records[0].spec], now=NOW)["projects"][0]["state"] == "active"


def test_feed_caps_and_card_order(board, tmp_path):
    records = []
    for n in range(4):
        pid = f"cap-{n}"
        spec = ProjectSpec.from_dict({"project": {"id": pid}, "verify": {"repo_path": str(tmp_path / pid), "commands": [{"cmd": ["git", "show", "--check", "HEAD"]}]},
                                      "compound": {"enabled": True, "distill": True}})
        records.append(board.projects.register(spec))
        board.tasks.add_task(pid, TaskSpec("T-1", "Source case"))
        root = tmp_path / pid / "docs/solutions"
        for i in range(51):
            write_card(root, f"card-{i:02}", status="draft" if i % 2 else "active", verified=f"2026-12-0{1+i%5}")
        # Each real project retains at most twelve runs and twenty distinct proposals.
        for i in range(20):
            record(board.db, spec, NOW + i, f"{pid}-{i}")
    overview = build_compound_global_overview(board.db, records, now=NOW)
    assert overview["summary"]["total_pending_proposals"] == 80
    assert overview["summary"]["total_recent_runs"] == 48
    assert overview["summary"]["total_cards"] == 204
    assert [len(overview[key]) for key in ("global_proposals", "global_runs", "global_cards")] == [60, 40, 200]
    cards = [c for p in overview["projects"] for c in p["cards"]]
    expected = sorted(cards, key=lambda c: (c["status"] != "active", -int(c["verified_at"][-2:]), c["project_id"], c["card_id"]))
    assert overview["global_cards"] == expected[:200]


def test_legacy_proposal_older_than_recent_run_window(board):
    ver, state = load_compound_state(board.db, "proj-a")
    state["recent_runs"] = state["recent_runs"][1:]
    state["recent_runs"][0]["claim_token"] = "private-run-metadata"
    state["recent_runs"][0]["retire_candidates"][0]["secret"] = "private-retirement-metadata"
    for item in state["pending_proposals"]:
        item.pop("recorded_at")
        item["claim_token"] = "private-proposal-metadata"
    board.db.kv_cas_put("proj-a", "compound", "current", state, expected_version=ver)
    data = build_compound_global_overview(board.db, [board.projects.get("proj-a")], now=NOW)
    assert [p["recorded_at"] for p in data["global_proposals"]] == [NOW, NOW - DAY]
    assert "private-" not in json.dumps(data) and "claim_token" not in json.dumps(data)


@pytest.mark.parametrize("path", ["/v1/compound/overview", "/ui/api/compound/overview"])
def test_overview_scopes_and_markup(board, path):
    assert board.dispatch("GET", path).status == 401
    assert board.dispatch("GET", path, headers=headers("writer")).status == 403
    for principal, expected in (("all", ["proj-a", "proj-b", "proj-c"]), ("reader", ["proj-a"])):
        reply = board.dispatch("GET", path, query={"active_pid": "proj-b"}, headers=headers(principal))
        assert reply.status == 200, reply.body
        data = reply.body
        assert [p["project_id"] for p in data["projects"]] == expected
        assert data["summary"]["total_projects"] == len(expected)
        for key in ("global_proposals", "global_runs", "global_cards"):
            assert set(p["project_id"] for p in data[key]) <= set(expected)
        if principal == "reader":
            assert all(pid not in json.dumps(data) for pid in ("proj-b", "proj-c"))
        if path.startswith("/ui/"):
            assert reply.headers["Cache-Control"] == "no-store"
            assert data["active_pid"] == ("proj-b" if principal == "all" else "proj-a")
            assert XSS not in data["html"] and html.escape(XSS) in data["html"]
            assert "/ui/projects/proj-a?view=tasks&amp;task=T-1" in data["html"]
            assert "tests/test_parser.py" in data["html"]
            if principal == "all":
                assert "未启用" in data["html"]


def test_browser_collect_advances_board_revision_and_enforces_scope(board):
    path = "/ui/api/projects/proj-a/compound/collect"
    assert board.dispatch("POST", path, headers=headers("reader")).status == 403
    assert board.dispatch("POST", path.replace("proj-a", "proj-c"), headers=headers("writer")).status == 403
    assert board.dispatch("POST", path.replace("proj-a", "proj-b"), headers=headers("writer")).status == 409
    before = board._compute_board_revision("proj-a")
    reply = board.dispatch("POST", path, headers=headers("writer"), raw_body=b"{}")
    assert reply.status == 200 and reply.body["project_id"] == "proj-a"
    assert reply.headers["Cache-Control"] == "no-store"
    assert board._compute_board_revision("proj-a") > before

    board.proxy_access = TrustedProxyConfig.from_dict({"enabled": True, "origin": "https://proxy.test", "allowed_users": ["tester"]})
    proxy = {"Host": "proxy.test", "Origin": "https://proxy.test", "X-Forwarded-User": "tester",
            "Content-Type": "application/json"}
    assert board.dispatch("POST", path, headers=proxy, client_host="127.0.0.1").status == 200
    assert board.dispatch("POST", path, headers={**proxy, "Origin": "https://other.test"}, client_host="127.0.0.1").status == 403
    assert board.dispatch("GET", "/ui/api/compound/overview", headers=proxy, client_host="127.0.0.1").body["summary"]["total_projects"] == 3


def panel_html(board, pid):
    reply = board.dispatch("GET", "/ui/api/compound/overview", headers=headers("all"), query={"active_pid": pid})
    assert reply.status == 200
    return reply.body["html"]


def test_board_ssr_and_scoped_links(board):
    path = "/ui/projects/proj-a"
    reply = board.dispatch("GET", path, headers=headers("all"), query={"view": "compound"})
    assert reply.status == 200, reply.body
    page = reply.raw_bytes.decode()
    assert 'data-active-project="proj-a" data-view="compound"' in page
    assert 'class="sb-nav-item js-nav-view" data-nav-view="compound"' in page and "知识沉淀" in page
    assert 'class="menu-btn js-nav-view" data-nav-view="compound"' in page
    assert 'id="compound-panel"' in page
    assert "proposal-proj-a" not in page
    project, global_part = panel_html(board, "proj-a").split('data-compound-scope-panel="project"')[1].split('data-compound-scope-panel="global"')
    for prefix in ("proposal-", "run-", "card-"):
        assert prefix + "proj-a" in project and prefix + "proj-b" not in project
        assert prefix + "proj-b" in global_part
    assert html.escape(XSS) in project and XSS not in project and XSS not in global_part
    assert "docs/solutions/broken.md" in project and "superseded" in project
    assert "/ui/projects/proj-b?view=compound&amp;scope=project" in global_part
    scoped = board.dispatch("GET", path, headers=headers("reader")).raw_bytes.decode()
    assert "proj-b" not in scoped and "proj-c" not in scoped
    assert board.tasks.get("proj-a", "T-1").claim_token not in scoped


def test_missing_index_and_empty_access_list(board):
    board.projects.register(ProjectSpec.from_dict({"project": {"id": "no-index"}, "compound": {"enabled": True}}))
    reply = board.dispatch("GET", "/ui/api/compound/overview", headers=headers("all"), query={"active_pid": "no-index"})
    assert reply.status == 200
    project = next(p for p in reply.body["projects"] if p["project_id"] == "no-index")
    assert project["cards"] == project["invalid_cards"] == [] and project["card_health"]["error"]
    assert "无法读取项目的方案卡片索引" in reply.body["html"]
    assert "尚无蒸馏运行记录" in reply.body["html"]
    board.auth = Authenticator.from_dict({"principals": [
        {"name": "reader", "token_env": "READER", "projects": ["unregistered"], "scopes": ["projects:read"]},
    ]}, environ={"READER": TOKENS["reader"]})
    empty = board.dispatch("GET", "/ui/api/compound/overview", headers=headers("reader"), query={"active_pid": "proj-a"})
    assert empty.status == 200 and empty.body["active_pid"] == ""
    assert empty.body["summary"]["total_projects"] == 0 and "proj-a" not in json.dumps(empty.body)


def test_empty_and_disabled_project(board):
    b = board.projects.get("proj-b").spec
    spec = board.projects.get("proj-c").spec
    digest = build_compound_distill_dossier(board.db, spec, mode="slow")["dossier_sha256"]
    record_compound_distill_run(board.db, spec, {
        "dossier_sha256": digest,
        "mode": "slow", "summary": "Empty batch", "proposals": [], "retire_candidates": [], "no_action_reason": "No new cases",
    })
    c = panel_html(board, "proj-c")
    assert "No new cases" in c and "dcp compound distill --project proj-c --mode auto" in c
    page = panel_html(board, "proj-b")
    assert f'data-project="{b.project_id}" disabled>立即采集' in page
    assert "dcp compound toggle --project proj-b --enable --collect on --distill on --inject-author on" in page
    project = {"project_id": "legacy"}
    legacy = render_board_page(projects=[project], active_project=project, tasks=[], progress=None,
                               ready_next_ids=set(), operations=[], health={})
    assert 'data-active-project="legacy" data-view="tasks"' in legacy
    assert 'id="compound-panel"' in legacy


def test_proposal_actions_and_terminal_states_across_scopes(board):
    pid = "proj-a"
    version, state = load_compound_state(board.db, pid)
    prop = state["pending_proposals"][0]
    prop_id = 'p/"<&\' test'
    prop.update(proposal_id=prop_id, status="pending")
    state["pending_proposals"][1].update(status="adopted", adopted_task_id="T-42")
    state["pending_proposals"].append({**prop, "proposal_id": "ignored", "status": "dismissed",
                                       "dismissed_reason": "ignored " + XSS})
    state["last_curate_task_id"] = "T-43"
    board.db.kv_cas_put(pid, "compound", "current", state, expected_version=version)
    page = panel_html(board, pid)
    project, global_view = page.split('data-compound-scope-panel="project"')[1].split('data-compound-scope-panel="global"')
    for panel in (project, global_view):
        for action in ("adopt", "dismiss"):
            button = f'js-compound-{action}" data-project="{pid}" data-proposal-id="{html.escape(prop_id)}"'
            assert button in panel
            assert panel.count(f'js-compound-{action}" data-project="{pid}"') == 1
        assert '已转工单 <a href="/ui/projects/proj-a?view=tasks&amp;task=T-42">T-42</a>' in panel
        assert 'class="badge muted">已忽略</span>' in panel
        assert "ignored " + html.escape(XSS) in panel and XSS not in panel
    assert '/ui/projects/proj-a?view=tasks&amp;task=T-43' in project
    assert 'js-compound-adopt" data-project="proj-b"' in global_view
    assert 'js-compound-dismiss" data-project="proj-b"' in global_view
    assert 'data-label="待落地提案">1</td>' in global_view


@pytest.mark.parametrize(("fields", "enabled"), [
    ({}, False),
    ({"card_health": {"broken_anchor_count": 1}}, True),
    ({"card_drift": {"broken_anchor_cards": [{"card_id": "c", "missing_paths": ["p"]}]}}, True),
    ({"card_health": {"expired": 1}}, True),
    ({"card_health": {"invalid": 1}}, True),
    ({"recent_runs": [{"merge_candidates": [{"source_card_ids": ["a"], "target_card_id": "b"}]}]}, True),
    ({"recent_runs": [{"retire_candidates": [{"card_id": "c"}]}]}, True),
    ({"recent_runs": [{"renew_candidates": [{"card_id": "c"}]}]}, True),
    ({"recent_runs": [{}, {"renew_candidates": [{"card_id": "stale"}]}]}, False),
    ({"pending_proposals": [{"project_id": "p", "kind": "solution_card"}]}, True),
    ({"pending_proposals": [{"project_id": "p", "kind": "solution_card", "status": "adopted"},
                            {"project_id": "p", "kind": "solution_card", "status": "dismissed"},
                            {"project_id": "p", "kind": "guard_test"}]}, False),
])
def test_curate_button_uses_active_projects_actionable_items(fields, enabled):
    projects = [{"project_id": "p", **fields}, {"project_id": "other", "card_health": {"invalid": 1}}]
    page = render_compound_inner_html({"projects": projects}, active_pid="p", ts_now=NOW)
    attrs = page.split('js-compound-curate"', 1)[1].split(">", 1)[0]
    assert 'data-project="p"' in attrs
    assert ("disabled" not in attrs) == enabled
    if not enabled:
        assert 'title="当前项目暂无待整理事项"' in attrs


def test_card_hygiene_roi_and_run_details(board, monkeypatch):
    overview = build_compound_global_overview(board.db, board.projects.list(), now=NOW)
    project, paused, _ = overview["projects"]
    for p in (project, paused):
        p["config"]["auto_create_governance_tasks"] = True
    bad = '"<&\'>'  # Exercise both HTML text and quoted attributes.
    cid = "card-proj-a"
    project["card_drift"]["broken_anchor_cards"] = [
        {"card_id": cid, "missing_paths": ["path" + bad], "missing_guard_test": "test" + bad,
         "missing_code_anchors": ["view.ts:" + XSS, "module.py:" + bad]},
        {"card_id": "card" + bad, "missing_paths": ["absent"], "missing_guard_test": None},
    ]
    project["roi_summary"] = {
        "injected_done_30d": 8, "injected_first_pass_rate": .625,
        "holdout_done_30d": 2, "holdout_first_pass_rate": 0,
        "unmatched_done_30d": 0, "unmatched_first_pass_rate": None,
        "low_effectiveness_cards": [cid], "zero_hit_cards": ["expired-a"],
        "card_metrics": {cid: {"hit_tasks_30d": 5, "first_pass_rate": .4, "low_effectiveness": True},
                         "expired-a": {"hit_tasks_30d": 0, "first_pass_rate": None, "zero_hit_30d": True}},
    }
    project["recent_runs"][0].update(
        merge_candidates=[{"source_card_ids": ["source" + bad, "second"], "target_card_id": "target" + bad,
                           "reason": "merge" + bad}],
        renew_candidates=[{"card_id": "renew" + bad, "reason": "reason" + bad}],
    )
    project["triggers"]["slow"]["hygiene_reasons"] = [
        "broken_anchors", "expired_cards", "invalid_cards", "active_card_cap", "crowded_directory",
        "pending_proposals_backlog", "low_effectiveness_cards",
    ]
    monkeypatch.setattr("dcp.server.routers.ui.build_compound_global_overview", lambda *args: overview)
    reply = board.dispatch("GET", "/ui/api/compound/overview", headers=headers("all"), query={"active_pid": "proj-a"})
    assert reply.status == 200
    page = reply.body["html"]
    project_html, global_html = page.split('data-compound-scope-panel="project"')[1].split('data-compound-scope-panel="global"')
    assert bad not in page
    for view in (project_html, global_html):
        for prefix in ("source", "target", "merge", "renew", "reason"):
            assert html.escape(prefix + bad) in view
        for label in ("查看合并建议", "查看续期建议", "30日命中 5 · 一次通过 40%", "30日命中 0 · 一次通过 —",
                      'title="锚点失联 · 暂停注入，待整理">锚点失联</span>', "失锚卡片"):
            assert label in view
        payloads = {
            data["card_id"]: data
            for raw in re.findall(r'<textarea class="hidden js-solution-card-data"[^>]*>(.*?)</textarea>', view, re.S)
            for data in (json.loads(html.unescape(raw)),)
        }
        assert payloads[cid]["broken"] is True
        assert payloads[cid]["metrics"] == {
            "hit_tasks_30d": 5, "first_pass_rate": .4, "low_effectiveness": True, "zero_hit_30d": False,
        }
        assert payloads["expired-a"]["expired"] is True
        assert payloads["expired-a"]["metrics"] == {
            "hit_tasks_30d": 0, "first_pass_rate": None, "low_effectiveness": False, "zero_hit_30d": True,
        }
    for prefix in ("path", "test", "card"):
        assert html.escape(prefix + bad) in project_html
    assert XSS not in project_html
    assert (f'缺少代码锚点 <code>view.ts:{html.escape(XSS)}</code>、'
            f'<code>module.py:{html.escape(bad)}</code>') in project_html
    assert "实证效果（30 天）" in project_html and "锚点漂移告警" in project_html
    assert "自动建治理单 · 开" in project_html and "自动建单项目数</span><strong>1" in global_html
    for label, rate, done in (("注入组", "62.5%", 8), ("对照组（Holdout）", "0%", 2), ("未命中组", "—", 0)):
        assert f'{label}一次通过率</span><strong>{rate}</strong><small class="muted">已完成 {done} 项' in project_html
    for label in ("卡片路径或测试失锚", "到期卡片待复核", "存在解析失败卡片", "活跃卡片数量提示",
                  "目录卡片数量提示", "待消化提案积压", "历史低通过率信号", "低通过率或重复返工 1", "零命中 1"):
        assert label in project_html


def render_scopes(project, **feeds):
    page = render_compound_inner_html({"projects": [project], **feeds}, active_pid=project["project_id"], ts_now=NOW)
    return page.split('data-compound-scope-panel="project"')[1].split('data-compound-scope-panel="global"')


def test_global_proposal_history_without_pending_filters():
    history = [{"project_id": "p", "status": status, "title": status} for status in ("adopted", "dismissed")]
    _, panel = render_scopes({"project_id": "p"}, global_proposals=history)
    assert "暂无待落地提案" in panel
    assert 'id="compound-global-proposals-search"' not in panel
    assert all(f"<h3>{p['title']}</h3>" in panel for p in history)


def test_guide_section_order_and_run_disclosure():
    project = {"project_id": "p", "enabled": True, "recent_runs": [{"summary": f"run {n}"} for n in (4, 3, 2, 1)]}
    current, overview = render_scopes(project)
    assert re.findall(r"<h2>(.*?)</h2>", current) == [
        "待采纳提案", "已沉淀方案卡片 · docs/solutions/", "知识沉淀飞轮", "实证效果（30 天）", "飞轮运行状态与双循环", "近期蒸馏运行记录",
    ]
    visible, secondary = current.split('<details class="compound-secondary">')
    assert "待采纳提案" in visible and "已沉淀方案卡片" in visible
    assert all(label in secondary for label in ("知识沉淀飞轮", "实证效果（30 天）", "飞轮运行状态与双循环"))
    assert re.findall(r"<li><strong>(.*?)</strong>", current) == ["① 采集信号", "② 复盘蒸馏", "③ 自动落护栏", "④ A/B 验真"]
    for panel in (current, overview):
        assert len(re.findall(r'<p class="compound-section-desc">[^<]+</p>', panel)) == 5
    switches = re.findall(r' title="([^"]+)">([^<]+ · [开关])</span>', current)
    assert len(switches) == 6
    assert ("审查时按需提供活跃经验卡目录，提醒核验历史高发雷区并坚持实证审查", "复审注入 · 关") in switches
    assert ("高价值补测或卡片更新自动转为低优任务并受配额上限保护", "自动建治理单 · 关") in switches
    front, older = current.split('<details class="compound-older-runs"><summary>查看更早的 2 条运行记录</summary>')
    assert re.findall(r"<h3>(run \d)</h3>", front) == ["run 4", "run 3"]
    assert re.findall(r"<h3>(run \d)</h3>", older.split("</details>")[0]) == ["run 2", "run 1"]
    project["recent_runs"] = project["recent_runs"][:2]
    assert "compound-older-runs" not in render_scopes(project)[0]


@pytest.mark.parametrize(("enabled", "auto", "mode", "state", "style", "action"), [
    (True, True, "全自动模式", "排队等自动建单", "btn-ghost", "提前手动建单"),
    (True, False, "半自动模式", "待决定", "btn-primary", "采纳建单"),
    (False, True, "尚未启用知识沉淀", "待决定", "btn-primary", "采纳建单"),
])
def test_rich_and_legacy_proposals_in_both_scopes(enabled, auto, mode, state, style, action):
    kinds = {"guard_test": "自动补测（CI 兜底）", "solution_card": "经验卡（注入上下文）",
             "rubric_update": "更新审查准则", "process_fix": "流程改进"}
    proposals = [{"kind": k, "project_id": "p", "proposal_id": k, "title": k, "mechanism": "缺少边界检查。详细原因",
                  "target_paths": ["src/example"], "evidence_tasks": ["T-1", "T-2"]} for k in kinds]
    proposals[0].update(status="dismissed")
    proposals[1].update(plain_summary="用户影响" + XSS, evidence_task_titles={"T-1": "问题回溯" + XSS})
    proposals[2].update(plain_summary=None)
    proposals[3].update(plain_summary="   ")
    project = {"project_id": "p", "enabled": enabled, "config": {"auto_create_governance_tasks": auto},
               "pending_proposals": proposals}
    current, overview = render_scopes(project, global_proposals=proposals)
    assert mode in current
    for scope, panel in (("project", current), ("global", overview)):
        assert panel.index('data-kind="solution_card"') < panel.index('data-kind="guard_test"')
        assert f'id="compound-{scope}-proposals-search"' in panel
        for kind, label in kinds.items():
            assert f'<option value="{kind}">{label}</option>' in panel
            card = panel.split(f'data-kind="{kind}"', 1)[1].split("</article>", 1)[0]
            front, spec = card.split('<details class="compound-tech-details"><summary>查看执行规格（供接单 Agent）</summary>')
            assert f'>{label}</span>' in front
            assert "src/example" in spec and "src/example" not in front
            assert "详细原因" in spec and "详细原因" not in front
            assert "来源任务：" in front and 'task=T-1">T-1</a>' in front and 'task=T-2">T-2</a>' in front
            assert "T-1" not in spec and XSS not in panel
            if kind == "solution_card":
                assert "用户影响" + html.escape(XSS) in front and " · 问题回溯" + html.escape(XSS) in front
                assert "问题要点" not in front
            else:
                assert "问题要点：</span>缺少边界检查。" in front
            if kind != "guard_test":
                assert f'>{state}</span>' in front
                assert f'class="btn {style} btn-xs js-compound-adopt"' in card and f'>{action}</button>' in card


def test_global_actions_follow_each_proposals_project():
    projects = [{"project_id": pid, "enabled": True, "effective": {"collect": True},
                 "card_health": {"expired": 1}, "config": {"auto_create_governance_tasks": auto}}
                for pid, auto in (("manual", False), ("automatic", True))]
    proposals = [{"project_id": p["project_id"], "kind": "guard_test", "proposal_id": "shared"} for p in projects]
    page = render_compound_inner_html({"projects": projects, "global_proposals": proposals}, active_pid="manual", ts_now=NOW)
    head_part, rest = page.split('data-compound-scope-panel="project"', 1)
    project_part, global_part = rest.split('data-compound-scope-panel="global"', 1)
    # Shared header only has refresh; project-scoped actions live strictly inside the project panel labeled with active_pid.
    assert "js-compound-refresh" in head_part
    assert "js-compound-collect" not in head_part and "js-compound-curate" not in head_part
    assert "compound-project-bar" in project_part and "<strong>manual</strong>" in project_part
    assert 'js-compound-collect" title="为 manual ' in project_part and 'data-project="manual"' in project_part
    assert 'js-compound-curate" data-project="manual"' in project_part
    # Global overview must never expose collect/curate buttons silently targeting the entry project.
    assert "js-compound-collect" not in global_part and "js-compound-curate" not in global_part
    # Per-row proposal buttons still route by each proposal's own project.
    for pid, label in (("manual", "采纳建单"), ("automatic", "提前手动建单")):
        assert f'js-compound-adopt" data-project="{pid}" data-proposal-id="shared">{label}</button>' in global_part
        assert f'js-compound-dismiss" data-project="{pid}" data-proposal-id="shared">忽略</button>' in global_part


def test_queue_banner_occupants_dependencies_and_legacy_counts():
    project = {"project_id": "p", "enabled": True, "config": {"auto_create_governance_tasks": True},
               "pending_proposals": [{"project_id": "p"}, {"project_id": "p", "status": "adopted"}]}
    current = render_scopes(project)[0]
    assert "compound-queue-banner" not in current
    project.update(open_governance_tasks=1, max_open_governance_tasks=1)
    assert "治理任务占用配额 1/1，其余 1 条提案将在空槽后自动派发" in render_scopes(project)[0]
    states = {"pending": "等待依赖", "blocked": "等待外部条件", "ready": "待开发", "claimed": "执行中", "rework": "返工中",
              "awaiting_acceptance": "验收状态待确认", "escalated": "需你决策"}
    project.update(open_governance_tasks=7, max_open_governance_tasks=8, pending_proposals=[],
                   open_governance_items=[{"task_id": state, "title": XSS, "state": state, "kind": "guard_test",
                                           "depends_on": [], "blocked_reason": ""} for state in states])
    project["open_governance_items"][0]["depends_on"] = ["T-1", "T-2"]
    project["open_governance_items"][1]["blocked_reason"] = "原因" + XSS
    current = render_scopes(project)[0]
    banner = current.split('class="compound-queue-banner">')[1].split("</div>")[0]
    metric = current.split("治理任务占用 / 上限</span>")[1].split("</div>")[0]
    for state, label in states.items():
        url = f'/ui/projects/p?view=tasks&amp;task={state}'
        assert url in banner and label in banner and url in metric
    assert "原因" + html.escape(XSS) in banner and XSS not in current
    assert '等待前置: <a href="/ui/projects/p?view=tasks&amp;task=T-1"' in banner and 'task=T-2">T-2</a>' in banner
    assert "7/8" in banner and "自动派发" not in banner


def test_solution_subsystem_and_folded_fields():
    card = {"project_id": "p", "card_id": "boundary-check", "status": "active", "rel_path": "notes/cards/parser/foo.md",
            "mechanism": "输入缺少边界检查。", "check": "check inputs", "applies_to_paths": ["src/parse"],
            "guard_test": "tests/parse", "evidence_tasks": ["T-3"], "verified_at": "2026-12-01", "expires_at": "2027-01-01"}
    project = {"project_id": "p", "config": {"solutions_dir": "notes/cards"}, "cards": [card]}
    for panel in render_scopes(project, global_cards=[card]):
        article = panel.split('<article class="compound-solution-card')[1].split("</article>")[0]
        assert "<details" not in article
        front, raw_payload = article.split('<textarea class="hidden js-solution-card-data"', 1)
        payload = json.loads(html.unescape(raw_payload.split(">", 1)[1].split("</textarea>", 1)[0]))
        assert "parser</span>" in front
        assert '<h3 class="compound-card-title is-mono">boundary-check</h3>' in front
        assert '<p class="compound-card-summary">输入缺少边界检查。</p>' in front
        assert "1 个锚点" in front and "js-open-solution-card" in front
        assert "锚点 · <code>" not in front
        # Detailed fields live in the modal payload (and data-search-text), not as cluttered card-face markup.
        visible_face = front.split(">", 1)[1]
        for field in ("check inputs", "tests/parse", "T-3", "2026-12-01", "2027-01-01", card["rel_path"]):
            assert field not in visible_face
        assert payload["category_dir"] == "parser"
        assert payload["check"] == "check inputs"
        assert payload["applies_to_paths"] == ["src/parse"]
        assert payload["guard_test"] == "tests/parse"
        assert payload["evidence_tasks"] == ["T-3"]
        assert payload["verified_at"] == "2026-12-01"
        assert payload["expires_at"] == "2027-01-01"
        assert payload["rel_path"] == card["rel_path"]


@pytest.mark.parametrize(("injected", "holdout", "unmatched", "hint"), [
    (0, 0, 0, False), (0, 0, 1, True), (10, 0, 0, True), (9, 10, 0, True), (10, 10, 0, False),
])
def test_small_sample_hint(injected, holdout, unmatched, hint):
    roi = {"injected_done_30d": injected, "holdout_done_30d": holdout, "unmatched_done_30d": unmatched}
    current, _ = render_scopes({"project_id": "p", "roi_summary": roi})
    assert ("样本仍在积累中（&lt; 10 项）" in current) == hint


def test_served_javascript_syntax():
    script = Path(__file__).resolve().parents[1] / "src/dcp/server/ui/assets/app.js"
    subprocess.run(["node", "--check", str(script)], check=True)


def test_delegated_actions_use_proposal_project_then_refresh_active_project():
    # Exercise the shipped panel listener with a mock fetch until the write routes are available.
    request_js = UI_JS[UI_JS.index("  async function requestJson"):UI_JS.index("  async function patchJson")]
    panel_js = UI_JS[UI_JS.index("  const compoundPanel ="):UI_JS.index("  function setActiveView")]
    dom = """
const assert = require("node:assert/strict");
const activeProjectId = "active", headerCountEl = null;
let click, button, failMethod;
const panel = {dataset: {compoundScope: "global"},
  addEventListener(type, fn) { if (type === "click") click = fn; },
  querySelectorAll(sel) { return button?.matches(sel) ? [button] : []; },
  setAttribute() {}, removeAttribute() {}};
const body = {querySelectorAll() { return []; }};
const badge = {classList: {toggle() {}}};
const document = {body: {dataset: {}}, querySelector() { return badge; },
  getElementById(id) { return id === "compound-panel" ? panel : body; }};
const calls = [], messages = [];
function showToast(message, error = false) { messages.push([message, error]); }
async function fetch(url, {method, body}) {
  assert.equal(button.disabled, true);
  calls.push([method, url, body && JSON.parse(body)]);
  if (method === failMethod) return {ok: false, status: 409, json: async () => ({message: "状态冲突"})};
  const data = method === "POST" ? {task_id: "T-8"} : {
    active_pid: activeProjectId, html: "refreshed", summary: {projects_due: []},
    projects: [{project_id: activeProjectId, pending_proposals: [{status: "adopted"}], card_health: {active: 2}}]};
  return {ok: true, json: async () => data};
}
"""
    checks = """
async function press(action, project) {
  button = {disabled: false, dataset: {project, proposalId: "p/#"},
    matches(sel) { return sel.split(", ").includes(".js-compound-" + action); },
    closest(sel) { return this.matches(sel) ? this : null; }};
  await click({target: button});
  assert.equal(button.disabled, false);
}
(async () => {
  const foreign = "/ui/api/projects/other%2Fproject/compound/proposals/p%2F%23/";
  for (const [action, url, payload, message] of [
    ["adopt", foreign + "adopt", {}, "已创建治理任务 T-8"],
    ["dismiss", foreign + "dismiss", {reason: "dismissed_from_ui"}, "已忽略提案"],
    ["curate", "/ui/api/projects/active/compound/curate", {}, "已发起整理任务 T-8"],
  ]) {
    calls.length = 0;
    await press(action, action === "curate" ? activeProjectId : "other/project");
    assert.deepEqual(calls, [["POST", url, payload], ["GET", "/ui/api/compound/overview?active_pid=active", undefined]]);
    assert.deepEqual(messages.at(-1), [message, false]);
    assert.equal(body.innerHTML, "refreshed");
    assert.equal(badge.textContent, "2 卡 · 0 提案");
    assert.equal(panel.dataset.compoundScope, "global");
  }
  calls.length = 0;
  failMethod = "POST";
  await press("adopt", "other/project");
  assert.equal(calls.length, 1);
  assert.deepEqual(messages.at(-1), ["操作失败：状态冲突", true]);
  failMethod = "GET";
  await press("curate", activeProjectId);
  assert.deepEqual(messages.at(-1), ["已发起整理任务 T-8，刷新失败：状态冲突", true]);
})().catch(err => { console.error(err); process.exitCode = 1; });
"""
    subprocess.run(["node", "-"], input=dom + request_js + panel_js + checks, text=True, check=True)


def test_lean_mode_compound_ui_hides_flywheel_clutter_and_renders_live_catalog(board):
    spec = board.projects.get("proj-a").spec
    repo = Path(spec.config["verify"]["repo_path"])
    (repo / "src").mkdir(parents=True, exist_ok=True)
    (repo / "src/parser.py").write_text("# parser\n", encoding="utf-8")
    (repo / "tests").mkdir(parents=True, exist_ok=True)
    (repo / "tests/test_parser.py").write_text("# guard test\n", encoding="utf-8")
    board.projects.update_config(replace(spec, config={
        **spec.config,
        "compound": {
            "enabled": True,
            "collect": False,
            "distill": False,
            "auto_create_governance_tasks": False,
            "holdout_pct": 0,
            "inject_author": True,
            "inject_review": True,
        },
    }))
    # Dismiss any seeded legacy pending proposal so proj-a enters lean mode cleanly.
    version, state = load_compound_state(board.db, "proj-a")
    for p in state["pending_proposals"]:
        p["status"] = "dismissed"
    board.db.kv_cas_put("proj-a", "compound", "current", state, expected_version=version)

    overview = board.dispatch("GET", "/ui/api/compound/overview", headers=headers("all"),
                              query={"active_pid": "proj-a"}).body
    proj_a = next(p for p in overview["projects"] if p["project_id"] == "proj-a")
    assert proj_a["catalog"] and any("docs/solutions/" in line for line in proj_a["catalog"])

    current, global_panel = render_scopes(
        {
            **proj_a,
            "cards": proj_a["cards"],
            "catalog": proj_a["catalog"],
        },
        global_cards=proj_a["cards"],
        global_proposals=proj_a["pending_proposals"],
        global_runs=proj_a["recent_runs"],
        summary=overview["summary"],
    )
    # Lean header bar & pulse strip replace legacy flywheel buttons and A/B stats.
    assert "极简模式 · 双端目录 + 返工自沉淀" in current
    assert "调整设置" in current
    assert "/ui/projects/proj-a?view=settings&amp;section=patrol" in current
    assert "立即采集信号" not in current
    assert "一键发起整理单" not in current
    assert "待采纳提案" not in current
    assert "半自动模式" not in current
    assert "实证效果（30 天）" not in current
    assert "活跃目录卡片" in current
    assert "Author + Review" in current
    assert "返工同单自沉淀" in current
    assert "校验于 2026-12-06" in current
    # Live 1-line catalog preview & 3-step lean flow appear; no inline style/onclick (strict CSP) or XSS.
    assert "预览实时 1 行目录" in current
    assert html.escape(proj_a["catalog"][0]) in current
    assert XSS not in current
    assert re.findall(r"<li><strong>(.*?)</strong>", current) == [
        "① 开工扫目录", "② 审查核雷区", "③ 返工同单沉淀",
    ]
    assert 'style="' not in current and "onclick=" not in current
    # Global view promotes card index first and omits empty cross-project proposal queue.
    assert "跨项目蒸馏提案" not in global_panel
    assert "全局方案卡片索引" in global_panel
    assert "极简双端" in global_panel
