"""Copyable, bound-worktree commands shared by the project guide and TaskBoard."""


def worker_commands(project, delivery_mode, task_id="<TASK_ID>", commit="<SHA>"):
    target = f"--project {project} --id {task_id}"
    pr = " --pr <PR_NUMBER>" if delivery_mode == "github_pr" else ""
    return {
        "claim_worktree": f"dcp task claim {target} --harness <HARNESS> --worktree --author-model <model>",
        "context": f"dcp task context {target}",
        "ack": f"dcp task ack {target} --rev <REV>",
        "block": f'dcp task block {target} --bound --kind external_wait --reason "<reason>"',
        "escalate": (
            f'dcp task escalate {target} --bound --harness <HARNESS> --reason "<decision needed>" '
            '--question "<question>" --option "Option A::apply_guidance_and_requeue"'
        ),
        "land": f"dcp land --wait --project {project}{pr} --commit {commit} --task {task_id} --author-model <model>",
    }
