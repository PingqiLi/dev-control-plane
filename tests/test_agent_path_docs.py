"""Keep the copyable worker workflow separate from operator-only exceptions."""

import re
import shlex
import tomllib
from pathlib import Path

import pytest

from dcp.cli.main import build_parser
from dcp.core import TaskSpec
from test_shared_non_exclusive_paths_and_lean_context import BASE, PID, make_app, post


ROOT = Path(__file__).resolve().parents[1]
REFERENCE = ROOT / "docs/reference"


@pytest.mark.parametrize("name", [
    "AGENTS.md",
    "README.md",
    "docs/zh/index.md",
    "docs/getting-started/agent-setup.md",
    "docs/getting-started/onboard-a-repository.md",
    "docs/guides/worker-workflow.md",
    "docs/guides/path-coordination.md",
    "docs/guides/coordination.md",
    "docs/guides/task-resumption.md",
])
def test_ordinary_instructions_refresh_the_contract_without_teaching_lock_requests(name):
    doc = (ROOT / name).read_text()
    if name.endswith("agent-setup.md"):
        doc = doc.split("````markdown", 1)[1].split("````", 1)[0]
    assert "dcp guide" in doc and "dcp task context" in doc
    assert "--exclusive-paths" not in doc and "exclusive_path_prefixes" not in doc
    assert "coordinate a release before claiming" not in " ".join(doc.split())
    assert "claim paths" not in doc


def test_advanced_example_requires_the_documented_project_grant(tmp_path):
    config = (REFERENCE / "configuration.md").read_text()
    section = config.split("## Task path coordination", 1)[1]
    example = tomllib.loads(section.split("```toml", 1)[1].split("```", 1)[0])
    cli = (REFERENCE / "cli.md").read_text()
    command, = re.findall(r"^dcp (task claim .+--exclusive-paths .+)$", cli, re.M)
    args = build_parser().parse_args(shlex.split(command.replace("<TASK_ID>", "T-1")))
    assert args.exclusive_paths
    for enabled in (False, True):
        policy = dict(example["tasks"])
        if not enabled:
            del policy["exclusive_path_prefixes"]
        folder = tmp_path / str(enabled)
        folder.mkdir()
        app = make_app(folder, {**example, "tasks": policy})
        try:
            app.tasks.add_task(PID, TaskSpec("T-1", "Generate index"))
            guide = app.dispatch("GET", "/v1/projects/demo/guide", query={"compact": "true"}).body
            assert guide["path_capabilities"]["exclusive_requests"] is enabled
            assert "--exclusive-paths" not in guide["markdown"]
            response = post(app, BASE + "/T-1/claim", {
                "owner_thread": "worker", "harness": args.harness, "exclusive_paths": args.exclusive_paths,
            })
            if enabled:
                assert response.status == 200
                assert response.body["task"]["reserved_paths"] == args.exclusive_paths
            else:
                assert response.status == 400
                assert app.tasks.get(PID, "T-1").state == "ready"
        finally:
            app.db.close()
