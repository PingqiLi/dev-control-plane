"""Offline coverage for the CLI catalog, discovery, and delivery preflight."""
import json
from pathlib import Path
import subprocess
import tomllib
from types import SimpleNamespace

import pytest

from dcp.cli import doctor, main
from dcp.core import ValidationError
from dcp.core.harness_policy import BUILTINS, validate_harnesses
from dcp.executors.reviewer_profiles import resolve_reviewer_profiles
from dcp.harnesses import HarnessRegistry, builtins
from dcp.harnesses.commands import CommandInvocation
from dcp.harnesses.presets import PRESETS
from dcp.server import CoreHttpClient


SECRET = "SENSITIVE_TEST_VALUE"


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", str(tmp_path / "tools"))
    monkeypatch.setenv("DCP_CONFIG", str(tmp_path / "nonexistent"))
    monkeypatch.setenv("DCP_TOKEN", SECRET)
    monkeypatch.setattr(builtins, "_CODEX_DESKTOP", tmp_path / "desktop/codex")
    for key in ("DCP_CODEX_BIN", "DCP_HARNESSES_FILE", "XDG_DATA_HOME", "CODEX_HOME",
                "CLAUDE_CONFIG_DIR", "CUSTOM_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    for preset in PRESETS.values():
        for key in preset.auth.env:
            monkeypatch.delenv(key, raising=False)


def executable(path, status=0):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"""#!/bin/sh
echo "$*" >> "$HOME/calls"
[ -z "$DCP_TOKEN$GEMINI_API_KEY" ] || exit 99
case "$*" in
    --version) echo "v1.23.4 {SECRET}" ;;
    "login status"|"auth status"|status)
        echo "{SECRET}"
        echo "token={SECRET}" >&2
        exit {status} ;;
    *) exit 98 ;;
esac
""")
    path.chmod(0o700)
    return path


def configure(home, text):
    path = home / ".config/dcp/harnesses.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def detect(capsys, *args):
    assert main(["harness", "detect", *args]) == 0
    capture = capsys.readouterr()
    assert not capture.err and SECRET not in capture.out
    return capture.out


def test_preset_catalog_and_registry_defaults():
    registry = HarnessRegistry()
    assert PRESETS.keys() == {"gemini-cli", "opencode", "copilot", "cursor-agent", "aider",
                              "codex", "claude-code", "antigravity"}
    validate_harnesses({p.name: p.declaration() for p in PRESETS.values()}, machine_local=True)
    for name, preset in PRESETS.items():
        host = registry.resolve(name)
        assert host.family == preset.family and host.family in {"gemini", "claude", "gpt", "other"}
        assert host.identity.session_env == preset.session_env
        assert preset.auth.env or preset.auth.files or preset.auth.status_args
        assert host.headless_run.reviewer and host.headless_run.writer
        assert all(registry.resolve(alias) is host for alias in preset.aliases)
        if name not in BUILTINS:
            assert isinstance(host.headless_run.reviewer, CommandInvocation)
            assert isinstance(host.headless_run.writer, CommandInvocation)
    assert registry.list_names() == registry.list_harnesses() == sorted(BUILTINS)
    assert registry.resolve(" GEMINI ") is registry.resolve("gemini-cli")
    assert not HarnessRegistry(load_builtins=False).has("gemini")
    with pytest.raises(ValidationError):
        HarnessRegistry({"harnesses": {"gemini-cli": {"readonly_cmd": ["untrusted"]}}})


@pytest.mark.parametrize("name", ["gemini-cli", "opencode", "copilot", "cursor-agent", "aider"])
def test_presets_prepare_literal_argv(name, tmp_path):
    host = HarnessRegistry().resolve(name)
    profile = SimpleNamespace(model="selected", effort="", binary="", timeout_sec=10)
    prompt = "two words $(never-run)"
    for cmd in (host.headless_run.reviewer, host.headless_run.writer):
        invocation = cmd.prepare_invocation(profile, prompt=prompt, schema={}, workdir=tmp_path,
                                            schema_path=tmp_path / "schema", output_file=tmp_path / "out")
        assert invocation.argv.count(prompt) == 1 and "selected" in invocation.argv
        assert "DCP_TOKEN" not in invocation.env


