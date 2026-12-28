from __future__ import annotations

import json
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from dji_studio_cli import __version__, cli, updater
from dji_studio_cli.errors import EXIT_OK, EXIT_UNSUPPORTED

ROOT = Path(__file__).resolve().parents[1]


class _Terminal:
    def __init__(self, attached: bool):
        self.attached = attached

    def isatty(self) -> bool:
        return self.attached


def _use_fake_updater(monkeypatch, tmp_path: Path, returncode: int = 0):
    script = tmp_path / "creative_update.py"
    monkeypatch.setattr(updater, "find_update_script", lambda root=None: script)
    monkeypatch.setattr(updater, "python_command", lambda: "C:/Test/python.exe")
    calls: list[tuple[list[str], dict]] = []

    def fake_run(command, **kwargs):
        calls.append((command, kwargs))
        return subprocess.CompletedProcess(command, returncode)

    monkeypatch.setattr(updater.subprocess, "run", fake_run)
    return script.resolve(), calls


def test_version_is_unified_as_1_0_0():
    metadata = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert __version__ == "1.0.0"
    assert metadata["project"]["version"] == __version__
    assert metadata["project"]["scripts"]["dji-studio"] == "dji_studio_cli.cli:main"
    assert metadata["project"]["scripts"]["dji-studio-mcp"] == "dji_studio_cli.mcp_server:main"


def test_version_flag_and_runtime_module_share_version(capsys):
    with pytest.raises(SystemExit) as stopped:
        cli.main(["--version"])
    assert stopped.value.code == 0
    assert capsys.readouterr() == ("dji-studio 1.0.0\n", "")
    assert cli.__version__ == __version__


def test_main_help_documents_updates_and_auto_check_opt_in(capsys):
    with pytest.raises(SystemExit) as stopped:
        cli.main(["--help"])
    assert stopped.value.code == 0
    text = capsys.readouterr().out
    assert "update" in text
    assert "dji-studio update [--check | --rollback | --auto] [--json] [--yes]" in text
    assert "creative_update.py" in text
    assert "UPDATE.md" in text
    assert "CREATIVE_UPDATE_DJI=1" in text
    assert "0/false/no/off" in text
    assert "stderr" in text


def test_update_help_documents_every_mode_and_flag(capsys):
    with pytest.raises(SystemExit) as stopped:
        cli.main(["update", "--help"])
    assert stopped.value.code == 0
    text = capsys.readouterr().out
    for option in ("--check", "--rollback", "--auto", "--json", "--yes"):
        assert option in text
    assert "project 'dji'" in text
    assert "version '1.0.0'" in text
    assert "Default action: upgrade" in text
    assert "CREATIVE_UPDATE_DJI=1" in text
    assert "0/false/no/off" in text
    assert "UPDATE.md" in text


@pytest.mark.parametrize(
    ("argv", "tail"),
    [
        (["update"], []),
        (["update", "--check", "--json", "--yes"], ["--check", "--json", "--yes"]),
        (["update", "--rollback", "--yes"], ["--rollback", "--yes"]),
    ],
)
def test_update_forwards_project_version_flags_and_exit_code(tmp_path, monkeypatch, argv, tail):
    script, calls = _use_fake_updater(monkeypatch, tmp_path, returncode=17)
    assert cli.main(argv) == 17

    expected = ["C:/Test/python.exe", str(script), "dji", "1.0.0", *tail]
    assert calls == [
        (
            expected,
            {"cwd": str(tmp_path.resolve()), "check": False},
        )
    ]


def test_explicit_auto_is_silent_and_never_consumes_stdin(tmp_path, monkeypatch):
    script, calls = _use_fake_updater(monkeypatch, tmp_path, returncode=23)
    assert cli.main(["update", "--auto", "--json", "--yes"]) == 23

    command, options = calls[0]
    assert command == [
        "C:/Test/python.exe",
        str(script),
        "dji",
        "1.0.0",
        "--auto",
        "--json",
        "--yes",
    ]
    assert options == {
        "cwd": str(tmp_path.resolve()),
        "check": False,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
    }


