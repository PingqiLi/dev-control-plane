"""Advisory cross-task interface projection. No new locks, registry or task state."""
import re
import shlex

from ..schema import sha256_json, loads_strict_json
from .models import acceptance_contract_sha256

_DECLARATION = re.compile(r"(provides|consumes):([\w.-]+)@([\w.-]+)")
_LIMIT = 256
_PEERS = 16


def declarations(labels):
    declared = set()
    invalid = False
    for label in labels:
        if not isinstance(label, str) or not label.startswith(("provides:", "consumes:")):
            continue
        match = _DECLARATION.fullmatch(label)
        if match:
            declared.add(match.groups())
        else:
            invalid = True
    return sorted(declared), invalid


def _peers(conn, task):
    # Only read the fields that may enter a contract. Never hydrate peer bodies,
    # credentials or worklogs. The history window is ordered by completion, not edits.
    columns = """t.task_id, t.state, t.acceptance_json,
        json_extract(t.context_json, '$.labels') AS labels,
        json_extract(t.context_json, '$.exploratory_acceptance') AS exploratory,
        json_extract(t.context_json, '$.completion_summary.commit_sha') AS commit_sha"""
    active = conn.execute(f"""SELECT {columns} FROM tasks t
        WHERE t.project_id=? AND t.task_id<>? AND t.state IN
            ('claimed','verifying','awaiting_acceptance','escalated','ready','pending','blocked')
        ORDER BY t.state, t.priority, t.created_at, t.task_id LIMIT ?""",
        (task.project_id, task.task_id, _LIMIT + 1)).fetchall()
    recent = conn.execute(f"""SELECT {columns} FROM
        (SELECT entity_id, action, seq FROM audit_log WHERE project_id=? ORDER BY seq DESC LIMIT ?) a
        JOIN tasks t ON t.project_id=? AND t.task_id=a.entity_id
        WHERE a.action='task.complete' AND t.state='done' AND t.task_id<>? ORDER BY a.seq DESC""",
        (task.project_id, _LIMIT, task.project_id, task.task_id)).fetchall()
    return active[:_LIMIT] + recent, len(active) > _LIMIT


def interface_view(conn, task):
    own, incomplete = declarations(task.context.get("labels") or ())
    if not own and not incomplete:
        return None
    peers = []
    found = set()
    completed = set()
    rows, overflow = _peers(conn, task)
    for row in rows:
        labels = loads_strict_json(row["labels"] or "[]")
        others, _ = declarations(labels)
        for role, name, version in own:
            for peer_role, peer_name, peer_version in others:
                if name != peer_name or (role == peer_role == "consumes"):
                    continue
                if row["state"] == "done":
                    if role != "consumes" or name in completed:
                        continue
                    completed.add(name)
                if peer_role == "provides":
                    found.add(name)
                risk = ("multiple_providers" if role == peer_role else
                        "version_mismatch" if version != peer_version else "compatible")
                criteria = loads_strict_json(row["acceptance_json"])
                digest = acceptance_contract_sha256(criteria, loads_strict_json(row["exploratory"] or "[]"))
                refs = sorted({p for text in criteria for p in re.findall(r"`([^`\n]{1,160})`", text)})[:4]
                peer = dict(task_id=row["task_id"], interface=name, role=peer_role, version=peer_version,
                            risk=risk, contract_sha256=digest, references=refs,
                            commit_sha=row["commit_sha"] if row["state"] == "done" else None)
                if row["state"] != "done":
                    peer["contact"] = shlex.join(["dcp", "msg", "send", "--project", task.project_id,
                        "--from-task", task.task_id, "--to-task", row["task_id"], "--kind", "request",
                        "--body", f"Please confirm {name}@{version} and its contract test."])
                peers.append(peer)
                if len(peers) > _PEERS:
                    overflow = True
                    break
            if overflow and len(peers) > _PEERS:
                break
        if len(peers) > _PEERS:
            break
    peers = sorted(peers[:_PEERS], key=lambda p: (p["interface"], p["role"], p["task_id"], p["version"]))
    missing = sorted({key for role, key, _ in own if role == "consumes"} - found)
    return {"declarations": ["%s:%s@%s" % item for item in own], "peers": peers,
            "status": "unknown" if incomplete or overflow or missing else "observed",
            "missing_providers": missing, "truncated": overflow,
            "fingerprint": sha256_json([own, peers, incomplete, overflow, missing])}
