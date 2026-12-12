/* Compound Solution Card floating detail modal & search-text filter refinement.
   Event-delegated on document so AJAX refreshes of #compound-panel-body stay live.
   Strict CSP & XSS-safe: populates modal exclusively with DOM nodes / textContent. */
(function () {
  "use strict";

  let lastTriggerEl = null;

  function clearEl(node) {
    if (!node) return;
    if (typeof node.replaceChildren === "function") {
      node.replaceChildren();
      return;
    }
    while (node.firstChild) node.removeChild(node.firstChild);
  }

  function makeEl(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function appendInlineCode(parent, raw) {
    const text = String(raw || "");
    const re = /`([^`\n]+)`/g;
    let cursor = 0;
    let match;
    while ((match = re.exec(text)) !== null) {
      if (match.index > cursor) {
        parent.appendChild(document.createTextNode(text.slice(cursor, match.index)));
      }
      parent.appendChild(makeEl("code", "", match[1]));
      cursor = match.index + match[0].length;
    }
    if (cursor < text.length) {
      parent.appendChild(document.createTextNode(text.slice(cursor)));
    }
  }

  function normalizeCompare(raw) {
    return String(raw || "")
      .replace(/^#{1,6}\s+.*$/gm, " ")
      .replace(/\s+/g, " ")
      .trim()
      .toLowerCase();
  }

  function renderProseBlocks(container, raw) {
    clearEl(container);
    const lines = String(raw || "").replace(/\r\n?/g, "\n").split("\n");
    let paraLines = [];
    let listEl = null;

    function flushPara() {
      if (!paraLines.length) return;
      const p = makeEl("p", "compound-modal-para");
      appendInlineCode(p, paraLines.join(" "));
      container.appendChild(p);
      paraLines = [];
    }

    function flushList() {
      if (!listEl) return;
      container.appendChild(listEl);
      listEl = null;
    }

    for (const rawLine of lines) {
      const line = rawLine.trim();
      if (!line) {
        flushPara();
        flushList();
        continue;
      }
      const headMatch = /^#{1,6}\s+(.+)$/.exec(line);
      if (headMatch) {
        flushPara();
        flushList();
        container.appendChild(makeEl("h4", "compound-modal-subhead", headMatch[1].trim()));
        continue;
      }
      const bulletMatch = /^[-*]\s+(.+)$/.exec(line);
      if (bulletMatch) {
        flushPara();
        if (!listEl) listEl = makeEl("ul", "compound-modal-list");
        const li = makeEl("li");
        appendInlineCode(li, bulletMatch[1].trim());
        listEl.appendChild(li);
        continue;
      }
      flushList();
      paraLines.push(line);
    }
    flushPara();
    flushList();
  }

  function formatPassRate(rate) {
    if (rate === null || rate === undefined || rate === "") return "—";
    const num = Number(rate);
    if (!Number.isFinite(num)) return "—";
    const pct = (num * 100).toFixed(1).replace(/\.0$/, "");
    return pct + "%";
  }

  function buildProjectLink(projectId) {
    const a = makeEl("a", "compound-task-pill", projectId);
    a.setAttribute("href", "/ui/projects/" + encodeURIComponent(projectId) + "?view=compound&scope=project");
    return a;
  }

  function buildTaskLink(projectId, taskId) {
    const a = makeEl("a", "compound-task-pill", taskId);
    a.setAttribute(
      "href",
      "/ui/projects/" + encodeURIComponent(projectId) + "?view=tasks&task=" + encodeURIComponent(taskId)
    );
    return a;
  }

  function addPathGroup(container, label, items, pillClass) {
    if (!Array.isArray(items) || !items.length) return;
    const group = makeEl("div", "compound-path-group");
    group.appendChild(makeEl("span", "compound-path-group-label", label));
    const list = makeEl("div", "compound-anchor-list");
    for (const item of items) {
      if (!item) continue;
      list.appendChild(makeEl("code", "compound-anchor-pill" + (pillClass ? " " + pillClass : ""), item));
    }
    if (!list.childNodes.length) return;
    group.appendChild(list);
    container.appendChild(group);
  }

  function addKpi(dl, label, valueNodeOrText, extraClass) {
    const wrap = makeEl("div", "compound-modal-kpi" + (extraClass ? " " + extraClass : ""));
    wrap.appendChild(makeEl("dt", "", label));
    const dd = makeEl("dd");
    if (valueNodeOrText && typeof valueNodeOrText === "object" && "nodeType" in valueNodeOrText) {
      dd.appendChild(valueNodeOrText);
    } else {
      dd.textContent = String(valueNodeOrText ?? "—");
    }
    wrap.appendChild(dd);
    dl.appendChild(wrap);
  }

  function populateSolutionModal(dlg, data) {
    const q = (id) => dlg.querySelector("#" + id);
    const badgesEl = q("dlg-sol-badges");
    const titleEl = q("dlg-sol-title");
    const idRowEl = q("dlg-sol-id-row");
    const cardIdEl = q("dlg-sol-card-id");
    const mechSec = q("dlg-sol-mechanism-sec");
    const plainEl = q("dlg-sol-plain");
    const mechEl = q("dlg-sol-mechanism");
    const checkSec = q("dlg-sol-check-sec");
    const checkEl = q("dlg-sol-check");
    const summarySec = q("dlg-sol-summary-sec");
    const summaryEl = q("dlg-sol-summary");
    const pathsSec = q("dlg-sol-paths-sec");
    const pathsEl = q("dlg-sol-paths");
    const alertsEl = q("dlg-sol-alerts");
    const metaEl = q("dlg-sol-meta");
    const relPathEl = q("dlg-sol-relpath");

    const cardId = String(data.card_id || "").trim();
    const title = String(data.title || "").trim() || cardId || "方案卡片";
    const projectId = String(data.project_id || "").trim();
    const status = String(data.status || "").trim();
    const categoryDir = String(data.domain || data.category_dir || "").trim();
    const expired = Boolean(data.expired);
    const broken = Boolean(data.broken);
    const healthyActive = status === "active" && !expired && !broken;

    // 1. Header badges, title, and monospace card_id
    clearEl(badgesEl);
    if (projectId) {
      const projBadge = makeEl("span", "badge");
      projBadge.appendChild(buildProjectLink(projectId));
      badgesEl.appendChild(projBadge);
    }
    if (status) {
      badgesEl.appendChild(
        makeEl("span", "badge compound-status-badge" + (healthyActive ? " is-active" : ""), status)
      );
    }
    if (categoryDir) {
      badgesEl.appendChild(makeEl("span", "badge compound-domain-badge", categoryDir));
    }
    for (const domain of data.related_domains || []) {
      badgesEl.appendChild(makeEl("span", "badge compound-domain-peer", "关联 " + domain));
    }
    if (data.topics?.length) {
      badgesEl.appendChild(makeEl("span", "compound-topics", data.topics.join(" · ")));
    }
    if (expired) {
      badgesEl.appendChild(makeEl("span", "badge compound-warn-badge", "已过期"));
    }
    if (broken) {
      badgesEl.appendChild(makeEl("span", "badge compound-warn-badge", "锚点失联 · 暂停注入，待整理"));
    }

    if (titleEl) titleEl.textContent = title;
    if (cardIdEl && idRowEl) {
      if (cardId && cardId !== title) {
        cardIdEl.textContent = cardId;
        idRowEl.hidden = false;
      } else {
        cardIdEl.textContent = "";
        idRowEl.hidden = true;
      }
    }

    // 2. Core summary / mechanism callout
    const plain = String(data.plain_summary || "").trim();
    const mechanism = String(data.mechanism || "").trim();
    const sameSummary = plain && mechanism && normalizeCompare(plain) === normalizeCompare(mechanism);
    if (plainEl) {
      clearEl(plainEl);
      if (plain) {
        appendInlineCode(plainEl, plain);
        plainEl.hidden = false;
      } else {
        plainEl.hidden = true;
      }
    }
    if (mechEl) {
      clearEl(mechEl);
      if (mechanism && !sameSummary) {
        appendInlineCode(mechEl, mechanism);
        mechEl.hidden = false;
      } else {
        mechEl.hidden = true;
      }
    }
    if (mechSec) mechSec.hidden = !plain && !mechanism;

    // 3. Execution checklist / check rule box
    const checkText = String(data.check || "").trim();
    if (checkEl && checkSec) {
      clearEl(checkEl);
      if (checkText) {
        appendInlineCode(checkEl, checkText);
        checkSec.hidden = false;
      } else {
        checkSec.hidden = true;
      }
    }

    // 4. Detailed context / background (only if it adds info beyond mechanism/plain_summary)
    const summaryText = String(data.summary || "").trim();
    const normSummary = normalizeCompare(summaryText);
    const hasExtraSummary =
      Boolean(normSummary) &&
      normSummary !== normalizeCompare(mechanism) &&
      normSummary !== normalizeCompare(plain);
    if (summaryEl && summarySec) {
      if (hasExtraSummary) {
        renderProseBlocks(summaryEl, summaryText);
        summarySec.hidden = !summaryEl.childNodes.length;
      } else {
        clearEl(summaryEl);
        summarySec.hidden = true;
      }
    }

    // 5. Code anchors, applies_to_paths, guard_test
    if (pathsEl && pathsSec) {
      clearEl(pathsEl);
      addPathGroup(pathsEl, "代码锚点", data.code_anchors, "");
      addPathGroup(pathsEl, "触发路径", data.applies_to_paths, "");
      if (data.guard_test) {
        addPathGroup(pathsEl, "防护测试", [String(data.guard_test).trim()], "is-guard");
      }
      pathsSec.hidden = !pathsEl.childNodes.length;
    }

    // 6. 30-day empirical telemetry & metadata
    const metrics = data.metrics && typeof data.metrics === "object" ? data.metrics : null;
    if (alertsEl) {
      clearEl(alertsEl);
      if (metrics?.low_effectiveness) {
        alertsEl.appendChild(makeEl("span", "badge compound-warn-badge", "低通过率或重复返工"));
      }
      if (metrics?.zero_hit_30d) {
        alertsEl.appendChild(makeEl("span", "badge compound-warn-badge", "近 30 日零命中"));
      }
      alertsEl.hidden = !alertsEl.childNodes.length;
    }

    if (metaEl) {
      clearEl(metaEl);
      const hitLabel = metrics ? String(metrics.hit_tasks_30d ?? 0) + " 次" : "—";
      const rateLabel = metrics ? formatPassRate(metrics.first_pass_rate) : "—";
      const verifiedLabel = String(data.verified_at || "").trim() || "—";
      const expiresBase = String(data.expires_at || "").trim() || "按复核周期";
      const expiresLabel = expired ? expiresBase + "（已过期）" : expiresBase;

      addKpi(metaEl, "30日命中", hitLabel);
      addKpi(metaEl, "一次通过率", rateLabel);
      addKpi(metaEl, "验证日期", verifiedLabel);
      addKpi(metaEl, "到期策略", expiresLabel);

      const tasks = Array.isArray(data.evidence_tasks) ? data.evidence_tasks.filter(Boolean) : [];
      if (tasks.length && projectId) {
        const pills = makeEl("div", "compound-task-pills");
        for (const tid of tasks) {
          pills.appendChild(buildTaskLink(projectId, String(tid)));
        }
        addKpi(metaEl, "来源任务", pills, "is-wide");
      } else {
        addKpi(metaEl, "来源任务", tasks.length ? tasks.join(" · ") : "—", "is-wide");
      }

      if (data.owner) addKpi(metaEl, "维护方", data.owner);
      const basis = {declared: "卡片声明", code_anchors: "代码锚点", applies_to_paths: "适用路径",
                     ambiguous: "涉及多个领域", unmapped: "暂无映射"}[data.domain_basis];
      if (basis) addKpi(metaEl, "归属依据", basis);
      if (data.rel_path) {
        addKpi(metaEl, "卡片文件", makeEl("code", "", String(data.rel_path)), "is-full");
      }
    }

    if (relPathEl) {
      relPathEl.textContent = String(data.rel_path || "");
    }
  }

  function openDialog(dlg) {
    if (!dlg) return;
    if (typeof dlg.showModal === "function") {
      if (!dlg.open) dlg.showModal();
    } else {
      dlg.setAttribute("open", "");
      dlg.open = true;
    }
  }

  function closeDialog(dlg) {
    if (!dlg) return;
    if (typeof dlg.close === "function") {
      if (dlg.open) dlg.close();
    } else {
      dlg.removeAttribute("open");
      dlg.open = false;
    }
    if (lastTriggerEl && typeof lastTriggerEl.focus === "function" && lastTriggerEl.isConnected !== false) {
      try {
        lastTriggerEl.focus();
      } catch (_) {}
    }
    lastTriggerEl = null;
  }

  function openCardModal(cardEl, triggerEl) {
    if (!cardEl) return false;
    const dataEl = cardEl.querySelector(".js-solution-card-data");
    const dlg = document.getElementById("dlg-solution-card");
    if (!dataEl || !dlg) return false;
    let payload;
    try {
      payload = JSON.parse(dataEl.value || dataEl.textContent || "{}");
    } catch (_) {
      return false;
    }
    if (!payload || typeof payload !== "object") return false;
    lastTriggerEl = triggerEl || cardEl.querySelector(".js-open-solution-card") || cardEl;
    populateSolutionModal(dlg, payload);
    openDialog(dlg);
    return true;
  }

  function applySolutionCardFilter(section) {
    if (!section || !section.querySelector(".compound-solution-card[data-search-text]")) return;
    const filters = Array.from(section.querySelectorAll(".js-compound-filter")).filter((el) => el.value);
    let matches = 0;
    for (const item of section.querySelectorAll(".compound-filter-item")) {
      const haystack = (item.dataset?.searchText || item.textContent || "").toLowerCase();
      item.hidden = !filters.every((el) =>
        el.dataset?.filter === "search"
          ? haystack.includes(String(el.value || "").trim().toLowerCase())
          : el.dataset?.filter === "domains"
            ? (item.dataset?.domains || "").split(" ").includes(el.value)
            : item.dataset?.[el.dataset?.filter] === el.value
      );
      if (!item.hidden) matches++;
    }
    const emptyEl = section.querySelector(".compound-filter-empty");
    if (emptyEl) emptyEl.hidden = matches !== 0;
  }

  document.addEventListener("click", (event) => {
    const target = event.target;
    if (!target || typeof target.closest !== "function") return;

    const closeBtn = target.closest(".js-close-solution-modal");
    if (closeBtn) {
      closeDialog(closeBtn.closest("dialog") || document.getElementById("dlg-solution-card"));
      return;
    }

    if (target.id === "dlg-solution-card") {
      closeDialog(target);
      return;
    }

    const openBtn = target.closest(".js-open-solution-card");
    if (openBtn) {
      const card = openBtn.closest(".compound-solution-card");
      if (card) openCardModal(card, openBtn);
      return;
    }

    const card = target.closest(".compound-solution-card");
    if (!card) return;
    if (target.closest("a, button, input, select, textarea, summary")) return;
    const selection = typeof window !== "undefined" && typeof window.getSelection === "function"
      ? String(window.getSelection() || "").trim()
      : "";
    if (selection) return;
    openCardModal(card, card.querySelector(".js-open-solution-card") || card);
  });

  document.addEventListener("keydown", (event) => {
    if (event.key !== "Escape") return;
    const dlg = document.getElementById("dlg-solution-card");
    if (dlg && (dlg.open || dlg.hasAttribute?.("open"))) {
      closeDialog(dlg);
    }
  });

  for (const evtName of ["input", "change"]) {
    document.addEventListener(evtName, (event) => {
      const target = event.target;
      if (!target || typeof target.matches !== "function" || !target.matches(".js-compound-filter")) return;
      applySolutionCardFilter(target.closest(".compound-section"));
    });
  }
})();
