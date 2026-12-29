"""Headless (--headless) backend: message-driven input and the hidden-desktop runner."""
from __future__ import annotations

import json
import sys
from types import SimpleNamespace

import pytest

from conftest import windows_only
from dji_studio_cli import backend, cli, headless, mcp_server
from dji_studio_cli.host import desktop as windows
from dji_studio_cli.errors import CliError, EXIT_INPUT, EXIT_OK, EXIT_TIMEOUT, EXIT_UNSUPPORTED


@pytest.fixture
def message_mode(monkeypatch):
    """Message mode with every real-input API made fatal."""
    monkeypatch.setenv(windows.INPUT_MODE_ENV, "message")
    sent = []
    forbidden = lambda *a, **k: pytest.fail("real mouse/keyboard/foreground/clipboard used in headless mode")
    for name in ("SetCursorPos", "mouse_event", "keybd_event", "SetForegroundWindow", "BringWindowToTop"):
        monkeypatch.setattr(windows.user32, name, forbidden, raising=False)
    monkeypatch.setattr(windows, "set_clipboard_text", forbidden)
    monkeypatch.setattr(windows.user32, "IsWindow", lambda hwnd: True, raising=False)
    monkeypatch.setattr(windows, "_client_lparam", lambda hwnd, x, y: (y << 16) | x)
    monkeypatch.setattr(windows, "_send", lambda hwnd, msg, w, l, timeout_ms=3000: sent.append(("send", msg, w, l)))
    monkeypatch.setattr(windows.user32, "PostMessageW", lambda hwnd, msg, w, l: sent.append(("post", msg, w, l)) or 1,
                        raising=False)
    monkeypatch.setattr(windows.time, "sleep", lambda s: None)
    windows.set_input_target(77)
    yield sent
    windows.set_input_target(None)


@windows_only
def test_click_is_a_synchronous_message_sequence(message_mode):
    windows.click(10, 20)
    assert [(kind, msg) for kind, msg, *_ in message_mode] == [("send", 0x200), ("send", 0x201), ("send", 0x202)]
    assert message_mode[1][3] == (20 << 16) | 10


@windows_only
def test_keys_chords_and_text_use_messages_not_the_keyboard_or_clipboard(message_mode, monkeypatch):
    chords = []
    monkeypatch.setattr(windows, "_message_chord", lambda hwnd, mods, vk: chords.append((mods, vk)))
    windows.press("i")
    assert ("post", 0x100, ord("I")) in [(k, m, w) for k, m, w, _ in message_mode]
    windows.press("ctrl+m")
    assert chords == [([0x11], ord("M"))]
    message_mode.clear()
    windows.paste_text("片段 01")
    typed = "".join(chr(w) for kind, msg, w, _ in message_mode if msg == 0x102)
    assert typed == "片段 01"


@windows_only
def test_drag_is_a_qml_message_drag_and_activation_never_takes_foreground(message_mode):
    windows.drag_slow(0, 0, 10, 10, steps=4)
    messages = [(msg, w) for kind, msg, w, _ in message_mode]
    assert messages[:2] == [(0x200, 0), (0x201, 1)]
    assert messages[2:6] == [(0x200, 1)] * 4  # moves carry MK_LBUTTON
    assert messages[-1] == (0x202, 0)
    assert windows.activate_window(77) is True
    assert ("post", 0x0007, 0, 0) in message_mode  # WM_SETFOCUS only


@windows_only
def test_pixels_come_from_the_window_not_the_screen(message_mode, monkeypatch):
    monkeypatch.setattr(windows, "window_pixel", lambda hwnd, x, y: (47, 48, 50))
    monkeypatch.setattr(windows.user32, "GetDC", lambda *a: pytest.fail("screen DC used"), raising=False)
    assert windows.pixel_rgb(5, 5) == (47, 48, 50)


@windows_only
def test_backend_activation_skips_foreground_and_lock_checks(message_mode, monkeypatch):
    gui = backend.StudioGuiBackend.__new__(backend.StudioGuiBackend)
    monkeypatch.setattr(backend, "input_desktop_available", lambda: pytest.fail("lock check in headless mode"))
    gui._activate(77)


@windows_only
def test_studio_is_not_launched_twice_across_desktops(monkeypatch):
    gui = backend.StudioGuiBackend.__new__(backend.StudioGuiBackend)
    gui.install = {"worker": r"E:\Studio\DJI Studio.exe"}
    monkeypatch.setattr(backend, "studio_windows_by_desktop", lambda: {"djicli-headless": [4242]})
    monkeypatch.setattr(backend, "current_desktop_name", lambda: "Default")
    monkeypatch.setattr(backend.subprocess, "Popen", lambda *a, **k: pytest.fail("second Studio launched"))
    with pytest.raises(CliError) as exc:
        gui._launch_worker()
    assert exc.value.error_code == "studio_running_elsewhere"


