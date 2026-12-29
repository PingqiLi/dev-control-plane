"""Repository bindings and the worker for a single explicitly awaited local delivery."""
import fcntl
import hashlib
import os
from pathlib import Path
import shlex
import subprocess
import sys
import time

from ..core import ValidationError
from ..core.tasks.author_packet import read_author_packet
from ..core.service_presence import has_standalone_worker, live_service
from ..harnesses import HarnessRegistry
from ..pipeline.merge import is_bare_git_repo
from ..server import WorkerPool
from .client import _find_git_toplevel, _project_id_from_anchor, _read_project_from_local_config
from .errors import BOUNDARY_ERRORS, emit_error
from .hints import author_hints, task_command
from .path_observation import refresh
from .quickstart import child_env
from .worktree_hooks import SetupFailed
from .workspace_guard import (bind_task_claim, create_worktree, _git_text, read_local_claim_state,
                              read_local_dcp_file, resolve_primary_repo_root)


def registry_path(args):
    if getattr(args, "mirrors_file", None):
        return args.mirrors_file
    if getattr(args, "db", None) and not os.environ.get("DCP_CONFIG") and not os.environ.get("DCP_MIRRORS_FILE"):
        return args.db.expanduser().resolve().parent / "local_mirrors.json"
    return None


def claim_worktree(args, pid, resp, client, emit):
    task = resp["task"]
    tree = {}
    try:
        tree = create_worktree(args.task_id, project_id=pid, root_dir=args.worktree_dir,
                               fetch=not args.no_fetch, hydrate=not args.no_hydrate, hooks=not args.no_hooks,
                               registry_path=registry_path(args))
        path = Path(tree["worktree_path"])
        if not bind_task_claim(pid, task, cwd=path, explicit=True):
            raise ValidationError(f"could not bind claim to {path}")
        context = read_author_packet(client.request, pid, args.task_id, binding=task)
        if context.get("claim_token") != task["claim_token"]:
            raise ValidationError("claim changed while fetching the author context")
        if context.get("interface_contracts") and not bind_task_claim(pid, context, cwd=path, explicit=True):
            raise ValidationError("could not bind interface snapshot to this claim")
        author_hints(args, pid, context)
        refresh(client, pid, args.task_id, task["claim_token"], resp.pop("path_observation", None),
                cwd=path, initialize=True)
    except (*BOUNDARY_ERRORS, RuntimeError, subprocess.SubprocessError) as exc:
        if isinstance(exc, SetupFailed):
            tree = exc.receipt
        # Worktree setup can fail before there is a safe place to bind. Do not
        # suggest a blind, unfenced requeue or attach a lease to the primary repo.
        inspect = task_command(args, pid, args.task_id, "show")
        bind = task_command(args, pid, args.task_id, "context", "--bind")
        return emit_error("worktree_setup_failed", f"Claim lease is still active: {exc}", next_action=inspect,
                          details={**tree, "project_id": pid, "task_id": args.task_id, "claim_active": True,
                                   "claim_token": task["claim_token"], "recovery": {
                                       "bind_in_verified_checkout": bind,
                                       "guidance": "Verify the owner and original claim. Bind in a separate checkout "
                                                   "before continuing or releasing that claim."}})
    # The enriched context is the only author-facing copy of the task plan.
    receipt = {k: task[k] for k in ("project_id", "task_id", "claim_token", "state", "owner_thread") if k in task}
    claim = task.get("context") or {}
    receipt["context"] = {k: claim[k] for k in ("claimed_at", "owner_gen", "last_owner_harness", "author_model",
                                                "spec_rev", "claim_spec_rev") if k in claim}
    return emit({**resp, "task": receipt, **tree, "claim_bound": True, "context": context,
                 "cd_command": shlex.join(["cd", str(path)])})


def bind_land(args, pid):
    if args.catalog_governance_reason:
        return False
    binding = read_local_claim_state()
    if binding and binding["project_id"] == pid and args.task_id in (None, binding["task_id"]):
        args.task_id = binding["task_id"]
        args.claim_token = args.claim_token or binding["claim_token"]
        return True
    return False


def stage_local(root, pid, task_id, sha):
    primary, _ = resolve_primary_repo_root(root)
    anchor = read_local_dcp_file(primary)
    if _project_id_from_anchor(anchor) != pid or anchor.get("land_remote") != "dcp-local":
        return False
    # Pin the filesystem destination. A user-defined pushurl must never redirect local staging.
    url = _git_text(root, "remote", "get-url", "--push", "--all", "dcp-local").stdout.rstrip("\n")
    bare = Path(url)
    if not bare.is_absolute() or not is_bare_git_repo(bare):
        raise ValidationError("dcp-local must point to the managed local bare repository")
    source = _git_text(bare, "config", "--local", "--get", "dcp.source")
    if source.stdout.strip() != str(primary):
        raise ValidationError("dcp-local does not belong to this checkout; inspect the remote before staging")
    ref = "refs/staging/" + (task_id or sha)
    if _git_text(root, "check-ref-format", ref).returncode:
        raise ValidationError(f"invalid staging ref {ref}")
    result = _git_text(root, "push", "--quiet", "--", str(bare), f"+{sha}:{ref}", timeout=60)
    if result.returncode:
        raise ValidationError(f"could not stage {sha} at {ref}: {result.stderr.strip()}")
    return True


def start_local_worker(db, pid, oid):
    if live_service(db).get("workers") or has_standalone_worker(db):
        return
    subprocess.Popen([sys.executable, "-m", __name__, str(db), pid, oid], env=child_env(),
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True)


