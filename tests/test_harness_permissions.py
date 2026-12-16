"""Offline permission checks at the policy, subprocess, dispatch and CLI boundaries."""
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from dcp.cli import main
from dcp.core import ValidationError
from dcp.core.harness_policy import validate_harnesses
from dcp.core.tasks import dispatch
from dcp.harnesses import HarnessRegistry
from dcp.harnesses.headless import AGY_READONLY_SETTINGS
from dcp.harnesses.permissions import (
    AGY_WORKSPACE_DEV_SETTINGS, DEFAULT_MAX_PERMISSION, PERMISSION_LEVELS, resolve_permission,
)


@pytest.fixture
def machine(tmp_path, monkeypatch):
    config = tmp_path / "harnesses.toml"
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("DCP_HARNESSES_FILE", str(config))
    monkeypatch.setenv("DCP_TOKEN", "secret-control")
    monkeypatch.setenv("GITHUB_TOKEN", "secret-github")
    monkeypatch.setenv("GH_TOKEN", "secret-gh")
    monkeypatch.setenv("ALIAS_TOKEN", "secret-control")
    monkeypatch.setenv("VISIBLE", "included")
    binary = tmp_path / "mock agent"
    binary.write_text(f"#!{sys.executable}\n" + """
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
Path("launched").touch()
data = dict(args=args, cwd=os.getcwd(), stdin=sys.stdin.read(),
            env={k: os.environ[k] for k in ("DCP_TOKEN", "GITHUB_TOKEN", "GH_TOKEN", "ALIAS_TOKEN", "VISIBLE")
                 if k in os.environ})
if "--settings" in args:
    data["settings"] = json.loads(Path(args[args.index("--settings") + 1]).read_text())
if "--output-schema" in args:
    data["schema"] = json.loads(Path(args[args.index("--output-schema") + 1]).read_text())
if "-o" in args:
    Path(args[args.index("-o") + 1]).write_text(json.dumps(data))
    print(json.dumps({"type": "thread.started", "thread_id": "example-thread"}))
else:
    print(json.dumps(data))
sys.exit(7 if "fail" in args else 0)
""")
    binary.chmod(0o700)
    return SimpleNamespace(config=config, binary=str(binary), workdir=tmp_path)


def test_lattice_and_legacy_request():
    assert PERMISSION_LEVELS == {"readonly": 0, "workspace_dev": 1, "workspace_full": 2}
    assert DEFAULT_MAX_PERMISSION == "workspace_dev"
    assert resolve_permission("workspace_write") == resolve_permission("workspace_dev")
    assert resolve_permission("workspace_write").requested_permission == "workspace_dev"


@pytest.mark.parametrize("requested", PERMISSION_LEVELS)
@pytest.mark.parametrize("ceiling", PERMISSION_LEVELS)
def test_resolution_never_raises_privileges(requested, ceiling):
    exceeds = PERMISSION_LEVELS[requested] > PERMISSION_LEVELS[ceiling]
    if exceeds:
        with pytest.raises(ValidationError, match=f"tool.*{requested}.*{ceiling}"):
            resolve_permission(requested, ceiling=ceiling, harness="tool")
    else:
        assert resolve_permission(requested, ceiling=ceiling).effective_permission == requested
    grant = resolve_permission(requested, ceiling=ceiling, clamp=True)
    assert grant.requested_permission == requested and grant.ceiling == ceiling
    assert grant.clamped is exceeds
    assert grant.effective_permission == (ceiling if exceeds else requested)


@pytest.mark.parametrize("requested,ceiling", [("auto", "workspace_dev"), ("readonly", "unknown"), ("", "readonly")])
def test_unknown_permission_fails_even_when_clamping(requested, ceiling):
    with pytest.raises(ValidationError):
        resolve_permission(requested, ceiling=ceiling, clamp=True)


