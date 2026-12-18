from __future__ import annotations

import json

from click.testing import CliRunner

from westlake_survival.cli.main import cli


def test_ams_help_lists_course_commands():
    result = CliRunner().invoke(cli, ["ams", "--help"])
    assert result.exit_code == 0
    assert "turns" in result.output
    assert "select" in result.output
    assert "drop" in result.output


def test_ams_select_dry_run_is_deterministic(tmp_path, monkeypatch):
    monkeypatch.setenv("WESTLAKE_HOME", str(tmp_path))
    result = CliRunner().invoke(cli, ["ams", "select", "42", "--turn", "7", "--dry-run", "--json"])
    assert result.exit_code == 0
    card = json.loads(result.output)
    assert card["name"] == "ams.select"
    assert card["payload"]["lesson"] == "42"