def test_local_overlay_and_custom_alias_win(tmp_path, monkeypatch):
    executable(tmp_path / "tools/gemini")
    binary = executable(tmp_path / "my agent")
    config = configure(tmp_path, f"""[harnesses.gemini-cli]
binary = "{binary}"
family = "my-family"
model = "custom"
session_env = "MY_SESSION"
env_allowlist = []
[harnesses.local]
aliases = ["gemini"]
readonly_cmd = ["custom"]
""")
    monkeypatch.setenv("GEMINI_API_KEY", SECRET)
    registry = HarnessRegistry()
    host = registry.resolve("gemini-cli")
    assert host.headless_run.binary == str(binary) and host.headless_run.model == "custom"
    assert host.family == "my-family" and host.identity.session_env == "MY_SESSION"
    assert registry.resolve("gemini").name == "local"
    assert host.diagnose()["auth"]["status"] == "missing"
    assert "gemini-cli" in registry.list_names()
    config.write_text('[harnesses.gemini-cli]\nreadonly_cmd = ["custom", "{prompt}"]\n')
    host = HarnessRegistry().resolve("gemini")
    assert host.headless_run.reviewer.template == ["custom", "{prompt}"]
    assert "GEMINI_API_KEY" not in host.headless_run.reviewer.env_allowlist
    assert host.headless_run.writer is None
    config.write_text('[harnesses.gemini-cli.http_llm]\nwire_format = "gemini"\n')
    host = HarnessRegistry().resolve("gemini")
    assert host.diagnose()["kind"] == "http" and host.headless_run.writer is None


def test_discovery_empty_and_single_family(tmp_path, capsys):
    assert "No supported" in detect(capsys)
    assert not json.loads(detect(capsys, "--json"))["harnesses"]
    assert tomllib.loads(detect(capsys, "--print-toml")) == {}
    executable(tmp_path / ".local/bin/gemini")
    executable(tmp_path / "tools/agy")
    result = tomllib.loads(detect(capsys, "--print-toml"))
    assert set(result["harnesses"]) == {"antigravity", "gemini-cli"}
    assert "reviewers" not in result
    assert not (tmp_path / ".config").exists()


def test_discovery_and_complementary_toml_roundtrip(tmp_path, monkeypatch, capsys):
    first = executable(tmp_path / "tools/gemini")
    executable(tmp_path / ".local/bin/gemini")
    codex = executable(tmp_path / ".local/bin/codex")
    monkeypatch.setenv("GEMINI_API_KEY", SECRET)
    output = detect(capsys)
    assert "gemini-cli (gemini)" in output and "codex (gpt)" in output
    assert str(codex) in output and "1.23.4" in output and "auth=healthy" in output
    data = json.loads(detect(capsys, "--json"))
    by_name = {item["name"]: item for item in data["harnesses"]}
    assert by_name["gemini-cli"]["binary"] == str(first)
    assert by_name["codex"]["version"] == "1.23.4"
    assert data["recommendations"] == {"gemini": ["codex_review"], "gpt": ["gemini-cli_review"]}
    text = detect(capsys, "--print-toml")
    settings = tomllib.loads(text)
    validate_harnesses(settings["harnesses"], machine_local=True)
    assert settings["harnesses"]["codex"]["binary"] == str(codex)
    assert "# Complementary" in text
    configure(tmp_path, text)
    registry = HarnessRegistry()
    profiles = resolve_reviewer_profiles({}, registry=registry)
    for family, names in data["recommendations"].items():
        for name in names:
            assert profiles[name].resolved_family() != family
            assert profiles[name].binary == by_name[profiles[name].cli]["binary"]
    assert registry.resolve("gemini").headless_run.writer
    assert tomllib.loads(detect(capsys, "--print-toml")) == {}
    assert set((tmp_path / "calls").read_text().splitlines()) == {"--version", "login status"}


