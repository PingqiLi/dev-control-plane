"""CLI coverage for live status, explicit refresh and configuration."""
import json

import pytest

from dcp.cli import main
from test_patrol import _make_app


def test_status_and_immediate_run(tmp_path, capsys):
    app, _ = _make_app(tmp_path)
    args = ["--db", str(app.db.path), "patrol"]
    assert main(args + ["status", "--project", "demo"]) == 0
    assert json.loads(capsys.readouterr().out)["findings"] == []
    assert app.db.kv_get("demo", "patrol", "health") is None
    assert main(args + ["run", "--project", "demo"]) == 0
    assert app.db.kv_get("demo", "patrol", "health")[1] == json.loads(capsys.readouterr().out)
    with pytest.raises(SystemExit):
        main(args + ["analyze", "--project", "demo"])

    db_args = ["--db", str(app.db.path)]
    assert main(db_args + ["schedule", "upsert", "--project", "demo", "--id", "patrol",
                           "--kind", "patrol", "--interval-seconds", "1800"]) == 0
    schedule = json.loads(capsys.readouterr().out)["schedule"]
    assert schedule["kind"] == "patrol" and schedule["payload"] == {}
    assert main(db_args + ["project", "update", "--project", "demo", "--patrol-json", "{}"]) == 0
    capsys.readouterr()
    assert main(args + ["status", "--project", "demo"]) == 0
    assert json.loads(capsys.readouterr().out)["enabled"] is False
