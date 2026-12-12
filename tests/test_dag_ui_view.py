"""Comprehensive tests for UI-32: Interactive Task DAG Visualization & Active Assignee Visibility.

Covers:
- Strict CSP compliance (zero inline style/onclick, only external theme and app scripts).
- Server-side authoritative assignee & lease-expiry semantics across >12 tasks (lazy-detail mode):
  claimed (active), claimed (expired lease -> '租约已到期，待核实'), verifying (separate state & assignee),
  and non-active states (no stale active assignee).
- Normalized `data-depends` JSON (self-loop/missing/cancelled filtered) and unique `.task-card` invariant.
- Project-agnostic JS/CSS & arbitrary task IDs without milestones.
- Direct Node execution of served `/ui/assets/app.js` (`UI_JS`) verifying:
  - Scope-before-reduction (`A -> B(done) -> C` + `A -> C` preserves `A -> C` when `B` is hidden).
  - `open_deps` strict 1-hop done prerequisite expansion.
  - Benchmark scale fixture (67 open: 25 + 17 connected + 25 isolated; 59 raw -> 45 core + 14 redundant; 3 active).
  - Deterministic Sugiyama layout coordinates, zero bounding-box overlap in TB & LR, redundant toggle stability.
  - Tarjan SCC cycle detection & non-silent degradation (healthy sibling components still lay out normally).
  - All-isolated, all-done, and CJK/long-token text wrapping edge cases.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from dcp.core import ProjectSpec, StateDB, TaskSpec, ValidationError
from dcp.core.tasks.models import sanitize_public_task_context
from dcp.server import ControlPlaneApp
from dcp.server.ui import (
    UI_CSS,
    UI_JS,
    _fmt_elapsed_short,
    _resolve_active_claimed_at,
    render_board_page,
    render_task_details_html,
)


def _html(resp: Any) -> str:
    assert resp.status == 200
    assert resp.raw_bytes is not None
    return resp.raw_bytes.decode("utf-8")


def _assert_strict_csp(html_doc: str) -> None:
    assert 'style="' not in html_doc
    assert "onclick=" not in html_doc
    scripts = re.findall(r"<script\b[^>]*>", html_doc, re.IGNORECASE)
    assert len(scripts) == 2
    assert re.fullmatch(r'<script src="/ui/assets/theme\.js\?v=[0-9a-f]{16}">', scripts[0])
    assert re.fullmatch(r'<script src="/ui/assets/app\.js\?v=[0-9a-f]{16}" defer>', scripts[1])


def _make_app(tmp_path: Path, pid: str = "demo") -> ControlPlaneApp:
    db = StateDB(tmp_path / "state.db")
    app = ControlPlaneApp(db)
    spec = ProjectSpec(
        project_id=pid,
        provider="local",
        host="local",
        repository_id=f"local:{pid}",
        repository_slug=f"local/{pid}",
        default_branch="main",
        adapter="generic.v1",
        config={
            "delivery_mode": "local_main",
            "github_sync": {"enabled": False, "auto_close_on_complete": False},
        },
    )
    app.projects.register(spec)
    return app


def _card_block(html: str, tid: str) -> str:
    marker = f'data-task-id="{tid}"'
    assert marker in html, f"missing card {tid}"
    return html.split(marker, 1)[1].split("</article>", 1)[0]


def test_dag_html_structure_csp_assignee_and_lease_semantics_over_12_tasks(tmp_path: Path) -> None:
    app = _make_app(tmp_path, "generic-board")

    # Seed > 12 tasks to force lazy-detail mode (len(tasks) > 12)
    app.tasks.add_task("generic-board", TaskSpec("CORE-1", "Done base task", priority=10))
    app.tasks.complete_task("generic-board", "CORE-1")

    # Active claimed task (valid lease, custom harness with '&')
    app.tasks.add_task(
        "generic-board",
        TaskSpec("CORE-2", 'Active <script>alert(1)</script> "quoted" & task', priority=20, depends_on=("CORE-1",)),
    )
    app.tasks.claim_task(
        "generic-board",
        "CORE-2",
        owner_thread="worker-alpha&<1>",
        harness="Other & Co",
        lease_seconds=3600.0,
        now=1000.0,
    )

    # Claimed task with EXPIRED lease at snapshot time (must be explicitly flagged, not silently released)
    app.tasks.add_task(
        "generic-board",
        TaskSpec("CORE-3", "Expired lease task", priority=22, depends_on=("CORE-1",)),
    )
    app.tasks.claim_task(
        "generic-board",
        "CORE-3",
        owner_thread="stale-worker-09",
        harness="codex",
        lease_seconds=60.0,
        now=500.0,
    )

    # Verifying task (must display verifying state AND assignee separately, NOT marked expired)
    app.tasks.add_task(
        "generic-board",
        TaskSpec("CORE-4", "Verifying candidate task", priority=24, depends_on=("CORE-1",)),
    )
    app.tasks.claim_task(
        "generic-board",
        "CORE-4",
        owner_thread="verify-worker-7",
        harness="antigravity",
        lease_seconds=30.0,
        now=500.0,
    )
    with app.db.write() as conn:
        conn.execute(
            "UPDATE tasks SET state = 'verifying' WHERE project_id = 'generic-board' AND task_id = 'CORE-4'"
        )

    # Requeued task that previously had an owner/harness -> must NOT show active assignee badge!
    app.tasks.add_task(
        "generic-board",
        TaskSpec("CORE-5", "Requeued ready task", priority=26, depends_on=("CORE-1",)),
    )
    app.tasks.claim_task("generic-board", "CORE-5", owner_thread="former-worker", harness="codex", now=800.0)
    app.tasks.requeue_task("generic-board", "CORE-5")

    # Pending downstream depending on active tasks + missing external ID
    app.tasks.add_task(
        "generic-board",
        TaskSpec("PIPE-6", "Converging downstream", priority=30, depends_on=("CORE-2", "CORE-3", "MISSING-999")),
    )

    # Cancelled task (must not appear as a task-card or valid dep)
    app.tasks.add_task("generic-board", TaskSpec("CANCEL-7", "Cancelled item", priority=90))
    with app.db.write() as conn:
        conn.execute(
            "UPDATE tasks SET state = 'cancelled' WHERE project_id = 'generic-board' AND task_id = 'CANCEL-7'"
        )

    # Add 8 more isolated tasks so total > 12 (lazy-detail threshold)
    for i in range(8, 16):
        app.tasks.add_task("generic-board", TaskSpec(f"OPS-{i}", f"Standalone task {i}", priority=40 + i))

    tasks_list = [t.to_dict() for t in app.tasks.list_tasks("generic-board")]
    proj_dict = app.projects.get("generic-board").to_dict()
    html = render_board_page(
        projects=[proj_dict],
        active_project=proj_dict,
        tasks=tasks_list,
        progress=app.tasks.progress_summary("generic-board"),
        ready_next_ids={"CORE-5"},
        operations=[],
        health={"writer_epoch": 1, "storage": {}},
        now=1200.0,  # CORE-2 valid (until 4600), CORE-3 expired (until 560), CORE-4 verifying
    )
    _assert_strict_csp(html)

    # Layout switcher has all 3 modes & DAG container exists
    assert 'data-layout-mode="board"' in html
    assert 'data-layout-mode="list"' in html
    assert 'data-layout-mode="dag"' in html
    assert 'id="dag-board"' in html

    # Lazy details active (>12 tasks), unique card per non-cancelled task (14 tasks)
    card_ids = re.findall(r'<article class="task-card"[^>]*data-task-id="([^"]+)"', html)
    assert len(card_ids) == 14
    assert len(set(card_ids)) == 14
    assert "CANCEL-7" not in card_ids

    # CORE-2: active claimed with custom harness + XSS escaped, visible on collapsed list row!
    c2 = _card_block(html, "CORE-2")
    assert 'data-owner="worker-alpha&amp;&lt;1&gt;"' in c2
    assert 'data-assignee="Other &amp; Co · worker-alpha&amp;&lt;1&gt;"' in c2
    assert 'data-lease-expired="0"' in c2
    assert 'class="row-assignee"' in c2
    assert "Other &amp; Co · worker-alpha&amp;&lt;1&gt;" in c2
    assert "<script>alert(1)</script>" not in html
    assert 'data-depends="[&quot;CORE-1&quot;]"' in c2

    # CORE-3: expired claimed lease -> explicitly flagged, recorded owner preserved
    c3 = _card_block(html, "CORE-3")
    assert 'data-lease-expired="1"' in c3
    assert 'data-assignee="Codex · stale-worker-09"' in c3
    assert "租约已到期，待核实" in c3
    assert 'class="row-assignee is-expired"' in c3

    # CORE-4: verifying -> separate state pill + assignee, lease_expired=0
    c4 = _card_block(html, "CORE-4")
    assert 'data-state="verifying"' in c4
    assert 'data-lease-expired="0"' in c4
    assert 'class="row-state-pill row-state-verifying">验证中<' in c4
    assert 'data-assignee="Antigravity · verify-worker-7"' in c4
    assert 'class="row-assignee"' in c4

    # CORE-5: requeued back to ready -> NO active assignee!
    c5 = _card_block(html, "CORE-5")
    assert 'data-owner=""' in c5
    assert 'data-assignee=""' in c5
    assert 'class="row-assignee' not in c5

    # PIPE-6: missing external dep ID filtered out of normalized data-depends
    c6 = _card_block(html, "PIPE-6")
    m_dep = re.search(r'data-depends="([^"]*)"', c6)
    assert m_dep is not None
    assert m_dep.group(1) == "[&quot;CORE-2&quot;,&quot;CORE-3&quot;]"
    assert "MISSING-999" not in m_dep.group(1)


def test_group_by_milestone_offers_explicit_dag_jump_link(tmp_path: Path) -> None:
    app = _make_app(tmp_path, "proj-links")
    app.tasks.add_task("proj-links", TaskSpec("T-1", "Root", priority=10))
    app.tasks.add_task("proj-links", TaskSpec("T-2", "Child", priority=20, depends_on=("T-1",)))

    html_ms = _html(app.dispatch("GET", "/ui/projects/proj-links", query={"group_by": "milestone"}))
    _assert_strict_csp(html_ms)
    assert "查看全项目依赖图 →" in html_ms
    assert "layout=dag" in html_ms
    assert "from_group_by=milestone" in html_ms


def test_assets_project_agnostic_and_valid_js_concatenation() -> None:
    assets_dir = Path(__file__).resolve().parents[1] / "src" / "dcp" / "server" / "ui" / "assets"
    dag_js = (assets_dir / "dag.js").read_text(encoding="utf-8")
    dag_css = (assets_dir / "dag.css").read_text(encoding="utf-8")

    # Zero project-specific identifiers in JS/CSS assets
    assert "acme" not in dag_js.lower()
    assert "acme" not in dag_css.lower()

    # Concatenation order: dag.js factory MUST precede app.js consumer in UI_JS
    assert UI_JS.index("__DCP_DAG__") < UI_JS.index("function getDagController()")
    assert ".dag-board" in UI_CSS
    assert ".row-assignee" in UI_CSS
    assert ".kanban-card-assignee" in UI_CSS
    assert "overscroll-behavior: contain" in UI_CSS
    assert ".dag-node-halo" in UI_CSS
    assert ".dag-node-foot-band" in UI_CSS
    assert ".dag-mm-active-ring" in UI_CSS
    assert ".dag-tray-active-pill" in UI_CSS
    assert ".dag-edge.is-active-touch" in UI_CSS
    assert ".dag-elapsed-bg" in UI_CSS
    assert ".dag-elapsed-text" in UI_CSS
    assert ".row-elapsed" in UI_CSS
    assert ".kanban-card-elapsed" in UI_CSS
    assert ".dag-tray-elapsed" in UI_CSS
    assert ".detail-elapsed" in UI_CSS
    assert "gesturestart" in dag_js and "gesturechange" in dag_js

    node_bin = shutil.which("node")
    if node_bin is None:
        pytest.skip("node binary not available")
    for name, src in (("dag.js", dag_js), ("UI_JS", UI_JS)):
        proc = subprocess.run([node_bin, "--check"], input=src, capture_output=True, text=True, check=False)
        assert proc.returncode == 0, f"node --check failed for {name}: {proc.stderr}"


def test_dag_engine_algorithms_via_node_runtime() -> None:
    """Execute the actual dag.js engine in Node to verify graph semantics, scale benchmark, cycles & layout invariants."""
    node_bin = shutil.which("node")
    if node_bin is None:
        pytest.skip("node binary not available")

    dag_js_path = Path(__file__).resolve().parents[1] / "src" / "dcp" / "server" / "ui" / "assets" / "dag.js"
    harness = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const src = fs.readFileSync(require("path").join(require("path").dirname(process.argv[1]), "time.js"), "utf8") + fs.readFileSync(process.argv[1], "utf8");
const sandbox = { window: {}, console };
sandbox.globalThis = sandbox.window;
vm.runInNewContext(src, sandbox);

const dag = sandbox.window.__DCP_DAG__;
assert(dag && typeof dag._computeGraphModel === "function" && typeof dag._layoutComponent === "function");

function mkNode(id, state, dependsOn = [], extra = {}) {
  const bucket = state === "claimed" || state === "verifying" ? "active" : state;
  return {
    id, idText: id, title: "Title for " + id, state, bucket, bucketLabel: state,
    prio: "P1", prioCls: "prio-p1", prioNum: extra.prioNum ?? 20, scope: extra.scope || "other",
    owner: extra.owner || "", harness: extra.harness || "", assignee: extra.assignee || "",
    leaseExpired: !!extra.leaseExpired, readyNext: !!extra.readyNext,
    blockedReason: "", escReason: "", escKind: "", rework: false, env: "", age: "",
    dependsOn,
  };
}

// 1. P0 Scope-before-reduction: A -> B(done) -> C AND A -> C.
// In "open" scope (B hidden), A -> C MUST survive as a core edge!
{
  const nodes = [
    mkNode("A", "ready", []),
    mkNode("B", "done", ["A"]),
    mkNode("C", "pending", ["A", "B"]),
    mkNode("D", "done", []),
  ];
  // Also make B depend on D to test 1-hop vs 2-hop
  nodes[1].dependsOn = ["A", "D"];
  const mOpen = dag._computeGraphModel(nodes, { scopeMode: "open" });
  assert.strictEqual(mOpen.components.length, 1);
  assert.strictEqual(mOpen.components[0].coreEdges.length, 1);
  assert.strictEqual(mOpen.components[0].coreEdges[0].from, "A");
  assert.strictEqual(mOpen.components[0].coreEdges[0].to, "C");
  assert.strictEqual(mOpen.components[0].redundantEdges.length, 0);

  // "open_deps" expands strictly 1 hop upstream from open seeds -> includes B, excludes D (2 hops)!
  const mDeps = dag._computeGraphModel(nodes, { scopeMode: "open_deps" });
  assert(mDeps.scopeSet.has("B"), "direct done dep B must be included");
  assert(!mDeps.scopeSet.has("D"), "2-hop done dep D must NOT be included");
  assert.strictEqual(mDeps.components[0].coreEdges.length, 2); // A->B, B->C
  assert.strictEqual(mDeps.components[0].redundantEdges.length, 1); // A->C now redundant via B
}

// 2. Cycle detection: cyclic component flagged (never silently dropped), healthy sibling lays out normally!
{
  const nodes = [
    mkNode("CYC-1", "pending", ["CYC-3"]),
    mkNode("CYC-2", "pending", ["CYC-1"]),
    mkNode("CYC-3", "pending", ["CYC-2"]),
    mkNode("OK-1", "claimed", [], { owner: "w1", assignee: "Codex · w1" }),
    mkNode("OK-2", "pending", ["OK-1"]),
  ];
  const m = dag._computeGraphModel(nodes, { scopeMode: "open" });
  assert.strictEqual(m.components.length, 2);
  const cyc = m.components.find((c) => c.hasCycle);
  const ok = m.components.find((c) => !c.hasCycle);
  assert(cyc, "cyclic component must be detected");
  assert.strictEqual(cyc.cycleNodeIds.size, 3);
  assert.strictEqual(cyc.cycleEdges.length, 3);
  assert(ok && ok.nodes.length === 2, "healthy sibling component must remain acyclic");
  const layoutOk = dag._layoutComponent(ok, "TB");
  assert.strictEqual(layoutOk.nodePositions.size, 2);
}

// 3. Benchmark-scale load fixture: 67 open (25 + 17 connected + 25 isolated), 59 raw edges -> 45 core + 14 redundant
{
  const nodes = [];
  // Component A: 25 nodes, 13-layer backbone with branches & 9 redundant transitive edges
  for (let i = 1; i <= 25; i++) {
    nodes.push(mkNode("M-" + i, i <= 3 ? "claimed" : "pending", [], {
      prioNum: 10 + i,
      owner: i <= 3 ? "worker-" + i : "",
      assignee: i <= 3 ? "Codex · worker-" + i : "",
    }));
  }
  const byId = new Map(nodes.map((n) => [n.id, n]));
  const addEdge = (u, v) => byId.get(v).dependsOn.push(u);
  // 28 core edges across 25 nodes (depth 13)
  const coreA = [
    ["M-1","M-4"],["M-4","M-5"],["M-4","M-6"],["M-5","M-7"],["M-5","M-8"],["M-6","M-8"],
    ["M-2","M-8"],["M-7","M-9"],["M-8","M-9"],["M-7","M-10"],["M-9","M-11"],["M-3","M-11"],
    ["M-11","M-12"],["M-12","M-13"],["M-13","M-14"],["M-14","M-15"],["M-10","M-15"],
    ["M-15","M-16"],["M-16","M-17"],["M-16","M-18"],["M-16","M-19"],["M-16","M-20"],
    ["M-16","M-21"],["M-16","M-22"],["M-21","M-23"],["M-22","M-24"],["M-25","M-23"],["M-25","M-24"]
  ];
  const redA = [
    ["M-2","M-11"],["M-2","M-12"],["M-3","M-12"],["M-9","M-12"],
    ["M-13","M-15"],["M-13","M-16"],["M-14","M-16"],["M-14","M-21"],["M-10","M-16"]
  ];
  for (const [u, v] of coreA) addEdge(u, v);
  for (const [u, v] of redA) addEdge(u, v);

  // Component B: 17 nodes, 9-layer backbone with 17 core edges + 5 redundant edges
  for (let i = 1; i <= 17; i++) {
    const id = "S-" + i;
    const n = mkNode(id, i <= 5 ? "ready" : "pending", [], { prioNum: 30 + i });
    nodes.push(n);
    byId.set(id, n);
  }
  const coreB = [
    ["S-1","S-6"],["S-2","S-6"],["S-3","S-7"],["S-4","S-7"],["S-5","S-8"],
    ["S-6","S-9"],["S-7","S-9"],["S-8","S-10"],["S-9","S-11"],["S-10","S-11"],
    ["S-11","S-12"],["S-12","S-13"],["S-13","S-14"],["S-13","S-15"],["S-14","S-16"],
    ["S-15","S-16"],["S-16","S-17"]
  ];
  const redB = [
    ["S-1","S-9"],["S-6","S-11"],["S-9","S-13"],["S-11","S-16"],["S-12","S-17"]
  ];
  for (const [u, v] of coreB) addEdge(u, v);
  for (const [u, v] of redB) addEdge(u, v);

  // 25 isolated open tasks + 10 done tasks
  for (let i = 1; i <= 25; i++) nodes.push(mkNode("ISO-" + i, i % 2 === 0 ? "blocked" : "ready", []));
  for (let i = 1; i <= 10; i++) nodes.push(mkNode("DONE-" + i, "done", []));

  const m = dag._computeGraphModel(nodes, { scopeMode: "open" });
  assert.strictEqual(m.totals.inScope, 67);
  assert.strictEqual(m.components.length, 2);
  assert.strictEqual(JSON.stringify(m.components.map((c) => c.nodes.length)), "[25,17]");
  assert.strictEqual(m.isolatedNodes.length, 25);
  assert.strictEqual(m.totals.rawEdges, 59);
  assert.strictEqual(m.totals.coreEdges, 45);
  assert.strictEqual(m.totals.redundantEdges, 14);
  assert.strictEqual(m.totals.active, 3);

  // Verify TB & LR layouts: determinism, monotonicity, zero bounding-box overlap!
  for (const dir of ["TB", "LR"]) {
    for (const comp of m.components) {
      const l1 = dag._layoutComponent(comp, dir);
      const l2 = dag._layoutComponent(comp, dir);
      assert.strictEqual(l1.nodePositions.size, comp.nodes.length);
      const rects = [];
      for (const [id, r1] of l1.nodePositions.entries()) {
        const r2 = l2.nodePositions.get(id);
        assert.strictEqual(r1.x, r2.x, "deterministic X");
        assert.strictEqual(r1.y, r2.y, "deterministic Y");
        rects.push({ id, ...r1 });
      }
      // Strict edge direction monotonicity (prereq strictly before dependent along main axis)
      for (const e of comp.coreEdges) {
        const pu = l1.nodePositions.get(e.from);
        const pv = l1.nodePositions.get(e.to);
        if (dir === "TB") assert(pu.y + pu.h < pv.y, `TB monotonicity failed: ${e.from}->${e.to}`);
        else assert(pu.x + pu.w < pv.x, `LR monotonicity failed: ${e.from}->${e.to}`);
      }
      // Strict pairwise non-overlap across all real cards
      for (let i = 0; i < rects.length; i++) {
        for (let j = i + 1; j < rects.length; j++) {
          const a = rects[i], b = rects[j];
          const overlapX = a.x < b.x + b.w && a.x + a.w > b.x;
          const overlapY = a.y < b.y + b.h && a.y + a.h > b.y;
          assert(!(overlapX && overlapY), `overlap detected between ${a.id} and ${b.id} in ${dir}`);
        }
      }
    }
  }
}

// 4. All-isolated & all-done & text wrapping edge cases
{
  const isoOnly = [mkNode("I-1", "ready"), mkNode("I-2", "blocked")];
  const mIso = dag._computeGraphModel(isoOnly, { scopeMode: "open" });
  assert.strictEqual(mIso.components.length, 0);
  assert.strictEqual(mIso.isolatedNodes.length, 2);

  const doneOnly = [mkNode("D-1", "done"), mkNode("D-2", "done", ["D-1"])];
  const mDoneOpen = dag._computeGraphModel(doneOnly, { scopeMode: "open" });
  assert.strictEqual(mDoneOpen.totals.inScope, 0);
  const mDoneAll = dag._computeGraphModel(doneOnly, { scopeMode: "all" });
  assert.strictEqual(mDoneAll.components.length, 1);

  const wrappedCjk = dag._wrapLines("账户驱动策略研究 T3：策略程序隔离沙箱执行、时点防泄漏裁剪与逐时点确定性重放", 220, 12.5, 2);
  assert(wrappedCjk.length === 2 && wrappedCjk[1].endsWith("…"));
  const wrappedUnspaced = dag._wrapLines("SuperLongUnspacedIdentifierWithoutSpacesOrDelimiters1234567890ABCDEFGHIJKLMNOPQRSTUVWXYZ", 220, 12.5, 2);
  assert(wrappedUnspaced.length === 2 && wrappedUnspaced[1].endsWith("…"));
}

// 5. Mac trackpad / wheel calibration & soft pan bounds
{
  assert(typeof dag._computeWheelAction === "function" && typeof dag._clampPanOffset === "function");

  // 5a. Mac trackpad micro-pinch tick (ctrlKey=true, deltaY=-2): gentle proportional step, never 1.12x jump
  const microPinch = dag._computeWheelAction({ ctrlKey: true, deltaMode: 0, deltaX: 0, deltaY: -2 }, 1.0);
  assert.strictEqual(microPinch.kind, "zoom");
  assert(microPinch.factor > 1.01 && microPinch.factor < 1.025, `unexpected micro-pinch factor: ${microPinch.factor}`);

  // 5b. Full smooth pinch-out stream (25 micro-ticks of -3px = -75px total) yields controlled ~1.75x zoom
  let scale = 1.0;
  for (let i = 0; i < 25; i++) {
    const act = dag._computeWheelAction({ ctrlKey: true, deltaMode: 0, deltaX: 0, deltaY: -3 }, scale);
    scale = act.nextScale;
  }
  assert(scale > 1.65 && scale < 1.85, `25-tick pinch should yield smooth controlled zoom, got ${scale}`);

  // 5c. Discrete Cmd/Ctrl+wheel spike (-120px) is clamped to <= ~1.20x per step
  const wheelZoomIn = dag._computeWheelAction({ metaKey: true, deltaMode: 0, deltaX: 0, deltaY: -120 }, 1.0);
  assert.strictEqual(wheelZoomIn.kind, "zoom");
  assert(wheelZoomIn.factor > 1.15 && wheelZoomIn.factor <= 1.21, `unexpected clamped wheel zoom: ${wheelZoomIn.factor}`);
  const lineZoomOut = dag._computeWheelAction({ ctrlKey: true, deltaMode: 1, deltaX: 0, deltaY: 3 }, 1.0);
  assert.strictEqual(lineZoomOut.kind, "zoom");
  assert(lineZoomOut.factor >= 0.82 && lineZoomOut.factor < 0.86, `unexpected line zoom out: ${lineZoomOut.factor}`);

  // 5d. Plain two-finger trackpad scroll pans smoothly in 2D without accidental zooming
  const trackpadPan = dag._computeWheelAction({ ctrlKey: false, metaKey: false, deltaMode: 0, deltaX: 14, deltaY: 22 }, 1.0);
  assert.strictEqual(trackpadPan.kind, "pan");
  assert.strictEqual(trackpadPan.dx, -14);
  assert.strictEqual(trackpadPan.dy, -22);

  // 5e. Shift + vertical mouse wheel pans horizontally
  const shiftPan = dag._computeWheelAction({ shiftKey: true, deltaMode: 1, deltaX: 0, deltaY: 3 }, 1.0);
  assert.strictEqual(shiftPan.kind, "pan");
  assert.strictEqual(shiftPan.dx, -54);
  assert.strictEqual(shiftPan.dy, 0);

  // 5f. Zero / NaN wheel events are no-ops
  assert.strictEqual(dag._computeWheelAction({ ctrlKey: true, deltaY: 0 }, 1.0).kind, "noop");
  assert.strictEqual(dag._computeWheelAction({ deltaX: NaN, deltaY: 0 }, 1.0).kind, "noop");

  // 5g. Soft pan clamping keeps graph reachable even after huge inertia flick
  const cNeg = dag._clampPanOffset(-99999, -99999, 1.0, 1200, 1600, 1000, 700);
  assert.strictEqual(cNeg.tx, 120 - 1200);
  assert.strictEqual(cNeg.ty, 120 - 1600);
  const cPos = dag._clampPanOffset(99999, 99999, 1.0, 1200, 1600, 1000, 700);
  assert.strictEqual(cPos.tx, 1000 - 120);
  assert.strictEqual(cPos.ty, 700 - 120);
  const cMid = dag._clampPanOffset(100, -200, 1.0, 1200, 1600, 1000, 700);
  assert.strictEqual(cMid.tx, 100);
  assert.strictEqual(cMid.ty, -200);
}

console.log("ALL_DAG_NODE_CHECKS_PASSED");
"""
    proc = subprocess.run(
        [node_bin, "-e", harness, str(dag_js_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Node DAG engine tests failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "ALL_DAG_NODE_CHECKS_PASSED" in proc.stdout


def test_elapsed_short_formatting_boundaries_py_and_js() -> None:
    """Verify Python `_fmt_elapsed_short` and JS `formatElapsedShort` match identically across boundaries."""
    cases: list[tuple[float, str]] = [
        (-12.0, "<1m"),
        (0.0, "<1m"),
        (59.9, "<1m"),
        (60.0, "1m"),
        (119.9, "1m"),
        (1500.0, "25m"),
        (3599.0, "59m"),
        (3600.0, "1h"),
        (3659.0, "1h"),
        (5400.0, "1h 30m"),
        (7200.0, "2h"),
        (86399.0, "23h 59m"),
        (86400.0, "1d"),
        (86400.0 + 3599.0, "1d"),
        (86400.0 + 3600.0, "1d 1h"),
        (2 * 86400.0 + 4 * 3600.0 + 18 * 60.0, "2d 4h"),
    ]
    for sec, expected in cases:
        assert _fmt_elapsed_short(sec) == expected
    assert _fmt_elapsed_short(float("nan")) == ""
    assert _fmt_elapsed_short(float("inf")) == ""
    assert _fmt_elapsed_short(True) == ""  # type: ignore[arg-type]

    node_bin = shutil.which("node")
    if node_bin is None:
        pytest.skip("node binary not available")
    dag_js_path = Path(__file__).resolve().parents[1] / "src" / "dcp" / "server" / "ui" / "assets" / "dag.js"
    js_cases = json.dumps(cases)
    script = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");
const src = fs.readFileSync(require("path").join(require("path").dirname(process.argv[1]), "time.js"), "utf8") + fs.readFileSync(process.argv[1], "utf8");
const cases = JSON.parse(process.argv[2]);
const sandbox = { window: {}, console };
sandbox.globalThis = sandbox.window;
vm.runInNewContext(src, sandbox);
const fmt = sandbox.window.__DCP_DAG__.formatElapsedShort;
assert.strictEqual(typeof fmt, "function");
for (const [sec, expected] of cases) {
  assert.strictEqual(fmt(sec), expected, `mismatch for ${sec}`);
}
assert.strictEqual(fmt(NaN), "");
assert.strictEqual(fmt(Infinity), "");
"""
    proc = subprocess.run([node_bin, "-e", script, str(dag_js_path), js_cases], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr


def test_claimed_at_lifecycle_persistence_and_exit_cleanup(tmp_path: Path) -> None:
    """`claimed_at` is persisted on claim, immune to heartbeats/fences, and cleared on every exit transition."""
    with pytest.raises(ValidationError):
        sanitize_public_task_context({"claimed_at": 12345.0})

    app = _make_app(tmp_path, "timer-life")

    # 1. Claim persists `claimed_at`; heartbeat, delivery fence & non-terminal failure preserve original start
    app.tasks.add_task("timer-life", TaskSpec("T-1", "Heartbeat preserved", priority=10, owned_paths=("src/a.py",)))
    claimed = app.tasks.claim_task(
        "timer-life", "T-1", owner_thread="w1", harness="codex", lease_seconds=3600.0, now=1000.0
    )
    assert claimed.context["claimed_at"] == 1000.0
    hb = app.tasks.heartbeat_task(
        "timer-life", "T-1", claim_token=str(claimed.claim_token), lease_seconds=3600.0, now=2500.0
    )
    assert hb.context["claimed_at"] == 1000.0
    assert hb.updated_at == 2500.0
    fenced = app.tasks.acquire_delivery_fence(
        "timer-life",
        "T-1",
        claim_token=str(claimed.claim_token),
        operation_id="op-1",
        commit_sha="a" * 40,
        now=2600.0,
    )
    assert fenced.context["claimed_at"] == 1000.0
    unfenced = app.tasks.release_delivery_fence("timer-life", "T-1", operation_id="op-1", now=2700.0)
    assert unfenced is not None and unfenced.context["claimed_at"] == 1000.0
    fail_1 = app.tasks.record_failure(
        "timer-life", "T-1", reason="transient test fail", expected_claim_token=str(claimed.claim_token), now=2800.0
    )
    assert fail_1.state == "claimed"
    assert fail_1.context["claimed_at"] == 1000.0

    # Complete clears `claimed_at`
    done_rec, _ = app.tasks.complete_task("timer-life", "T-1", expected_claim_token=str(claimed.claim_token), now=6400.0)
    assert done_rec.state == "done"
    assert "claimed_at" not in done_rec.context

    # 2. mark_awaiting_acceptance clears `claimed_at`
    app.tasks.add_task("timer-life", TaskSpec("T-2", "Awaiting acceptance", priority=10))
    c2 = app.tasks.claim_task("timer-life", "T-2", owner_thread="w2", harness="codex", now=2000.0)
    assert c2.context["claimed_at"] == 2000.0
    aw = app.tasks.mark_awaiting_acceptance("timer-life", "T-2", expected_claim_token=str(c2.claim_token), now=4000.0)
    assert aw.state == "awaiting_acceptance"
    assert "claimed_at" not in aw.context

    # 3. requeue clears `claimed_at`; re-claim resets fresh round start time
    app.tasks.add_task("timer-life", TaskSpec("T-3", "Requeue & re-claim", priority=10))
    c3 = app.tasks.claim_task("timer-life", "T-3", owner_thread="w3", harness="codex", now=3000.0)
    rq = app.tasks.requeue_task("timer-life", "T-3", expected_claim_token=str(c3.claim_token), now=3500.0)
    assert rq.state == "ready"
    assert "claimed_at" not in rq.context
    c3_round2 = app.tasks.claim_task("timer-life", "T-3", owner_thread="w3b", harness="codex", now=5000.0)
    assert c3_round2.context["claimed_at"] == 5000.0

    # 4. block_task clears `claimed_at`
    app.tasks.add_task("timer-life", TaskSpec("T-4", "Block from claimed", priority=10))
    c4 = app.tasks.claim_task("timer-life", "T-4", owner_thread="w4", harness="codex", now=4000.0)
    blk = app.tasks.block_task(
        "timer-life", "T-4", reason="waiting external", expected_claim_token=str(c4.claim_token), now=4500.0
    )
    assert blk.state == "blocked"
    assert "claimed_at" not in blk.context

    # 5. escalate_task clears `claimed_at`
    app.tasks.add_task("timer-life", TaskSpec("T-5", "Escalate from claimed", priority=10))
    app.tasks.claim_task("timer-life", "T-5", owner_thread="w5", harness="codex", now=4100.0)
    esc = app.tasks.escalate_task("timer-life", "T-5", reason="needs decision", now=4600.0)
    assert esc.state == "escalated"
    assert "claimed_at" not in esc.context

    # 6. cancel_task clears `claimed_at`
    app.tasks.add_task("timer-life", TaskSpec("T-6", "Cancel from claimed", priority=10))
    c6 = app.tasks.claim_task("timer-life", "T-6", owner_thread="w6", harness="codex", now=4200.0)
    can = app.tasks.cancel_task(
        "timer-life", "T-6", reason="obsolete", expected_claim_token=str(c6.claim_token), now=4700.0
    )
    assert can.state == "cancelled"
    assert "claimed_at" not in can.context

    # 7. expire_task_leases clears `claimed_at`
    app.tasks.add_task("timer-life", TaskSpec("T-7", "Expire lease", priority=10))
    app.tasks.claim_task("timer-life", "T-7", owner_thread="w7", harness="codex", lease_seconds=60.0, now=4300.0)
    reaped = app.tasks.expire_task_leases(project_id="timer-life", now=4400.0)
    assert len(reaped) == 1 and reaped[0]["task_id"] == "T-7"
    t7_after = app.tasks.get("timer-life", "T-7")
    assert t7_after.state == "ready"
    assert "claimed_at" not in t7_after.context

    # 8. retry budget exhaustion clears `claimed_at`
    app.tasks.add_task("timer-life", TaskSpec("T-8", "Exhaust retries", priority=10, max_auto_retries=1))
    c8 = app.tasks.claim_task("timer-life", "T-8", owner_thread="w8", harness="codex", now=4400.0)
    f8 = app.tasks.record_failure(
        "timer-life", "T-8", reason="boom", expected_claim_token=str(c8.claim_token), now=4800.0
    )
    assert f8.state == "escalated"
    assert "claimed_at" not in f8.context


def test_active_elapsed_ssr_list_details_and_legacy_fallback(tmp_path: Path) -> None:
    """Verify SSR elapsed pills, legacy fallback precedence, detail drawer, and non-active isolation."""
    app = _make_app(tmp_path, "elapsed-ui")

    # T-1: Exact `claimed_at` (1h 30m elapsed, heartbeat later does not skew start time)
    app.tasks.add_task("elapsed-ui", TaskSpec("CORE-1", "Exact active task", priority=10, owned_paths=("src/a.py",)))
    c1 = app.tasks.claim_task(
        "elapsed-ui", "CORE-1", owner_thread="worker-1", harness="codex", lease_seconds=10000.0, now=10000.0
    )
    app.tasks.heartbeat_task(
        "elapsed-ui", "CORE-1", claim_token=str(c1.claim_token), lease_seconds=10000.0, now=14000.0
    )

    # T-2: Expired lease (2h 15m elapsed -> is-expired styling)
    app.tasks.add_task("elapsed-ui", TaskSpec("CORE-2", "Expired active task", priority=20))
    app.tasks.claim_task(
        "elapsed-ui", "CORE-2", owner_thread="worker-2", harness="antigravity", lease_seconds=1800.0, now=7300.0
    )

    # T-3: Legacy claimed task WITHOUT `context.claimed_at` -> falls back to `path_leases.acquired_at` (approx=1)
    app.tasks.add_task("elapsed-ui", TaskSpec("CORE-3", "Legacy leased task", priority=30, owned_paths=("src/c.py",)))
    app.tasks.claim_task(
        "elapsed-ui", "CORE-3", owner_thread="worker-3", harness="codex", lease_seconds=10000.0, now=11800.0
    )
    with app.db.write() as conn:
        row = conn.execute(
            "SELECT context_json FROM tasks WHERE project_id = 'elapsed-ui' AND task_id = 'CORE-3'"
        ).fetchone()
        ctx3 = json.loads(row["context_json"])
        ctx3.pop("claimed_at", None)
        conn.execute(
            "UPDATE tasks SET context_json = ?, updated_at = 15000.0 WHERE project_id = 'elapsed-ui' AND task_id = 'CORE-3'",
            (json.dumps(ctx3),),
        )

    # T-4: Legacy claimed task WITHOUT `claimed_at` AND without `path_leases` -> falls back to `updated_at`
    app.tasks.add_task("elapsed-ui", TaskSpec("CORE-4", "Legacy unleased task", priority=40))
    app.tasks.claim_task(
        "elapsed-ui", "CORE-4", owner_thread="worker-4", harness="codex", lease_seconds=10000.0, now=14500.0
    )
    with app.db.write() as conn:
        row = conn.execute(
            "SELECT context_json FROM tasks WHERE project_id = 'elapsed-ui' AND task_id = 'CORE-4'"
        ).fetchone()
        ctx4 = json.loads(row["context_json"])
        ctx4.pop("claimed_at", None)
        conn.execute(
            "UPDATE tasks SET context_json = ?, updated_at = 14800.0 WHERE project_id = 'elapsed-ui' AND task_id = 'CORE-4'",
            (json.dumps(ctx4),),
        )

    # T-5: Non-active ready task (even if malformed context had stale `claimed_at`, must never show elapsed)
    app.tasks.add_task("elapsed-ui", TaskSpec("CORE-5", "Ready task", priority=50))
    assert _resolve_active_claimed_at({"task_id": "CORE-5", "state": "ready", "context": {"claimed_at": 100.0}}) == (
        None,
        False,
    )

    now_ts = 15400.0  # CORE-1: 5400s (1h 30m), CORE-2: 8100s (2h 15m), CORE-3: 3600s (1h), CORE-4: 600s (10m)
    tasks_list = [t.to_dict() for t in app.tasks.list_tasks("elapsed-ui")]
    proj_dict = app.projects.get("elapsed-ui").to_dict()
    progress = app.tasks.progress_summary("elapsed-ui")
    html = render_board_page(
        projects=[proj_dict],
        active_project=proj_dict,
        tasks=tasks_list,
        progress=progress,
        ready_next_ids={"CORE-5"},
        operations=[],
        health={"writer_epoch": 1, "storage": {}},
        now=now_ts,
    )
    _assert_strict_csp(html)
    assert f'data-rendered-at="{int(now_ts)}"' in html

    c1_html = _card_block(html, "CORE-1")
    assert 'data-claimed-at="10000"' in c1_html
    assert 'data-elapsed="1h 30m"' in c1_html
    assert 'data-elapsed-approx="0"' in c1_html
    assert 'class="row-elapsed"' in c1_html
    assert ">1h 30m<" in c1_html
    assert 'class="detail-elapsed"' in c1_html
    assert "已执行：" in c1_html

    c2_html = _card_block(html, "CORE-2")
    assert 'data-claimed-at="7300"' in c2_html
    assert 'data-elapsed="2h 15m"' in c2_html
    assert 'class="row-elapsed is-expired"' in c2_html
    assert 'class="detail-elapsed is-expired"' in c2_html

    # Legacy fallback 1: path_leases.acquired_at (11800 -> 1h), NOT updated_at (15000 -> 6m)
    c3_html = _card_block(html, "CORE-3")
    assert 'data-claimed-at="11800"' in c3_html
    assert 'data-elapsed="1h"' in c3_html
    assert 'data-elapsed-approx="1"' in c3_html

    # Legacy fallback 2: updated_at (14800 -> 10m)
    c4_html = _card_block(html, "CORE-4")
    assert 'data-claimed-at="14800"' in c4_html
    assert 'data-elapsed="10m"' in c4_html
    assert 'data-elapsed-approx="1"' in c4_html

    # Ready task has no elapsed badge or live timer
    c5_html = _card_block(html, "CORE-5")
    assert 'data-claimed-at=""' in c5_html
    assert 'data-elapsed=""' in c5_html
    assert 'class="row-elapsed' not in c5_html
    assert 'class="detail-elapsed' not in c5_html

    # Direct details renderer & HTTP detail endpoint also surface elapsed duration
    det_html = render_task_details_html(
        app.tasks.get("elapsed-ui", "CORE-1").to_dict(),
        active_pid="elapsed-ui",
        task_state_map={"CORE-1": "claimed"},
        now=now_ts,
    )
    assert 'data-live-elapsed="10000"' in det_html
    assert ">1h 30m<" in det_html
    resp = app.dispatch("GET", "/ui/api/projects/elapsed-ui/tasks/CORE-3/detail")
    assert resp.status == 200
    assert 'data-live-elapsed="11800"' in resp.body["html"]


def test_dag_and_kanban_elapsed_rendering_and_live_refresh_via_node() -> None:
    """Exercise DAG SVG pill, rework coexistence, tray card, mobile relation, Kanban badge, and live refresh."""
    node_bin = shutil.which("node")
    if node_bin is None:
        pytest.skip("node binary not available")
    assets_dir = Path(__file__).resolve().parents[1] / "src" / "dcp" / "server" / "ui" / "assets"
    harness = r"""
const assert = require("node:assert/strict");
const path = require("node:path");

class Element extends EventTarget {
  constructor(tagName) {
    super();
    this.tagName = tagName;
    this.dataset = {};
    this.children = [];
    this.attributes = {};
    const names = new Set();
    this.classList = {
      add: (name) => names.add(name),
      remove: (name) => names.delete(name),
      contains: (name) => names.has(name),
      toggle: (name, on) => on ? names.add(name) : names.delete(name),
    };
  }
  set className(value) {
    for (const name of String(value).split(/\s+/)) {
      if (name) this.classList.add(name);
    }
  }
  set textContent(value) { this.text = String(value); this.children = []; }
  get textContent() { return this.text || ""; }
  setAttribute(key, value) {
    this.attributes[key] = String(value);
    if (key === "class") this.className = value;
  }
  getAttribute(key) { return this.attributes[key] ?? null; }
  append(...elements) { for (const el of elements) this.appendChild(el); }
  appendChild(el) { this.children.push(el); el.parentElement = this; return el; }
  *descendants() {
    for (const el of this.children) { yield el; yield* el.descendants(); }
  }
  querySelector(selector) {
    return [...this.descendants()].find((el) => el.classList.contains(selector.slice(1))) || null;
  }
  querySelectorAll(selector) {
    if (selector === "[data-live-elapsed]") {
      return [...this.descendants()].filter((el) => el.dataset && el.dataset.liveElapsed);
    }
    return [];
  }
  closest() { return null; }
  getBoundingClientRect() { return { left: 0, right: 1000, width: 1000, height: 600 }; }
  scrollIntoView() {}
}

let mockNowSec = 15400; // Base snapshot time
const dagBoard = new Element("section");
const kanbanBoard = new Element("section");
const body = new Element("body");
body.dataset.renderedAt = String(mockNowSec);

function mkCard(taskId, title, state, depends, extra = {}) {
  const el = new Element("article");
  el.dataset = {
    taskId,
    idText: taskId,
    title,
    state,
    statusBucket: state === "claimed" || state === "verifying" ? "active" : state,
    bucketLabel: state,
    prio: "P1",
    prioCls: "prio-p1",
    prioNum: "20",
    scope: "other",
    depends: JSON.stringify(depends),
    ...extra,
  };
  return el;
}

const cards = [
  // Active linked task with rework + 1h 30m elapsed (claimedAt=10000)
  mkCard("A-1", "Active rework node", "claimed", [], {
    assignee: "Codex · worker-long-name-alpha",
    claimedAt: "10000",
    elapsed: "1h 30m",
    rework: "1",
  }),
  // Downstream pending node
  mkCard("A-2", "Pending downstream", "pending", ["A-1"]),
  // Isolated active task with expired lease (2h 15m elapsed, claimedAt=7300)
  mkCard("ISO-1", "Expired tray task", "claimed", [], {
    assignee: "Antigravity · worker-iso",
    leaseExpired: "1",
    claimedAt: "7300",
    elapsed: "2h 15m",
  }),
];

const ids = new Map([
  ["dag-board", dagBoard],
  ["kanban-board", kanbanBoard],
]);

global.document = Object.assign(new EventTarget(), {
  body,
  documentElement: new Element("html"),
  activeElement: body,
  visibilityState: "visible",
  getElementById: (id) => ids.get(id) || null,
  querySelectorAll: (sel) => {
    if (sel === ".task-card") return cards;
    if (sel === "[data-live-elapsed]") {
      return [...dagBoard.descendants(), ...kanbanBoard.descendants()].filter(
        (el) => el.dataset && el.dataset.liveElapsed
      );
    }
    return [];
  },
  querySelector: () => null,
  createElement: (tag) => new Element(tag),
  createElementNS: (_, tag) => new Element(tag),
  createDocumentFragment: () => new Element("#fragment"),
});

let intervalFn = null;
global.window = Object.assign(new EventTarget(), {
  location: new URL("https://example.invalid/?layout=dag"),
  innerWidth: 1200,
  setTimeout: () => 1,
  clearTimeout: () => {},
  setInterval: (fn) => { intervalFn = fn; return 1; },
});
global.requestAnimationFrame = (fn) => fn();

const assetsDir = process.argv[1];
require(path.join(assetsDir, "time.js"));
require(path.join(assetsDir, "dag.js"));

const dagApi = global.window.__DCP_DAG__;
const ctrl = dagApi.createController({
  container: dagBoard,
  cards,
  getNowSec: () => mockNowSec,
});
ctrl.render({ view: "tasks" });

const findInDag = (pred) => [...dagBoard.descendants()].find(pred);
const nodeA1 = findInDag((el) => el.attributes["data-dag-node-id"] === "A-1");
const nodeA2 = findInDag((el) => el.attributes["data-dag-node-id"] === "A-2");
assert(nodeA1, "A-1 SVG node must exist");
assert(nodeA2, "A-2 SVG node must exist");

// 1. Active SVG node displays elapsed pill aligned to right edge & orthogonal 返工 tag in Row 1
const pillBg = nodeA1.querySelector(".dag-elapsed-bg");
const pillTxt = nodeA1.querySelector(".dag-elapsed-text");
const reworkTxt = nodeA1.querySelector(".dag-rework-tag-text");
const statusBg = nodeA1.querySelector(".dag-st-bg");
assert(pillBg && pillTxt, "active node must render elapsed pill");
assert.equal(pillTxt.textContent, "1h 30m");
assert.equal(nodeA1.getAttribute("data-dag-elapsed"), "1h 30m");
assert(reworkTxt && reworkTxt.textContent === "返工", "rework tag must coexist with elapsed pill");
assert(Number(reworkTxt.getAttribute("x")) < Number(statusBg.getAttribute("x")), "rework tag must sit strictly left of primary status pill");
assert(Number(reworkTxt.getAttribute("y")) < Number(pillBg.getAttribute("y")), "rework tag in Row 1 must not collide with footer elapsed pill");
assert.equal(nodeA2.querySelector(".dag-elapsed-bg"), null, "pending node must not render elapsed pill");
assert.equal(ctrl.getTaskRelations("A-1").elapsed, "1h 30m");
assert.equal(ctrl.getTaskRelations("A-2").elapsed, "");

// 2. Isolated active tray card displays expired elapsed pill
const trayElapsed = findInDag((el) => el.classList.contains("dag-tray-elapsed"));
assert(trayElapsed, "isolated active tray card must render elapsed pill");
assert.equal(trayElapsed.textContent, "2h 15m");
assert(trayElapsed.classList.contains("is-expired"));
assert.equal(trayElapsed.dataset.liveElapsed, "7300");

// 3. In-place live refresh updates SVG elapsed pill, width, tooltip & aria-label without re-layout
const prevX = Number(pillBg.getAttribute("x"));
mockNowSec = 10000 + 2 * 3600 + 15 * 60; // +45m => 2h 15m
ctrl.refreshElapsed(mockNowSec);
assert.equal(pillTxt.textContent, "2h 15m");
assert.equal(nodeA1.getAttribute("data-dag-elapsed"), "2h 15m");
const titleEl = nodeA1.children.find((c) => c.tagName === "title");
assert(titleEl && titleEl.textContent.includes("2h 15m"), "tooltip must refresh to 2h 15m");
assert(nodeA1.getAttribute("aria-label").includes("2h 15m"), "aria-label must refresh to 2h 15m");
assert(Number(reworkTxt.getAttribute("y")) < Number(pillBg.getAttribute("y")));

// Also advance to >= 24h to verify compact `1d 2h` format and pill resize
mockNowSec = 10000 + 26 * 3600 + 40 * 60;
ctrl.refreshElapsed(mockNowSec);
assert.equal(pillTxt.textContent, "1d 2h");
assert(Number(pillBg.getAttribute("x")) > prevX - 30);

// 4. Verify app.js renders Kanban elapsed pill & wires live interval when active tasks exist
global.window.location = new URL("https://example.invalid/?layout=board");
require(path.join(assetsDir, "app.js"));
const kanbanElapsedEls = [...kanbanBoard.descendants()].filter((el) =>
  el.classList.contains("kanban-card-elapsed")
);
assert.equal(kanbanElapsedEls.length, 2, "both active cards must render kanban elapsed pills");
const expiredKanbanEl = kanbanElapsedEls.find((el) => el.classList.contains("is-expired"));
assert(expiredKanbanEl && expiredKanbanEl.dataset.liveElapsed === "7300");
assert.equal(expiredKanbanEl.textContent, "2h 15m");
assert.equal(typeof intervalFn, "function", "live refresh interval must be registered for active tasks");
intervalFn();
assert.equal(expiredKanbanEl.textContent, "2h 15m");

console.log("ALL_ELAPSED_NODE_CHECKS_PASSED");
"""
    proc = subprocess.run(
        [node_bin, "-e", harness, str(assets_dir)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Node elapsed UI tests failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "ALL_ELAPSED_NODE_CHECKS_PASSED" in proc.stdout




def test_dag_preland_badges_consolidated_label_and_board_live_sync_via_node() -> None:
    """Verify DAG pre-land badges, consolidated label, desktop camera persistence, and auto-sync via Node."""
    node_script = r"""
const assert = require("node:assert/strict");
const storage = new Map();
global.sessionStorage = {
  getItem: k => storage.has(k) ? storage.get(k) : null,
  setItem: (k, v) => storage.set(k, String(v)),
  removeItem: k => storage.delete(k),
};
global.localStorage = { getItem: () => null, setItem: () => {} };

class El extends EventTarget {
  constructor(tag, id) {
    super();
    this.tagName = String(tag || "div").toUpperCase();
    this.id = id || "";
    this.dataset = {};
    this.attributes = {};
    this.style = {};
    this.children = [];
    this.parentElement = null;
    this.open = false;
    this.hidden = false;
    this.value = "";
    this.checked = false;
    this.type = "";
    const classes = new Set();
    this.classList = {
      add: (...ns) => ns.forEach(n => classes.add(n)),
      remove: (...ns) => ns.forEach(n => classes.delete(n)),
      toggle: (n, on) => on === undefined ? (classes.has(n) ? classes.delete(n) : classes.add(n)) : (on ? classes.add(n) : classes.delete(n)),
      contains: n => classes.has(n),
    };
  }
  get childElementCount() { return this.children.length; }
  set textContent(t) { this._text = String(t ?? ""); this.children = []; }
  get textContent() { return (this._text || "") + this.children.map(c => c.textContent || "").join(""); }
  set className(s) { this.classList = new Proxy(this.classList, {}); for (const n of String(s || "").split(/\s+/)) if (n) this.classList.add(n); }
  append(...els) {
    for (const el of els) {
      if (el instanceof El) { el.parentElement = this; this.children.push(el); }
      else if (el !== null && el !== undefined) { this._text = (this._text || "") + String(el); }
    }
  }
  appendChild(el) { this.append(el); return el; }
  prepend(...els) { this.children.unshift(...els); }
  insertBefore(el) { this.append(el); return el; }
  remove() {}
  setAttribute(k, v) { this.attributes[k] = String(v); if (k === "class") for (const n of String(v).split(/\s+/)) if (n) this.classList.add(n); }
  getAttribute(k) { return this.attributes[k] ?? null; }
  removeAttribute(k) { delete this.attributes[k]; }
  closest(sel) {
    let cur = this;
    while (cur) {
      if (sel === "#mobile-dag" && cur.id === "mobile-dag") return cur;
      cur = cur.parentElement;
    }
    return null;
  }
  getBoundingClientRect() { return { left: 0, right: 1200, top: 0, bottom: 700, width: 1200, height: 700 }; }
  *descendants() {
    for (const c of this.children) {
      if (c instanceof El) { yield c; yield* c.descendants(); }
    }
  }
  querySelectorAll(sel) {
    if (sel.startsWith(".")) return [...this.descendants()].filter(e => e.classList.contains(sel.slice(1)));
    return [];
  }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
}

const staleBanner = new El("div", "board-stale-banner");
staleBanner.classList.add("hidden");
const staleDismissBtn = new El("button", "btn-board-stale-dismiss");
const refreshBtn = new El("button", "btn-refresh");
const staleRefreshBtn = new El("button", "btn-board-stale-refresh");
staleRefreshBtn.classList.add("js-trigger-refresh");
const modalDlg = new El("dialog", "dlg-edit-task");
const mobileDagDlg = new El("dialog", "mobile-dag");
const dagBoard = new El("section", "dag-board");

const byId = new Map([
  ["board-stale-banner", staleBanner],
  ["btn-board-stale-dismiss", staleDismissBtn],
  ["btn-refresh", refreshBtn],
  ["btn-board-stale-refresh", staleRefreshBtn],
  ["dlg-edit-task", modalDlg],
  ["mobile-dag", mobileDagDlg],
  ["dag-board", dagBoard],
]);

let reloadCount = 0;
global.window = global;
global.setInterval = () => 0;
global.clearInterval = () => {};
global.addEventListener = () => {};
global.removeEventListener = () => {};
global.innerWidth = 1280;
global.location = { href: "http://board.test/ui/projects/demo", pathname: "/ui/projects/demo", search: "", reload: () => { reloadCount += 1; } };
global.history = { state: null, replaceState: () => {}, pushState: () => {} };
global.requestAnimationFrame = fn => fn();
global.MutationObserver = class { observe() {} };
global.CSS = { escape: s => s };
global.document = {
  documentElement: new El("html"),
  body: Object.assign(new El("body"), { dataset: { activeProject: "demo", view: "tasks", boardRevision: "rev-000000000001" } }),
  visibilityState: "visible",
  activeElement: null,
  getElementById: id => byId.get(id) || null,
  createElement: tag => new El(tag),
  createElementNS: (_ns, tag) => new El(tag),
  addEventListener: () => {},
  querySelectorAll: sel => {
    if (sel === "dialog[open]") return [modalDlg, mobileDagDlg].filter(d => d.open);
    if (sel === "dialog") return [modalDlg, mobileDagDlg];
    if (sel === ".js-trigger-refresh") return [staleRefreshBtn];
    return [];
  },
  querySelector: sel => global.document.querySelectorAll(sel)[0] || null,
};

let serverRevision = "rev-000000000001";
global.fetch = async (url) => {
  assert.match(String(url), /\/ui\/api\/projects\/demo\/board-version$/);
  return {
    ok: true,
    headers: { get: () => "application/json; charset=utf-8" },
    json: async () => ({ project_id: "demo", revision: serverRevision }),
  };
};
""" + "\n" + UI_JS + r"""
(async () => {
  // 1. Verify DAG pre-land pill on connected node, tray card, and consolidated label
  const cards = [
    { taskId: "A", idText: "A", title: "上游任务", state: "ready", statusBucket: "ready", prio: "P1", prioCls: "prio-p1", prioNum: "10", depends: "[]", prelandStatus: "claimed", prelandLabel: "合入前复审中" },
    { taskId: "B", idText: "B", title: "下游任务", state: "pending", statusBucket: "pending", prio: "P1", prioCls: "prio-p1", prioNum: "20", depends: '["A"]' },
    { taskId: "C", idText: "C", title: "孤立预审打回", state: "ready", statusBucket: "ready", prio: "P1", prioCls: "prio-p1", prioNum: "20", depends: "[]", prelandStatus: "reject", prelandLabel: "合入前打回" },
    { taskId: "D", idText: "D", title: "归拢子任务", state: "blocked", statusBucket: "parked", bucketLabel: "已归拢", blockedReason: "已归拢至 U-1", prio: "P2", prioCls: "prio-p2", prioNum: "60", depends: "[]" },
  ].map(dataset => ({ dataset }));

  dagBoard.classList.remove("hidden");
  const ctrl1 = window.__DCP_DAG__.createController({ container: dagBoard, cards });
  ctrl1.render({ view: "tasks" });
  const text1 = dagBoard.textContent;
  assert.ok(text1.includes("合入前复审中"), "Connected DAG node should show active pre-land pill");
  assert.ok(text1.includes("合入前打回"), "Isolated tray card should show pre-land verdict");
  assert.ok(text1.includes("已归拢"), "Consolidated task should display 已归拢 badge");
  assert.ok(!text1.includes("远期搁置：已归拢"), "Consolidated task should not prepend 远期搁置");

  // 2. Desktop camera persistence across reload
  ctrl1.setScopeMode("all");
  ctrl1.saveCameraState();
  const savedKey = "dcp_dag_camera:demo:d:tasks";
  assert.ok(storage.has(savedKey), "Desktop DAG should save camera state to sessionStorage");
  const restoredBoard = new El("section", "dag-board-2");
  const ctrl2 = window.__DCP_DAG__.createController({ container: restoredBoard, cards });
  ctrl2.render({ view: "tasks" });
  assert.equal(ctrl2.getScopeSummary().total, 4, "Restored desktop DAG should keep scopeMode=all");

  // 3. Board live sync: same revision -> no reload, banner hidden
  await window.__DCP_BOARD_SYNC__.checkBoardVersion({ force: true });
  assert.equal(reloadCount, 0);
  assert.equal(staleBanner.classList.contains("hidden"), true);

  // 4. Stale revision MUST NEVER force-reload in background (even when no modal is open);
  //    it only shows the calm floating pill and highlights refresh actions.
  serverRevision = "rev-000000000002";
  modalDlg.open = false;
  mobileDagDlg.open = false;
  await window.__DCP_BOARD_SYNC__.checkBoardVersion({ force: true });
  assert.equal(reloadCount, 0, "Stale board revision must never trigger unsolicited full-page reload");
  assert.equal(staleBanner.classList.contains("hidden"), false, "Stale banner should appear when revision advances");
  assert.equal(staleRefreshBtn.classList.contains("has-update"), true, "Refresh button should highlight pending update");

  // 5. Dismissing the pill suppresses the same revision until a newer revision arrives
  staleDismissBtn.dispatchEvent(new Event("click"));
  assert.equal(staleBanner.classList.contains("hidden"), true, "Dismissing pill should hide banner");
  assert.equal(staleRefreshBtn.classList.contains("has-update"), false, "Dismissing pill should clear highlight");
  await window.__DCP_BOARD_SYNC__.checkBoardVersion({ force: true });
  assert.equal(staleBanner.classList.contains("hidden"), true, "Same dismissed revision must stay hidden");
  assert.equal(reloadCount, 0);

  // 6. Newer semantic revision re-shows the pill (still zero unsolicited reloads)
  serverRevision = "rev-000000000003";
  await window.__DCP_BOARD_SYNC__.checkBoardVersion({ force: true });
  assert.equal(staleBanner.classList.contains("hidden"), false, "Newer revision should re-show stale banner");
  assert.equal(reloadCount, 0, "Newer revision still must not force-reload behind the user's back");

  // 7. Explicit click on "立即同步" reloads cleanly on user demand
  staleRefreshBtn.dispatchEvent(new Event("click"));
  assert.equal(reloadCount, 1, "Explicit user click on sync button should reload once");
})().catch(e => { console.error(e); process.exitCode = 1; });
"""
    subprocess.run(["node", "-"], input=node_script, text=True, check=True)


def test_dag_layout_parked_leaves_do_not_skew_active_spine_and_prereqs() -> None:
    """Parked leaf fan-out must stay grouped on the outer flank and never drag active hubs away from core children."""
    node_bin = shutil.which("node")
    if node_bin is None:
        pytest.skip("node binary not available")

    dag_js_path = Path(__file__).resolve().parents[1] / "src" / "dcp" / "server" / "ui" / "assets" / "dag.js"
    script = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("node:assert/strict");

const src = fs.readFileSync(require("path").join(require("path").dirname(process.argv[1]), "time.js"), "utf8") + fs.readFileSync(process.argv[1], "utf8");
const sandbox = { window: {}, console };
sandbox.globalThis = sandbox.window;
vm.runInNewContext(src, sandbox);
const dag = sandbox.window.__DCP_DAG__;

function mk(id, state, dependsOn = [], extra = {}) {
  const bucket = extra.bucket || (state === "claimed" || state === "verifying" ? "active" : state);
  return {
    id, idText: id, title: id, state, bucket, bucketLabel: bucket,
    prio: "P1", prioCls: "prio-p1", prioNum: extra.prioNum ?? 30, scope: extra.scope || "other",
    owner: "", harness: "", assignee: "", leaseExpired: false, readyNext: false,
    blockedReason: "", escReason: "", escKind: "", rework: false, env: "", age: "",
    dependsOn,
  };
}

// Reproduces the exact general graph pattern: active spine -> hub -> 3 active/pending children + 5 parked leaves,
// plus a newly added ready prerequisite feeding the milestone child.
const nodes = [
  mk("SPINE-1", "ready", [], { scope: "goal" }),
  mk("SPINE-2", "claimed", ["SPINE-1"], { scope: "goal" }),
  mk("HUB", "pending", ["SPINE-2"], { scope: "goal" }),
  mk("NEW-PREREQ", "ready", [], { scope: "goal" }),
  mk("MILESTONE", "pending", ["HUB", "NEW-PREREQ"], { scope: "goal" }),
  mk("ACTIVE-CHILD-1", "pending", ["HUB"]),
  mk("ACTIVE-CHILD-2", "pending", ["HUB"]),
  mk("A-PARKED-LEAF", "blocked", ["HUB"], { bucket: "parked", prioNum: 60 }),
  mk("B-PARKED-LEAF", "blocked", ["HUB"], { bucket: "parked", prioNum: 60 }),
  mk("C-PARKED-LEAF", "blocked", ["HUB"], { bucket: "parked", prioNum: 60 }),
  mk("D-PARKED-LEAF", "blocked", ["HUB"], { bucket: "parked", prioNum: 60 }),
  mk("E-PARKED-LEAF", "blocked", ["HUB"], { bucket: "parked", prioNum: 60 }),
  mk("DOWNSTREAM", "pending", ["MILESTONE"]),
];

const model = dag._computeGraphModel(nodes, { scopeMode: "open", viewFilter: "tasks" });
assert.equal(model.components.length, 1);
const comp = model.components[0];
const lay = dag._layoutComponent(comp, "TB");

const pos = (id) => lay.nodePositions.get(id);
// 1. Zero pairwise overlap
const allRects = [...lay.nodePositions.entries()].map(([id, r]) => ({ id, ...r }));
for (let i = 0; i < allRects.length; i++) {
  for (let j = i + 1; j < allRects.length; j++) {
    const a = allRects[i], b = allRects[j];
    const ox = a.x < b.x + b.w && a.x + a.w > b.x;
    const oy = a.y < b.y + b.h && a.y + a.h > b.y;
    assert(!(ox && oy), `overlap between ${a.id} and ${b.id}`);
  }
}

// 2. Non-parked children stay contiguous ahead of parked leaves (A-PARKED-LEAF must NOT wedge before ACTIVE-CHILD-*)
const nonParkedMaxX = Math.max(pos("MILESTONE").x, pos("ACTIVE-CHILD-1").x, pos("ACTIVE-CHILD-2").x);
const parkedMinX = Math.min(
  pos("A-PARKED-LEAF").x, pos("B-PARKED-LEAF").x, pos("C-PARKED-LEAF").x,
  pos("D-PARKED-LEAF").x, pos("E-PARKED-LEAF").x
);
assert(
  nonParkedMaxX < parkedMinX,
  `Expected non-parked siblings (max x=${nonParkedMaxX}) before parked leaves (min x=${parkedMinX})`
);

// 3. Hub and active spine stay close to NEW-PREREQ / MILESTONE instead of being dragged over parked leaves
assert(
  Math.abs(pos("HUB").x - pos("NEW-PREREQ").x) < 700,
  `HUB (${pos("HUB").x}) should stay close to NEW-PREREQ (${pos("NEW-PREREQ").x})`
);
assert(
  Math.abs(pos("SPINE-2").x - pos("NEW-PREREQ").x) < 700,
  `Active SPINE-2 (${pos("SPINE-2").x}) should stay close to NEW-PREREQ (${pos("NEW-PREREQ").x})`
);
"""
    subprocess.run([node_bin, "-e", script, str(dag_js_path)], check=True)


def test_dag_search_navigation_auto_reveal_and_minimap_via_node() -> None:
    """Exercise full DAG search navigation, auto-reveal, cross-scope jump, and minimap match beacons."""
    assert ".dag-search-nav" in UI_CSS
    assert ".dag-node.is-search-target" in UI_CSS
    assert ".dag-mm-match-ring" in UI_CSS
    assert ".dag-mm-search-target-ring" in UI_CSS

    node_bin = shutil.which("node")
    if node_bin is None:
        pytest.skip("node binary not available")

    repo_root = Path(__file__).resolve().parents[1]
    assets_dir = repo_root / "src" / "dcp" / "server" / "ui" / "assets"
    script_path = repo_root / "tests" / "dag_search_ui.cjs"
    subprocess.run([node_bin, str(script_path), str(assets_dir)], check=True, timeout=30)


def test_ui_live_state_api_parity_and_revision_sensitivity(tmp_path: Path) -> None:
    """Verify GET /ui/api/projects/{pid}/live-state parity with SSR cards, auth, and revision contract."""
    app = _make_app(tmp_path, "live-demo")
    t0 = 1_800_000_000.0

    app.tasks.add_task("live-demo", TaskSpec("L-DONE", "Completed prerequisite", priority=10), now=t0)
    app.tasks.complete_task("live-demo", "L-DONE", now=t0 + 1)

    app.tasks.add_task(
        "live-demo",
        TaskSpec("L-REWORK", "Ready rework task", priority=20, depends_on=("L-DONE",)),
        now=t0 + 2,
    )
    app.tasks.update_task_context(
        "live-demo",
        "L-REWORK",
        {
            "rework_priority": True,
            "last_acceptance_review": {"verdict": "reject", "findings": [{"severity": "major", "summary": "需要修改实现方案"}]},
        },
        now=t0 + 2.5,
    )
    app.tasks.escalate_task("live-demo", "L-REWORK", reason="需要修改实现方案", now=t0 + 3)
    r_dec1 = app.dispatch(
        "POST",
        "/ui/api/projects/live-demo/tasks/L-REWORK/decision",
        raw_body=json.dumps({"action": "apply_guidance_and_requeue", "custom_note": "按最小范围返工修复"}).encode("utf-8"),
        headers={"content-type": "application/json"},
    )
    assert r_dec1.status == 200

    app.tasks.add_task(
        "live-demo",
        TaskSpec("L-ACTIVE", "Active rework task", priority=22, depends_on=("L-DONE",)),
        now=t0 + 5,
    )
    with app.db.write() as conn:
        row = conn.execute(
            "SELECT context_json FROM tasks WHERE project_id = 'live-demo' AND task_id = 'L-ACTIVE'"
        ).fetchone()
        ctx = json.loads(row["context_json"] or "{}")
        ctx["rework_priority"] = True
        conn.execute(
            "UPDATE tasks SET context_json = ? WHERE project_id = 'live-demo' AND task_id = 'L-ACTIVE'",
            (json.dumps(ctx),),
        )
    claim = app.tasks.claim_task(
        "live-demo",
        "L-ACTIVE",
        owner_thread="worker-live-1",
        harness="codex",
        lease_seconds=1800.0,
        now=t0 + 6,
    )

    app.tasks.add_task(
        "live-demo",
        TaskSpec("L-ESC", "Escalated task", priority=15, depends_on=("L-DONE",)),
        now=t0 + 7,
    )
    app.tasks.update_task_context(
        "live-demo",
        "L-ESC",
        {
            "last_acceptance_review": {"verdict": "reject", "findings": [{"severity": "major", "summary": "待人工拍板返工"}]},
        },
        now=t0 + 7.5,
    )
    app.tasks.escalate_task(
        "live-demo",
        "L-ESC",
        reason="等待人工拍板",
        escalation_meta={"source_kind": "acceptance"},
        now=t0 + 8,
    )

    app.tasks.add_task(
        "live-demo",
        TaskSpec("L-PARK", "Parked task", priority=70),
        now=t0 + 9,
    )
    app.tasks.block_task("live-demo", "L-PARK", reason="延后到下阶段", block_kind="parked", now=t0 + 10)

    app.tasks.add_task(
        "live-demo",
        TaskSpec("L-PRE", "Pre-land review task", priority=25, depends_on=("L-DONE",)),
        now=t0 + 11,
    )
    with app.db.write() as conn:
        conn.execute(
            "INSERT INTO pre_land_records("
            "project_id, namespace, key, fingerprint, status, task_id, commit_sha, "
            "gated, visible_review, would_block, version, value_inline, created_at, updated_at"
            ") VALUES ('live-demo', 'pre_land_review_queue', 'L-PRE:abc1234', 'fp-1', 'claimed', 'L-PRE', 'abc1234', 1, 0, 0, 1, ?, ?, ?)",
            (
                json.dumps({"task_id": "L-PRE", "status": "claimed", "commit_sha": "abc1234", "reviewer_agent": "codex"}),
                t0 + 12,
                t0 + 12,
            ),
        )

    # 1. Parity between SSR board HTML, /board-version, and /live-state
    r_ssr = app.dispatch("GET", "/ui/projects/live-demo")
    html_doc = _html(r_ssr)
    _assert_strict_csp(html_doc)

    r_ver = app.dispatch("GET", "/ui/api/projects/live-demo/board-version")
    assert r_ver.status == 200
    assert r_ver.headers.get("Cache-Control") == "no-store"
    rev1 = r_ver.body["revision"]
    assert f'data-board-revision="{rev1}"' in html_doc

    r_live = app.dispatch("GET", "/ui/api/projects/live-demo/live-state")
    assert r_live.status == 200
    assert r_live.headers.get("Cache-Control") == "no-store"
    live1 = r_live.body
    assert live1["project_id"] == "live-demo"
    assert live1["revision"] == rev1
    assert isinstance(live1["server_time"], (int, float))
    assert live1["counts"]["escalated"] == 1
    assert live1["counts"]["rework"] == 2  # L-REWORK + L-ACTIVE
    assert live1["counts"]["active"] == 1

    live_by_id = {t["taskId"]: t for t in live1["tasks"]}
    assert set(live_by_id.keys()) == {"L-DONE", "L-REWORK", "L-ACTIVE", "L-ESC", "L-PARK", "L-PRE"}
    assert live_by_id["L-REWORK"]["statusBucket"] == "ready"
    assert live_by_id["L-REWORK"]["isRework"] == "1"
    assert live_by_id["L-REWORK"]["rework"] == "1"
    assert live_by_id["L-ACTIVE"]["statusBucket"] == "active"
    assert live_by_id["L-ACTIVE"]["isRework"] == "1"
    assert live_by_id["L-PRE"]["prelandStatus"] == "claimed"
    assert live_by_id["L-PRE"]["prelandLabel"] == "合入前复审中"
    assert "合入前预审进行中" in live_by_id["L-PRE"]["prelandTip"]
    assert "abc1234" in live_by_id["L-PRE"]["prelandTip"]

    # Check exact attribute parity against SSR <article class="task-card">
    import html as html_mod

    for tid, ds in live_by_id.items():
        m = re.search(rf'<article class="task-card[^"]*"[^>]*data-task-id="{re.escape(tid)}"[^>]*>', html_doc)
        assert m, f"Missing SSR article tag for {tid}"
        tag = m.group(0)
        for attr_name, js_key in (
            ("data-state", "state"),
            ("data-status-bucket", "statusBucket"),
            ("data-bucket-label", "bucketLabel"),
            ("data-rework", "rework"),
            ("data-is-rework", "isRework"),
            ("data-is-terminal", "isTerminal"),
            ("data-preland-status", "prelandStatus"),
            ("data-preland-label", "prelandLabel"),
            ("data-preland-tip", "prelandTip"),
            ("data-depends", "depends"),
        ):
            am = re.search(rf'{attr_name}="([^"]*)"', tag)
            assert am is not None, f"Missing {attr_name} on SSR card {tid}"
            assert html_mod.unescape(am.group(1)) == ds[js_key], f"Mismatch for {tid}.{attr_name}"

    # Task detail JSON exposes is_rework flag and pre-land status metadata
    r_det = app.dispatch("GET", "/ui/api/projects/live-demo/tasks/L-REWORK/detail")
    assert r_det.status == 200
    assert r_det.body["is_rework"] is True
    assert r_det.body["preland_status"] == ""
    assert r_det.body["preland_label"] == ""
    assert r_det.body["preland_tip"] == ""
    r_det_pre = app.dispatch("GET", "/ui/api/projects/live-demo/tasks/L-PRE/detail")
    assert r_det_pre.status == 200
    assert r_det_pre.body["preland_status"] == "claimed"
    assert r_det_pre.body["preland_label"] == "合入前复审中"
    assert "合入前预审进行中" in r_det_pre.body["preland_tip"]

    # 2. Heartbeat-only lease renewal MUST NOT bump board revision
    app.tasks.heartbeat_task(
        "live-demo",
        "L-ACTIVE",
        claim_token=claim.claim_token,
        lease_seconds=1800.0,
        now=t0 + 60,
    )
    rev_after_hb = app.dispatch("GET", "/ui/api/projects/live-demo/board-version").body["revision"]
    assert rev_after_hb == rev1, "Heartbeat-only update must not churn board revision"

    # 3. pre_land_records verdict update MUST bump revision & reflect in /live-state
    with app.db.write() as conn:
        conn.execute(
            "UPDATE pre_land_records SET status = 'completed', value_inline = ?, updated_at = ? "
            "WHERE project_id = 'live-demo' AND namespace = 'pre_land_review_queue' AND task_id = 'L-PRE'",
            (json.dumps({"task_id": "L-PRE", "status": "completed", "commit_sha": "abc1234"}), t0 + 120),
        )
        conn.execute(
            "INSERT INTO pre_land_records("
            "project_id, namespace, key, fingerprint, status, task_id, commit_sha, "
            "gated, visible_review, would_block, version, value_inline, created_at, updated_at"
            ") VALUES ('live-demo', 'pre_land_review', 'L-PRE:abc1234', 'fp-1', 'reject', 'L-PRE', 'abc1234', 1, 1, 1, 1, ?, ?, ?)",
            (
                json.dumps({"task_id": "L-PRE", "verdict": "reject", "commit_sha": "abc1234", "summary": "needs fix"}),
                t0 + 120,
                t0 + 120,
            ),
        )
    rev_after_pre = app.dispatch("GET", "/ui/api/projects/live-demo/board-version").body["revision"]
    assert rev_after_pre != rev1, "Pre-land verdict update must advance board revision"
    live_pre = {t["taskId"]: t for t in app.dispatch("GET", "/ui/api/projects/live-demo/live-state").body["tasks"]}
    assert live_pre["L-PRE"]["prelandStatus"] == "reject"
    assert live_pre["L-PRE"]["prelandLabel"] == "合入前打回"
    assert "最近一次合入前预审未通过" in live_pre["L-PRE"]["prelandTip"]
    r_det_pre2 = app.dispatch("GET", "/ui/api/projects/live-demo/tasks/L-PRE/detail")
    assert r_det_pre2.status == 200
    assert r_det_pre2.body["preland_status"] == "reject"
    assert r_det_pre2.body["preland_label"] == "合入前打回"
    assert "最近一次合入前预审未通过" in r_det_pre2.body["preland_tip"]

    # 4. Resolving escalation to rework MUST bump revision & reflect immediately in /live-state
    r_dec2 = app.dispatch(
        "POST",
        "/ui/api/projects/live-demo/tasks/L-ESC/decision",
        raw_body=json.dumps({"action": "apply_guidance_and_requeue", "custom_note": "立即放回返工"}).encode("utf-8"),
        headers={"content-type": "application/json"},
    )
    assert r_dec2.status == 200
    r_live2 = app.dispatch("GET", "/ui/api/projects/live-demo/live-state")
    assert r_live2.status == 200
    assert r_live2.body["revision"] != rev_after_pre
    live2_by_id = {t["taskId"]: t for t in r_live2.body["tasks"]}
    assert live2_by_id["L-ESC"]["state"] == "ready"
    assert live2_by_id["L-ESC"]["statusBucket"] == "ready"
    assert live2_by_id["L-ESC"]["isRework"] == "1"
    assert r_live2.body["counts"]["escalated"] == 0
    assert r_live2.body["counts"]["rework"] == 3

    # 5. Operator token auth enforcement on /live-state
    from dcp.core import Authenticator

    auth = Authenticator.from_dict(
        {
            "principals": [
                {
                    "name": "live-reader",
                    "token_env": "LIVE_READ_TOKEN",
                    "projects": ["live-demo"],
                    "scopes": ["tasks:read"],
                }
            ]
        },
        environ={"LIVE_READ_TOKEN": "secret-live-token-123456"},
    )
    authed_app = ControlPlaneApp(app.db, auth=auth)
    r_unauth = authed_app.dispatch("GET", "/ui/api/projects/live-demo/live-state")
    assert r_unauth.status == 401
    r_ok = authed_app.dispatch(
        "GET",
        "/ui/api/projects/live-demo/live-state",
        headers={"authorization": "Bearer secret-live-token-123456"},
    )
    assert r_ok.status == 200
    assert r_ok.body["revision"] == r_live2.body["revision"]


def test_dag_live_in_place_sync_rework_states_jumpers_and_recent_focus_via_node() -> None:
    """Verify DAG visual state coverage, toolbar jumpers, zero-reload in-place live sync, and post-decision focus."""
    for css_token in (
        ".dag-rework-tag-bg",
        ".dag-rework-tag-text",
        ".dag-tray-rework-tag",
        ".dag-legend-tag-rework",
        ".dag-node-rework-halo",
        ".dag-node-esc-halo",
        ".dag-preland-ribbon-bg",
        ".dag-preland-ribbon-text",
        ".dag-sync-pill",
        ".dag-mm-alert-ring",
        ".dag-mm-ring-st-rework",
        ".dag-mm-ring-st-escalated",
        ".dag-tray-rework-pill",
        ".dag-tray-esc-pill",
        ".resolved-dag-link",
    ):
        assert css_token in UI_CSS, f"Missing CSS rule/token: {css_token}"

    node_bin = shutil.which("node")
    if node_bin is None:
        pytest.skip("node binary not available")

    node_script = r"""
const assert = require("node:assert/strict");
const storage = new Map();
global.sessionStorage = {
  getItem: k => storage.has(k) ? storage.get(k) : null,
  setItem: (k, v) => storage.set(k, String(v)),
  removeItem: k => storage.delete(k),
};
const localStore = new Map([["dcp_ui_layout", "dag"]]);
global.localStorage = {
  getItem: k => localStore.has(k) ? localStore.get(k) : null,
  setItem: (k, v) => localStore.set(k, String(v)),
};

class El extends EventTarget {
  constructor(tag, id) {
    super();
    this.tagName = String(tag || "div").toUpperCase();
    this.id = id || "";
    this.dataset = {};
    this.attributes = {};
    this.style = {};
    this.children = [];
    this.parentElement = null;
    this.open = false;
    this.hidden = false;
    this.disabled = false;
    this.value = "";
    this.checked = false;
    this.type = "";
    this.tabIndex = 0;
    this._text = "";
    this._html = "";
    const classes = new Set();
    this.classList = {
      add: (...ns) => ns.forEach(n => n && classes.add(n)),
      remove: (...ns) => ns.forEach(n => classes.delete(n)),
      toggle: (n, on) => on === undefined ? (classes.has(n) ? classes.delete(n) : classes.add(n)) : (on ? classes.add(n) : classes.delete(n)),
      contains: n => classes.has(n),
    };
    this._classes = classes;
  }
  set className(s) { this._classes.clear(); String(s || "").split(/\s+/).filter(Boolean).forEach(c => this._classes.add(c)); }
  get className() { return [...this._classes].join(" "); }
  set textContent(v) { this._text = String(v ?? ""); this.children = []; }
  get textContent() { return this._text + this.children.map(c => typeof c === "string" ? c : c.textContent).join(""); }
  set innerHTML(v) { this._html = String(v ?? ""); this.children = []; this._text = ""; }
  get innerHTML() { return this._html; }
  get childElementCount() { return this.children.filter(c => c instanceof El).length; }
  append(...ns) {
    for (const n of ns) {
      if (n instanceof El) { n.parentElement = this; this.children.push(n); }
      else if (n !== undefined && n !== null) this._text += String(n);
    }
  }
  appendChild(n) { this.append(n); return n; }
  prepend(...ns) { this.children.unshift(...ns); }
  replaceChildren(...ns) { this.children = []; this._text = ""; this.append(...ns); }
  setAttribute(k, v) {
    this.attributes[k] = String(v);
    if (k === "class") this.className = v;
    if (k.startsWith("data-")) {
      const camel = k.slice(5).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase());
      this.dataset[camel] = String(v);
    }
  }
  getAttribute(k) { return this.attributes[k] ?? null; }
  removeAttribute(k) { delete this.attributes[k]; }
  focus() { global.document.activeElement = this; }
  scrollIntoView() {}
  getBoundingClientRect() { return { left: 0, top: 0, right: 1000, bottom: 640, width: 1000, height: 640 }; }
  closest(sel) {
    let cur = this;
    while (cur) {
      if (cur._matches && cur._matches(sel)) return cur;
      cur = cur.parentElement;
    }
    return null;
  }
  _matches(sel) {
    for (const part of String(sel).split(",").map(s => s.trim())) {
      if (!part) continue;
      if (part.startsWith("#") && this.id === part.slice(1)) return true;
      if (part.startsWith(".") && this.classList.contains(part.slice(1))) return true;
      if (part.toUpperCase() === this.tagName) return true;
    }
    return false;
  }
  *descendants() {
    for (const c of this.children) {
      if (c instanceof El) { yield c; yield* c.descendants(); }
    }
  }
  querySelectorAll(sel) {
    const attrM = /^(\.[\w-]+)?\[data-([a-z-]+)="([^"]*)"\]$/.exec(sel);
    if (attrM) {
      const cls = attrM[1] ? attrM[1].slice(1) : null;
      const aName = "data-" + attrM[2];
      const camel = attrM[2].replace(/-([a-z])/g, (_, ch) => ch.toUpperCase());
      const val = attrM[3];
      return [...this.descendants()].filter(el =>
        (!cls || el.classList.contains(cls)) &&
        (el.attributes[aName] === val || el.dataset[camel] === val)
      );
    }
    return [...this.descendants()].filter(el => el._matches(sel));
  }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
}

function makeCard(ds) {
  const art = new El("article");
  art.className = "task-card";
  Object.assign(art.dataset, ds);
  const det = new El("details");
  det.className = "task-details";
  det.dataset.lazyDetail = "1";
  det.dataset.project = "demo";
  det.dataset.task = ds.taskId;
  const body = new El("div");
  body.className = "details-body";
  det.append(body);
  art.append(det);
  return art;
}

const initialCards = [
  makeCard({ taskId: "T-RW", idText: "T-RW", title: "已返工待开发", state: "ready", statusBucket: "ready", bucketLabel: "待开发", bucketCls: "st-ready", rework: "1", isRework: "1", isTerminal: "0", prio: "P1", prioCls: "prio-p1", prioNum: "10", depends: "[]" }),
  makeCard({ taskId: "T-ESC", idText: "T-ESC", title: "待决策阻塞节点", state: "escalated", statusBucket: "escalated", bucketLabel: "需决策", bucketCls: "st-escalated", rework: "0", isRework: "0", isTerminal: "0", prio: "P1", prioCls: "prio-p1", prioNum: "12", depends: '["T-RW"]' }),
  makeCard({ taskId: "T-ACT-RW", idText: "T-ACT-RW", title: "正在返工执行", state: "claimed", statusBucket: "active", bucketLabel: "执行中", bucketCls: "st-active", rework: "1", isRework: "1", isTerminal: "0", assignee: "Codex · w1", prio: "P1", prioCls: "prio-p1", prioNum: "14", depends: '["T-RW"]', prelandStatus: "claimed", prelandLabel: "合入前复审中", prelandTip: "合入前预审进行中（a5ee9acb · macbook）" }),
  makeCard({ taskId: "T-VER", idText: "T-VER", title: "验证中节点", state: "verifying", statusBucket: "active", bucketLabel: "验证中", bucketCls: "st-active", rework: "0", isRework: "0", isTerminal: "0", assignee: "Codex · w2", prio: "P1", prioCls: "prio-p1", prioNum: "16", depends: '["T-ACT-RW"]' }),
  makeCard({ taskId: "T-ISO-RW", idText: "T-ISO-RW", title: "孤立返工任务", state: "ready", statusBucket: "ready", bucketLabel: "待开发", bucketCls: "st-ready", rework: "1", isRework: "1", isTerminal: "0", prio: "P1", prioCls: "prio-p1", prioNum: "18", depends: "[]" }),
];

const staleBanner = new El("div", "board-stale-banner");
staleBanner.classList.add("hidden");
const dagBoard = new El("section", "dag-board");
const listBoard = new El("div", "list-board");
const kanbanBoard = new El("div", "kanban-board");
const inspectorPane = new El("aside", "inspector-pane");
const inspectorBadges = new El("div", "inspector-badges");
const inspectorTitle = new El("h3", "inspector-title");
const inspectorBody = new El("div", "inspector-body");
const toastEl = new El("div", "status-toast");
const headerCount = new El("span", "header-count");
const sbInboxCount = new El("span", "sidebar-inbox-count");
const modalDlg = new El("dialog", "dlg-edit-task");
const mobileDagDlg = new El("dialog", "mobile-dag");
const layoutListBtn = new El("button");
layoutListBtn.className = "layout-btn";
layoutListBtn.dataset.layoutMode = "list";
const layoutDagBtn = new El("button");
layoutDagBtn.className = "layout-btn";
layoutDagBtn.dataset.layoutMode = "dag";

const byId = new Map([
  ["board-stale-banner", staleBanner],
  ["dag-board", dagBoard],
  ["list-board", listBoard],
  ["kanban-board", kanbanBoard],
  ["inspector-pane", inspectorPane],
  ["inspector-badges", inspectorBadges],
  ["inspector-title", inspectorTitle],
  ["inspector-body", inspectorBody],
  ["status-toast", toastEl],
  ["header-count", headerCount],
  ["sidebar-inbox-count", sbInboxCount],
  ["dlg-edit-task", modalDlg],
  ["mobile-dag", mobileDagDlg],
]);

// Pre-seed recent focus as if user just clicked "apply_guidance_and_requeue" on T-RW
storage.set("dcp_ui_recent_focus:demo", JSON.stringify({ tid: "T-RW", at: Date.now(), reason: "rework_decision" }));

let reloadCount = 0;
let liveStateCalls = 0;
let currentRev = "rev-1";
let nextLivePayload = null;

global.window = global;
global.setInterval = () => 0;
global.clearInterval = () => {};
global.setTimeout = () => 1;
global.clearTimeout = () => {};
global.addEventListener = () => {};
global.removeEventListener = () => {};
global.innerWidth = 1280;
global.location = {
  href: "http://board.test/ui/projects/demo?view=tasks&layout=dag",
  pathname: "/ui/projects/demo",
  search: "?view=tasks&layout=dag",
  reload: () => { reloadCount += 1; },
  assign: () => {},
};
global.history = { state: null, replaceState: () => {}, pushState: () => {} };
global.requestAnimationFrame = fn => fn();
global.MutationObserver = class { observe() {} };
global.CSS = { escape: s => s };
global.document = {
  documentElement: new El("html"),
  body: Object.assign(new El("body"), { dataset: { activeProject: "demo", view: "tasks", boardRevision: "rev-1" } }),
  visibilityState: "visible",
  activeElement: null,
  contains: () => true,
  getElementById: id => byId.get(id) || null,
  createElement: tag => new El(tag),
  createElementNS: (_ns, tag) => new El(tag),
  addEventListener: () => {},
  querySelectorAll: sel => {
    if (sel === ".task-card") return initialCards;
    if (sel === ".layout-btn") return [layoutListBtn, layoutDagBtn];
    if (sel === "dialog[open]") return [modalDlg, mobileDagDlg].filter(d => d.open);
    if (sel === "dialog") return [modalDlg, mobileDagDlg];
    return [];
  },
  querySelector: sel => global.document.querySelectorAll(sel)[0] || null,
};

global.fetch = async (url) => {
  const s = String(url);
  if (s.split("?")[0].endsWith("/board-version")) {
    return {
      ok: true,
      headers: { get: () => "application/json" },
      json: async () => ({ project_id: "demo", revision: currentRev }),
    };
  }
  if (s.endsWith("/live-state")) {
    liveStateCalls += 1;
    return {
      ok: true,
      headers: { get: () => "application/json" },
      json: async () => nextLivePayload,
    };
  }
  if (s.endsWith("/detail")) {
    return {
      ok: true,
      headers: { get: () => "application/json" },
      json: async () => ({ html: "<p>fresh detail</p>", state: "ready", bucket_key: "ready", bucket_label: "待开发", bucket_cls: "st-ready", is_rework: true, board_revision: currentRev }),
    };
  }
  throw new Error("Unexpected fetch: " + s);
};
""" + "\n" + UI_JS + r"""
(async () => {
  // 1. Initial DAG render uses 7 canonical primary badges + orthogonal 返工 pill + footer sub-details
  const findNode = (tid) => dagBoard.querySelector(`.dag-node[data-dag-node-id="${tid}"]`);
  const primaryBadge = (el) => el?.querySelector(".dag-st-text")?.textContent || "";
  const reworkTag = (el) => el?.querySelector(".dag-rework-tag-text")?.textContent || "";
  const rwNode = findNode("T-RW");
  const escNode = findNode("T-ESC");
  const actRwNode = findNode("T-ACT-RW");
  const verNode = findNode("T-VER");
  assert(rwNode && rwNode.classList.contains("dag-node-st-ready") && rwNode.classList.contains("is-rework-task"),
    "Ready rework node must combine st-ready + is-rework-task");
  assert.equal(primaryBadge(rwNode), "待开发", "Ready rework primary badge must be 待开发");
  assert.equal(reworkTag(rwNode), "返工", "Ready rework node must render orthogonal 返工 tag");
  assert(rwNode.classList.contains("is-recent-focus"), "Pre-seeded recent focus must highlight T-RW on entering DAG");
  assert.equal(storage.get("dcp_ui_recent_focus:demo"), undefined, "Recent focus entry should be consumed once applied");

  assert.equal(primaryBadge(escNode), "需处理", "Escalated node primary badge must be 需处理");
  assert.equal(reworkTag(escNode), "", "Non-rework node must not render 返工 tag");
  assert(actRwNode && actRwNode.classList.contains("dag-node-st-active") && actRwNode.classList.contains("is-rework-task"),
    "Active rework node must combine st-active + is-rework-task");
  assert.equal(primaryBadge(actRwNode), "执行中", "Active rework primary badge must be 执行中");
  assert.equal(reworkTag(actRwNode), "返工", "Active rework node must render orthogonal 返工 tag");
  assert(actRwNode.textContent.includes("合入前复审中"), "Active node with pre-land review must show floating ribbon");
  assert(actRwNode.textContent.includes("合入前预审进行中（a5ee9acb · macbook）"), "DAG node tooltip must prefer prelandTip when present");
  assert(verNode && verNode.classList.contains("dag-node-st-active"), "Verifying node must use canonical st-active");
  assert.equal(primaryBadge(verNode), "执行中", "Verifying primary badge must be 执行中");
  assert(verNode.textContent.includes("验证中"), "Verifying sub-phase must appear in footer");

  // 2. Minimap alert beacons + Toolbar jumpers + Isolated tray rework pill
  assert.equal(dagBoard.querySelectorAll(".dag-mm-ring-st-rework").length, 2, "Minimap must draw rework beacon for T-RW and T-ACT-RW");
  assert.equal(dagBoard.querySelectorAll(".dag-mm-ring-st-escalated").length, 1, "Minimap must draw needs-action beacon for T-ESC");
  const reworkBtn = dagBoard.querySelector("#dag-btn-next-rework");
  const escBtn = dagBoard.querySelector("#dag-btn-next-escalated");
  const syncPill = dagBoard.querySelector(".dag-sync-pill");
  assert(reworkBtn && reworkBtn.textContent.includes("返工 (3)"), "Toolbar must show 返工 (3) ↓ jumper");
  assert(escBtn && escBtn.textContent.includes("需处理 (1)"), "Toolbar must show 需处理 (1) ↓ jumper");
  assert(syncPill && syncPill.textContent.includes("实时同步"), "Toolbar must show live-sync pill");
  assert(dagBoard.querySelector(".dag-tray-rework-pill")?.textContent.includes("1 返工"), "Isolated tray summary must show rework count");
  assert(dagBoard.querySelector(".dag-tray-rework-tag")?.textContent === "返工", "Isolated rework card must render orthogonal 返工 tag");

  // Clicking rework jumper cycles through rework nodes and auto-opens isolated tray when hitting T-ISO-RW
  const trayEl = dagBoard.querySelector(".dag-tray");
  assert.equal(trayEl.open, false);
  reworkBtn.dispatchEvent(new Event("click"));
  reworkBtn.dispatchEvent(new Event("click"));
  reworkBtn.dispatchEvent(new Event("click"));
  assert.equal(trayEl.open, true, "Jumping to isolated rework task must open isolated tray");

  // 3. Zero-reload in-place live DAG sync (T-ESC decides rework -> ready+rework; T-NEW created!)
  const vpBefore = dagBoard.querySelector(".dag-viewport").getAttribute("transform");
  currentRev = "rev-2";
  nextLivePayload = {
    project_id: "demo",
    revision: "rev-2",
    server_time: 1800000200,
    counts: { total: 6, inbox: 0, review: 0, escalated: 0, rework: 4, active: 2, ready: 3, done: 0 },
    tasks: [
      { taskId: "T-RW", idText: "T-RW", title: "已返工待开发", state: "ready", statusBucket: "ready", bucketLabel: "待开发", bucketCls: "st-ready", rework: "1", isRework: "1", isTerminal: "0", prio: "P1", prioCls: "prio-p1", prioNum: "10", depends: "[]" },
      { taskId: "T-ESC", idText: "T-ESC", title: "待决策阻塞节点", state: "ready", statusBucket: "ready", bucketLabel: "待开发", bucketCls: "st-ready", rework: "1", isRework: "1", isTerminal: "0", prio: "P1", prioCls: "prio-p1", prioNum: "12", depends: '["T-RW"]' },
      { taskId: "T-ACT-RW", idText: "T-ACT-RW", title: "正在返工执行", state: "claimed", statusBucket: "active", bucketLabel: "执行中", bucketCls: "st-active", rework: "1", isRework: "1", isTerminal: "0", assignee: "Codex · w1", prio: "P1", prioCls: "prio-p1", prioNum: "14", depends: '["T-RW"]', prelandStatus: "pass", prelandLabel: "合入前已通过" },
      { taskId: "T-VER", idText: "T-VER", title: "验证中节点", state: "verifying", statusBucket: "active", bucketLabel: "验证中", bucketCls: "st-active", rework: "1", isRework: "1", isTerminal: "0", assignee: "Codex · w2", prio: "P1", prioCls: "prio-p1", prioNum: "16", depends: '["T-ACT-RW"]' },
      { taskId: "T-ISO-RW", idText: "T-ISO-RW", title: "孤立返工任务", state: "ready", statusBucket: "ready", bucketLabel: "待开发", bucketCls: "st-ready", rework: "1", isRework: "1", isTerminal: "0", prio: "P1", prioCls: "prio-p1", prioNum: "18", depends: "[]" },
      { taskId: "T-NEW", idText: "T-NEW", title: "新建关联下游", state: "pending", statusBucket: "pending", bucketLabel: "等待依赖", bucketCls: "st-pending", rework: "0", isRework: "0", isTerminal: "0", prio: "P2", prioCls: "prio-p2", prioNum: "30", depends: '["T-ESC"]' },
    ],
  };

  await window.__DCP_BOARD_SYNC__.checkBoardVersion({ force: true });
  assert.equal(reloadCount, 0, "DAG live sync must NEVER trigger full-page reload");
  assert.equal(liveStateCalls, 1, "DAG live sync should fetch /live-state once");
  assert.equal(staleBanner.classList.contains("hidden"), true, "Stale banner must stay hidden during live DAG patch");
  assert.equal(sbInboxCount.textContent, "0", "Sidebar inbox badge should update from live counts");

  const escPatched = findNode("T-ESC");
  const verPatched = findNode("T-VER");
  const newNode = findNode("T-NEW");
  assert(escPatched && escPatched.classList.contains("dag-node-st-ready") && escPatched.classList.contains("is-rework-task"),
    "T-ESC must patch in place to st-ready + is-rework-task");
  assert.equal(primaryBadge(escPatched), "待开发", "T-ESC primary badge must be 待开发");
  assert.equal(reworkTag(escPatched), "返工", "T-ESC must immediately show orthogonal 返工 tag");
  assert.equal(primaryBadge(verPatched), "执行中", "T-VER primary badge remains 执行中");
  assert.equal(reworkTag(verPatched), "返工", "T-VER with rework=1 must show orthogonal 返工 tag");
  assert(verPatched && verPatched.textContent.includes("验证中"), "T-VER footer keeps 验证中 sub-detail");
  assert(newNode && primaryBadge(newNode) === "等依赖" && newNode.textContent.includes("新建关联下游"),
    "Brand-new task T-NEW must appear immediately in DAG");
  assert.equal(dagBoard.querySelector(".dag-viewport").getAttribute("transform"), vpBefore, "In-place sync must preserve camera transform");
  assert.equal(dagBoard.querySelector("#dag-btn-next-escalated"), null, "需处理 jumper should disappear once action count hits 0");
  assert(dagBoard.querySelector("#dag-btn-next-rework").textContent.includes("返工 (5)"), "Toolbar rework count should update to 5");

  // The same live button retries a failed poll or snapshot and keeps the last good time.
  const successfulFetch = global.fetch;
  const syncButton = () => dagBoard.querySelector("#dag-btn-live-sync");
  const lastSuccess = syncButton().textContent.split("最近成功 ")[1];
  assert(lastSuccess);
  for (const fail of [async () => ({ok: false}), async () => { throw Error("offline"); }]) {
    global.fetch = fail;
    await window.__DCP_BOARD_SYNC__.checkBoardVersion({force: true});
    assert(syncButton().textContent.includes("同步失败 · 重试"));
    assert(syncButton().textContent.endsWith(lastSuccess));
    syncButton().dispatchEvent(new Event("click"));
    await new Promise(r => setImmediate(r));
    assert(!syncButton().textContent.includes("实时同步"));
    assert(syncButton().classList.contains("is-offline"));
  }
  global.fetch = successfulFetch;
  syncButton().dispatchEvent(new Event("click"));
  await new Promise(r => setImmediate(r));
  assert(syncButton().textContent.includes("实时同步"));
  assert(!syncButton().classList.contains("is-offline"));

  // 4. Switching out of DAG to List after live-patching reveals calm stale banner (still zero reload!)
  layoutListBtn.dispatchEvent(new Event("click"));
  assert.equal(reloadCount, 0, "Leaving DAG must not auto-reload");
  assert.equal(staleBanner.classList.contains("hidden"), false, "Leaving DAG after live patches should offer calm refresh banner for SSR list");
})().catch(err => { console.error(err); process.exitCode = 1; });
"""
    subprocess.run([node_bin, "-"], input=node_script, text=True, check=True, timeout=30)


def test_kanban_preland_badges_inspector_and_live_sync_via_node() -> None:
    """Verify Kanban pre-land chips, Inspector pre-land badge + detail sync, and Kanban in-place live-sync."""
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node not installed")

    node_script = r"""
const assert = require("assert");

const storage = new Map();
global.sessionStorage = {
  getItem: k => storage.has(k) ? storage.get(k) : null,
  setItem: (k, v) => storage.set(k, String(v)),
  removeItem: k => storage.delete(k),
};
const localStore = new Map([["dcp_ui_layout_v2", "board"]]);
global.localStorage = {
  getItem: k => localStore.has(k) ? localStore.get(k) : null,
  setItem: (k, v) => localStore.set(k, String(v)),
};

class El extends EventTarget {
  constructor(tag, id) {
    super();
    this.tagName = String(tag || "div").toUpperCase();
    this.id = id || "";
    this.dataset = {};
    this.attributes = {};
    this.style = {};
    this.children = [];
    this.parentElement = null;
    this.open = false;
    this.hidden = false;
    this.disabled = false;
    this.value = "";
    this.checked = false;
    this.type = "";
    this.tabIndex = 0;
    this.title = "";
    this._scrollTop = 0;
    this._text = "";
    this._html = "";
    const classes = new Set();
    this.classList = {
      add: (...ns) => ns.forEach(n => n && classes.add(n)),
      remove: (...ns) => ns.forEach(n => classes.delete(n)),
      toggle: (n, on) => on === undefined ? (classes.has(n) ? classes.delete(n) : classes.add(n)) : (on ? classes.add(n) : classes.delete(n)),
      contains: n => classes.has(n),
    };
    this._classes = classes;
  }
  get isConnected() { return this === document.body || !!this.parentElement?.isConnected; }
  get scrollTop() { return this._scrollTop; }
  set scrollTop(value) { this._scrollTop = this.isConnected ? value : 0; }
  remove() {
    if (!this.parentElement) return;
    if (this.contains(document.activeElement)) document.activeElement = document.body;
    if (this.parentElement.classList.contains("kanban-col-body")) this.parentElement.scrollTop = 0;
    this.parentElement.children = this.parentElement.children.filter(c => c !== this);
    this.parentElement = null;
  }
  insertBefore(el, ref) {
    el.remove();
    this.children.splice(this.children.indexOf(ref), 0, el);
    el.parentElement = this;
  }
  set className(s) { this._classes.clear(); String(s || "").split(/\s+/).filter(Boolean).forEach(c => this._classes.add(c)); }
  get className() { return [...this._classes].join(" "); }
  set textContent(v) { this._text = String(v ?? ""); this.children = []; }
  get textContent() { return this._text + this.children.map(c => typeof c === "string" ? c : c.textContent).join(""); }
  set innerHTML(v) { this._html = String(v ?? ""); this.children = []; this._text = ""; }
  get innerHTML() { return this._html; }
  get childElementCount() { return this.children.filter(c => c instanceof El).length; }
  append(...ns) {
    for (const n of ns) {
      if (n instanceof El) { n.parentElement = this; this.children.push(n); }
      else if (n !== undefined && n !== null) this._text += String(n);
    }
  }
  appendChild(n) { this.append(n); return n; }
  prepend(...ns) { this.children.unshift(...ns); }
  replaceChildren(...ns) { this.children = []; this._text = ""; this.append(...ns); }
  setAttribute(k, v) {
    this.attributes[k] = String(v);
    if (k === "class") this.className = v;
    if (k === "title") this.title = String(v);
    if (k.startsWith("data-")) {
      const camel = k.slice(5).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase());
      this.dataset[camel] = String(v);
    }
  }
  getAttribute(k) { return k === "title" ? this.title : (this.attributes[k] ?? null); }
  removeAttribute(k) { delete this.attributes[k]; }
  focus() { global.document.activeElement = this; }
  scrollIntoView() {}
  contains(other) {
    if (other === this) return true;
    for (const c of this.children) {
      if (c instanceof El && c.contains(other)) return true;
    }
    return false;
  }
  getBoundingClientRect() { return { left: 0, top: 0, right: 1000, bottom: 640, width: 1000, height: 640 }; }
  closest(sel) {
    let cur = this;
    while (cur) {
      if (cur._matches && cur._matches(sel)) return cur;
      cur = cur.parentElement;
    }
    return null;
  }
  _matches(sel) {
    for (const part of String(sel).split(",").map(s => s.trim())) {
      if (!part) continue;
      let rest = part;
      const attrRe = /\[([^\]=]+)="([^"]*)"\]/g;
      let attrOk = true;
      rest = rest.replace(attrRe, (_, k, v) => {
        const camel = k.startsWith("data-") ? k.slice(5).replace(/-([a-z])/g, (_m, ch) => ch.toUpperCase()) : null;
        const actual = camel ? this.dataset[camel] : this.attributes[k];
        if (actual !== v) attrOk = false;
        return "";
      });
      if (!attrOk) continue;
      if (!rest) return true;
      const tokens = rest.match(/([.#]?[^.#]+)/g) || [];
      let tokOk = true;
      for (const tok of tokens) {
        if (tok.startsWith("#")) { if (this.id !== tok.slice(1)) tokOk = false; }
        else if (tok.startsWith(".")) { if (!this.classList.contains(tok.slice(1))) tokOk = false; }
        else if (tok.toUpperCase() !== this.tagName) tokOk = false;
      }
      if (tokOk) return true;
    }
    return false;
  }
  *descendants() {
    for (const c of this.children) {
      if (c instanceof El) {
        yield c;
        yield* c.descendants();
      }
    }
  }
  querySelectorAll(sel) {
    const out = [];
    for (const d of this.descendants()) {
      if (d._matches(sel)) out.push(d);
    }
    return out;
  }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
}

function makeCard(ds) {
  const art = new El("article");
  art.className = "task-card";
  art.dataset = { ...ds };
  const det = new El("details");
  det.className = "task-details";
  det.dataset = { lazyDetail: "1", project: "demo", task: ds.taskId, revision: "0" };
  const body = new El("div");
  body.className = "details-body";
  det.append(body);
  art.append(det);
  return art;
}

const initialCards = [
  makeCard({ taskId: "K-PEND", idText: "K-PEND", title: "合入前排队任务", state: "claimed", statusBucket: "active", bucketLabel: "执行中", bucketCls: "st-active", rework: "0", isRework: "0", isTerminal: "0", assignee: "Codex · w1", prio: "P1", prioCls: "prio-p1", prioNum: "10", depends: "[]", prelandStatus: "pending", prelandLabel: "合入前排队", prelandTip: "合入前预审排队中（43c9782f）" }),
  makeCard({ taskId: "K-CLAIM", idText: "K-CLAIM", title: "返工合入前复审中", state: "claimed", statusBucket: "active", bucketLabel: "执行中", bucketCls: "st-active", rework: "1", isRework: "1", isTerminal: "0", assignee: "Codex · w2", prio: "P0", prioCls: "prio-p0", prioNum: "5", depends: "[]", prelandStatus: "claimed", prelandLabel: "合入前复审中", prelandTip: "合入前预审进行中（a5ee9acb · macbook）" }),
  makeCard({ taskId: "K-REJ", idText: "K-REJ", title: "合入前打回待修", state: "ready", statusBucket: "ready", bucketLabel: "待开发", bucketCls: "st-ready", rework: "1", isRework: "1", isTerminal: "0", prio: "P1", prioCls: "prio-p1", prioNum: "15", depends: "[]", prelandStatus: "reject", prelandLabel: "合入前打回", prelandTip: "最近一次合入前预审未通过（11112222）" }),
  makeCard({ taskId: "K-HUMAN", idText: "K-HUMAN", title: "合入前需人工确认", state: "escalated", statusBucket: "escalated", bucketLabel: "需决策", bucketCls: "st-escalated", rework: "0", isRework: "0", isTerminal: "0", prio: "P1", prioCls: "prio-p1", prioNum: "18", depends: "[]", prelandStatus: "needs_human", prelandLabel: "合入前需人工", prelandTip: "最近一次合入前预审建议人工确认（33334444）" }),
  makeCard({ taskId: "K-PASS", idText: "K-PASS", title: "合入前通过待验收", state: "awaiting_acceptance", statusBucket: "review_queued", bucketLabel: "待复审", bucketCls: "st-review_queued", rework: "0", isRework: "0", isTerminal: "0", prio: "P2", prioCls: "prio-p2", prioNum: "25", depends: "[]", prelandStatus: "pass", prelandLabel: "合入前通过", prelandTip: "最近一次合入前预审已通过（55556666）" }),
  ...[1, 5, 3, 6, 2, 4].map(time => makeCard({
    taskId: "D-" + time, state: "done", statusBucket: "done", taskVersion: String(time),
  })),
  makeCard({ taskId: "K-DONE", taskVersion: "7", idText: "K-DONE", title: "已完成任务", state: "done", statusBucket: "done", bucketLabel: "已完成", bucketCls: "st-done", rework: "0", isRework: "0", isTerminal: "1", prio: "P2", prioCls: "prio-p2", prioNum: "30", depends: "[]", prelandStatus: "pending", prelandLabel: "合入前排队", prelandTip: "不应展示" }),
  makeCard({ taskId: "K-DROP", idText: "K-DROP", title: "即将取消任务", state: "ready", statusBucket: "ready", bucketLabel: "待开发", bucketCls: "st-ready", rework: "0", isRework: "0", isTerminal: "0", prio: "P2", prioCls: "prio-p2", prioNum: "40", depends: "[]" }),
];

const staleBanner = new El("div", "board-stale-banner");
staleBanner.classList.add("hidden");
const dagBoard = new El("section", "dag-board");
const listBoard = new El("div", "list-board");
const kanbanBoard = new El("section", "kanban-board");
const inspectorPane = new El("aside", "inspector-pane");
const inspectorId = new El("div", "inspector-id");
const inspectorBadges = new El("div", "inspector-badges");
const inspectorTitle = new El("h3", "inspector-title");
const inspectorBody = new El("div", "inspector-body");
const toastEl = new El("div", "status-toast");
const headerCount = new El("span", "header-count");
const sbInboxCount = new El("span", "sidebar-inbox-count");
const modalDlg = new El("dialog", "dlg-edit-task");
const mobileDagDlg = new El("dialog", "mobile-dag");
const layoutBoardBtn = new El("button");
layoutBoardBtn.className = "layout-btn";
layoutBoardBtn.dataset.layoutMode = "board";
const layoutListBtn = new El("button");
layoutListBtn.className = "layout-btn";
layoutListBtn.dataset.layoutMode = "list";
const layoutDagBtn = new El("button");
layoutDagBtn.className = "layout-btn";
layoutDagBtn.dataset.layoutMode = "dag";

const byId = new Map([
  ["board-stale-banner", staleBanner],
  ["dag-board", dagBoard],
  ["list-board", listBoard],
  ["kanban-board", kanbanBoard],
  ["inspector-pane", inspectorPane],
  ["inspector-id", inspectorId],
  ["inspector-badges", inspectorBadges],
  ["inspector-title", inspectorTitle],
  ["inspector-body", inspectorBody],
  ["inspector-refresh", new El("button")],
  ["inspector-update", new El("div")],
  ["status-toast", toastEl],
  ["header-count", headerCount],
  ["sidebar-inbox-count", sbInboxCount],
  ["dlg-edit-task", modalDlg],
  ["mobile-dag", mobileDagDlg],
]);

let reloadCount = 0;
let liveStateCalls = 0;
let currentRev = "rev-1";
let nextLivePayload = null;
let detailResponse = {
  html: "<p>fresh detail</p>",
  state: "claimed",
  bucket_key: "active",
  bucket_label: "执行中",
  bucket_cls: "st-active",
  is_rework: false,
  preland_status: "claimed",
  preland_label: "合入前复审中",
  preland_tip: "合入前预审进行中（43c9782f · runner-1）",
  board_revision: "rev-1",
};

global.window = global;
global.setInterval = () => 0;
global.clearInterval = () => {};
global.setTimeout = () => 1;
global.clearTimeout = () => {};
global.addEventListener = () => {};
global.removeEventListener = () => {};
global.innerWidth = 1280;
global.location = {
  href: "http://board.test/ui/projects/demo?view=tasks&layout=board",
  pathname: "/ui/projects/demo",
  search: "?view=tasks&layout=board",
  reload: () => { reloadCount += 1; },
  assign: () => {},
};
global.history = { state: null, replaceState: () => {}, pushState: () => {} };
global.requestAnimationFrame = fn => fn();
global.MutationObserver = class { observe() {} };
global.CSS = { escape: s => s };
global.document = {
  documentElement: new El("html"),
  body: Object.assign(new El("body"), { dataset: { activeProject: "demo", view: "tasks", boardRevision: "rev-1" } }),
  visibilityState: "visible",
  activeElement: null,
  contains: () => true,
  getElementById: id => byId.get(id) || null,
  createElement: tag => new El(tag),
  createElementNS: (_ns, tag) => new El(tag),
  addEventListener: () => {},
  querySelectorAll: sel => {
    if (sel === ".task-card") return initialCards;
    if (sel === ".layout-btn") return [layoutBoardBtn, layoutListBtn, layoutDagBtn];
    if (sel === ".kanban-card") return kanbanBoard.querySelectorAll(".kanban-card");
    return [];
  },
  querySelector: sel => {
    if (sel === ".layout-btn") return layoutBoardBtn;
    return null;
  },
};
document.body.append(kanbanBoard, inspectorPane);
global.fetch = async (url) => {
  const s = String(url);
  if (s.split("?")[0].endsWith("/board-version")) {
    return {
      ok: true,
      headers: { get: () => "application/json" },
      json: async () => ({ revision: currentRev }),
    };
  }
  if (s.endsWith("/live-state")) {
    liveStateCalls += 1;
    return {
      ok: true,
      headers: { get: () => "application/json" },
      json: async () => nextLivePayload,
    };
  }
  if (s.endsWith("/detail")) {
    return {
      ok: true,
      headers: { get: () => "application/json" },
      json: async () => detailResponse,
    };
  }
  throw new Error("Unexpected fetch: " + s);
};
""" + "\n" + UI_JS + r"""
(async () => {
  const findKc = (tid) => kanbanBoard.querySelector(`.kanban-card[data-task-id="${tid}"]`);
  const findChip = (kc, st) => kc?.querySelector(`.chip[data-preland-status="${st}"]`) || null;

  // 1. Initial Kanban render displays pre-land chips across all non-terminal states with matching classes & tooltips
  const kcPend = findKc("K-PEND");
  const pendChip = findChip(kcPend, "pending");
  assert(kcPend && kcPend.dataset.prelandStatus === "pending", "Pending card must carry data-preland-status");
  assert(pendChip && pendChip.textContent === "合入前排队", "Kanban card must render 合入前排队 chip");
  assert(pendChip.classList.contains("chip-preland"), "Pending pre-land chip must use chip-preland class");
  assert.equal(pendChip.title, "合入前预审排队中（43c9782f）", "Pending chip must expose prelandTip tooltip");
  assert(kcPend.querySelector(".prio-cell.prio-p1"), "Kanban card must build priority cell from dataset");

  const kcClaim = findKc("K-CLAIM");
  assert.equal(kcClaim.querySelector(".prio-cell").textContent, "P0");
  const claimChip = findChip(kcClaim, "claimed");
  assert(claimChip && claimChip.textContent === "合入前复审中" && claimChip.classList.contains("chip-preland"));
  assert(kcClaim.textContent.includes("返工高优"), "Active rework card must retain 返工高优 alongside pre-land chip");

  const rejChip = findChip(findKc("K-REJ"), "reject");
  assert(rejChip && rejChip.textContent === "合入前打回" && rejChip.classList.contains("chip-rework"));

  const humanChip = findChip(findKc("K-HUMAN"), "needs_human");
  assert(humanChip && humanChip.textContent === "合入前需人工" && humanChip.classList.contains("chip-rework"));

  const passChip = findChip(findKc("K-PASS"), "pass");
  assert(passChip && passChip.textContent === "合入前通过" && passChip.classList.contains("chip-go"));

  const preview = () => Array.from(kanbanBoard.querySelectorAll(".kanban-card-done"), c => c.dataset.taskId);
  assert.deepEqual(preview(), ["K-DONE", "D-6", "D-5", "D-4", "D-3"]);
  const kcDone = findKc("K-DONE");
  assert(kcDone && !findChip(kcDone, "pending"), "Terminal done Kanban card must NOT render pre-land chip");

  // 2. Clicking Kanban card opens Inspector with pre-land badge, and /detail updates both Inspector & Kanban card
  kcPend.dispatchEvent(new Event("click"));
  await new Promise(r => setImmediate(r));
  const inspChip = inspectorBadges.querySelector('.badge[data-preland-status="claimed"]');
  assert(inspChip && inspChip.textContent === "合入前复审中" && inspChip.classList.contains("chip-preland"),
    "Inspector header must render updated pre-land badge from /detail");
  assert.equal(inspectorBadges.querySelector('.chip[data-preland-status]'), null,
    "Inspector header must unify pre-land indicator onto .badge instead of mixing .chip pill styling");
  assert.equal(inspChip.title, "合入前预审进行中（43c9782f · runner-1）");
  const kcPendAfterDet = findKc("K-PEND");
  assert(findChip(kcPendAfterDet, "claimed")?.textContent === "合入前复审中",
    "Kanban card must refresh when /detail reports updated pre-land state");

  // 3. Kanban 5s in-place live-sync updates pre-land badges, adds synthetic cards, hides cancelled tasks, preserves scroll
  const activeColBody = kanbanBoard.querySelector('.kanban-col[data-stage="active"]')?.querySelector(".kanban-col-body");
  assert(activeColBody, "Active column body must exist");
  const detachedBody = new El("div");
  detachedBody.scrollTop = 180;
  assert.equal(detachedBody.scrollTop, 0);
  assert(activeColBody.isConnected);
  activeColBody.scrollTop = 180;
  findKc("K-PEND").focus();

  currentRev = "rev-2";
  detailResponse = { ...detailResponse, preland_status: "pass", preland_label: "合入前通过", preland_tip: "最近一次合入前预审已通过（43c9782f）", board_revision: "rev-2" };
  nextLivePayload = {
    project_id: "demo",
    revision: "rev-2",
    server_time: 1800000200,
    counts: { total: 8, inbox: 4, review: 1, escalated: 1, rework: 1, active: 3, ready: 1, done: 2 },
    tasks: [
      { taskId: "K-PEND", idText: "K-PEND", title: "合入前排队任务", state: "claimed", statusBucket: "active", bucketLabel: "执行中", bucketCls: "st-active", rework: "0", isRework: "0", isTerminal: "0", assignee: "Codex · w1", prio: "P1", prioCls: "prio-p1", prioNum: "10", depends: "[]", prelandStatus: "pass", prelandLabel: "合入前通过", prelandTip: "最近一次合入前预审已通过（43c9782f）" },
      { taskId: "K-CLAIM", idText: "K-CLAIM", title: "返工合入前复审中", state: "claimed", statusBucket: "active", bucketLabel: "执行中", bucketCls: "st-active", rework: "1", isRework: "1", isTerminal: "0", assignee: "Codex · w2", prio: "P0", prioCls: "prio-p0", prioNum: "5", depends: "[]", prelandStatus: "claimed", prelandLabel: "合入前复审中", prelandTip: "合入前预审进行中（a5ee9acb · macbook）" },
      { taskId: "K-REJ", idText: "K-REJ", title: "合入前打回待修", state: "ready", statusBucket: "ready", bucketLabel: "待开发", bucketCls: "st-ready", rework: "0", isRework: "0", isTerminal: "0", prio: "P1", prioCls: "prio-p1", prioNum: "15", depends: "[]", prelandStatus: "", prelandLabel: "", prelandTip: "" },
      { taskId: "K-HUMAN", idText: "K-HUMAN", title: "合入前需人工确认", state: "escalated", statusBucket: "escalated", bucketLabel: "需决策", bucketCls: "st-escalated", rework: "0", isRework: "0", isTerminal: "0", prio: "P1", prioCls: "prio-p1", prioNum: "18", depends: "[]", prelandStatus: "needs_human", prelandLabel: "合入前需人工", prelandTip: "最近一次合入前预审建议人工确认（33334444）" },
      { taskId: "K-PASS", idText: "K-PASS", title: "合入前通过待验收", state: "awaiting_acceptance", statusBucket: "review_queued", bucketLabel: "待复审", bucketCls: "st-review_queued", rework: "0", isRework: "0", isTerminal: "0", prio: "P2", prioCls: "prio-p2", prioNum: "25", depends: "[]", prelandStatus: "pass", prelandLabel: "合入前通过", prelandTip: "最近一次合入前预审已通过（55556666）" },
      { taskId: "D-1", taskVersion: "8", state: "done", statusBucket: "done" },
      { taskId: "K-DONE", taskVersion: "7", idText: "K-DONE", title: "已完成任务", state: "done", statusBucket: "done", bucketLabel: "已完成", bucketCls: "st-done", rework: "0", isRework: "0", isTerminal: "1", prio: "P2", prioCls: "prio-p2", prioNum: "30", depends: "[]", prelandStatus: "", prelandLabel: "", prelandTip: "" },
      { taskId: "K-NEW", idText: "K-NEW", title: "新入队预审任务", state: "claimed", statusBucket: "active", bucketLabel: "执行中", bucketCls: "st-active", rework: "0", isRework: "0", isTerminal: "0", assignee: "Codex · w3", prio: "P1", prioCls: "prio-p1", prioNum: "12", depends: "[]", prelandStatus: "pending", prelandLabel: "合入前排队", prelandTip: "合入前预审排队中（9999aaaa）" },
    ],
  };

  await window.__DCP_BOARD_SYNC__.checkBoardVersion({ force: true });
  await new Promise(r => setImmediate(r));
  assert.equal(reloadCount, 0, "Kanban live sync must NEVER trigger full-page reload");
  assert.equal(liveStateCalls, 1, "Kanban live sync should fetch /live-state once");
  assert.equal(staleBanner.classList.contains("hidden"), true, "Stale banner must stay hidden during live Kanban sync");
  assert.equal(sbInboxCount.textContent, "4", "Live sidebar inbox count must not be overwritten by SSR syncInboxCounts");

  assert.equal(findKc("K-CLAIM"), kcClaim, "Unchanged card keeps its listeners and DOM identity");
  const kcPendLive = findKc("K-PEND");
  assert(findChip(kcPendLive, "pass")?.textContent === "合入前通过", "K-PEND must update to 合入前通过 in place");
  const inspPass = inspectorBadges.querySelector('.badge[data-preland-status="pass"]');
  assert(inspPass && inspPass.textContent === "合入前通过" && inspPass.classList.contains("chip-go"),
    "Open Inspector header must live-update pre-land badge to 合入前通过");
  assert(!findKc("K-REJ")?.querySelector(".chip[data-preland-status]"), "Cleared pre-land badge must disappear from K-REJ");

  const kcNew = findKc("K-NEW");
  assert(kcNew && kcNew.querySelector(".prio-cell.prio-p1"), "Synthetic card K-NEW must appear in Kanban with priority glyph");
  assert(findChip(kcNew, "pending")?.textContent === "合入前排队", "Synthetic card K-NEW must render 合入前排队 chip");
  assert.deepEqual(preview(), ["D-1", "K-DONE"]);
  assert.equal(findKc("K-DROP"), null, "Cancelled/removed task K-DROP must not render in Kanban");
  assert.equal(kanbanBoard.querySelector('.kanban-col[data-stage="active"]')?.querySelector(".kanban-col-body")?.scrollTop, 180,
    "Kanban column scroll position must be preserved across live re-render");
  assert.equal(document.activeElement?.dataset?.taskId, "K-PEND", "Focused Kanban card must retain focus across live re-render");

  // Preserve both a focused input and a blurred, dirty draft across title/version-only edits.
  for (const focusOnly of [true, false]) {
    const input = new El("textarea");
    input.matches = selector => selector.includes("textarea");
    inspectorBody.append(input);
    input.value = "尚未提交的豁免理由";
    if (focusOnly) input.focus();
    else {
      inspectorBody.dispatchEvent(new Event("input"));
      headerCount.focus();
    }
    const changed = nextLivePayload.tasks.find(t => t.taskId === "K-PEND");
    changed.title += " 新标题";
    changed.taskVersion = focusOnly ? "2.5" : "3";
    currentRev += "-edited";
    nextLivePayload.revision = currentRev;
    detailResponse = {...detailResponse, board_revision: currentRev, html: "<p>" + currentRev + "</p>"};
    await window.__DCP_BOARD_SYNC__.checkBoardVersion({force: true});
    await new Promise(r => setImmediate(r));
    assert.equal(inspectorTitle.textContent, changed.title);
    assert(findKc("K-PEND").textContent.includes(changed.title));
    assert(inspectorBody.contains(input) && input.value === "尚未提交的豁免理由");
    if (focusOnly) assert.equal(document.activeElement, input);
    assert(!byId.get("inspector-update").classList.contains("hidden"));
    assert.equal(inspectorBody.dispatchEvent(new Event("submit", {cancelable: true})), false);
    byId.get("inspector-refresh").dispatchEvent(new Event("click"));
    await new Promise(r => setImmediate(r));
    assert.equal(inspectorBody.innerHTML, detailResponse.html);
    assert(byId.get("inspector-update").classList.contains("hidden"));
  }

  // 4. Switching from Kanban to SSR List after live patches reveals calm stale banner (zero reload)
  layoutListBtn.dispatchEvent(new Event("click"));
  assert.equal(reloadCount, 0, "Leaving Kanban must not auto-reload");
  assert.equal(staleBanner.classList.contains("hidden"), false, "Switching to SSR List after Kanban live sync must show calm stale banner");
})().catch(err => { console.error(err); process.exitCode = 1; });
"""
    subprocess.run([node_bin, "-"], input=node_script, text=True, check=True, timeout=30)


def test_inspector_header_css_flex_wrap_and_unified_preland_badges() -> None:
    """Inspector header adapts cleanly when badges wrap and styles pre-land badges consistently with .badge."""
    from dcp.server.ui import UI_CSS

    hdr = UI_CSS.split(".inspector-header {", 1)[1].split("}", 1)[0]
    assert "min-height: 50px;" in hdr
    assert "\n  height: 50px;" not in hdr
    badges_rule = UI_CSS.split("#inspector-badges {", 1)[1].split("}", 1)[0]
    assert "display: inline-flex;" in badges_rule
    assert "flex-wrap: wrap;" in badges_rule
    assert "gap:" in badges_rule
    assert ".badge.chip-preland {" in UI_CSS
    assert ".badge.chip-go {" in UI_CSS
    assert ".badge.chip-go::before {" in UI_CSS


def test_dag_layout_network_simplex_low_crossing_zero_piercing_and_leaf_packing() -> None:
    """Verify UI-179 upgraded DAG engine: Network Simplex ranking, multi-start crossing reduction,
    Brandes-Köpf single-chain alignment, zero card piercing across orthogonal bus corridors,
    high-fanout pure-leaf sub-grid packing, and calm edge CSS rules.
    """
    assert "stroke-linejoin: round;" in UI_CSS
    edge_core_rule = UI_CSS.split(".dag-edge-core {", 1)[1].split("}", 1)[0]
    assert "opacity:" in edge_core_rule

    node_bin = shutil.which("node")
    if node_bin is None:
        pytest.skip("node binary not available")

    dag_js_path = Path(__file__).resolve().parents[1] / "src" / "dcp" / "server" / "ui" / "assets" / "dag.js"
    script = r"""
const fs = require("node:fs");
const vm = require("node:vm");
const assert = require("node:assert/strict");

const src = fs.readFileSync(require("path").join(require("path").dirname(process.argv[1]), "time.js"), "utf8") + fs.readFileSync(process.argv[1], "utf8");
const sandbox = { window: {}, console, Int32Array, Uint8Array };
sandbox.globalThis = sandbox.window;
vm.runInNewContext(src, sandbox);
const dag = sandbox.window.__DCP_DAG__;
assert.equal(typeof dag._buildEdgeSvgPath, "function", "_buildEdgeSvgPath must be exported");

function mk(id, state, dependsOn = [], extra = {}) {
  const bucket = extra.bucket || (state === "claimed" || state === "verifying" ? "active" : state);
  return {
    id, idText: id, title: id, state, bucket, bucketLabel: bucket,
    prio: "P1", prioCls: "prio-p1", prioNum: extra.prioNum ?? 30, scope: extra.scope || "other",
    owner: "", harness: "", assignee: "", leaseExpired: false, readyNext: false,
    blockedReason: "", escReason: "", escKind: "", rework: false, env: "", age: "",
    dependsOn,
  };
}

function sampleSvgPath(d) {
  const tokens = d.match(/[MLQC]|-?\d+(?:\.\d+)?/g) || [];
  let i = 0, cx = 0, cy = 0;
  const pts = [];
  const pushLine = (x1, y1, x2, y2) => {
    const steps = Math.max(2, Math.ceil(Math.hypot(x2 - x1, y2 - y1) / 5));
    for (let s = 1; s <= steps; s++) {
      const t = s / steps;
      pts.push({ x: x1 + (x2 - x1) * t, y: y1 + (y2 - y1) * t });
    }
  };
  const pushQuad = (x0, y0, x1, y1, x2, y2) => {
    for (let s = 1; s <= 10; s++) {
      const t = s / 10, mt = 1 - t;
      pts.push({
        x: mt * mt * x0 + 2 * mt * t * x1 + t * t * x2,
        y: mt * mt * y0 + 2 * mt * t * y1 + t * t * y2,
      });
    }
  };
  while (i < tokens.length) {
    const cmd = tokens[i++];
    if (cmd === "M") { cx = Number(tokens[i++]); cy = Number(tokens[i++]); pts.push({ x: cx, y: cy }); }
    else if (cmd === "L") { const nx = Number(tokens[i++]), ny = Number(tokens[i++]); pushLine(cx, cy, nx, ny); cx = nx; cy = ny; }
    else if (cmd === "Q") {
      const x1 = Number(tokens[i++]), y1 = Number(tokens[i++]);
      const x2 = Number(tokens[i++]), y2 = Number(tokens[i++]);
      pushQuad(cx, cy, x1, y1, x2, y2); cx = x2; cy = y2;
    }
  }
  return pts;
}

function assertGeometricInvariants(comp, lay, dir, label) {
  assert.equal(lay.nodePositions.size, comp.nodes.length, `${label}: all nodes must be positioned`);
  const rects = [...lay.nodePositions.entries()].map(([id, r]) => ({ id, ...r }));
  // 1. Zero pairwise card overlap
  for (let i = 0; i < rects.length; i++) {
    for (let j = i + 1; j < rects.length; j++) {
      const a = rects[i], b = rects[j];
      const ox = a.x < b.x + b.w - 0.1 && a.x + a.w > b.x + 0.1;
      const oy = a.y < b.y + b.h - 0.1 && a.y + a.h > b.y + 0.1;
      assert(!(ox && oy), `${label} (${dir}): overlap between ${a.id} and ${b.id}`);
    }
  }
  // 2. Strict edge monotonicity along main axis
  for (const e of comp.coreEdges) {
    const pu = lay.nodePositions.get(e.from), pv = lay.nodePositions.get(e.to);
    if (dir === "TB") assert(pu.y + pu.h < pv.y, `${label} (TB): monotonicity failed ${e.from}->${e.to}`);
    else assert(pu.x + pu.w < pv.x, `${label} (LR): monotonicity failed ${e.from}->${e.to}`);
  }
  // 3. Zero non-endpoint card piercing across actual sampled SVG paths
  for (const e of lay.coreEdges) {
    assert.equal(e.orthogonal, true, `${label} (${dir}): core edge ${e.from}->${e.to} must use orthogonal routing`);
    const d = dag._buildEdgeSvgPath(e.points, dir, 0, 0, true);
    assert(d.startsWith("M "), `${label} (${dir}): non-empty SVG path required`);
    const poly = sampleSvgPath(d);
    for (const r of rects) {
      if (r.id === e.from || r.id === e.to) continue;
      for (const pt of poly) {
        const inside = pt.x > r.x + 1 && pt.x < r.x + r.w - 1 && pt.y > r.y + 1 && pt.y < r.y + r.h - 1;
        assert(!inside, `${label} (${dir}): edge ${e.from}->${e.to} pierces card ${r.id} at (${pt.x.toFixed(1)},${pt.y.toFixed(1)})`);
      }
    }
  }
}

// 1. Network Simplex pulls multi-hop feeder chains right next to their deep consumer (0 dummy edges!)
{
  const nodes = [
    mk("M-0", "ready", []),
    mk("M-1", "pending", ["M-0"]),
    mk("M-2", "pending", ["M-1"]),
    mk("M-3", "pending", ["M-2"]),
    mk("M-4", "pending", ["M-3"]),
    mk("M-5", "pending", ["M-4"]),
    mk("M-6", "pending", ["M-5"]),
    mk("M-7", "pending", ["M-6"]),
    // Multi-hop feeder chain S-0 -> S-1 -> M-7 (S-1 has in=1, out=1; naive local tightening stuck S-1 at rank 1)
    mk("S-0", "ready", []),
    mk("S-1", "pending", ["S-0"]),
    mk("M-8", "pending", ["M-7", "S-1"]),
  ];
  const comp = dag._computeGraphModel(nodes, { scopeMode: "open" }).components[0];
  for (const dir of ["TB", "LR"]) {
    const lay = dag._layoutComponent(comp, dir);
    assertGeometricInvariants(comp, lay, dir, "network-simplex-feeder");
    // Optimal Network Simplex places S-1 at rank(M-8) - 1 = 7 and S-0 at rank 6 (zero span>1 dummies!)
    const rS0 = lay.nodePositions.get("S-0").rank;
    const rS1 = lay.nodePositions.get("S-1").rank;
    const rM8 = lay.nodePositions.get("M-8").rank;
    assert.equal(rM8 - rS1, 1, `S-1 must sit immediately before M-8 (got ${rS1} vs ${rM8})`);
    assert.equal(rS1 - rS0, 1, `S-0 must sit immediately before S-1 (got ${rS0} vs ${rS1})`);

    // Brandes-Köpf + spine snap keeps 1-to-1 chain M-0..M-6 strictly aligned along cross axis
    const centers = ["M-0", "M-1", "M-2", "M-3", "M-4", "M-5", "M-6"].map((id) => {
      const p = lay.nodePositions.get(id);
      return dir === "TB" ? (p.x + p.w / 2) : (p.y + p.h / 2);
    });
    const maxSpread = Math.max(...centers) - Math.min(...centers);
    assert(maxSpread < 1.5, `${dir}: 1-to-1 spine M-0..M-6 must align straight (spread=${maxSpread.toFixed(2)}px)`);
  }
}

// 2. Multi-start crossing minimization + zero card piercing on tangled multi-layer cross-branch graph (incl. >24 wide layer)
{
  const nodes = [];
  // Build a planar-untanglable 3-layer graph deliberately scrambled by ID/priority order
  const pairs = [
    ["TOP-1", "BOT-6"], ["TOP-2", "BOT-5"], ["TOP-3", "BOT-4"],
    ["TOP-4", "BOT-3"], ["TOP-5", "BOT-2"], ["TOP-6", "BOT-1"],
  ];
  nodes.push(mk("ROOT", "ready", []));
  for (let i = 1; i <= 6; i++) {
    nodes.push(mk(`TOP-${i}`, "pending", ["ROOT"], { prioNum: 10 + i }));
    nodes.push(mk(`MID-${i}`, "pending", [`TOP-${i}`], { prioNum: 50 - i }));
    nodes.push(mk(`BOT-${i}`, "pending", [`MID-${7 - i}`], { prioNum: 10 + i }));
  }
  // Add a long-span edge from ROOT straight to SINK spanning all 4 intermediate layers
  nodes.push(mk("SINK", "pending", ["ROOT", "BOT-1", "BOT-2", "BOT-3", "BOT-4", "BOT-5", "BOT-6"]));

  const comp = dag._computeGraphModel(nodes, { scopeMode: "open" }).components[0];
  for (const dir of ["TB", "LR"]) {
    const lay1 = dag._layoutComponent(comp, dir);
    const lay2 = dag._layoutComponent(comp, dir);
    assertGeometricInvariants(comp, lay1, dir, "tangled-untangle");
    // Determinism check
    for (const [id, p1] of lay1.nodePositions.entries()) {
      const p2 = lay2.nodePositions.get(id);
      assert.equal(p1.x, p2.x);
      assert.equal(p1.y, p2.y);
    }
    // Untangled lanes should have 0 segment crossings between TOP->MID and MID->BOT
    const topOrder = [1,2,3,4,5,6].map((i) => ({
      i, c: dir === "TB" ? lay1.nodePositions.get(`TOP-${i}`).x : lay1.nodePositions.get(`TOP-${i}`).y
    })).sort((a, b) => a.c - b.c).map((o) => o.i);
    const midOrder = [1,2,3,4,5,6].map((i) => ({
      i, c: dir === "TB" ? lay1.nodePositions.get(`MID-${i}`).x : lay1.nodePositions.get(`MID-${i}`).y
    })).sort((a, b) => a.c - b.c).map((o) => o.i);
    assert.deepEqual(topOrder, midOrder, `${dir}: TOP and MID orders must untangle to zero crossings`);

    // Redundant edge toggle stability: removing redundantEdges produces bit-identical node positions
    const withoutRed = { ...comp, redundantEdges: [] };
    const layNoRed = dag._layoutComponent(withoutRed, dir);
    for (const [id, p1] of lay1.nodePositions.entries()) {
      const pNo = layNoRed.nodePositions.get(id);
      assert.equal(p1.x, pNo.x, "redundant edges must not affect node X");
      assert.equal(p1.y, pNo.y, "redundant edges must not affect node Y");
    }
  }
}

// 3. High-fanout pure-leaf sub-grid packing: compacts wide fan-out, shares bus, preserves parked flank & 0 piercing
{
  const nodes = [
    mk("HUB-ROOT", "ready", []),
    mk("HUB", "claimed", ["HUB-ROOT"]),
    mk("DOWN-BRANCH", "pending", ["HUB"]),
    mk("DOWN-TAIL", "pending", ["DOWN-BRANCH"]),
  ];
  for (let i = 1; i <= 10; i++) {
    nodes.push(mk(`LEAF-${String(i).padStart(2, "0")}`, "pending", ["HUB"], { prioNum: 20 + i }));
  }
  for (let i = 1; i <= 5; i++) {
    nodes.push(mk(`PARK-${i}`, "blocked", ["HUB"], { bucket: "parked", prioNum: 80 + i }));
  }
  const comp = dag._computeGraphModel(nodes, { scopeMode: "open" }).components[0];

  // TB: 16 children flat would require >= 16 * 272 = 4352px; sub-grid packing must compress width well below 2400px
  const layTB = dag._layoutComponent(comp, "TB");
  assertGeometricInvariants(comp, layTB, "TB", "high-fanout-leaf-pack");
  assert(layTB.width < 2200, `TB packed leaf cluster width must be compact (<2200px, got ${Math.round(layTB.width)}px)`);

  // Verify packed leaves occupy multiple rows (distinct Y values)
  const leafYs = new Set();
  for (let i = 1; i <= 10; i++) leafYs.add(Math.round(layTB.nodePositions.get(`LEAF-${String(i).padStart(2, "0")}`).y));
  assert(leafYs.size >= 3, `10 packed pure leaves in TB should span >= 3 rows, got ${leafYs.size}`);

  // Verify parked leaves stay strictly right of non-parked children in TB
  const maxActiveX = Math.max(
    layTB.nodePositions.get("DOWN-BRANCH").x,
    ...[1,2,3,4,5,6,7,8,9,10].map((i) => layTB.nodePositions.get(`LEAF-${String(i).padStart(2, "0")}`).x)
  );
  const minParkedX = Math.min(...[1,2,3,4,5].map((i) => layTB.nodePositions.get(`PARK-${i}`).x));
  assert(maxActiveX < minParkedX, `Parked leaf cluster (${minParkedX}) must stay right of active siblings (${maxActiveX})`);

  // Verify shared orthogonal bus track for HUB's outgoing edges in TB
  const hubTracks = new Set();
  for (const e of layTB.coreEdges) {
    if (e.from !== "HUB") continue;
    // First bend point (index 1) holds the channel bus Y when edge bends horizontally
    if (e.points.length >= 4) hubTracks.add(Math.round(e.points[1].y * 10) / 10);
  }
  assert.equal(hubTracks.size, 1, `All bent outgoing edges from HUB must share one bus track, got ${[...hubTracks]}`);

  // LR: symmetric compact packing + zero piercing
  const layLR = dag._layoutComponent(comp, "LR");
  assertGeometricInvariants(comp, layLR, "LR", "high-fanout-leaf-pack");
  assert(layLR.height < 1400, `LR packed leaf cluster height must be compact (<1400px, got ${Math.round(layLR.height)}px)`);
}

console.log("ALL_UI179_LAYOUT_CHECKS_PASSED");
"""
    proc = subprocess.run([node_bin, "-e", script, str(dag_js_path)], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"UI-179 layout tests failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "ALL_UI179_LAYOUT_CHECKS_PASSED" in proc.stdout


def test_dag_scope_focus_aria_pressed_and_desktop_fit_all_unclamped() -> None:
    """UI-220 (Fixes 6 & 7): DAG scope aria-pressed + keyboard focus preservation, desktop Fit All unclamped & smooth + zoom."""
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("Node.js unavailable")
    dag_js_path = Path(__file__).resolve().parents[1] / "src/dcp/server/ui/assets/dag.js"
    script = r"""
const fs = require("node:fs");
const assert = require("node:assert/strict");

class FakeEl {
  constructor(tag, id = "") {
    this.tagName = tag.toUpperCase();
    this.id = id;
    this.children = [];
    this.parentElement = null;
    this.dataset = {};
    this.attributes = {};
    this.listeners = new Map();
    this._text = "";
    this.open = false;
    this.hidden = false;
    this.value = "";
    this.style = {};
    const classes = new Set();
    this._classes = classes;
    this.classList = {
      add: (...ns) => ns.forEach((n) => n && classes.add(n)),
      remove: (...ns) => ns.forEach((n) => classes.delete(n)),
      toggle: (n, on) => (on === undefined ? (classes.has(n) ? classes.delete(n) : classes.add(n)) : (on ? classes.add(n) : classes.delete(n))),
      contains: (n) => classes.has(n),
    };
  }
  get className() { return [...this._classes].join(" "); }
  set className(s) { this._classes.clear(); for (const n of String(s || "").split(/\s+/)) if (n) this._classes.add(n); }
  set textContent(t) { this._text = String(t ?? ""); this.children = []; }
  get textContent() { return (this._text || "") + this.children.map((c) => c.textContent || "").join(""); }
  append(...els) {
    for (const el of els) {
      if (el instanceof FakeEl) { el.parentElement = this; this.children.push(el); }
      else if (el !== null && el !== undefined) { this._text = (this._text || "") + String(el); }
    }
  }
  appendChild(el) { this.append(el); return el; }
  prepend(...els) {
    for (const el of [...els].reverse()) {
      if (el instanceof FakeEl) { el.parentElement = this; this.children.unshift(el); }
    }
  }
  remove() {
    if (!this.parentElement) return;
    const idx = this.parentElement.children.indexOf(this);
    if (idx >= 0) this.parentElement.children.splice(idx, 1);
    this.parentElement = null;
  }
  contains(node) {
    let cur = node;
    while (cur) {
      if (cur === this) return true;
      cur = cur.parentElement;
    }
    return false;
  }
  setAttribute(k, v) {
    this.attributes[k] = String(v);
    if (k === "class") this.className = v;
    if (k.startsWith("data-")) {
      const camel = k.slice(5).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase());
      this.dataset[camel] = String(v);
    }
  }
  getAttribute(k) {
    if (k in this.attributes) return this.attributes[k];
    if (k.startsWith("data-")) {
      const camel = k.slice(5).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase());
      if (camel in this.dataset) return this.dataset[camel];
    }
    return null;
  }
  removeAttribute(k) { delete this.attributes[k]; }
  addEventListener(type, fn) {
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(fn);
  }
  dispatchClick() {
    for (const fn of (this.listeners.get("click") || [])) {
      fn({ target: this, preventDefault() {}, stopPropagation() {} });
    }
  }
  focus() { global.document.activeElement = this; }
  getBoundingClientRect() {
    if (this._rect) return this._rect;
    return { left: 0, right: 600, top: 0, bottom: 500, width: 600, height: 500 };
  }
  closest(sel) {
    let cur = this;
    while (cur) {
      if (sel === "#mobile-dag" && cur.id === "mobile-dag") return cur;
      cur = cur.parentElement;
    }
    return null;
  }
  *descendants() {
    for (const c of this.children) {
      if (c instanceof FakeEl) { yield c; yield* c.descendants(); }
    }
  }
  querySelectorAll(sel) {
    if (sel.startsWith(".")) return [...this.descendants()].filter((e) => e.classList.contains(sel.slice(1)));
    const attrM = /^\[([^=\]]+)(?:="([^"]*)")?\]$/.exec(sel);
    if (attrM) {
      return [...this.descendants()].filter((e) => {
        const val = e.getAttribute(attrM[1]);
        return attrM[2] === undefined ? val !== null : val === attrM[2];
      });
    }
    return [];
  }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
}

global.window = global;
global.innerWidth = 1280;
global.addEventListener = () => {};
global.removeEventListener = () => {};
global.requestAnimationFrame = (fn) => fn();
global.ResizeObserver = class { observe() {} disconnect() {} };
global.CSS = { escape: (s) => s };

const searchInput = new FakeEl("input", "task-search");
const body = Object.assign(new FakeEl("body"), { dataset: { activeProject: "demo", view: "tasks" } });
const byId = new Map([["task-search", searchInput]]);
global.document = {
  documentElement: new FakeEl("html"),
  body,
  activeElement: null,
  getElementById: (id) => byId.get(id) || null,
  createElement: (tag) => new FakeEl(tag),
  createElementNS: (_ns, tag) => new FakeEl(tag),
  addEventListener: () => {},
  querySelector: () => null,
  querySelectorAll: () => [],
};

eval(fs.readFileSync(process.argv[1].replace(/dag\.js$/, "time.js"), "utf8"));
eval(fs.readFileSync(process.argv[1].replace(/dag\.js$/, "dag_view.js"), "utf8"));
eval(fs.readFileSync(process.argv[1], "utf8"));
const dag = global.__DCP_DAG__;
assert(dag && typeof dag.createController === "function");

// Build a wide graph: 18 two-node components + 1 completed upstream dep so world width >> 4000px in 600px viewport
const cards = [];
function addCard(id, state, deps, bucket) {
  const el = new FakeEl("article");
  el.classList.add("task-card");
  el.dataset = {
    taskId: id,
    idText: id,
    title: "Task " + id,
    state,
    statusBucket: bucket || (state === "done" ? "done" : "ready"),
    bucketLabel: state === "done" ? "已完成" : "待开发",
    bucketCls: state === "done" ? "st-done" : "st-ready",
    prio: "P2",
    prioCls: "prio-p2",
    prioNum: "60",
    scope: "other",
    depends: JSON.stringify(deps),
    search: id.toLowerCase(),
    rework: "0",
    isRework: "0",
    isTerminal: state === "done" ? "1" : "0",
  };
  cards.push(el);
}
addCard("DONE-PRE", "done", [], "done");
for (let i = 1; i <= 18; i++) {
  const a = `C${i}-A`;
  const b = `C${i}-B`;
  addCard(a, "ready", i === 1 ? ["DONE-PRE"] : [], "ready");
  addCard(b, "pending", [a], "pending");
}

const mount = new FakeEl("section", "dag-board");
const ctrl = dag.createController({
  container: mount,
  cards,
  onSelect: () => {},
  onClearSelection: () => {},
});
ctrl.render({ view: "tasks", isSubFiltering: false, statusVal: "all", matchedIds: null, searchQuery: "" });

// ── Fix 6: aria-pressed & keyboard focus preservation on scope buttons ──
const getScopeBtns = () => mount.querySelectorAll("[data-dag-scope]");
let scopeBtns = getScopeBtns();
assert.equal(scopeBtns.length, 3);
assert.equal(scopeBtns.find((b) => b.dataset.dagScope === "open").getAttribute("aria-pressed"), "true");
assert.equal(scopeBtns.find((b) => b.dataset.dagScope === "open_deps").getAttribute("aria-pressed"), "false");
assert.equal(scopeBtns.find((b) => b.dataset.dagScope === "all").getAttribute("aria-pressed"), "false");

// Focus "open_deps" and activate it -> toolbar rebuilds, focus MUST stay on new "open_deps" button with aria-pressed="true"
const openDepsBefore = scopeBtns.find((b) => b.dataset.dagScope === "open_deps");
openDepsBefore.focus();
assert.equal(document.activeElement, openDepsBefore);
openDepsBefore.dispatchClick();

scopeBtns = getScopeBtns();
const openDepsAfter = scopeBtns.find((b) => b.dataset.dagScope === "open_deps");
assert.notEqual(openDepsAfter, openDepsBefore, "renderToolbar rebuilt the button DOM node");
assert.equal(document.activeElement, openDepsAfter, "Focus must be restored to newly rendered [data-dag-scope] button");
assert.equal(openDepsAfter.getAttribute("aria-pressed"), "true");
assert.equal(scopeBtns.find((b) => b.dataset.dagScope === "open").getAttribute("aria-pressed"), "false");
assert.equal(scopeBtns.find((b) => b.dataset.dagScope === "all").getAttribute("aria-pressed"), "false");

// Must NOT steal focus when search input is focused
searchInput.focus();
ctrl.render({ view: "tasks", isSubFiltering: false, statusVal: "all", matchedIds: null, searchQuery: "" });
assert.equal(document.activeElement, searchInput, "renderToolbar must not steal focus from search input");

// Must NOT steal focus when a graph node is focused
const firstNode = mount.querySelector(".dag-node");
assert(firstNode, "Expected rendered .dag-node");
firstNode.focus();
ctrl.render({ view: "tasks", isSubFiltering: false, statusVal: "all", matchedIds: null, searchQuery: "" });
assert.equal(document.activeElement, firstNode, "renderToolbar must not steal focus from graph node");

// ── Fix 7: Desktop Fit All unclamped below 0.2 + continuous + zoom + 100% reset ──
// Initial load keeps readable scale (>= 0.76)
const initPose = ctrl.cameraPose();
assert(initPose.scale >= 0.76, `Initial desktop scale must remain readable (>=0.76), got ${initPose.scale}`);

// Verify world is genuinely wider than 5x viewport (so fit scale < 0.2)
const svgEl = mount.querySelector(".dag-svg");
assert(svgEl, "Expected .dag-svg");
const fitBtn = [...mount.descendants()].find((el) => el.tagName === "BUTTON" && el.textContent === "适配全图");
assert(fitBtn, "Expected desktop 适配全图 button");
fitBtn.dispatchClick();

const fitPose = ctrl.cameraPose();
assert(fitPose.scale > 0 && fitPose.scale < 0.2, `Wide graph Fit All must not clamp at 0.2 (got ${fitPose.scale})`);

// Zoom in with "+" from below 0.2 must zoom smoothly upward (fitPose.scale * 1.22), NOT jump discontinuously to 0.2
const zoomInBtn = [...mount.descendants()].find((el) => el.tagName === "BUTTON" && el.textContent === "+");
assert(zoomInBtn, "Expected + zoom button");
zoomInBtn.dispatchClick();
const step1Pose = ctrl.cameraPose();
const expectedStep1 = fitPose.scale * 1.22;
assert(
  Math.abs(step1Pose.scale - expectedStep1) < 1e-4,
  `+ zoom from ${fitPose.scale} should advance smoothly to ${expectedStep1}, got ${step1Pose.scale}`
);
assert(step1Pose.scale > fitPose.scale, "+ zoom must increase scale monotonically");
if (expectedStep1 < 0.2) {
  assert(step1Pose.scale < 0.2, "Must not jump discontinuously to 0.2 when fitScale * 1.22 < 0.2");
}

// Trackpad pinch wheel zoom from scale < 0.2 also stays smooth without jumping to 0.2
const pinchUp = dag._computeWheelAction({ ctrlKey: true, deltaMode: 0, deltaX: 0, deltaY: -10 }, 0.12);
assert.equal(pinchUp.kind, "zoom");
assert(pinchUp.nextScale > 0.12 && pinchUp.nextScale < 0.2, `Pinch from 0.12 must stay smooth (<0.2), got ${pinchUp.nextScale}`);

// 100% reset button still resets cleanly to 1.0
const resetBtn = mount.querySelector(".dag-zoom-val");
assert(resetBtn, "Expected .dag-zoom-val reset button");
resetBtn.dispatchClick();
assert(Math.abs(ctrl.cameraPose().scale - 1.0) < 1e-4, `100% reset must restore scale=1.0, got ${ctrl.cameraPose().scale}`);

console.log("ALL_UI220_DAG_CHECKS_PASSED");
"""
    proc = subprocess.run([node_bin, "-e", script, str(dag_js_path)], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"UI-220 DAG UX tests failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "ALL_UI220_DAG_CHECKS_PASSED" in proc.stdout