def test_update_modes_are_mutually_exclusive(capsys):
    with pytest.raises(SystemExit) as stopped:
        cli.main(["update", "--check", "--rollback"])
    assert stopped.value.code == 2
    assert "not allowed with argument" in capsys.readouterr().err


def test_missing_shared_updater_is_reported_without_traceback(monkeypatch, capsys):
    monkeypatch.setattr(updater, "find_update_script", lambda root=None: None)
    assert cli.main(["update", "--check"]) == EXIT_UNSUPPORTED
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "update_helper_missing" in captured.err
    assert "creative_update.py" in captured.err
    assert "UPDATE.md" in captured.err


def test_missing_shared_updater_can_report_json(monkeypatch, capsys):
    monkeypatch.setattr(updater, "find_update_script", lambda root=None: None)
    assert cli.main(["update", "--json"]) == EXIT_UNSUPPORTED
    captured = capsys.readouterr()
    assert captured.err == ""
    report = json.loads(captured.out)
    assert report["status"] == "error"
    assert report["error"]["code"] == "update_helper_missing"
    assert "creative_update.py" in report["error"]["message"]


def test_launch_failure_is_reported_without_traceback(tmp_path, monkeypatch, capsys):
    _script, _calls = _use_fake_updater(monkeypatch, tmp_path)

    def fail(_command, **_kwargs):
        raise OSError("cannot start interpreter")

    monkeypatch.setattr(updater.subprocess, "run", fail)
    assert cli.main(["update"]) == EXIT_UNSUPPORTED
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "update_launch_failed" in captured.err
    assert "cannot start interpreter" in captured.err


@pytest.mark.parametrize(
    ("value", "enabled"),
    [
        (None, False),
        ("", False),
        ("   ", False),
        ("0", False),
        ("false", False),
        ("FALSE", False),
        ("False", False),
        ("no", False),
        ("NO", False),
        ("nO", False),
        ("off", False),
        ("OFF", False),
        ("Off", False),
        ("  off  ", False),
        ("1", True),
        ("true", True),
        ("yes", True),
        ("stable", True),
        (" custom-value ", True),
    ],
)
def test_auto_check_is_enabled_only_by_a_truthy_project_environment_value(value, enabled):
    environ = {} if value is None else {updater.AUTO_CHECK_ENV: value}
    assert updater.AUTO_CHECK_ENV == "CREATIVE_UPDATE_DJI"
    assert updater.auto_check_enabled(environ) is enabled


@pytest.mark.parametrize(
    ("stdin_tty", "stderr_tty", "interactive"),
    [
        (False, False, False),
        (False, True, False),
        (True, False, False),
        (True, True, True),
    ],
)
def test_auto_check_requires_an_interactive_terminal(monkeypatch, stdin_tty, stderr_tty, interactive):
    monkeypatch.setattr(sys, "stdin", _Terminal(stdin_tty))
    monkeypatch.setattr(sys, "stderr", _Terminal(stderr_tty))
    assert updater.is_interactive() is interactive


@pytest.mark.parametrize(
    ("command", "environment", "interactive"),
    [
        ("update", {updater.AUTO_CHECK_ENV: "1"}, True),
        ("doctor", {}, True),
        ("doctor", {updater.AUTO_CHECK_ENV: "0"}, True),
        ("doctor", {updater.AUTO_CHECK_ENV: "1"}, False),
    ],
)
def test_auto_check_skips_unconfigured_explicit_and_noninteractive_use(
    tmp_path, monkeypatch, command, environment, interactive
):
    _script, calls = _use_fake_updater(monkeypatch, tmp_path)
    monkeypatch.setattr(updater, "is_interactive", lambda: interactive)
    updater.maybe_auto_check(command, "1.0.0", environ=environment)
    assert calls == []


