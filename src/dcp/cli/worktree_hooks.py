"""Machine-local worktree commands and host-wide, persistent port reservations."""

from contextlib import contextmanager
from dataclasses import dataclass
import fcntl
import json
import math
import os
from pathlib import Path
import shutil
import signal
import stat
import subprocess
import tempfile
import tomllib

from .workspace_guard import atomic_write_json, guard_state_dir


@dataclass(frozen=True)
class Settings:
    setup: list[str] | None = None
    teardown: list[str] | None = None
    timeout_seconds: float = 60
    port_base: int = 10000
    port_stride: int = 100
    port_slots: int = 100


def _local_project(project_id: str) -> dict:
    override = os.environ.get("DCP_WORKTREES_FILE")
    path = Path(override or "~/.config/dcp/worktrees.toml").expanduser()
    if not path.is_absolute():
        raise ValueError("DCP_WORKTREES_FILE must be an absolute machine-local path")
    try:
        path = path.resolve(strict=True)
    except FileNotFoundError:
        return {}
    if any((parent / ".git").exists() for parent in path.parents):
        raise ValueError("worktrees.toml must be outside Git checkouts")
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise ValueError("worktrees.toml must be an operator-owned file without group or other write access")
    with path.open("rb") as stream:
        projects = tomllib.load(stream).get("projects", {})
    if not isinstance(projects, dict) or not isinstance(projects.get(project_id, {}), dict):
        raise ValueError(f"expected a [projects.{project_id}] table in worktrees.toml")
    return projects.get(project_id, {})


def configure(project_id: str, enabled: bool = True) -> Settings:
    """Never merge commands from the repository anchor or mirror registry."""
    local = _local_project(project_id)
    commands = {}
    for stage in ("setup", "teardown"):
        if not enabled or stage not in local:
            continue
        argv = local[stage]
        if (not isinstance(argv, list) or not argv
                or not all(isinstance(arg, str) and arg.strip() and "\0" not in arg for arg in argv)):
            raise ValueError(f"{stage} must be a non-empty argv array of non-empty strings")
        if "/" in argv[0] and not Path(argv[0]).is_absolute():
            raise ValueError(f"{stage} executable must be absolute or a command on PATH")
        commands[stage] = argv
    timeout = local.get("timeout_seconds", Settings.timeout_seconds)
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("timeout_seconds must be a positive finite number")
    base = local.get("port_base", Settings.port_base)
    stride = local.get("port_stride", Settings.port_stride)
    if any(type(value) is not int or not 1 <= value <= 65535 for value in (base, stride)):
        raise ValueError("port_base and port_stride must be integers in 1..65535")
    capacity = (65536 - base) // stride
    count = local.get("port_slots", min(Settings.port_slots, capacity))
    if type(count) is not int or not 1 <= count <= capacity:
        raise ValueError("port_slots must be positive and all port ranges must fit in 1..65535")
    return Settings(**commands, timeout_seconds=timeout, port_base=base, port_stride=stride, port_slots=count)


def _read_slots(path: Path) -> dict:
    try:
        records = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(records, dict):
        raise ValueError(f"invalid worktree slot state in {path}")
    return records


