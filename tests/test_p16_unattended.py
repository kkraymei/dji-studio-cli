"""Unattended runs: Studio's dialogs, a resumed timeout, and a Studio that died."""
from __future__ import annotations

import copy
import json
import os
import subprocess
from pathlib import Path

import pytest

from conftest import windows_only
from dji_studio_cli import backend, cli, core, studio
from dji_studio_cli.host import IS_MAC, desktop as windows
from dji_studio_cli.errors import CliError, EXIT_EXPORT, EXIT_OK, EXIT_TIMEOUT
from dji_studio_cli.models import JobSpec, NativeTask

RECT = backend.BASE
CLEAR, DIM, PANEL, GREY, RED, WHITE = (31, 32, 33), (13, 13, 13), (47, 48, 50), (104, 105, 109), (242, 36, 67), (230, 230, 230)


# A draft Studio rewrote by itself is not a changed draft ------------------------

def _param(name, value, kind):
    return {"name": name, "value": value, "value_type": kind}


FRESH = {"video": {"tractor": [{"fragments": [{
    "path": "a.osv", "length": 234000, "speed": 1, "speed_src_length": 7521960734753060096,
    "para": [_param("content_mode", 1, 1), _param("keep_size", 1, 1)],
    "filters": [{"para": [_param("panorama.liveview", 0, 1)]}]}]}]}}
REOPENED = {"video": {"tractor": [{"fragments": [{
    "path": "a.osv", "length": 234000, "speed": 1, "speed_src_length": 0, "fov_changed": False,
    "para": [_param("content_mode", 1, 1), _param("rotate", 0, 2), _param("scale", "1,1", 4),
             _param("translate", "0,0", 4), _param("output_colorspace", 0, 1), _param("keep_size", 1, 1)],
    "filters": [{"para": [
        _param("panorama.liveview", 0, 1),
        _param("panorama_cus_preview_params_1", '{"distortion":1,"fov":60,"hDegree":0,"rotationZ":0,"vDegree":0}', 4),
        _param("panorama_cus_preview_actived_pos_1", -1, 1)]}]}]}]}}


def _fingerprint(tmp_path: Path, document: dict) -> str:
    path = tmp_path / "x.proj"
    path.write_text(json.dumps(document), encoding="utf-8")
    return studio.read_draft(path).fingerprint


def test_studio_filling_in_defaults_on_first_reopen_keeps_the_fingerprint(tmp_path):
    before = copy.deepcopy(FRESH)
    assert studio._settled(FRESH) == REOPENED and FRESH == before
    assert studio._settled(REOPENED) == REOPENED
    assert _fingerprint(tmp_path, FRESH) == _fingerprint(tmp_path, REOPENED)


def test_a_real_edit_still_changes_the_fingerprint(tmp_path):
    edited = copy.deepcopy(REOPENED)
    edited["video"]["tractor"][0]["fragments"][0]["para"][1]["value"] = 90
    assert _fingerprint(tmp_path, FRESH) != _fingerprint(tmp_path, edited)


# Dialogs drawn inside Studio's window -------------------------------------------

@pytest.fixture
def screen(monkeypatch):
    """A window painted from rectangles; clicking inside one runs its action."""
    state = {"shapes": [], "background": CLEAR, "clicks": []}
    gui = backend.StudioGuiBackend.__new__(backend.StudioGuiBackend)

    def pixel(x, y):
        color = state["background"]
        for (left, top, right, bottom), fill in state["shapes"]:
            if left <= x <= right and top <= y <= bottom:
                color = fill
        return color

    def click(x, y):
        state["clicks"].append((x, y))
        state["on_click"](x, y)

    monkeypatch.setattr(backend, "find_dji_window", lambda: (1, RECT))
    monkeypatch.setattr(backend, "window_pixels", lambda hwnd, points: [pixel(x, y) for x, y in points])
    monkeypatch.setattr(backend, "click", click)
    monkeypatch.setattr(backend, "defer_studio_update", lambda hwnd: None)
    monkeypatch.setattr(backend, "native_dialog", lambda hwnd: None)
    monkeypatch.setattr(backend, "wait_until", lambda f, timeout, interval=0.1: f())
    monkeypatch.setattr(gui, "_activate", lambda hwnd: None)

    def close(x, y):
        state.update(background=CLEAR, shapes=[])

    state["on_click"] = close
    return gui, state