@pytest.mark.parametrize("name", ["antigravity", "claude-code", "codex"])
@pytest.mark.parametrize("tier", PERMISSION_LEVELS)
def test_native_commands(machine, name, tier):
    config = f'[harnesses.{name}]\nbinary = "{machine.binary}"\n'
    machine.config.write_text(config)
    if tier == "workspace_full":
        runner = HarnessRegistry().resolve(name).headless_run
        with pytest.raises(ValidationError, match=f"{name}.*workspace_full.*workspace_dev"):
            runner.run(permission=tier, prompt="test", workdir=machine.workdir)
        assert not (machine.workdir / "launched").exists()
        machine.config.write_text(config + 'max_permission = "workspace_full"\n')
    runner = HarnessRegistry().resolve(name).headless_run
    result = runner.run(mode=tier, prompt="test", model="chosen", workdir=machine.workdir, timeout_sec=23)
    assert result["ok"], result
    assert result["requested_permission"] == result["effective_permission"] == tier
    data = json.loads(result["payload"])
    args = data["args"]
    assert data["env"] == {}
    model = ["--model", "chosen"]
    cwd = ["-C", str(machine.workdir)]
    full = tier == "workspace_full"
    if name == "antigravity":
        if full:
            prefix = ["--mode", "auto", "--dangerously-skip-permissions", "--disable-slash-commands"]
            assert "settings" not in data
        else:
            path = Path(args[args.index("--settings") + 1])
            assert not path.exists()
            if tier == "readonly":
                assert data["settings"] == AGY_READONLY_SETTINGS
                assert args[:-1] == ["--sandbox", "--disable-slash-commands", "--settings", str(path), *model,
                                    "--output-format", "json", "--print-timeout", "23s", "--print"]
                assert args[-1].startswith("test")
                return
            assert path.name == "agy_workspace_dev_settings.json"
            assert data["settings"] == AGY_WORKSPACE_DEV_SETTINGS
            prefix = ["--mode", "auto", "--sandbox", "--disable-slash-commands", "--settings", str(path)]
        assert args == [*prefix, "--output-format", "json", *model, "--print-timeout", "23s", "--print", "test"]
    elif name == "claude-code":
        if tier == "readonly":
            assert args == ["--print", "--tools", "Read,Grep,Glob", "--output-format", "json", *model]
            assert data["stdin"] == "test"
        else:
            mode = ["bypassPermissions"] if full else ["acceptEdits", "--allowedTools", "Read,Edit,Write,Grep,Glob,Bash"]
            assert args == ["--print", "--output-format", "json", "--permission-mode", *mode, *model, "test"]
    elif tier == "readonly":
        assert args[:-2] == ["exec", "--sandbox", "read-only", "--ephemeral", "--skip-git-repo-check",
                             *cwd, *model, "-o"]
        assert args[-1] == "test"
    else:
        sandbox = "danger-full-access" if full else "workspace-write"
        assert args == ["exec", "--json", "--sandbox", sandbox, "--skip-git-repo-check", *cwd, *model, "test"]


def test_agy_dev_settings():
    policy = AGY_WORKSPACE_DEV_SETTINGS["permissions"]
    allow = set(policy["allow"])
    assert {"read_file(.)", "edit_file(.)", "write_file(.)"} <= allow
    assert not {"read_file(*)", "edit_file(*)", "write_file(*)"}.intersection(allow)
    for cmd in "pytest python python3 uv npm pnpm yarn node go cargo make rg ls cat head tail wc".split():
        assert {f"command({cmd})", f"command({cmd} *)"} <= allow
    for cmd in "status diff log show rev-parse ls-files grep branch".split():
        assert f"command(git {cmd}*)" in allow
    assert {"command(rm -rf /*)", "command(git push *)", "command(git reset --hard*)", "command(sudo *)",
            "invoke_subagent", "define_subagent", "swarm", "schedule", "run_workflow", "browser_subagent",
            "open_browser_url", "generate_image"} <= set(policy["deny"])
    assert not allow.intersection(policy["deny"]) and "command(*)" not in allow


@pytest.mark.parametrize("spec", [
    {"max_permission": "workspace_write"}, {"max_permission": "auto"}, {"max_permission": 2},
    {"dev_cmd": ["dev"], "write_cmd": ["write"]}, {"dev_cmd": []}, {"full_cmd": " "},
    {"dev_cmd": ["{model}", "{prompt}"]}, {"full_cmd": "{workdir}/worker --full"},
    {"dev_cmd": ["tool", "{model.attr}"]}, {"full_cmd": ["tool", "{prompt!r}"]},
    {"wire_format": "openai", "dev_cmd": ["tool"]}, {"http_llm": {}, "full_cmd": ["tool"]},
])
def test_invalid_local_settings(spec):
    with pytest.raises(ValidationError):
        validate_harnesses({"tool": spec}, machine_local=True)


