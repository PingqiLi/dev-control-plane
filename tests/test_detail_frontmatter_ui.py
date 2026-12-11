"""Unit tests for structured Markdown frontmatter extraction & card rendering in task details."""

from __future__ import annotations

import html as html_lib
import re

from dcp.server.ui import ASSETS, UI_CSS, render_board_page, render_task_details_html
from dcp.server.ui.md_frontmatter import (
    build_issue_task_map,
    frontmatter_issue_task_map,
    render_markdown_frontmatter_html,
    split_markdown_frontmatter,
)


def _base_task(task_id: str = "CORE-100") -> dict:
    return {
        "task_id": task_id,
        "title": "Frontmatter rendering task",
        "state": "ready",
        "priority": 30,
        "depends_on": [],
        "context": {"labels": []},
    }


def _extract_textarea_raw(rendered_html: str) -> str:
    m = re.search(
        r'<textarea class="detail-md-source hidden"[^>]*>(.*?)</textarea>',
        rendered_html,
        re.DOTALL,
    )
    assert m is not None, "Expected hidden .detail-md-source textarea"
    return html_lib.unescape(m.group(1))


def _extract_div_inner(rendered_html: str, open_tag: str) -> str:
    start = rendered_html.find(open_tag)
    assert start >= 0, f"Expected tag {open_tag!r}"
    pos = start + len(open_tag)
    depth = 1
    for m in re.finditer(r"<div\b|</div>", rendered_html[pos:]):
        if m.group(0) == "</div>":
            depth -= 1
            if depth == 0:
                return rendered_html[pos : pos + m.start()]
        else:
            depth += 1
    raise AssertionError(f"Unclosed {open_tag!r}")


def _extract_markdown_body(rendered_html: str) -> str:
    return _extract_div_inner(rendered_html, '<div class="detail-markdown md-body">')


def test_trailing_metadata_block_renders_card_before_prose_and_preserves_raw_source() -> None:
    raw_md = (
        "## 目标\n"
        "升级任务详情 Markdown 渲染，让结构化元数据自动展示在顶部卡片。\n\n"
        "## 实现要点\n"
        "- 保持正文整洁可读\n\n"
        "Priority: P1\n"
        "Depends on: #2278, #2279, CORE-80, OPS-95\n"
        "Owned paths: configs/a.yaml, docs/b.md\n"
    )
    html = render_task_details_html(
        _base_task(),
        active_pid="demo",
        task_state_map={"gh-2278": "done", "CORE-80": "ready"},
        description_info={"status": "complete", "text": raw_md, "cas_sha256": "abc"},
    )

    fm_idx = html.index('<div class="detail-md-frontmatter" aria-label="文档元数据">')
    md_idx = html.index('<div class="detail-markdown md-body">')
    assert fm_idx < md_idx, "Frontmatter card must render BEFORE .detail-markdown prose body"

    # Chinese labels & rich value rendering
    assert "优先级" in html
    assert '<span class="badge prio-p1 fm-prio-badge">P1</span>' in html
    assert "前置依赖" in html
    assert '<a href="?view=tasks&amp;task=gh-2278"' in html
    assert 'data-jump-task-id="gh-2278" data-dep-issue="2278"' in html and ">#2278</a>" in html
    # Unmapped #2279 preserves structured #2279 instead of blindly guessing gh-2279
    assert '<a href="?view=tasks&amp;task=%232279"' in html
    assert 'data-jump-task-id="#2279" data-dep-issue="2279"' in html and ">#2279</a>" in html
    assert '<a href="?view=tasks&amp;task=CORE-80"' in html
    assert 'data-jump-task-id="CORE-80"' in html and ">CORE-80</a>" in html
    assert '<a href="?view=tasks&amp;task=OPS-95"' in html
    assert 'data-jump-task-id="OPS-95"' in html and ">OPS-95</a>" in html
    # State awareness from task_state_map applies subtle done/wait chip classes
    assert 'js-jump-task chip-dep-done" data-jump-task-id="gh-2278"' in html
    assert 'js-jump-task chip-dep-wait" data-jump-task-id="CORE-80"' in html
    assert "涉及路径" in html
    assert '<code class="path-chip fm-path-chip">configs/a.yaml</code>' in html
    assert '<code class="path-chip fm-path-chip">docs/b.md</code>' in html

    # Raw metadata lines are stripped from rendered prose body
    body_html = _extract_markdown_body(html)
    assert "升级任务详情 Markdown 渲染" in body_html
    assert "Priority: P1" not in body_html
    assert "Depends on:" not in body_html
    assert "Owned paths:" not in body_html

    # Original raw markdown is preserved verbatim in hidden textarea for copy button
    assert _extract_textarea_raw(html) == raw_md

    # Strict CSP: no inline styles or inline event handlers
    assert 'style="' not in html
    assert "onclick=" not in html