def test_credential_presence_never_reads_payload(tmp_path, monkeypatch):
    host = HarnessRegistry().resolve("gemini")
    auth = host.diagnose()["auth"]
    assert auth["status"] == "missing" and "GEMINI_API_KEY" in auth["fix_hint"]
    monkeypatch.setenv("GEMINI_API_KEY", SECRET)
    assert host.diagnose()["auth"]["status"] == "healthy"
    assert SECRET not in json.dumps(host.diagnose())
    monkeypatch.delenv("GEMINI_API_KEY")
    credential = tmp_path / ".gemini/oauth_creds.json"
    credential.parent.mkdir()
    credential.write_text(SECRET)
    monkeypatch.setattr(Path, "open", lambda *_a, **_kw: pytest.fail("opened credential"))
    assert host.diagnose()["auth"]["status"] == "healthy"
    assert SECRET not in json.dumps(host.diagnose())


@pytest.mark.parametrize("code,status", [(0, "healthy"), (1, "unauthenticated"), (2, "unknown")])
def test_status_probe_exit_and_redaction(code, status, tmp_path, capsys):
    exe = executable(tmp_path / "tools/codex", status=code)
    report = HarnessRegistry().resolve("codex").diagnose()
    assert report["binary"] == str(exe)
    assert report["auth"]["status"] == status and SECRET not in json.dumps(report)
    assert set(report["auth"]) == {"status", "detail", "fix_hint"}
    if code:
        assert "codex login" in report["auth"]["fix_hint"]
    assert status in detect(capsys, "--json")
    assert (tmp_path / "calls").read_text().splitlines() == ["login status", "login status", "--version"]


def test_probe_timeout_is_bounded_and_sanitized(tmp_path, monkeypatch, capsys):
    exe = executable(tmp_path / "tools/codex")
    def timeout(argv, **kwargs):
        assert argv in ([str(exe), "login", "status"], [str(exe), "--version"])
        assert kwargs["timeout"] <= 3 and kwargs["stdin"] == subprocess.DEVNULL
        assert "DCP_TOKEN" not in kwargs["env"]
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"], output=SECRET)
    monkeypatch.setattr(subprocess, "run", timeout)
    report, = json.loads(detect(capsys, "--json"))["harnesses"]
    assert report["version"] is None and report["auth"]["status"] == "unknown"
    assert "timed out" in report["auth"]["detail"]


@pytest.mark.parametrize("healthy", [True, False])
def test_doctor_cli_configured_reviewers_and_harnesses(healthy, tmp_path, monkeypatch, capsys):
    binary = executable(tmp_path / "tools/codex", status=0 if healthy else 1)
    if healthy:
        executable(tmp_path / "tools/gemini")
        monkeypatch.setenv("GEMINI_API_KEY", SECRET)
    configure(tmp_path, """[harnesses.codex]
family = "gpt"
[harnesses.gemini-cli]
family = "gemini"
[reviewers.local]
cli = "codex"
model = "example"
""")
    config = {"review": {"post_land": {"enabled": True, "default_reviewers": ["local"],
                                       "reviewers": {"second": {"cli": "gemini", "model": "demo"}}}}}
    def request(self, method, path, payload=None):
        assert method == "GET"
        if path == "/health":
            return {"status": "ok", "service": {"workers": 1}}
        assert path == "/v1/projects/demo"
        return {"project": {"config": config, "state": "active", "provider": "github",
                            "default_branch": "main"}}
    monkeypatch.setattr(CoreHttpClient, "request", request)
    monkeypatch.setattr(doctor, "_find_git_toplevel", lambda _: tmp_path)
    monkeypatch.setattr(doctor, "resolve_primary_repo_root", lambda _: (tmp_path, None))
    monkeypatch.setattr(doctor, "_read_project_from_local_config", lambda *_: "demo")
    monkeypatch.setattr(doctor, "resolve_canonical_remote", lambda *_a, **_kw: "origin")
    monkeypatch.setattr(doctor, "_git_text", lambda *_: SimpleNamespace(returncode=0, stdout="ok", stderr=""))
    monkeypatch.setattr(doctor, "_task_watch_health", lambda **_: {"bound": False})
    assert main(["--core-url", "http://127.0.0.1:1234", "doctor"]) == (0 if healthy else 1)
    captured = capsys.readouterr()
    assert SECRET not in captured.err + captured.out
    report = json.loads(captured.out if healthy else captured.err)
    checks = {c["name"]: c for c in report["checks"]}
    assert checks["reviewer:local"]["detail"] == str(binary)
    assert checks["harness:gemini-cli"]["ok"] == healthy
    assert checks["reviewer:second:auth"]["detail"]["status"] == ("healthy" if healthy else "missing")
    assert checks["reviewer:local:auth"]["ok"] == healthy
    if not healthy:
        assert "codex login" in checks["harness:codex:auth"]["detail"]["fix_hint"]
    assert (tmp_path / "calls").read_text().splitlines() == ["login status"]


