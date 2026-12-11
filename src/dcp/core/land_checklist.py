"""A compact, human-readable rendering of the resolved land policy."""


def land_checklist(verify, review, protected, signoff, route, *, basis):
    reasons = {r["command"]: r for r in verify.get("reasons", ()) if isinstance(r, dict) and "command" in r}
    commands = []
    summary = [] if basis == "changed_files" else ["按任务声明范围预估，合入时以实际改动文件为准"]
    for cmd in verify["commands"]:
        name = cmd["name"]
        rule = reasons.get(name, {})
        if rule.get("unconditional"):
            why = "所有改动均运行"
        elif rule.get("matched"):
            why = f"{', '.join(rule['matched'])} 命中 {', '.join(rule['paths'])}"
        elif rule.get("paths"):
            why = "尚无具体改动文件，按完整候选计划列出"
        else:
            why = "、".join(str(r) for r in verify.get("reasons", ()) if isinstance(r, str)) or "验证插件选中"
        commands.append({"name": name, "stage": cmd["stage"], "paths": rule.get("paths", []),
                         "matched": rule.get("matched", []), "reason": why})
        summary.append(f"阶段 {cmd['stage']} 运行 {name}（{why}）")
    if not commands:
        summary.append(f"验证：{verify.get('reason') or '由外部工作流执行'}")
    pre = review["pre_land"]
    enabled = review["post_land"].get("enabled", True)
    skip = pre["gated_skip_reason"] or ("policy_exempt" if pre["profile"] == "exempt" else None)
    summary.append(f"审查模式 {review['mode']}，合入前 {pre['mode']}，合入后{'启用' if enabled else '关闭'}")
    if skip:
        reason = {"serial_lock": "改动由串行合入锁保护", "outside_review_route": "未命中合入前审查规则",
                  "policy_exempt": "命中项目免审规则"}.get(skip, skip)
        summary.append(f"合入前免审（{reason}）")
    for stage, families in route.items():
        label = "合入前" if stage == "pre_land" else "合入后"
        summary.append(f"{label}预计由 {'、'.join(families) or '无可用家族'} 评审")
    human = signoff["requires_human_signoff"]
    signoff_reasons = signoff["reasons"] if human else []
    reason_labels = [r.replace("human_signoff_path:", "路径 ").replace("human_signoff_label:", "标签 ")
                     .replace("milestone_anchor", "里程碑锚点") for r in signoff_reasons]
    summary.append(f"需要人工签收（{'、'.join(reason_labels)}）" if human else "无需人工签收")
    summary.append(f"命中受保护路径 {'、'.join(protected)}" if protected else "未命中受保护路径")
    return {
        "basis": basis, "commands": commands, "verification_status": verify.get("status", "planned"),
        "review": {"mode": review["mode"], "pre_land": {**pre, "skip_reason": skip},
                   "post_land": {"enabled": enabled}, "reviewer_families": route},
        "human_signoff": {"required": human, "reasons": signoff_reasons}, "protected_paths": protected, "summary": summary,
    }
