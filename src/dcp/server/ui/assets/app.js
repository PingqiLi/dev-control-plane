(function () {
  "use strict";

  document.documentElement.classList.add("js-ready");
  globalThis.DcpSessionLinks?.hydrate(document);

  // Hydrate CSP-safe data-pct progress bar widths (zero inline style attributes in HTML)
  for (const seg of document.querySelectorAll("[data-pct]")) {
    const pct = Math.max(0, Math.min(100, Number(seg.dataset.pct) || 0));
    seg.style.width = pct + "%";
  }

  const toast = document.getElementById("status-toast");
  function showToast(msg, isErr) {
    if (!toast) return;
    toast.textContent = msg;
    toast.classList.toggle("error", !!isErr);
  }

  async function requestJson(method, url, payload) {
    const resp = await fetch(url, {
      method,
      headers: { "Content-Type": "application/json" },
      body: method === "GET" ? undefined : JSON.stringify(payload || {})
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      const error = new Error(data.message || data.error || ("HTTP " + resp.status));
      error.status = resp.status;
      throw error;
    }
    return data;
  }

  async function postJson(url, payload) {
    return requestJson("POST", url, payload);
  }

  async function patchJson(url, payload) {
    return requestJson("PATCH", url, payload);
  }

  // Close popovers on outside click
  const topbarMenu = document.getElementById("topbar-menu");
  const sbMoreMenu = document.getElementById("sb-more-menu");
  const filterPopover = document.getElementById("filter-popover");
  const filterTrigger = document.getElementById("filter-trigger");
  const filterActiveCountEl = document.getElementById("filter-active-count");
  document.addEventListener("click", (e) => {
    if (topbarMenu && topbarMenu.open && !topbarMenu.contains(e.target)) topbarMenu.open = false;
    if (sbMoreMenu && sbMoreMenu.open && !sbMoreMenu.contains(e.target)) sbMoreMenu.open = false;
    if (filterPopover && filterPopover.open && window.innerWidth >= 960 && !filterPopover.contains(e.target)) {
      filterPopover.open = false;
    }
  });

  // A board refresh also replaces unrelated decision forms. Restore edited
  // controls only when the same task and decision version are still on screen.
  const draftKey = "dcp:decision-drafts:" + document.body.dataset.activeProject;
  function decisionDrafts(restore) {
    try {
      const drafts = restore ? JSON.parse(sessionStorage.getItem(draftKey) || "{}") : {};
      if (restore) sessionStorage.removeItem(draftKey);
      for (const card of document.querySelectorAll(".attention-item[data-attention-task]")) {
        const {attentionTask, decisionId, expectedUpdatedAt} = card.dataset;
        if (!expectedUpdatedAt) continue;
        const key = JSON.stringify([attentionTask, decisionId, expectedUpdatedAt]);
        const controls = card.querySelectorAll("input, textarea");
        controls.forEach((control, index) => {
          const choice = control.type === "radio" || control.type === "checkbox";
          const prop = choice ? "checked" : "value";
          if (restore) {
            const saved = drafts[key]?.[index];
            if (saved !== undefined) {
              control[prop] = saved;
              control.dispatchEvent(new Event(choice ? "change" : "input"));
            }
          } else if (control[prop] !== control[choice ? "defaultChecked" : "defaultValue"]) {
            (drafts[key] ||= {})[index] = control[prop];
          }
        });
      }
      if (!restore) sessionStorage.setItem(draftKey, JSON.stringify(drafts));
    } catch (_) {} // Storage may be unavailable in a private browsing session.
  }

  let reloadTimer;
  let pendingReloadAfterDialog = false;

  function hasBlockingModalDialogOpen() {
    if (typeof document.querySelectorAll !== "function") return false;
    return Array.from(document.querySelectorAll("dialog[open]")).some(
      (d) => Boolean(d && d.open) && d.id !== "mobile-dag"
    );
  }

  function reloadBoardPreservingDag() {
    if (typeof dagController !== "undefined" && dagController) {
      if (mobileDag?.open && !mobileSheet.hidden) {
        const camera = { taskId: mobileSheet.dataset.taskId, ...(dagController?.cameraPose?.() || {}) };
        const url = new URL(window.location.href);
        url.searchParams.set("task", camera.taskId);
        window.history.replaceState({ ...window.history.state, mobileCamera: camera }, "", url);
      }
      if (typeof dagController.saveCameraState === "function") {
        dagController.saveCameraState();
      } else if (typeof dagController.saveMobileCamera === "function") {
        dagController.saveMobileCamera();
      }
    }
    if (
      typeof selectedTaskId !== "undefined" &&
      selectedTaskId &&
      document.body?.dataset?.inspectorOpen === "1"
    ) {
      try {
        const pidKey = document.body?.dataset?.activeProject || "";
        sessionStorage.setItem(
          "dcp_ui_restore_inspector:" + pidKey,
          JSON.stringify({ tid: selectedTaskId, at: Date.now() })
        );
      } catch (_) {}
    }
    decisionDrafts(false);
    window.location.reload();
  }

  function scheduleReload(delay) {
    clearTimeout(reloadTimer);
    reloadTimer = setTimeout(() => {
      reloadTimer = null;
      if (hasBlockingModalDialogOpen()) pendingReloadAfterDialog = true;
      else reloadBoardPreservingDag();
    }, delay);
  }
  for (const dialog of document.querySelectorAll("dialog")) {
    if (dialog.id === "mobile-dag") continue;
    new MutationObserver(() => {
      if (dialog.open && reloadTimer) {
        clearTimeout(reloadTimer);
        reloadTimer = null;
        pendingReloadAfterDialog = true;
      } else if (pendingReloadAfterDialog && !hasBlockingModalDialogOpen()) {
        pendingReloadAfterDialog = false;
        scheduleReload(0);
      }
    }).observe(dialog, {attributes: true, attributeFilter: ["open"]});
  }

  // Keep sidebar, header, nudge, and attention banner counts 100% consistent
  const boardStaleBannerEl = typeof document.getElementById === "function"
    ? document.getElementById("board-stale-banner")
    : null;
  const boardStaleDismissBtn = typeof document.getElementById === "function"
    ? document.getElementById("btn-board-stale-dismiss")
    : null;
  const initialBoardRevision = (document.body?.dataset?.boardRevision || "").trim();
  const BOARD_POLL_INTERVAL_MS = 5000;
  const BOARD_POLL_MIN_GAP_MS = 1200;
  let boardVersionChecking = false;
  let forcedBoardCheckPending = false;
  let liveStateSyncing = false;
  let liveSyncSequence = 0;
  let lastBoardVersionCheckAt = 0;
  let currentBoardRevision = initialBoardRevision;
  let latestObservedBoardRevision = initialBoardRevision;
  let ssrDomStaleRevision = "";
  let dismissedBoardRevision = "";
  let lastSuccessfulSync = document.body.dataset.renderedAt
    ? new Date(Number(document.body.dataset.renderedAt) * 1000) : null;
  let dagSyncMode = "live";
  let dagSyncLabel = "实时同步" + (lastSuccessfulSync ? " · 最近成功 " + lastSuccessfulSync.toLocaleTimeString() : "");

  function setDagSync(mode, message) {
    if (mode === "live") lastSuccessfulSync = new Date();
    dagSyncMode = mode;
    const time = lastSuccessfulSync?.toLocaleTimeString();
    dagSyncLabel = message + (time ? " · 最近成功 " + time : " · 尚无成功记录");
    dagController?.setLiveSyncState?.(mode, dagSyncLabel);
  }
  function getOpenAttentionCount() {
    return document.querySelectorAll("#attention-section .attention-item:not(.is-resolved)").length;
  }
  function getOpenBlockedHeadsCount() {
    return document.querySelectorAll("#blocked-heads-section .blocked-head-card:not(.is-resolved)").length;
  }
  function getOpenManualCount() {
    return document.querySelectorAll('.task-card[data-status-bucket="manual_acceptance"]:not([data-resolved="1"])').length;
  }
  function syncProjectCounts(inbox, open) {
    for (const badge of document.querySelectorAll("[data-project-count]")) {
      if (open !== undefined) badge.dataset.openCount = String(open);
      if (Number(badge.dataset.projectCount) === inbox && (inbox || open === undefined)) continue;
      badge.dataset.projectCount = String(inbox);
      badge.className = inbox ? "sb-proj-alert" : (badge.closest(".proj-tab") ? "proj-tab-cnt" : "sb-badge");
      badge.textContent = inbox ? inbox + " 待办" : badge.dataset.openCount;
      badge.title = inbox ? inbox + " 项待处理" : badge.dataset.openCount + " 项未完成";
    }
  }
  function syncInboxCounts() {
    const openAtt = getOpenAttentionCount();
    const openBlockedHeads = getOpenBlockedHeadsCount();
    const openManual = getOpenManualCount();
    const totalInbox = openAtt + openBlockedHeads + openManual;
    syncProjectCounts(totalInbox);
    document.body.dataset.attentionCount = String(openAtt);
    document.body.dataset.blockedHeadsCount = String(openBlockedHeads);
    document.body.dataset.manualCount = String(openManual);

    const countEl = document.getElementById("attention-remaining-count");
    if (countEl) countEl.textContent = String(openAtt);
    const headsCountEl = document.getElementById("blocked-heads-remaining-count");
    if (headsCountEl) headsCountEl.textContent = String(openBlockedHeads);

    const sbInboxBadge = document.getElementById("sidebar-inbox-count");
    if (sbInboxBadge) {
      sbInboxBadge.textContent = String(totalInbox);
      sbInboxBadge.classList.toggle("sb-badge-warn", totalInbox > 0);
    }

    const nudgeCountEl = document.getElementById("nudge-inbox-count");
    const nudgeLocalWrap = document.getElementById("nudge-local-wrap");
    const inboxNudge = document.getElementById("inbox-nudge");
    if (nudgeCountEl) nudgeCountEl.textContent = String(totalInbox);
    if (nudgeLocalWrap) {
      nudgeLocalWrap.classList.toggle("hidden", totalInbox === 0);
      const detail = nudgeLocalWrap.querySelector(".muted");
      const ops = document.querySelectorAll(".attention-op:not(.is-resolved)").length;
      const bits = [
        [openAtt - ops, "项需决策"],
        [ops, "项需核实"],
        [openBlockedHeads, "条主线阻塞"],
        [openManual, "项待实跑/人工验收"],
      ];
      if (detail) detail.textContent = totalInbox ? "（" + bits.filter(([n]) => n).map(([n, label]) => n + label).join(" · ") + "）" : "";
    }
    if (inboxNudge) {
      const otherAttn = Number(document.body.dataset.otherAttentionCount || "0") || 0;
      inboxNudge.classList.toggle("hidden", totalInbox === 0 && otherAttn === 0);
    }
  }

  const RECENT_FOCUS_TTL_MS = 90000;
  function recentFocusKey() {
    return "dcp_ui_recent_focus:" + (document.body?.dataset?.activeProject || "");
  }
  function recordRecentFocus(tid, meta) {
    const cleanTid = String(tid || "").trim();
    if (!cleanTid) return;
    try {
      sessionStorage.setItem(
        recentFocusKey(),
        JSON.stringify({
          tid: cleanTid,
          at: Date.now(),
          reason: (meta && meta.reason) ? String(meta.reason) : "",
        })
      );
    } catch (_) {}
  }
  function peekRecentFocus() {
    try {
      const raw = sessionStorage.getItem(recentFocusKey());
      if (!raw) return null;
      const parsed = JSON.parse(raw);
      if (!parsed || !parsed.tid || Date.now() - Number(parsed.at || 0) > RECENT_FOCUS_TTL_MS) {
        sessionStorage.removeItem(recentFocusKey());
        return null;
      }
      return String(parsed.tid);
    } catch (_) {
      return null;
    }
  }
  function clearRecentFocus() {
    try { sessionStorage.removeItem(recentFocusKey()); } catch (_) {}
  }

  function invalidateTaskDetail(card) {
    const detail = card?.querySelector("details.task-details");
    if (detail) {
      delete detail.dataset.loaded;
      detail.dataset.revision = String(Number(detail.dataset.revision || 0) + 1);
      detail.dataset.lazyDetail = "1";
    }
  }

  // Show the receipt immediately while refreshing the server-rendered task groups.
  function resolveAttentionCard(card, tid, badgeText, noteText, focusTid) {
    if (!card) return;
    card.classList.add("is-resolved");
    card.removeAttribute("id");
    invalidateTaskDetail(findTaskCard(tid));
    card.textContent = "";
    const row = document.createElement("div");
    row.className = "resolved-row";
    const icon = document.createElement("span");
    icon.textContent = "✓";
    const code = document.createElement("code");
    code.className = "tid";
    code.textContent = tid;
    const msg = document.createElement("span");
    msg.textContent = badgeText;
    row.append(icon, code, msg);
    if (noteText) {
      const noteSpan = document.createElement("span");
      noteSpan.className = "resolved-note";
      noteSpan.textContent = "· " + noteText;
      row.append(noteSpan);
    }
    const targetTid = String(focusTid || tid || "").trim();
    if (targetTid) {
      const dagBtn = document.createElement("button");
      dagBtn.type = "button";
      dagBtn.className = "btn btn-subtle btn-xs resolved-dag-link";
      dagBtn.textContent = "在依赖图中定位 →";
      dagBtn.addEventListener("click", () => {
        clearTimeout(reloadTimer);
        reloadTimer = null;
        recordRecentFocus(targetTid, { reason: "jump_from_receipt" });
        const url = new URL(window.location.href);
        url.searchParams.set("view", "tasks");
        url.searchParams.set("layout", "dag");
        url.searchParams.set("task", targetTid);
        url.hash = "";
        window.location.assign(url.toString());
      });
      row.append(dagBtn);
    }
    card.append(row);

    const openCards = Array.from(document.querySelectorAll("#attention-section .attention-item:not(.is-resolved)"));
    syncInboxCounts();
    if (typeof applyFilters === "function") applyFilters();

    const refreshBtn = document.getElementById("btn-attention-refresh");
    refreshBtn?.classList.remove("hidden");
    if (openCards.length > 0) {
      openCards[0].scrollIntoView({ behavior: "smooth", block: "nearest" });
    }
  }

  document.getElementById("btn-attention-refresh")?.addEventListener("click", () => reloadBoardPreservingDag());

  function decisionVersion(source) {
    const version = {};
    const id = source?.dataset.decisionId;
    const updatedAt = source?.dataset.expectedUpdatedAt;
    if (id) version.decision_id = id;
    if (updatedAt && Number.isFinite(Number(updatedAt))) version.expected_updated_at = Number(updatedAt);
    return version;
  }

  function showSettlement(card, tid, result, preview = "") {
    const states = {
      ready: "待开发", blocked: "等待外部条件", awaiting_acceptance: "待验收",
      done: "任务已完成", pending: "等待依赖", escalated: "需你决策",
      claimed: "执行中", verifying: "验证中", cancelled: "已取消"
    };
    const state = result.task?.state;
    const isReworkRequeue = state === "ready" && !!(result.task?.rework_priority || result.task?.context?.rework_priority) && !result.followup_task?.task_id;
    const primaryLabel = isReworkRequeue ? "原任务已放回待返工" : (states[state] || state || "操作已提交");
    const parts = [primaryLabel];
    if (result.followup_task?.task_id) parts.push("已创建跟踪任务 " + result.followup_task.task_id);
    if (result.pre_land_split_override) parts.push("已授权合入后自动拆 P2");
    if (result.locked_rework_findings_count) parts.push("已锁定缺陷 " + result.locked_rework_findings_count + " 项");
    if (result.unblocked?.length) parts.push("已解除阻塞：" + result.unblocked.join("、"));
    const message = parts.join(" · ");
    const focusTid = result.followup_task?.task_id || tid;
    if (typeof recordRecentFocus === "function") {
      recordRecentFocus(focusTid, { reason: isReworkRequeue ? "rework_decision" : "decision" });
    }
    if (state && state !== "escalated") resolveAttentionCard(card, tid, message, preview, focusTid);
    showToast(tid + " · " + message, false);

    scheduleReload(800);
  }

  function refreshOnConflict(err, dialog) {
    if (err.status !== 409) return false;
    dialog?.close();
    showToast("任务状态或决策版本发生冲突，正在刷新看板。" + err.message, true);

    scheduleReload(1800);
    return true;
  }

  // Live answered-question counter inside multi-question cards
  function updateQuestionProgress(form) {
    const badge = form?.closest(".attention-item")?.querySelector(".js-q-progress");
    if (!badge) return;
    const fsets = Array.from(form.querySelectorAll(".decision-q"));
    let answered = 0;
    for (const fs of fsets) {
      const hasSel = fs.querySelector(".opt-input:checked") !== null;
      const hasTxt = (fs.querySelector(".q-custom-input")?.value || "").trim().length > 0;
      if (hasSel || hasTxt) answered += 1;
    }
    badge.textContent = `已答 ${answered}/${fsets.length} 问`;
  }

  const DECISION_ACTION_LABELS = {
    approve_and_unblock: "批准并解除阻塞",
    cancel_task: "放弃并取消任务",
    accept_and_split_followup: "验收通过主单并拆 P2 follow-up",
    waive_pre_land: "豁免本次预审并允许合入",
    allow_land_direct: "人工豁免直通完成",
    allow_land_and_split_followup: "授权经 CI 合入并拆 P2 follow-up",
    lock_rework_checklist: "锁定缺陷清单放回返工",
    apply_guidance_and_requeue: "应用指导并放回继续",
    block_and_release_lease: "挂起任务并释放路径锁",
    keep_current_plan: "维持原方案继续",
    rerun_acceptance: "重新运行验收",
    requeue: "提交决策并放回待开发"
  };

  function selectedOptionAction(form) {
    if (!form) return "requeue";
    for (const inp of form.querySelectorAll(".opt-input:checked")) {
      const act = (inp.dataset.optionAction || "").trim();
      if (act) return act;
    }
    return "requeue";
  }

  function syncDecisionSubmitLabel(form) {
    if (!form) return;
    const submitBtn = form.querySelector('button[type="submit"]');
    if (!submitBtn) return;
    const consequences = Array.from(form.querySelectorAll(".opt-input:checked"))
      .map(input => input.dataset.consequence).filter(Boolean);
    if (consequences.length) {
      submitBtn.textContent = form.dataset.task + " · " + consequences.join("、");
      return;
    }
    const act = selectedOptionAction(form);
    submitBtn.textContent = DECISION_ACTION_LABELS[act] || submitBtn.dataset.defaultLabel || "提交决策并放回待开发";
  }

  for (const input of document.querySelectorAll(".option-card .opt-input")) {
    input.addEventListener("change", () => {
      const grp = input.closest(".option-list");
      if (grp) {
        for (const lbl of grp.querySelectorAll(".option-card")) {
          const inp = lbl.querySelector(".opt-input");
          lbl.classList.toggle("is-selected", !!(inp && inp.checked));
        }
      }
      const parentForm = input.closest(".js-decision-form");
      updateQuestionProgress(parentForm);
      syncDecisionSubmitLabel(parentForm);
    });
  }
  for (const txt of document.querySelectorAll(".q-custom-input")) {
    txt.addEventListener("input", () => updateQuestionProgress(txt.closest(".js-decision-form")));
  }

  decisionDrafts(true);

  // Share the lock between controls that can settle the same task.
  function lockSubmission(scope, selector = 'button[type="submit"]') {
    if (scope.dataset.inFlight === "1") return null;
    scope.dataset.inFlight = "1";
    const buttons = Array.from(scope.querySelectorAll(selector)).filter((button) => !button.disabled);
    buttons.forEach((button) => { button.disabled = true; });
    return () => {
      delete scope.dataset.inFlight;
      buttons.forEach((button) => { button.disabled = false; });
    };
  }

  // Multi-Question Decision Card: submit each selected option with its persisted identity.
  for (const form of document.querySelectorAll(".js-decision-form")) {
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      const pid = form.dataset.project;
      const tid = form.dataset.task;
      const answers = [];
      const chosenPreview = [];
      for (const fs of form.querySelectorAll(".decision-q")) {
        const selected = Array.from(fs.querySelectorAll(".opt-input:checked"));
        const custom = (fs.querySelector(".q-custom-input")?.value || "").trim();
        if (!selected.length && !custom) continue;
        const question = {question_id: fs.dataset.qid, question: fs.dataset.question};
        for (const [index, option] of selected.entries()) {
          answers.push({...question, option_id: option.dataset.optionId, selected: [option.value], custom: index === 0 ? custom : ""});
          chosenPreview.push(option.value);
        }
        if (!selected.length) {
          answers.push({...question, option_id: "", selected: [], custom});
          chosenPreview.push(custom.slice(0, 48));
        }
      }
      const customNote = (form.querySelector('textarea[name="custom_note"]')?.value || "").trim();
      if (!answers.length && !customNote) {
        showToast("请至少选择一个选项或填写自定义回复后再提交", true);
        return;
      }
      const card = form.closest(".attention-item");
      const unlock = lockSubmission(card || form, 'button[type="submit"], .js-quick-complete');
      if (!unlock) return;
      showToast(`正在提交 ${tid} 决策…`, false);
      try {
        const resp = await postJson(`/ui/api/projects/${encodeURIComponent(pid)}/tasks/${encodeURIComponent(tid)}/decision`, {
          ...decisionVersion(card), answers, custom_note: customNote
        });
        showSettlement(card, tid, resp, chosenPreview.join("；") || customNote.slice(0, 60));
      } catch (err) {
        if (refreshOnConflict(err)) return;
        showToast("决策提交失败：" + err.message, true);
        unlock();
      }
    });
  }

  // Human Signoff Approval / Requeue buttons -> smooth in-place settlement
  for (const btn of document.querySelectorAll(".js-signoff-action")) {
    btn.addEventListener("click", async () => {
      const pid = btn.dataset.project;
      const tid = btn.dataset.task;
      const action = btn.dataset.decisionAction || "approve_accept";
      const card = btn.closest(".signoff-card");
      const customNote = (card?.querySelector(".js-signoff-note")?.value || "").trim();
      const unlock = lockSubmission(card, "button");
      if (!unlock) return;
      showToast(action === "approve_accept" ? `正在批准并核销 ${tid} 得分…` : `正在打回 ${tid} 返工…`, false);
      try {
        const resp = await postJson(`/ui/api/projects/${encodeURIComponent(pid)}/tasks/${encodeURIComponent(tid)}/decision`, {
          ...decisionVersion(card), action, custom_note: customNote
        });
        showSettlement(card, tid, resp, customNote.slice(0, 60));
      } catch (err) {
        if (refreshOnConflict(err)) return;
        showToast("操作失败：" + err.message, true);
        unlock();
      }
    });
  }

  // Copy AI Code Review manual CLI command
  const btnCopyAcc = document.getElementById("btn-copy-acceptance-cmd");
  if (btnCopyAcc) {
    btnCopyAcc.addEventListener("click", async () => {
      const pid = btnCopyAcc.dataset.project;
      const forceFlag = btnCopyAcc.dataset.force === "1" ? " --force" : "";
      const cmd = `dcp acceptance review-batch --project ${pid}${forceFlag}`;
      try {
        await navigator.clipboard.writeText(cmd);
        showToast("已复制复审触发命令：" + cmd, false);
      } catch (_) {
        showToast(cmd, false);
      }
    });
  }

  // ── Linear App Shell: View Routing, Filters, List/Board Switch & Inspector Drawer ────
  const activeProjectId = document.body.dataset.activeProject || "";
  const activeGroupBy = document.body.dataset.groupBy || "status";
  const statusSelect = document.getElementById("filter-status");
  const scopeSelect = document.getElementById("filter-scope");
  const searchInput = document.getElementById("task-search");
  const matchCountEl = document.getElementById("task-match-count");
  const headerCountEl = document.getElementById("header-match-count");
  const viewTitleEl = document.getElementById("main-view-title");
  const navButtons = Array.from(document.querySelectorAll(".sb-nav .js-nav-view"));
  const layoutBtns = Array.from(document.querySelectorAll(".layout-btn"));
  const listBoardEl = document.getElementById("list-board");
  const kanbanBoardEl = document.getElementById("kanban-board");
  const dagBoardEl = document.getElementById("dag-board");
  const listEmptyEl = document.getElementById("list-empty-state");
  const listEmptyTitleEl = document.getElementById("list-empty-title");
  const listEmptySubEl = document.getElementById("list-empty-sub");
  const btnEmptyClear = document.getElementById("btn-empty-clear");
  const btnEmptyAllTasks = document.getElementById("btn-empty-all-tasks");
  const allGroups = Array.from(document.querySelectorAll(".task-group"));
  const domainDoneFolds = Array.from(document.querySelectorAll(".domain-done-fold"));
  const cards = Array.from(document.querySelectorAll(".task-card"));
  const taskLookup = new Map();
  function indexTaskCard(card) {
    const tid = card?.dataset?.taskId || "";
    if (tid) taskLookup.set(tid, card);
    const idText = (card?.dataset?.idText || "").trim();
    const issueNum = (card?.dataset?.issueNumber || "").trim();
    const issueHash = issueNum ? "#" + issueNum : (/#(\d+)$/.exec(idText)?.[0] || "");
    for (const alias of [idText, issueHash, ...(card?.dataset?.aliases || "").split(" ")]) {
      if (alias && !taskLookup.has(alias)) taskLookup.set(alias, card);
    }
  }
  for (const card of cards) indexTaskCard(card);
  const cardById = taskLookup;

  const inspectorPane = document.getElementById("inspector-pane");
  const inspectorIdEl = document.getElementById("inspector-id");
  const inspectorBadgesEl = document.getElementById("inspector-badges");
  const inspectorTitleEl = document.getElementById("inspector-title");
  const inspectorHintEl = document.getElementById("inspector-hint");
  const inspectorBodyEl = document.getElementById("inspector-body");
  const desktopHeaderControls = document.getElementById("desktop-header-controls");
  const taskWorkspaceEl = document.getElementById("task-workspace");
  const taskToolbarEl = document.getElementById("task-toolbar");

  let selectedTaskId = null;
  let inspectorDirty = false;
  let inspectorStale = false;
  let inspectorUpdating = false;
  let inspectorRequest = 0;
  let reloadListAfterInspector = false;
  const inspectorUpdate = document.getElementById("inspector-update");
  function inspectorHasDraft() {
    return inspectorDirty || (document.activeElement?.matches?.("input, select, textarea, [contenteditable=true]")
      && inspectorBodyEl?.contains(document.activeElement));
  }
  for (const type of ["input", "change"]) {
    inspectorBodyEl?.addEventListener(type, () => { inspectorDirty = true; });
  }
  function setInspectorStale(stale) {
    inspectorStale = stale;
    inspectorUpdate?.classList.toggle("hidden", !stale);
  }
  function guardInspectorSubmission(event) {
    if ((inspectorStale || inspectorUpdating) && (event.type === "submit" || event.target.closest?.("button"))) {
      event.preventDefault();
      event.stopImmediatePropagation();
      inspectorUpdate?.scrollIntoView({ block: "nearest" });
    }
  }
  inspectorBodyEl?.addEventListener("click", guardInspectorSubmission, true);
  inspectorBodyEl?.addEventListener("submit", guardInspectorSubmission, true);
  document.getElementById("inspector-refresh")?.addEventListener("click", () => {
    const card = cardById.get(selectedTaskId);
    if (card) openInspectorForCard(card, lastInspectorTrigger);
  });
  let lastInspectorTrigger = null;
  let suppressGroupPersist = false;
  let groupSnapshot = null;
  let foldSnapshot = null;
  const viewFilters = Object.create(null);
  const LAYOUT_STORAGE_KEY = "dcp_ui_layout_v2";
  const DONE_PREVIEW_LIMIT = 5;
  let userPreferredLayout = "board";
  let lastNonDagLayout = "board";
  let urlLayoutOverride = null;
  let lastSyncedUrlSearch = null;
  let dagController = null;
  let dagCardsStale = false, livePoolIncomplete = false;
  let dagLoading = null;
  let dagAssetsReady = !!window.__DCP_DAG__;
  function loadDagAssets() {
    if (dagLoading) return dagLoading;
    const script = document.createElement("script");
    const style = document.createElement("link");
    style.rel = "stylesheet";
    style.href = "/ui/assets/dag.css";
    script.src = "/ui/assets/dag.js";
    const load = el => new Promise((resolve, reject) => {
      el.onload = resolve;
      el.onerror = reject;
      document.head.appendChild(el);
    });
    const root = document.documentElement;
    if (root.dataset.bootSplit) root.dataset.graphPending = "1";
    dagLoading = Promise.all([load(style), load(script)]).then(() => {
      dagAssetsReady = true;
      if (effectiveLayoutMode() === "dag") {
        applyFilters(null);
        const tid = new URLSearchParams(window.location.search).get("task");
        if (tid) {
          restoringUrlSelection = true;
          try { revealTask(findTaskCard(tid)); } finally { restoringUrlSelection = false; }
        }
      }
    }).catch(() => {
      dagLoading = null;
      style.remove();
      script.remove();
      if (effectiveLayoutMode() === "dag") {
        urlLayoutOverride = "list";
        applyFilters();
      }
      showToast("依赖图加载失败，请刷新页面后重试。", true);
    }).finally(() => {
      if (root.dataset.graphPending) {
        delete root.dataset.graphPending;
        delete root.dataset.bootSplit;
      }
    });
    return dagLoading;
  }
  let kanbanDoneExpanded = false;
  const expandedWaitingBuckets = new Set();

  const isDesktopShell = () => window.innerWidth >= 960;
  const supportsBoardView = (v) => activeGroupBy === "status" && (v === "tasks" || v === "goal");
  const mobileDag = document.getElementById("mobile-dag");
  const mobileDetail = document.getElementById("mobile-task-detail");
  const inspectorHome = inspectorPane?.parentElement;
  let mobileDecision = null;
  const mobileDetailButton = document.getElementById("mobile-dag-detail");
  function openMobileDetail(tid, trigger) {
    const card = cardById.get(tid);
    if (!card || !mobileDetail || !inspectorPane || mobileDetail.open) return;
    const url = new URL(window.location.href);
    const camera = { taskId: tid, ...(dagController?.cameraPose?.() || {}) };
    if (url.searchParams.get("detail") !== "1") {
      url.searchParams.set("task", tid);
      window.history.replaceState({ ...window.history.state, mobileCamera: camera }, "", url);
      url.searchParams.set("detail", "1");
      window.history.pushState({ ...window.history.state, mobileDetailEntry: true }, "", url);
    }
    mobileDetail.appendChild(inspectorPane);
    mobileDetail.showModal();
    openInspectorForCard(card, trigger);
  }
  mobileDetailButton?.addEventListener("click", () => openMobileDetail(mobileSheet.dataset.taskId, mobileDetailButton));
  mobileDetail?.addEventListener("cancel", event => {
    event.preventDefault();
    if (isEditableTarget(document.activeElement)) {
      document.activeElement.blur();
      return;
    }
    closeInspector({ restoreFocus: true });
  });
  const mobileEntry = document.getElementById("mobile-dag-open");
  const mobileSheet = document.getElementById("mobile-dag-sheet");
  const dagHome = dagBoardEl?.parentElement;
  const dagNextSibling = dagBoardEl?.nextElementSibling;
  let listScrollY = 0;
  let lastWasDesktop = isDesktopShell();

  function syncUrlLayoutFromLocation() {
    const search = window.location.search || "";
    if (search === lastSyncedUrlSearch) return;
    lastSyncedUrlSearch = search;
    const raw = (new URLSearchParams(search).get("layout") || "").trim().toLowerCase();
    urlLayoutOverride = raw === "board" || raw === "list" || raw === "dag" ? raw : null;
  }

  function buildBackGroupLinkFromUrl() {
    const params = new URLSearchParams(window.location.search);
    const fromGrp = (params.get("from_group_by") || "").trim().toLowerCase();
    if (fromGrp !== "milestone" && fromGrp !== "domain") return null;
    const ms = (params.get("milestone") || "").trim();
    const basePath = window.location.pathname || "/";
    const q = new URLSearchParams();
    q.set("group_by", fromGrp);
    if (ms) q.set("milestone", ms);
    return {
      href: taskNavigationUrl(`${basePath}?${q.toString()}`, window.location.href).href,
      label: fromGrp === "milestone" ? "← 返回按里程碑" : "← 返回按领域",
    };
  }

  const renderedAtRaw = Number(document.body?.dataset?.renderedAt);
  const clientBootSec = Date.now() / 1000;
  let serverTimeBase = renderedAtRaw;
  let clientTimeBase = clientBootSec;

  function getEffectiveNowSec() {
    if (Number.isFinite(serverTimeBase) && serverTimeBase > 0) {
      return serverTimeBase + Math.max(0, Date.now() / 1000 - clientTimeBase);
    }
    return Date.now() / 1000;
  }

  function refreshAllElapsedTimers(rootEl) {
    const clock = window.DcpTime;
    if (!clock || typeof clock.formatElapsedShort !== "function") return;
    const nowSec = getEffectiveNowSec();
    const scope = rootEl && typeof rootEl.querySelectorAll === "function" ? rootEl : document;
    const liveEls = typeof scope.querySelectorAll === "function"
      ? scope.querySelectorAll("[data-live-elapsed]")
      : [];
    for (const el of liveEls) {
      const claimedAt = Number(el.dataset?.liveElapsed);
      if (!Number.isFinite(claimedAt) || claimedAt <= 0) continue;
      const nextText = clock.formatElapsedShort(nowSec - claimedAt);
      if (!nextText) continue;
      el.textContent = nextText;
      if (typeof clock.buildElapsedTooltip === "function") {
        el.title = clock.buildElapsedTooltip(claimedAt, nextText, {
          approx: el.dataset?.elapsedApprox === "1",
          expired: el.dataset?.elapsedExpired === "1",
          nowSec,
        });
      }
    }
    if (!rootEl) {
      for (const card of cards) {
        if (card.dataset.statusBucket !== "active") continue;
        const claimedAt = Number(card.dataset.claimedAt);
        if (!Number.isFinite(claimedAt) || claimedAt <= 0) continue;
        const nextText = clock.formatElapsedShort(nowSec - claimedAt);
        if (nextText) card.dataset.elapsed = nextText;
      }
      if (dagController && typeof dagController.refreshElapsed === "function") {
        dagController.refreshElapsed(nowSec);
      }
    }
  }

  let dagSearchAutoRevealTimer = null;
  function clearDagSearchAutoReveal() {
    if (dagSearchAutoRevealTimer !== null) {
      clearTimeout(dagSearchAutoRevealTimer);
      dagSearchAutoRevealTimer = null;
    }
  }

  function getDagController() {
    if (dagController) return dagController;
    if (!dagAssetsReady || !dagBoardEl || !window.__DCP_DAG__ || typeof window.__DCP_DAG__.createController !== "function") {
      return null;
    }
    dagController = window.__DCP_DAG__.createController({
      container: dagBoardEl,
      cards,
      getNowSec: getEffectiveNowSec,
      getBackGroupLink: buildBackGroupLinkFromUrl,
      onRequestSync: () => {
        if (typeof syncLiveDagState === "function") {
          syncLiveDagState({ forceInPlace: true, userTriggered: true });
        }
      },
      onSelect: (tid, triggerEl, keyboard) => {
        const srcCard = cardById.get(tid);
        if (mobileDag?.open) {
          showMobileTask(tid);
          if (keyboard || new URLSearchParams(window.location.search).get("detail") === "1") {
            openMobileDetail(tid, keyboard ? triggerEl : mobileDetailButton);
          }
        }
        else if (srcCard) toggleInspectorForCard(srcCard, triggerEl || srcCard);
      },
      onClearSelection: () => {
        if (mobileDag?.open) closeMobileSheet();
        if (document.body.dataset.inspectorOpen === "1") {
          closeInspector({ restoreFocus: false });
        }
      },
      onClearFilters: () => {
        clearDagSearchAutoReveal();
        const view = document.body.dataset.view || "tasks";
        if (statusSelect) statusSelect.value = "all";
        if (scopeSelect) scopeSelect.value = (isDesktopShell() && view === "goal") ? "goal" : "all";
        if (searchInput) searchInput.value = "";
        if (filterPopover && isDesktopShell()) filterPopover.open = false;
        applyFilters();
      },
      onClearSearch: () => {
        clearDagSearchAutoReveal();
        if (searchInput) searchInput.value = "";
        applyFilters();
      },
      onBeforeSearchStep: () => {
        clearDagSearchAutoReveal();
      },
      onScopeChange: (scopeSet) => {
        if (
          effectiveLayoutMode() === "dag" &&
          selectedTaskId &&
          document.body.dataset.inspectorOpen === "1" &&
          scopeSet &&
          !scopeSet.has(selectedTaskId) &&
          cardById.get(selectedTaskId)?.dataset.liveRemoved !== "1" && !inspectorHasDraft()
        ) {
          closeInspector({ restoreFocus: false });
        }
        if (effectiveLayoutMode() === "dag" && headerCountEl && dagController) {
          const sum = dagController.getScopeSummary();
          const statusVal = statusSelect ? statusSelect.value : "all";
          const scopeVal = scopeSelect ? scopeSelect.value : "all";
          const q = (searchInput ? searchInput.value : "").trim();
          const isSubF = statusVal !== "all" || (scopeSelect && !scopeSelect.disabled && scopeVal !== "all") || q.length > 0;
          headerCountEl.textContent = String(isSubF ? sum.matched : sum.total);
        }
      },
    });
    dagController?.setLiveSyncState?.(dagSyncMode, dagSyncLabel);
    return dagController;
  }

  const VIEW_TITLES = {
    inbox: "待我处理",
    tasks: "全部任务",
    goal: "准入必做",
    review: "AI 复审",
    scorecard: document.querySelector('.sb-nav .js-nav-view[data-nav-view="scorecard"]')?.dataset.viewLabel || "准入计分卡",
    infra: "验证与合入",
    compound: "知识沉淀",
  };

  function effectiveLayoutMode() {
    const view = document.body.dataset.view || "tasks";
    if (view === "compound") return "list";
    if (!isDesktopShell()) return view === "tasks" && activeGroupBy === "status" && urlLayoutOverride === "dag" ? "dag" : "list";
    if (!supportsBoardView(view)) return "list";
    const cand = urlLayoutOverride || userPreferredLayout;
    if (cand === "list" || cand === "dag") return cand;
    return "board";
  }

  function isLiveSyncLayout(mode) {
    return mode === "dag" || mode === "board";
  }

  function prelandBadgeClass(plStatus) {
    if (plStatus === "reject" || plStatus === "needs_human") return "chip-rework";
    if (plStatus === "pass") return "chip-go";
    return "chip-preland";
  }

  function getGroupStorageKey(gkey) {
    const modePrefix = activeGroupBy === "status" ? "" : activeGroupBy + ":";
    return "dcp_ui_grp:" + activeProjectId + ":" + modePrefix + (gkey || "");
  }

  function restoreDefaultGroupStates() {
    suppressGroupPersist = true;
    for (const grp of allGroups) {
      let open = grp.dataset.defaultOpen !== "0";
      try {
        const saved = localStorage.getItem(getGroupStorageKey(grp.dataset.group));
        if (saved === "1") open = true;
        else if (saved === "0") open = false;
      } catch (_) {}
      grp.open = open;
    }
    suppressGroupPersist = false;
  }

  function saveCurrentViewFilters(viewKey) {
    const k = viewKey || document.body.dataset.view || "tasks";
    viewFilters[k] = {
      status: statusSelect ? statusSelect.value : "all",
      scope: scopeSelect ? scopeSelect.value : "all",
      query: searchInput ? searchInput.value : "",
    };
  }

  function updateFilterPopoverBadge() {
    const statusActive = !!(statusSelect && statusSelect.value !== "all");
    const scopeActive = !!(scopeSelect && !scopeSelect.disabled && scopeSelect.value !== "all");
    const queryActive = !!(searchInput && searchInput.value.trim().length > 0);
    const count = (statusActive ? 1 : 0) + (scopeActive ? 1 : 0);
    if (filterActiveCountEl) {
      filterActiveCountEl.textContent = count > 0 ? `· ${count}` : "";
      filterActiveCountEl.classList.toggle("hidden", count === 0);
    }
    if (filterTrigger) {
      filterTrigger.classList.toggle("has-active-filters", count > 0);
    }
    if (taskWorkspaceEl) {
      taskWorkspaceEl.classList.toggle("has-active-filters", count > 0 || queryActive);
    }
  }

  // Dock search & filter popover into the single 50px desktop header (returns inline on mobile)
  function syncViewportMode(isInitial) {
    const nowDesktop = isDesktopShell();
    if (taskToolbarEl && desktopHeaderControls && taskWorkspaceEl) {
      if (nowDesktop) {
        if (taskToolbarEl.parentElement !== desktopHeaderControls) {
          desktopHeaderControls.appendChild(taskToolbarEl);
        }
        taskWorkspaceEl.classList.add("is-docked");
        if (filterPopover && (isInitial || !lastWasDesktop)) filterPopover.open = false;
      } else {
        if (taskToolbarEl.parentElement !== taskWorkspaceEl) {
          taskWorkspaceEl.appendChild(taskToolbarEl);
        }
        taskWorkspaceEl.classList.remove("is-docked");
        if (filterPopover) filterPopover.open = true;
      }
    }
    if (!isInitial && lastWasDesktop !== nowDesktop) {
      lastWasDesktop = nowDesktop;
      if (!nowDesktop) {
        closeInspector({ restoreFocus: false });
        document.body.dataset.layout = effectiveLayoutMode();
        listBoardEl?.classList.remove("hidden");
        kanbanBoardEl?.classList.add("hidden");
        dagBoardEl?.classList.add("hidden");
        if (scopeSelect) scopeSelect.disabled = false;
        applyFilters();
      } else {
        setActiveView(document.body.dataset.view || "tasks", { preserveFilters: true });
      }
    } else {
      lastWasDesktop = nowDesktop;
    }
  }
  window.addEventListener("resize", () => syncViewportMode(false));

  function focusAttentionTarget(targetId) {
    const el = document.getElementById(targetId);
    if (!el) return false;
    if (el.classList.contains("hidden")) {
      if (statusSelect) statusSelect.value = "all";
      if (scopeSelect) scopeSelect.value = "all";
      if (searchInput) searchInput.value = "";
      applyFilters();
    }
    el.scrollIntoView({ behavior: "smooth", block: "center" });
    const focusable = el.querySelector("input, textarea, button");
    if (focusable && typeof focusable.focus === "function") {
      focusable.focus({ preventScroll: true });
    } else {
      el.setAttribute("tabindex", "-1");
      el.focus({ preventScroll: true });
    }
    return true;
  }

  function buildKanbanCard(src, stageKey, extraCls) {
    const tid = src.dataset.taskId || "";
    const bucket = src.dataset.statusBucket || "";
    const escKind = src.dataset.escalatedKind || "";
    const isDone = stageKey === "done";
    const isEsc = bucket === "escalated";
    const isTerminal = isDone || src.dataset.isTerminal === "1";
    const plStatus = isTerminal ? "" : (src.dataset.prelandStatus || "").trim();
    const plLabel = plStatus ? (src.dataset.prelandLabel || "").trim() : "";
    const plTip = plLabel ? ((src.dataset.prelandTip || "").trim() || ("合入前预审：" + plLabel)) : "";

    const kc = document.createElement("article");
    kc.className =
      "kanban-card" + (src.dataset.patrolTip ? " is-bottleneck" : "") +
      (isEsc ? " kanban-card-escalated" : "") +
      (extraCls ? " " + extraCls : "") +
      (tid === selectedTaskId ? " is-selected" : "");
    kc.tabIndex = 0;
    kc.dataset.taskId = tid;
    if (plStatus && plLabel) kc.dataset.prelandStatus = plStatus;

    // Row 1: Priority label + Monospace ID on left, concise sub-status tag on right
    const top = document.createElement("div");
    top.className = "kanban-card-top";
    const topLeft = document.createElement("div");
    topLeft.className = "kanban-card-top-left";
    if (!isDone) {
      const prioTxt = (src.dataset.prio || "").trim();
      const prioCls = (src.dataset.prioCls || "prio-p2").trim();
      if (prioTxt) {
        const pCell = document.createElement("span");
        pCell.className = "prio-cell badge " + prioCls;
        pCell.title = "优先级 " + prioTxt;
        pCell.textContent = prioTxt;
        topLeft.append(pCell);
      } else {
        const prioSrc = src.querySelector?.(".prio-cell");
        if (prioSrc) topLeft.append(prioSrc.cloneNode(true));
      }
    }
    const idSpan = document.createElement("span");
    idSpan.className = "kanban-card-id";
    idSpan.textContent = src.dataset.idText || tid;
    topLeft.append(idSpan);
    top.append(topLeft);

    if (!isDone && bucket !== "ready" && src.dataset.bucketLabel) {
      const subEl = document.createElement("span");
      subEl.className = "kanban-sub-badge " + (src.dataset.bucketCls || "st-pending");
      subEl.textContent = src.dataset.bucketLabel;
      top.append(subEl);
    } else if (isDone && src.dataset.age && src.dataset.age !== "-") {
      const ageTop = document.createElement("span");
      ageTop.className = "kanban-card-age";
      ageTop.textContent = src.dataset.age;
      top.append(ageTop);
    }

    // Row 2: Clean title only (zero paragraph wall of text — full details live in Right Inspector)
    const titleEl = document.createElement("div");
    titleEl.className = "kanban-card-title";
    titleEl.textContent = src.dataset.title || "";
    kc.append(top, titleEl);

    // Row 2b (active tasks only): Dedicated assignee & live elapsed badge
    if (bucket === "active") {
      const assigneeText = (src.dataset.assignee || "").trim();
      const leaseExpired = src.dataset.leaseExpired === "1";
      const claimedAtRaw = (src.dataset.claimedAt || "").trim();
      const elapsedApprox = src.dataset.elapsedApprox === "1";
      const clock = window.DcpTime;
      let elapsedText = (src.dataset.elapsed || "").trim();
      const claimedAtNum = Number(claimedAtRaw);
      if (
        Number.isFinite(claimedAtNum) &&
        claimedAtNum > 0 &&
        clock &&
        typeof clock.formatElapsedShort === "function"
      ) {
        elapsedText = clock.formatElapsedShort(getEffectiveNowSec() - claimedAtNum) || elapsedText;
      }
      if (assigneeText || leaseExpired || elapsedText) {
        const asgEl = document.createElement("div");
        asgEl.className = "kanban-card-assignee" + (leaseExpired ? " is-expired" : "");
        const mainWrap = globalThis.DcpSessionLinks?.create(src.dataset.activeHarness, src.dataset.owner)
          || document.createElement("span");
        mainWrap.classList.add("kanban-assignee-main");
        const dot = document.createElement("span");
        dot.className = "assignee-dot";
        dot.setAttribute("aria-hidden", "true");
        const txt = document.createElement("span");
        txt.className = "assignee-text";
        txt.textContent = leaseExpired
          ? (assigneeText ? `租约已到期 · ${assigneeText}` : "租约已到期，待核实")
          : (assigneeText || (src.dataset.state === "verifying" ? "正在沙箱验证" : "执行中"));
        mainWrap.append(dot, txt);
        asgEl.append(mainWrap);
        const asgTips = [];
        if (assigneeText) {
          asgTips.push(
            leaseExpired
              ? `记录执行者（租约已到期，待核实）：${assigneeText}`
              : `当前执行者：${assigneeText}`
          );
        } else if (leaseExpired) {
          asgTips.push("租约已到期，待核实");
        }
        if (elapsedText) {
          const elSpan = document.createElement("span");
          elSpan.className = "kanban-card-elapsed" + (leaseExpired ? " is-expired" : "");
          if (claimedAtRaw) elSpan.dataset.liveElapsed = claimedAtRaw;
          elSpan.dataset.elapsedApprox = elapsedApprox ? "1" : "0";
          elSpan.dataset.elapsedExpired = leaseExpired ? "1" : "0";
          elSpan.textContent = elapsedText;
          const elTip = clock && typeof clock.buildElapsedTooltip === "function"
            ? clock.buildElapsedTooltip(claimedAtNum, elapsedText, {
                approx: elapsedApprox,
                expired: leaseExpired,
                nowSec: getEffectiveNowSec(),
              })
            : `已执行 ${elapsedText}`;
          elSpan.title = elTip;
          asgTips.push(elTip);
          asgEl.append(elSpan);
        }
        asgEl.title = asgTips.join(" · ");
        kc.append(asgEl);
      }
    }

    // Row 3 (open cards only): rework and scope chips, relative time or direct action
    if (!isDone) {
      const foot = document.createElement("div");
      foot.className = "kanban-card-foot";
      const chipWrap = document.createElement("div");
      chipWrap.className = "kanban-card-chips";
      if (["active", "ready"].includes(bucket) && src.dataset.rework === "1") {
        const ch = document.createElement("span");
        ch.className = "chip chip-rework";
        ch.textContent = "返工高优";
        chipWrap.append(ch);
      }
      if (plStatus && plLabel) {
        const ch = document.createElement("span");
        ch.className = "chip " + prelandBadgeClass(plStatus);
        ch.dataset.prelandStatus = plStatus;
        ch.textContent = plLabel;
        ch.title = plTip;
        chipWrap.append(ch);
      }
      if (src.dataset.scope === "goal") {
        const ch = document.createElement("span");
        ch.className = "chip chip-goal";
        ch.textContent = "准入必做";
        if (src.dataset.goalTip) ch.title = src.dataset.goalTip;
        chipWrap.append(ch);
      } else if (src.dataset.env) {
        const ch = document.createElement("span");
        ch.className = "chip chip-env";
        ch.textContent = src.dataset.env;
        ch.title = "运行环境：" + src.dataset.env;
        chipWrap.append(ch);
      }
      foot.append(chipWrap);

      const attId = "attention-task-" + tid;
      if (isEsc && document.getElementById(attId)) {
        const actBtn = document.createElement("button");
        actBtn.type = "button";
        actBtn.className = "kanban-card-action js-goto-attention";
        actBtn.dataset.targetId = attId;
        actBtn.textContent = escKind === "signoff" ? "去确认 →" : "去决策 →";
        foot.append(actBtn);
      } else if (src.dataset.age && src.dataset.age !== "-") {
        const ageEl = document.createElement("span");
        ageEl.className = "kanban-card-age";
        ageEl.textContent = src.dataset.age;
        foot.append(ageEl);
      }
      if (chipWrap.childElementCount > 0 || foot.childElementCount > 1) {
        kc.append(foot);
      }
    }

    kc.addEventListener("click", (e) => {
      if (e.target && typeof e.target.closest === "function" && e.target.closest("a, button")) return;
      toggleInspectorForCard(src, kc);
    });
    return kc;
  }

  const kanbanColumns = new Map();
  const kanbanCards = new Map();
  const kanbanFolds = new Map();

  // Remove obsolete siblings first so deleting or replacing a card never moves its neighbours.
  function reconcileChildren(parent, wanted) {
    const keep = new Set(wanted);
    for (const child of Array.from(parent.children)) {
      if (!keep.has(child)) child.remove();
    }
    wanted.forEach((child, index) => {
      const current = parent.children[index];
      if (child === current) return;
      if (current) parent.insertBefore(child, current);
      else parent.append(child);
    });
  }

  function kanbanCard(src, stage, extraClass = "") {
    const tid = src.dataset.taskId;
    const { age, elapsed, taskVersion, ...data } = src.dataset;
    const signature = JSON.stringify([stage, extraClass, data, data.claimedAt ? "" : elapsed, !!age && age !== "-"]);
    const cached = kanbanCards.get(tid);
    if (cached?.signature === signature) {
      cached.element.classList.toggle("is-selected", tid === selectedTaskId);
      if (cached.age !== age) {
        const label = cached.element.querySelector(".kanban-card-age");
        if (label) label.textContent = age;
        cached.age = age;
      }
      return cached.element;
    }
    const element = buildKanbanCard(src, stage, extraClass);
    kanbanCards.set(tid, { signature, element, age });
    return element;
  }

  function renderKanbanBoard(isSubFiltering) {
    if (!kanbanBoardEl) return;
    const savedScroll = new Map();
    if (typeof kanbanBoardEl.querySelectorAll === "function") {
      for (const col of kanbanBoardEl.querySelectorAll(".kanban-col")) {
        const stKey = col.dataset?.stage;
        const body = col.querySelector?.(".kanban-col-body");
        if (stKey && body && typeof body.scrollTop === "number" && body.scrollTop > 0) {
          savedScroll.set(stKey, body.scrollTop);
        }
      }
    }
    const activeEl = document.activeElement;
    const focusedKanbanTid =
      activeEl &&
      typeof kanbanBoardEl.contains === "function" &&
      kanbanBoardEl.contains(activeEl) &&
      typeof activeEl.closest === "function"
        ? (activeEl.closest(".kanban-card")?.dataset?.taskId || "")
        : "";
    const visCards = cards.filter(
      (c) => !c.classList.contains("hidden") && c.dataset.liveRemoved !== "1"
    );
    if (visCards.length === 0) {
      kanbanBoardEl.classList.add("hidden");
      for (const col of kanbanColumns.values()) reconcileChildren(col.body, []);
      kanbanCards.clear();
      return;
    }
    if (effectiveLayoutMode() === "board") {
      kanbanBoardEl.classList.remove("hidden");
    }

    // First-principles 4-stage lifecycle buckets (zero horizontal scroll!)
    const todoEsc = [];
    const todoReady = [];
    const waitingBuckets = new Map([
      ["pending", { label: "等待上游依赖", cards: [] }],
      ["blocked", { label: "等待外部条件", cards: [] }],
      ["parked", { label: "远期搁置", cards: [] }],
      ["consolidated", { label: "已归拢", cards: [] }],
      ["other", { label: "其他状态", cards: [] }],
    ]);
    const activeCards = [];
    const reviewSignoff = [];
    const reviewEvidenceWait = [];
    const reviewManual = [];
    const reviewAi = [];
    const reviewQueued = [];
    const reviewUnknown = [];
    const doneCards = [];

    for (const c of visCards) {
      const b = c.dataset.statusBucket || "";
      if (b === "escalated") {
        if (c.dataset.escalatedKind === "signoff") reviewSignoff.push(c);
        else todoEsc.push(c);
      } else if (b === "ready") {
        todoReady.push(c);
      } else if (b === "active") {
        activeCards.push(c);
      } else if (b === "evidence_wait") {
        reviewEvidenceWait.push(c);
      } else if (b === "manual_acceptance") {
        reviewManual.push(c);
      } else if (b === "reviewing") {
        reviewAi.push(c);
      } else if (b === "review_queued") {
        reviewQueued.push(c);
      } else if (b === "awaiting_unknown") {
        reviewUnknown.push(c);
      } else if (b === "done") {
        doneCards.push(c);
      } else {
        const group = b === "parked" && c.dataset.bucketLabel === "已归拢" ? "consolidated" : b;
        (waitingBuckets.get(group) || waitingBuckets.get("other")).cards.push(c);
      }
    }

    // SSR and live patches both carry updated_at in taskVersion. Keep
    // the source order for equal timestamps and cards with no timestamp.
    const recent = doneCards.map(card => ({ card, time: Number(card.dataset.taskVersion) || 0 }));
    recent.sort((a, b) => b.time - a.time);
    const stages = [
      {
        key: "todo",
        title: "待开发",
        dot: "group-dot-ready",
        main: todoEsc.concat(todoReady),
        emptyText: "暂无待开发任务",
      },
      {
        key: "active",
        title: "进行中",
        dot: "group-dot-active",
        main: activeCards,
        emptyText: "当前无执行中任务",
      },
      {
        key: "review",
        title: "待验收",
        dot: "group-dot-manual_acceptance",
        main: reviewSignoff.concat(reviewEvidenceWait, reviewManual, reviewAi, reviewQueued, reviewUnknown),
        emptyText: "暂无待验收任务",
      },
      {
        key: "done",
        title: "已完成",
        dot: "group-dot-done",
        main: recent.map(item => item.card),
        emptyText: "暂无已完成任务",
      },
    ];

    for (const st of stages) {
      const folds = st.key === "todo" ? [...waitingBuckets].filter(([, group]) => group.cards.length) : [];
      const count = st.main.length + folds.reduce((total, [, group]) => total + group.cards.length, 0);
      let column = kanbanColumns.get(st.key);
      if (!column) {
        const colEl = document.createElement("section");
        colEl.className = "kanban-col";
        colEl.dataset.stage = st.key;
        colEl.setAttribute("aria-label", st.title);
        const head = document.createElement("div");
        head.className = "kanban-col-head";
        const label = document.createElement("span");
        label.className = "group-head-left";
        const dot = document.createElement("span");
        dot.className = "group-dot " + st.dot;
        const title = document.createElement("span");
        title.textContent = st.title;
        label.append(dot, title);
        const count = document.createElement("span");
        count.className = "group-count";
        head.append(label, count);
        const body = document.createElement("div");
        body.className = "kanban-col-body";
        colEl.append(head, body);
        kanbanBoardEl.append(colEl);
        column = { body, count };
        kanbanColumns.set(st.key, column);
      }
      if (column.count.textContent !== String(count)) column.count.textContent = String(count);
      const items = [];
      if (st.key === "done") {
        const showAllDone = !!isSubFiltering || kanbanDoneExpanded || st.main.length <= DONE_PREVIEW_LIMIT;
        const slice = showAllDone ? st.main : st.main.slice(0, DONE_PREVIEW_LIMIT);
        if (slice.length === 0) {
          const emp = document.createElement("div");
          emp.className = "kanban-empty";
          emp.textContent = st.emptyText;
          items.push(emp);
        } else {
          for (const src of slice) {
            items.push(kanbanCard(src, "done", "kanban-card-done"));
          }
          if (!isSubFiltering && st.main.length > DONE_PREVIEW_LIMIT) {
            const moreBtn = document.createElement("button");
            moreBtn.type = "button";
            moreBtn.className = "kanban-more-btn";
            const hiddenN = st.main.length - DONE_PREVIEW_LIMIT;
            moreBtn.textContent = kanbanDoneExpanded ? "收起已完成" : `展开其余 ${hiddenN} 项已完成`;
            moreBtn.addEventListener("click", () => {
              kanbanDoneExpanded = !kanbanDoneExpanded;
              renderKanbanBoard(false);
            });
            items.push(moreBtn);
          }
        }
      } else {
        if (count === 0) {
          const emp = document.createElement("div");
          emp.className = "kanban-empty";
          emp.textContent = st.emptyText;
          items.push(emp);
        } else {
          for (const src of st.main) {
            items.push(kanbanCard(src, st.key, ""));
          }
          for (const [bucket, group] of folds) {
            let entry = kanbanFolds.get(bucket);
            if (!entry) {
              const fold = document.createElement("details");
              fold.className = "kanban-subfold";
              fold.addEventListener("toggle", () => {
                if (fold.dataset.forced !== "1") {
                  if (fold.open) expandedWaitingBuckets.add(bucket);
                  else expandedWaitingBuckets.delete(bucket);
                }
              });
              const summary = document.createElement("summary");
              summary.className = "kanban-subfold-head";
              const chev = document.createElement("span");
              chev.className = "group-chevron";
              chev.setAttribute("aria-hidden", "true");
              const label = document.createElement("span");
              label.textContent = group.label;
              const count = document.createElement("span");
              count.className = "group-count";
              summary.append(chev, label, count);
              const body = document.createElement("div");
              body.className = "kanban-subfold-body";
              fold.append(summary, body);
              entry = { fold, body, count };
              kanbanFolds.set(bucket, entry);
            }
            const forced = !!isSubFiltering || !st.main.length;
            entry.fold.dataset.forced = forced ? "1" : "0";
            entry.fold.open = forced || expandedWaitingBuckets.has(bucket);
            entry.count.textContent = String(group.cards.length);
            reconcileChildren(entry.body, group.cards.map(src => kanbanCard(src, st.key, "kanban-card-waiting")));
            items.push(entry.fold);
          }
        }
      }

      reconcileChildren(column.body, items);
      if (savedScroll.has(st.key)) column.body.scrollTop = savedScroll.get(st.key);
    }
    for (const tid of kanbanCards.keys()) {
      if (cardById.get(tid)?.dataset.liveRemoved === "1") kanbanCards.delete(tid);
    }
    if (focusedKanbanTid && !kanbanBoardEl.contains(activeEl) && typeof kanbanBoardEl.querySelector === "function") {
      const escTid = typeof CSS !== "undefined" && typeof CSS.escape === "function"
        ? CSS.escape(focusedKanbanTid)
        : focusedKanbanTid.replace(/["\\]/g, "\\$&");
      const nextCard = kanbanBoardEl.querySelector(`.kanban-card[data-task-id="${escTid}"]`);
      if (nextCard && typeof nextCard.focus === "function") {
        nextCard.focus({ preventScroll: true });
      }
    }
  }

  function applyEffectiveLayout(isSubFiltering, filterCtx) {
    const m = effectiveLayoutMode();
    document.body.dataset.layout = m;
    const emptyProject = Number(document.body.dataset.projectTaskCount ?? cards.length) === 0;
    syncMobileDag(m === "dag" && !emptyProject && !isDesktopShell());
    for (const btn of layoutBtns) {
      const active = btn.dataset.layoutMode === m;
      btn.classList.toggle("is-active", active);
      btn.setAttribute("aria-pressed", String(active));
    }
    listBoardEl?.classList.toggle("hidden", m !== "list");
    // Restore visibility before deep-link scrolling measures the selected row.
    if (document.documentElement.dataset?.bootLayout) delete document.documentElement.dataset.bootLayout;
    if (m === "board") {
      dagBoardEl?.classList.add("hidden");
      renderKanbanBoard(!!isSubFiltering);
    } else if (m === "dag") {
      kanbanBoardEl?.classList.add("hidden");
      dagBoardEl?.classList.toggle("hidden", emptyProject);
      if (emptyProject) return;
      if (!dagAssetsReady) { loadDagAssets(); return; }
      const ctrl = getDagController();
      if (ctrl) {
        if (dagCardsStale) {
          ctrl.syncCards(cards);
          dagCardsStale = false;
        }
        const ctx = filterCtx || {};
        ctrl.render({
          view: ctx.view || document.body.dataset.view || "tasks",
          isSubFiltering: !!isSubFiltering,
          statusVal: ctx.statusVal || (statusSelect ? statusSelect.value : "all"),
          matchedIds: ctx.matchedIds || null,
          searchQuery: ctx.searchQuery !== undefined ? ctx.searchQuery : (searchInput ? searchInput.value : "").trim(),
        });
        if (headerCountEl && ["tasks", "goal"].includes(ctx.view || document.body.dataset.view || "tasks")) {
          const sum = ctrl.getScopeSummary();
          headerCountEl.textContent = String(isSubFiltering ? sum.matched : sum.total);
        }
        const urlTaskParam = new URLSearchParams(window.location.search).get("task");
        if (!urlTaskParam) {
          const recentTid = peekRecentFocus();
          if (recentTid && ctrl.focusTask(recentTid, { center: true, openInspector: false, flash: true })) {
            clearRecentFocus();
          }
        }
      }
    } else {
      kanbanBoardEl?.classList.add("hidden");
      dagBoardEl?.classList.add("hidden");
    }
  }

  function matchesBoardView(view, bucket, scope) {
    if (view === "inbox") return bucket === "manual_acceptance";
    if (view === "goal") return scope === "goal";
    if (view === "review") return ["reviewing", "evidence_wait", "review_queued", "awaiting_unknown"].includes(bucket);
    return true;
  }

  function applyFilters(historyMethod = "replaceState") {
    const view = document.body.dataset.view || "tasks";
    const desktop = isDesktopShell();
    if (scopeSelect) {
      if (desktop && view === "goal") {
        scopeSelect.value = "goal";
        scopeSelect.disabled = true;
      } else {
        scopeSelect.disabled = false;
      }
    }
    const allowed = view === "inbox" ? ["all", "manual_acceptance", "escalated", "blocked"] :
      view === "review" ? ["all", "reviewing", "evidence_wait", "review_queued", "awaiting_unknown"] : null;
    for (const option of statusSelect?.options || []) {
      option.hidden = option.disabled = !!allowed && !allowed.includes(option.value);
    }
    if (allowed && statusSelect && !allowed.includes(statusSelect.value)) statusSelect.value = "all";
    const statusVal = statusSelect ? statusSelect.value : "all";
    const scopeVal = scopeSelect ? scopeSelect.value : "all";
    const q = (searchInput ? searchInput.value : "").trim().toLowerCase();
    const terms = q ? q.split(/\s+/).filter(Boolean) : [];
    const isSubFiltering =
      statusVal !== "all" ||
      (scopeSelect && !scopeSelect.disabled && scopeVal !== "all") ||
      q.length > 0;
    document.body.dataset.subFiltering = isSubFiltering ? "1" : "0";
    const isNarrowView = view !== "tasks";
    const layout = effectiveLayoutMode();
    const isDagLayout = layout === "dag";

    updateFilterPopoverBadge();
    saveCurrentViewFilters(view);

    // Snapshot user's group open/closed state before search/sub-filter forces groups open
    if (!isDagLayout && isSubFiltering && groupSnapshot === null) {
      groupSnapshot = new Map(allGroups.map((g) => [g, g.open]));
      foldSnapshot = new Map(domainDoneFolds.map((f) => [f, f.open]));
    }

    let shown = 0;
    const matchedIds = new Set();
    for (const card of cards) {
      const bucket = card.dataset.statusBucket || "";
      const scope = card.dataset.scope || "";
      const hay = !terms.length ? "" : (
        card.dataset.search ||
        [card.dataset.taskId, card.dataset.idText, card.dataset.aliases, card.dataset.title]
          .filter(Boolean)
          .join(" ")
      ).toLowerCase();
      const matchView = matchesBoardView(view, bucket, scope);
      const notRemoved = card.dataset.liveRemoved !== "1" && !(layout === "list" && card.dataset.synthetic === "1");
      const matchStatus = statusVal === "all" || bucket === statusVal;
      const matchScope = scopeVal === "all" || scope === scopeVal;
      const matchQuery = terms.length === 0 || terms.every((t) => hay.includes(t));
      const visible = notRemoved && matchView && matchStatus && matchScope && matchQuery;
      if (visible) {
        shown += 1;
        if (card.dataset.taskId) matchedIds.add(card.dataset.taskId);
      }
      if (!isDagLayout) {
        card.classList.toggle("hidden", !visible);
      }
    }

    for (const item of document.querySelectorAll("#attention-section .attention-item")) {
      const source = findTaskCard(item.dataset.attentionTask);
      const itemHay = ((source?.dataset.search || "") + " " + (item.textContent || "")).toLowerCase();
      const matches = (statusVal === "all" || source?.dataset.statusBucket === statusVal) &&
        (scopeVal === "all" || source?.dataset.scope === scopeVal) &&
        (terms.length === 0 || terms.every((t) => itemHay.includes(t)));
      const inInbox = view === "inbox";
      item.classList.toggle("hidden", inInbox && !matches);
      if (inInbox && matches && !item.classList.contains("is-resolved")) shown++;
    }
    for (const item of document.querySelectorAll("#blocked-heads-section .blocked-head-card")) {
      const source = findTaskCard(item.dataset.blockedHeadTask);
      const itemHay = ((source?.dataset.search || "") + " " + (item.textContent || "")).toLowerCase();
      const matches = (statusVal === "all" || statusVal === "blocked") &&
        (scopeVal === "all" || source?.dataset.scope === scopeVal) &&
        (terms.length === 0 || terms.every((t) => itemHay.includes(t)));
      const inInbox = view === "inbox";
      item.classList.toggle("hidden", inInbox && !matches);
      if (inInbox && matches && !item.classList.contains("is-resolved")) shown++;
    }
    // Group counts and folds are list-only. Recompute them on entry, not on
    // every board refresh. The card visibility flags still drive the board.
    if (layout === "list") {
      suppressGroupPersist = true;
      for (const grp of allGroups) {
        const visCount = grp.querySelectorAll(".task-card:not(.hidden)").length;
        const cntBadge = grp.querySelector(".group-count");
        const meta = grp.querySelector(".group-domain-meta");
        if (meta) {
          const done = grp.querySelectorAll('.task-card[data-state="done"]:not(.hidden)').length;
          meta.textContent = `已完成 ${done} / ${visCount} · 未完成 ${visCount - done}`;
        }
        if (cntBadge) cntBadge.textContent = String(visCount);
        if (isSubFiltering || isNarrowView) {
          grp.classList.toggle("hidden", visCount === 0);
          if (visCount > 0) grp.open = true;
        } else {
          grp.classList.remove("hidden");
          if (groupSnapshot && groupSnapshot.has(grp)) {
            grp.open = !!groupSnapshot.get(grp);
          }
        }
      }
      for (const fold of domainDoneFolds) {
        const visInFold = fold.querySelectorAll(".task-card:not(.hidden)").length;
        const summary = fold.querySelector(".domain-done-summary");
        if (summary) summary.textContent = `已完成（${visInFold}）`;
        if (isSubFiltering || isNarrowView) {
          fold.classList.toggle("hidden", visInFold === 0);
          if (visInFold > 0) fold.open = true;
        } else {
          fold.classList.remove("hidden");
          if (foldSnapshot && foldSnapshot.has(fold)) {
            fold.open = !!foldSnapshot.get(fold);
          }
        }
      }
      if (!isSubFiltering && groupSnapshot !== null) {
        groupSnapshot = null;
        foldSnapshot = null;
      }
      suppressGroupPersist = false;
    }

    const openAtt = getOpenAttentionCount();
    const openBlockedHeads = getOpenBlockedHeadsCount();
    syncInboxCounts();
    if (matchCountEl) matchCountEl.textContent = `显示 ${shown} 个任务`;
    if (!isDagLayout && headerCountEl && ["inbox", "tasks", "goal", "review"].includes(view)) {
      headerCountEl.textContent = String(shown);
    }

    // Close Inspector cleanly if the currently selected task was filtered out (list/board only;
    // in DAG mode, search/filter dims non-matches and Inspector stays open while task remains in graph scope)
    if (!isDagLayout && selectedTaskId && document.body.dataset.inspectorOpen === "1") {
      const selCard = cardById.get(selectedTaskId);
      if ((!selCard || selCard.classList.contains("hidden")) && selCard?.dataset.liveRemoved !== "1" && !inspectorHasDraft()) {
        closeInspector({ restoreFocus: false });
      }
    }

    // Contextual empty state (zero filter matches or completely empty inbox/view; DAG handles its own empty/0-hit UI)
    if (listEmptyEl) {
      if (isDagLayout) {
        listEmptyEl.classList.add("hidden");
      } else {
        const isTaskView = !desktop || ["inbox", "tasks", "goal", "review"].includes(view);
        let showEmpty = false;
        let emptyTitle = "没有匹配的任务";
        let emptySub = "可以清除筛选条件或修改搜索关键词。";
        let showClear = isSubFiltering;
        let showAllBtn = false;

        const projectHasTasks = Number(document.body.dataset.projectTaskCount ?? cards.length) > 0;
        if (isTaskView && (projectHasTasks || openAtt > 0 || openBlockedHeads > 0 || isSubFiltering) && shown === 0) {
          if (isSubFiltering) {
            showEmpty = true;
          } else if (view === "tasks") {
            showEmpty = true;
            emptyTitle = "当前没有可显示的任务";
            emptySub = "已取消的任务默认隐藏。";
          } else if (desktop && view === "inbox") {
            if (openAtt === 0 && openBlockedHeads === 0 && !document.getElementById("board-health")?.firstElementChild) {
              showEmpty = true;
              emptyTitle = "当前项目已无待你处理事项";
              emptySub = "所有决策、核实、主线阻塞卡点与人工验收均已清空。";
              showClear = false;
              showAllBtn = true;
            }
          } else if (desktop && view === "review") {
            showEmpty = true;
            emptyTitle = "当前没有待 AI 复审任务";
            emptySub = "有代码合入等待复审时会自动出现在这里。";
            showClear = false;
            showAllBtn = true;
          } else if (desktop && view === "goal") {
            showEmpty = true;
            emptyTitle = "当前没有准入必做任务";
            emptySub = "可切换至全部任务查看其他工作项。";
            showClear = false;
            showAllBtn = true;
          }
        }
        listEmptyEl.classList.toggle("hidden", !showEmpty);
        if (listEmptyTitleEl) listEmptyTitleEl.textContent = emptyTitle;
        if (listEmptySubEl) listEmptySubEl.textContent = emptySub;
        btnEmptyClear?.classList.toggle("hidden", !showClear);
        btnEmptyAllTasks?.classList.toggle("hidden", !showAllBtn);
      }
    }

    applyEffectiveLayout(isSubFiltering, { view, statusVal, scopeVal, matchedIds, searchQuery: q });
    if (historyMethod) writeBoardUrl(historyMethod);
  }

  function setTaskFilters(params) {
    for (const [key, select] of [["state", statusSelect], ["scope", scopeSelect]]) {
      if (select?.value && select.value !== "all") params.set(key, select.value);
      else params.delete(key);
    }
    if (searchInput?.value) params.set("q", searchInput.value);
    else params.delete("q");
    params.delete("filter");
  }

  function taskNavigationUrl(href, base) {
    const dest = new URL(href, base);
    const params = dest.searchParams;
    setTaskFilters(params);
    if (!params.has("view")) params.set("view", "tasks");
    if (!params.has("layout") && ["milestone", "domain"].includes(params.get("group_by"))) {
      params.set("layout", "list");
    }
    return dest;
  }

  function writeBoardUrl(method, viewChanged = false) {
    if (!window.history?.[method] || !window.location?.href) return;
    const url = new URL(window.location.href);
    const view = document.body.dataset.view || "tasks";
    url.searchParams.set("view", view);
    const layout = isDesktopShell() && activeGroupBy === "status" ? urlLayoutOverride || userPreferredLayout : effectiveLayoutMode();
    url.searchParams.set("layout", layout);
    const params = url.searchParams;
    setTaskFilters(params);
    if (view === "compound" && compoundPanel) params.set("scope", compoundPanel.dataset.compoundScope);
    if (viewChanged) {
      for (const k of ["operation_id", "detail", "task", ...(view === "scorecard" ? [] : ["group", "category"])]) params.delete(k);
      url.hash = "";
    }
    for (const link of document.querySelectorAll(".group-by-tab, .milestone-pill, .group-bar-dag-link, .dag-back-group-link")) {
      const dest = taskNavigationUrl(link.href, url);
      if (view === "scorecard" && link.classList.contains("milestone-pill")) dest.searchParams.set("view", "scorecard");
      if (link.href !== dest.href) link.href = dest.href;
    }
    const back = document.getElementById?.("group-return");
    if (back) {
      const link = layout !== "dag" && buildBackGroupLinkFromUrl();
      back.classList.toggle("hidden", !link);
      if (link) { back.href = link.href; back.textContent = link.label; }
    }
    if (url.href !== window.location.href) window.history[method](window.history.state, "", url);
    lastSyncedUrlSearch = window.location.search || "";
  }

  function setLayoutMode(mode, opts) {
    const options = opts || {};
    const norm = mode === "list" || mode === "dag" ? mode : "board";
    if (options.temporaryOverride) {
      urlLayoutOverride = norm;
    } else {
      urlLayoutOverride = null;
      userPreferredLayout = norm;
      if (norm !== "dag") lastNonDagLayout = norm;
      if (!options.skipSave) {
        try { localStorage.setItem(LAYOUT_STORAGE_KEY, userPreferredLayout); } catch (_) {}
      }
    }
    applyFilters("pushState");
    if (isLiveSyncLayout(effectiveLayoutMode())) {
      if (livePoolIncomplete && typeof syncLiveDagState === "function") syncLiveDagState({ forceInPlace: true });
      else if (typeof checkBoardVersion === "function") checkBoardVersion({ force: true });
    } else if (ssrDomStaleRevision && typeof handleStaleBoardRevision === "function") {
      handleStaleBoardRevision(ssrDomStaleRevision, { compareToInitial: true });
    }
  }

  for (const btn of layoutBtns) {
    const mode = btn.dataset.layoutMode || "board";
    if (activeGroupBy !== "status" && mode !== "list") {
      btn.title = "切换至全项目" + (mode === "board" ? "看板" : "依赖图") + "，保留当前筛选";
    }
    btn.addEventListener("click", () => {
      if (activeGroupBy === "status") setLayoutMode(mode);
      else if (mode !== "list") jumpToProjectLayout(mode);
    });
  }

  const compoundPanel = document.getElementById("compound-panel");
  const compoundBadge = document.querySelector('.sb-nav .js-nav-view[data-nav-view="compound"] .sb-badge');

  function setCompoundScope(value, persist) {
    if (!compoundPanel) return;
    const scope = value === "global" ? "global" : "project";
    compoundPanel.dataset.compoundScope = scope;
    for (const tab of compoundPanel.querySelectorAll("[data-compound-scope-tab]")) {
      const selected = tab.dataset.compoundScopeTab === scope;
      tab.classList.toggle("is-active", selected);
      tab.setAttribute("aria-selected", String(selected));
      tab.tabIndex = selected ? 0 : -1;
    }
    for (const panel of compoundPanel.querySelectorAll("[data-compound-scope-panel]")) {
      panel.hidden = panel.dataset.compoundScopePanel !== scope;
    }
    if (persist) {
      const url = new URL(window.location.href);
      url.searchParams.set("view", "compound");
      url.searchParams.set("scope", scope);
      window.history.replaceState(window.history.state, "", url);
    }
  }

  function filterCompoundSection(section) {
    const filters = Array.from(section.querySelectorAll(".js-compound-filter")).filter(el => el.value);
    let matches = 0;
    for (const item of section.querySelectorAll(".compound-filter-item")) {
      item.hidden = !filters.every(el => el.dataset.filter === "search"
        ? (item.dataset.searchText || item.textContent).toLowerCase().includes(el.value.trim().toLowerCase())
        : el.dataset.filter === "domains" ? (item.dataset.domains || "").split(" ").includes(el.value)
        : item.dataset[el.dataset.filter] === el.value);
      if (!item.hidden) matches++;
    }
    section.querySelector(".compound-filter-empty").hidden = matches !== 0;
  }

  for (const name of ["input", "change"]) {
    compoundPanel?.addEventListener(name, event => {
      if (event.target.matches(".js-compound-filter")) filterCompoundSection(event.target.closest(".compound-section"));
    });
  }
  compoundPanel?.addEventListener("keydown", event => {
    const tab = event.target.closest("[data-compound-scope-tab]");
    if (!tab || !["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
    event.preventDefault();
    event.stopPropagation();
    const tabs = Array.from(compoundPanel.querySelectorAll("[data-compound-scope-tab]"));
    const index = event.key === "Home" ? 0 : event.key === "End" ? 1 : 1 - tabs.indexOf(tab);
    tabs[index].focus();
    setCompoundScope(tabs[index].dataset.compoundScopeTab, true);
  });

  let compoundLoaded = false;
  let compoundLoading = null;
  function loadCompoundPanel() {
    if (!compoundPanel || compoundLoaded || compoundLoading) return;
    compoundPanel.setAttribute("aria-busy", "true");
    compoundLoading = refreshCompoundOverview().catch(err => showToast("加载知识沉淀失败：" + err.message, true))
      .finally(() => {
        compoundLoading = null;
        compoundPanel.removeAttribute("aria-busy");
      });
  }

  async function refreshCompoundOverview() {
    const data = await requestJson("GET", "/ui/api/compound/overview?active_pid=" + encodeURIComponent(activeProjectId));
    if (data.active_pid !== activeProjectId) {
      reloadBoardPreservingDag();
      return;
    }
    const body = document.getElementById("compound-panel-body");
    const values = new Map(Array.from(body.querySelectorAll(".js-compound-filter"), el => [el.id, el.value]));
    body.innerHTML = data.html;
    compoundLoaded = true;
    for (const bar of body.querySelectorAll(".compound-filter-bar")) {
      for (const el of bar.querySelectorAll(".js-compound-filter")) el.value = values.get(el.id) || "";
      filterCompoundSection(bar.closest(".compound-section"));
    }
    setCompoundScope(compoundPanel.dataset.compoundScope, false);
    const project = data.projects.find(p => p.project_id === activeProjectId);
    const pending = project.pending_proposals.filter(p => (p.status || "pending") === "pending").length;
    compoundBadge.textContent = (project.card_health.active || 0) + " 卡 · " + pending + " 提案";
    compoundBadge.classList.toggle("sb-badge-accent", pending > 0 || data.summary.projects_due.length > 0);
    if (document.body.dataset.view === "compound" && headerCountEl) headerCountEl.textContent = compoundBadge.textContent;
  }

  async function submitCompoundAction(button) {
    const base = "/ui/api/projects/" + encodeURIComponent(button.dataset.project) + "/compound";
    if (button.matches(".js-compound-collect")) {
      await postJson(base + "/collect", {});
      return "已完成 0-LLM 信号采集";
    }
    if (button.matches(".js-compound-curate")) {
      const res = await postJson(base + "/curate", {});
      return `已发起整理任务 ${res.task_id}`;
    }
    const proposal = base + "/proposals/" + encodeURIComponent(button.dataset.proposalId);
    if (button.matches(".js-compound-adopt")) {
      const res = await postJson(proposal + "/adopt", {});
      return `已创建治理任务 ${res.task_id}`;
    }
    await postJson(proposal + "/dismiss", { reason: "dismissed_from_ui" });
    return "已忽略提案";
  }

  const compoundActions = ".js-compound-refresh, .js-compound-collect, .js-compound-curate, .js-compound-adopt, .js-compound-dismiss";
  compoundPanel?.addEventListener("click", async event => {
    const tab = event.target.closest("[data-compound-scope-tab]");
    if (tab) return setCompoundScope(tab.dataset.compoundScopeTab, true);
    const button = event.target.closest(compoundActions);
    if (!button || button.disabled || compoundLoading) return;
    const enabled = Array.from(compoundPanel.querySelectorAll(compoundActions)).filter(el => !el.disabled);
    for (const el of enabled) el.disabled = true;
    compoundPanel.setAttribute("aria-busy", "true");
    let success = "";
    try {
      if (!button.matches(".js-compound-refresh")) {
        success = await submitCompoundAction(button);
        showToast(success);
      }
      await refreshCompoundOverview();
      if (!success) showToast("已刷新知识沉淀数据");
    } catch (err) {
      showToast((success ? success + "，刷新失败：" : "操作失败：") + err.message, true);
    } finally {
      for (const el of enabled) el.disabled = false;
      compoundPanel.removeAttribute("aria-busy");
    }
  });

  function setActiveView(viewKey, opts) {
    const options = opts || {};
    syncUrlLayoutFromLocation();
    const prevView = document.body.dataset.view || "tasks";
    if (!options.skipSavePrev) saveCurrentViewFilters(prevView);

    const available = new Set(navButtons.map((b) => b.dataset.navView));
    const target = available.has(viewKey) ? viewKey : "tasks";
    document.body.dataset.view = target;
    for (const btn of navButtons) {
      btn.classList.toggle("is-active", btn.dataset.navView === target);
    }
    if (viewTitleEl) viewTitleEl.textContent = VIEW_TITLES[target] || "全部任务";
    if (filterPopover && isDesktopShell()) filterPopover.open = false;

    if (!options.preserveFilters) {
      const savedF = viewFilters[target];
      if (statusSelect) statusSelect.value = savedF ? savedF.status : "all";
      if (scopeSelect) {
        scopeSelect.value = target === "goal" ? "goal" : (savedF ? savedF.scope : "all");
      }
      if (searchInput) searchInput.value = savedF ? savedF.query : "";
    }
    groupSnapshot = null;
    if (target === "tasks" || options.skipPersistView) {
      restoreDefaultGroupStates();
    }

    if (target === "scorecard") {
      const sc = document.getElementById("goal-scorecard");
      if (sc instanceof HTMLDetailsElement) sc.open = true;
      closeInspector({ restoreFocus: false, preserveUrl: true });
      if (headerCountEl) headerCountEl.textContent = document.querySelector(".pct-num")?.textContent || "";
    } else if (target === "compound") {
      if (target !== prevView) compoundLoaded = false;
      loadCompoundPanel();
      closeInspector({ restoreFocus: false, preserveUrl: true });
      if (headerCountEl) headerCountEl.textContent = compoundBadge?.textContent || "";
      setCompoundScope(new URLSearchParams(window.location.search).get("scope"), false);
    } else if (target === "infra") {
      const infra = document.querySelector(".infra-drawer");
      if (infra) infra.open = true;
      closeInspector({ restoreFocus: false, preserveUrl: true });
      if (headerCountEl) headerCountEl.textContent = document.querySelector('.sb-nav .js-nav-view[data-nav-view="infra"] .sb-badge')?.textContent || "0";
    } else if (target === "review") {
      const rev = document.querySelector(".review-details");
      if (rev) rev.open = true;
    }
    applyFilters(null);
    if (!options.skipPersistView) {
      if (isLiveSyncLayout(effectiveLayoutMode())) {
        if (typeof checkBoardVersion === "function") checkBoardVersion({ force: true });
      } else if (ssrDomStaleRevision && typeof handleStaleBoardRevision === "function") {
        handleStaleBoardRevision(ssrDomStaleRevision, { compareToInitial: true });
      }
    }
    if (!options.skipPersistView) {
      try { localStorage.setItem("dcp_ui_view:" + activeProjectId, target); } catch (_) {}
      writeBoardUrl("pushState", target !== prevView);
    }
  }

  for (const btn of document.querySelectorAll(".js-nav-view")) {
    btn.addEventListener("click", () => {
      const view = btn.dataset.navView || "tasks";
      if (document.querySelector(".score-detail") && isDesktopShell()) {
        window.location.assign("?view=" + encodeURIComponent(view));
        return;
      }
      setActiveView(view);
      if (!isDesktopShell() && topbarMenu?.contains(btn)) {
        topbarMenu.open = false;
        if (view === "compound") compoundPanel?.scrollIntoView({ block: "start" });
      }
    });
  }

  for (const btn of document.querySelectorAll(".js-clear-filters")) {
    btn.addEventListener("click", () => {
      const view = document.body.dataset.view || "tasks";
      if (statusSelect) statusSelect.value = "all";
      if (scopeSelect) scopeSelect.value = (isDesktopShell() && view === "goal") ? "goal" : "all";
      if (searchInput) searchInput.value = "";
      if (filterPopover && isDesktopShell()) filterPopover.open = false;
      applyFilters();
    });
  }

  // Right Split Inspector Drawer
  const DETAIL_CACHE_TTL_MS = 15000;
  function renderInspectorBadges(card) {
    if (!inspectorBadgesEl || !card) return;
    inspectorBadgesEl.textContent = "";
    const prio = document.createElement("span");
    prio.className = "badge " + (card.dataset.prioCls || "prio-p2");
    prio.textContent = card.dataset.prio || "";
    const bucket = card.dataset.statusBucket || "";
    const isReworkEligible = bucket === "ready" || bucket === "active" || bucket === "escalated";
    const rawRework = card.dataset.isRework !== undefined ? card.dataset.isRework : card.dataset.rework;
    const isRework = isReworkEligible && rawRework === "1" && card.dataset.isTerminal !== "1";
    const st = document.createElement("span");
    st.className = "badge " + (card.dataset.bucketCls || "st-pending");
    st.textContent = card.dataset.bucketLabel || "";
    inspectorBadgesEl.append(prio, st);
    if (isRework) {
      const rw = document.createElement("span");
      rw.className = "badge chip-rework";
      rw.textContent = "返工";
      inspectorBadgesEl.append(rw);
    }
    const plStatus = card.dataset.isTerminal === "1" ? "" : (card.dataset.prelandStatus || "").trim();
    const plLabel = plStatus ? (card.dataset.prelandLabel || "").trim() : "";
    if (plStatus && plLabel) {
      const pl = document.createElement("span");
      pl.className = "badge " + prelandBadgeClass(plStatus);
      pl.dataset.prelandStatus = plStatus;
      pl.textContent = plLabel;
      pl.title = (card.dataset.prelandTip || "").trim() || ("合入前预审：" + plLabel);
      inspectorBadgesEl.append(pl);
    }
  }

  async function loadTaskDetail(card) {
    const det = card.querySelector("details.task-details");
    const bodyEl = det?.querySelector(".details-body");
    if (!det || !bodyEl) return { html: '<p class="muted">暂无详情。</p>', meta: null };
    const loadedAt = Number(det.dataset.loadedAt || "0");
    const cacheFresh = det.dataset.loaded === "1" && loadedAt > 0 && (Date.now() - loadedAt) < DETAIL_CACHE_TTL_MS;
    if (det.dataset.lazyDetail !== "1" || cacheFresh) {
      return { html: bodyEl.innerHTML, meta: null };
    }
    const revision = det.dataset.revision;
    const pid = det.dataset.project || activeProjectId;
    const tid = det.dataset.task || card.dataset.taskId;
    const resp = await fetch(`/ui/api/projects/${encodeURIComponent(pid)}/tasks/${encodeURIComponent(tid)}/detail`, {
      headers: { Accept: "application/json" },
      cache: "no-store",
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok || typeof data.html !== "string") {
      throw new Error(data.message || data.error || `HTTP ${resp.status}`);
    }
    if (revision !== det.dataset.revision) return loadTaskDetail(card);
    bodyEl.innerHTML = data.html;
    globalThis.DcpSessionLinks?.hydrate(bodyEl);
    const prevState = card.dataset.state || "";
    const prevBucket = card.dataset.statusBucket || "";
    const prevRework = card.dataset.isRework || card.dataset.rework || "0";
    const prevPreland = card.dataset.prelandStatus || "";
    const prevPrelandLabel = card.dataset.prelandLabel || "";
    if (typeof data.state === "string" && data.state) card.dataset.state = data.state;
    if (typeof data.bucket_key === "string" && data.bucket_key) card.dataset.statusBucket = data.bucket_key;
    if (typeof data.bucket_label === "string" && data.bucket_label) card.dataset.bucketLabel = data.bucket_label;
    if (typeof data.bucket_cls === "string" && data.bucket_cls) card.dataset.bucketCls = data.bucket_cls;
    if (typeof data.is_rework === "boolean") {
      card.dataset.rework = data.is_rework ? "1" : "0";
      card.dataset.isRework = data.is_rework ? "1" : "0";
    }
    if (typeof data.preland_status === "string") card.dataset.prelandStatus = data.preland_status;
    if (typeof data.preland_label === "string") card.dataset.prelandLabel = data.preland_label;
    if (typeof data.preland_tip === "string") card.dataset.prelandTip = data.preland_tip;
    const activeWaiver = bodyEl.querySelector(".js-active-waiver");
    if (activeWaiver) {
      card.dataset.prelandStatus = "waived";
      card.dataset.prelandLabel = activeWaiver.textContent;
      card.dataset.prelandTip = activeWaiver.title;
    }
    const cardStateChanged =
      (card.dataset.state || "") !== prevState ||
      (card.dataset.statusBucket || "") !== prevBucket ||
      (card.dataset.isRework || "0") !== prevRework ||
      (card.dataset.prelandStatus || "") !== prevPreland ||
      (card.dataset.prelandLabel || "") !== prevPrelandLabel;
    det.dataset.loaded = "1";
    det.dataset.loadedAt = String(Date.now());
    refreshAllElapsedTimers(bodyEl);
    globalThis.__DCP_PRIMARY_UX__?.hydrateFrontmatterDepChips?.(bodyEl, findTaskCard);
    if (cardStateChanged) {
      const curMode = effectiveLayoutMode();
      if (curMode === "dag" && dagController && typeof dagController.syncCards === "function") {
        dagController.syncCards(cards);
      } else if (curMode === "board") {
        applyFilters();
      }
    }
    return {
      html: bodyEl.innerHTML,
      meta: {
        state: data.state || "",
        bucket_key: data.bucket_key || "",
        bucket_label: data.bucket_label || "",
        bucket_cls: data.bucket_cls || "",
        board_revision: data.board_revision || "",
      },
    };
  }

  globalThis.bindA2aTimeline?.(postJson, showToast, async tid => {
    const card = findTaskCard(tid);
    if (!card) return;
    invalidateTaskDetail(card);
    await (selectedTaskId === tid ? refreshInspectorBody(card, { retryStale: true }) : loadTaskDetail(card));
  });
  function highlightSelectedCard(tid) {
    for (const c of cards) {
      c.classList.toggle("is-selected", c.dataset.taskId === tid);
    }
    for (const kc of document.querySelectorAll(".kanban-card")) {
      kc.classList.toggle("is-selected", kc.dataset.taskId === tid);
    }
    dagController?.setSelected(tid || null);
  }

  async function openInspectorForCard(card, triggerEl) {
    if (!card || !inspectorPane) return;
    const tid = card.dataset.taskId || "";
    const request = ++inspectorRequest;
    inspectorDirty = false;
    inspectorUpdating = false;
    setInspectorStale(false);
    selectedTaskId = tid;
    lastInspectorTrigger = triggerEl || card;
    highlightSelectedCard(tid);
    document.body.dataset.inspectorOpen = "1";
    inspectorPane.setAttribute("aria-hidden", "false");
    globalThis.__DCP_PRIMARY_UX__?.clearCopyFallback?.(inspectorPane);
    if (tid && isDesktopShell() && !mobileDetail?.open && !restoringUrlSelection) {
      globalThis.__DCP_PRIMARY_UX__?.syncInspectorTaskUrl?.(tid);
    }
    if (!mobileDetail?.open && effectiveLayoutMode() === "dag") {
      dagController?.onInspectorLayoutChange(tid);
    }

    if (inspectorIdEl) {
      inspectorIdEl.textContent = "";
      const issueUrl = card.dataset.issueUrl || "";
      const idText = card.dataset.idText || tid;
      if (issueUrl) {
        const a = document.createElement("a");
        a.className = "id-link";
        a.href = issueUrl;
        a.target = "_blank";
        a.rel = "noopener";
        a.textContent = idText + " ↗";
        inspectorIdEl.append(a);
      } else {
        const code = document.createElement("code");
        code.className = "tid";
        code.textContent = idText;
        inspectorIdEl.append(code);
      }
      globalThis.__DCP_PRIMARY_UX__?.renderInspectorIdCopyButton?.(inspectorIdEl, tid, { showToast });
    }
    renderInspectorBadges(card);
    if (inspectorTitleEl) inspectorTitleEl.textContent = card.dataset.title || "";
    inspectorTitleEl?.focus?.({ preventScroll: true });
    if (inspectorHintEl) {
      inspectorHintEl.textContent = "";
      const hintEl = card.querySelector(".task-hint");
      const rawHint = (hintEl?.getAttribute("title") || hintEl?.textContent || "").trim().replace(/^去处理\s*→\s*/, "");
      const attTargetId = "attention-task-" + tid;
      const hasAttentionCard = card.dataset.statusBucket === "escalated" && !!document.getElementById(attTargetId);
      if (hasAttentionCard) {
        const jumpBtn = document.createElement("button");
        jumpBtn.type = "button";
        jumpBtn.className = "hint-link js-goto-attention";
        jumpBtn.dataset.targetId = attTargetId;
        jumpBtn.textContent = "前往决策表单处理 →";
        inspectorHintEl.append(jumpBtn);
        if (rawHint) {
          const span = document.createElement("span");
          span.textContent = rawHint;
          inspectorHintEl.append(span);
        }
        inspectorHintEl.classList.remove("hidden");
      } else if (rawHint) {
        inspectorHintEl.textContent = rawHint;
        inspectorHintEl.classList.remove("hidden");
      } else {
        inspectorHintEl.classList.add("hidden");
      }
    }
    if (inspectorBodyEl) {
      inspectorBodyEl.innerHTML = '<p class="muted">正在加载详情…</p>';
      try {
        const res = await loadTaskDetail(card);
        if (selectedTaskId === tid && request === inspectorRequest) {
          inspectorBodyEl.innerHTML = res.html;
          globalThis.__DCP_PRIMARY_UX__?.hydrateFrontmatterDepChips?.(inspectorBodyEl, findTaskCard);
          renderInspectorBadges(card);
          refreshAllElapsedTimers(inspectorBodyEl);
        }
        if (res.meta && res.meta.board_revision && currentBoardRevision && res.meta.board_revision !== currentBoardRevision) {
          if (isLiveSyncLayout(effectiveLayoutMode()) && typeof syncLiveDagState === "function") {
            syncLiveDagState();
          } else {
            handleStaleBoardRevision(res.meta.board_revision);
          }
        }
      } catch (err) {
        if (selectedTaskId === tid && request === inspectorRequest) {
          inspectorBodyEl.textContent = "";
          const errP = document.createElement("p");
          errP.className = "muted";
          errP.textContent = "加载详情失败：" + String(err.message || err);
          inspectorBodyEl.append(errP);
        }
      }
    }
  }

  async function refreshInspectorBody(card, { retryStale = false } = {}) {
    const request = ++inspectorRequest;
    if (card.dataset.liveRemoved === "1" || inspectorHasDraft() || (inspectorStale && !retryStale)) {
      setInspectorStale(true);
      return;
    }
    inspectorUpdating = true;
    try {
      const res = await loadTaskDetail(card);
      if (request !== inspectorRequest || selectedTaskId !== card.dataset.taskId) return;
      if (inspectorHasDraft()) {
        setInspectorStale(true);
        return;
      }
      setInspectorStale(false);
      inspectorBodyEl.innerHTML = res.html;
      globalThis.__DCP_PRIMARY_UX__?.hydrateFrontmatterDepChips?.(inspectorBodyEl, findTaskCard);
      renderInspectorBadges(card);
      refreshAllElapsedTimers(inspectorBodyEl);
    } catch (_) {
      if (request === inspectorRequest && selectedTaskId === card.dataset.taskId) setInspectorStale(true);
    } finally {
      if (request === inspectorRequest) inspectorUpdating = false;
    }
  }

  function closeInspector(opts) {
    const options = opts || {};
    const prevTid = selectedTaskId;
    const prevTrigger = lastInspectorTrigger;
    const returningToSheet = !!mobileDetail?.open;
    if (returningToSheet && options.restoreFocus && !options.preserveUrl && window.history.state?.mobileDetailEntry) {
      window.history.back();
      return;
    }
    if (selectedTaskId && !options.preserveUrl) {
      const url = new URL(window.location.href);
      if (url.searchParams.has("task")) {
        if (returningToSheet) url.searchParams.delete("detail");
        else url.searchParams.delete("task");
        window.history.replaceState(window.history.state, "", url);
      }
    }
    selectedTaskId = null;
    lastInspectorTrigger = null;
    if (returningToSheet) {
      if (mobileDecision) {
        mobileDecision.placeholder.replaceWith(mobileDecision.form);
        mobileDecision = null;
      }
      mobileDetail.close();
      inspectorHome.appendChild(inspectorPane);
    }
    highlightSelectedCard(returningToSheet ? mobileSheet.dataset.taskId : "");
    globalThis.__DCP_PRIMARY_UX__?.clearCopyFallback?.(inspectorPane);
    delete document.body.dataset.inspectorOpen;
    inspectorPane?.setAttribute("aria-hidden", "true");
    if (returningToSheet) restoreMobileCamera(prevTid);
    if (!returningToSheet && effectiveLayoutMode() === "dag") {
      dagController?.onInspectorLayoutChange(null);
    }
    if (options.restoreFocus) {
      const layout = effectiveLayoutMode();
      const visible = el => el && document.contains(el) && !el.closest?.(".hidden, [hidden], details:not([open]), [data-live-removed='1']") &&
        el.getClientRects?.().length !== 0;
      let focusTarget = prevTrigger;
      if (!visible(focusTarget) || (layout !== "list" && focusTarget.closest?.("#list-board"))) {
        if (layout === "dag") {
          focusTarget = dagController?.getNodeElement(prevTid);
          if (!visible(focusTarget)) {
            focusTarget = dagBoardEl?.querySelector('.dag-node[tabindex="0"], .dag-tray-card[tabindex="0"]');
          }
        } else if (layout === "board") {
          focusTarget = kanbanCards.get(prevTid)?.element;
          if (!visible(focusTarget)) focusTarget = Array.from(kanbanBoardEl?.querySelectorAll(".kanban-card") || []).find(visible);
        } else {
          focusTarget = Array.from(listBoardEl?.querySelectorAll(".task-card") || []).find(visible);
        }
      }
      if (!visible(focusTarget)) focusTarget = document.getElementById("main-content") || searchInput;
      focusTarget?.focus({ preventScroll: true });
    }
    if (reloadListAfterInspector) {
      reloadListAfterInspector = false;
      if (effectiveLayoutMode() === "list") scheduleReload(0);
    }
  }

  function getNavigableListCards() {
    return cards.filter((c) => {
      if (c.classList.contains("hidden") || c.dataset.synthetic === "1" || c.dataset.liveRemoved === "1") return false;
      const grp = c.closest("details.task-group");
      return !grp || (!grp.classList.contains("hidden") && grp.open);
    });
  }

  function stepSelectedCard(delta) {
    if (document.body.dataset.layout === "dag" && isDesktopShell()) {
      dagController?.stepTask(selectedTaskId, delta);
      return;
    }
    if (document.body.dataset.layout === "board" && isDesktopShell()) {
      stepBoardCard(0, delta);
      return;
    }
    const visible = getNavigableListCards();
    if (visible.length === 0) return;
    const focusedCard = document.activeElement?.closest?.(".task-card");
    const anchorTid = (focusedCard && !focusedCard.classList.contains("hidden") ? focusedCard.dataset.taskId : null) || selectedTaskId;
    let idx = visible.findIndex((c) => c.dataset.taskId === anchorTid);
    if (idx < 0) idx = delta > 0 ? 0 : visible.length - 1;
    else idx = Math.max(0, Math.min(visible.length - 1, idx + delta));
    const nextCard = visible[idx];
    nextCard.scrollIntoView({ behavior: "smooth", block: "nearest" });
    nextCard.focus({ preventScroll: true });
    if (document.body.dataset.inspectorOpen === "1") {
      openInspectorForCard(nextCard, nextCard);
    } else {
      selectedTaskId = nextCard.dataset.taskId || null;
      highlightSelectedCard(selectedTaskId);
    }
  }

  function stepBoardCard(colDelta, rowDelta) {
    if (!kanbanBoardEl) return;
    const cols = Array.from(kanbanBoardEl.querySelectorAll(".kanban-col")).map((col) =>
      Array.from(col.querySelectorAll(".kanban-card")).filter((kc) => {
        const fold = kc.closest("details.kanban-subfold");
        return !fold || fold.open;
      })
    ).filter((arr) => arr.length > 0);
    if (cols.length === 0) return;
    const focusedKc = document.activeElement?.closest?.(".kanban-card");
    let cIdx = -1;
    let rIdx = -1;
    const matchTid = (focusedKc && kanbanBoardEl.contains(focusedKc) ? focusedKc.dataset.taskId : null) || selectedTaskId;
    if (matchTid) {
      for (let i = 0; i < cols.length; i += 1) {
        const j = cols[i].findIndex((k) => k.dataset.taskId === matchTid);
        if (j >= 0) {
          cIdx = i;
          rIdx = j;
          break;
        }
      }
    }
    if (cIdx < 0) {
      cIdx = 0;
      rIdx = 0;
    } else if (colDelta !== 0) {
      cIdx = Math.max(0, Math.min(cols.length - 1, cIdx + colDelta));
      rIdx = Math.max(0, Math.min(cols[cIdx].length - 1, rIdx));
    } else {
      rIdx = Math.max(0, Math.min(cols[cIdx].length - 1, rIdx + rowDelta));
    }
    const targetKc = cols[cIdx]?.[rIdx];
    if (!targetKc) return;
    targetKc.scrollIntoView({ behavior: "smooth", block: "nearest", inline: "nearest" });
    targetKc.focus({ preventScroll: true });
    const srcCard = cards.find((c) => c.dataset.taskId === targetKc.dataset.taskId);
    if (document.body.dataset.inspectorOpen === "1" && srcCard) {
      openInspectorForCard(srcCard, targetKc);
    } else {
      selectedTaskId = targetKc.dataset.taskId || null;
      highlightSelectedCard(selectedTaskId);
    }
  }

  document.getElementById("inspector-close")?.addEventListener("click", () => closeInspector({ restoreFocus: true }));
  document.getElementById("inspector-prev")?.addEventListener("click", () => stepSelectedCard(-1));
  document.getElementById("inspector-next")?.addEventListener("click", () => stepSelectedCard(1));

  function toggleInspectorForCard(card, triggerEl) {
    if (!card) return;
    const tid = card.dataset.taskId || "";
    if (document.body.dataset.inspectorOpen === "1" && selectedTaskId === tid) {
      closeInspector({ restoreFocus: false });
      if (triggerEl && typeof triggerEl.blur === "function") triggerEl.blur();
      return;
    }
    openInspectorForCard(card, triggerEl);
  }

  // Click any desktop task row -> toggle Right Inspector (re-clicking active card closes & clears highlight)
  for (const card of cards) {
    card.addEventListener("click", (e) => {
      if (!isDesktopShell()) return;
      const t = e.target;
      if (t && typeof t.closest === "function" && t.closest("a, button, summary, input, select, textarea")) {
        return;
      }
      toggleInspectorForCard(card, card);
    });
  }

  // Click empty workspace canvas while Inspector is open -> close drawer & clear highlight
  document.querySelector(".main-scroll")?.addEventListener("click", (e) => {
    if (document.body.dataset.inspectorOpen !== "1") return;
    const t = e.target;
    if (
      t &&
      typeof t.closest === "function" &&
      t.closest(".dag-board, .kanban-card, .task-card, a, button, summary, input, select, textarea, .attention-item, .card")
    ) {
      return;
    }
    closeInspector({ restoreFocus: false });
  });

  let healthActionRevision = 0;
  document.addEventListener("click", async (event) => {
    const button = event.target.closest?.(".js-health-action");
    if (!button || button.disabled) return;
    button.disabled = true;
    button.dataset.healthPending = "1";
    let requested = false;
    try {
      if (button.dataset.command) {
        await navigator.clipboard.writeText(button.dataset.command);
        button.textContent = "已复制";
      } else {
        const response = await postJson(button.dataset.endpoint, JSON.parse(button.dataset.payload || "{}"));
        if (response.requested) {
          requested = true;
          healthActionRevision++;
          button.textContent = "已请求验收";
          showToast("验收已进入下一批次", false);
        } else {
          reloadBoardPreservingDag();
        }
      }
    } catch (error) {
      showToast(button.dataset.command || error.message, true);
    } finally {
      delete button.dataset.healthPending;
      button.disabled = requested;
    }
  });

  function findTaskCard(id) {
    if (!id) return null;
    const hit = taskLookup.get(id);
    if (hit) return hit;
    const m = /^#(\d+)$/.exec(String(id).trim());
    return m ? taskLookup.get("gh-" + m[1]) || null : null;
  }

  function revealTask(card) {
    if (!card) return;
    if (effectiveLayoutMode() === "dag") {
      const ctrl = getDagController();
      if (!ctrl) return;
      const targetTid = card.dataset.taskId || "";
      if (ctrl && ctrl.focusTask(targetTid, { openInspector: true, center: true, flash: true })) {
        if (mobileDag?.open) restoreMobileCamera(targetTid);
        if (peekRecentFocus() === targetTid) clearRecentFocus();
        return;
      }
    }
    if (card.classList.contains("hidden")) {
      if (statusSelect) statusSelect.value = "all";
      if (scopeSelect) scopeSelect.value = "all";
      if (searchInput) searchInput.value = "";
      applyFilters();
    }
    let visual = card;
    if (isDesktopShell() && effectiveLayoutMode() === "board") {
      const selector = `.kanban-card[data-task-id="${CSS.escape(card.dataset.taskId)}"]`;
      if (!kanbanBoardEl?.querySelector(selector) && card.dataset.state === "done") {
        kanbanDoneExpanded = true;
        renderKanbanBoard(false);
      }
      visual = kanbanBoardEl?.querySelector(selector) || card;
    }
    for (let ancestor = visual.parentElement; ancestor; ancestor = ancestor.parentElement) {
      if (ancestor.tagName === "DETAILS") ancestor.open = true;
    }
    if (!isDesktopShell()) {
      const details = card.querySelector("details.task-details");
      if (details) details.open = true;
    }
    visual.scrollIntoView({ behavior: "smooth", block: "center" });
    flashFocusElement(visual);
    if (isDesktopShell()) openInspectorForCard(card, visual);
  }

  // Clickable Inspector hint button -> jump to decision form in Inbox view
  document.addEventListener("click", (e) => {
    const gotoBtn = e.target?.closest?.(".js-goto-attention, .js-goto-blocked-heads");
    if (gotoBtn) {
      const targetId = gotoBtn.dataset.targetId || "";
      if (mobileDetail?.open) {
        const form = document.getElementById(targetId);
        if (!form) return;
        if (!mobileDecision) {
          const placeholder = document.createComment("decision form");
          form.replaceWith(placeholder);
          inspectorPane.querySelector(".inspector-scroll").appendChild(form);
          mobileDecision = { form, placeholder };
        }
        focusAttentionTarget(targetId);
        return;
      }
      closeInspector({ restoreFocus: false });
      if (isDesktopShell() || mobileDag?.open) setActiveView("inbox");
      requestAnimationFrame(() => focusAttentionTarget(targetId));
      return;
    }

    const jumpTaskBtn = e.target?.closest?.(".js-jump-task");
    if (!jumpTaskBtn || e.ctrlKey || e.metaKey || e.shiftKey || e.altKey || (typeof e.button === "number" && e.button !== 0)) return;
    e.preventDefault();
    e.stopPropagation();
    const tid = (jumpTaskBtn.dataset.jumpTaskId || "").trim();
    if (!tid) return;
    const targetCard = findTaskCard(tid);
    if (jumpTaskBtn.closest(".score-detail") || !targetCard) {
      window.location.assign(jumpTaskBtn.getAttribute("href") || ("?view=tasks&task=" + encodeURIComponent(tid)));
      return;
    }
    const canonicalTid = targetCard.dataset?.taskId || tid;
    const current = new URL(window.location.href);
    const view = document.body.dataset.view || "tasks";
    if (!current.searchParams.has("view") || (selectedTaskId && current.searchParams.get("task") !== selectedTaskId)) {
      current.searchParams.set("view", view);
      if (selectedTaskId) current.searchParams.set("task", selectedTaskId);
      window.history.replaceState(window.history.state, "", current);
    }
    const target = new URL(current);
    target.searchParams.set("view", "tasks");
    target.searchParams.set("task", canonicalTid);
    target.searchParams.delete("group"); target.searchParams.delete("category");
    target.hash = "";
    if (target.href !== current.href) window.history.pushState(null, "", target);
    restoreUrlSelection();
  });

  function isEditableTarget(el) {
    if (!el) return false;
    const tag = (el.tagName || "").toLowerCase();
    if (tag === "input" || tag === "textarea" || tag === "select") return true;
    if (el.isContentEditable) return true;
    const ce = typeof el.getAttribute === "function" ? el.getAttribute("contenteditable") : null;
    return ce === "" || ce === "true";
  }

  function hasOpenModalForShortcuts() {
    if (hasBlockingModalDialogOpen()) return true;
    const openDlg = typeof document.querySelector === "function" ? document.querySelector("dialog[open]") : null;
    return !!(openDlg && openDlg.id !== "mobile-dag");
  }

  function isMacPlatform() {
    return typeof navigator !== "undefined" && /Mac|iPhone|iPad|iPod/i.test(String(navigator.platform || navigator.userAgent || ""));
  }

  function getShortcutDigit(e) {
    const code = typeof e.code === "string" ? e.code : "";
    const codeMatch = /^(?:Digit|Numpad)([1-9])$/.exec(code);
    if (codeMatch) return Number(codeMatch[1]);
    const key = typeof e.key === "string" ? e.key : "";
    if (/^[1-9]$/.test(key)) return Number(key);
    return 0;
  }

  function closeNavigationPopovers() {
    if (topbarMenu && topbarMenu.open) topbarMenu.open = false;
    if (sbMoreMenu && sbMoreMenu.open) sbMoreMenu.open = false;
    if (filterPopover && filterPopover.open && isDesktopShell()) filterPopover.open = false;
  }

  function navigateToHref(href) {
    if (!href || !window.location) return false;
    if (typeof window.location.assign === "function") {
      window.location.assign(href);
    } else {
      window.location.href = href;
    }
    return true;
  }

  function buildProjectLayoutUrl(targetLayout) {
    const basePath = activeProjectId
      ? `/ui/projects/${encodeURIComponent(activeProjectId)}`
      : (window.location?.pathname || "/");
    const params = new URLSearchParams(window.location.search);
    for (const key of ["group_by", "group", "milestone", "task", "operation_id"]) params.delete(key);
    params.set("view", "tasks");
    params.set("layout", targetLayout);
    if (activeGroupBy !== "status") {
      params.set("from_group_by", activeGroupBy);
      const curMs = (new URLSearchParams(window.location?.search || "").get("milestone") || "").trim();
      if (curMs) params.set("milestone", curMs);
    }
    return `${basePath}?${params.toString()}`;
  }

  function jumpToProjectLayout(targetLayout) {
    if (!activeProjectId) return false;
    const norm = targetLayout === "dag" || targetLayout === "list" ? targetLayout : "board";
    closeNavigationPopovers();

    const onScoreDetail = !!(typeof document.querySelector === "function" && document.querySelector(".score-detail"));
    if (onScoreDetail || (activeGroupBy !== "status" && norm !== "list")) {
      try {
        localStorage.setItem(LAYOUT_STORAGE_KEY, norm);
        localStorage.setItem("dcp_ui_view:" + activeProjectId, "tasks");
      } catch (_) {}
      return navigateToHref(buildProjectLayoutUrl(norm));
    }

    const currentView = document.body.dataset.view || "tasks";
    if (!isDesktopShell()) {
      if (norm === "dag") {
        if (currentView !== "tasks") setActiveView("tasks");
        if (mobileDag) {
          if (!mobileDag.open) enterMobileDag(null);
          return true;
        }
        return navigateToHref(buildProjectLayoutUrl("dag"));
      }
      urlLayoutOverride = null;
      userPreferredLayout = norm;
      lastNonDagLayout = norm;
      try { localStorage.setItem(LAYOUT_STORAGE_KEY, norm); } catch (_) {}
      writeBoardUrl("pushState");
      if (mobileDag?.open) syncMobileDag(false);
      if (currentView !== "tasks") setActiveView("tasks");
      else applyFilters();
      return true;
    }

    if (currentView === "tasks" && effectiveLayoutMode() === norm) {
      return true;
    }

    urlLayoutOverride = null;
    userPreferredLayout = norm;
    if (norm !== "dag") lastNonDagLayout = norm;
    try { localStorage.setItem(LAYOUT_STORAGE_KEY, userPreferredLayout); } catch (_) {}


    if (currentView !== "tasks") {
      setActiveView("tasks");
    } else {
      setLayoutMode(norm);
    }
    return true;
  }

  function getProjectNavLinks() {
    if (typeof document.querySelectorAll !== "function") return [];
    const fromSidebar = Array.from(document.querySelectorAll(".sb-proj-item")).filter(
      (el) => Boolean(el && typeof el.getAttribute === "function" && el.getAttribute("href"))
    );
    if (fromSidebar.length > 0) return fromSidebar;
    return Array.from(document.querySelectorAll(".proj-tab")).filter(
      (el) => Boolean(el && typeof el.getAttribute === "function" && el.getAttribute("href"))
    );
  }

  function switchToProjectByIndex(oneBasedIndex) {
    if (!Number.isInteger(oneBasedIndex) || oneBasedIndex < 1 || oneBasedIndex > 9) return false;
    const links = getProjectNavLinks();
    if (links.length === 0) return false;
    const idxStr = String(oneBasedIndex);
    const targetLink =
      links.find((el) => String(el.dataset?.projectIndex || "") === idxStr) ||
      links[oneBasedIndex - 1] ||
      null;
    if (!targetLink) return false;
    const href = targetLink.getAttribute("href");
    if (!href) return false;
    const targetPid = (targetLink.dataset?.projectId || "").trim();
    const isCurrent =
      (targetPid && activeProjectId && targetPid === activeProjectId) ||
      targetLink.classList?.contains("is-active") ||
      targetLink.classList?.contains("active") ||
      targetLink.getAttribute("aria-current") === "page";
    closeNavigationPopovers();
    if (isCurrent) return true;
    return navigateToHref(href);
  }

  // Global Keyboard Flow: g DAG, k Kanban, l List (any page), Cmd+1..9 switch project, / search, j/arrows navigate, Enter inspect, Esc close, b List/Board
  document.addEventListener("keydown", (e) => {
    if (hasOpenModalForShortcuts()) return;
    if (e.isComposing || e.keyCode === 229) return;
    const ae = document.activeElement;
    const inField = isEditableTarget(ae) || isEditableTarget(e.target);
    if (e.key === "Escape") {
      if (inField) {
        ae?.blur?.();
        return;
      }
      if (document.body.dataset.inspectorOpen === "1" && inspectorPane?.contains(ae)) {
        e.preventDefault();
        closeInspector({ restoreFocus: true });
        return;
      }
      if (filterPopover && filterPopover.open && isDesktopShell()) {
        filterPopover.open = false;
        filterTrigger?.focus();
        return;
      }
      if (sbMoreMenu && sbMoreMenu.open) {
        sbMoreMenu.open = false;
        return;
      }
      if (document.body.dataset.inspectorOpen === "1") {
        closeInspector({ restoreFocus: true });
      }
      return;
    }

    const isPrimaryProjectSwitch =
      (e.metaKey && !e.ctrlKey && !e.altKey && !e.shiftKey) ||
      (!isMacPlatform() && e.ctrlKey && !e.metaKey && !e.altKey && !e.shiftKey);
    const isAltProjectSwitch = !inField && e.altKey && !e.metaKey && !e.ctrlKey && !e.shiftKey;
    if (isPrimaryProjectSwitch || isAltProjectSwitch) {
      const digit = getShortcutDigit(e);
      if (digit >= 1 && digit <= 9) {
        if (e.repeat) {
          if (digit <= getProjectNavLinks().length) e.preventDefault();
          return;
        }
        if (switchToProjectByIndex(digit)) {
          e.preventDefault();
        }
      }
      return;
    }

    if (inField || e.metaKey || e.ctrlKey || e.altKey) return;
    const lowerKey = typeof e.key === "string" ? e.key.toLowerCase() : "";
    const layoutShortcut = { g: "dag", k: "board", l: "list" }[lowerKey];
    if (layoutShortcut) {
      if (e.repeat) {
        if (activeProjectId) e.preventDefault();
        return;
      }
      if (jumpToProjectLayout(layoutShortcut)) e.preventDefault();
      return;
    }

    const activeView = document.body.dataset.view || "tasks";
    const inTaskView = ["inbox", "tasks", "goal", "review"].includes(activeView);
    const curLayout = document.body.dataset.layout || "list";
    if (e.key === "/") {
      e.preventDefault();
      if (isDesktopShell() && !inTaskView) {
        setActiveView("tasks");
      }
      searchInput?.focus();
      searchInput?.select();
    } else if (e.key === "j" || e.key === "ArrowDown") {
      if (isDesktopShell() && inTaskView && curLayout !== "dag") {
        e.preventDefault();
        stepSelectedCard(1);
      }
    } else if (e.key === "ArrowUp") {
      if (isDesktopShell() && inTaskView && curLayout !== "dag") {
        e.preventDefault();
        stepSelectedCard(-1);
      }
    } else if (e.key === "ArrowRight" && isDesktopShell() && inTaskView && curLayout === "board") {
      e.preventDefault();
      stepBoardCard(1, 0);
    } else if ((e.key === "ArrowLeft" || e.key === "h") && isDesktopShell() && inTaskView && curLayout === "board") {
      e.preventDefault();
      stepBoardCard(-1, 0);
    } else if ((e.key === "Enter" || e.key === " ") && isDesktopShell()) {
      if (ae && typeof ae.closest === "function" && ae.closest("a, button, summary, input, textarea, select, .dag-node")) {
        return;
      }
      const focusedKc = ae?.closest?.(".kanban-card");
      if (focusedKc) {
        const src = cards.find((c) => c.dataset.taskId === focusedKc.dataset.taskId && !c.classList.contains("hidden"));
        if (src) {
          e.preventDefault();
          openInspectorForCard(src, focusedKc);
        }
        return;
      }
      const focusedRow = ae?.closest?.(".task-card");
      if (focusedRow && !focusedRow.classList.contains("hidden")) {
        e.preventDefault();
        openInspectorForCard(focusedRow, focusedRow);
        return;
      }
      if ((ae === document.body || ae === document.getElementById("main-content")) && selectedTaskId) {
        const card = cards.find((c) => c.dataset.taskId === selectedTaskId && (curLayout === "dag" || !c.classList.contains("hidden")));
        if (card) {
          e.preventDefault();
          openInspectorForCard(card, curLayout === "dag" ? (dagController?.getNodeElement(selectedTaskId) || card) : card);
        }
      }
    } else if (lowerKey === "b" && isDesktopShell() && ["tasks", "goal"].includes(activeView)) {
      e.preventDefault();
      if (activeGroupBy !== "status") jumpToProjectLayout("board");
      else setLayoutMode(curLayout === "board" ? "list" : "board");
    }
  });

  // Persist manual group toggles on default tasks view (ignored during programmatic filter expansion)
  for (const grp of allGroups) {
    grp.addEventListener("toggle", () => {
      if (suppressGroupPersist) return;
      const view = document.body.dataset.view || "tasks";
      const statusVal = statusSelect ? statusSelect.value : "all";
      const scopeVal = scopeSelect ? scopeSelect.value : "all";
      const q = (searchInput ? searchInput.value : "").trim();
      const subFiltering = statusVal !== "all" || (scopeSelect && !scopeSelect.disabled && scopeVal !== "all") || q.length > 0;
      if (view === "tasks" && !subFiltering) {
        try { localStorage.setItem(getGroupStorageKey(grp.dataset.group), grp.open ? "1" : "0"); } catch (_) {}
      }
    });
  }
  statusSelect?.addEventListener("change", () => {
    clearDagSearchAutoReveal();
    applyFilters("pushState");
  });
  scopeSelect?.addEventListener("change", () => {
    clearDagSearchAutoReveal();
    applyFilters("pushState");
  });
  searchInput?.addEventListener("input", () => {
    clearDagSearchAutoReveal();
    applyFilters();
    const q = (searchInput.value || "").trim();
    if (q && isDesktopShell() && effectiveLayoutMode() === "dag" && dagController) {
      dagSearchAutoRevealTimer = window.setTimeout(() => {
        dagSearchAutoRevealTimer = null;
        if (isDesktopShell() && effectiveLayoutMode() === "dag") {
          dagController?.revealSearchMatchIfOffscreen?.();
        }
      }, 180);
    }
  });
  searchInput?.addEventListener("keydown", (e) => {
    if (!isDesktopShell() || effectiveLayoutMode() !== "dag") return;
    if (e.key === "Enter") {
      if (e.isComposing) return;
      e.preventDefault();
      clearDagSearchAutoReveal();
      applyFilters();
      dagController?.stepSearch?.(e.shiftKey ? -1 : 1);
    } else if (e.key === "Escape" && (searchInput.value || "").trim().length > 0) {
      e.preventDefault();
      e.stopPropagation();
      clearDagSearchAutoReveal();
      searchInput.value = "";
      applyFilters();
    }
  });

  const mobileSearch = document.getElementById("mobile-dag-search");
  const mobileInput = mobileSearch?.querySelector("input");
  const mobileSearchToggle = document.getElementById("mobile-dag-search-toggle");
  const mobileMore = document.getElementById("mobile-dag-more");
  const mobileExpand = document.getElementById("mobile-dag-expand");

  function setMobilePanel(panel) {
    const searching = panel === "search";
    mobileSearch.hidden = !searching;
    mobileSearchToggle.setAttribute("aria-expanded", String(searching));
    mobileMore.setAttribute("aria-expanded", String(panel === "more"));
    mobileDag.classList.toggle("show-options", panel === "more");
    if (searching) {
      renderMobileSearch();
      mobileInput.focus();
    }
  }

  function syncMobileDag(open) {
    if (!mobileDag || open === mobileDag.open) return;
    if (open) {
      mobileDag.insertBefore(dagBoardEl, mobileSheet);
      mobileDag.showModal();
    } else {
      if (mobileDetail?.open) closeInspector({ restoreFocus: false });
      dagController?.saveMobileCamera();
      setMobilePanel(null);
      closeMobileSheet();
      mobileDag.close();
      dagHome.insertBefore(dagBoardEl, dagNextSibling);
      if (!isDesktopShell()) requestAnimationFrame(() => window.scrollTo(0, listScrollY));
    }
  }

  function enterMobileDag(taskId) {
    listScrollY = window.scrollY;
    const url = new URL(location.href);
    url.searchParams.set("view", "tasks");
    url.searchParams.set("layout", "dag");
    if (taskId) url.searchParams.set("task", taskId);
    else url.searchParams.delete("task");
    history.pushState({ mobileDagEntry: true }, "", url);
    syncUrlLayoutFromLocation();
    applyFilters();
    if (taskId) dagController?.focusTask(taskId, { center: true, openInspector: true });
  }

  function leaveMobileDag() {
    if (history.state?.mobileDagEntry) {
      history.back();
      return;
    }
    const backGroup = buildBackGroupLinkFromUrl();
    if (backGroup) { location.assign(backGroup.href); return; }
    const url = new URL(location.href);
    url.searchParams.delete("task");
    url.searchParams.delete("layout");
    history.replaceState(history.state, "", url);
    syncUrlLayoutFromLocation();
    applyFilters();
  }

  function restoreMobileCamera(tid) {
    const pose = window.history?.state?.mobileCamera;
    if (pose?.taskId === tid) dagController?.restoreCameraPose(pose);
  }

  function setSheetExpanded(expanded) {
    mobileSheet.classList.toggle("expanded", expanded);
    mobileExpand.setAttribute("aria-expanded", String(expanded));
    mobileExpand.textContent = expanded ? "缩小" : "展开";
  }

  function closeMobileSheet() {
    if (!mobileSheet || mobileSheet.hidden) return;
    mobileSheet.hidden = true;
    setSheetExpanded(false);
    dagController?.setSelected(null);
  }

  function mobileTaskLink(node) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "mobile-dag-task-link";
    btn.dataset.relationId = node.id;
    btn.textContent = node.idText + " · " + node.title;
    btn.addEventListener("click", () => {
      setMobilePanel(null);
      dagController.focusTask(node.id, { center: true, openInspector: true });
    });
    return btn;
  }

  function showMobileTask(tid, refresh = false) {
    const task = dagController?.getTaskRelations(tid);
    if (!task) return closeMobileSheet();
    const previous = document.activeElement?.dataset?.relationId;
    if (!refresh) setMobilePanel(null);
    mobileSheet.dataset.taskId = tid;
    mobileSheet.hidden = false;
    mobileSheet.querySelector(".mobile-dag-task-id").textContent =
      task.node.idText + " · " + task.status + (task.elapsed ? " · " + task.elapsed : "");
    const title = mobileSheet.querySelector("h2");
    title.textContent = task.node.title;
    const rels = mobileSheet.querySelector(".mobile-dag-relations");
    rels.replaceChildren();
    for (const [label, nodes] of [["前置任务", task.before], ["后续任务", task.after]]) {
      const heading = document.createElement("h3");
      heading.textContent = label + " · " + nodes.length;
      rels.append(heading, ...nodes.map(mobileTaskLink));
    }
    if (refresh) {
      if (previous) (Array.from(rels.querySelectorAll("button")).find(b => b.dataset.relationId === previous) || mobileExpand).focus({preventScroll: true});
      return;
    }
    mobileSheet.querySelector(".mobile-dag-sheet-body").scrollTop = 0;
    dagController.focusTask(tid, { center: true });
    if (mobileSheet.contains(document.activeElement) || !mobileDag.contains(document.activeElement)) {
      mobileExpand.focus({ preventScroll: true });
    }
  }

  function renderMobileSearch() {
    const results = mobileSearch.querySelector(".mobile-dag-results");
    const terms = mobileInput.value.toLowerCase().trim().split(/\s+/).filter(Boolean);
    const matches = cards.filter(card => {
      if (card.dataset.state === "cancelled") return false;
      if (terms.length === 0) return true;
      const hay = (
        (card.dataset.idText || "") + " " +
        (card.dataset.taskId || "") + " " +
        (card.dataset.aliases || "") + " " +
        (card.dataset.title || "") + " " +
        (card.dataset.search || "")
      ).toLowerCase();
      return terms.every(term => hay.includes(term));
    });
    results.replaceChildren(...matches.slice(0, 50).map(card => mobileTaskLink({
      id: card.dataset.taskId, idText: card.dataset.idText || card.dataset.taskId, title: card.dataset.title
    })));
    if (!matches.length) results.textContent = "没有匹配的任务";
    if (matches.length > 50) {
      const count = document.createElement("p");
      count.className = "muted";
      count.textContent = "显示前 50 项，共 " + matches.length + " 项。可输入更完整的名称或编号。";
      results.prepend(count);
    }
  }

  mobileEntry?.addEventListener("click", () => enterMobileDag(null));
  document.getElementById("mobile-dag-back")?.addEventListener("click", leaveMobileDag);
  mobileSearchToggle?.addEventListener("click", () => setMobilePanel(mobileSearch.hidden ? "search" : null));
  mobileInput?.addEventListener("input", renderMobileSearch);
  mobileMore?.addEventListener("click", () => setMobilePanel(mobileDag.classList.contains("show-options") ? null : "more"));
  mobileExpand?.addEventListener("click", () => setSheetExpanded(!mobileSheet.classList.contains("expanded")));
  document.getElementById("mobile-dag-collapse")?.addEventListener("click", closeMobileSheet);
  mobileDag?.addEventListener("cancel", e => {
    e.preventDefault();
    if (!mobileSearch.hidden || mobileDag.classList.contains("show-options")) setMobilePanel(null);
    else if (!mobileSheet.hidden) closeMobileSheet();
    else leaveMobileDag();
  });
  const sheetHandle = mobileSheet?.querySelector("header");
  let sheetStartY = null;
  sheetHandle?.addEventListener("pointerdown", e => {
    if (e.target.closest("button")) return;
    sheetStartY = e.clientY;
    sheetHandle.setPointerCapture(e.pointerId);
  });
  sheetHandle?.addEventListener("pointerup", e => {
    if (sheetStartY !== null && Math.abs(e.clientY - sheetStartY) > 32) {
      setSheetExpanded(e.clientY < sheetStartY);
    }
    sheetStartY = null;
  });
  sheetHandle?.addEventListener("pointercancel", () => { sheetStartY = null; });

  // Initialize dock, saved group fold states, URL deep links (?view=&layout=&task=), and desktop layout/view
  syncViewportMode(true);
  let savedView = "";
  try {
    const savedLayout = localStorage.getItem(LAYOUT_STORAGE_KEY) || "board";
    userPreferredLayout = savedLayout === "list" || savedLayout === "dag" ? savedLayout : "board";
    lastNonDagLayout = userPreferredLayout === "list" ? "list" : "board";
    savedView = localStorage.getItem("dcp_ui_view:" + activeProjectId) || "";
  } catch (_) {}

  let inlineUrlDetails = null;
  let highlightedOperation = null;
  let restoringUrlSelection = false;
  function restoreSelect(select, value) {
    if (!select) return;
    const valid = value && Array.from(select.options).some(option => option.value === value);
    select.value = valid ? value : "all";
  }
  function restoreUrlSelection() {
    restoringUrlSelection = true;
    try {
      highlightedOperation?.classList.remove("operation-target");
      highlightedOperation = null;
      const params = new URLSearchParams(window.location.search);
      const urlTask = (params.get("task") || "").trim();
      const taskParams = ["group_by", "group", "layout", "state", "filter", "scope", "q", "milestone"];
      const view = params.get("view") || (urlTask || taskParams.some(key => params.has(key)) ? "tasks" : savedView) || "tasks";
      if (mobileDetail?.open && !params.has("detail") && view === "tasks" && params.get("layout") === "dag" &&
          urlTask === mobileSheet.dataset.taskId) {
        closeInspector({ restoreFocus: true, preserveUrl: true });
        return;
      }
      closeInspector({ restoreFocus: false, preserveUrl: true });
      if (inlineUrlDetails) inlineUrlDetails.open = false;
      inlineUrlDetails = null;
      restoreSelect(statusSelect, params.get("state") || params.get("filter"));
      restoreSelect(scopeSelect, view === "compound" ? null : params.get("scope"));
      if (searchInput) searchInput.value = params.get("q") || "";
      setActiveView(view, { skipPersistView: true, preserveFilters: true, skipSavePrev: true });
      writeBoardUrl("replaceState");
      const operationId = params.get("operation_id");
      if (operationId && (view === "inbox" || view === "infra")) {
        const target = document.getElementById((view === "inbox" ? "operation-" : "delivery-operation-") + operationId);
        if (target) {
          highlightedOperation = target;
          target.classList.add("operation-target");
          const drawer = target.closest("details");
          if (drawer) drawer.open = true;
          requestAnimationFrame(() => focusAttentionTarget(target.id));
          return;
        }
      }
      if (view === "compound") return;
      if (urlTask) {
        const card = findTaskCard(urlTask);
        const attId = "attention-task-" + (card?.dataset.taskId || urlTask);
        if (view === "inbox" && document.getElementById(attId)) {
          requestAnimationFrame(() => focusAttentionTarget(attId));
        } else if (!isDesktopShell()) {
          revealTask(findTaskCard(urlTask));
          inlineUrlDetails = card?.querySelector("details.task-details");
        } else if (card) {
          if (view !== "tasks" && (card.classList.contains("hidden") || !["inbox", "goal", "review"].includes(view))) {
            setActiveView("tasks", { skipPersistView: true });
          }
          revealTask(card);
        }
      } else if (!isDesktopShell() && view === "infra") {
        const drawer = document.querySelector(".infra-drawer");
        if (drawer) {
          drawer.open = true;
          drawer.scrollIntoView({ block: "start" });
        }
      } else if (isDesktopShell()) {
        try {
          const key = "dcp_ui_restore_inspector:" + activeProjectId;
          const raw = sessionStorage.getItem(key);
          if (raw) {
            sessionStorage.removeItem(key);
            const saved = JSON.parse(raw);
            if (saved && saved.tid && Date.now() - Number(saved.at || 0) < 15000) {
              const card = findTaskCard(saved.tid);
              if (card) openInspectorForCard(card, card);
            }
          }
        } catch (_) {}
      }
    } finally {
      restoringUrlSelection = false;
    }
  }

  restoreUrlSelection();
  if (String(window.location?.hash || "").startsWith("#domain-group-")) { try { const dg = document.getElementById(decodeURIComponent(window.location.hash.slice(1))); if (dg && "open" in dg) { dg.open = true; dg.scrollIntoView?.({ block: "start" }); } } catch (_) {} }
  window.addEventListener("popstate", restoreUrlSelection);

  // Overview shortcut: click "待实跑或人工验收 · N 个任务 ›" -> switch to tasks view + filter
  for (const btn of document.querySelectorAll(".js-jump-status")) {
    btn.addEventListener("click", () => {
      const target = btn.dataset.targetStatus || "all";
      setActiveView("tasks", { preserveFilters: true });
      if (statusSelect) statusSelect.value = target;
      if (scopeSelect) scopeSelect.value = "all";
      if (searchInput) searchInput.value = "";
      applyFilters();
      const targetGrp = document.querySelector(`.task-group[data-group="${target}"]`) || document.getElementById("task-workspace");
      targetGrp?.scrollIntoView({ behavior: "smooth", block: "start" });
    });
  }

  function flashFocusElement(el) {
    if (!el) return;
    el.classList.remove("is-flash-focus");
    void el.offsetWidth;
    el.classList.add("is-flash-focus");
    window.setTimeout(() => el.classList.remove("is-flash-focus"), 1400);
  }

  // Open Capability Scorecard from Progress Panel "明细 ›" button
  for (const btn of document.querySelectorAll(".js-open-scorecard")) {
    btn.addEventListener("click", () => {
      if (document.body.dataset.view !== "scorecard") {
        setActiveView("scorecard");
      }
      const sc = document.getElementById("goal-scorecard");
      if (!sc) return;
      if (sc instanceof HTMLDetailsElement) sc.open = true;

      const sections = Array.from(sc.querySelectorAll("details.score-section"));
      const collapsedSection = sections.find((sec) => !sec.open) || null;
      if (collapsedSection) collapsedSection.open = true;

      const targetGid = (btn.dataset.targetGroup || "").trim();
      const targetGroupCard =
        (targetGid && sc.querySelector(`.goal-group-row[data-group-id="${CSS.escape(targetGid)}"]`)) ||
        sc.querySelector('.goal-group-row[data-has-pending="1"]') ||
        sc.querySelector(".goal-group-row");
      const scrollTarget = collapsedSection || targetGroupCard || sc;
      scrollTarget.scrollIntoView({ behavior: "smooth", block: "center" });
      if (targetGroupCard) flashFocusElement(targetGroupCard);
      if (collapsedSection) flashFocusElement(collapsedSection);
      else if (!targetGroupCard) flashFocusElement(sc);
    });
  }

  // Refresh triggers
  document.getElementById("btn-refresh")?.addEventListener("click", () => reloadBoardPreservingDag());
  for (const btn of document.querySelectorAll(".js-trigger-refresh")) {
    btn.addEventListener("click", () => reloadBoardPreservingDag());
  }

  // Sync GitHub Issues triggers
  async function runSyncGithub(pid) {
    if (topbarMenu) topbarMenu.open = false;
    const unlock = lockSubmission(document.body, ".js-trigger-sync");
    if (!unlock) return;
    showToast("正在同步 GitHub Issues…", false);
    try {
      const res = await postJson(`/ui/api/projects/${encodeURIComponent(pid)}/tasks/sync-github`, { state: "open" });
      const s = res.sync || res;
      const note304 = s.not_modified ? "（304 零配额）" : "";
      showToast(
        `同步完成${note304}：新建 ${(s.created || []).length} / 更新 ${(s.updated || []).length} / 关闭 ${(s.completed || []).length} / 警告 ${(s.warnings || []).length} / 保留本地修改 ${(s.preserved_local_drift || []).length}`,
        false
      );
      scheduleReload(650);
    } catch (err) {
      showToast("同步失败：" + err.message, true);
    } finally {
      unlock();
    }
  }
  for (const btn of document.querySelectorAll(".js-trigger-sync")) {
    btn.addEventListener("click", () => runSyncGithub(btn.dataset.project));
  }

  const previewCalibration = document.getElementById("preview-calibration");
  if (previewCalibration) {
    const dialog = document.getElementById("dlg-calibration");
    const details = document.getElementById("calibration-details");
    const status = document.getElementById("calibration-status");
    const confirm = document.getElementById("confirm-calibration");
    const route = `/ui/api/projects/${encodeURIComponent(activeProjectId)}/goal-catalog/reconcile`;
    let preview;

    function showList(label, rows) {
      const heading = document.createElement("h3");
      heading.textContent = `${label}（${rows.length}）`;
      details.append(heading);
      if (!rows.length) return;
      const list = document.createElement("ul");
      for (const row of rows) {
        const item = document.createElement("li");
        const issue = "issue_number" in row ? (row.issue_number ? ` · #${row.issue_number}` : " · 绑定 Issue 后关闭") : "";
        item.textContent = `${row.task_id} · ${row.title}${issue} · ${row.reason}`;
        list.append(item);
      }
      details.append(list);
    }

    previewCalibration.addEventListener("click", async () => {
      previewCalibration.disabled = true;
      try {
        preview = await requestJson("GET", route + "/preview");
        details.replaceChildren();
        showList("将转回待验收", preview.demote_to_awaiting_acceptance);
        showList("将晋升为完成", preview.promote_to_done);
        showList("将排队关闭的 GitHub Issue", preview.github_close_candidates);
        for (const [direction, label] of [["demote_to_awaiting_acceptance", "转回待验收"], ["promote_to_done", "晋升为完成"]]) {
          if (preview.skipped[direction].length) showList(label + " · 将跳过", preview.skipped[direction]);
        }
        confirm.disabled = !(preview.demote_to_awaiting_acceptance.length || preview.promote_to_done.length);
        confirm.classList.toggle("hidden", confirm.disabled);
        status.textContent = confirm.disabled ? "无可执行的变更。" : "请核对任务和 GitHub 关闭清单后确认。";
        dialog.showModal();
      } catch (err) {
        showToast("预览失败：" + err.message, true);
      } finally {
        previewCalibration.disabled = false;
      }
    });

    confirm.addEventListener("click", async () => {
      if (!preview || confirm.disabled) return;
      confirm.disabled = true;
      previewCalibration.disabled = true;
      status.textContent = "正在校准…";
      try {
        const result = await postJson(route + "/full", {
          mode: "full_project", confirmed: true, expected_versions: preview.expected_versions, snapshot: preview.snapshot
        });
        details.replaceChildren();
        const {demote_to_awaiting_acceptance: demote, promote_to_done: promote} = result.reconciled;
        showList("已转回待验收", demote.changed);
        showList("转回待验收 · 已跳过", demote.skipped);
        showList("已晋升为完成", promote.changed);
        showList("晋升为完成 · 已跳过", promote.skipped);
        showList("已排队关闭的 GitHub Issue", result.github_close_candidates);
        status.textContent = "校准完成。";
        if (demote.changed.length || promote.changed.length) scheduleReload(500);
      } catch (err) {
        status.textContent = "校准失败：" + err.message + "。请关闭并重新预览。";
      } finally {
        preview = null;
        confirm.classList.add("hidden");
        previewCalibration.disabled = false;
      }
    });
  }

  // One-click Goal Alignment Calibration
  for (const btn of document.querySelectorAll(".js-reconcile-goal")) {
    btn.addEventListener("click", async () => {
      const pid = btn.dataset.project;
      btn.disabled = true;
      showToast("正在按能力目录校准任务状态…", false);
      try {
        const rows = Array.from(btn.closest(".acceptance-records").querySelectorAll(".acceptance-row"));
        if (rows.some(row => !row.dataset.version?.trim() || !Number.isFinite(Number(row.dataset.version)))) {
          throw new Error("任务版本缺失，请刷新后重试");
        }
        const res = await postJson(`/ui/api/projects/${encodeURIComponent(pid)}/goal-catalog/reconcile`, {
          task_ids: rows.map(row => row.dataset.taskId),
          expected_versions: Object.fromEntries(rows.map(row => [row.dataset.taskId, Number(row.dataset.version)])),
          promote_accepted: false, auto_calibrate_premature_done: true
        });
        const cal = ((res.reconciled || {}).calibrated_to_awaiting_acceptance || []).length;
        const skipped = res.reconciled.skipped || [];
        const summary = `${cal} 个任务已调整为待验收`;
        if (skipped.length) {
          for (const item of skipped) {
            const row = rows.find(row => row.dataset.taskId === item.task_id);
            row?.append(" · 已跳过：" + item.reason);
          }
          btn.textContent = summary + `，已跳过 ${skipped.length} 个`;
          showToast(btn.textContent + "。请核对清单后刷新。", true);
        } else {
          showToast(summary, false);
          scheduleReload(500);
        }
      } catch (err) {
        showToast("校准失败：" + err.message, true);
        btn.disabled = false;
      }
    });
  }

  // Escalation inline requeue forms -> smooth in-place settlement
  for (const form of document.querySelectorAll(".js-task-action")) {
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      const pid = form.dataset.project;
      const tid = form.dataset.task;
      const note = (form.querySelector('input[name="note"]')?.value || "").trim();
      const card = form.closest(".attention-item");
      const unlock = lockSubmission(card, 'button[type="submit"], .js-quick-complete');
      if (!unlock) return;
      try {
        const resp = await postJson(`/ui/api/projects/${encodeURIComponent(pid)}/tasks/${encodeURIComponent(tid)}/decision`, {
          ...decisionVersion(card), action: "requeue", custom_note: note
        });
        showSettlement(card, tid, resp, note.slice(0, 60));
      } catch (err) {
        if (refreshOnConflict(err)) return;
        unlock();
        showToast("操作失败：" + err.message, true);
      }
    });
  }

  // Lazy-load task details drawer on first expand (Mobile / No-inspector inline fallback)
  document.addEventListener("toggle", async (ev) => {
    const det = ev.target;
    if (!det || typeof det.matches !== "function") return;
    if (!det.matches("details.task-details") || !det.open) return;
    if (mobileEntry && !isDesktopShell() && !det.querySelector(".mobile-dag-entry")) {
      const open = document.createElement("button");
      open.type = "button";
      open.className = "btn mobile-dag-entry";
      open.textContent = "在依赖图中查看";
      open.addEventListener("click", () => enterMobileDag(det.closest(".task-card").dataset.taskId));
      det.querySelector("summary").after(open);
    }
    if (!det.matches('[data-lazy-detail="1"]')) return;
    if (det.dataset.loaded === "1" || det.dataset.loading === "1") return;
    const bodyEl = det.querySelector(".details-body");
    const card = det.closest(".task-card");
    if (!bodyEl || !card) return;
    det.dataset.loading = "1";
    bodyEl.innerHTML = '<p class="muted">正在加载详情…</p>';
    try {
      await loadTaskDetail(card);
    } catch (err) {
      bodyEl.textContent = "";
      const errP = document.createElement("p");
      errP.className = "muted";
      errP.textContent = "加载详情失败：" + String(err.message || err);
      bodyEl.append(errP);
    } finally {
      delete det.dataset.loading;
    }
  }, true);

  document.addEventListener("submit", async (event) => {
    const form = event.target;
    if (!form.matches(".js-pre-land-waiver")) return;
    event.preventDefault();
    const fields = new FormData(form);
    const note = fields.get("note").trim();
    if (!note) return showToast("请填写豁免原因", true);
    const unlock = lockSubmission(form);
    if (!unlock) return;
    const {project, task} = form.dataset;
    try {
      await postJson(`/ui/api/projects/${encodeURIComponent(project)}/tasks/${encodeURIComponent(task)}/decision`, {
        ...decisionVersion(form), action: fields.get("action"), commit_sha: fields.get("commit_sha"), note
      });
      showToast("已记录本次提交的预审豁免", false);
      scheduleReload(350);
    } catch (err) {
      showToast("预审豁免失败：" + err.message, true);
      unlock();
    }
  });
  // Delegated handlers for task action buttons (works in Inspector Drawer, SSR, and lazy inline drawers)
  document.addEventListener("click", async (ev) => {
    const target = ev.target;
    if (!target || typeof target.closest !== "function") return;

    const awardBtn = target.closest(".js-award-goal-node");
    if (awardBtn) {
      ev.preventDefault();
      ev.stopPropagation();
      const label = (awardBtn.dataset.humanSignoff === "1" ? "人工签收 · " : "") +
        (awardBtn.dataset.nodeCode || awardBtn.dataset.nodeId) + "（+" + awardBtn.dataset.weight + " 分）";
      openActionDialog("award-node", awardBtn.dataset.nodeId, label);
      return;
    }

    const claimBtn = target.closest(".js-claim-task");
    if (claimBtn && !claimBtn.disabled) {
      claimBtn.disabled = true;
      const { project, task } = claimBtn.dataset;
      try {
        await postJson(`/ui/api/projects/${encodeURIComponent(project)}/tasks/${encodeURIComponent(task)}/claim`, {});
      } catch (err) {
        claimBtn.textContent = err.message;
        claimBtn.disabled = false;
        return;
      }
      claimBtn.textContent = "已认领";
      const card = cardById.get(task);
      invalidateTaskDetail(card);
      const checking = checkBoardVersion({ force: true });
      if (effectiveLayoutMode() === "list") {

        if (document.body.dataset.inspectorOpen === "1" && inspectorHasDraft()) reloadListAfterInspector = true;
        else scheduleReload(0);
        return;
      }
      const request = inspectorRequest;
      await checking;
      if (card && selectedTaskId === task && request === inspectorRequest) {
        await refreshInspectorBody(card);
      } else if (card && card.querySelector("details.task-details")?.open) {
        try { await loadTaskDetail(card); }
        catch (err) { showToast("已认领，详情刷新失败：" + err.message, true); }
      }
      return;
    }

    const cancelBtn = target.closest(".js-quick-cancel");
    if (cancelBtn) {
      const form = document.getElementById("form-cancel-task");
      form.reset();
      form.dataset.project = cancelBtn.dataset.project;
      form.dataset.task = cancelBtn.dataset.task;
      document.getElementById("cancel-task-id-label").textContent = form.dataset.task;
      setDialogError("cancel-task-error", "");
      form.closest("dialog").showModal();
      return;
    }

    const completeBtn = target.closest(".js-quick-complete");
    if (completeBtn) {
      const pid = completeBtn.dataset.project;
      const tid = completeBtn.dataset.task;
      const curSt = completeBtn.dataset.state || "";
      const dlgComp = document.getElementById("dlg-complete-task");
      const formComp = document.getElementById("form-complete-task");
      if (dlgComp && formComp) {
        const label = completeBtn.textContent?.trim() || "完成任务";
        const heading = document.getElementById("complete-task-heading"), confirmButton = document.getElementById("btn-confirm-complete");
        if (heading) heading.textContent = label;
        if (confirmButton) confirmButton.textContent = "确认" + label;
        pendingCompleteCard = completeBtn.closest(".attention-item");
        pendingCompleteVersion = decisionVersion(pendingCompleteCard || completeBtn);
        formComp.dataset.project = pid;
        document.getElementById("complete-task-id").value = tid;
        document.getElementById("complete-task-id-label").textContent = tid;
        const noteEl = document.getElementById("complete-task-note");
        if (noteEl) {
          noteEl.textContent = curSt === "awaiting_acceptance" ? "签收成功后将完成任务并解锁下游任务；未满足的验收条件会阻止签收。" : curSt === "claimed" || curSt === "verifying"
            ? "警告：该任务当前处于执行中状态，确认提交将立即释放路径锁。若受验收策略或未核销目录项约束，将自动转入「待验收」。"
            : "若任务受验收策略或未核销能力目录项约束，提交后将自动转入「待验收」队列，不会绕过独立验收。";
        }
        const ghChk = document.getElementById("complete-task-sync-gh");
        if (ghChk) ghChk.checked = formComp.dataset.autoClose === "1";
        setDialogError("complete-task-error", "");
        dlgComp.showModal();
      }
      return;
    }

    const requeueBtn = target.closest(".js-quick-requeue");
    if (requeueBtn) {
      const pid = requeueBtn.dataset.project;
      const tid = requeueBtn.dataset.task;
      const isReopen = requeueBtn.dataset.reopen === "1";
      if (requeueBtn.dataset.forceRework === "1") {
        const dialog = document.getElementById("dlg-requeue-task");
        dialog.returnValue = "";
        dialog.querySelector("code").textContent = tid;
        dialog.showModal();
        await new Promise(resolve => dialog.addEventListener("close", resolve, {once: true}));
        if (dialog.returnValue !== "confirm") return;
      }
      requeueBtn.disabled = true;
      try {
        const payload = requeueBtn.dataset.forceRework === "1" ? {force_code_rework: true} : {};
        const res = await postJson(`/ui/api/projects/${encodeURIComponent(pid)}/tasks/${encodeURIComponent(tid)}/requeue`, payload);
        recordRecentFocus(tid, { reason: "requeue" });
        showToast(res.task?.state === "awaiting_acceptance" ? "已清除退避并保留在待验收队列等待重跑复审" : isReopen ? `已重新打开任务 ${tid}` : `已释放 ${tid} 锁并放回待开发`, false);
        scheduleReload(400);
      } catch (err) {
        showToast("操作失败：" + err.message, true);
        requeueBtn.disabled = false;
      }
      return;
    }

    const blockBtn = target.closest(".js-quick-block");
    if (blockBtn) {
      openActionDialog("block-task", blockBtn.dataset.task, blockBtn.dataset.task, blockBtn.dataset.project);
      return;
    }

    const escalateBtn = target.closest(".js-quick-escalate");
    if (escalateBtn) {
      openActionDialog("escalate-task", escalateBtn.dataset.task, escalateBtn.dataset.task, escalateBtn.dataset.project);
      return;
    }

    const unblockBtn = target.closest(".js-quick-unblock");
    if (unblockBtn) {
      const pid = unblockBtn.dataset.project;
      const tid = unblockBtn.dataset.task;
      if (document.getElementById("form-unblock-task")) {
        openActionDialog("unblock-task", tid, tid, pid);
        return;
      }
      unblockBtn.disabled = true;
      try {
        await postJson(`/ui/api/projects/${encodeURIComponent(pid)}/tasks/${encodeURIComponent(tid)}/unblock`, {});
        recordRecentFocus(tid, { reason: "unblock" });
        showToast(`已解除 ${tid} 的外部阻塞`, false);
        scheduleReload(400);
      } catch (err) {
        showToast("操作失败：" + err.message, true);
        unblockBtn.disabled = false;
      }
      return;
    }

    const editBtn = target.closest(".js-edit-task");
    if (editBtn) {
      await globalThis.__DCP_PRIMARY_UX__?.openEditTaskDialog?.(editBtn, { setDialogError, showToast, applyEditCategoryFields });
      return;
    }

    const descToggleBtn = target.closest(".js-toggle-desc-expand");
    if (descToggleBtn) {
      const box = descToggleBtn.closest(".detail-desc-wrap");
      if (box) {
        const collapsed = box.classList.toggle("is-collapsed");
        descToggleBtn.setAttribute("aria-expanded", String(!collapsed));
        descToggleBtn.textContent = collapsed ? "展开全部说明 ▾" : "收起说明 ▴";
      }
      return;
    }

    const copyMdBtn = target.closest(".js-copy-markdown");
    if (copyMdBtn) {
      const wrap = copyMdBtn.closest(".detail-desc-block");
      const rawMd = wrap?.querySelector(".detail-md-source")?.value || "";
      const copyLabel = copyMdBtn.dataset.copyLabel || "需求说明";
      if (!rawMd) return;
      let copied = false;
      try { await navigator.clipboard.writeText(rawMd); copied = true; } catch (_) {
        try {
          const ta = document.createElement("textarea");
          ta.value = rawMd; ta.setAttribute("readonly", ""); ta.style.cssText = "position:fixed;opacity:0";
          document.body.appendChild(ta); ta.select(); copied = document.execCommand("copy"); ta.remove();
        } catch (_2) { copied = false; }
      }
      if (copied) {
        const lblEl = copyMdBtn.querySelector(".js-copy-btn-text");
        if (lblEl) lblEl.textContent = "已复制";
        copyMdBtn.classList.add("is-copied");
        showToast(`已复制${copyLabel} Markdown`, false);
        window.clearTimeout(copyMdBtn._copyTimer);
        copyMdBtn._copyTimer = window.setTimeout(() => {
          if (lblEl) lblEl.textContent = "复制";
          copyMdBtn.classList.remove("is-copied");
        }, 1800);
      } else {
        showToast("复制失败，请手动选中复制", true);
      }
      return;
    }

    const copyBtn = target.closest(".js-copy-worker-cmd");
    if (copyBtn) {
      const pid = copyBtn.dataset.project;
      const tid = copyBtn.dataset.task;
      const shellQuote = value => "'" + value.replaceAll("'", `'"'"'`) + "'";
      const cmd = [
        "# 设置 DCP_HARNESS（默认 codex；可选 antigravity/claude-code/human），claude-code/generic/human --worktree 会自动解析归属（无会话变量时补 --owner）；先 cd 到回执的 worktree_path 再读上下文。",
        `dcp task claim --project ${shellQuote(pid)} --id ${shellQuote(tid)} --harness "\${DCP_HARNESS:-codex}" --worktree --author-model <MODEL>`,
        `cd <worktree_path> && dcp task context --project ${shellQuote(pid)} --id ${shellQuote(tid)}`,
      ].join("\n");
      await globalThis.__DCP_PRIMARY_UX__?.copyTextWithFallback?.({
        text: cmd,
        button: copyBtn,
        container: copyBtn.closest?.("#inspector-pane, dialog, .details-body"),
        label: `${tid} 开工指令`,
        multiline: true,
        showToast,
      });
    }
  });

  const setDialogError = (elId, msg) => {
    const el = document.getElementById(elId);
    if (!el) return;
    const text = String(msg || "").trim();
    el.textContent = text;
    el.classList.toggle("hidden", !text);
    if (text) el.scrollIntoView({ block: "nearest", behavior: "smooth" });
  };
  function openActionDialog(name, id, label, projectId) {
    const form = document.getElementById("form-" + name);
    if (!form) return;
    form.reset();
    form.dataset.target = id;
    if (projectId) form.dataset.project = projectId;
    const tgt = form.querySelector(".dialog-target");
    if (tgt) tgt.textContent = label;
    setDialogError(name + "-error", "");
    form.closest("dialog").showModal();
  }
  for (const name of ["block-task", "unblock-task", "escalate-task", "award-node"]) {
    const form = document.getElementById("form-" + name);
    form?.addEventListener("submit", async event => {
      event.preventDefault();
      const fd = new FormData(form);
      const id = form.dataset.target;
      const base = "/ui/api/projects/" + encodeURIComponent(form.dataset.project);
      const unlock = lockSubmission(form);
      if (!unlock) return;
      try {
        let message;
        if (name === "block-task") {
          const bKind = String(fd.get("block_kind") || "external_wait").trim() || "external_wait";
          const payload = {reason: String(fd.get("reason") || "").trim(), block_kind: bKind};
          if (fd.get("defer_hours")) payload.defer_seconds = Number(fd.get("defer_hours")) * 3600;
          await postJson(base + "/tasks/" + encodeURIComponent(id) + "/block", payload);
          message = bKind === "parked" ? `已将 ${id} 标记为远期搁置` : `已将 ${id} 标记为等待外部条件`;
        } else if (name === "unblock-task") {
          const note = String(fd.get("note") || "").trim();
          const payload = note ? {note} : {};
          await postJson(base + "/tasks/" + encodeURIComponent(id) + "/unblock", payload);
          message = `已解除 ${id} 的外部阻塞`;
        } else if (name === "escalate-task") {
          const reason = String(fd.get("reason") || "").trim();
          const escalationKind = String(fd.get("escalation_kind") || "human_decision").trim();
          const payload = {reason, escalation_kind: escalationKind};
          const qText = String(fd.get("question") || "").trim();
          const optLabel = String(fd.get("option_label") || "").trim();
          const optAction = String(fd.get("option_action") || "requeue").trim();
          if (qText) {
            const qObj = {id: "operator_question", question: qText, options: []};
            if (optLabel) {
              qObj.options.push({label: optLabel, action: optAction, recommended: true});
            }
            payload.questions = [qObj];
          }
          await postJson(base + "/tasks/" + encodeURIComponent(id) + "/escalate", payload);
          message = `已将 ${id} 上报至需决策收件箱`;
        } else {
          const res = await postJson(base + "/goal-catalog/award", {
            node_ids: [id], evidence: fd.get("evidence").trim(), sync_github: fd.has("sync_github")
          });
          const completed = (res.completed_tasks || []).map(task => task.task_id).join("、");
          message = res.award?.awarded ? `已核销 ${id}` : `节点 ${id} 无需重复核销`;
          if (completed) message += " · 已完成任务 " + completed;
        }
        form.closest("dialog").close();
        if (name !== "award-node") recordRecentFocus(id, { reason: name });
        showToast(message, false);
        scheduleReload(650);
      } catch (err) {
        setDialogError(name + "-error", err.message);
      } finally {
        unlock();
      }
    });
  }
  let pendingCompleteCard = null;
  let pendingCompleteVersion = {};

  // Modals (wired to sidebar, desktop header, and mobile "更多" menu)
  const dlgNew = document.getElementById("dlg-new-task");
  const dlgPrompt = document.getElementById("dlg-worker-prompt");
  const dlgComplete = document.getElementById("dlg-complete-task");
  for (const btn of document.querySelectorAll(".js-trigger-new-task")) {
    btn.addEventListener("click", () => {
      if (topbarMenu) topbarMenu.open = false;
      setDialogError("new-task-error", "");
      dlgNew?.showModal();
    });
  }
  for (const btn of document.querySelectorAll(".js-trigger-prompt")) {
    btn.addEventListener("click", () => {
      if (topbarMenu) topbarMenu.open = false;
      dlgPrompt?.showModal();
    });
  }
  for (const btn of document.querySelectorAll(".js-close-dialog")) {
    btn.addEventListener("click", () => btn.closest("dialog")?.close());
  }

  document.getElementById("btn-copy-prompt")?.addEventListener("click", async () => {
    const txt = document.getElementById("worker-prompt-text")?.textContent || "";
    try {
      await navigator.clipboard.writeText(txt);
      showToast("已复制 Worker 执行指令", false);
      dlgPrompt?.close();
    } catch (_) {
      showToast("请手动全选复制", true);
    }
  });

  function applyEditCategoryFields(formEdit, editCatSel, labelsArr, isSemanticLocalId) {
    const optVals = Array.from(editCatSel.options).map((o) => String(o.value || "").trim()).filter(Boolean);
    const lblLowerMap = new Map(labelsArr.map((l) => [l.toLowerCase(), l]));
    let matchedCat = "";
    for (const ov of optVals) {
      if (lblLowerMap.has(ov.toLowerCase())) {
        matchedCat = ov;
        break;
      }
    }
    editCatSel.value = matchedCat;
    const otherLabels = labelsArr.filter((label) => label.toLowerCase() !== matchedCat.toLowerCase());
    const hint = document.getElementById("edit-task-category-hint");
    editCatSel.onchange = () => hint?.classList.toggle("hidden", !isSemanticLocalId || editCatSel.value === matchedCat);
    editCatSel.onchange();
    formEdit.dataset.initCategory = matchedCat;
    formEdit.dataset.initOtherLabels = JSON.stringify(otherLabels);
    document.getElementById("edit-task-labels").value = otherLabels.join(", ");
  }

  const mergeCategoryAndLabels = (catVal, manualList) => {
    const out = [];
    const seen = new Set();
    const pushUnique = (raw) => {
      const s = String(raw || "").trim();
      if (!s) return;
      const k = s.toLowerCase();
      if (seen.has(k)) return;
      seen.add(k);
      out.push(s);
    };
    if (catVal) pushUnique(catVal);
    for (const item of manualList) pushUnique(item);
    return out;
  };

  const splitIds = (s) => String(s || "").split(/[,\s，]+/).map((x) => x.trim()).filter(Boolean);
  const splitPaths = (s) => String(s || "").split(/\r?\n/).map((x) => x.trim()).filter(Boolean);
  const priorityError = "优先级必须是 0 到 10000 之间的整数";
  function readPriority(fd, errorId) {
    const raw = String(fd.get("priority") ?? "").trim();
    const value = Number(raw);
    if (!raw || !Number.isInteger(value) || value < 0 || value > 10000) {
      setDialogError(errorId, priorityError);
      return null;
    }
    return value;
  }
  for (const input of document.querySelectorAll('input[name="priority"]')) {
    input.addEventListener("invalid", () => {
      setDialogError(input.form.id === "form-new-task" ? "new-task-error" : "edit-task-error", priorityError);
    });
  }
  const formCancel = document.getElementById("form-cancel-task");
  formCancel?.addEventListener("submit", async (event) => {
    event.preventDefault();
    const unlock = lockSubmission(formCancel);
    if (!unlock) return;
    try {
      const {project, task} = formCancel.dataset;
      const reason = String(new FormData(formCancel).get("reason") || "").trim();
      await postJson(`/ui/api/projects/${encodeURIComponent(project)}/tasks/${encodeURIComponent(task)}/cancel`, {reason});
      formCancel.closest("dialog").close();
      reloadBoardPreservingDag();
    } catch (err) {
      setDialogError("cancel-task-error", "取消失败：" + err.message);
      unlock();
    }
  });

  const formNew = document.getElementById("form-new-task");
  if (formNew) {
    formNew.addEventListener("submit", async (e) => {
      e.preventDefault();
      const pid = formNew.dataset.project;
      const fd = new FormData(formNew);
      const splitLabels = (s) => String(s || "").split(/[,，]+/).map((x) => x.trim()).filter(Boolean);
      const acLines = String(fd.get("acceptance") || "").split(/\r?\n/).map((x) => x.trim()).filter(Boolean);
      const expAcLines = String(fd.get("exploratory_acceptance") || "").split(/\r?\n/).map((x) => x.trim()).filter(Boolean);
      const priority = readPriority(fd, "new-task-error");
      if (priority === null) return;
      const selectedCat = String(fd.get("category_label") || "").trim();
      const selectedTrack = String(fd.get("track") || "").trim();
      const payload = {
        title: String(fd.get("title") || "").trim(),
        priority,
        labels: mergeCategoryAndLabels(selectedCat, splitLabels(fd.get("labels"))),
        description: String(fd.get("description") || ""),
        depends_on: splitIds(fd.get("depends_on")),
        owned_paths: splitPaths(fd.get("owned_paths")),
        acceptance: acLines
      };
      if (expAcLines.length > 0) payload.exploratory_acceptance = expAcLines;
      if (selectedTrack) payload.track = selectedTrack;
      if (fd.get("blocked_reason")?.trim()) {
        payload.blocked_reason = fd.get("blocked_reason").trim();
        const bKind = String(fd.get("block_kind") || "").trim();
        if (bKind) payload.block_kind = bKind;
      }
      if (fd.get("defer_hours")) payload.defer_seconds = Number(fd.get("defer_hours")) * 3600;
      if (fd.get("max_auto_retries")) payload.max_auto_retries = Number(fd.get("max_auto_retries"));
      if (fd.has("sync_github")) payload.sync_github = true;
      const rawTid = String(fd.get("task_id") || "").trim();
      if (rawTid) payload.task_id = rawTid;
      const unlock = lockSubmission(formNew);
      if (!unlock) return;
      setDialogError("new-task-error", "");
      try {
        const created = await postJson(`/ui/api/projects/${encodeURIComponent(pid)}/tasks`, payload);
        dlgNew?.close();
        formNew.reset();
        const advanced = formNew.querySelector(".new-task-advanced");
        if (advanced) advanced.open = false;
        const createdId = (created && created.task && created.task.task_id) || rawTid || "";
        if (createdId) recordRecentFocus(createdId, { reason: "task_created" });
        const warnings = (created.warnings || []).join(" · ");
        const message = createdId ? `任务 ${createdId} 创建成功` : "任务创建成功";
        showToast(warnings ? message + " · " + warnings : message, false);
        const firstTaskGuide = document.getElementById("project-empty");
        if (firstTaskGuide && !firstTaskGuide.classList.contains("hidden") && !warnings) reloadBoardPreservingDag();
        else scheduleReload(warnings ? 2500 : 400);
      } catch (err) {
        setDialogError("new-task-error", "创建失败：" + err.message);
      } finally {
        unlock();
      }
    });
  }
  const formEdit = document.getElementById("form-edit-task");
  const dlgEdit = document.getElementById("dlg-edit-task");
  if (formEdit) {
    formEdit.addEventListener("submit", async (e) => {
      e.preventDefault();
      if (globalThis.__DCP_PRIMARY_UX__?.canSubmitEditTask && !globalThis.__DCP_PRIMARY_UX__.canSubmitEditTask(formEdit)) return;
      const submitSeq = formEdit.dataset.editSeq || "";
      const pid = formEdit.dataset.project;
      const fd = new FormData(formEdit);
      const tid = String(fd.get("task_id") || "").trim();
      const splitLabels = (s) => String(s || "").split(/[,，]+/).map((x) => x.trim()).filter(Boolean);
      const acLines = String(fd.get("acceptance") || "").split(/\r?\n/).map((x) => x.trim()).filter(Boolean);
      const expAcLines = String(fd.get("exploratory_acceptance") || "").split(/\r?\n/).map((x) => x.trim()).filter(Boolean);
      const curTitle = String(fd.get("title") || "").trim();
      const curPrio = readPriority(fd, "edit-task-error");
      if (curPrio === null) return;
      const editCatSel = document.getElementById("edit-task-category");
      const curCat = editCatSel ? String(fd.get("category_label") || "").trim() : "";
      const manualLabels = splitLabels(fd.get("labels"));
      const curLabels = editCatSel ? mergeCategoryAndLabels(curCat, manualLabels) : manualLabels;
      const curDeps = splitIds(fd.get("depends_on"));
      const curPaths = splitPaths(fd.get("owned_paths"));
      const curDesc = String(fd.get("description") || "").replace(/\r\n/g, "\n");
      const syncGh = !!document.getElementById("edit-task-sync-gh")?.checked;
      const payload = {};
      if (fd.get("max_auto_retries") !== formEdit.dataset.initRetries) payload.max_auto_retries = Number(fd.get("max_auto_retries"));
      if (curTitle !== (formEdit.dataset.initTitle || "")) payload.title = curTitle;
      if (String(curPrio) !== (formEdit.dataset.initPriority || "")) payload.priority = curPrio;
      const labelsChanged = editCatSel
        ? (curCat !== (formEdit.dataset.initCategory || "") || JSON.stringify(manualLabels) !== (formEdit.dataset.initOtherLabels || "[]"))
        : (JSON.stringify(curLabels) !== (formEdit.dataset.initLabels || "[]"));
      if (labelsChanged) payload.labels = curLabels;
      if (JSON.stringify(curDeps) !== (formEdit.dataset.initDepends || "[]")) payload.depends_on = curDeps;
      if (JSON.stringify(curPaths) !== (formEdit.dataset.initPaths || "[]")) payload.owned_paths = curPaths;
      if (JSON.stringify(acLines) !== (formEdit.dataset.initAcceptance || "[]")) payload.acceptance = acLines;
      if (JSON.stringify(expAcLines) !== (formEdit.dataset.initExploratoryAcceptance || "[]")) payload.exploratory_acceptance = expAcLines;
      const descStatus = formEdit.dataset.descStatus || "empty";
      const initDesc = (formEdit.dataset.initDescription || "").replace(/\r\n/g, "\n");
      const descModified = descStatus === "missing_cas" ? curDesc.trim().length > 0 : curDesc !== initDesc;
      if (descModified) {
        payload.description = curDesc;
        payload.expected_description_cas_sha256 = formEdit.dataset.descSha || null;
      }
      if (syncGh) payload.sync_github = true;
      const reason = String(fd.get("reason") || "").trim();
      if (reason) payload.reason = reason;
      if (Object.keys(payload).length === 0 || (Object.keys(payload).length === 1 && "reason" in payload)) {
        dlgEdit?.close();
        showToast("内容无变化", false);
        return;
      }
      const unlock = lockSubmission(formEdit);
      if (!unlock) return;
      setDialogError("edit-task-error", "");
      try {
        const res = await patchJson(`/ui/api/projects/${encodeURIComponent(pid)}/tasks/${encodeURIComponent(tid)}`, payload);
        const sameDialog = !globalThis.__DCP_PRIMARY_UX__?.isEditDialogCurrent || globalThis.__DCP_PRIMARY_UX__.isEditDialogCurrent(dlgEdit, formEdit, submitSeq);
        if (sameDialog) dlgEdit?.close();
        const ghSynced = !!(res.github_sync && res.github_sync.synced);
        const nothingToSync = res.github_sync?.reason === "no_github_fields_changed";
        if (syncGh && res.github_sync && !ghSynced && !nothingToSync) {
          const failure = { pid, tid, saved: res.changed, error: res.github_sync.error || res.github_sync.reason };
          window.history.replaceState({ ...window.history.state, githubWriteback: failure }, "");
          if (res.changed) {

            reloadBoardPreservingDag();
          } else {
            renderGithubRetry(failure);
          }
          return;
        }
        if ((ghSynced || nothingToSync) && window.history?.state?.githubWriteback?.tid === tid) {
          clearGithubRetry();
        }
        if (!res.changed && !ghSynced) {
          showToast("内容无变化", false);
          return;
        }
        const keys = Object.keys(res.diff || {});
        const ghNote = ghSynced
          ? " · 已回写 GitHub"
          : (res.warnings?.length ? " · " + res.warnings.join(" · ") : "");
        const summary = keys.length ? `已更新 ${tid}（${keys.join(", ")}）` : `已同步 ${tid}`;
        showToast(`${summary}${ghNote}`, false);
        scheduleReload(500);
      } catch (err) {
        const sameDialog = !globalThis.__DCP_PRIMARY_UX__?.isEditDialogCurrent || globalThis.__DCP_PRIMARY_UX__.isEditDialogCurrent(dlgEdit, formEdit, submitSeq);
        if (sameDialog) setDialogError("edit-task-error", "更新失败：" + err.message);
        else showToast(`更新 ${tid} 失败：` + err.message, true);
      } finally {
        unlock();
        if (formEdit.dataset.loading === "1" || formEdit.dataset.loading === "error") {
          const submitBtn = formEdit.querySelector?.('button[type="submit"]');
          if (submitBtn) submitBtn.disabled = true;
        }
      }
    });
  }

  function clearGithubRetry() {
    window.history.replaceState({ ...window.history.state, githubWriteback: null }, "");
    document.getElementById("github-writeback")?.classList.add("hidden");
  }

  function renderGithubRetry(failure) {
    const notice = document.getElementById("github-writeback");
    if (!notice || !failure || failure.pid !== activeProjectId) return;
    const message = notice.querySelector("span");
    const retry = document.getElementById("github-retry");
    message.textContent = `${failure.tid} · ${failure.saved ? "本地已保存，" : ""}GitHub 回写失败：${failure.error}`;
    notice.classList.remove("hidden");
    retry.onclick = async () => {
      retry.disabled = true;
      try {
        const result = await patchJson(`/ui/api/projects/${encodeURIComponent(failure.pid)}/tasks/${encodeURIComponent(failure.tid)}`, { sync_github: true });
        const nothingToSync = result.github_sync?.reason === "no_github_fields_changed";
        if (!result.github_sync?.synced && !nothingToSync) {
          throw new Error(result.github_sync?.error || result.github_sync?.reason || "未同步");
        }
        clearGithubRetry();
        const card = findTaskCard(failure.tid);
        invalidateTaskDetail(card);
        await syncLiveDagState({ forceInPlace: true });
        if (card && selectedTaskId === failure.tid && inspectorBodyEl) {
          await refreshInspectorBody(card, { retryStale: true });
        }
        showToast(failure.tid + (nothingToSync ? " 没有待回写字段" : " 已回写 GitHub"), false);
      } catch (err) {
        message.textContent = failure.tid + " · GitHub 回写重试失败：" + err.message;
      } finally {
        retry.disabled = false;
      }
    };
  }
  document.getElementById("github-dismiss")?.addEventListener("click", clearGithubRetry);
  renderGithubRetry(window.history?.state?.githubWriteback);

  const formComplete = document.getElementById("form-complete-task");
  if (formComplete) {
    formComplete.addEventListener("submit", async (e) => {
      e.preventDefault();
      const pid = formComplete.dataset.project;
      const tid = String(document.getElementById("complete-task-id")?.value || "").trim();
      const syncGh = !!document.getElementById("complete-task-sync-gh")?.checked;
      const submitBtn = document.getElementById("btn-confirm-complete");
      if (!pid || !tid) return;
      setDialogError("complete-task-error", "");
      if (submitBtn) submitBtn.disabled = true;
      try {
        const res = await postJson(
          `/ui/api/projects/${encodeURIComponent(pid)}/tasks/${encodeURIComponent(tid)}/complete`,
          { ...pendingCompleteVersion, sync_github: syncGh }
        );
        dlgComplete?.close();
        showSettlement(pendingCompleteCard, tid, res);
        pendingCompleteCard = null;
      } catch (err) {
        if (refreshOnConflict(err, dlgComplete)) return;
        setDialogError("complete-task-error", "完成失败：" + err.message);
      } finally {
        if (submitBtn) submitBtn.disabled = false;
      }
    });
  }

  // Live minute-level elapsed duration updates for active (claimed / verifying) tasks
  let elapsedTimerStarted = false;
  function ensureElapsedTimerRunning() {
    const active = cards.some((c) => c.dataset.statusBucket === "active" && c.dataset.liveRemoved !== "1" && Number(c.dataset.claimedAt) > 0);
    if (!active) return;
    refreshAllElapsedTimers();
    if (elapsedTimerStarted) return;
    elapsedTimerStarted = true;
    if (typeof window.setInterval === "function") {
      window.setInterval(() => { if (document.visibilityState !== "hidden") refreshAllElapsedTimers(); }, 30000);
    }
    if (typeof document.addEventListener === "function") {
      document.addEventListener("visibilitychange", () => { if (document.visibilityState !== "hidden") refreshAllElapsedTimers(); });
    }
  }
  ensureElapsedTimerRunning();

  // Fast, low-latency board/DAG freshness check (5s poll + foreground/focus/view-switch).
  // In DAG view, applies lightweight in-place state patches from /live-state while preserving
  // exact camera & selection (zero unsolicited page reloads). Outside DAG or when unavailable,
  // surfaces the calm floating sync pill so forms are never interrupted.
  function hideStaleBoardPrompt() {
    boardStaleBannerEl?.classList.add("hidden");
    if (typeof document.querySelectorAll === "function") {
      for (const btn of document.querySelectorAll(".js-trigger-refresh")) {
        btn.classList.remove("has-update");
      }
    }
  }

  boardStaleDismissBtn?.addEventListener("click", () => {
    dismissedBoardRevision = latestObservedBoardRevision || currentBoardRevision;
    hideStaleBoardPrompt();
  });

  function handleStaleBoardRevision(nextRevision, opts) {
    const compareBase = (opts && opts.compareToInitial) ? initialBoardRevision : currentBoardRevision;
    if (!nextRevision || !compareBase || nextRevision === compareBase) return false;
    latestObservedBoardRevision = nextRevision;
    if (reloadTimer || nextRevision === dismissedBoardRevision) return false;
    boardStaleBannerEl?.classList.remove("hidden");
    if (typeof document.querySelectorAll === "function") {
      for (const btn of document.querySelectorAll(".js-trigger-refresh")) {
        btn.classList.add("has-update");
      }
    }
    if (dagController && typeof dagController.setLiveSyncState === "function") {
      if (dagSyncMode !== "offline") setDagSync("stale", "有更新 · 点击同步");
    }
    return true;
  }

  function createSyntheticTaskCard(ds) {
    const el = document.createElement("article");
    el.className = "task-card hidden";
    el.tabIndex = 0;
    Object.assign(el.dataset, ds);
    el.dataset.synthetic = "1";
    const det = document.createElement("details");
    det.className = "task-details";
    det.dataset.lazyDetail = "1";
    det.dataset.project = activeProjectId;
    det.dataset.task = String(ds.taskId || "");
    const body = document.createElement("div");
    body.className = "details-body";
    det.append(body);
    el.append(det);
    return el;
  }

  function computeCurrentDagFilterCtx() {
    const view = document.body.dataset.view || "tasks";
    const statusVal = statusSelect ? statusSelect.value : "all";
    const scopeVal = scopeSelect ? scopeSelect.value : "all";
    const q = (searchInput ? searchInput.value : "").trim().toLowerCase();
    const terms = q ? q.split(/\s+/).filter(Boolean) : [];
    const isSubFiltering =
      statusVal !== "all" ||
      (scopeSelect && !scopeSelect.disabled && scopeVal !== "all") ||
      q.length > 0;
    document.body.dataset.subFiltering = isSubFiltering ? "1" : "0";
    const matchedIds = new Set();
    for (const card of cards) {
      const bucket = card.dataset.statusBucket || "";
      const scope = card.dataset.scope || "";
      const hay = !terms.length ? "" : (
        card.dataset.search ||
        [card.dataset.taskId, card.dataset.idText, card.dataset.aliases, card.dataset.title]
          .filter(Boolean)
          .join(" ")
      ).toLowerCase();
      const matchView = matchesBoardView(view, bucket, scope);
      const matchStatus = statusVal === "all" || bucket === statusVal;
      const matchScope = scopeVal === "all" || scope === scopeVal;
      const matchQuery = terms.length === 0 || terms.every((t) => hay.includes(t));
      if (matchView && matchStatus && matchScope && matchQuery && card.dataset.taskId) {
        matchedIds.add(card.dataset.taskId);
      }
    }
    return {
      view,
      isSubFiltering,
      statusVal,
      matchedIds,
      searchQuery: (searchInput ? searchInput.value : "").trim(),
    };
  }

  function applyLiveBoardSnapshot(liveData, healthRevision = healthActionRevision) {
    const strip = document.getElementById("board-health");
    if (strip && typeof liveData?.health_html === "string") {
      // A poll started before the action settled may still carry the old button.
      if (healthRevision !== healthActionRevision || strip.querySelector("[data-health-pending]")) return false;
      strip.innerHTML = liveData.health_html;
      const badge = document.getElementById("sidebar-bottlenecks");
      const count = liveData.counts?.bottlenecks;
      if (badge && Number.isInteger(count)) {
        badge.hidden = count === 0;
        badge.textContent = count ? "瓶颈 " + count : "";
      }
    }
    if (!liveData || typeof liveData !== "object" || !Array.isArray(liveData.tasks)) {
      return false;
    }
    const incomingById = new Map();
    for (const rawDs of liveData.tasks) {
      if (rawDs && typeof rawDs === "object" && typeof rawDs.taskId === "string" && rawDs.taskId) {
        incomingById.set(rawDs.taskId, rawDs);
      }
    }

    // Operation outcomes and observations can change without changing tasks.updated_at.
    let selectedChanged = false;
    if (liveData.revision && liveData.revision !== currentBoardRevision && selectedTaskId) {
      invalidateTaskDetail(cardById.get(selectedTaskId));
      selectedChanged = true;
    }
    for (const card of cards) {
      const tid = card.dataset.taskId || "";
      if (!tid) continue;
      const prevTitle = card.dataset.title;
      const prevVersion = card.dataset.taskVersion;
      const prevState = card.dataset.state || "";
      const prevBucket = card.dataset.statusBucket || "";
      const prevRework = card.dataset.isRework || card.dataset.rework || "0";
      const prevPreland = card.dataset.prelandStatus || "";
      const prevPrelandLabel = card.dataset.prelandLabel || "";
      const nextDs = incomingById.get(tid);
      if (nextDs) {
        incomingById.delete(tid);
        const updates = Object.entries(nextDs).filter(([key, value]) => (card.dataset[key] ?? "") !== String(value));
        if (!updates.length && !card.dataset.liveRemoved) continue;
        if (card.dataset.liveRemoved) delete card.dataset.liveRemoved;
        for (const [key, value] of updates) card.dataset[key] = value;
        indexTaskCard(card);
      } else {
        if (card.dataset.liveRemoved) continue;
        card.dataset.liveRemoved = "1";
        card.dataset.state = "cancelled";
        card.dataset.statusBucket = "cancelled";
        card.dataset.isTerminal = "1";
        card.dataset.prelandStatus = "";
        card.dataset.prelandLabel = "";
        card.dataset.prelandTip = "";
      }
      const titleChanged = prevTitle !== card.dataset.title;
      if (titleChanged) {
        const title = card.querySelector?.(".task-title");
        if (title) title.textContent = card.dataset.title;
      }
      const changed = titleChanged || prevVersion !== card.dataset.taskVersion ||
        (card.dataset.state || "") !== prevState ||
        (card.dataset.statusBucket || "") !== prevBucket ||
        (card.dataset.isRework || "0") !== prevRework ||
        (card.dataset.prelandStatus || "") !== prevPreland ||
        (card.dataset.prelandLabel || "") !== prevPrelandLabel;
      if (changed) {
        invalidateTaskDetail(card);
        if (tid === selectedTaskId) selectedChanged = true;
      }
    }

    const wasEmpty = Number(document.body.dataset.projectTaskCount ?? cards.length) === 0;
    const taskCount = liveData.project_task_count ?? liveData.tasks.length;
    document.body.dataset.projectTaskCount = String(taskCount);
    document.getElementById("project-empty")?.classList.toggle("hidden", taskCount > 0);

    // Add newly created tasks only in live-sync layouts (DAG/Board); avoid detached ghost cards in List view.
    const layoutMode = effectiveLayoutMode();
    if (isLiveSyncLayout(layoutMode)) {
      livePoolIncomplete = false;
      for (const [, nextDs] of incomingById.entries()) {
        const syn = createSyntheticTaskCard(nextDs);
        cards.push(syn);
        indexTaskCard(syn);
      }
    } else if (incomingById.size > 0) {
      livePoolIncomplete = true;
    }

    if (typeof liveData.revision === "string" && liveData.revision) {
      currentBoardRevision = liveData.revision;
      latestObservedBoardRevision = liveData.revision;
      if (initialBoardRevision && liveData.revision !== initialBoardRevision) {
        ssrDomStaleRevision = liveData.revision;
      }
      dismissedBoardRevision = "";
    }
    const srvTime = Number(liveData.server_time);
    if (Number.isFinite(srvTime) && srvTime > 0) {
      serverTimeBase = srvTime;
      clientTimeBase = Date.now() / 1000;
    }
    ensureElapsedTimerRunning();

    hideStaleBoardPrompt();

    if (layoutMode === "dag") {
      if (wasEmpty !== (taskCount === 0)) applyFilters();
      const ctrl = taskCount > 0 ? getDagController() : dagController;
      const filterCtx = computeCurrentDagFilterCtx();
      if (ctrl && typeof ctrl.syncCards === "function") {
        ctrl.syncCards(cards, { filterCtx });
        if (mobileDag?.open && !mobileSheet.hidden) showMobileTask(mobileSheet.dataset.taskId, true);
        if (headerCountEl && ["tasks", "goal"].includes(filterCtx.view)) {
          const sum = ctrl.getScopeSummary();
          headerCountEl.textContent = String(filterCtx.isSubFiltering ? sum.matched : sum.total);
        }
      }
    } else if (layoutMode === "board") {
      dagCardsStale = !!dagController;
      applyFilters();
    }

    // Sync sidebar badges after layout re-render so live counts are never overwritten by SSR syncInboxCounts()
    const cnts = liveData.counts && typeof liveData.counts === "object" ? liveData.counts : null;
    if (cnts && typeof document.querySelector === "function") {
      const sbInbox = document.getElementById("sidebar-inbox-count");
      if (sbInbox && Number.isFinite(Number(cnts.inbox))) {
        sbInbox.textContent = String(cnts.inbox);
        sbInbox.classList.toggle("sb-badge-warn", Number(cnts.inbox) > 0);
      }
      const sbTasks = document.querySelector('.sb-nav .js-nav-view[data-nav-view="tasks"] .sb-badge');
      if (sbTasks && Number.isFinite(Number(cnts.total))) sbTasks.textContent = String(cnts.total);
      if (Number.isInteger(cnts.inbox)) syncProjectCounts(cnts.inbox, cnts.open);
      const goalBadge = document.querySelector('.sb-nav .js-nav-view[data-nav-view="goal"] .sb-badge');
      if (goalBadge && Number.isInteger(cnts.goal_open_cnt)) goalBadge.textContent = String(cnts.goal_open_cnt);
      const sbReview = document.querySelector('.sb-nav .js-nav-view[data-nav-view="review"] .sb-badge');
      if (sbReview && Number.isFinite(Number(cnts.review))) sbReview.textContent = String(cnts.review);
    }

    if (selectedTaskId && document.body?.dataset?.inspectorOpen === "1") {
      const selCard = cardById.get(selectedTaskId);
      if (selCard) {
        renderInspectorBadges(selCard);
        if (inspectorTitleEl) inspectorTitleEl.textContent = selCard.dataset.title || "";
        if (selectedChanged && inspectorBodyEl && typeof loadTaskDetail === "function") {
          refreshInspectorBody(selCard);
        }
      }
    }
    return true;
  }

  async function syncLiveDagState(opts) {
    const so = opts || {};
    const layoutMode = effectiveLayoutMode();
    if (!activeProjectId || typeof fetch !== "function" || liveStateSyncing) return false;
    if (!so.forceInPlace && !isLiveSyncLayout(layoutMode)) return false;
    if (hasBlockingModalDialogOpen() || (layoutMode === "dag" && dagController?.isInteracting?.())) return false;
    liveStateSyncing = true;
    liveSyncSequence++;
    const healthRevision = healthActionRevision;
    if (layoutMode === "dag") {
      setDagSync("syncing", "同步中…");
    }
    try {
      const resp = await fetch(`/ui/api/projects/${encodeURIComponent(activeProjectId)}/live-state`, {
        headers: { Accept: "application/json" },
        cache: "no-store",
      });
      if (!resp?.ok) throw new Error("live-state");
      const data = await resp.json();
      if (!Array.isArray(data?.tasks)) throw new Error("live-state");
      const ok = applyLiveBoardSnapshot(data, healthRevision);
      if (ok) setDagSync("live", "实时同步");
      else setDagSync("stale", "等待同步 · 重试");
      if (ok && so.userTriggered) {
        showToast(effectiveLayoutMode() === "board" ? "看板已同步最新状态" : "依赖图已同步最新状态", false);
      }
      return ok;
    } catch (_) {
      setDagSync("offline", "同步失败 · 重试");
      if (so.userTriggered) showToast("同步失败，请重试。", true);
      return false;
    } finally {
      liveStateSyncing = false;
      runPendingBoardCheck();
    }
  }

  function runPendingBoardCheck() {
    if (forcedBoardCheckPending && !boardVersionChecking && !liveStateSyncing) {
      forcedBoardCheckPending = false;
      checkBoardVersion({ force: true });
    }
  }

  async function checkBoardVersion(opts) {
    if (!activeProjectId || !currentBoardRevision || typeof fetch !== "function") return null;
    const force = !!(opts && opts.force);
    if (boardVersionChecking || liveStateSyncing) {
      if (force) forcedBoardCheckPending = true;
      return null;
    }
    const nowMs = Date.now();
    if (!force && lastBoardVersionCheckAt > 0 && (nowMs - lastBoardVersionCheckAt) < BOARD_POLL_MIN_GAP_MS) {
      return null;
    }
    const syncSequence = liveSyncSequence;
    boardVersionChecking = true;
    lastBoardVersionCheckAt = nowMs;
    try {
      const selected = document.body.dataset.inspectorOpen === "1" ? selectedTaskId : null;
      const resp = await fetch(`/ui/api/projects/${encodeURIComponent(activeProjectId)}/board-version`, {
        headers: { Accept: "application/json" },
        cache: "no-store",
      });
      if (!resp?.ok) throw new Error("board-version");
      const data = await resp.json();
      if (!data || typeof data.revision !== "string" || !data.revision) throw new Error("board-version");
      if (syncSequence !== liveSyncSequence || liveStateSyncing) return null;
      if (data.revision !== currentBoardRevision) {
        const layoutMode = effectiveLayoutMode();
        if (!isDesktopShell() && !hasBlockingModalDialogOpen() && data.revision !== latestObservedBoardRevision) {
          for (const det of document.querySelectorAll("details.task-details[open]")) {
            const card = det.closest(".task-card");
            if (card) { invalidateTaskDetail(card); loadTaskDetail(card).catch(() => {}); }
          }
        }
        if (
          (isLiveSyncLayout(layoutMode) || selected) &&
          !hasBlockingModalDialogOpen() &&
          !(layoutMode === "dag" && dagController?.isInteracting?.())
        ) {
          const patched = await syncLiveDagState({ forceInPlace: !!selected });
          if (patched && isLiveSyncLayout(layoutMode)) return data.revision;
        }
        handleStaleBoardRevision(data.revision, { compareToInitial: !isLiveSyncLayout(layoutMode) });
      } else if (!liveStateSyncing) {
        setDagSync("live", "实时同步");
      }
      return data.revision;
    } catch (_) {
      if (syncSequence === liveSyncSequence && !liveStateSyncing) setDagSync("offline", "同步失败 · 重试");
      return null;
    } finally {
      boardVersionChecking = false;
      runPendingBoardCheck();
    }
  }

  if (activeProjectId && currentBoardRevision) {
    if (typeof window.setInterval === "function") {
      window.setInterval(() => {
        if (document.visibilityState !== "hidden") {
          checkBoardVersion();
        }
      }, BOARD_POLL_INTERVAL_MS);
    }
    if (typeof document.addEventListener === "function") {
      document.addEventListener("visibilitychange", () => {
        if (document.visibilityState !== "hidden") {
          checkBoardVersion({ force: true });
        }
      });
    }
    if (typeof window.addEventListener === "function") {
      window.addEventListener("focus", () => {
        if (document.visibilityState !== "hidden") {
          checkBoardVersion({ force: true });
        }
      });
      window.addEventListener("pageshow", (ev) => {
        if (ev && ev.persisted) {
          checkBoardVersion({ force: true });
        }
      });
    }
  }

  if (typeof window !== "undefined") {
    window.__DCP_BOARD_SYNC__ = {
      checkBoardVersion,
      handleStaleBoardRevision,
      hideStaleBoardPrompt,
      syncLiveDagState,
      applyLiveBoardSnapshot,
    };
  }
})();
