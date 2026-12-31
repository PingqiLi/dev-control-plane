# Working on Dev Control Plane (Contributor & Agent Guide)

> **Using DCP inside your own repository?** Copy the project-agnostic template from [docs/getting-started/agent-setup.md](docs/getting-started/agent-setup.md) into your repository's `AGENTS.md` / `CLAUDE.md`. This file governs contributing to **Dev Control Plane itself**.

## Standard DCP delivery loop

Use `dcp guide --compact` for read-only orientation. Before writing, read `dcp guide` and follow the [worker workflow](docs/guides/worker-workflow.md). Use the configured task authority, claim an isolated worktree, then read `dcp task context --id <TASK_ID>` there. Check current path policy, lessons, dependencies and any changed contract. Follow the guide's delivery command with the actual author model. Track the original operation through timeout and check acceptance separately.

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
