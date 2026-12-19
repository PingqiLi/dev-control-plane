"""Current, display-only path policy for guides, author packets and both UI renderers."""
from __future__ import annotations

from .path_scope import path_capabilities, resolve_path_scope_policy


def path_instruction(caps):
    """Incomplete or older capability reports must not promise automatic handling."""
    caps = caps or {}
    mode = caps.get("mode")
    if mode == "read_only":
        return "当前项目只读。请勿修改文件或提交合入。"
    if mode == "strict":
        return "修改和新增文件都要在声明的 `paths` 范围内。受保护路径仍须授权。"
    if mode == "adaptive" and caps.get("automatic_delivery") is True:
        if caps.get("parallel_paths") is True:
            return ("`paths` 仅为可选参考入口，不是修改边界；按业务契约与真实调用链完整交付。"
                    "普通文件可并行修改，即使涉及同一文件，也各自在独立工作树正常认领，无需因重叠而等锁或改计划。"
                    "DCP 在交付时自动检查实际改动与最新主干；若遇并行冲突，会附带对端任务契约，请在原工作树结合双方规约整合后复测提交。"
                    "受保护路径仍须授权。")
        return "新认领按项目规则预留 `paths`。DCP 在交付时自动检查相关改动，受保护路径仍须授权。"
    if mode == "adaptive":
        return "路径观测仅供参考。请按实时指南核对许可范围。"
    if mode == "legacy":
        return "Check `dcp guide` for `paths` reservations and new-file exceptions."
    return "请先读 `dcp guide` 核对当前项目的 `paths` 规则。"


def agent_path_capabilities(config):
    """Publish the decision, never the project's private exception list."""
    caps = path_capabilities(config)
    if caps.get("parallel_paths"):
        caps["exclusive_requests"] = bool(resolve_path_scope_policy(config).exclusive_path_prefixes)
    return caps


def author_path_guidance(config, task):
    caps = path_capabilities(config)
    instruction = path_instruction(caps)
    if (task._holds_claim and caps["mode"] != "read_only"
            and bool(caps.get("parallel_paths")) != ("claim_exclusive_paths" in task.context)):
        instruction += "本次认领沿用旧规则，现有预留以任务回执为准，无需重新认领。"
    return instruction