@pytest.mark.parametrize("field,value", [("max_permission", "workspace_full"), ("dev_cmd", ["tool"]),
                                          ("full_cmd", ["tool"])])
def test_machine_only_fields(field, value):
    validate_harnesses({"tool": {field: value}}, machine_local=True)
    with pytest.raises(ValidationError):
        validate_harnesses({"tool": {field: value}})
    if field.endswith("_cmd"):
        with pytest.raises(ValidationError):
            validate_harnesses({"http_llm": {field: value}}, machine_local=True)


@pytest.mark.parametrize("field", ["dev_cmd", "write_cmd"])
def test_declarative_commands_and_failure_metadata(machine, field):
    machine.config.write_text(f"""[harnesses.local]
max_permission = "workspace_full"
{field} = ["{machine.binary}", "dev", "{{prompt}}"]
full_cmd = ["{machine.binary}", "full", "{{prompt}}"]
[harnesses.gemini-cli]
dev_cmd = ["{machine.binary}", "dev"]
max_permission = "workspace_full"
""")
    registry = HarnessRegistry()
    runner = registry.resolve("local").headless_run
    for tier, expected in [("workspace_write", "dev"), ("workspace_dev", "dev"), ("workspace_full", "full")]:
        result = runner.run(permission=tier, prompt="two words", workdir=machine.workdir)
        assert json.loads(result["payload"])["args"] == [expected, "two words"]
        assert result["effective_permission"] == f"workspace_{expected}"
    result = runner.run(permission="workspace_full", prompt="fail", workdir=machine.workdir)
    assert not result["ok"] and result["returncode"] == 7
    assert result["requested_permission"] == result["effective_permission"] == "workspace_full"
    custom = registry.resolve("gemini").headless_run
    assert custom.reviewer is None and "GEMINI_API_KEY" not in custom.writer.env_allowlist
    result = custom.run(permission="workspace_full", prompt="test", workdir=machine.workdir)
    assert not result["ok"] and result["effective_permission"] == "workspace_full"


def test_dispatch_reports_clamped_worker_and_requeues_on_denial(machine, monkeypatch):
    machine.config.write_text(f'[harnesses.local]\ndev_cmd = ["{machine.binary}", "dev"]\n')
    host = HarnessRegistry().resolve("local")
    board = Mock()
    board.claim_task.return_value.claim_token = "test-claim"
    monkeypatch.setattr(dispatch, "read_author_packet", lambda *a, **kw: {"claim_token": "test-claim"})
    options = dict(request=None, workdir=machine.workdir, timeout_sec=10, max_concurrent=1,
                   permission="workspace_full")
    candidates = [SimpleNamespace(task_id="T-1")]
    with pytest.raises(ValidationError, match="workspace_full"):
        dispatch.dispatch_workers(board, "demo", host, candidates, **options)
    board.requeue_task.assert_called_once_with("demo", "T-1", reset_failures=False, expected_claim_token="test-claim")
    assert not (machine.workdir / "launched").exists()
    address, = dispatch.dispatch_workers(board, "demo", host, candidates, clamp_permission=True, **options)
    assert address["effective_permission"] == "workspace_dev" and (machine.workdir / "launched").exists()


