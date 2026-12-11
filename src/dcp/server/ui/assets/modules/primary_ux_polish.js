/* Primary Workspace & Inspector UX helpers (auto-bundled after app.js by static.py).
 * Zero external dependencies, Strict CSP compliant. */
(function () {
  "use strict";

  let editReqSeq = 0;
  let editAbortCtrl = null;
  const boundEditDialogs = typeof WeakSet === "function" ? new WeakSet() : null;

  function getById(id) {
    return typeof document !== "undefined" && typeof document.getElementById === "function"
      ? document.getElementById(id)
      : null;
  }

  function ensureEditLoadingEl(formEdit) {
    let el = getById("edit-task-loading") || formEdit.querySelector?.(".edit-task-loading");
    if (el) return el;
    if (typeof document === "undefined" || typeof document.createElement !== "function") return null;
    el = document.createElement("div");
    el.id = "edit-task-loading";
    el.className = "edit-task-loading hidden";
    el.setAttribute("role", "status");
    el.setAttribute("aria-live", "polite");
    el.textContent = "正在加载任务详情…";
    const meta = formEdit.querySelector?.(".edit-task-meta");
    if (meta && typeof meta.after === "function") {
      meta.after(el);
    } else if (meta && meta.parentNode && typeof meta.parentNode.insertBefore === "function") {
      meta.parentNode.insertBefore(el, meta.nextSibling);
    } else if (typeof formEdit.prepend === "function") {
      formEdit.prepend(el);
    } else if (typeof formEdit.appendChild === "function") {
      formEdit.appendChild(el);
    }
    return el;
  }

  function setEditControlsDisabled(formEdit, disabled) {
    if (!formEdit || typeof formEdit.querySelectorAll !== "function") return;
    for (const el of formEdit.querySelectorAll("input, select, textarea, button")) {
      if (el.classList?.contains("js-close-dialog")) continue;
      if (el.type === "hidden") continue;
      el.disabled = !!disabled;
    }
  }

  function resetEditFormForLoading(formEdit, pid, tid) {
    formEdit.dataset.project = pid || "";
    for (const key of [
      "initRetries", "initTitle", "initPriority", "initLabels", "initCategory",
      "initOtherLabels", "initDepends", "initPaths", "initAcceptance",
      "initExploratoryAcceptance", "initDescription", "descStatus", "descSha",
    ]) {
      delete formEdit.dataset[key];
    }
    const idInput = getById("edit-task-id");
    if (idInput) idInput.value = tid || "";
    const idLabel = getById("edit-task-id-label");
    if (idLabel) idLabel.textContent = tid || "";
    for (const fieldId of [
      "edit-task-title", "edit-task-priority", "edit-task-labels", "edit-task-description",
      "edit-task-depends", "edit-task-paths", "edit-task-acceptance",
      "edit-task-exploratory-acceptance", "edit-task-reason",
    ]) {
      const f = getById(fieldId);
      if (f) f.value = "";
    }
    const retriesEl = formEdit.elements?.max_auto_retries || formEdit.querySelector?.('[name="max_auto_retries"]');
    if (retriesEl) retriesEl.value = "";
    const catSel = getById("edit-task-category");
    if (catSel) catSel.value = "";
    getById("edit-task-category-hint")?.classList?.add("hidden");
    getById("edit-task-desc-warn")?.classList?.add("hidden");
    const ghChk = getById("edit-task-sync-gh");
    if (ghChk) ghChk.checked = false;
    getById("edit-task-gh-wrap")?.classList?.add("hidden");
    const advanced = formEdit.querySelector?.("details");
    if (advanced) advanced.open = false;
  }

  function invalidateEditDialog(dlgEdit, formEdit) {
    editReqSeq += 1;
    if (editAbortCtrl) {
      try { editAbortCtrl.abort(); } catch (_) {}
      editAbortCtrl = null;
    }
    if (formEdit) {
      delete formEdit.dataset.loading;
      delete formEdit.dataset.editSeq;
      formEdit.removeAttribute?.("aria-busy");
      setEditControlsDisabled(formEdit, false);
      const loadingEl = getById("edit-task-loading") || formEdit.querySelector?.(".edit-task-loading");
      loadingEl?.classList?.add("hidden");
    }
    dlgEdit?.classList?.remove("is-loading");
  }

  function bindEditDialogClose(dlgEdit, formEdit) {
    if (!dlgEdit || typeof dlgEdit.addEventListener !== "function") return;
    if (boundEditDialogs) {
      if (boundEditDialogs.has(dlgEdit)) return;
      boundEditDialogs.add(dlgEdit);
    } else if (dlgEdit.__dcpEditCloseBound) {
      return;
    } else {
      dlgEdit.__dcpEditCloseBound = true;
    }
    dlgEdit.addEventListener("close", () => invalidateEditDialog(dlgEdit, formEdit));
  }

  function canSubmitEditTask(formEdit) {
    if (!formEdit) return false;
    if (formEdit.dataset?.loading === "1" || formEdit.dataset?.loading === "error") return false;
    const submitBtn = formEdit.querySelector?.('button[type="submit"]');
    return !submitBtn?.disabled;
  }

  function isEditDialogCurrent(dlgEdit, formEdit, seq) {
    return !!dlgEdit?.open && String(formEdit?.dataset?.editSeq || "") === String(seq || "");
  }

  async function openEditTaskDialog(editBtn, helpers) {
    if (!editBtn) return;
    const pid = editBtn.dataset?.project || "";
    const tid = editBtn.dataset?.task || "";
    const dlgEdit = getById("dlg-edit-task");
    const formEdit = getById("form-edit-task");
    if (!dlgEdit || !formEdit) return;

    const setDialogError = helpers?.setDialogError;
    bindEditDialogClose(dlgEdit, formEdit);

    const seq = ++editReqSeq;
    if (editAbortCtrl) {
      try { editAbortCtrl.abort(); } catch (_) {}
      editAbortCtrl = null;
    }
    const ctrl = typeof AbortController === "function" ? new AbortController() : null;
    editAbortCtrl = ctrl;

    formEdit.dataset.editSeq = String(seq);
    formEdit.dataset.loading = "1";
    formEdit.setAttribute?.("aria-busy", "true");
    dlgEdit.classList?.add("is-loading");
    resetEditFormForLoading(formEdit, pid, tid);
    setDialogError?.("edit-task-error", "");
    const loadingEl = ensureEditLoadingEl(formEdit);
    if (loadingEl) {
      loadingEl.textContent = "正在加载任务详情…";
      loadingEl.classList?.remove("hidden");
    }
    setEditControlsDisabled(formEdit, true);
    if (!dlgEdit.open) dlgEdit.showModal?.();

    const isCurrent = () => seq === editReqSeq && !!dlgEdit.open && formEdit.dataset.editSeq === String(seq);

    try {
      const fetchOpts = { headers: { Accept: "application/json" } };
      if (ctrl) fetchOpts.signal = ctrl.signal;
      const resp = await fetch(`/ui/api/projects/${encodeURIComponent(pid)}/tasks/${encodeURIComponent(tid)}/detail`, fetchOpts);
      const data = await resp.json().catch(() => ({}));
      if (!isCurrent()) return;
      if (!resp.ok || !data.task) {
        throw new Error(data.message || data.error || `HTTP ${resp.status}`);
      }
      const t = data.task;
      const descStatus = String(data.description_status || "empty");
      const descText = typeof data.description === "string" ? data.description : "";
      const descSha = String(data.description_cas_sha256 || "");
      const labelsArr = Array.isArray(t.labels) ? t.labels.map((x) => String(x || "").trim()).filter(Boolean) : [];
      const depsArr = Array.isArray(t.depends_on) ? t.depends_on.map((x) => String(x || "").trim()).filter(Boolean) : [];
      const pathsArr = Array.isArray(t.owned_paths) ? t.owned_paths.map((x) => String(x || "").trim()).filter(Boolean) : [];
      const acArr = Array.isArray(t.acceptance) ? t.acceptance.map((x) => String(x || "").trim()).filter(Boolean) : [];
      const rawExpAc = Array.isArray(t.exploratory_acceptance) ? t.exploratory_acceptance : [];
      const expAcArr = rawExpAc.map((x) => String(x || "").trim()).filter(Boolean);

      formEdit.dataset.project = pid;
      formEdit.dataset.initRetries = String(t.max_auto_retries);
      const retriesEl = formEdit.elements?.max_auto_retries || formEdit.querySelector?.('[name="max_auto_retries"]');
      if (retriesEl) retriesEl.value = formEdit.dataset.initRetries;
      formEdit.dataset.initTitle = t.title || "";
      formEdit.dataset.initPriority = String(t.priority ?? 60);
      formEdit.dataset.initLabels = JSON.stringify(labelsArr);
      formEdit.dataset.initDepends = JSON.stringify(depsArr);
      formEdit.dataset.initPaths = JSON.stringify(pathsArr);
      formEdit.dataset.initAcceptance = JSON.stringify(acArr);
      formEdit.dataset.initExploratoryAcceptance = JSON.stringify(expAcArr);
      formEdit.dataset.initDescription = descStatus === "missing_cas" ? "" : descText;
      formEdit.dataset.descStatus = descStatus;
      formEdit.dataset.descSha = descSha;

      const tidStr = t.task_id || tid;
      const idInput = getById("edit-task-id");
      if (idInput) idInput.value = tidStr;
      const localNum = t.local_number;
      const isSemanticLocalId = /^[A-Z][A-Z0-9]{1,11}-\d+$/.test(tidStr);
      const idLabel = localNum && !isSemanticLocalId && `T-${localNum}` !== tidStr
        ? `T-${localNum} (${tidStr})`
        : tidStr;
      const idLabelEl = getById("edit-task-id-label");
      if (idLabelEl) idLabelEl.textContent = idLabel;
      const titleEl = getById("edit-task-title");
      if (titleEl) titleEl.value = t.title || "";
      const prioEl = getById("edit-task-priority");
      if (prioEl) prioEl.value = String(t.priority ?? 60);

      const editCatSel = getById("edit-task-category");
      const labelsEl = getById("edit-task-labels");
      if (editCatSel && typeof helpers?.applyEditCategoryFields === "function") {
        helpers.applyEditCategoryFields(formEdit, editCatSel, labelsArr, isSemanticLocalId);
      } else if (editCatSel) {
        const optVals = Array.from(editCatSel.options || []).map((o) => String(o.value || "").trim()).filter(Boolean);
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
        const hint = getById("edit-task-category-hint");
        editCatSel.onchange = () => hint?.classList?.toggle("hidden", !isSemanticLocalId || editCatSel.value === matchedCat);
        editCatSel.onchange();
        formEdit.dataset.initCategory = matchedCat;
        formEdit.dataset.initOtherLabels = JSON.stringify(otherLabels);
        if (labelsEl) labelsEl.value = otherLabels.join(", ");
      } else {
        formEdit.dataset.initCategory = "";
        formEdit.dataset.initOtherLabels = JSON.stringify(labelsArr);
        if (labelsEl) labelsEl.value = labelsArr.join(", ");
      }

      const descInput = getById("edit-task-description");
      const descWarn = getById("edit-task-desc-warn");
      if (descInput) {
        if (descStatus === "missing_cas") {
          descInput.value = "";
          descInput.placeholder = "当前正文快照不可用；留空保存将保留原引用，输入新内容可覆盖恢复";
          descWarn?.classList?.remove("hidden");
        } else {
          descInput.value = descText;
          descInput.placeholder = "背景、设计约束、接口约定等";
          descWarn?.classList?.add("hidden");
        }
      }
      const depEl = getById("edit-task-depends");
      if (depEl) depEl.value = depsArr.join(", ");
      const pathEl = getById("edit-task-paths");
      if (pathEl) pathEl.value = pathsArr.join("\n");
      const acEl = getById("edit-task-acceptance");
      if (acEl) acEl.value = acArr.join("\n");
      const expAcInput = getById("edit-task-exploratory-acceptance");
      if (expAcInput) expAcInput.value = expAcArr.join("\n");
      const reasonEl = getById("edit-task-reason");
      if (reasonEl) reasonEl.value = "";

      const ghWrap = getById("edit-task-gh-wrap");
      const ghLabel = getById("edit-task-gh-label");
      const ghChk = getById("edit-task-sync-gh");
      const issueNum = t.issue_number || (/^gh-(\d+)$/.test(t.task_id || "") ? Number(t.task_id.slice(3)) : null);
      ghWrap?.classList?.toggle("hidden", formEdit.dataset.githubProvider !== "1");
      if (ghChk) ghChk.checked = false;
      if (ghLabel) {
        ghLabel.textContent = issueNum ? `同步回写 GitHub Issue #${issueNum}`
          : t.pending_issue_create ? "重试补建并关联 GitHub Issue" : "同时创建并关联 GitHub Issue";
      }

      delete formEdit.dataset.loading;
      formEdit.removeAttribute?.("aria-busy");
      dlgEdit.classList?.remove("is-loading");
      loadingEl?.classList?.add("hidden");
      setEditControlsDisabled(formEdit, false);
      setDialogError?.("edit-task-error", "");
    } catch (err) {
      if (!isCurrent()) return;
      formEdit.dataset.loading = "error";
      formEdit.removeAttribute?.("aria-busy");
      dlgEdit.classList?.remove("is-loading");
      loadingEl?.classList?.add("hidden");
      setEditControlsDisabled(formEdit, true);
      setDialogError?.("edit-task-error", "加载任务信息失败：" + String(err?.message || err));
    } finally {
      if (editAbortCtrl === ctrl) editAbortCtrl = null;
    }
  }

  function hydrateFrontmatterDepChips(root, findTaskCard) {
    if (!root || typeof root.querySelectorAll !== "function" || typeof findTaskCard !== "function") return;
    for (const chip of root.querySelectorAll(".fm-dep-chip[data-dep-issue]")) {
      const num = String(chip.dataset?.depIssue || "").trim();
      if (!/^\d+$/.test(num)) continue;
      const card = findTaskCard("#" + num);
      const canonicalTid = card?.dataset?.taskId || "";
      if (!canonicalTid) continue;
      chip.dataset.jumpTaskId = canonicalTid;
      chip.setAttribute?.("href", "?view=tasks&task=" + encodeURIComponent(canonicalTid));
      const isDone = card.dataset.state === "done";
      chip.classList?.toggle("chip-dep-done", isDone);
      chip.classList?.toggle("chip-dep-wait", !isDone);
      chip.title = `跳转到任务 #${num}（${isDone ? "已完成" : "待完成"}）`;
    }
  }

  function syncInspectorTaskUrl(tid) {
    if (!tid || typeof window === "undefined" || !window.history?.replaceState || !window.location?.href) return;
    const url = new URL(window.location.href);
    url.searchParams.set("task", tid);
    if (url.href !== window.location.href) {
      window.history.replaceState(window.history.state, "", url);
    }
  }

  function clearCopyFallback(container) {
    if (!container || typeof container.querySelectorAll !== "function") return;
    for (const box of container.querySelectorAll(".dcp-copy-fallback")) {
      box.remove?.();
    }
  }

  function mountFallbackBox(box, button, container) {
    const scope = container || button?.closest?.("#inspector-pane, dialog, .details-body") || null;
    if (scope) clearCopyFallback(scope);
    if (button?.classList?.contains("js-copy-task-id")) {
      const scroll = scope?.querySelector?.(".inspector-scroll") || getById("inspector-pane")?.querySelector?.(".inspector-scroll");
      if (scroll) {
        if (typeof scroll.prepend === "function") {
          scroll.prepend(box);
          return;
        }
        if (typeof scroll.insertBefore === "function") {
          scroll.insertBefore(box, scroll.firstChild || null);
          return;
        }
      }
    }
    const actionRow = button?.closest?.(".detail-actions, .actions-row");
    if (actionRow && typeof actionRow.after === "function") {
      actionRow.after(box);
      return;
    }
    if (actionRow && actionRow.parentNode && typeof actionRow.parentNode.insertBefore === "function") {
      actionRow.parentNode.insertBefore(box, actionRow.nextSibling);
      return;
    }
    if (scope && typeof scope.appendChild === "function") {
      scope.appendChild(box);
    }
  }

  async function copyTextWithFallback(opts) {
    const { text = "", button = null, container = null, label = "", multiline = false, showToast = null } = opts || {};
    if (!text) return false;
    let copied = false;
    if (typeof navigator !== "undefined" && navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
      try {
        await navigator.clipboard.writeText(text);
        copied = true;
      } catch (_) {
        copied = false;
      }
    }
    const scope = container || button?.closest?.("#inspector-pane, dialog, .details-body") || null;
    if (copied) {
      if (scope) clearCopyFallback(scope);
      if (button) {
        if (!button.dataset.copyOrigText) button.dataset.copyOrigText = button.textContent || "";
        button.textContent = "已复制";
        button.classList?.add("is-copied");
        button.dataset.copied = "1";
        if (typeof window !== "undefined" && typeof window.clearTimeout === "function") {
          window.clearTimeout(button._copyFeedbackTimer);
          button._copyFeedbackTimer = window.setTimeout(() => {
            if (button.dataset.copyOrigText) button.textContent = button.dataset.copyOrigText;
            button.classList?.remove("is-copied");
            delete button.dataset.copied;
          }, 1800);
        }
      }
      if (typeof showToast === "function") {
        showToast(label ? `已复制${label}` : "已复制", false);
      }
      return true;
    }

    if (typeof document === "undefined" || typeof document.createElement !== "function") return false;
    const box = document.createElement("div");
    box.className = "dcp-copy-fallback";
    box.setAttribute("role", "region");
    box.setAttribute("aria-label", label ? `手动复制${label}` : "手动复制区域");
    box.dataset.copyFallback = "1";

    const head = document.createElement("div");
    head.className = "dcp-copy-fallback-head";
    const hint = document.createElement("span");
    hint.className = "dcp-copy-fallback-hint";
    hint.textContent = `剪贴板不可用，请按 Cmd/Ctrl+C 手动复制${label || "内容"}：`;
    const closeBtn = document.createElement("button");
    closeBtn.type = "button";
    closeBtn.className = "btn btn-subtle btn-xs dcp-copy-fallback-close";
    closeBtn.textContent = "关闭";
    closeBtn.setAttribute("aria-label", "关闭手动复制框");
    closeBtn.addEventListener("click", () => {
      box.remove?.();
      button?.focus?.({ preventScroll: true });
    });
    head.append(hint, closeBtn);

    const field = document.createElement(multiline ? "textarea" : "input");
    if (!multiline) field.type = "text";
    else field.rows = Math.min(6, Math.max(2, String(text).split("\n").length + 1));
    field.readOnly = true;
    field.setAttribute("readonly", "");
    field.className = "dcp-copy-fallback-field text-input";
    field.setAttribute("aria-label", label ? `手动复制${label}` : "手动复制内容");
    field.value = text;
    field.addEventListener("click", () => field.select?.());

    box.append(head, field);
    mountFallbackBox(box, button, scope);
    field.focus?.({ preventScroll: false });
    field.select?.();
    if (typeof field.setSelectionRange === "function") {
      try { field.setSelectionRange(0, String(text).length); } catch (_) {}
    }
    return false;
  }

  function renderInspectorIdCopyButton(inspectorIdEl, tid, helpers) {
    if (!inspectorIdEl || !tid || typeof document === "undefined" || typeof document.createElement !== "function") return;
    if (typeof inspectorIdEl.querySelectorAll === "function") {
      for (const oldBtn of inspectorIdEl.querySelectorAll(".js-copy-task-id")) oldBtn.remove?.();
    }
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "btn btn-subtle btn-xs inspector-copy-id-btn js-copy-task-id";
    btn.dataset.taskId = tid;
    btn.textContent = "复制任务 ID";
    btn.title = "复制内部任务 ID：" + tid;
    btn.setAttribute("aria-label", "复制任务 ID");
    btn.addEventListener("click", async (e) => {
      e?.stopPropagation?.();
      await copyTextWithFallback({
        text: tid,
        button: btn,
        container: inspectorIdEl.closest?.("#inspector-pane") || getById("inspector-pane"),
        label: "任务 ID",
        multiline: false,
        showToast: helpers?.showToast,
      });
    });
    inspectorIdEl.append(btn);
  }

  const api = {
    openEditTaskDialog,
    canSubmitEditTask,
    isEditDialogCurrent,
    hydrateFrontmatterDepChips,
    syncInspectorTaskUrl,
    renderInspectorIdCopyButton,
    copyTextWithFallback,
    clearCopyFallback,
  };
  globalThis.__DCP_PRIMARY_UX__ = api;

  // Startup reconciliation for SSR-inlined details and synchronously opened inspector
  if (typeof document !== "undefined" && typeof document.querySelectorAll === "function") {
    const cards = Array.from(document.querySelectorAll(".task-card"));
    if (cards.length > 0) {
      const lookup = new Map();
      for (const card of cards) {
        const tid = card.dataset?.taskId || "";
        if (tid) lookup.set(tid, card);
        const issueNum = (card.dataset?.issueNumber || "").trim();
        if (issueNum && !lookup.has("#" + issueNum)) lookup.set("#" + issueNum, card);
        for (const alias of (card.dataset?.aliases || "").split(" ")) {
          if (alias && !lookup.has(alias)) lookup.set(alias, card);
        }
      }
      const findCard = (id) => {
        if (!id) return null;
        const hit = lookup.get(id);
        if (hit) return hit;
        const m = /^#(\d+)$/.exec(String(id).trim());
        return m ? lookup.get("gh-" + m[1]) || null : null;
      };
      hydrateFrontmatterDepChips(document, findCard);
    }
    if (document.body?.dataset?.inspectorOpen === "1") {
      const inspectorIdEl = getById("inspector-id");
      const selCard = document.querySelector?.(".task-card.is-selected");
      if (inspectorIdEl && selCard?.dataset?.taskId && !inspectorIdEl.querySelector?.(".js-copy-task-id")) {
        renderInspectorIdCopyButton(inspectorIdEl, selCard.dataset.taskId);
      }
    }
  }
})();