def test_status_negative_even_when_exit_zero(tmp_path, capsys):
    exe = executable(tmp_path / "tools/claude")
    exe.write_text(f"""#!/bin/sh
case "$*" in
    --version) echo "{SECRET}" ;;
    "auth status") echo '{{"loggedIn":false,"token":"{SECRET}"}}' ;;
    *) exit 99 ;;
esac
""")
    report, = json.loads(detect(capsys, "--json"))["harnesses"]
    assert report["version"] is None
    assert report["auth"]["status"] == "unauthenticated"
    assert "claude auth login" in report["auth"]["fix_hint"]


def test_custom_command_never_receives_probe_arguments(tmp_path, capsys):
    exe = executable(tmp_path / "tools/wrapper")
    configure(tmp_path, f'[harnesses.codex]\nreadonly_cmd = ["wrapper", "{SECRET}"]\n')
    report = HarnessRegistry().resolve("codex").diagnose()
    assert report["binary"] == str(exe) and report["auth"]["status"] == "unknown"
    assert SECRET not in json.dumps(report)
    assert not json.loads(detect(capsys, "--json"))["harnesses"]
    assert not (tmp_path / "calls").exists()


def test_full_catalog_roundtrip_and_preferred_reviewer(tmp_path, monkeypatch, capsys):
    for preset in PRESETS.values():
        executable(tmp_path / "tools" / preset.binaries[0], status=1)
    monkeypatch.setenv("ANTHROPIC_API_KEY", SECRET)
    monkeypatch.setenv("GEMINI_API_KEY", SECRET)
    text = detect(capsys, "--print-toml")
    raw = tomllib.loads(text)
    assert raw["harnesses"].keys() == PRESETS.keys()
    assert raw["harnesses"]["gemini-cli"]["readonly_cmd"] == list(PRESETS["gemini-cli"].readonly_cmd)
    assert "readonly_cmd" not in raw["harnesses"]["codex"]
    validate_harnesses(raw["harnesses"], machine_local=True)
    configure(tmp_path, text)
    registry = HarnessRegistry()
    assert registry.resolve("gemini").diagnose()["auth"]["status"] == "healthy"
    assert all(name in resolve_reviewer_profiles({}, registry=registry) for name in raw["reviewers"])
    result = json.loads(detect(capsys, "--json"))
    assert result["recommendations"]["gpt"] == ["claude-code_review", "gemini-cli_review"]
    for agent in result["harnesses"]:
        assert agent["review_family"] == raw["reviewers"][agent["name"] + "_review"]["family"]
    assert set((tmp_path / "calls").read_text().splitlines()) == {"--version", "login status", "status"}


def test_http_auth_checks_only_configured_variable(tmp_path, monkeypatch):
    configure(tmp_path, '[harnesses.remote.http_llm]\napi_key_env = "CUSTOM_API_KEY"\n')
    host = HarnessRegistry().resolve("remote")
    assert host.diagnose()["auth"]["status"] == "missing"
    monkeypatch.setenv("CUSTOM_API_KEY", SECRET)
    assert host.diagnose()["auth"]["status"] == "healthy"
    assert SECRET not in json.dumps(host.diagnose())