def test_leading_yaml_frontmatter_with_lists_and_all_known_labels() -> None:
    raw_md = (
        "---\n"
        "priority: P0\n"
        "depends_on:\n"
        '  - "#101"\n'
        "  - RESEARCH-80\n"
        "owned_paths: [src/ui/a.py, src/ui/b.py]\n"
        "labels:\n"
        "  - domain:ui\n"
        "  - scope:gate\n"
        "milestone: M2\n"
        "track: goal\n"
        "goal: `CORE-01`\n"
        "status: ready\n"
        "owner: alice\n"
        "reviewer: bob\n"
        "---\n\n"
        "正文第一段。\n"
    )
    entries, body = split_markdown_frontmatter(raw_md)
    assert [e.key for e in entries] == [
        "priority",
        "depends_on",
        "owned_paths",
        "labels",
        "milestone",
        "track",
        "goal",
        "status",
        "owner",
        "reviewer",
    ]
    assert body == "正文第一段。"

    html = render_task_details_html(
        _base_task(),
        active_pid="demo",
        task_state_map={},
        description_info={"status": "complete", "text": raw_md},
    )
    assert html.index('class="detail-md-frontmatter"') < html.index('class="detail-markdown md-body"')
    for expected_label in ("优先级", "前置依赖", "涉及路径", "标签", "里程碑", "轨道", "目标", "状态", "负责人", "reviewer"):
        assert f'<span class="fm-label">{expected_label}</span>' in html
    assert '<span class="badge prio-p0 fm-prio-badge">P0</span>' in html
    assert 'href="?view=tasks&amp;task=%23101"' in html
    assert 'data-jump-task-id="#101" data-dep-issue="101"' in html and ">#101</a>" in html
    assert 'href="?view=tasks&amp;task=RESEARCH-80"' in html
    assert 'data-jump-task-id="RESEARCH-80"' in html and ">RESEARCH-80</a>" in html
    assert '<code class="path-chip fm-path-chip">src/ui/a.py</code>' in html
    assert '<span class="chip fm-label-chip">domain:ui</span>' in html
    assert '<span class="chip fm-label-chip">scope:gate</span>' in html
    assert "<code>CORE-01</code>" in html
    assert _extract_markdown_body(html) == "<p>正文第一段。</p>"
    assert _extract_textarea_raw(html) == raw_md


def test_leading_plain_bold_and_bullet_metadata_with_decorative_hr() -> None:
    raw_md = (
        "- **Priority**: P2\n"
        "- **Depends on:** `#300`, `OPS-12`\n"
        "- **Owned paths**: `src/app.py`, `tests/test_app.py`\n"
        "- **Labels**: domain:core, bug\n\n"
        "---\n\n"
        "## 正文说明\n"
        "这里是正文。\n"
    )
    entries, body = split_markdown_frontmatter(raw_md)
    assert [e.key for e in entries] == ["priority", "depends_on", "owned_paths", "labels"]
    assert body == "## 正文说明\n这里是正文。"

    fm_html = render_markdown_frontmatter_html(entries, issue_task_map={300: "CORE-300"})
    assert '<span class="badge prio-p2 fm-prio-badge">P2</span>' in fm_html
    assert 'href="?view=tasks&amp;task=CORE-300"' in fm_html
    assert 'data-jump-task-id="CORE-300" data-dep-issue="300"' in fm_html
    assert 'data-jump-task-id="OPS-12"' in fm_html
    assert '<code class="path-chip fm-path-chip">src/app.py</code>' in fm_html
    assert '<span class="chip fm-label-chip">domain:core</span>' in fm_html


