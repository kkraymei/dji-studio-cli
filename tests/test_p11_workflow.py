"""P11: forbidding the GUI mode, workflow specs, read-only plan and hash-approved apply."""
from __future__ import annotations

import contextlib
import json
import threading
from pathlib import Path

import pytest

from dji_studio_cli import cli, headless, mcp_server, studio, workflow
from dji_studio_cli.errors import EXIT_INPUT, EXIT_OK, EXIT_TIMEOUT, EXIT_UNSUPPORTED
from dji_studio_cli.models import DraftInfo
from dji_studio_cli.host import desktop, same_name_key



# --- GUI mode can be forbidden -------------------------------------------------

def test_forbidden_gui_mode_refuses_before_touching_studio(monkeypatch, capsys):
    monkeypatch.setenv(cli.FORBID_GUI_ENV, "1")
    monkeypatch.delenv(headless.CHILD_ENV, raising=False)
    monkeypatch.setattr(cli, "_build_backend", lambda: pytest.fail("GUI backend built"))
    for argv in (["export", "5", "-o", "x.mp4", "--json"], ["create-draft", "a.mp4", "--json"],
                 ["batch", "m.json", "--output-dir", "o", "--json"]):
        assert cli.main(argv) == EXIT_UNSUPPORTED
        first = json.loads(capsys.readouterr().out.splitlines()[0])
        assert first["error"]["code"] == "gui_forbidden"


def test_forbidden_gui_mode_still_allows_headless_and_read_only(monkeypatch):
    monkeypatch.setenv(cli.FORBID_GUI_ENV, "1")
    monkeypatch.delenv(headless.CHILD_ENV, raising=False)
    relayed = []
    monkeypatch.setattr(headless, "run_headless", lambda argv: relayed.append(argv) or 0)
    assert cli.main(["export", "5", "-o", "x.mp4", "--headless", "--json"]) == 0
    assert relayed
    # The hidden-desktop child runs its inner exports in message mode without --headless.
    monkeypatch.setenv(headless.CHILD_ENV, "1")
    monkeypatch.setattr(cli, "cmd_export", lambda args: 0)
    monkeypatch.setattr(cli.headless, "save_failure_screenshot", lambda *a: None)
    monkeypatch.setattr(cli, "_close_test_studio", lambda *a: True)
    parser = cli.build_parser()
    monkeypatch.setattr(cli, "build_parser", lambda: parser)
    for action in parser._subparsers._group_actions[0].choices.values():
        if action.get_default("func") is cli.cmd_export:
            action.set_defaults(func=lambda args: 0)
    assert cli.main(["export", "5", "-o", "x.mp4", "--json"]) == 0


def test_mcp_server_forbids_gui_for_its_cli_unless_allowed(monkeypatch):
    seen = {}
    monkeypatch.setattr(mcp_server.subprocess, "run", lambda command, **kw: seen.update(kw["env"]) or None)
    monkeypatch.delenv(mcp_server.ALLOW_GUI_ENV, raising=False)
    mcp_server.CliRunner().run(["doctor", "--json"])
    assert seen[mcp_server.FORBID_GUI_ENV] == "1"
    seen.clear()
    monkeypatch.setenv(mcp_server.ALLOW_GUI_ENV, "1")
    monkeypatch.delenv(mcp_server.FORBID_GUI_ENV, raising=False)
    mcp_server.CliRunner().run(["doctor", "--json"])
    assert mcp_server.FORBID_GUI_ENV not in seen


def test_mcp_plan_and_apply_mapping():
    assert mcp_server.build_cli_args("plan", {"spec": "--x"}) == ["plan", "--json", "--", "--x"]
    args = mcp_server.build_cli_args("apply", {"spec": "s.json", "approve": "abcdef123456"})
    assert args == ["apply", "--approve=abcdef123456", "--json", "--headless", "--", "s.json"]
    assert "--headless" not in mcp_server.build_cli_args("apply", {"spec": "s", "approve": "a" * 12, "headless": False})
    schema = mcp_server.TOOL_BY_NAME["apply"].input_schema
    assert mcp_server.validate_schema({"spec": "s", "approve": "short"}, schema)
    assert mcp_server.TOOL_BY_NAME["plan"].annotations["readOnlyHint"] is True


# --- Workflow spec, plan and apply ----------------------------------------------

