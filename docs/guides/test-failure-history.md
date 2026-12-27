# CI Test Failure Capture, History & Targeted Rerun

DCP captures live `pytest` and `pytest-xdist` failure events during verification, persists compact redacted failure history across routine log pruning, and supports fail-closed managed targeted reruns for exact test node IDs.

## 1. Live Incremental Event Capture

For any verification command that invokes `pytest` (directly, via `python -m pytest`, `uv run pytest`, or shell wrappers) under `LocalSandboxExecutor` or `DockerHostExecutor`:

- DCP mounts a read-only zero-dependency stdlib plugin (`_dcp_pytest_events`) and a host-side event directory outside ephemeral container `tmpfs`.
- Each worker appends events to its own NDJSON file (`events-<worker>-<pid>.ndjson`), flushing every event and calling `os.fsync()` on failures, collection errors, and `pytest-xdist` worker crashes (`pytest_handlecrashitem`).
- If a run is terminated by timeout (`SIGKILL`), OOM, or worker crash before exit summary printing, all previously reported failures remain locatable after container removal.
- Captured event states are strictly separated:
  - `failed`: confirmed assertion/runtime failure (`setup` / `call` / `teardown` / `collect` / `crash`).
  - `interrupted`: test that started before termination without finishing (never misclassified as `failed`).
  - `not_run`: collected test that never started.
  - `unknown`: failed pytest step whose event stream was unavailable or unparseable.
- Credentials, bearer tokens, DSN passwords, and private keys are redacted, and traceback/output excerpts are bounded (`traceback_truncated`).
- Set `DCP_TEST_EVENTS_DISABLE=1` in a lane's command environment to opt out for a specific step.
- Capture never alters existing CI pass/fail decisions or non-pytest steps.

## 2. Persistent Failure History & Pruning Behavior

Settled verification runs ingest factual failure records into two SQLite tables (`test_failure_cases` and `test_failure_occurrences`) correlated by `project_id`, `task_id`, `operation_id`, `run_id`, `lane`, `commit_sha`, `base_sha`, `integration_tree_sha`, and `env_fingerprint`:

- Earlier failure occurrences are never overwritten by later reruns or baseline control runs; subsequent runs only append new factual observations.
- Missing structured events on failed pytest steps are recorded explicitly with status `unknown`.
- Routine `dcp recover prune` reclaims old `verification_runs` rows and unpinned CAS logs without deleting redacted failure summaries. Queries check live CAS availability and report `raw_evidence_available` and `raw_evidence_status` (`available` | `pruned` | `unavailable`).
- If a previously `resolved` case fails again with the same `(nodeid, error_fingerprint)`, it automatically reopens to `open` and increments `recurrence_count`.

## 3. CLI & HTTP API Usage

### Query and inspect failures

```sh
dcp failures list --project <PROJECT_ID> --status open --last-outcome failed
dcp failures list --project <PROJECT_ID> --task-id <TASK_ID> --format markdown
dcp failures show <CASE_ID> --project <PROJECT_ID>
```

Corresponding HTTP routes (`operations:read` scope):

- `GET /v1/projects/{pid}/test-failures` (optional filters: `status`, `last_outcome` (`passed` | `failed` | `unknown` | `interrupted`), `task_id`, `run_id`, `lane`, `nodeid`, `commit_sha`, `limit`)
- `GET /v1/projects/{pid}/test-failures/{case_id}`

### Attach optional human notes or mark resolved/reopened

```sh
dcp failures note <CASE_ID> --project <PROJECT_ID> --note "Reproduced on main"
dcp failures note <CASE_ID> --project <PROJECT_ID> --note "Fixed" --resolve --commit <SHA>
dcp failures note <CASE_ID> --project <PROJECT_ID> --reopen
```

Corresponding HTTP route (`tasks:write` scope):

- `POST /v1/projects/{pid}/test-failures/{case_id}/note`

### Fail-closed managed targeted rerun

```sh
dcp failures rerun --project <PROJECT_ID> --case-id <CASE_ID> --commit <SHA>
dcp failures rerun --project <PROJECT_ID> --run-id <RUN_ID> --commit <SHA> --wait
dcp failures rerun --project <PROJECT_ID> --nodeid tests/test_example.py::test_case --commit <SHA>
```

Corresponding HTTP routes (`verify:run` scope):

- `POST /v1/projects/{pid}/test-failures/rerun`
- `POST /v1/projects/{pid}/verify` (accepts optional `targeted_nodeids` and `targeted_lane`)

**Safety guarantees:**

- Targeted reruns rewrite only matching pytest lanes to run the exact requested node IDs.
- If no exact node IDs can be located (for example, an `unknown` historical run) or no rewritable pytest lane matches, DCP **fails closed** with an explicit error and **never** falls back to a full test suite run.
- Targeted reruns execute in `targeted_rerun` mode and never satisfy authoritative full-CI checks for `dcp land`.

### Compare a failure with existing evidence

The failure details returned by `dcp failures show <CASE_ID>` include `case.comparison` for the most recent formal failure.
It looks up the recorded base commit and the latest later rerun of that candidate
only when requested. It never schedules CI. A matching failure on the base is
reported as `preexisting_failure`. A recorded pass on the base and failure
on the candidate are reported as `new_regression`. Missing evidence, interrupts
and different runtime settings leave the classification `unknown`.

The comparison checks the captured command, image, services and resource limits
for the same node. For example, a pass with a larger memory budget remains
diagnostic. To supply a missing control, use
`dcp failures rerun --project <PROJECT_ID> --run-id <RUN_ID> --commit <BASE_SHA> --wait`. Omitting the commit selects the
original run's commit. Generated shards can map to the matching full-plan lane.
The rerun covers only its selected nodes. It cannot clear a formal failure,
prove skipped work, or override a project's acceptance policy.
