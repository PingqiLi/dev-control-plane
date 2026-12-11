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

  const tabBtns = Array.from(dlg.querySelectorAll ? dlg.querySelectorAll("[data-prompt-mode]") : []);
  const workerPanel = document.getElementById("prompt-panel-worker");
  const goalPanel = document.getElementById("prompt-panel-goal");
  const workerTaskInput = document.getElementById("worker-prompt-task-id");
  const goalSelect = document.getElementById("worker-prompt-goal-select");
  const goalTaskInput = document.getElementById("worker-prompt-goal-task-id");
  const goalMeta = document.getElementById("worker-prompt-goal-meta");

  const targetsById = new Map();
  const goalTargets = Array.isArray(cfg.goal?.targets) ? cfg.goal.targets : [];
  for (const t of goalTargets) {
    if (t && typeof t.id === "string" && t.id) {
      targetsById.set(t.id, t);
    }
  }

  let mode = cfg.default_mode === "goal" ? "goal" : "worker";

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

  function renderPrompt() {
    if (dlg.dataset) dlg.dataset.promptMode = mode;
    for (const btn of tabBtns) {
      const active = btn.dataset?.promptMode === mode;
      btn.classList?.toggle("is-active", active);
      btn.setAttribute?.("aria-selected", active ? "true" : "false");
    }
    workerPanel?.classList?.toggle("hidden", mode !== "worker");
    goalPanel?.classList?.toggle("hidden", mode !== "goal");

    if (mode === "worker") {
      const tid = String(workerTaskInput?.value || "").trim();
      const autoTpl = String(cfg.worker?.auto ?? promptText.dataset?.autoTemplate ?? "");
      const targetTpl = String(cfg.worker?.targeted ?? promptText.dataset?.targetedTemplate ?? autoTpl);
      promptText.textContent = tid ? targetTpl.split("__TASK_ID__").join(tid) : autoTpl;
      return;
    }

    const selectedId = String(goalSelect?.value || "__custom__");
    const customIds = normalizeIds(goalTaskInput?.value || "");
    if (selectedId !== "__custom__" && targetsById.has(selectedId) && !customIds) {
      const target = targetsById.get(selectedId);
      promptText.textContent = String(target.prompt || "");
      if (goalMeta) {
        const desc = String(target.description || "").trim();
        goalMeta.textContent = desc;
        goalMeta.classList?.toggle("hidden", !desc);
      }
      return;
    }

    const customTpl = String(cfg.goal?.custom_template || "");
    const replacement = customIds || "<TARGET_TASK_ID>";
    promptText.textContent = customTpl.split("__TARGET_ID__").join(replacement);
    if (goalMeta) {
      goalMeta.textContent = "";
      goalMeta.classList?.add("hidden");
    }
  }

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
