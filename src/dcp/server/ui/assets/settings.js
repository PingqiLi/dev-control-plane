(function () {
  "use strict";
  const themes = ["system", "light", "dark"];
  const names = {system: "跟随系统", light: "浅色", dark: "深色"};
  const root = document.documentElement;
  let theme = "system";
  try {
    // Reuse the pre-paint choice, falling back if the early script failed to load.
    const saved = root.dataset.theme || localStorage.getItem("dcp_ui_theme");
    if (themes.includes(saved)) theme = saved;
  } catch (_) {}
  const media = window.matchMedia?.("(prefers-color-scheme: dark)");
  const switches = document.querySelectorAll(".js-toggle-theme");
  function paint() {
    root.dataset.theme = theme;
    root.dataset.systemScheme = media?.matches ? "dark" : "light";
    const nextName = names[themes[(themes.indexOf(theme) + 1) % 3]];
    const tip = "主题：" + names[theme] + "，切换到" + nextName;
    for (const button of switches) {
      button.dataset.themeMode = theme;
      const lbl = button.querySelector?.(".theme-label");
      if (lbl) lbl.textContent = names[theme];
      else if (!button.querySelector?.("svg")) button.textContent = names[theme];
      button.setAttribute("aria-label", tip);
      button.title = tip;
    }
  }
  paint();
  media?.addEventListener?.("change", paint);
  for (const button of switches) button.addEventListener("click", () => {
    theme = themes[(themes.indexOf(theme) + 1) % 3];
    try { localStorage.setItem("dcp_ui_theme", theme); } catch (_) {}
    paint();
  });

  const promptInput = document.getElementById("worker-prompt-task-id");
  const promptText = document.getElementById("worker-prompt-text");
  if (promptInput && promptText) {
    promptInput.addEventListener("input", () => {
      const tid = promptInput.value.trim();
      const autoTpl = promptText.dataset.autoTemplate || "";
      const targetTpl = promptText.dataset.targetedTemplate || autoTpl;
      promptText.textContent = tid ? targetTpl.split("__TASK_ID__").join(tid) : autoTpl;
    });
  }

  // ── Visual Milestone / Goal Editor Modal (`#dlg-milestones`) ───────────────
  (function initMilestoneEditor() {
    const dlg = document.getElementById("dlg-milestones");
    const seedEl = document.getElementById("milestone-editor-seed");
    if (!dlg || !seedEl) return;
    const listEl = document.getElementById("ms-list");
    const formEl = document.getElementById("form-milestone-edit");
    const nameIn = document.getElementById("ms-name");
    const idIn = document.getElementById("ms-id");
    const descIn = document.getElementById("ms-desc");
    const incIn = document.getElementById("ms-inc-labels");
    const excIn = document.getElementById("ms-exc-labels");
    const defIn = document.getElementById("ms-is-default");
    const searchIn = document.getElementById("ms-anchor-search");
    const selectedEl = document.getElementById("ms-anchor-selected");
    const countEl = document.getElementById("ms-anchor-count");
    const candEl = document.getElementById("ms-anchor-candidates");
    const previewEl = document.getElementById("ms-closure-preview");
    const statusEl = document.getElementById("ms-status");
    const tomlBox = document.getElementById("ms-toml-box");
    const tomlText = document.getElementById("ms-toml-text");
    const saveAllBtn = document.getElementById("ms-save-all");
    const addNewBtn = document.getElementById("ms-add-new");
    const resetBtn = document.getElementById("ms-reset-item");
    const copyTomlBtn = document.getElementById("ms-copy-toml");

    const STATE_NAMES = {
      done: "已完成", awaiting_acceptance: "待验收", claimed: "进行中",
      verifying: "验证中", ready: "待开发", pending: "等待依赖",
      blocked: "阻塞", escalated: "需决策",
    };

    const NEW_DRAFT_KEY = "__new__";
    let keySeq = 0;
    const makeView = (raw, forcedKey) => {
      const v = { ...raw };
      v._key = forcedKey || raw?._key || (raw?.id ? "v:" + String(raw.id) : "tmp:" + (++keySeq));
      v.include_cancelled = Boolean(raw?.include_cancelled);
      return v;
    };

    let seed = { project_id: "", views: [], tasks: [] };
    try { seed = JSON.parse(seedEl.value || seedEl.textContent || "{}") || seed; } catch (_) {}
    let activePid = String(seed.project_id || document.body.dataset.activeProject || document.body.dataset.settingsProject || "");
    let views = Array.isArray(seed.views) ? seed.views.map(v => makeView(v)) : [];
    let tasks = Array.isArray(seed.tasks) ? seed.tasks.slice() : [];
    let tasksById = new Map(tasks.map(t => [t.id, t]));
    let editIdx = -1;
    let draftAnchors = new Set();
    let expectedUpdatedAt = null;
    let canApplyDirectly = true;
    const draftMap = new Map();
    const committedKeys = new Set();
    const deletedKeys = new Set();
    let listMutated = false;
    let userSelectedSlot = false;
    let requestedMilestoneId = "";
    let loadedBaseline = null;
    let formInitialized = false;
    let lastDefaultKey = "";

    const setStatus = (msg, isErr) => {
      if (!statusEl) return;
      statusEl.textContent = msg || "";
      statusEl.classList.toggle("is-error", !!isErr);
    };
    const parseCsv = (raw) => String(raw || "").split(/[,，\n]/).map(s => s.trim()).filter(Boolean);
    const slugify = (raw, idx) => {
      const s = String(raw || "").trim().toLowerCase().replace(/[^a-z0-9_-]+/g, "-").replace(/^[-_]+|[-_]+$/g, "");
      return s || ("goal-" + (idx + 1));
    };
    const currentSlotKey = () => (editIdx >= 0 && editIdx < views.length ? views[editIdx]._key : NEW_DRAFT_KEY);
    const emptySnapshot = () => ({
      name: "", id: "", description: "", incRaw: "", excRaw: "",
      default: views.length === 0, anchor_tasks: [],
    });
    const viewToSnapshot = (v) => (v ? {
      name: v.name || "",
      id: v.id || "",
      description: v.description || "",
      incRaw: (v.include_labels || []).join(", "),
      excRaw: (v.exclude_labels || []).join(", "),
      default: !!v.default,
      anchor_tasks: Array.isArray(v.anchor_tasks) ? v.anchor_tasks.slice() : [],
    } : emptySnapshot());
    const readFormSnapshot = () => ({
      name: String(nameIn?.value || ""),
      id: String(idIn?.value || ""),
      description: String(descIn?.value || ""),
      incRaw: String(incIn?.value || ""),
      excRaw: String(excIn?.value || ""),
      default: !!defIn?.checked,
      anchor_tasks: Array.from(draftAnchors),
    });
    const snapshotsEqual = (a, b) => {
      if (!a || !b) return false;
      if (a.name !== b.name || a.id !== b.id || a.description !== b.description ||
          a.incRaw !== b.incRaw || a.excRaw !== b.excRaw || a.default !== b.default) return false;
      if (a.anchor_tasks.length !== b.anchor_tasks.length) return false;
      for (let i = 0; i < a.anchor_tasks.length; i++) {
        if (a.anchor_tasks[i] !== b.anchor_tasks[i]) return false;
      }
      return true;
    };
    function captureCurrentDraft() {
      if (!formInitialized) return;
      const key = currentSlotKey();
      const snap = readFormSnapshot();
      const cleanSnap = (editIdx >= 0 && editIdx < views.length) ? viewToSnapshot(views[editIdx]) : emptySnapshot();
      if (!snapshotsEqual(snap, cleanSnap)) {
        draftMap.set(key, snap);
        userSelectedSlot = true;
      } else if (loadedBaseline && !snapshotsEqual(snap, loadedBaseline)) {
        draftMap.delete(key);
      }
    }
    function resolveInitialIndex() {
      if (requestedMilestoneId) {
        const idx = views.findIndex(v => v.id === requestedMilestoneId);
        if (idx >= 0) return idx;
      }
      return views.length ? 0 : -1;
    }

    function computeClosurePreview() {
      if (!previewEl) return;
      const anchors = Array.from(draftAnchors);
      const inc = parseCsv(incIn?.value);
      if (!anchors.length) {
        previewEl.textContent = inc.length
          ? "按标签范围匹配（" + inc.join(", ") + "），保存后由服务端实时统计。"
          : "勾选至少一个锚点任务（或配置标签范围）后，将在此实时预览覆盖的前置任务数与完成率。";
        return;
      }
      const visited = new Set();
      const q = [];
      for (const a of anchors) {
        if (tasksById.has(a) && !visited.has(a)) { visited.add(a); q.push(a); }
      }
      while (q.length) {
        const cur = q.shift();
        const node = tasksById.get(cur);
        for (const dep of (node?.deps || [])) {
          if (tasksById.has(dep) && !visited.has(dep)) { visited.add(dep); q.push(dep); }
        }
      }
      const total = visited.size;
      let done = 0;
      for (const tid of visited) if (tasksById.get(tid)?.state === "done") done++;
      const prereqCnt = Math.max(0, total - anchors.filter(a => tasksById.has(a)).length);
      const pct = total > 0 ? ((done / total) * 100).toFixed(1) : "0.0";
      const open = total - done;
      previewEl.textContent =
        "实时闭环预览：共 " + total + " 项任务（锚点 " + anchors.length + " + 前置 " + prereqCnt +
        "）· 已完成 " + done + " 项（" + pct + "%）· 尚余 " + open + " 项";
    }

    function renderSelectedAnchors() {
      if (!selectedEl || !countEl) return;
      const list = Array.from(draftAnchors);
      countEl.textContent = "已选 " + list.length + " 项";
      selectedEl.textContent = "";
      for (const tid of list) {
        const t = tasksById.get(tid);
        const chip = document.createElement("span");
        chip.className = "ms-anchor-chip";
        const lbl = document.createElement("span");
        lbl.textContent = t ? t.disp : tid;
        const rm = document.createElement("button");
        rm.type = "button";
        rm.className = "ms-anchor-rm";
        rm.setAttribute("aria-label", "移除锚点 " + tid);
        rm.textContent = "×";
        rm.addEventListener("click", () => {
          draftAnchors.delete(tid);
          captureCurrentDraft();
          renderSelectedAnchors();
          renderCandidates();
          computeClosurePreview();
          renderList();
        });
        chip.append(lbl, rm);
        selectedEl.append(chip);
      }
    }

    function renderCandidates() {
      if (!candEl) return;
      const q = String(searchIn?.value || "").trim().toLowerCase();
      const matched = [];
      for (const t of tasks) {
        if (q) {
          const hay = (t.id + " " + t.disp + " " + t.title + " " + (t.hl || "")).toLowerCase();
          if (!hay.includes(q)) continue;
        }
        matched.push(t);
      }
      matched.sort((a, b) => {
        const sa = draftAnchors.has(a.id) ? 0 : 1;
        const sb = draftAnchors.has(b.id) ? 0 : 1;
        return sa - sb;
      });
      candEl.textContent = "";
      if (!matched.length) {
        const empty = document.createElement("div");
        empty.className = "muted ms-cand-empty";
        empty.textContent = tasks.length ? "未找到匹配任务" : "当前项目暂无可选任务";
        candEl.append(empty);
        return;
      }
      const limit = matched.slice(0, 60);
      for (const t of limit) {
        const checked = draftAnchors.has(t.id);
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "ms-cand-row" + (checked ? " is-selected" : "");
        btn.setAttribute("role", "option");
        btn.setAttribute("aria-selected", checked ? "true" : "false");
        const box = document.createElement("span");
        box.className = "ms-cand-check";
        box.textContent = checked ? "✓" : "";
        const code = document.createElement("code");
        code.className = "ms-cand-id";
        code.textContent = t.disp || t.id;
        const ttl = document.createElement("span");
        ttl.className = "ms-cand-title";
        ttl.textContent = t.title || t.id;
        const tags = document.createElement("span");
        tags.className = "ms-cand-tags";
        if (t.hl) {
          const hl = document.createElement("span");
          hl.className = "ms-tag ms-tag-hl";
          hl.textContent = "★ " + t.hl;
          tags.append(hl);
        } else if (t.sink) {
          const sk = document.createElement("span");
          sk.className = "ms-tag ms-tag-sink";
          sk.textContent = "终局汇点";
          tags.append(sk);
        }
        const st = document.createElement("span");
        st.className = "ms-tag";
        st.textContent = STATE_NAMES[t.state] || t.state;
        tags.append(st);
        btn.append(box, code, ttl, tags);
        btn.addEventListener("click", () => {
          if (draftAnchors.has(t.id)) draftAnchors.delete(t.id);
          else draftAnchors.add(t.id);
          captureCurrentDraft();
          renderSelectedAnchors();
          renderCandidates();
          computeClosurePreview();
          renderList();
        });
        candEl.append(btn);
      }
      if (matched.length > limit.length) {
        const more = document.createElement("div");
        more.className = "muted ms-cand-empty";
        more.textContent = "仅展示前 60 项，请输入关键字缩小搜索范围（共 " + matched.length + " 项）";
        candEl.append(more);
      }
    }

    function loadForm(idx, opts) {
      const options = opts || {};
      if (!options.skipCapture) captureCurrentDraft();
      editIdx = idx;
      const v = idx >= 0 && idx < views.length ? views[idx] : null;
      const slotKey = v ? v._key : NEW_DRAFT_KEY;
      const snap = (!options.forceBlank && draftMap.has(slotKey))
        ? draftMap.get(slotKey)
        : viewToSnapshot(v);
      if (nameIn) nameIn.value = snap.name;
      if (idIn) idIn.value = snap.id;
      if (descIn) descIn.value = snap.description;
      if (incIn) incIn.value = snap.incRaw;
      if (excIn) excIn.value = snap.excRaw;
      if (defIn) defIn.checked = !!snap.default;
      draftAnchors = new Set(snap.anchor_tasks || []);
      loadedBaseline = readFormSnapshot();
      formInitialized = true;
      renderSelectedAnchors();
      renderCandidates();
      computeClosurePreview();
      renderList();
    }

    function renderList() {
      if (!listEl) return;
      listEl.textContent = "";
      if (!views.length) {
        const empty = document.createElement("p");
        empty.className = "muted ms-list-empty";
        empty.textContent = "尚未定义目标。请在右侧填写名称并勾选锚点任务。";
        listEl.append(empty);
        return;
      }
      views.forEach((v, idx) => {
        const row = document.createElement("div");
        row.className = "ms-list-item" + (idx === editIdx ? " is-active" : "");
        const main = document.createElement("button");
        main.type = "button";
        main.className = "ms-list-select";
        const top = document.createElement("span");
        top.className = "ms-list-name";
        const pendingDraft = draftMap.get(v._key);
        top.textContent = (pendingDraft && pendingDraft.name.trim()) || v.name || v.id;
        if (v.default) {
          const badge = document.createElement("span");
          badge.className = "ms-tag ms-tag-hl";
          badge.textContent = "默认";
          top.append(badge);
        }
        if (pendingDraft) {
          const dirtyBadge = document.createElement("span");
          dirtyBadge.className = "ms-tag";
          dirtyBadge.textContent = "草稿";
          top.append(dirtyBadge);
        }
        const meta = document.createElement("span");
        meta.className = "muted ms-list-meta";
        const aCnt = pendingDraft ? (pendingDraft.anchor_tasks || []).length : (v.anchor_tasks || []).length;
        const lCnt = pendingDraft ? parseCsv(pendingDraft.incRaw).length : (v.include_labels || []).length;
        meta.textContent = (aCnt ? aCnt + " 个锚点" : "") + (aCnt && lCnt ? " · " : "") + (lCnt ? lCnt + " 个标签" : "");
        main.append(top, meta);
        main.addEventListener("click", () => {
          userSelectedSlot = true;
          loadForm(idx);
        });
        const del = document.createElement("button");
        del.type = "button";
        del.className = "icon-btn ms-list-del";
        del.setAttribute("aria-label", "删除目标 " + (v.name || v.id));
        del.title = "删除此目标";
        del.textContent = "✕";
        del.addEventListener("click", () => {
          captureCurrentDraft();
          const removed = views[idx];
          const wasCurrent = idx === editIdx;
          const prevKey = currentSlotKey();
          views.splice(idx, 1);
          if (removed?._key) {
            deletedKeys.add(removed._key);
            draftMap.delete(removed._key);
            committedKeys.delete(removed._key);
          }
          listMutated = true;
          userSelectedSlot = true;
          if (views.length && !views.some(x => x.default)) views[0].default = true;
          if (wasCurrent) {
            loadForm(views.length ? Math.min(idx, views.length - 1) : -1, { skipCapture: true });
          } else if (editIdx === -1) {
            loadForm(-1, { skipCapture: true });
          } else {
            const nextIdx = views.findIndex(x => x._key === prevKey);
            loadForm(nextIdx >= 0 ? nextIdx : (views.length ? 0 : -1), { skipCapture: true });
          }
          setStatus("已从待保存列表移除，点击「保存并应用目标」生效。", false);
        });
        row.append(main, del);
        listEl.append(row);
      });
    }

    function validateAndBuildEntry(snap, targetIdx, silentIfEmpty) {
      const name = String(snap.name || "").trim();
      const anchors = Array.isArray(snap.anchor_tasks) ? snap.anchor_tasks.slice() : [];
      const inc = parseCsv(snap.incRaw);
      const exc = parseCsv(snap.excRaw);
      if (!name && !anchors.length && !inc.length) {
        if (silentIfEmpty) return { skipped: true };
        setStatus("请先填写目标名称并至少勾选 1 个锚点任务或标签。", true);
        return null;
      }
      if (!name) { setStatus("请填写目标名称。", true); return null; }
      if (!anchors.length && !inc.length) { setStatus("请至少勾选 1 个终局锚点任务（或在高级选项填标签范围）。", true); return null; }
      const rawId = String(snap.id || "").trim();
      const nextIdx = targetIdx >= 0 ? targetIdx : views.length;
      const vid = slugify(rawId || name, nextIdx);
      const dup = views.findIndex((v, i) => i !== targetIdx && v.id === vid);
      if (dup >= 0) { setStatus("目标标识「" + vid + "」重复，请调整目标标识。", true); return null; }
      const prev = targetIdx >= 0 && targetIdx < views.length ? views[targetIdx] : null;
      const isDef = !!snap.default || views.length === 0;
      return {
        entry: makeView({
          id: vid, name, description: String(snap.description || "").trim(),
          anchor_tasks: anchors, include_labels: inc, exclude_labels: exc,
          include_cancelled: Boolean(prev?.include_cancelled), default: isDef,
        }, prev?._key),
      };
    }

    function commitDraftToList(silentIfEmpty) {
      const snap = readFormSnapshot();
      const built = validateAndBuildEntry(snap, editIdx, silentIfEmpty);
      if (!built) return false;
      if (built.skipped) return true;
      const entry = built.entry;
      if (entry.default) views.forEach(v => { v.default = false; });
      draftMap.delete(currentSlotKey());
      if (editIdx >= 0 && editIdx < views.length) views[editIdx] = entry;
      else { views.push(entry); editIdx = views.length - 1; }
      if (views.length && !views.some(v => v.default)) views[0].default = true;
      committedKeys.add(entry._key);
      listMutated = true;
      loadedBaseline = viewToSnapshot(views[editIdx]);
      renderList();
      if (!silentIfEmpty) setStatus("已暂存「" + entry.name + "」，点击「保存并应用目标」立即生效。", false);
      return true;
    }

    function commitAllPendingDrafts() {
      captureCurrentDraft();
      const activeKey = currentSlotKey();
      const orderedIndices = [];
      for (let i = 0; i < views.length; i++) {
        if (draftMap.has(views[i]._key)) orderedIndices.push(i);
      }
      for (const i of orderedIndices) {
        const snap = draftMap.get(views[i]._key);
        const built = validateAndBuildEntry(snap, i, false);
        if (!built) {
          loadForm(i, { skipCapture: true });
          return false;
        }
        if (built.entry.default && (!lastDefaultKey || built.entry._key === lastDefaultKey)) {
          views.forEach((v, j) => { if (j !== i) v.default = false; });
        } else if (lastDefaultKey && built.entry._key !== lastDefaultKey) {
          built.entry.default = false;
        }
        views[i] = built.entry;
        draftMap.delete(built.entry._key);
        committedKeys.add(built.entry._key);
        listMutated = true;
      }
      if (draftMap.has(NEW_DRAFT_KEY)) {
        const newSnap = draftMap.get(NEW_DRAFT_KEY);
        const built = validateAndBuildEntry(newSnap, -1, true);
        if (!built) {
          loadForm(-1, { skipCapture: true });
          return false;
        }
        draftMap.delete(NEW_DRAFT_KEY);
        if (!built.skipped) {
          if (built.entry.default && (!lastDefaultKey || lastDefaultKey === NEW_DRAFT_KEY)) {
            views.forEach(v => { v.default = false; });
          } else if (lastDefaultKey && lastDefaultKey !== NEW_DRAFT_KEY) {
            built.entry.default = false;
          }
          views.push(built.entry);
          if (activeKey === NEW_DRAFT_KEY) editIdx = views.length - 1;
          committedKeys.add(built.entry._key);
          listMutated = true;
        }
      }
      lastDefaultKey = "";
      if (views.length && !views.some(v => v.default)) views[0].default = true;
      if (editIdx >= 0 && editIdx < views.length) loadedBaseline = viewToSnapshot(views[editIdx]);
      else loadedBaseline = readFormSnapshot();
      renderList();
      return true;
    }

    for (const inputEl of [nameIn, idIn, descIn, incIn, excIn]) {
      inputEl?.addEventListener("input", () => {
        captureCurrentDraft();
        if (inputEl === incIn) computeClosurePreview();
        renderList();
      });
    }
    defIn?.addEventListener("change", () => {
      if (defIn.checked) {
        lastDefaultKey = currentSlotKey();
        for (const [k, s] of draftMap.entries()) {
          if (k !== lastDefaultKey) s.default = false;
        }
      }
      captureCurrentDraft();
      renderList();
    });

    formEl?.addEventListener("submit", (e) => { e.preventDefault(); commitDraftToList(false); });
    addNewBtn?.addEventListener("click", () => {
      userSelectedSlot = true;
      loadForm(-1);
      nameIn?.focus?.();
      setStatus("", false);
    });
    resetBtn?.addEventListener("click", () => {
      draftMap.delete(currentSlotKey());
      userSelectedSlot = true;
      loadForm(-1, { skipCapture: true, forceBlank: true });
      setStatus("", false);
    });
    searchIn?.addEventListener("input", renderCandidates);
    copyTomlBtn?.addEventListener("click", async () => {
      try { await navigator.clipboard.writeText(tomlText?.value || ""); setStatus("已复制 project.toml 配置片段。", false); }
      catch (_) { setStatus("复制失败，请手动全选复制。", true); }
    });
    dlg.addEventListener("close", captureCurrentDraft);
    for (const btn of dlg.querySelectorAll(".js-close-dialog")) {
      btn.addEventListener("click", () => {
        captureCurrentDraft();
        if (dlg.open) dlg.close();
      });
    }

    async function hydrateLiveSettings() {
      if (!activePid) return;
      const reqPid = activePid;
      try {
        const res = await fetch("/v1/projects/" + encodeURIComponent(reqPid) + "/settings");
        if (!res.ok || reqPid !== activePid) return;
        const data = await res.json();
        if (reqPid !== activePid) return;
        expectedUpdatedAt = data.expected_updated_at;
        canApplyDirectly = data.can_apply_directly !== false;
        captureCurrentDraft();
        if (Array.isArray(data.milestone_anchor_candidates)) {
          tasks = data.milestone_anchor_candidates;
          tasksById = new Map(tasks.map(t => [t.id, t]));
        }
        const prevKey = formInitialized ? currentSlotKey() : null;
        const prevWasNew = formInitialized && editIdx === -1;
        const liveMvs = data?.sections?.tasks?.milestone_views?.value;
        if (Array.isArray(liveMvs)) {
          const liveByKey = new Map();
          for (const raw of liveMvs) {
            const lv = makeView(raw);
            liveByKey.set(lv._key, lv);
          }
          if (!listMutated) {
            const merged = [];
            for (const lv of liveByKey.values()) {
              if (!deletedKeys.has(lv._key)) merged.push(lv);
            }
            views = merged;
          } else {
            views = views.map(v => {
              if (committedKeys.has(v._key) || draftMap.has(v._key)) return v;
              const live = liveByKey.get(v._key);
              return live ? makeView(live, v._key) : v;
            });
          }
        }
        const currentDirty = prevKey ? draftMap.has(prevKey) : false;
        if (prevWasNew) {
          editIdx = -1;
          renderList();
          renderSelectedAnchors();
          renderCandidates();
          computeClosurePreview();
          return;
        }
        if (userSelectedSlot || currentDirty || listMutated) {
          const keptIdx = prevKey ? views.findIndex(v => v._key === prevKey) : -1;
          if (keptIdx >= 0) {
            if (currentDirty || committedKeys.has(prevKey)) {
              editIdx = keptIdx;
              renderList();
              renderSelectedAnchors();
              renderCandidates();
              computeClosurePreview();
            } else {
              loadForm(keptIdx, { skipCapture: true });
            }
          } else if (currentDirty) {
            editIdx = -1;
            renderList();
            renderSelectedAnchors();
            renderCandidates();
            computeClosurePreview();
          } else {
            loadForm(resolveInitialIndex(), { skipCapture: true });
          }
          return;
        }
        loadForm(resolveInitialIndex(), { skipCapture: true });
      } catch (_) {}
    }

    saveAllBtn?.addEventListener("click", async () => {
      if (!commitAllPendingDrafts()) return;
      if (!activePid) return;
      saveAllBtn.disabled = true;
      tomlBox?.classList.add("hidden");
      setStatus("正在校验并保存目标配置…", false);
      try {
        const baseUrl = "/v1/projects/" + encodeURIComponent(activePid);
        if (expectedUpdatedAt === null) {
          const sRes = await fetch(baseUrl + "/settings");
          if (sRes.ok) {
            const sData = await sRes.json();
            expectedUpdatedAt = sData.expected_updated_at;
            canApplyDirectly = sData.can_apply_directly !== false;
          }
        }
        const payload = views.map(v => ({
          id: v.id, name: v.name, description: v.description || "",
          anchor_tasks: v.anchor_tasks || [], include_labels: v.include_labels || [],
          exclude_labels: v.exclude_labels || [], include_cancelled: Boolean(v.include_cancelled), default: !!v.default,
        }));
        if (canApplyDirectly) {
          const res = await fetch(baseUrl, {
            method: "PATCH",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ changes: { milestone_views: payload }, expected_updated_at: expectedUpdatedAt }),
          });
          const body = await res.json().catch(() => ({}));
          if (!res.ok) throw new Error(body.message || "保存失败 (" + res.status + ")");
          setStatus("目标已保存并生效，正在刷新…", false);
          window.location.reload();
        } else {
          const res = await fetch(baseUrl + "/settings/patch-preview", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ changes: { milestone_views: payload } }),
          });
          const body = await res.json().catch(() => ({}));
          if (!res.ok) throw new Error(body.message || "校验失败 (" + res.status + ")");
          if (tomlText) tomlText.value = body.toml || "";
          tomlBox?.classList.remove("hidden");
          setStatus("校验通过：请将下方配置合并到仓库 project.toml。", false);
        }
      } catch (err) {
        setStatus(err?.message || "保存失败", true);
      } finally {
        saveAllBtn.disabled = false;
      }
    });

    document.addEventListener("click", (event) => {
      const trigger = event.target?.closest?.(".js-open-milestone-modal");
      if (!trigger) return;
      const nextPid = String(trigger.dataset.project || "");
      if (nextPid && nextPid !== activePid) {
        activePid = nextPid;
        views = [];
        draftMap.clear();
        committedKeys.clear();
        deletedKeys.clear();
        listMutated = false;
        expectedUpdatedAt = null;
        formInitialized = false;
      }
      requestedMilestoneId = String(trigger.dataset.milestoneId || "").trim();
      userSelectedSlot = false;
      tomlBox?.classList.add("hidden");
      setStatus("", false);
      loadForm(resolveInitialIndex(), { skipCapture: true });
      if (typeof dlg.showModal === "function") dlg.showModal();
      else dlg.setAttribute("open", "");
      hydrateLiveSettings();
    });
  })();

  const pid = document.body.dataset.settingsProject;
  if (!pid) return;
  const base = "/v1/projects/" + encodeURIComponent(pid);
  const status = document.getElementById("settings-status");
  async function request(path, payload, method = "POST") {
    const response = await fetch(path, {
      method, headers: {"Content-Type": "application/json"}, body: JSON.stringify(payload)
    });
    const result = await response.json().catch(() => ({}));
    if (!response.ok) {
      const hints = {"duplicate category label": "分类标签重复，请为每个标签只保留一行。",
        "invalid or reserved display prefix": "前缀需为 2 至 12 位大写字母或数字，以字母开头。GH 是保留前缀。",
        "invalid label": "请输入有效的分类标签。", "each prefix needs a label and prefix": "每项都需要分类标签（label）和编号前缀（prefix）。"};
      throw new Error(hints[result.message] || result.message || "请求失败 (" + response.status + ")");
    }
    return result;
  }
  function run(control, action) {
    if (control.disabled) return;
    control.disabled = true;
    if (status) status.textContent = "处理中…";
    Promise.resolve().then(action).then(message => { if (status) status.textContent = message; })
      .catch(error => { if (status) status.textContent = error.message; }).finally(() => { control.disabled = false; });
  }
  function formatScanTime(ts) {
    if (typeof ts !== "number" || !Number.isFinite(ts)) return "";
    const d = new Date(ts * 1000);
    if (Number.isNaN(d.getTime())) return "";
    const pad = n => String(n).padStart(2, "0");
    return `${d.getUTCFullYear()}-${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())} ` +
      `${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())}:${pad(d.getUTCSeconds())} UTC`;
  }
  function renderPatrolResult(patrolData, patrolStatus) {
    const findings = Array.isArray(patrolData?.findings) ? patrolData.findings : [];
    const total = findings.length;
    const highCount = findings.filter(f => String(f?.severity || "").toLowerCase() === "high").length;
    const stamp = formatScanTime(patrolData?.scanned_at);
    const prefix = stamp ? `扫描于 ${stamp} · ` : "";
    const summaryText = total === 0
      ? `${prefix}未发现阻塞或异常（0 项发现）`
      : `${prefix}共发现 ${total} 项异常（高严重度 ${highCount} 项）`;
    if (patrolStatus) {
      patrolStatus.classList.remove("is-clean", "is-warn", "is-error");
      patrolStatus.classList.add(total === 0 ? "is-clean" : "is-warn");
      const textNode = document.createElement("span");
      textNode.textContent = summaryText;
      if (total > 0) {
        const link = document.createElement("a");
        link.className = "patrol-findings-link";
        link.href = "/ui/projects/" + encodeURIComponent(pid) + "?view=inbox#board-health";
        link.textContent = "在待我处理中查看开发瓶颈 →";
        patrolStatus.replaceChildren(textNode, document.createTextNode(" "), link);
      } else {
        patrolStatus.replaceChildren(textNode);
      }
      patrolStatus.hidden = false;
    }
    return "巡检已完成：" + summaryText;
  }
  for (const button of document.querySelectorAll("[data-dialog]")) button.addEventListener("click", () => {
    document.getElementById(button.dataset.dialog).showModal();
  });
  for (const button of document.querySelectorAll("[data-operation]")) button.addEventListener("click", () => {
    run(button, async () => {
      const action = button.dataset.operation;
      if (action === "pause" || action === "resume") {
        button.closest("dialog")?.close();
        await request(base + "/" + action, {settings_action: true});
        window.location.reload();
        return "项目状态已更新";
      }
      if (action === "run") {
        const patrolStatus = document.getElementById("patrol-run-status");
        if (patrolStatus) {
          patrolStatus.classList.remove("is-clean", "is-warn", "is-error");
          patrolStatus.textContent = "正在执行巡检…";
          patrolStatus.hidden = false;
        }
        try {
          const patrolData = await request(base + "/patrol/run", {});
          return renderPatrolResult(patrolData, patrolStatus);
        } catch (err) {
          if (patrolStatus) {
            patrolStatus.classList.add("is-error");
            patrolStatus.textContent = "巡检失败：" + (err?.message || "请求失败");
            patrolStatus.hidden = false;
          }
          throw err;
        }
      }
      const result = await request("/v1/operator-notifications/test", {
        project_id: pid, settings_action: true, dry_run: action === "preview"
      });
      if (result.dry_run) return result.subject + "\n" + result.text;
      return result.queued ? "测试通知已入队，待中继投递。" : "未新增通知：" + (result.reason || "请查看通知回执");
    });
  });
  const explain = document.getElementById("settings-explain");
  explain?.addEventListener("submit", event => {
    event.preventDefault();
    run(explain.querySelector("button"), async () => {
      const lines = input => input.value.split(/\r?\n/).map(x => x.trim()).filter(Boolean);
      const data = await request(base + "/settings/explain", {
        changed_files: lines(explain.elements.files), labels: lines(explain.elements.labels)
      });
      const result = document.getElementById("explain-result");
      result.replaceChildren();
      function show(label, lines) {
        const heading = document.createElement("h4");
        heading.textContent = label;
        const list = document.createElement("ul");
        for (const line of lines) {
          const item = document.createElement("li");
          item.textContent = line;
          list.append(item);
        }
        result.append(heading, list);
      }
      const checks = data.verify.commands.map(cmd => `阶段 ${cmd.stage} · ${cmd.name}（${cmd.reason}）`);
      const emptyChecks = {skipped: "本次改动跳过验证", unavailable: "当前无法生成验证计划",
        planned: "本次计划未列出本地检查，请核对外部工作流配置"};
      show("自动化检查", checks.length ? checks : [emptyChecks[data.verify.status] || "当前没有可显示的检查"]);
      const pre = data.review.pre_land;
      const labels = JSON.parse(explain.dataset.policyLabels);
      const describe = code => Object.hasOwn(labels, code) ? labels[code] : code;
      const review = ["复审策略 · " + describe(data.review.mode), "合入前 · " + describe(pre.mode),
        "检查内容 · " + describe(pre.profile), "合入后独立验收 · " + (data.review.post_land.enabled ? "启用" : "关闭")];
      if (pre.high_risk) review.push("命中高风险改动规则");
      if (pre.skip_reason) review.push("本次免审原因 · " + describe(pre.skip_reason));
      for (const [phase, families] of Object.entries(data.review.reviewer_families)) {
        review.push((phase === "pre_land" ? "合入前" : "合入后") + "预计复审模型家族 · " + (families.join("、") || "无可用模型家族"));
      }
      show("复审安排", review);
      const reasons = data.signoff.reasons.map(reason => reason.replace(/^human_signoff_path:/, "路径 ")
        .replace(/^human_signoff_label:/, "标签 ").replace("milestone_anchor", "里程碑锚点"));
      show("人工签收", [data.signoff.required ? "需要人工签收" : "无需人工签收", ...reasons]);
      const paths = Object.entries(data.protected_paths).map(([rule, files]) => rule + " 匹配 " + files.join("、"));
      show("受保护路径", paths.length ? paths : ["改动文件均未命中受保护路径"]);
      const details = document.createElement("details");
      const summary = document.createElement("summary");
      summary.textContent = "技术详情（完整匹配规则）";
      const raw = document.createElement("pre");
      raw.textContent = JSON.stringify(data, null, 2);
      details.append(summary, raw);
      result.append(details);
      return "策略预览已更新";
    });
  });
  const draft = document.getElementById("settings-draft");
  if (!draft) return;
  const result = document.getElementById("draft-result");
  const apply = document.getElementById("apply-settings");
  const draftToml = document.getElementById("draft-toml");
  const draftTomlWrap = document.getElementById("draft-toml-wrap");
  const draftDiff = document.getElementById("draft-diff");
  const removeNotice = document.getElementById("draft-remove-notice");
  const copy = document.getElementById("copy-toml");
  const copyDiff = document.getElementById("copy-diff");
  const BCP47_RE = /^[A-Za-z]{2,3}(?:-[A-Za-z]{4})?(?:-(?:[A-Za-z]{2}|\d{3}))?(?:-(?:[A-Za-z0-9]{5,8}|\d[A-Za-z0-9]{3}))*$/;
  function clearFieldErrors() {
    for (const errEl of draft.querySelectorAll("[data-error-for]")) {
      errEl.textContent = "";
      errEl.hidden = true;
    }
    for (const inp of draft.querySelectorAll("[aria-invalid='true']")) {
      inp.removeAttribute("aria-invalid");
    }
  }
  function findDraftInput(fieldName) {
    return Array.from(draft.elements || []).find(el => el?.name === fieldName) ||
      draft.querySelector?.(`[name="${fieldName}"]`) || null;
  }
  function setFieldError(fieldName, message, shouldFocus) {
    const errEl = draft.querySelector?.(`[data-error-for="${fieldName}"]`);
    const inputEl = findDraftInput(fieldName);
    if (errEl) {
      errEl.textContent = message;
      errEl.hidden = false;
    }
    if (inputEl) {
      inputEl.setAttribute("aria-invalid", "true");
      if (errEl?.id) {
        const cur = String(inputEl.getAttribute?.("aria-describedby") || "");
        if (!cur.split(/\s+/).includes(errEl.id)) {
          inputEl.setAttribute("aria-describedby", (cur ? cur + " " : "") + errEl.id);
        }
      }
      if (shouldFocus) inputEl.focus?.();
    }
  }
  function detectLanguageErrorField(message, changes) {
    const msg = String(message || "");
    if (msg.includes("compound.summary_language")) return "compound.summary_language";
    if (msg.includes("summary_language")) return "summary_language";
    if (msg.includes("BCP-47")) {
      if (Object.hasOwn(changes || {}, "compound.summary_language")) return "compound.summary_language";
      if (Object.hasOwn(changes || {}, "summary_language")) return "summary_language";
    }
    return null;
  }
  function formatLangError(rawMsg) {
    const msg = String(rawMsg || "");
    if (msg.includes("BCP-47") || msg.includes("whitespace") || msg.includes("max length")) {
      return "请输入有效的 BCP-47 语言标签（例如 en、zh-CN、ja），或留空。";
    }
    return msg;
  }
  function extractRemovedKeys(data, diffStr) {
    if (Array.isArray(data?.removed_keys) && data.removed_keys.length) return data.removed_keys;
    const keys = [];
    for (const line of String(diffStr || "").split(/\r?\n/)) {
      const m = line.match(/^-([A-Za-z0-9_.-]+)\s*=/);
      if (m && !keys.includes(m[1])) keys.push(m[1]);
    }
    return keys;
  }
  function renderRemoveNotice(keys) {
    if (!removeNotice) return;
    if (!keys.length) {
      removeNotice.textContent = "";
      removeNotice.hidden = true;
      return;
    }
    const nodes = [document.createTextNode("此变更需从 project.toml 删除以下配置键：")];
    keys.forEach((key, idx) => {
      if (idx > 0) nodes.push(document.createTextNode("、"));
      const code = document.createElement("code");
      code.textContent = key;
      nodes.push(code);
    });
    removeNotice.replaceChildren(...nodes);
    removeNotice.hidden = false;
  }
  function readPrefixes(text) {
    const trimmed = text.trim();
    if (trimmed.startsWith("[")) {
      try {
        const rows = JSON.parse(trimmed);
        if (Array.isArray(rows)) return rows;
      } catch (_) {
        // A label may itself start with a bracket. Try the line format below.
      }
    }
    const rows = [];
    for (const [index, line] of text.split(/\r?\n/).entries()) {
      if (!line.trim()) continue;
      const split = line.lastIndexOf("=");
      const label = line.slice(0, split).trim();
      const prefix = line.slice(split + 1).trim();
      if (split < 1 || !label || !prefix) {
        throw new Error(`第 ${index + 1} 行需要填写「标签=前缀」，也可以粘贴完整的 JSON 数组。`);
      }
      rows.push({label, prefix});
    }
    return rows;
  }
  let preview = null;
  let revision = 0;
  draft.addEventListener("input", () => {
    revision++;
    preview = null;
    clearFieldErrors();
    if (result) result.hidden = true;
  });
  draft.addEventListener("submit", event => {
    event.preventDefault();
    run(draft.querySelector("button"), async () => {
      clearFieldErrors();
      const changes = {};
      const current = revision;
      for (const field of draft.elements) {
        if (field.type === "checkbox" && field.checked !== field.defaultChecked) changes[field.name] = field.checked;
        if (field.name === "task_display_prefixes" && field.value !== field.defaultValue) changes[field.name] = readPrefixes(field.value);
        if ((field.name === "summary_language" || field.name === "compound.summary_language") && field.value.trim() !== field.defaultValue.trim()) {
          changes[field.name] = field.value.trim();
        }
      }
      if (!Object.keys(changes).length) return "没有配置变更";
      const invalidLangFields = [];
      for (const langField of ["summary_language", "compound.summary_language"]) {
        if (!Object.hasOwn(changes, langField)) continue;
        const val = changes[langField];
        if (val && (val.length > 32 || /\s/.test(val) || !BCP47_RE.test(val))) {
          invalidLangFields.push(langField);
        }
      }
      if (invalidLangFields.length) {
        invalidLangFields.forEach((fname, idx) => {
          setFieldError(fname, "请输入有效的 BCP-47 语言标签（例如 en、zh-CN、ja），或留空。", idx === 0);
        });
        return "请修正语言标签格式后重试";
      }
      let data;
      try {
        data = await request(base + "/settings/patch-preview", {changes});
      } catch (err) {
        const offending = detectLanguageErrorField(err?.message, changes);
        if (offending) setFieldError(offending, formatLangError(err?.message), true);
        throw err;
      }
      if (Number(document.body.dataset.version) !== data.expected_updated_at) return "项目配置已更新，请重新打开设置并核对变更";
      if (revision !== current) return "草稿已修改，请重新预览";
      const tomlStr = String(data.toml || "");
      const diffStr = String(data.diff || "");
      const removedKeys = extractRemovedKeys(data, diffStr);
      const hasToml = tomlStr.trim().length > 0;
      const hasDiff = diffStr.trim().length > 0;
      if (draftToml) draftToml.value = tomlStr;
      if (draftDiff) draftDiff.textContent = diffStr;
      renderRemoveNotice(removedKeys);
      if (draftTomlWrap) draftTomlWrap.hidden = !hasToml;
      if (copy) copy.hidden = !hasToml;
      if (copyDiff) copyDiff.hidden = !(hasDiff && (!hasToml || removedKeys.length > 0));
      preview = {changes, expected_updated_at: data.expected_updated_at};
      if (result) result.hidden = false;
      if (apply) apply.hidden = false;
      return "配置校验通过";
    });
  });
  apply?.addEventListener("click", () => run(apply, async () => {
    if (!preview) return "请重新预览";
    await request(base, preview, "PATCH");
    window.location.reload();
    return "配置已更新";
  }));
  copy?.addEventListener("click", () => run(copy, async () => {
    const text = draftToml?.value || "";
    if (!text.trim()) return "当前没有可复制的 TOML 片段";
    await navigator.clipboard.writeText(text);
    return "已复制 TOML";
  }));
  copyDiff?.addEventListener("click", () => run(copyDiff, async () => {
    const text = draftDiff?.textContent || "";
    if (!text.trim()) return "当前没有可复制的配置差异";
    await navigator.clipboard.writeText(text);
    return "已复制配置差异";
  }));
})();