@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setattr(studio, "find_install", lambda: {"supported": True, "version": "test-only"})
    media_dir = tmp_path / "素材"
    media_dir.mkdir()
    for name in ("a.OSV", "b.mp4"):
        (media_dir / name).write_bytes(name.encode())
    monkeypatch.setattr(workflow, "_file_duration", lambda path: 10.0)
    spec = tmp_path / "片子.json"

    def write(clips=None, defaults=None, **extra):
        payload = {"spec_version": 1, "output_dir": "成片",
                   "defaults": defaults or {"dji": {"preset": "panorama"}},
                   "clips": clips or [{"id": "a", "source": "素材/a.OSV"},
                                      {"id": "b", "source": "素材/b.mp4", "dji": {"preset": "draft-video-4k60-high-sdr", "range": "0:3"}}],
                   **extra}
        spec.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return spec

    write()
    return write


@pytest.fixture
def exports(monkeypatch):
    calls = []
    outcomes = []

    def fake(item):
        calls.append(dict(item))
        status, code = outcomes.pop(0) if outcomes else ("success", EXIT_OK)
        if status == "success":
            Path(item["output"]).write_bytes(b"rendered " + item["id"].encode())
        return {"job_id": "job-" + item["id"], "status": status, "input": item["export_input"],
                "output": item["output"], "verification": {"sha256": "f" * 64} if status == "success" else None,
                "error": None if status == "success" else {"code": status, "message": status}}, code

    from dji_studio_cli import studio
    monkeypatch.setattr(studio, "find_install", lambda: {"supported": True, "version": "test-only"})
    monkeypatch.setattr(workflow, "_run_export", fake)
    monkeypatch.setattr(desktop, "find_dji_window", lambda: None)
    monkeypatch.setattr(cli, "_close_test_studio", lambda *a: True)
    return calls, outcomes


def _plan(spec, capsys):
    code = cli.main(["plan", str(spec), "--json"])
    return code, json.loads(capsys.readouterr().out)


def _apply(spec, approve, capsys):
    code = cli.main(["apply", str(spec), "--approve", approve, "--json"])
    return code, [json.loads(line) for line in capsys.readouterr().out.splitlines()]


def test_plan_is_read_only_and_its_hash_is_stable(project, capsys):
    spec = project()
    code, plan = _plan(spec, capsys)
    assert code == EXIT_OK and plan["status"] == "ready"
    assert [item["action"] for item in plan["items"]] == ["create", "create"]
    assert plan["items"][0]["dji"] == {"preset": "panorama", "range": None, "timeout": 1800.0}
    assert plan["items"][1]["output"].endswith("b.mp4") and plan["render_output_seconds"] == 13.0
    assert "params" not in plan["items"][0] and plan["apply_command"].count(plan["plan_hash"]) == 1
    assert not workflow.state_path(spec).exists() and not (spec.parent / "成片").exists()
    assert _plan(spec, capsys)[1]["plan_hash"] == plan["plan_hash"]


@pytest.mark.parametrize("change", [
    {"clips": [{"id": "a", "source": "素材/a.OSV", "speed": 2}]},
    {"defaults": {"dji": {"preset": "4k-prores"}}},
    {"clips": [{"id": "a/b", "source": "素材/a.OSV"}]},
    {"clips": [{"id": "a", "source": "素材/a.OSV", "dji": {"range": "0:0.01"}}]},
    {"clips": [{"id": "a", "source": "素材/a.OSV"}, {"id": "a", "source": "素材/b.mp4"}]},
])
def test_invalid_specs_are_rejected_with_the_reason(project, capsys, change):
    code, plan = _plan(project(**change), capsys)
    assert code == EXIT_INPUT and plan["status"] == "failed" and plan["error"]["code"] == "spec_invalid"


def test_blockers_stop_apply(project, exports, capsys, tmp_path):
    spec = project(clips=[{"id": "a", "source": "素材/a.OSV", "dji": {"range": "0:3"}},
                          {"id": "missing", "source": "素材/none.OSV"}])
    (tmp_path / "成片").mkdir()
    code, plan = _plan(spec, capsys)
    assert code == EXIT_INPUT and plan["status"] == "blocked"
    assert [b["code"] for item in plan["items"] for b in item["blockers"]] == [
        "panorama_partial_range_needs_draft", "source_missing"]
    code, events = _apply(spec, plan["plan_hash"], capsys)
    assert code == EXIT_INPUT and events[0]["error"]["code"] == "plan_blocked" and not exports[0]


