// Runs synchronously before the first stylesheet, while the body is still absent.
(function () {
  "use strict";
  const root = document.documentElement;
  let theme = "system";
  try {
    const saved = localStorage.getItem("dcp_ui_theme");
    if (saved === "light" || saved === "dark") theme = saved;
  } catch (_) {} // Storage may be disabled.
  root.dataset.theme = theme;
  root.dataset.systemScheme = window.matchMedia?.("(prefers-color-scheme: dark)")?.matches ? "dark" : "light";

  // Reserve the desktop panes before the parser reaches the task rows. No-JS
  // clients and failed bundles retain the server-rendered, usable list.
  const project = root.dataset.workspace;
  const width = window.innerWidth;
  if (!project || !Number.isFinite(width) || width < 960) return;
  const params = new URLSearchParams(window.location.search);
  function read(key) {
    try { return localStorage.getItem(key); } catch (_) { return null; }
  }
  const hasTaskParams = ["task", "group_by", "group", "layout", "state", "filter", "scope", "q", "milestone"]
    .some(key => params.has(key));
  const view = params.get("view") || (!hasTaskParams && read("dcp_ui_view:" + project)) || "tasks";
  const requested = (params.get("layout") || "").trim().toLowerCase();
  const layout = ["board", "list", "dag"].includes(requested) ? requested : read("dcp_ui_layout_v2");
  const taskView = view === "tasks" || view === "goal";
  const mode = !taskView || root.dataset.grouping !== "status" ? "list" :
    (layout === "list" || layout === "dag" ? layout : "board");
  const sidebar = Number(read("dcp_ui_sidebar_w_v1"));
  const left = sidebar > 0 && Number.isFinite(sidebar) ? Math.min(340, Math.max(180, Math.round(sidebar))) : 224;
  root.style.setProperty("--sidebar-w", left + "px");
  let selected = params.get("task");
  if (!selected && view !== "compound") {
    try {
      const saved = JSON.parse(sessionStorage.getItem("dcp_ui_restore_inspector:" + project));
      if (saved?.tid && Date.now() - saved.at < 15000) selected = saved.tid;
    } catch (_) {}
  }
  if (selected && width >= (mode === "board" ? 1680 : 1320)) {
    const right = Number(read("dcp_ui_inspector_w_v1"));
    if (right > 0 && Number.isFinite(right)) {
      const value = Math.max(320, Math.min(Math.round(right), 860, Math.floor(width * 0.68), width - left - 360));
      root.style.setProperty("--inspector-w", value + "px");
    }
    root.dataset.bootSplit = "1";
  }
  const filtered = ["q", "state", "filter", "scope"].some(key => params.get(key));
  root.dataset.bootLayout = !taskView ? "other" : mode === "list" && filtered ? "filtered" : mode;
  function release() {
    delete root.dataset.bootLayout;
    if (!root.dataset.graphPending) delete root.dataset.bootSplit;
  }
  document.addEventListener("DOMContentLoaded", release, { once: true });
  window.setTimeout(() => {
    delete root.dataset.graphPending;
    release();
  }, 5000);
})();