def test_harness_run_cli(machine, capsys):
    machine.config.write_text(f"""[harnesses.local]
aliases = ["agent"]
readonly_cmd = ["{machine.binary}", "read"]
dev_cmd = ["{machine.binary}", "dev", "{{model}}", "{{timeout_sec}}", "{{prompt}}"]
full_cmd = ["{machine.binary}", "full"]
env_allowlist = ["VISIBLE", "DCP_TOKEN", "GH_TOKEN", "GITHUB_TOKEN", "ALIAS_TOKEN"]
""")
    args = ["harness", "run", "--harness", "agent", "--workdir", str(machine.workdir)]
    full = [*args, "--permission", "workspace_full"]
    assert main([*full, "--prompt", "test"]) == 1
    assert "workspace_full" in json.loads(capsys.readouterr().err)["message"]
    assert not (machine.workdir / "launched").exists()
    prompt = machine.workdir / "prompt"
    prompt.write_text("two words $(touch injected)\n")
    schema = machine.workdir / "schema"
    schema.write_text('{"required":["args","env"]}')
    assert main([*full, "--clamp-permission", "--prompt-file", str(prompt), "--model", "chosen",
                 "--timeout", "11", "--json-schema", str(schema)]) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["requested_permission"] == "workspace_full" and receipt["clamped"]
    assert receipt["effective_permission"] == "workspace_dev" and receipt["harness"] == "local"
    data = receipt["payload"]
    assert data["args"] == ["dev", "chosen", "11", prompt.read_text()]
    assert data["env"] == {"VISIBLE": "included"} and Path(data["cwd"]).samefile(machine.workdir)
    assert not (machine.workdir / "injected").exists()
    assert main([*args, "--prompt", "read this"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["effective_permission"] == "readonly"
    assert json.loads(result["payload"])["stdin"] == "read this"


def test_readonly_ceiling_and_structured_codex_output(machine, capsys):
    machine.config.write_text(f'[harnesses.codex]\nbinary = "{machine.binary}"\nmax_permission = "readonly"\n')
    schema = machine.workdir / "schema"
    schema.write_text('{"required":["args"]}')
    args = ["harness", "run", "--harness", "codex", "--workdir", str(machine.workdir), "--prompt", "test",
            "--permission", "workspace_dev", "--json-schema", str(schema)]
    assert main([*args, "--clamp-permission"]) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["effective_permission"] == "readonly" and "read-only" in receipt["payload"]["args"]
    machine.config.write_text(f'[harnesses.codex]\nbinary = "{machine.binary}"\n')
    assert main(args) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["session_id"] == "example-thread" and receipt["payload"]["schema"] == {"required": ["args"]}


@pytest.mark.parametrize("name,tier", [("codex", "readonly"), ("codex", "workspace_dev"),
                                       ("claude-code", "workspace_dev")])
def test_native_positional_prompt_cannot_become_an_option(machine, name, tier):
    machine.config.write_text(f'[harnesses.{name}]\nbinary = "{machine.binary}"\n')
    prompt = "--dangerously-skip-permissions"
    result = HarnessRegistry().resolve(name).headless_run.run(
        permission=tier, workdir=machine.workdir, prompt=prompt)
    assert json.loads(result["payload"])["args"][-2:] == ["--", prompt]


def test_cli_rejects_invalid_inputs_before_launch(machine, capsys):
    machine.config.write_text(f'[harnesses.local]\nreadonly_cmd = ["{machine.binary}"]\n')
    args = ["harness", "run", "--harness", "local", "--workdir", str(machine.workdir)]
    bad_schema = machine.workdir / "bad-schema"
    bad_schema.write_text("[]")
    for options in (["--prompt", "  "], ["--prompt", "test", "--timeout", "0"],
                    ["--prompt", "test", "--json-schema", str(bad_schema)]):
        assert main([*args, *options]) == 1
        assert json.loads(capsys.readouterr().err)["code"] == "validation_error"
    for options in ([], ["--prompt", "test", "--prompt-file", str(bad_schema)]):
        with pytest.raises(SystemExit) as exc:
            main([*args, *options])
        assert exc.value.code == 2
        assert json.loads(capsys.readouterr().err)["code"] == "usage_error"
    assert not (machine.workdir / "launched").exists()


def test_cli_reports_grant_on_subprocess_failure(machine, capsys):
    machine.config.write_text(f'[harnesses.local]\ndev_cmd = ["{machine.binary}", "{{prompt}}"]\n')
    assert main(["harness", "run", "--harness", "local", "--workdir", str(machine.workdir),
                 "--prompt", "fail", "--permission", "workspace_full", "--clamp-permission"]) == 1
    captured = capsys.readouterr()
    assert not captured.out
    error = json.loads(captured.err)
    assert error["code"] == "harness_run_failed" and error["returncode"] == 7
    assert error["requested_permission"] == "workspace_full" and error["effective_permission"] == "workspace_dev"