def test_long_dependency_and_path_lists_collapse_with_overflow_toggle() -> None:
    deps = ", ".join([f"#{2200 + i}" for i in range(5)] + ["CORE-80", "OPS-95", "UI-12", "PIPE-9"])
    paths = ", ".join([f"src/mod_{i}/file_{i}.py" for i in range(6)])
    raw_md = (
        "核心任务正文。\n\n"
        "Priority: 20\n"
        f"Depends on: {deps}\n"
        f"Owned paths: {paths}\n"
    )
    html = render_task_details_html(
        _base_task(),
        active_pid="demo",
        task_state_map={},
        description_info={"status": "complete", "text": raw_md},
    )
    # Numeric priority 20 maps via _priority_badge -> P1 (prio-p1)
    assert '<span class="badge prio-p1 fm-prio-badge" title="优先级值：20">P1</span>' in html
    # 9 deps -> first 6 visible + 3 collapsed
    assert "+ 其余 3 项依赖" in html
    assert '<span class="fm-count">9</span>' in html
    # 6 paths -> first 4 visible + 2 collapsed
    assert "+ 其余 2 条路径" in html
    assert '<span class="fm-count">6</span>' in html
    # All jump IDs still exist inside the card (both visible and overflow)
    assert 'data-jump-task-id="#2200" data-dep-issue="2200"' in html
    assert 'data-jump-task-id="PIPE-9"' in html
    assert '<code class="path-chip fm-path-chip">src/mod_5/file_5.py</code>' in html


def test_github_issue_snapshot_and_metadata_only_description() -> None:
    issue_md = (
        "Issue 正文描述。\n\n"
        "Priority: P3\n"
        "Depends on: #42\n"
        "Owned paths: docs/guide.md\n"
    )
    issue_html = render_task_details_html(
        _base_task(),
        active_pid="demo",
        task_state_map={},
        issue_body_info={"status": "complete", "text": issue_md},
    )
    assert issue_html.index('class="detail-md-frontmatter"') < issue_html.index('class="detail-markdown md-body"')
    assert '<span class="badge prio-p3 fm-prio-badge">P3</span>' in issue_html
    assert 'data-jump-task-id="#42" data-dep-issue="42"' in issue_html
    assert 'href="?view=tasks&amp;task=%2342"' in issue_html
    assert "Priority: P3" not in _extract_markdown_body(issue_html)
    assert _extract_textarea_raw(issue_html) == issue_md

    meta_only = "Priority: P1\nDepends on: none\nOwned paths: src/only.py\n"
    only_html = render_task_details_html(
        _base_task(),
        active_pid="demo",
        task_state_map={},
        description_info={"status": "complete", "text": meta_only},
    )
    assert 'class="detail-md-frontmatter is-standalone"' in only_html
    assert '<span class="fm-empty">无</span>' in only_html
    assert '<div class="detail-markdown md-body">' not in only_html
    assert _extract_textarea_raw(only_html) == meta_only


def test_xss_escaping_and_strict_csp_in_frontmatter() -> None:
    mal_md = (
        "---\n"
        'priority: P1 <script>alert(1)</script>\n'
        'depends_on: #12, <img src=x onerror="alert(2)">, CORE-9\n'
        'owned_paths: src/<svg onload=alert(3)>.py, docs/"bad".md\n'
        'labels: <b onmouseover="x">lbl</b>, ok-label\n'
        'owner: <script>evil()</script>\n'
        'custom_key: [a, "<script>y</script>"]\n'
        "---\n\n"
        "Safe body text.\n"
    )
    html = render_task_details_html(
        _base_task(),
        active_pid="demo",
        task_state_map={},
        description_info={"status": "complete", "text": mal_md},
    )
    # Strip hidden raw textarea before checking rendered HTML output for raw tags
    rendered_without_textarea = re.sub(
        r'<textarea class="detail-md-source hidden"[^>]*>.*?</textarea>',
        "",
        html,
        flags=re.DOTALL,
    )
    fm_html = _extract_div_inner(html, '<div class="detail-md-frontmatter" aria-label="文档元数据">')
    assert "<script>" not in rendered_without_textarea
    assert "<img " not in rendered_without_textarea
    assert "<svg" not in fm_html
    assert 'onmouseover="x"' not in rendered_without_textarea
    assert 'onerror="alert(2)"' not in rendered_without_textarea
    assert 'style="' not in rendered_without_textarea
    assert 'onclick="' not in rendered_without_textarea
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in fm_html
    assert "&lt;script&gt;evil()&lt;/script&gt;" in fm_html
    assert "&lt;b onmouseover=&quot;x&quot;&gt;lbl&lt;/b&gt;" in fm_html
    assert 'data-jump-task-id="#12" data-dep-issue="12"' in fm_html
    assert 'data-jump-task-id="CORE-9"' in fm_html