def test_foreign_existing_output_is_blocked_not_overwritten(project, exports, capsys, tmp_path):
    spec = project()
    (tmp_path / "成片").mkdir()
    (tmp_path / "成片" / "a.mp4").write_bytes(b"user file")
    _code, plan = _plan(spec, capsys)
    assert plan["items"][0]["blockers"][0]["code"] == "output_exists"
    assert (tmp_path / "成片" / "a.mp4").read_bytes() == b"user file"


def test_apply_requires_the_current_approved_hash(project, exports, capsys):
    spec = project()
    _code, plan = _plan(spec, capsys)
    for approval in ("", "0" * 64, plan["plan_hash"][:11]):
        code, events = _apply(spec, approval or "x", capsys)
        assert code == EXIT_INPUT and events[0]["error"]["code"] == "plan_not_approved"
    project(defaults={"dji": {"preset": "panorama-8k"}})  # changed after approval
    code, events = _apply(spec, plan["plan_hash"], capsys)
    assert events[0]["error"]["code"] == "plan_not_approved" and events[0]["plan_hash"] != plan["plan_hash"]
    assert exports[0] == []


def test_apply_records_state_then_skips_and_rerenders_changes_to_a_new_version(project, exports, capsys, tmp_path):
    calls, _ = exports
    spec = project()
    _code, plan = _plan(spec, capsys)
    code, events = _apply(spec, plan["plan_hash"][:12], capsys)
    assert code == EXIT_OK and events[-1]["succeeded"] == 2 and events[-1]["plan_hash"] == plan["plan_hash"]
    assert [c["export_input"] for c in calls] == [str(tmp_path / "素材" / "a.OSV"), str(tmp_path / "素材" / "b.mp4")]
    state = json.loads(workflow.state_path(spec).read_text(encoding="utf-8"))["clips"]
    assert state["a"]["sha256"] == "f" * 64 and "pending" not in state["a"]

    _code, again = _plan(spec, capsys)
    assert again["status"] == "noop" and {i["action"] for i in again["items"]} == {"skip"}

    project(clips=[{"id": "a", "source": "素材/a.OSV", "dji": {"preset": "panorama-8k"}},
                   {"id": "b", "source": "素材/b.mp4", "dji": {"preset": "draft-video-4k60-high-sdr", "range": "0:3"}}])
    _code, changed = _plan(spec, capsys)
    first = changed["items"][0]
    assert first["action"] == "rerender" and first["output"].endswith("a.v2.mp4")
    assert first["changes"] == [{"param": "dji.preset", "from": "panorama", "to": "panorama-8k"}]
    assert changed["items"][1]["action"] == "skip"
    code, events = _apply(spec, changed["plan_hash"], capsys)
    assert code == EXIT_OK
    assert (tmp_path / "成片" / "a.mp4").read_bytes() == b"rendered a"  # previous version kept
    state = json.loads(workflow.state_path(spec).read_text(encoding="utf-8"))["clips"]["a"]
    assert state["version"] == 2 and state["history"][0]["output"].endswith("a.mp4")


def test_timeout_stops_and_the_same_approval_resumes_the_same_job(project, exports, capsys):
    calls, outcomes = exports
    spec = project()
    _code, plan = _plan(spec, capsys)
    outcomes.append(("timeout", EXIT_TIMEOUT))
    code, events = _apply(spec, plan["plan_hash"], capsys)
    assert code == EXIT_TIMEOUT and len(calls) == 1 and events[-1]["unprocessed"] == 1
    assert events[-1]["failed_items"] == ["a"] and events[-1]["unprocessed_items"] == ["b"]
    assert events[-1]["execution_backends"] == ["native"] and events[-1]["successful_backends"] == []
    _code, resumed = _plan(spec, capsys)
    assert resumed["plan_hash"] == plan["plan_hash"] and resumed["items"][0]["resume"] is True
    code, _events = _apply(spec, plan["plan_hash"], capsys)
    assert code == EXIT_OK and calls[1]["resume"] is True and calls[1]["output"] == calls[0]["output"]
    assert "resume" not in calls[2]