function bindA2aTimeline(postJson, showToast, refreshTask) {
  document.addEventListener("click", async event => {
    const button = event.target?.closest?.("[data-a2a-reconcile]");
    if (!button || button.disabled) return;
    const timeline = button.closest(".detail-a2a-card");
    const item = button.closest("[data-message]");
    const project = timeline?.dataset?.project;
    const task = timeline?.dataset?.task;
    const message = item?.dataset?.message;
    if (!project || !task || !message) return;
    const controls = item.querySelectorAll("[data-a2a-reconcile]");
    controls.forEach(control => { control.disabled = true; });
    try {
      await postJson("/ui/api/projects/" + encodeURIComponent(project) + "/messages/" +
        encodeURIComponent(message) + "/reconcile", { outcome: button.dataset.a2aReconcile });
    } catch (error) {
      controls.forEach(control => { control.disabled = false; });
      const hint = error.status === 409 ? "记录已变化，请刷新任务详情。" :
        error.status === 403 ? "当前身份无权更新这条记录。" : "请刷新详情，核对投递结果。";
      showToast("未能确认更新。" + hint, true);
      return;
    }
    showToast(button.dataset.a2aReconcile === "delivered" ? "已记录送达结果。" : "已记录未送达，邮箱仍可读。", false);
    try {
      await refreshTask(task);
    } catch (_) {
      showToast("已记录结果，请重新打开任务查看最新详情。", true);
    }
  });
}