def test_conservative_parser_leaves_prose_colons_mixed_lists_and_code_blocks_untouched() -> None:
    prose_with_colons = (
        "## 背景\n"
        "Note: 这是普通说明中的冒号。\n"
        "Priority: P1 只是插在正文段落中间的示例，绝不能被误剥离。\n"
        "Owner: 由网关团队统一维护接口契约。\n\n"
        "## 步骤\n"
        "- Owner: 检查日志配置\n"
        "- 保持向后兼容，不改动旧字段\n\n"
        "```yaml\n"
        "Priority: P0\n"
        "Depends on: #999\n"
        "```\n"
    )
    entries, body = split_markdown_frontmatter(prose_with_colons)
    assert entries == []
    assert body == prose_with_colons

    # Horizontal rule between prose sections must NOT be misparsed as YAML frontmatter
    hr_prose = "---\n这是一段普通说明文本，不是 YAML。\n---\n\n正文继续。\n"
    entries_hr, body_hr = split_markdown_frontmatter(hr_prose)
    assert entries_hr == []
    assert body_hr == hr_prose

    # Long prose sentence starting with soft key `Status:` / `Goal:` at bottom stays untouched
    soft_prose = (
        "## 故障分析\n"
        "排查后确认原因如下。\n\n"
        "Status: 我们在集成环境中复现了连接池耗尽问题，需要调优重试退避并补充指标。\n"
    )
    entries_soft, body_soft = split_markdown_frontmatter(soft_prose)
    assert entries_soft == []
    assert body_soft == soft_prose

    # Trailing single soft key directly attached to prose paragraph (no blank line) stays untouched
    attached_prose = "请确认本次变更的最终签收人：\nOwner: alice\n"
    entries_att, body_att = split_markdown_frontmatter(attached_prose)
    assert entries_att == []
    assert body_att == attached_prose


def test_mid_document_standalone_metadata_block_extracted_after_prepend_banner() -> None:
    """Prepend banners (`## 收口说明` + `---`) often leave Priority/Depends on/Owned paths mid-document."""
    raw_md = (
        "## 收口说明（替代原绑定任务 `gh-2280`）\n\n"
        "本单是双轨汇合关口：\n"
        "- 满足全部前置验收条件后签收发布。\n\n"
        "---\n\n"
        "Priority: P1\n"
        "Depends on: #2278, #2279, `CORE-80`, `OPS-95`, `OPS-418`, `OPS-445`, `DATA-455`, `OPS-456`\n"
        "Owned paths: configs/agent/producer.yaml, configs/agent/conventions.yaml, docs/manual/ops/deploy.md\n\n"
        "## 当前并行排程\n\n"
        "按依赖顺序并行推进。\n"
    )
    entries, body = split_markdown_frontmatter(raw_md)
    assert [e.key for e in entries] == ["priority", "depends_on", "owned_paths"]
    assert "## 收口说明" in body
    assert "## 当前并行排程" in body
    assert "Priority: P1" not in body
    assert "Depends on:" not in body
    assert "Owned paths:" not in body

    html = render_task_details_html(
        _base_task("OPS-603"),
        active_pid="demo",
        task_state_map={"gh-2278": "done", "CORE-80": "ready", "OPS-95": "done"},
        description_info={"status": "complete", "text": raw_md},
    )
    fm_idx = html.index('<div class="detail-md-frontmatter" aria-label="文档元数据">')
    md_idx = html.index('<div class="detail-markdown md-body">')
    assert fm_idx < md_idx
    assert '<span class="badge prio-p1 fm-prio-badge">P1</span>' in html
    assert 'js-jump-task chip-dep-done" data-jump-task-id="gh-2278"' in html
    assert 'js-jump-task chip-dep-wait" data-jump-task-id="CORE-80"' in html
    assert 'js-jump-task chip-dep-done" data-jump-task-id="OPS-95"' in html
    assert "+ 其余 2 项依赖" in html
    assert '<code class="path-chip fm-path-chip">configs/agent/producer.yaml</code>' in html
    assert '<code class="path-chip fm-path-chip">docs/manual/ops/deploy.md</code>' in html
    assert _extract_textarea_raw(html) == raw_md

    # Conservative guard: a mid-document block inside fenced code or with only 1 key must NOT be stripped
    single_key_mid = "## 说明\n\nOwner: team-a\n\n## 后续\n正文。\n"
    assert split_markdown_frontmatter(single_key_mid) == ([], single_key_mid)

    soft_only_mid = "## 说明\n\nGoal: 提升吞吐\nStatus: ready\n\n## 后续\n正文。\n"
    assert split_markdown_frontmatter(soft_only_mid) == ([], soft_only_mid)


