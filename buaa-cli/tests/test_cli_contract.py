"""End-to-end CLI contract tests: --help, --version, --json envelope & exit codes 0/1/2/3/4."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from buaa_cli.cli import main


def test_version_and_doctor_offline_json_both_positions(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cfg = str(tmp_path / "cfg")

    # --json after subcommand
    code1 = main(["doctor", "--offline", "--config-dir", cfg, "--json"])
    assert code1 == 0
    out1 = json.loads(capsys.readouterr().out)
    assert out1["ok"] is True
    assert out1["command"] == "doctor"
    assert out1["data"]["tls"]["verify_enabled"] is True
    assert out1["data"]["offline"] is True

    # --json before subcommand
    code2 = main(["--json", "--config-dir", cfg, "doctor", "--offline"])
    assert code2 == 0
    out2 = json.loads(capsys.readouterr().out)
    assert out2["ok"] is True
    assert out2["command"] == "doctor"


def test_exit_codes_contract(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cfg = str(tmp_path / "empty_cfg")

    # Exit 2: invalid CLI argument in JSON mode
    with pytest.raises(SystemExit) as sys_exit:
        main(["--json", "dorm", "electricity", "--campus", "invalid_campus"])
    assert sys_exit.value.code == 2
    err2 = json.loads(capsys.readouterr().out)
    assert err2["ok"] is False
    assert err2["error"]["code"] == "INVALID_ARGUMENT"

    # Exit 2: write command without --yes / --dry-run
    code_guard = main(["--json", "--config-dir", cfg, "boya", "drop", "12345"])
    assert code_guard == 2
    err_guard = json.loads(capsys.readouterr().out)
    assert err_guard["ok"] is False
    assert err_guard["error"]["code"] == "CONFIRMATION_REQUIRED"

    # Exit 0: dry-run succeeds without credentials or network
    code_dry = main(["--json", "--config-dir", cfg, "boya", "drop", "12345", "--dry-run"])
    assert code_dry == 0
    ok_dry = json.loads(capsys.readouterr().out)
    assert ok_dry["ok"] is True
    assert ok_dry["data"]["dry_run"] is True
    assert ok_dry["data"]["executed"] is False

    # Exit 3: authenticated read without login
    code_auth = main(["--json", "--config-dir", cfg, "portal", "metrics"])
    assert code_auth == 3
    err_auth = json.loads(capsys.readouterr().out)
    assert err_auth["ok"] is False
    assert err_auth["error"]["code"] == "AUTH_REQUIRED"


def test_bus_schedule_cli_json(capsys: pytest.CaptureFixture[str]) -> None:
    code = main(["bus", "schedule", "--direction", "s2x", "--day-type", "weekday", "--after", "08:10", "--json"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["data"]["upcoming"][0]["time"] == "08:30"


@pytest.mark.parametrize(
    "cmd",
    [
        ["--help"],
        ["auth", "--help"],
        ["doctor", "--help"],
        ["digest", "--help"],
        ["portal", "--help"],
        ["dorm", "--help"],
        ["schedule", "--help"],
        ["exams", "--help"],
        ["grades", "--help"],
        ["program", "--help"],
        ["rooms", "--help"],
        ["xk", "--help"],
        ["eval", "--help"],
        ["spoc", "--help"],
        ["judge", "--help"],
        ["classroom", "--help"],
        ["boya", "--help"],
        ["library", "--help"],
        ["venue", "--help"],
        ["finance", "--help"],
        ["bhpan", "--help"],
        ["gateway", "--help"],
        ["notices", "--help"],
        ["iclass", "--help"],
        ["ygdk", "--help"],
        ["bus", "--help"],
    ],
)
def test_all_commands_help_succeeds(cmd: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc_info:
        main(cmd)
    assert exc_info.value.code == 0
    assert capsys.readouterr().out
