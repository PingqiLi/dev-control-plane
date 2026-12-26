#!/usr/bin/env bash
# One scheduled tick. Each project has its own lock, backoff, log and checkout.
set -euo pipefail
umask 077

usage() {
    cat <<'HELP'
Usage: compound_auto.sh [--ssh-host HOST] [--profile PROFILE] PROJECT [PROJECT ...]
DCP_REMOTE_SSH_HOST enables SSH mirror sync. DCP_COMPOUND_PROFILE selects a review profile.
DCP_CONFIG_FILE, DCP_STATE_DIR and DCP_COMPOUND_MODE override client, state and mode defaults.
HELP
}
config=${DCP_CONFIG_FILE:-"${HOME}/.config/dcp/client.toml"}
state=${DCP_STATE_DIR:-"${HOME}/.local/state/dcp"}
profile=${DCP_COMPOUND_PROFILE:-}
host=${DCP_REMOTE_SSH_HOST:-}
while (( $# )); do
    case $1 in
        -h|--help) usage; exit 0 ;;
        --profile|--ssh-host)
            (( $# >= 2 )) || { usage >&2; exit 2; }
            if [[ $1 == --profile ]]; then profile=$2; else host=$2; fi
            shift 2 ;;
        *) break ;;
    esac
done
(( $# )) || { usage >&2; exit 2; }
mode=${DCP_COMPOUND_MODE:-auto}
mkdir -p "$state/logs" "$state/compound-repos"

# Serialize PID handover on the directory inode. Two simultaneous stale-lock
# recoveries must never remove a newly acquired lock or an unpublished PID.
project_lock() {
    python3 - "$1" "$lock" "$$" <<'PY'
import fcntl
import os
import sys
from pathlib import Path

action, path, pid = sys.argv[1:]
pid_file = Path(path, "pid")
while True:
    if action == "acquire":
        try:
            os.mkdir(path, 0o700)
        except FileExistsError:
            pass
    try:
        fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        if action == "release":
            break
        continue
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        directory = os.fstat(fd)
        if not os.path.samestat(directory, os.lstat(path)):
            continue
        if directory.st_uid != os.getuid():
            sys.exit("lock belongs to another user")
        owner = pid_file.read_text().strip() if pid_file.exists() else ""
        if action == "release":
            if owner == pid:
                pid_file.unlink()
                os.rmdir(path)
        else:
            if owner.isdecimal() and int(owner) > 0:
                try:
                    os.kill(int(owner), 0)
                except ProcessLookupError:
                    pass
                except PermissionError:
                    sys.exit(75)
                else:
                    sys.exit(75)
            pid_file.write_text(pid + "\n")
        break
    except FileNotFoundError:
        continue  # Another process removed the directory before we locked it.
    finally:
        os.close(fd)
PY
}

log() {
    local line size
    line="$(date '+%Y-%m-%dT%H:%M:%S%z') [$project] ${1:0:512}"
    size=0
    if [[ -f $log_file ]]; then size=$(wc -c < "$log_file"); fi
    if (( size + ${#line} + 1 > 2097152 )); then
        mv -f "$log_file" "$log_file.1" || return 1
    fi
    printf '%s\n' "$line" >> "$log_file"
}

failed() {
    local delay now
    failures=$((failures + 1))
    delay=$((300 << (failures > 3 ? 3 : failures - 1)))
    if (( delay > 1800 )); then delay=1800; fi
    now=$(date +%s)
    printf '{"consecutive_failures":%d,"next_retry_at":%d,"last_error":"%s"}\n' \
        "$failures" "$((now + delay))" "$1" > "$backoff.tmp" && mv -f "$backoff.tmp" "$backoff"
    log "ERROR reason=$1 failures=$failures backoff=${delay}s"
    return 1
}

done_tick() {
    rm -f "$backoff" && log "$1"
}

sync_mirror() (
    local url="ssh://${host}${1}" changes shared_bare="$state/daemon-mirrors/$project.git" pack_count=0
    local threshold=${DCP_COMPOUND_GC_PACK_THRESHOLD:-20}
    export GIT_TERMINAL_PROMPT=0 GIT_SSH_COMMAND="${GIT_SSH_COMMAND:-ssh -oBatchMode=yes -oConnectTimeout=15}"
    if [[ -d $mirror/.git ]]; then
        git -C "$mirror" fetch --quiet --depth=1 --no-tags -- "$url" HEAD &&
            git -C "$mirror" checkout --quiet --detach FETCH_HEAD
    else
        if [[ -d $shared_bare/objects ]]; then
            git clone --quiet --depth=1 --no-tags --reference-if-able "$shared_bare" -- "$url" "$mirror"
        else
            git clone --quiet --depth=1 --no-tags -- "$url" "$mirror"
        fi
    fi || return 1
    if (( threshold > 0 )) && [[ -d $mirror/.git/objects/pack ]]; then
        pack_count=$(find "$mirror/.git/objects/pack" -maxdepth 1 -name '*.pack' 2>/dev/null | wc -l | tr -d ' ')
        if (( pack_count >= threshold )); then
            git -C "$mirror" gc --prune=now --quiet || true
        fi
    fi
    git -C "$mirror" rev-parse --verify --quiet HEAD >/dev/null &&
        changes=$(git -C "$mirror" status --porcelain) && [[ -z $changes ]]
)

tick() {
    local failures=0 retry status settings collected flags due distill remote_path result summary
    if [[ -f $backoff ]]; then
        flags=$(python3 -c '
import json, sys
data = json.load(sys.stdin)
print(int(data["consecutive_failures"]), int(data["next_retry_at"]))
' < "$backoff") || flags="0 0"
        read -r failures retry <<< "$flags"
        if (( retry > $(date +%s) )); then
            log "SKIPPED reason=backoff next_retry_at=$retry"
            return
        fi
    fi
    status=$(dcp --config "$config" status --project "$project" --raw) || { failed status_failed; return 1; }
    settings=$(python3 -c '
import json, sys
cfg = json.load(sys.stdin)["project"]["config"].get("compound") or {}
if cfg.get("enabled") is not True:
    print("disabled")
elif cfg.get("collect") is not True:
    print("collect_disabled")
else:
    print("distill" if cfg.get("distill") is True else "collect")
' <<< "$status") || { failed invalid_status; return 1; }
    if [[ $settings == disabled || $settings == collect_disabled ]]; then
        done_tick "SKIPPED reason=$settings"
        return
    fi
    collected=$(dcp --config "$config" compound collect --project "$project") || { failed collect_failed; return 1; }
    flags=$(python3 -c '
import json, sys
data = json.load(sys.stdin)
due = data["triggers"]["due"]
if not isinstance(due, bool):
    sys.exit("invalid compound due flag")
effective = data.get("effective")
distill = sys.argv[1] == "distill" if effective is None else effective.get("distill") is True
print(str(due).lower(), str(distill).lower())
' "$settings" <<< "$collected") || { failed invalid_collect; return 1; }
    read -r due distill <<< "$flags"
    if [[ $due != true || $distill != true ]]; then
        done_tick "COLLECT_OK due=$due distill=$distill"
        return
    fi

    set -- compound distill --project "$project" --mode "$mode"
    if [[ -n $profile ]]; then set -- "$@" --profile "$profile"; fi
    if [[ -n $host ]]; then
        remote_path=$(python3 -c '
import json, sys
print(json.load(sys.stdin)["project"]["config"].get("verify", {}).get("repo_path") or "")
' <<< "$status") || { failed invalid_status; return 1; }
        if [[ $remote_path == /* ]] && sync_mirror "$remote_path"; then
            set -- "$@" --repo-dir "$mirror"
        else
            log "WARN mirror_unavailable"
        fi
    fi
    result=$(dcp --config "$config" "$@") || { failed distill_failed; return 1; }
    summary=$(python3 -c '
import json, sys
data = json.load(sys.stdin)
if data.get("skipped") is True:
    print("SKIPPED reason=" + json.dumps(data.get("reason")))
else:
    run = data["run"]
    task = json.dumps(run.get("auto_created_task"), separators=(",", ":"))
    print("DISTILL_OK mode={mode} proposals_count={proposals_count} "
          "retire_candidates_count={retire_candidates_count} auto_created_task={task}".format(task=task, **run))
' <<< "$result") || { failed invalid_distill; return 1; }
    done_tick "$summary"
}

rc=0
for project in "$@"; do
    if [[ ! $project =~ ^[a-z0-9]+([._-][a-z0-9]+)*$ || ${#project} -gt 64 ]]; then
        echo "Invalid project ID: $project" >&2
        rc=2
        continue
    fi
    lock="/tmp/dcp-compound-auto-$project.lock"
    log_file="$state/logs/compound-auto-$project.log"
    mirror="$state/compound-repos/$project"
    backoff="$state/compound-auto-$project.backoff.json"
    if project_lock acquire; then
        trap 'project_lock release' EXIT
        trap 'exit 1' HUP INT TERM
        tick || rc=1
        project_lock release
        trap - EXIT HUP INT TERM
    else
        lock_rc=$?
        if (( lock_rc == 75 )); then
            echo "[$project] SKIPPED reason=locked" >&2
        else
            rc=1
        fi
    fi
done
exit "$rc"