def test_modular_frontmatter_css_loaded_into_ui_assets() -> None:
    assert ".detail-md-frontmatter" in UI_CSS
    assert ".detail-md-frontmatter" in ASSETS["settings.css"].data.decode("utf-8")
    assert ".fm-grid" in UI_CSS
    assert ".fm-item-wide" in UI_CSS
    assert "white-space: nowrap;" in UI_CSS


def test_hash_issue_depends_resolves_to_actual_internal_task_id_and_keeps_explicit_gh_id() -> None:
    raw_md = (
        "依赖解析校验。\n\n"
        "Priority: P1\n"
        "Depends on: #42, gh-42, #999\n"
    )
    tasks = [
        {"task_id": "A", "title": "Consumer", "state": "ready", "priority": 30, "depends_on": [], "context": {"labels": [], "description_excerpt": raw_md}},
        {"task_id": "B", "title": "Provider issue", "state": "done", "priority": 30, "depends_on": [], "context": {"labels": [], "issue_number": 42}},
    ]
    issue_map = build_issue_task_map(tasks)
    assert issue_map == {42: "B"}

    # Explicit issue_task_map resolves #42 -> B (done) while keeping explicit gh-42 literal
    entries, _ = split_markdown_frontmatter(raw_md)
    fm_html = render_markdown_frontmatter_html(
        entries,
        task_state_map={"A": "ready", "B": "done"},
        issue_task_map=issue_map,
    )
    assert '<a href="?view=tasks&amp;task=B" class="chip fm-dep-chip js-jump-task chip-dep-done" data-jump-task-id="B" data-dep-issue="42"' in fm_html
    assert '>#42</a>' in fm_html
    assert '<a href="?view=tasks&amp;task=gh-42" class="chip fm-dep-chip js-jump-task" data-jump-task-id="gh-42"' in fm_html
    assert '>gh-42</a>' in fm_html
    assert 'data-jump-task-id="gh-42" data-dep-issue=' not in fm_html
    assert '<a href="?view=tasks&amp;task=%23999" class="chip fm-dep-chip js-jump-task" data-jump-task-id="#999" data-dep-issue="999"' in fm_html
    assert 'data-jump-task-id="gh-999"' not in fm_html

    # Context-bound frontmatter_issue_task_map propagates through render_task_details_html
    with frontmatter_issue_task_map(issue_map):
        det_html = render_task_details_html(
            tasks[0],
            active_pid="demo",
            task_state_map={"A": "ready", "B": "done"},
            description_info={"status": "complete", "text": raw_md},
        )
    assert '<a href="?view=tasks&amp;task=B" class="chip fm-dep-chip js-jump-task chip-dep-done" data-jump-task-id="B" data-dep-issue="42"' in det_html

    # Full board SSR via cards.py attaches data-issue-number + #42 alias and resolves inline frontmatter #42 -> B
    board_html = render_board_page(
        projects=[{"project_id": "demo", "repository_slug": "org/demo"}],
        active_project={"project_id": "demo", "repository_slug": "org/demo"},
        tasks=tasks,
        progress={"total": 2, "by_state": {"ready": 1, "done": 1}},
        ready_next_ids={"A"},
        operations=[],
        health={},
    )
    assert 'data-task-id="B"' in board_html
    assert 'data-issue-number="42"' in board_html
    assert 'data-aliases="#42"' in board_html
    assert '<a href="?view=tasks&amp;task=B" class="chip fm-dep-chip js-jump-task chip-dep-done" data-jump-task-id="B" data-dep-issue="42"' in board_html
    assert 'data-jump-task-id="gh-42"' in board_html

