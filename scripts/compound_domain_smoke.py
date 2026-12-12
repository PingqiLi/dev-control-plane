"""Read-only consistency check for the installed CLI, authenticated Core and optional UI."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import urlopen

from dcp.cli.client import _load_client_from_config


def verify(cli, api, *, expected_domain=None, required=(), excluded=(), overview=None):
    if cli.get("error") or cli.get("invalid_cards"):
        raise ValueError("card index is invalid")
    if cli != api:
        raise ValueError("CLI and API snapshots differ")
    drift = api["card_drift"]
    if drift.get("error") or drift["broken_anchor_count"]:
        raise ValueError("code anchors require attention")
    ownership = api.get("path_domains", {})
    if expected_domain and expected_domain not in ownership.get("domains", ()):
        raise ValueError("unexpected development domain")
    matched = api["match"]
    main = matched["matched_card_ids"]
    extra = [p["id"] for p in matched["more_cards"]]
    combined = set(main + extra)
    if len(combined) != len(main) + len(extra):
        raise ValueError("duplicate injection")
    if set(required) - combined or set(excluded) & combined:
        raise ValueError("unexpected matching result")
    if overview is not None:
        pid = api["project_id"]
        project, = (p for p in overview["projects"] if p["project_id"] == pid)
        if overview["active_pid"] != pid or len(project["cards"]) != len(api["cards"]):
            raise ValueError("UI project index differs")
        if ownership and 'id="compound-project-cards-domains"' not in overview["html"]:
            raise ValueError("UI domain filter is missing")
        if {c["card_id"]: c.get("domain") for c in project["cards"]} != {
            c["card_id"]: c.get("domain") for c in api["cards"]
        }:
            raise ValueError("UI ownership differs")
    return {"project": api["project_id"], "cards": len(api["cards"]), "domains": ownership.get("domains", []),
            "map_digest": ownership.get("sha256"), "tree": api["tree_oid"], "main": main, "extra": extra,
            "ui_checked": overview is not None}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", required=True)
    parser.add_argument("--path", required=True)
    parser.add_argument("--config", type=Path, default=Path.home()/".config/dcp/client.toml")
    parser.add_argument("--domain")
    parser.add_argument("--require", action="append", default=[])
    parser.add_argument("--exclude", action="append", default=[])
    parser.add_argument("--ui-origin", help="HTTPS origin authenticated by the deployment proxy")
    args = parser.parse_args()
    client = _load_client_from_config(args.config)
    pid = args.project
    cli = json.loads(subprocess.check_output(["dcp", "--config", str(args.config), "compound", "cards",
                                                "--project", pid, "--paths", args.path], timeout=60))
    api = client.request("GET", "/v1/projects/" + quote(pid, safe="") + "/compound/cards?"
                         + urlencode({"paths": args.path}))
    ui = None
    if args.ui_origin:
        origin = urlsplit(args.ui_origin)
        if origin.scheme != "https" or origin.username or not origin.hostname or origin.path not in ("", "/") or (
            origin.query or origin.fragment
        ):
            raise ValueError("expected an HTTPS UI origin")
        # The operator's API credential stays on the configured Core connection.
        url = args.ui_origin.rstrip("/") + "/ui/api/compound/overview?" + urlencode({"active_pid": pid})
        with urlopen(url, timeout=45) as response:
            ui = json.load(response)
    print(json.dumps(verify(cli, api, expected_domain=args.domain, required=args.require,
                            excluded=args.exclude, overview=ui), sort_keys=True))


if __name__ == "__main__":
    main()