def run_local_delivery(app, pid, oid):
    """Drive one local operation, including deferrals, without claiming unrelated work."""
    # Concurrent --wait invocations can refer to the same queued receipt. One
    # zero-length sidecar holds independent, process-scoped byte-range locks.
    # A crash releases its lock. The operation lease remains authoritative.
    key = hashlib.sha256(f"{pid}\0{oid}".encode()).digest()
    slot = int.from_bytes(key[:7], "big")
    with Path(str(app.db.path.resolve()) + ".local-delivery").open("a+b") as handle:
        try:
            fcntl.lockf(handle, fcntl.LOCK_EX | fcntl.LOCK_NB, 1, slot, os.SEEK_SET)
        except (BlockingIOError, PermissionError):
            return  # POSIX lock contention may report EAGAIN or EACCES.
        pool = WorkerPool(app, concurrency=1)
        try:
            while (operation := app.ops.get(pid, oid)).state == "queued":
                delay = operation.available_at - time.time()
                if delay > 0:
                    # Poll only the receipt. A holder release can move the
                    # availability time forward before the fallback timer.
                    time.sleep(min(2.0, delay))
                    continue
                if not pool.run_once(worker_id=f"local-{os.getpid()}", run_maintenance=False,
                                     project_id=pid, operation_id=oid):
                    time.sleep(0.5)
                # run_once means an attempt ran. A path wait returns to queued.
        finally:
            app.workspaces.drain_warm_pool()


if __name__ == "__main__":
    from argparse import Namespace
    from .main import _build_local_app

    db, pid, oid = sys.argv[1:]
    run_local_delivery(_build_local_app(Namespace(command="worker", db=Path(db))), pid, oid)


def contract_advisory(client, project, task_id):
    """Return structured hints for the receipt without changing the submitted request."""
    from .contract_snapshot import compare_interfaces
    from .candidate_checks import interface_warnings

    binding = read_local_claim_state() or {}
    if not binding.get("interface_snapshot") or (binding["project_id"], binding["task_id"]) != (project, task_id):
        return None
    try:
        packet = read_author_packet(client.request, project, task_id, full=True)
        drift = compare_interfaces(binding, packet)
        warnings = interface_warnings(packet)
    except BOUNDARY_ERRORS:
        drift, warnings = {"status": "unknown"}, []
    if warnings or (drift and drift["status"] != "unchanged"):
        return {"drift": drift, "conflicts": warnings, "action": "Recheck the shared interface and recovery tests."}
    return None


def _author_binding(pid, tid, cwd):
    """Read the local claim before contacting Core. A branch name is not a claim."""
    if any(os.getenv(k) for k in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR")):
        return None
    binding = read_local_claim_state(cwd)
    if not binding or (binding["project_id"], binding["task_id"]) != (pid, tid):
        return None
    root = _find_git_toplevel((cwd or Path.cwd()).expanduser().resolve())
    try:
        if not root or _read_project_from_local_config(root, root) not in (None, pid):
            return None
        _, session, _ = HarnessRegistry().detect_identity(os.environ, harness=binding.get("owner_harness"))
    except (ValueError, ValidationError):
        return None
    return binding if not session or session == binding.get("owner_thread") else None


def add_claim_options(parser):
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--claim-token", help="explicit claim credential for trusted automation")
    source.add_argument("--bound", action="store_true", help="require the matching local worktree claim")


def task_token(args, pid):
    token = getattr(args, "claim_token", None)
    if not token:
        binding = _author_binding(pid, args.task_id, None)
        token = binding["claim_token"] if binding else None
    if not token:
        raise ValidationError("--claim-token is required (no matching local claim file found)")
    return token


def author_context(args, pid, client):
    """Separate capability negotiation from the compact author prompt."""
    envelope = {}

    def request(method, url):
        response = client.request(method, url)
        envelope["offer"] = response.get("path_observation")
        envelope["read"] = response.get("author_read")
        return response

    binding = None if args.full else _author_binding(pid, args.task_id, args.worktree)
    task = read_author_packet(request, pid, args.task_id, full=args.full, binding=binding)
    author_hints(args, pid, task)
    explicit = bool(args.bind or args.worktree)
    read = envelope["read"]
    # Older servers omit the handshake. Never let their response turn a
    # different or absent local claim into a presentation request.
    matched = bool(binding and all(binding.get(k) == task.get(k) for k in
                                   ("project_id", "task_id", "claim_token", "owner_thread", "claimed_at"))
                   and (read is None or read.get("matched") is True))
    bound = None
    if explicit and (prior := read_local_claim_state(args.worktree)):
        if (prior["project_id"], prior["task_id"]) != (pid, args.task_id):
            raise ValidationError("the requested worktree is already bound to a different task")
    if matched or explicit:
        snapshot = {**task, **{k: read[k] for k in ("owner_gen", "owner_harness") if read and k in read}}
        bound = bind_task_claim(pid, snapshot, cwd=args.worktree, explicit=explicit)
    if explicit and task.get("claim_token") and not bound:
        raise ValidationError("could not bind the active claim to the requested worktree")
    if bound and matched and not task.get("spec_changed"):
        advisory = refresh(client, pid, args.task_id, task["claim_token"], envelope.get("offer"),
                           cwd=args.worktree, present=True)
        if advisory:
            task["path_advisory"] = advisory
    return {"context": task}