# Positions measured on the real recovery and missing-proxy dialogs.
RECOVERY = [((1612, 866), (2229, 1183), PANEL), ((1681, 1065), (1900, 1134), GREY), ((1941, 1065), (2160, 1134), RED)]
PROXY = [((1472, 538), (2369, 1503), PANEL), ((2304, 574), (2326, 596), WHITE), ((2100, 1380), (2300, 1444), (102, 102, 102))]


def _show(state, shapes):
    state.update(background=DIM, shapes=[((*start, *end), fill) for start, end, fill in shapes])


@windows_only
def test_recovery_prompt_is_declined_and_its_deleting_button_never_pressed(screen):
    gui, state = screen
    _show(state, RECOVERY)
    assert gui._clear_dialogs(1) == 1
    (x, y), = state["clicks"]
    assert 1681 <= x <= 1900 and 1065 <= y <= 1134


@windows_only
def test_titled_dialog_is_closed_with_its_x(screen):
    gui, state = screen
    _show(state, PROXY)
    assert gui._clear_dialogs(1) == 1
    (x, y), = state["clicks"]
    assert abs(x - 2315) <= 14 and abs(y - 585) <= 14


@windows_only
def test_unknown_dialog_stops_with_a_clear_error_and_no_click(screen):
    gui, state = screen
    # A wide panel whose only button is the coloured one could start anything.
    _show(state, [((1200, 600), (2600, 1300), PANEL), ((1800, 1200), (2100, 1260), RED)])
    with pytest.raises(CliError) as exc:
        gui._clear_dialogs(1)
    assert exc.value.error_code == "studio_dialog_blocking" and state["clicks"] == []


@windows_only
def test_native_message_box_is_reported_with_its_text(screen, monkeypatch):
    gui, state = screen
    monkeypatch.setattr(backend, "native_dialog", lambda hwnd: {"title": "DJI Studio", "text": "磁盘空间不足"})
    with pytest.raises(CliError) as exc:
        gui._clear_dialogs(1)
    assert exc.value.details["text"] == "磁盘空间不足" and state["clicks"] == []


@windows_only
def test_mark_keys_are_sent_again_when_a_late_dialog_swallowed_them(screen, monkeypatch):
    gui, state = screen
    sent = []

    def keys():
        sent.append(1)
        if len(sent) == 1:
            _show(state, PROXY)

    monkeypatch.setattr(studio, "read_draft", lambda root: "saved" if len(sent) == 2 else "unsaved")
    draft = type("Draft", (), {"root": "x"})()
    assert gui._mark_region(draft, keys, lambda now: now == "saved", 5) == "saved"
    assert len(sent) == 2 and len(state["clicks"]) == 1


# Studio crashed or its queue stands still ---------------------------------------