def test_auto_check_invokes_only_auto_and_relays_stderr_reminders(tmp_path, monkeypatch):
    script, calls = _use_fake_updater(monkeypatch, tmp_path, returncode=19)
    monkeypatch.setattr(updater, "is_interactive", lambda: True)
    updater.maybe_auto_check("doctor", "1.0.0", environ={updater.AUTO_CHECK_ENV: "1"})

    assert calls == [
        (
            ["C:/Test/python.exe", str(script), "dji", "1.0.0", "--auto"],
            {
                "cwd": str(tmp_path.resolve()),
                "check": False,
                "timeout": updater.AUTO_CHECK_TIMEOUT_S,
                "stdin": subprocess.DEVNULL,
                "stdout": subprocess.DEVNULL,
            },
        )
    ]


def test_auto_check_failures_are_silent_and_nonfatal(tmp_path, monkeypatch, capsys):
    _script, _calls = _use_fake_updater(monkeypatch, tmp_path)
    monkeypatch.setattr(updater, "is_interactive", lambda: True)

    def fail(_command, **_kwargs):
        raise OSError("helper disappeared")

    monkeypatch.setattr(updater.subprocess, "run", fail)
    updater.maybe_auto_check("doctor", "1.0.0", environ={updater.AUTO_CHECK_ENV: "1"})
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""


def test_interactive_opt_in_runs_before_command_and_keeps_exit_status(tmp_path, monkeypatch):
    _script, calls = _use_fake_updater(monkeypatch, tmp_path, returncode=19)
    parser = cli.build_parser()
    doctor = parser._subparsers._group_actions[0].choices["doctor"]
    doctor.set_defaults(func=lambda _args: EXIT_OK)
    monkeypatch.setattr(cli, "build_parser", lambda: parser)
    monkeypatch.setattr(updater, "is_interactive", lambda: True)
    monkeypatch.setenv(updater.AUTO_CHECK_ENV, "1")

    assert cli.main(["doctor"]) == EXIT_OK
    assert len(calls) == 1
    assert calls[0][0][-3:] == ["dji", "1.0.0", "--auto"]
    assert calls[0][1]["stdout"] == subprocess.DEVNULL
    assert "stderr" not in calls[0][1]


def test_explicit_update_does_not_also_trigger_an_auto_check(tmp_path, monkeypatch):
    _script, calls = _use_fake_updater(monkeypatch, tmp_path)
    monkeypatch.setattr(updater, "is_interactive", lambda: True)
    monkeypatch.setenv(updater.AUTO_CHECK_ENV, "1")

    assert cli.main(["update", "--check"]) == 0
    assert len(calls) == 1
    assert "--auto" not in calls[0][0]
    assert "--check" in calls[0][0]


def test_real_helper_receives_exact_contract_arguments(tmp_path, capfd):
    stub = tmp_path / "updater_stub.py"
    stub.write_text("import json, sys\nprint(json.dumps(sys.argv[1:]))\n", encoding="utf-8")

    assert updater.run_update(
        "1.0.0", mode="check", json_output=True, yes=True, script=stub
    ) == 0
    captured = capfd.readouterr()
    assert json.loads(captured.out) == ["dji", "1.0.0", "--check", "--json", "--yes"]
    assert captured.err == ""


def test_real_auto_helper_hides_stdout_and_relays_stderr(tmp_path, capfd):
    stub = tmp_path / "updater_stub.py"
    stub.write_text(
        "import sys\n"
        "print('stdout must stay hidden')\n"
        "print('update reminder', file=sys.stderr)\n",
        encoding="utf-8",
    )

    assert updater.run_update("1.0.0", mode="auto", script=stub) == 0
    captured = capfd.readouterr()
    assert captured.out == ""
    assert "update reminder" in captured.err
    assert "stdout must stay hidden" not in captured.err


def test_source_checkout_keeps_update_helper_at_installation_root():
    assert ROOT in updater.installation_roots()
    assert updater.find_update_script(root=ROOT / "missing-root") is None
