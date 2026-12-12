(function () {
  "use strict";
  if (typeof document === "undefined") return;
  const dlg = document.getElementById("dlg-worker-prompt");
  const configEl = document.getElementById("worker-prompt-config");
  const promptText = document.getElementById("worker-prompt-text");
  if (!dlg || !configEl || !promptText) return;

  let cfg = null;
  try {
    cfg = JSON.parse(configEl.value || configEl.textContent || "{}");
  } catch (_) {
    return;
  }
  if (!cfg || typeof cfg !== "object") return;

  const EMPTY_CUSTOM_GOAL_ERROR = "请先填写目标任务 ID";
  const EMPTY_CUSTOM_GOAL_PLACEHOLDER =
    "请先填写目标任务 ID（多个用逗号分隔，例如 REL-9），填写后即可生成可复制的 Goal 闭环指令。";

  const tabBtns = Array.from(dlg.querySelectorAll ? dlg.querySelectorAll("[data-prompt-mode]") : []);
  const workerPanel = document.getElementById("prompt-panel-worker");
  const goalPanel = document.getElementById("prompt-panel-goal");
  const workerTaskInput = document.getElementById("worker-prompt-task-id");
  const goalSelect = document.getElementById("worker-prompt-goal-select");
  const goalTaskInput = document.getElementById("worker-prompt-goal-task-id");
  const goalError = document.getElementById("worker-prompt-goal-error");
  const goalMeta = document.getElementById("worker-prompt-goal-meta");
  const copyBtn = document.getElementById("btn-copy-prompt");

  const targetsById = new Map();
  const goalTargets = Array.isArray(cfg.goal?.targets) ? cfg.goal.targets : [];
  for (const t of goalTargets) {
    if (t && typeof t.id === "string" && t.id) {
      targetsById.set(t.id, t);
    }
  }

  let mode = cfg.default_mode === "goal" ? "goal" : "worker";

  function showToast(msg, isErr) {
    const toast = document.getElementById("status-toast");
    if (!toast) return;
    toast.textContent = msg;
    toast.classList?.toggle("error", Boolean(isErr));
  }

  function normalizeIds(raw) {
    const out = [];
    const seen = new Set();
    for (const part of String(raw || "").split(/[,，\s]+/)) {
      const s = part.trim();
      if (!s || seen.has(s)) continue;
      seen.add(s);
      out.push(s);
    }
    return out.join(", ");
  }

  function resolvePromptState() {
    if (mode === "worker") {
      const tid = String(workerTaskInput?.value || "").trim();
      const autoTpl = String(cfg.worker?.auto ?? promptText.dataset?.autoTemplate ?? "");
      const targetTpl = String(cfg.worker?.targeted ?? promptText.dataset?.targetedTemplate ?? autoTpl);
      return {
        canCopy: true,
        isEmptyCustomGoal: false,
        text: tid ? targetTpl.split("__TASK_ID__").join(tid) : autoTpl,
        meta: "",
        error: "",
        receipt: tid ? `已复制 Worker 执行指令（${tid}）` : "已复制 Worker 执行指令",
      };
    }

    const selectedId = String(goalSelect?.value || "__custom__");
    const customIds = normalizeIds(goalTaskInput?.value || "");
    if (selectedId !== "__custom__" && targetsById.has(selectedId) && !customIds) {
      const target = targetsById.get(selectedId);
      const targetName = String(target.name || target.label || selectedId).trim();
      return {
        canCopy: true,
        isEmptyCustomGoal: false,
        text: String(target.prompt || ""),
        meta: String(target.description || "").trim(),
        error: "",
        receipt: targetName ? `已复制 Goal 闭环指令（${targetName}）` : "已复制 Goal 闭环指令",
      };
    }

    if (!customIds) {
      return {
        canCopy: false,
        isEmptyCustomGoal: true,
        text: EMPTY_CUSTOM_GOAL_PLACEHOLDER,
        meta: "",
        error: EMPTY_CUSTOM_GOAL_ERROR,
        receipt: "",
      };
    }

    const customTpl = String(cfg.goal?.custom_template || "");
    // Keep the normalized comma-separated list a single shell argument.
    const anchorArg = "'" + customIds.split("'").join("'\"'\"'") + "'";
    return {
      canCopy: true,
      isEmptyCustomGoal: false,
      text: customTpl.replace(/__TARGET_(ID|ARG)__/g, (_, kind) => kind === "ARG" ? anchorArg : customIds),
      meta: "",
      error: "",
      receipt: `已复制 Goal 闭环指令（${customIds}）`,
    };
  }

  function renderPrompt() {
    if (dlg.dataset) dlg.dataset.promptMode = mode;
    for (const btn of tabBtns) {
      const active = btn.dataset?.promptMode === mode;
      btn.classList?.toggle("is-active", active);
      btn.setAttribute?.("aria-selected", active ? "true" : "false");
    }
    workerPanel?.classList?.toggle("hidden", mode !== "worker");
    goalPanel?.classList?.toggle("hidden", mode !== "goal");

    const state = resolvePromptState();
    promptText.textContent = state.text;
    promptText.classList?.toggle("is-empty", state.isEmptyCustomGoal);

    if (goalMeta) {
      goalMeta.textContent = state.meta;
      goalMeta.classList?.toggle("hidden", !state.meta);
    }
    if (goalError) {
      goalError.textContent = state.error || EMPTY_CUSTOM_GOAL_ERROR;
      goalError.classList?.toggle("hidden", !state.isEmptyCustomGoal);
    }
    if (goalTaskInput) {
      goalTaskInput.classList?.toggle("is-invalid", state.isEmptyCustomGoal);
      goalTaskInput.setAttribute?.("aria-invalid", state.isEmptyCustomGoal ? "true" : "false");
    }
    if (copyBtn) {
      copyBtn.disabled = !state.canCopy;
      copyBtn.setAttribute?.("aria-disabled", state.canCopy ? "false" : "true");
    }
  }

  // Preempt app.js's bubble-phase listener on #btn-copy-prompt via capture on #dlg-worker-prompt.
  dlg.addEventListener(
    "click",
    async (event) => {
      const btn = copyBtn || document.getElementById("btn-copy-prompt");
      if (!btn) return;
      const rawTarget = event.target;
      const hitCopy =
        rawTarget === btn ||
        (rawTarget && typeof rawTarget.closest === "function" && rawTarget.closest("#btn-copy-prompt") === btn);
      if (!hitCopy) return;
      event.preventDefault?.();
      event.stopPropagation?.();
      event.stopImmediatePropagation?.();
      const state = resolvePromptState();
      if (!state.canCopy) {
        renderPrompt();
        goalTaskInput?.focus?.();
        showToast(state.error || EMPTY_CUSTOM_GOAL_ERROR, true);
        return;
      }
      try {
        if (typeof navigator === "undefined" || !navigator.clipboard?.writeText) {
          throw new Error("clipboard unavailable");
        }
        await navigator.clipboard.writeText(state.text);
        showToast(state.receipt, false);
        dlg.close?.();
      } catch (_) {
        showToast("复制失败，请手动全选复制", true);
      }
    },
    true
  );

  for (const btn of tabBtns) {
    btn.addEventListener("click", () => {
      const next = btn.dataset?.promptMode === "goal" ? "goal" : "worker";
      if (next === mode) return;
      mode = next;
      renderPrompt();
    });
    btn.addEventListener("keydown", (event) => {
      if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
      event.preventDefault();
      const idx = tabBtns.indexOf(btn);
      if (idx < 0 || tabBtns.length < 2) return;
      const nextIdx = (idx + (event.key === "ArrowRight" ? 1 : -1) + tabBtns.length) % tabBtns.length;
      const nextBtn = tabBtns[nextIdx];
      mode = nextBtn.dataset?.promptMode === "goal" ? "goal" : "worker";
      renderPrompt();
      nextBtn.focus?.();
    });
  }

  workerTaskInput?.addEventListener("input", () => {
    mode = "worker";
    renderPrompt();
  });

  goalSelect?.addEventListener("change", () => {
    mode = "goal";
    if (goalSelect.value === "__custom__") {
      goalTaskInput?.focus?.();
    } else if (goalTaskInput && String(goalTaskInput.value || "").trim()) {
      goalTaskInput.value = "";
    }
    renderPrompt();
  });

  goalTaskInput?.addEventListener("input", () => {
    mode = "goal";
    const hasCustom = Boolean(String(goalTaskInput.value || "").trim());
    if (hasCustom && goalSelect && goalSelect.value !== "__custom__") {
      goalSelect.value = "__custom__";
    }
    renderPrompt();
  });

  renderPrompt();
})();
