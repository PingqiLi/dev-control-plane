# Working on Dev Control Plane (Contributor & Agent Guide)

> **Using DCP inside your own repository?** Copy the project-agnostic template from [docs/getting-started/agent-setup.md](docs/getting-started/agent-setup.md) into your repository's `AGENTS.md` / `CLAUDE.md`. This file governs contributing to **Dev Control Plane itself**.

## Standard DCP delivery loop

Before creating, changing, claiming or delivering a TaskBoard task, run `dcp guide` in the registered checkout. It returns the current task authority, path policy, semantic category labels and project-specific commands. Refresh it when resuming work from an old prompt.

1. Create, update and claim work through the TaskBoard (route external issue edits through DCP's mirror and changes to `main` through verified `dcp land`).
2. Claim in a short-lived worktree, `cd` into the returned `worktree_path`, and read the live scope, acceptance criteria and any injected `compound_lessons` with `dcp task context --id <TASK_ID>`:
   ```sh
   dcp guide
   dcp task next --limit 1
   dcp task claim --id <TASK_ID> --harness <HARNESS> --worktree --author-model <MODEL>
   dcp task context --id <TASK_ID>
   ```
3. When the live guide enables adaptive parallel paths, ordinary code paths need no `--paths` declaration and the default lean author context lists only authorized protected/sensitive paths (not an ordinary file fence; explicit leases appear in `exclusive_paths`). Identify independent top-level DAG tasks with `dcp task orchestrate` or `dcp task next` (upstream prerequisites of high-priority goals/gates inherit priority automatically). Different tasks can edit the same ordinary file in separate worktrees — use the ordinary claim above even for shared interfaces or refactors. Read `global_conventions`, `upstream_dependencies`, and `downstream_dependents` in task context, check the current claim receipt for actual reservations, and follow `path_advisory` for changed files. Respect project limits and protected-path approvals. Run targeted tests locally, commit inside the worktree, push to the remote staging ref for remote canonical repositories (`git push <remote> HEAD:refs/staging/<TASK_ID>`), and submit with the active claim token:
   ```sh
   dcp land --wait --commit <SHA> --task <TASK_ID> --claim-token <TOKEN>
   ```
4. Inspect both `operation.state` and `task_completion.state`. HTTP 202 confirms queueing. Follow the same operation during a path wait. On timeout run the receipt's `follow_up_command`. For a parallel merge conflict or combined integration check failure, read the attached intervening task contracts (`conflict_context` / `delivery_conflict`) and reconcile both tasks' requirements in the original worktree before retesting and resubmitting (escalate genuine requirement contradictions). Resolve an `uncertain` operation only after checking external effects.
5. For an ambiguous requirement, escalate the task, record the operator's answer against its decision ID, and acknowledge any new spec revision (`dcp task ack --id <TASK_ID> --rev <REV> --claim-token <TOKEN>`). [Worker workflow](docs/guides/worker-workflow.md)

## Local checkout discipline

- Keep the primary `main` checkout clean so an editable local `dcp` installation always tracks verified commits; never edit code directly in the primary checkout.
- Implement and debug changes inside a short-lived Git worktree (via `dcp task claim --id <TASK_ID> --harness <HARNESS> --worktree --author-model <MODEL>` or `git worktree add`). Run tests and unreleased CLI code inside the worktree with `PYTHONPATH=src` rather than overwriting the global CLI.
- After a candidate lands on `main`, fast-forward the primary checkout (`git pull --ff-only`) to refresh the editable CLI and remove the temporary worktree (`dcp worktree gc --project <PROJECT_ID> --apply` or `git worktree remove`).

## Architecture rules

- Keep Core, pipeline, executors, providers, server, CLI and Web UI free of project names, domain labels and project-specific migration paths. Express policy declaratively. A custom project adapter registers through the five [plugin slots](docs/extending/plugins.md). The [architecture guard](tests/test_architecture_guard.py) enforces import direction and state-write ownership.
- Use `dcp.pipeline.verify` and `dcp.core.contracts.RunSpec` for local sandbox, Docker and GitHub Actions verification. Preserve a single delivery pipeline across execution modes.
- Keep SQLite for hot metadata and digest indexes. Put large payloads in compressed ContentStore, retain their pins, and prune terminal data. Base temporary worktrees on shared bare repositories and read-only dependency layers. Bound warm pools and release slots, and clean workspaces after use.
- Preserve scoped authentication, HMAC webhook verification, exact-head CAS and explicit settlement of uncertain operations. Put test-selection rules in configuration and keep business-file hashes out of the Python core.
- Respect module and function size budgets in `tests/test_god_file_ratchet.py` (extract cohesive helpers into sibling modules rather than growing grandfathered files).
- Maintain client releases and project-specific operational pipelines separately from Core.

## Verification before submitting

Run the test suite, docs-as-caller checks and benchmark from the repository root (or inside your worktree with `PYTHONPATH=src`):

```sh
pytest -v
python3 scripts/benchmark.py
```

When modifying CLI flags, docs or examples, also verify `pytest tests/test_docs_as_caller.py tests/test_docs_and_examples.py tests/test_god_file_ratchet.py`. [Contributor guide](CONTRIBUTING.md)