@pytest.mark.parametrize("value, text", [
    ("0:3", "0:3"), ([0, 7.8], "0:7.8"), ("0:0.0333333", "0:0.0333333"),  # as before: their hashes must not change
    ([0, 301 / 30], "0:10.033333333"), ("0:2661.266667", "0:2661.266666667"),
])
def test_ranges_keep_enough_digits_for_the_export(project, value, text):
    clip = {"id": "b", "source": "素材/b.mp4", "dji": {"preset": "draft-video-4k60-high-sdr", "range": value}}
    stored = workflow.load_spec(project(clips=[clip]))["clips"][0]["dji"]["range"]
    assert stored == text
    end = float(value.split(":")[1]) if isinstance(value, str) else value[1]
    assert cli.parse_range(stored) == (0, round(end * 30) * 1000)


@contextlib.contextmanager
def _held_elsewhere(name):
    """Hold a lock from another thread, which Windows treats like another process."""
    ready, done = threading.Event(), threading.Event()

    def hold():
        with desktop.exclusive(name) as held:
            assert held
            ready.set()
            done.wait(30)
    thread = threading.Thread(target=hold)
    thread.start()
    assert ready.wait(10)
    try:
        yield
    finally:
        done.set()
        thread.join()


def test_a_second_apply_of_the_same_spec_is_refused(project, exports, capsys):
    calls, _outcomes = exports
    spec = project()
    _code, plan = _plan(spec, capsys)
    name = "spec-" + workflow._digest(same_name_key(workflow.state_path(spec)))
    with _held_elsewhere(name):
        code, events = _apply(spec, plan["plan_hash"], capsys)
    assert code == EXIT_UNSUPPORTED and events[0]["error"]["code"] == "apply_in_progress"
    assert events[-1]["type"] == "summary" and calls == [] and not workflow.state_path(spec).exists()
    assert _apply(spec, plan["plan_hash"], capsys)[0] == EXIT_OK  # the lock is free again


def test_apply_does_not_share_studio_with_another_command(project, exports, capsys):
    calls, _outcomes = exports
    spec = project()
    _code, plan = _plan(spec, capsys)
    with _held_elsewhere(desktop.STUDIO_LOCK):
        code, events = _apply(spec, plan["plan_hash"], capsys)
    assert code == EXIT_UNSUPPORTED and events[0]["error"]["code"] == "studio_busy" and calls == []


def test_a_refused_hidden_command_leaves_the_running_studio_open(project, monkeypatch, capsys):
    monkeypatch.setenv(headless.CHILD_ENV, "1")
    monkeypatch.setattr(cli, "_close_test_studio", lambda *a: pytest.fail("closed the other command's Studio"))
    with _held_elsewhere(desktop.STUDIO_LOCK):
        code = cli.main(["apply", str(project()), "--approve", "0" * 12, "--headless", "--json"])
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert code == EXIT_UNSUPPORTED and events[0]["error"]["code"] == "studio_busy"
    assert events[-1]["type"] == "summary"


def test_a_hidden_apply_may_take_the_studio_lock_it_already_holds(project, exports, monkeypatch, capsys):
    spec = project()
    _code, plan = _plan(spec, capsys)
    monkeypatch.setenv(headless.CHILD_ENV, "1")
    assert cli.main(["apply", str(spec), "--approve", plan["plan_hash"], "--headless", "--json"]) == EXIT_OK


def test_corrupt_state_is_reported_and_kept(project, capsys):
    spec = project()
    path = workflow.state_path(spec)
    path.parent.mkdir(parents=True)
    path.write_text("{broken", encoding="utf-8")
    code, plan = _plan(spec, capsys)
    assert code == EXIT_INPUT and plan["error"]["code"] == "state_corrupt"
    assert path.read_text(encoding="utf-8") == "{broken"


def test_draft_sources_use_the_resolved_id_and_need_a_range(project, monkeypatch, capsys):
    draft = DraftInfo(42, "1221", "r", "p.proj", "fp42", False, 0, 0, ["x"], timeline_ticks=90000)
    monkeypatch.setattr(studio, "read_draft", lambda value: draft)
    spec = project(clips=[{"id": "d", "source": "1221"}])
    _code, plan = _plan(spec, capsys)
    assert plan["items"][0]["blockers"][0]["code"] == "draft_range_missing"
    spec = project(clips=[{"id": "d", "source": "1221", "dji": {"range": [0, 2]}}])
    _code, plan = _plan(spec, capsys)
    item = plan["items"][0]
    assert item["action"] == "create" and item["dji"]["range"] == "0:2" and item["output_seconds"] == 2.0
    assert workflow.build_plan(spec)["items"][0]["export_input"] == "42"
