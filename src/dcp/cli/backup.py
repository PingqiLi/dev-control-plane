"""Local backup/restore commands."""
import sqlite3
import subprocess
from pathlib import Path

from ..core.backup import backup, restore
from ..core.db import StateDB
from ..core.errors import ValidationError


def register(sub):
    parser = sub.add_parser("backup", help="create a consistent local SQLite and CAS snapshot")
    parser.add_argument("destination", type=Path)
    parser = sub.add_parser("restore", help="restore a verified snapshot to an offline state directory")
    parser.add_argument("backup_dir", type=Path)
    parser.add_argument("destination", type=Path)
    parser.add_argument("--force", action="store_true", help="replace the existing offline state.sqlite3 and its content store")


def run(args, db_path):
    if args.core_url or args.config:
        raise ValidationError(f"{args.command} operates on local storage; specify the local state directory")
    try:
        if args.command == "restore":
            manifest = restore(args.backup_dir, args.destination, force=args.force)
        else:
            if not db_path.is_file():
                raise ValidationError(f"state database does not exist: {db_path}")
            db = StateDB(db_path)
            try:
                manifest = backup(db, args.destination)
            finally:
                db.close()
        return {"destination": str(args.destination), "objects": len(manifest["objects"]),
                "schema_version": manifest["schema_version"]}
    except (OSError, sqlite3.Error, ValueError, KeyError, subprocess.SubprocessError) as exc:
        raise ValidationError(f"{args.command} failed: {exc}") from exc
