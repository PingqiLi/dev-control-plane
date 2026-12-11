(function () {
  "use strict";
  const themes = ["system", "light", "dark"];
  const names = {system: "跟随系统", light: "浅色", dark: "深色"};
  const root = document.documentElement;
  let theme = "system";
  try {
    const saved = localStorage.getItem("dcp_ui_theme");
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
    status.textContent = "处理中…";
    Promise.resolve().then(action).then(message => { status.textContent = message; })
      .catch(error => { status.textContent = error.message; }).finally(() => { control.disabled = false; });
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
        await request(base + "/patrol/run", {});
        return "巡检已完成";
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
  draft.addEventListener("input", () => { revision++; preview = null; result.hidden = true; });
  draft.addEventListener("submit", event => {
    event.preventDefault();
    run(draft.querySelector("button"), async () => {
      const changes = {};
      const current = revision;
      for (const field of draft.elements) {
        if (field.type === "checkbox" && field.checked !== field.defaultChecked) changes[field.name] = field.checked;
        if (field.name === "task_display_prefixes" && field.value !== field.defaultValue) changes[field.name] = readPrefixes(field.value);
      }
      if (!Object.keys(changes).length) return "没有配置变更";
      const data = await request(base + "/settings/patch-preview", {changes});
      if (Number(document.body.dataset.version) !== data.expected_updated_at) return "项目配置已更新，请重新打开设置并核对变更";
      if (revision !== current) return "草稿已修改，请重新预览";
      document.getElementById("draft-toml").value = data.toml;
      document.getElementById("draft-diff").textContent = data.diff;
      preview = {changes, expected_updated_at: data.expected_updated_at};
      result.hidden = false;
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
  const copy = document.getElementById("copy-toml");
  copy.addEventListener("click", () => run(copy, async () => {
    await navigator.clipboard.writeText(document.getElementById("draft-toml").value);
    return "已复制 TOML";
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