@pytest.fixture
def clock(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(backend.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(backend.time, "sleep", lambda s: now.__setitem__(0, now[0] + max(s, 0.5)))
    return now


def _spec(tmp_path):
    staging = tmp_path / ".dji-studio-cli" / "staging" / "job-1.mp4"
    staging.parent.mkdir(parents=True)
    return JobSpec(job_id="job-1", input="draft", output=str(tmp_path / "out.mp4"), backend="fake", studio_version="1",
                   preset="p", source_fingerprint="f", expected_duration=1.0, staging_path=str(staging),
                   metadata={"range_ticks": (0, 30000)}), staging


@pytest.mark.parametrize("alive,state,code", [(False, 1, "studio_exited"), (True, 0, "native_queue_idle")])
def test_waiting_ends_soon_when_the_task_cannot_finish(tmp_path, monkeypatch, clock, alive, state, code):
    spec, staging = _spec(tmp_path)
    gui = backend.StudioGuiBackend.__new__(backend.StudioGuiBackend)
    monkeypatch.setattr(backend, "find_dji_window", lambda: (1, RECT) if alive else None)
    monkeypatch.setattr(backend, "studio_windows_by_desktop", lambda: {})
    monkeypatch.setattr(studio, "compose_rows_for_output", lambda path: [{"id": 7, "state": state, "exportId": "e"}])
    monkeypatch.setattr(studio, "query_database", lambda sql, *a: [])
    with pytest.raises(CliError) as exc:
        gui.wait_existing(spec, clock[0] + 900)
    assert exc.value.error_code == code and exc.value.exit_code == EXIT_TIMEOUT
    assert clock[0] < 1000 + 60


def test_waiting_goes_on_while_another_task_is_encoding(tmp_path, monkeypatch, clock):
    spec, staging = _spec(tmp_path)
    gui = backend.StudioGuiBackend.__new__(backend.StudioGuiBackend)
    monkeypatch.setattr(backend, "find_dji_window", lambda: (1, RECT))
    monkeypatch.setattr(studio, "compose_rows_for_output", lambda path: [{"id": 7, "state": 0, "exportId": "e"}])
    monkeypatch.setattr(studio, "query_database", lambda sql, *a: [{"id": 6}])
    with pytest.raises(CliError) as exc:
        gui.wait_existing(spec, clock[0] + 200)
    assert exc.value.error_code == "native_export_timeout"


@pytest.mark.parametrize("status", ["timeout", "running"])
@pytest.mark.parametrize("code", ["studio_exited", "native_queue_idle"])
def test_resume_after_a_crash_exports_again_and_keeps_the_partial_file(tmp_path, status, code):
    spec, staging = _spec(tmp_path)
    staging.write_bytes(b"partial")
    old_row = {"id": 7, "state": 1, "outPath": str(staging), "exportId": "old"}

    class Gui:
        name = "fake"
        submitted = 0

        def wait_existing(self, spec, deadline):
            raise CliError(EXIT_TIMEOUT, code, "gone", native_row=old_row)

        def export(self, spec, deadline, target_range=None):
            self.submitted += 1
            assert not staging.exists()
            staging.write_bytes(b"complete")
            return NativeTask(native_id=8, state=2, output_path=str(staging), export_id="new",
                              details={"id": 8, "state": 2, "outPath": str(staging), "exportId": "new"})

    ledger = core.Ledger(tmp_path)
    ledger.put(spec.job_id, {"status": status, "native_row": old_row, "range_ticks": [0, 30000]})
    gui = Gui()
    result, exit_code = core.execute_job(spec, gui, ledger, timeout=5, resume=True,
                                         validator=lambda path, duration, preset: {"ok": True})
    assert (result.status, exit_code, gui.submitted) == ("success", EXIT_OK, 1), result.error
    assert Path(spec.output).read_bytes() == b"complete"
    assert staging.with_name("job-1.interrupted-1.mp4").read_bytes() == b"partial"
    assert ledger.get(spec.job_id)["native_row"]["id"] == 8


# Windows must not go to sleep on its own while a job runs ------------------------

def _held() -> bool:
    """Whether this process asks the system to stay awake (on Windows the call returns the previous state)."""
    if IS_MAC:
        listed = subprocess.run(["/usr/bin/pmset", "-g", "assertions"], capture_output=True, text=True).stdout
        return any(f"pid {os.getpid()}(" in line and "PreventUserIdleSystemSleep" in line for line in listed.splitlines())
    state = windows.kernel32.SetThreadExecutionState(0x80000000)
    windows.kernel32.SetThreadExecutionState(state | 0x80000000)
    return bool(state & 1)


@pytest.mark.parametrize("argv, expected", [
    (["analyze", "a.mp4"], True), (["export", "42", "--output", "a.mp4", "--headless"], True), (["doctor"], False)])
def test_long_commands_keep_windows_awake_and_release_it(monkeypatch, argv, expected):
    seen = []
    monkeypatch.setattr(cli, "_run", lambda args, raw: seen.append(_held()) or EXIT_OK)
    assert cli.main(argv) == EXIT_OK
    assert seen == [expected] and not _held()


def test_the_request_is_released_when_a_command_crashes(monkeypatch):
    def crash(args, raw):
        assert _held()
        raise RuntimeError("boom")
    monkeypatch.setattr(cli, "_run", crash)
    with pytest.raises(RuntimeError):
        cli.main(["analyze", "a.mp4"])
    assert not _held()