@contextmanager
def _locked_slots():
    directory = guard_state_dir()
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "worktree-ports.json"
    # Lock a stable inode across atomic replacements of the JSON file.
    with path.with_suffix(".lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        previous = _read_slots(path)
        records = {}
        for key, record in previous.items():
            try:
                Path(key).stat()
            except (FileNotFoundError, NotADirectoryError):
                continue
            records[key] = record
        yield records
        if records != previous:
            atomic_write_json(path, records)


def snapshot(*, prune: bool) -> dict:
    path = guard_state_dir() / "worktree-ports.json"
    if not prune or not (path.exists() or path.with_suffix(".lock").exists()):
        return _read_slots(path)
    with _locked_slots() as records:
        return records


@contextmanager
def reserve(path: Path, task_id: str, settings: Settings):
    """Publish the lowest free slot only if Git successfully creates the directory."""
    with _locked_slots() as records:
        key = str(path.resolve())
        if key not in records:
            used = {entry["slot"] for entry in records.values()}
            for slot in range(settings.port_slots):
                base = settings.port_base + slot * settings.port_stride
                # Different projects may use different port ranges on the same host.
                if slot not in used and all(
                    base + settings.port_stride <= row["base"] or base >= row["base"] + row["stride"]
                    for row in records.values()
                ):
                    records[key] = {"slot": slot, "base": base, "stride": settings.port_stride, "task_id": task_id}
                    break
            else:
                raise RuntimeError("no free DCP worktree port slots")
        yield records[key]


@contextmanager
def checkout_lock(path: Path):
    """Serialize lifecycle operations on one checkout without holding the port lock during hooks."""
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def _metadata(path: Path, branch: str, record: dict | None) -> dict:
    if record is None:
        return {"port_slot": None, "env": {}, "hooks": {}}
    env = {
        "DCP_WORKTREE_PATH": str(path),
        "DCP_WORKTREE_NAME": path.name,
        "DCP_BRANCH": branch.removeprefix("refs/heads/"),
        "DCP_TASK_ID": record["task_id"],
        "DCP_PORT_SLOT": str(record["slot"]),
        "DCP_PORT_BASE": str(record["base"]),
    }
    return {"port_slot": record["slot"], "env": env, "hooks": {}}


def _run(stage: str, settings: Settings, receipt: dict, enabled: bool, mirror: Path) -> str:
    result = receipt["hooks"][stage] = {"stage": stage, "status": "skipped"}
    argv = getattr(settings, stage)
    if not enabled or not argv:
        result["reason"] = "disabled" if not enabled else "not_configured"
        return ""
    env = {**os.environ, **receipt["env"]}
    # Relative PATH components would look up the program in the new checkout.
    env["PATH"] = os.pathsep.join(p for p in os.get_exec_path() if os.path.isabs(p)) or os.defpath
    try:
        program = shutil.which(argv[0], path=env["PATH"])
        if not program:
            raise FileNotFoundError(f"executable not found: {argv[0]}")
        executable = Path(program).resolve(strict=True)
        if executable.is_relative_to(env["DCP_WORKTREE_PATH"]) or executable.is_relative_to(mirror):
            raise PermissionError("hook executable cannot come from the mirror or linked checkout")
        with tempfile.TemporaryFile() as stderr:
            with subprocess.Popen(argv, executable=program, cwd=env["DCP_WORKTREE_PATH"], env=env,
                                  start_new_session=True,
                                  stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=stderr) as child:
                try:
                    code = child.wait(timeout=settings.timeout_seconds)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(child.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    code = child.wait()
                    result["timed_out"] = True
            result["exit_code"] = code
            if code == 0 and not result.get("timed_out"):
                result["status"] = "succeeded"
                return ""
            stderr.seek(max(0, stderr.tell() - 4096))
            result["stderr"] = stderr.read(4096).decode(errors="replace").strip()
            reason = f"timed out after {settings.timeout_seconds}s" if result.get("timed_out") else f"exit {code}"
    except OSError as exc:
        reason = "could not start or run command"
        result.update(exit_code=None, stderr=str(exc)[:4096])
    result["status"] = "failed"
    return f"{stage} hook failed ({reason}): {result['stderr']}".rstrip()


class SetupFailed(RuntimeError):
    def __init__(self, message: str, receipt: dict):
        super().__init__(message)
        self.receipt = receipt


def setup(receipt: dict, record: dict, settings: Settings, enabled: bool) -> dict:
    receipt.update(_metadata(Path(receipt["worktree_path"]), receipt["branch"], record))
    error = _run("setup", settings, receipt, enabled, Path(receipt["mirror_repo_path"]))
    if error:
        raise SetupFailed(error, receipt)
    return receipt


def collect(mirror: Path, path: Path, project_id: str, branch: str, record: dict | None, *,
            remove: bool, enabled: bool, force: bool, git, configured_root: Path | None = None,
            verify_before_remove=None) -> dict:
    """Only a successful Git removal releases the reservation, even with --force."""
    receipt = _metadata(path, branch, record)
    receipt["removed"] = False
    if not remove:
        receipt["hooks"]["teardown"] = {"stage": "teardown", "status": "skipped", "reason": "no_removal"}
        return receipt
    try:
        with checkout_lock(path):
            return _remove(
                mirror, path, project_id, branch, receipt, enabled, force, git, configured_root,
                verify_before_remove=verify_before_remove,
            )
    except (BlockingIOError, FileNotFoundError) as exc:
        reason = "lifecycle operation in progress" if isinstance(exc, BlockingIOError) else "worktree disappeared"
        receipt["hooks"]["teardown"] = {"stage": "teardown", "status": "skipped", "reason": reason}
        return {**receipt, "remove_error": reason}


def _remove(
    mirror, path, project_id, branch, receipt, enabled, force, git, configured_root=None, *,
    verify_before_remove=None,
):
    from .worktree_gc import (
        cleanup_empty_worktree_parent,
        purge_staged_dirs,
        restore_staged_dirs,
        stage_ignored_heavy_dirs,
    )

    if verify_before_remove is not None:
        if abort_reason := verify_before_remove():
            receipt["hooks"]["teardown"] = {"stage": "teardown", "status": "skipped", "reason": abort_reason}
            return {**receipt, "remove_error": abort_reason}
    try:
        settings = configure(project_id) if enabled else Settings()
        if settings.teardown and receipt["port_slot"] is None:
            # Older and manually created worktrees have no persisted allocation.
            with reserve(path, "", settings) as record:
                receipt.update(_metadata(path, branch, record))
        error = _run("teardown", settings, receipt, enabled, mirror)
    except (ValueError, OSError, RuntimeError) as exc:
        error = f"teardown hook failed: {exc}"
        receipt["hooks"]["teardown"] = {"stage": "teardown", "status": "failed", "error": str(exc)}
    if error:
        if not force:
            return {**receipt, "remove_error": error}
        receipt["hooks"]["teardown"]["forced"] = True
    if verify_before_remove is not None:
        if abort_reason := verify_before_remove():
            return {**receipt, "remove_error": abort_reason}
    staged = stage_ignored_heavy_dirs(path, git)
    result = git(mirror, "worktree", "remove", str(path), timeout=60)
    if result.returncode:
        restore_staged_dirs(staged)
        return {**receipt, "remove_error": (result.stderr or result.stdout).strip()}
    if staged:
        purge_staged_dirs(staged)
    cleanup_empty_worktree_parent(path, mirror_root=mirror, configured_root=configured_root)
    if receipt["port_slot"] is not None:
        snapshot(prune=True)
    return {**receipt, "removed": True}