def test_mcp_maps_headless_flag():
    assert "--headless" in mcp_server.build_cli_args("export", {"input": "5", "output": "o.mp4", "headless": True})
    assert "--headless" in mcp_server.build_cli_args("export", {"input": "5", "output": "o.mp4"})
    assert "--headless" not in mcp_server.build_cli_args("export", {"input": "5", "output": "o.mp4", "headless": False})
    args = mcp_server.build_cli_args("create-draft", {"materials": ["--x"], "headless": True})
    assert args.index("--headless") < args.index("--")
    assert "--headless" in mcp_server.build_cli_args("batch", {"source": "s", "output_dir": "d", "headless": True})


def test_parent_delegates_and_child_closes_studio_unless_timeout(monkeypatch):
    calls = []
    monkeypatch.setattr(headless, "run_headless", lambda argv: calls.append(("relay", argv)) or 0)
    monkeypatch.delenv(headless.CHILD_ENV, raising=False)
    argv = ["export", "5", "-o", "x.mp4", "--headless", "--json"]
    assert cli.main(argv) == 0 and calls == [("relay", argv)]

    monkeypatch.setenv(headless.CHILD_ENV, "1")
    monkeypatch.setattr(cli, "_close_test_studio", lambda wait=7.0: calls.append("close") or True)
    for code, closes in ((EXIT_OK, True), (EXIT_TIMEOUT, False)):
        calls.clear()
        monkeypatch.setattr(cli, "cmd_export", lambda args, c=code: c)
        assert cli.main(argv) == code
        assert ("close" in calls) is closes


@windows_only
def test_headless_refuses_while_studio_is_visible(monkeypatch, capsys):
    monkeypatch.setattr(headless, "find_dji_window", lambda: (1, None))
    monkeypatch.setattr(headless, "_ensure_desktop", lambda: pytest.fail("desktop created"))
    assert headless.run_headless(["batch", "m.json", "--output-dir", "o", "--json"]) == EXIT_UNSUPPORTED
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert lines[0]["error"]["code"] == "studio_visible" and lines[-1]["type"] == "summary"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows desktops")
def test_child_really_runs_on_the_hidden_desktop_and_relays_output(tmp_path, monkeypatch, capsys):
    """Spawns a real CLI child on WinSta0\\djicli-headless (no Studio involved)."""
    monkeypatch.setattr(headless, "find_dji_window", lambda: None)
    project = tmp_path / "missing.proj"
    code = headless.run_headless(["verify-draft", str(project), str(tmp_path / "a.mp4"), "--json"])
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert code == EXIT_INPUT and payload["type"] == "draft_verification" and payload["status"] == "failed"


@windows_only
def test_append_drop_point_zooms_out_until_the_timeline_end_is_visible(monkeypatch):
    gui = backend.StudioGuiBackend.__new__(backend.StudioGuiBackend)
    monkeypatch.setattr(gui, "_refresh_rect", lambda hwnd: backend.BASE)
    monkeypatch.setattr(backend.time, "sleep", lambda s: None)
    zooms = []
    monkeypatch.setattr(backend, "press", lambda key: zooms.append(key))
    ends = iter([3570, 3570, 2400])  # clips fill the track twice, then end at BASE x=2400

    def pixels(hwnd, points):
        end = next(ends)
        lane = [(30, 80, 160) if px <= gui._point(backend.BASE, end, 0)[0] and px >= gui._point(backend.BASE, 400, 0)[0]
                else (31, 32, 33) for px, _ in points[:-1]]
        return lane + [(31, 32, 33)]

    monkeypatch.setattr(backend, "window_pixels", pixels)
    x, y = gui._timeline_append_point(1)
    assert zooms == ["-", "-"]
    assert (x, y) == gui._point(backend.BASE, 2460, 1680)


@windows_only
def test_append_drop_point_gives_up_at_the_zoom_limit(monkeypatch):
    gui = backend.StudioGuiBackend.__new__(backend.StudioGuiBackend)
    monkeypatch.setattr(gui, "_refresh_rect", lambda hwnd: backend.BASE)
    monkeypatch.setattr(backend.time, "sleep", lambda s: None)
    monkeypatch.setattr(backend, "press", lambda key: None)
    monkeypatch.setattr(backend, "window_pixels", lambda hwnd, pts: [(200, 200, 200)] * (len(pts) - 1) + [(31, 32, 33)])
    with pytest.raises(CliError) as exc:
        gui._timeline_append_point(1)
    assert exc.value.error_code == "timeline_zoom_limit"
