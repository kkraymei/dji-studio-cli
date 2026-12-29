"""What only macOS has: exclusive renames, Studio 1.2 drafts, and driving its window."""
from __future__ import annotations

import contextlib
import errno
import json
import os
import sqlite3
import subprocess
import sys
import threading
import unicodedata
from pathlib import Path
from types import SimpleNamespace

import pytest

if sys.platform != "darwin":
    pytest.skip("macOS only", allow_module_level=True)

from dji_studio_cli import cli, core, ffstage, headless, macbackend, macos, mcp_server, nova, studio, timeline
from dji_studio_cli import host
from dji_studio_cli.draft_verify import verify_draft
from dji_studio_cli.errors import CliError, EXIT_EXPORT, EXIT_INPUT, EXIT_OK, EXIT_UNSUPPORTED, EXIT_VALIDATION
from dji_studio_cli.macos import WindowRect


# Finished files are never replaced -------------------------------------------------

@pytest.mark.parametrize("exclusive_rename_works", [True, False])
def test_rename_never_replaces_a_file(tmp_path, monkeypatch, exclusive_rename_works):
    if not exclusive_rename_works:  # exFAT, network volumes
        libc = SimpleNamespace(renamex_np=lambda *a: -1)
        libc.renamex_np = type("F", (), {"__call__": lambda self, *a: -1})()
        monkeypatch.setattr(host.ctypes, "CDLL", lambda *a, **k: libc)
        monkeypatch.setattr(host.ctypes, "get_errno", lambda: errno.ENOTSUP)
    new, finished = tmp_path / "new.mp4", tmp_path / "成片.mp4"
    new.write_bytes(b"new")
    finished.write_bytes(b"finished")
    with pytest.raises(FileExistsError):
        host.rename_new(new, finished)
    assert finished.read_bytes() == b"finished" and new.read_bytes() == b"new"
    host.rename_new(new, tmp_path / "other.mp4")
    assert (tmp_path / "other.mp4").read_bytes() == b"new" and not new.exists()


def test_both_publishers_refuse_an_existing_target(tmp_path):
    new, finished = tmp_path / "new.mp4", tmp_path / "out.mp4"
    new.write_bytes(b"new")
    finished.write_bytes(b"finished")
    for publish in (core._publish_no_overwrite, ffstage.publish):
        with pytest.raises(CliError) as exc:
            publish(new, finished)
        assert exc.value.error_code == "output_exists" and finished.read_bytes() == b"finished"


def test_paths_compare_whatever_the_case_or_unicode_form():
    name = "/成片/Café.mp4"
    assert host.same_name_key(unicodedata.normalize("NFD", name)) == host.same_name_key(name.upper().replace("/成片", "/成片"))
    assert studio.normalize_win_path("/a\\b.mp4") != studio.normalize_win_path("/a/b.mp4")  # a legal file name here


def test_xml_of_a_moved_project_is_recognised(tmp_path):
    new, old = tmp_path / "new", tmp_path / "old"
    new.mkdir()
    old.symlink_to(new)
    (new / "a.mp4").write_bytes(b"x")
    xml = tmp_path / "a.xml"
    xml.write_text(f"<x><pathurl>{timeline.path_url(str(old / 'a.mp4'))}</pathurl></x>", encoding="utf-8")
    assert timeline.xml_references_only(str(xml), [str((new / "a.mp4").resolve())])


# Locks -------------------------------------------------------------------------------

def test_a_lock_excludes_other_processes_and_dies_with_its_owner():
    code = ("import sys, time; sys.path.insert(0, 'src')\n"
            "from dji_studio_cli import macos\n"
            f"macos.LOCK_PREFIX = {macos.LOCK_PREFIX!r}\n"
            f"macos._lock_directory = lambda: macos.Path({str(macos._lock_directory())!r})\n"
            "with macos.exclusive('t') as held:\n    print(held, flush=True); time.sleep(30)")
    other = subprocess.Popen([sys.executable, "-c", code], cwd=Path(__file__).parents[1], stdout=subprocess.PIPE, text=True)
    try:
        assert other.stdout.readline().strip() == "True"
        with macos.exclusive("t") as held:
            assert not held
    finally:
        other.kill()
        other.wait()
    with macos.exclusive("t") as held, macos.exclusive("t") as again:
        assert held and again


def test_a_command_does_not_drive_studio_while_another_one_does(monkeypatch, capsys):
    monkeypatch.setattr(cli, "cmd_export", lambda args: pytest.fail("drove Studio"))
    ready, done = threading.Event(), threading.Event()

    def hold():
        with macos.exclusive(macos.STUDIO_LOCK):
            ready.set()
            done.wait(20)
    thread = threading.Thread(target=hold)
    thread.start()
    ready.wait(10)
    try:
        assert cli.main(["export", "5", "-o", "x.mp4", "--json"]) == EXIT_UNSUPPORTED
    finally:
        done.set()
        thread.join()
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "studio_busy"


def test_exports_started_by_batch_and_apply_may_use_the_studio_their_parent_holds(monkeypatch):
    seen = []
    monkeypatch.setattr(cli, "cmd_batch", lambda args: seen.append(os.environ.get(cli.STUDIO_HELD_ENV)) or EXIT_OK)
    assert cli.main(["batch", "x", "--output-dir", "y"]) == EXIT_OK
    assert seen == ["1"] and cli.STUDIO_HELD_ENV not in os.environ


# Silent mode ---------------------------------------------------------------------------

@pytest.fixture
def relaunch(monkeypatch):
    """``run_headless`` without a display, a child or a Studio."""
    seen = SimpleNamespace(display=7, studio=[], ours=False, commands=[], shown=[])

    @contextlib.contextmanager
    def display():
        yield seen.display
    monkeypatch.setattr(macos, "private_display", display)
    monkeypatch.setattr(macos, "studio_pids", lambda: seen.studio)
    monkeypatch.setattr(macos, "silent_studio", lambda pid: seen.ours)
    monkeypatch.setattr(macos, "hide_studio", lambda settle=0: seen.shown.append(seen.studio))
    monkeypatch.setattr(headless.subprocess, "Popen", lambda command, env: seen.commands.append((command, env))
                        or SimpleNamespace(wait=lambda: 5))
    return seen


def test_headless_repeats_the_command_on_a_private_display(relaunch):
    argv = ["export", "5", "-o", "成片.mp4", "--headless", "--json"]
    assert cli.main(argv) == 5  # the child's exit code
    (command, env), = relaunch.commands
    assert command[-len(argv):] == argv
    assert (env[headless.CHILD_ENV], env[macos.INPUT_MODE_ENV], env[macos.DISPLAY_ENV]) == ("1", "message", "7")
    assert relaunch.shown  # a Studio that still encodes does not move to the user's display


def test_headless_leaves_the_users_own_studio_alone(relaunch, capsys):
    relaunch.studio = [42]
    assert cli.main(["export", "5", "-o", "x.mp4", "--headless", "--json"]) == EXIT_UNSUPPORTED
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "studio_visible"
    assert not relaunch.commands and not relaunch.shown
    relaunch.ours = True  # left by a timeout: --resume takes it over
    assert cli.main(["export", "5", "-o", "x.mp4", "--resume", "--headless", "--json"]) == 5


def test_a_second_headless_command_does_not_touch_the_studio_in_use(relaunch, monkeypatch, capsys):
    relaunch.studio, relaunch.ours = [42], True

    @contextlib.contextmanager
    def taken(name):
        yield False
    monkeypatch.setattr(macos, "exclusive", taken)
    assert cli.main(["export", "5", "-o", "x.mp4", "--headless", "--json"]) == EXIT_UNSUPPORTED
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "studio_busy"
    assert not relaunch.commands and not relaunch.shown


def test_headless_says_when_macos_gives_no_display(relaunch, capsys):
    relaunch.display = None
    assert cli.main(["export", "5", "-o", "x.mp4", "--headless", "--json"]) == EXIT_UNSUPPORTED
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "headless_display_failed" and not relaunch.commands


def test_only_a_studio_started_silently_is_taken_over(monkeypatch, tmp_path):
    front = [0]
    monkeypatch.setattr(macos, "_silent_mark", lambda: tmp_path / "mark")
    monkeypatch.setattr(macos, "studio_pids", lambda: [os.getpid()])
    monkeypatch.setattr(macos, "front_pid", lambda: front[0])
    assert not macos.silent_studio(os.getpid())
    macos.remember_silent_studio()
    assert macos.silent_studio(os.getpid()) and not macos.silent_studio(os.getppid())
    front[0] = os.getpid()  # the user is working in it
    assert not macos.silent_studio(os.getpid())


def test_a_hidden_studio_is_quit_too(monkeypatch):
    """After a silent --resume it never showed a window; left running, it would block the next command."""
    running, asked = [42], []
    monkeypatch.setattr(macos, "find_dji_window", lambda: None)
    monkeypatch.setattr(macos, "studio_pids", lambda: list(running))
    monkeypatch.setattr(macos, "_application", lambda pid: pid)
    monkeypatch.setattr(macos, "_send", lambda application, selector, result: asked.append((application, selector)) or running.clear())
    assert cli._close_test_studio() is True and asked == [(42, "terminate")]


def test_studio_is_asked_to_show_itself_until_it_does(monkeypatch):
    asked = []
    window = SimpleNamespace(rect=WindowRect(1100, 900, 2380, 1620))
    monkeypatch.setattr(macos, "stage", lambda: WindowRect(1000, 800, 2440, 1700))
    monkeypatch.setattr(macos, "studio_elements", lambda: [window])
    monkeypatch.setattr(macos, "show_studio", asked.append)
    monkeypatch.setattr(macos, "studio_shown", lambda: len(asked) == 3)  # it is still starting
    monkeypatch.setattr(macos.time, "sleep", lambda seconds: None)
    macbackend.MacStudioBackend._show_on_stage(5.0)
    assert asked == [True] * 3


@pytest.fixture
def silent(monkeypatch):
    """Silent mode with two Studio windows; records every event and every place of the pointer."""
    main, overlay = (11, WindowRect(1000, 900, 2280, 1620)), (12, WindowRect(1000, 900, 2280, 1620))
    state = SimpleNamespace(events=[], pointer=[], dialog=False, resting=True, ignores=True, active=True)
    monkeypatch.setenv(macos.INPUT_MODE_ENV, "message")
    monkeypatch.setattr(macos, "_input_target_pid", 99)
    monkeypatch.setattr(macos, "input_desktop_available", lambda: True)
    monkeypatch.setattr(macos, "stage", lambda: WindowRect(900, 800, 2340, 1700))
    monkeypatch.setattr(macos, "_thinks_active", lambda pid: state.active)
    monkeypatch.setattr(macos, "_studio_window_at", lambda x, y: (*overlay, True) if state.dialog else (*main, False))
    monkeypatch.setattr(macos, "_ignores_mouse", lambda window: state.ignores and not state.pointer)
    monkeypatch.setattr(macos, "_pointer_at_rest", lambda: state.resting)
    monkeypatch.setattr(macos, "pointer", lambda: (5.0, 6.0))
    monkeypatch.setattr(macos, "_CGWarpMouseCursorPosition", lambda point: state.pointer.append((point.x, point.y)))
    monkeypatch.setattr(macos, "_CGAssociateMouseAndMouseCursorPosition", lambda on: None)
    monkeypatch.setattr(macos, "_CGEventPost", lambda *a: pytest.fail("an event for the whole desktop"))
    monkeypatch.setattr(macos, "foreground_pid", lambda: pytest.fail("the foreground does not matter here"))
    monkeypatch.setattr(macos, "_mouse_to_studio",
                        lambda kind, x, y, target=None: state.events.append((kind, target[0] if target else 12 if state.dialog else 11)))
    monkeypatch.setattr(macos.time, "sleep", lambda seconds: None)
    return state


def test_a_silent_click_goes_to_studio_and_leaves_the_pointer(silent):
    macos.click(1100, 1000)
    assert silent.events == [(5, 11), (1, 11), (2, 11)] and silent.pointer == []


def test_a_click_in_a_dialog_borrows_the_pointer_and_puts_it_back(silent):
    silent.dialog = True
    macos.click(1100, 1000)
    assert silent.pointer == [(1100, 1000), (5, 6)] and silent.events[-2:] == [(1, 12), (2, 12)]


def test_the_pointer_is_not_taken_from_a_moving_mouse(silent, monkeypatch):
    silent.dialog, silent.resting = True, False
    monkeypatch.setattr(macos, "wait_until", lambda predicate, *a: predicate())
    with pytest.raises(CliError) as exc:
        macos.click(1100, 1000)
    assert exc.value.error_code == "pointer_busy" and silent.pointer == [] and silent.events == []


def test_the_pointer_comes_back_when_the_dialog_stays_closed_to_clicks(silent, monkeypatch):
    silent.dialog = True
    monkeypatch.setattr(macos, "_ignores_mouse", lambda window: True)
    monkeypatch.setattr(macos, "wait_until", lambda predicate, *a: predicate())
    with pytest.raises(CliError) as exc:
        macos.click(1100, 1000)
    assert exc.value.error_code == "dialog_ignores_input" and silent.pointer[-1] == (5, 6)
    assert {kind for kind, _ in silent.events} == {5}  # moved, never pressed


def test_a_silent_drag_stays_with_the_window_it_began_in(silent, monkeypatch):
    send = macos._mouse_to_studio

    def studio_shows_the_card(kind, x, y, target=None):
        send(kind, x, y, target)
        silent.dialog = kind == 6
    monkeypatch.setattr(macos, "_mouse_to_studio", studio_shows_the_card)
    macos.drag_slow(1100, 1000, 1400, 1500, steps=5)
    assert {window for _, window in silent.events} == {11} and silent.events[-1] == (2, 11) and silent.pointer == []


def test_silent_input_stops_without_the_display_or_an_active_window(silent, monkeypatch):
    silent.active = False
    with pytest.raises(CliError) as exc:
        macos.press("enter")
    assert exc.value.error_code == "focus_lost"
    monkeypatch.undo()
    monkeypatch.setenv(macos.INPUT_MODE_ENV, "message")
    monkeypatch.setenv(macos.DISPLAY_ENV, "4000000000")
    with pytest.raises(CliError) as exc:
        macos.stage()
    assert exc.value.error_code == "private_display_lost"


# Studio 1.2 drafts -------------------------------------------------------------------

@pytest.fixture
def draft(tmp_path):
    """Builds a draft folder from (file name, seconds, node type) clips."""
    def build(clips, gap_us=0, generation=3, order=1):
        root = tmp_path / "7"
        package = root / nova.PACKAGE
        nodes, entries, assets, position = [], [], [], 0
        connection = sqlite3.connect(tmp_path / "proj.db.new")
        connection.execute("CREATE TABLE mediaAssetInfo_v3 (path TEXT, size INTEGER)")
        for index, (name, seconds, kind) in enumerate(clips):
            source = tmp_path / name
            source.write_bytes(b"v" * (index + 5))
            connection.execute("INSERT INTO mediaAssetInfo_v3 VALUES (?, ?)", (str(source), index + 5))
            start, end = position + (gap_us if index else 0), position + (gap_us if index else 0) + round(seconds * 1e6)
            nodes += [{"__type__": kind, "id": f"c{index}", "resource_asset": f"a{index}", "time_range": [start, end],
                       "filters": [{"k": "SourceRangeFilter", "v": f"s{index}"}]},
                      {"__type__": "SourceRangeFilter", "id": f"s{index}", "speed": 1.0,
                       "source_range": [0, end - start + 8000]},
                      {"__type__": "Asset", "id": f"a{index}", "locator": str(source), "duration_us": end - start + 8000,
                       "checksum": "c"}]
            entries.append({"e": end, "id": f"c{index}"})
            position = end
        connection.commit()
        connection.close()
        nodes += [{"__type__": "Track", "id": "t", "type": 1, "clips": entries},
                  {"__type__": "Draft", "id": "d", "tracks": ["t"], "assets": assets}]
        folder = package / str(generation)
        folder.mkdir(parents=True)
        os.replace(tmp_path / "proj.db.new", root / "proj.db")
        (folder / "draft.json").write_text(json.dumps({"data": {"nodes": nodes[::order]}}), encoding="utf-8")
        (package / "project.meta").write_text(f"method=json\ngeneration={generation}\n", encoding="utf-8")
        return root
    return build


TWO = [("a.OSV", 7.8, "PanoramaVideo"), ("b.mp4", 3, "VideoClip")]


def test_a_draft_stands_for_its_whole_timeline(draft):
    root = draft(TWO)
    for value in (root, root / nova.PACKAGE):
        info = studio.read_draft(value)
        assert (info.range_enabled, info.range_in, info.range_out, info.timeline_ticks) == (True, 0, 324000, 324000)
        assert [Path(p).name for p in info.fragments] == ["a.OSV", "b.mp4"] and info.root == str(root.resolve())


def test_a_new_generation_without_an_edit_keeps_the_fingerprint(draft, tmp_path):
    root = draft(TWO)
    before = studio.read_draft(root).fingerprint
    package = root / nova.PACKAGE
    data = json.loads((package / "3" / "draft.json").read_text(encoding="utf-8"))
    data["data"]["nodes"].reverse()
    (package / "3").rename(package / "4")
    (package / "4" / "draft.json").write_text(json.dumps(data), encoding="utf-8")
    (package / "project.meta").write_text("generation=4\n", encoding="utf-8")
    assert studio.read_draft(root).fingerprint == before
    data["data"]["nodes"][-1]["time_range"] = [0, 5]
    (package / "4" / "draft.json").write_text(json.dumps(data), encoding="utf-8")
    assert studio.read_draft(root).fingerprint != before


def test_verify_checks_order_contiguity_and_the_imported_file(draft, tmp_path):
    root = draft(TWO)
    a, b = tmp_path / "a.OSV", tmp_path / "b.mp4"
    report = verify_draft(root, [a, b])
    assert report["clip_count"] == 2 and report["total_seconds"] == 10.8 and report["timeline"][1]["start_tick"] == 234000
    with pytest.raises(CliError) as exc:
        verify_draft(root, [b, a])
    assert exc.value.error_code == "timeline_order_mismatch"
    a.write_bytes(b"another file under the same name")
    with pytest.raises(CliError) as exc:
        verify_draft(root, [a, b])
    assert exc.value.error_code == "draft_integrity_error" and exc.value.exit_code == EXIT_VALIDATION


def test_verify_reports_a_gap(draft, tmp_path):
    with pytest.raises(CliError) as exc:
        verify_draft(draft(TWO, gap_us=500000), [tmp_path / "a.OSV", tmp_path / "b.mp4"])
    assert exc.value.error_code == "timeline_gap"


def test_an_unreadable_draft_is_reported(draft):
    root = draft(TWO)
    (root / nova.PACKAGE / "3" / "draft.json").write_text("{", encoding="utf-8")
    with pytest.raises(CliError) as exc:
        nova.read(root / nova.PACKAGE, attempts=2)
    assert exc.value.error_code == "draft_corrupt" and exc.value.exit_code == EXIT_INPUT


# Input goes to Studio or nowhere ----------------------------------------------------------

@pytest.fixture
def events(monkeypatch):
    sent = []
    monkeypatch.setattr(macos, "_mouse", lambda kind, x, y, target=None: sent.append((kind, x, y)))
    monkeypatch.setattr(macos, "_post", lambda event, pid=0: (sent.append("key"), macos._CFRelease(event)))
    monkeypatch.setattr(macos.time, "sleep", lambda s: None)
    monkeypatch.setattr(macos, "window_pid", lambda window: 42)
    monkeypatch.setattr(macos, "input_desktop_available", lambda: True)
    monkeypatch.setattr(macos, "foreground_pid", lambda: 42)
    monkeypatch.setattr(macos, "_owner_at", lambda x, y: (42, "DJIStudio"))
    monkeypatch.setattr(macos, "wait_until", lambda f, timeout, interval=0.1: f())
    macos.set_input_target(1)
    yield sent
    macos.set_input_target(None)


@pytest.mark.parametrize("name, value, code", [
    ("foreground_pid", lambda: 7, "focus_lost"), ("input_desktop_available", lambda: False, "desktop_locked"),
    ("_owner_at", lambda x, y: (9, "NotificationCenter"), "studio_covered")])
def test_nothing_is_sent_when_it_would_not_reach_studio(events, monkeypatch, name, value, code):
    monkeypatch.setattr(macos, name, value)
    for action in (lambda: macos.click(5, 5), lambda: macos.drag_slow(1, 1, 2, 2), lambda: macos.wheel(1, 1, 3)):
        with pytest.raises(CliError) as exc:
            action()
        assert exc.value.error_code == code
    assert events == []


def test_keys_stop_when_the_foreground_changes_halfway(events, monkeypatch):
    front = iter([42, 7])
    monkeypatch.setattr(macos, "foreground_pid", lambda: next(front))
    with pytest.raises(CliError):
        macos.press("right", 40)
    assert len(events) == 30  # 15 keys, down and up


def test_an_interrupted_drag_drops_the_card_where_it_came_from(events, monkeypatch):
    front = iter([42, 42, 7])
    monkeypatch.setattr(macos, "foreground_pid", lambda: next(front))
    with pytest.raises(CliError):
        macos.drag_slow(10, 20, 500, 600)
    assert events[-1] == (2, 10, 20)


# Studio's window ------------------------------------------------------------------------------

@pytest.fixture
def gui(monkeypatch):
    backend = macbackend.MacStudioBackend.__new__(macbackend.MacStudioBackend)
    backend._rect = WindowRect(36, 40, 1316, 760)
    clicks = []
    monkeypatch.setattr(macos, "click", lambda x, y: clicks.append((x - 36, y - 40)))
    monkeypatch.setattr(macbackend.time, "sleep", lambda s: None)
    monkeypatch.setattr(macbackend, "wait_until", lambda f, timeout, interval=0.1: f())
    return backend, clicks


def _painted(shapes, width=1280, height=720, background=(0, 0, 0)):
    rows = [bytearray(bytes((*background, 255)) * width) for _ in range(height)]
    for (left, top, right, bottom), color in shapes:
        for row in rows[top:bottom]:
            row[left * 4:right * 4] = bytes((*color, 255)) * (right - left)
    return macos.Picture(width, height, b"".join(rows))


def test_only_the_grey_button_of_a_dialog_is_recognised():
    grey, red, panel = macbackend.GREY, (242, 36, 67), (47, 48, 50)
    recovery = _painted([((520, 300, 760, 430), panel), ((544, 380, 632, 408), grey), ((640, 380, 728, 408), red)])
    assert macbackend.MacStudioBackend._button(recovery, grey) == pytest.approx((588, 394), abs=4)
    only_red = _painted([((520, 300, 760, 430), panel), ((640, 380, 728, 408), red)])
    assert macbackend.MacStudioBackend._button(only_red, grey) is None
    large = _painted([((100, 100, 900, 600), grey)])
    assert macbackend.MacStudioBackend._button(large, grey) is None


def test_an_unknown_dialog_stops_without_a_click(gui, monkeypatch):
    backend, clicks = gui
    overlay = SimpleNamespace(title="AppOverlay", children=[], window_id=9)
    monkeypatch.setattr(macos, "system_prompt", lambda: None)
    monkeypatch.setattr(macos, "studio_elements", lambda: [overlay])
    monkeypatch.setattr(backend, "_file_panel", lambda: None)
    monkeypatch.setattr(macos, "picture", lambda window: _painted([((300, 200, 900, 500), (47, 48, 50))]))
    with pytest.raises(CliError) as exc:
        backend._clear_dialogs(1)
    assert exc.value.error_code == "studio_dialog_blocking" and exc.value.exit_code == EXIT_EXPORT and clicks == []


def test_a_question_from_macos_is_left_to_the_user(gui, monkeypatch):
    backend, clicks = gui
    monkeypatch.setattr(macos, "system_prompt", lambda: "“DJI Studio”想要访问“桌面”文件夹")
    with pytest.raises(CliError) as exc:
        backend._clear_dialogs(1)
    assert exc.value.error_code == "system_prompt" and "桌面" in exc.value.message and clicks == []


def test_the_update_window_is_closed_and_never_answered(gui, monkeypatch):
    backend, clicks = gui
    windows = []
    closing = SimpleNamespace(perform=lambda: windows.clear())
    update = SimpleNamespace(title="软件更新", window_id=5, get=lambda name: "SUUpdateAlert", element=lambda name: closing)
    windows.append(update)
    monkeypatch.setattr(macos, "system_prompt", lambda: None)
    monkeypatch.setattr(macos, "studio_elements", lambda: list(windows))
    monkeypatch.setattr(backend, "_file_panel", lambda: None)
    assert backend._clear_dialogs(1) == 1 and windows == [] and clicks == []


def test_input_is_repeated_only_after_studio_is_in_front_again(gui, monkeypatch):
    backend, _clicks = gui
    calls, activated = [], []
    monkeypatch.setattr(macos, "find_dji_window", lambda: (1, backend._rect))
    monkeypatch.setattr(backend, "_activate", lambda hwnd: activated.append(hwnd))

    def action(code):
        def run():
            calls.append(code)
            if len(calls) == 1:
                raise CliError(EXIT_UNSUPPORTED, code, "x")
        return run
    backend._send(action("focus_lost"))
    assert len(calls) == 2 and activated == [1]
    calls.clear()
    with pytest.raises(CliError):
        backend._send(action("studio_covered"))
    assert len(calls) == 1


def test_a_range_must_be_whole_frames_inside_the_timeline(gui):
    backend, _clicks = gui
    info = SimpleNamespace(timeline_ticks=90000, timeline_seconds=3.0)
    assert backend._drive_range(info, 15000, 60000).range_in == 15000
    for start, end in ((0, 91000), (500, 1000), (60000, 60000)):
        with pytest.raises(CliError) as exc:
            backend._drive_range(info, start, end)
        assert exc.value.error_code == "invalid_range"


@pytest.mark.parametrize("microseconds, ok", [((500000, 2000000), True), ((0, 2000000), False)])
def test_the_range_studio_exports_is_checked_in_its_queue(gui, monkeypatch, tmp_path, microseconds, ok):
    backend, _clicks = gui
    staging = tmp_path / "job.mp4"
    row = {"id": 5, "state": 2, "outPath": str(staging), "composeRange": 1,
           "rangeStartUs": microseconds[0], "rangeEndUs": microseconds[1]}
    monkeypatch.setattr(studio, "compose_rows_for_output", lambda path: [row])
    run = lambda: backend._await(SimpleNamespace(), staging, 4, (15000, 60000), macbackend.time.monotonic() + 5)
    if ok:
        assert run().native_id == 5
    else:
        with pytest.raises(CliError) as exc:
            run()
        assert exc.value.error_code == "range_not_applied"


def _home(scroll, cards=30):
    """The home screen: six different cards a row."""
    shapes = []
    for index in range(cards):
        x, y = macbackend.MacStudioBackend._recent_card_at(index)
        top = y - 60 - scroll
        for part in range(4):  # a picture of its own on every card
            if 0 <= top + part * 30 and top + part * 30 + 30 <= 720:
                shapes.append(((x - 60, top + part * 30, x + 60, top + part * 30 + 30), (90, 40 + (index * 37 + part * 61) % 200, 90)))
    return _painted(shapes, background=(20, 20, 20))


def test_cards_out_of_sight_are_scrolled_to_by_what_the_picture_shows(gui, monkeypatch):
    backend, _clicks = gui
    state = {"scroll": 0, "limit": 500}
    monkeypatch.setattr(macos, "picture", lambda window: _home(state["scroll"]))
    monkeypatch.setattr(macos, "wheel", lambda x, y, lines: state.update(scroll=min(state["limit"], state["scroll"] + 53)))
    assert backend._reveal_card(1, 0) == (318, 330) and backend._reveal_card(1, 7) == (470, 528)
    x, y = backend._reveal_card(1, 15)  # third row, fourth card
    assert state["scroll"] > 0 and (x, y) == (318 + 3 * 152, 330 + 2 * 198 - state["scroll"]) and y <= 640
    state.update(scroll=0, limit=100)
    with pytest.raises(CliError) as exc:
        backend._reveal_card(1, 29)
    assert exc.value.error_code == "recent_draft_not_visible"


def test_a_list_is_read_only_once_it_stands_still(gui, monkeypatch):
    """While it fades in, the text behind it shines through and looks like a second tick."""
    backend, clicks = gui
    left, middle = 700, 414
    tick = lambda entry: ((left + 14, middle + 36 + 32 * entry - 5, left + 26, middle + 36 + 32 * entry + 5), (255, 255, 255))
    fading, still = _painted([tick(0), tick(2)]), _painted([tick(2)])
    pictures = [fading, still, still, still]
    monkeypatch.setattr(macbackend, "wait_until", lambda f, timeout, interval=0.1: f() or f())
    monkeypatch.setattr(backend, "_resolution", lambda: WindowRect(36 + left, 40 + middle - 14, 36 + left + 240, 40 + middle + 14))
    monkeypatch.setattr(backend, "_overlay", lambda: SimpleNamespace(window_id=1))
    monkeypatch.setattr(backend, "_picture", lambda window: pictures.pop(0))
    backend._choose(0, 2, 3)
    assert clicks == [(left + 120, middle), (left - 40, middle)]  # opened, and closed beside it: nothing was picked


def test_a_silent_export_clicks_only_what_studio_does_not_have_yet(gui, monkeypatch):
    backend, _clicks = gui
    settings = {"key_export_pano_resolution": "12", "key_export_pano_frameRate": "5", "key_export_pano_bitrate": "2",
                "key_export_pano_compose_range": "1", "key_export_pano_color_depth_checked": "true"}
    monkeypatch.setattr(studio, "read_setting", settings.get)
    chosen = []
    monkeypatch.setattr(backend, "_choose", lambda offset, item, visible: chosen.append((offset, item)))
    monkeypatch.setattr(backend, "_set_switches", lambda preset: chosen.append("switches"))
    backend._choose_options("panorama")
    assert len(chosen) == 5  # with the real mouse everything is set
    monkeypatch.setenv(macos.INPUT_MODE_ENV, "message")
    chosen.clear()
    backend._choose_options("panorama")
    assert chosen == []
    backend._choose_options("panorama-8k")
    assert chosen == [(0, 2)]  # 8K instead of 6K
    settings["key_export_pano_color_depth_checked"] = "false"
    chosen.clear()
    backend._choose_options("panorama")
    assert chosen == ["switches"]


def test_mcp_runs_studio_silently_by_default():
    schema = next(tool for tool in mcp_server.TOOLS if tool.name == "export").input_schema["properties"]["headless"]
    assert schema["default"] is True and "virtual display" in schema["description"]


def test_eight_bit_material_has_its_own_preset_here(tmp_path, monkeypatch, capsys):
    from test_media import panorama_probe
    from dji_studio_cli import AVC_PRESET, HEVC8_PRESET, media
    assert cli.main(["export", "5", "-o", str(tmp_path / "x.mp4"), "--preset", AVC_PRESET, "--json"]) == EXIT_INPUT
    assert HEVC8_PRESET in json.loads(capsys.readouterr().out)["error"]["message"]
    data = panorama_probe()
    data["streams"][0].update(width=3840, height=2160, profile="Main", pix_fmt="yuv420p")
    output = tmp_path / "a.mp4"
    output.write_bytes(b"x")
    monkeypatch.setattr(media, "probe", lambda *a, **k: data)
    monkeypatch.setattr(media, "full_decode", lambda path, timeout: None)
    assert media.validate_output(output, 16.2, HEVC8_PRESET)["video"]["codec"] == "hevc"
    with pytest.raises(CliError):
        media.validate_output(output, 16.2)  # the default preset promises 10 bits


def test_picture_is_saved_as_a_readable_png(tmp_path):
    path = tmp_path / "a.png"
    _painted([((0, 0, 2, 2), (242, 36, 67))], 4, 3).save_png(path)
    listed = subprocess.run(["/usr/bin/sips", "-g", "pixelWidth", "-g", "pixelHeight", str(path)], capture_output=True, text=True)
    assert "pixelWidth: 4" in listed.stdout and "pixelHeight: 3" in listed.stdout


# This Mac's state never fails for the wrong reason ------------------------------------

def test_what_blocks_studio_is_named(monkeypatch):
    install, tools = {"supported": True}, {"ffmpeg": True, "ffprobe": True}
    screen = {"verified": False, "fits": False, "interactive": True, "permissions": {"accessibility": False, "screen_recording": True}}
    monkeypatch.setattr(macos, "responsible_app", lambda: "/Applications/Some Client.app")
    shown = studio.native_blockers(install, screen=screen, tools=tools, require_interactive=True)
    assert [item["code"] for item in shown] == ["permission_missing", "desktop_incompatible"]
    assert shown[0]["permissions"] == ["accessibility"] and "Some Client" in shown[0]["message"]
    assert "Privacy_Accessibility" in shown[0]["message"] and "Privacy_ScreenCapture" not in shown[0]["message"]
    screen["permissions"]["accessibility"] = True  # --headless brings its own display
    assert studio.native_blockers(install, screen=screen, tools=tools) == []


def test_permissions_are_asked_for_only_when_missing(monkeypatch):
    asked, granted = [], {"accessibility": True, "screen_recording": True}
    monkeypatch.setattr(macos, "permissions", lambda: granted)
    monkeypatch.setattr(macos, "_ask_accessibility", lambda prompt: asked.append("accessibility"))
    monkeypatch.setattr(macos, "_CGRequestScreenCaptureAccess", lambda: asked.append("screen_recording"))
    macos.request_permissions()
    assert asked == []
    granted.update(accessibility=False)
    macos.request_permissions()
    assert asked == ["accessibility"]


def test_asking_without_a_prompt_agrees_with_the_plain_check():
    assert macos._ask_accessibility(False) == macos._AXIsProcessTrusted()  # the real call, which shows nothing
    assert macos.responsible_app()


def test_accessibility_for_studio_alone_is_not_enough(monkeypatch):
    """macOS 27 then says "trusted", but the file panels stay closed to this process."""
    refused = []
    monkeypatch.setattr(macos, "_AXIsProcessTrusted", lambda: True)
    monkeypatch.setattr(macos, "_CGPreflightScreenCaptureAccess", lambda: True)
    monkeypatch.setattr(macos, "_pids_of", lambda name: [7])
    monkeypatch.setattr(macos, "_AXUIElementCopyAttributeValue", lambda *a: refused[0])
    install, tools = {"supported": True}, {"ffmpeg": True, "ffprobe": True}

    def blockers(**mode):
        limited = macos.accessibility_limited()
        screen = {"verified": True, "fits": True, "interactive": True, "permissions": macos.permissions(),
                  "accessibility_limited": limited}
        return [item["code"] for item in studio.native_blockers(install, screen=screen, tools=tools, **mode)]
    refused[:] = [-25211]
    assert blockers(require_interactive=True) == ["permission_limited"] and blockers() == []
    refused[:] = [0]
    assert blockers(require_interactive=True) == blockers() == []


@pytest.fixture
def settings(tmp_path, monkeypatch):
    path = tmp_path / "setting.ini"
    path.write_text("[General]\nblob=\"{\\\"a\\\":1}\"\nkey_export_folder=/gone\nkey_export_pano_folder=/gone\nlast=1\n", encoding="utf-8")
    monkeypatch.setattr(studio, "app_paths", lambda: {"settings": path})
    return path


@pytest.mark.parametrize("name", ["staging", "目标 文件夹", "a, b; c=d"])
def test_studio_starts_with_the_export_folder(settings, tmp_path, name):
    folder, before = tmp_path / name, settings.read_text(encoding="utf-8")
    assert studio.preset_export_folder(folder) and folder.is_dir()
    assert all(studio.export_folder(key) == str(folder) for key in studio.EXPORT_FOLDERS)
    kept = lambda text: [line for line in text.splitlines() if "folder" not in line]
    assert kept(settings.read_text(encoding="utf-8")) == kept(before)
    assert [item.name for item in tmp_path.glob("setting.ini*")] == ["setting.ini"]


def test_a_folder_the_settings_cannot_name_is_left_to_the_dialog(settings, tmp_path):
    before = settings.read_bytes()
    assert not studio.preset_export_folder(tmp_path / 'a"b')
    settings.write_text("[General]\n", encoding="utf-8")
    assert not studio.preset_export_folder(tmp_path / "x") and settings.read_text(encoding="utf-8") == "[General]\n"
    assert before != settings.read_bytes()


def test_the_settings_of_a_running_studio_are_not_touched(monkeypatch, tmp_path):
    backend = macbackend.MacStudioBackend.__new__(macbackend.MacStudioBackend)
    backend.install, backend.export_folder, preset = {"install_dir": "/x.app"}, tmp_path, []
    monkeypatch.setattr(studio, "preset_export_folder", preset.append)
    monkeypatch.setattr(macbackend.subprocess, "run", lambda *a, **k: None)
    monkeypatch.setattr(macos, "studio_pids", lambda: [1])
    backend._launch_worker()
    assert preset == []
    monkeypatch.setattr(macos, "studio_pids", lambda: [])
    backend._launch_worker()
    assert preset == [tmp_path]


def test_a_silent_studio_restarts_for_another_folder_but_not_while_it_encodes(settings, tmp_path, monkeypatch):
    backend, closed, encoding = macbackend.MacStudioBackend.__new__(macbackend.MacStudioBackend), [], []
    backend.export_folder = tmp_path / "next"
    monkeypatch.setattr(macos, "studio_pids", lambda: [1])
    monkeypatch.setattr(macos, "quit_studio", closed.append)
    monkeypatch.setattr(studio, "query_database", lambda *a: encoding)
    backend._restart_for_folder()
    assert not closed  # with the real mouse it may be the user's
    monkeypatch.setenv(macos.INPUT_MODE_ENV, "message")
    encoding.append({"id": 1})
    backend._restart_for_folder()
    assert not closed
    encoding.clear()
    backend._restart_for_folder()
    assert len(closed) == 1
    studio.preset_export_folder(backend.export_folder)
    backend._restart_for_folder()
    assert len(closed) == 1


def test_a_timeline_that_ends_out_of_sight_is_zoomed_out(gui, monkeypatch):
    """Studio shows no playhead there, which is not a keyboard that belongs to something else."""
    backend, clicks = gui
    state = {"end": 1284, "at": 84, "keys": True}

    def press(key):
        if state["keys"]:
            state.update(at={"home": 84, "end": state["end"]}.get(key, state["at"]), end=704 if key == "-" else state["end"])
    monkeypatch.setattr(backend, "_press", press)
    monkeypatch.setattr(backend, "_playhead", lambda: state["at"] if state["at"] < 1261 else None)
    assert backend._timeline_end() == 704 and not clicks
    state.update(keys=False, at=300)  # now it does belong to something else, until the timeline is clicked
    monkeypatch.setattr(macos, "click", lambda x, y: clicks.append((x, y)) or state.update(keys=True))
    assert backend._timeline_end() == 704 and len(clicks) == 1


def test_a_card_is_selected_by_itself_before_it_is_dragged(gui, monkeypatch):
    backend, clicks = gui
    card, done = SimpleNamespace(rect=WindowRect(236, 200, 296, 260), title="a"), []
    monkeypatch.setattr(backend, "_activate", lambda hwnd: None)
    monkeypatch.setattr(macos, "drag_slow", lambda *points: done.append(len(clicks)))
    backend._append(1, card, first=True)
    backend._append(1, card, first=True, alone=False)
    assert done == [0, 1] and clicks == [(230, 178)]


def test_a_partly_failed_batch_leaves_studio_only_while_it_encodes(monkeypatch):
    rows = []
    monkeypatch.setattr(studio, "query_database", lambda *a: rows)
    assert not cli._still_encoding(cli.EXIT_PARTIAL) and not cli._still_encoding(EXIT_OK)
    assert cli._still_encoding(cli.EXIT_TIMEOUT)
    rows.append({"id": 1})
    assert cli._still_encoding(cli.EXIT_PARTIAL) and not cli._still_encoding(EXIT_OK)


def test_a_file_is_handed_to_studio_and_the_panel_is_only_the_fallback(gui, monkeypatch):
    backend, _clicks = gui
    backend.install = {"install_dir": "/Applications/DJI Studio.app"}
    opened, panels, shown = [], [], [[], ["card"], ["card"]]
    monkeypatch.setattr(backend, "_activate", lambda hwnd: None)
    monkeypatch.setattr(backend, "_cards", lambda name: shown.pop(0) if len(shown) > 1 else shown[0])
    monkeypatch.setattr(macbackend.subprocess, "run", lambda command, **k: opened.append(command))
    monkeypatch.setattr(backend, "_choose_in_panel", lambda path, what: panels.append(path) or shown.__setitem__(slice(None), [["late"]]))
    monkeypatch.setattr(backend, "_refuse_system_prompt", lambda: None)
    backend._hand_over([Path("/a.mp4"), Path("/b c.mp4"), Path("/a.mp4")])
    assert opened[0][-2:] == ["/a.mp4", "/b c.mp4"] and "-g" in opened[0] and len(opened) == 1
    assert backend._import(1, Path("/a.mp4"), lambda limit: limit) == "card" and not panels
    shown[:] = [[]]
    assert backend._import(1, Path("/a.mp4"), lambda limit: 0.01) == "late" and panels == [Path("/a.mp4")]


def test_studio_is_not_released_while_it_is_told_something(monkeypatch):
    released, told = [], []
    monkeypatch.setattr(macos, "studio_pids", lambda: [os.getpid()])
    monkeypatch.setattr(macos, "_CFRelease", released.append)
    monkeypatch.setattr(macos, "_AXUIElementSetAttributeValue",
                        lambda reference, *a: told.append(reference not in released) or 0)
    macos.show_studio(False)
    assert told == [True] and released


def test_an_interface_macos_no_longer_has_fails_only_when_used():
    gone = macos._declare(macos._cg, "CGNoSuchFunction", None)
    also_gone = macos._declare(macos._load("NoSuchFramework"), "Anything", None)
    for function, name in ((gone, "CGNoSuchFunction"), (also_gone, "Anything")):
        with pytest.raises(CliError) as exc:
            function(1, 2)
        assert exc.value.error_code == "macos_interface_missing" and name in exc.value.message


def test_a_silent_studio_is_recognised_in_any_language(monkeypatch):
    monkeypatch.setattr(macos, "front_pid", lambda: 0)
    monkeypatch.setattr(macos, "studio_pids", lambda: [os.getpid()])
    monkeypatch.setenv("LC_ALL", "zh_CN.UTF-8")
    macos.remember_silent_studio()
    monkeypatch.delenv("LC_ALL")
    monkeypatch.delenv("LANG", raising=False)
    assert macos.silent_studio(os.getpid())


def test_the_screen_stays_on_only_while_studio_is_driven():
    def held() -> str:
        listed = subprocess.run(["/usr/bin/pmset", "-g", "assertions"], capture_output=True, text=True).stdout
        return "\n".join(line for line in listed.splitlines() if f"pid {os.getpid()}(" in line)
    with macos.keep_awake():
        assert "PreventUserIdleSystemSleep" in held() and "DisplaySleep" not in held()
        with cli.hold_studio() as free:
            assert free and "PreventUserIdleDisplaySleep" in held()
        assert "DisplaySleep" not in held()
    assert not held()


def test_lock_files_do_not_pile_up_and_still_exclude():
    directory = macos._lock_directory()
    with macos.exclusive("spec-1"):
        assert [path.name for path in directory.glob("*spec-1")]
    assert not list(directory.glob("*spec-1"))


def test_a_lock_on_a_file_that_was_just_removed_does_not_count(monkeypatch):
    """The last owner removes the file between this process opening and locking it."""
    path, lock, calls = macos._lock_directory() / "removed", macos.fcntl.flock, []

    def flock(descriptor, how):
        if not calls:
            os.unlink(path)
        calls.append(descriptor)
        lock(descriptor, how)
    monkeypatch.setattr(macos.fcntl, "flock", flock)
    path.parent.mkdir(parents=True, exist_ok=True)
    mine = macos._lock_file(path)
    try:
        assert len(calls) == 2 and macos._lock_file(path) is None  # it holds the file everybody else sees
    finally:
        os.close(mine)


def test_what_macos_leaves_on_a_card_is_not_footage(tmp_path, monkeypatch, capsys):
    card, out = tmp_path / "card", tmp_path / "out"
    for name in ("DCIM/a.OSV", "DCIM/._a.OSV", ".Trashes/501/old.OSV", "DCIM/b.mp4"):
        (card / name).parent.mkdir(parents=True, exist_ok=True)
        (card / name).write_bytes(b"x")
    started = []
    monkeypatch.setattr(cli, "find_dji_window", lambda: None)
    monkeypatch.setattr(cli, "_close_test_studio", lambda *a: True)
    monkeypatch.setattr(cli.subprocess, "run", lambda command, **k: started.append(Path(command[4]).relative_to(card)) or
                        subprocess.CompletedProcess(command, 0, '{"status": "success"}', ""))
    args = SimpleNamespace(json=True, resume=False, preset="panorama", timeout=9, range=None)
    assert cli._run_raw_batch(card, out, args) == EXIT_OK
    assert started == [Path("DCIM/a.OSV"), Path("DCIM/b.mp4")]
    (card / "DCIM" / "A.mov").write_bytes(b"x")  # would be written over a.mp4 on a usual macOS volume
    capsys.readouterr()
    assert cli._run_raw_batch(card, out, args) == EXIT_INPUT
    assert json.loads(capsys.readouterr().out.splitlines()[0])["error"]["code"] == "batch_output_conflict"


def test_ffmpeg_is_told_where_homebrew_keeps_vulkan(monkeypatch):
    monkeypatch.delenv("DYLD_FALLBACK_LIBRARY_PATH", raising=False)
    folders = host.vulkan_environment()["DYLD_FALLBACK_LIBRARY_PATH"].split(":")
    assert {"/usr/lib", "/usr/local/lib", "/opt/homebrew/lib"} <= set(folders)
    monkeypatch.setenv("DYLD_FALLBACK_LIBRARY_PATH", "/mine")
    assert host.vulkan_environment()["DYLD_FALLBACK_LIBRARY_PATH"].startswith("/mine:")


def test_a_gpu_that_cannot_take_a_picture_is_not_used(monkeypatch):
    listing = "[Vulkan @ 0a] GPU listing:\n[Vulkan @ 0a]     0: Apple M6 (integrated) (0x1b0303f0)\n"
    monkeypatch.setattr(ffstage.subprocess, "run", lambda command, **k: subprocess.CompletedProcess(
        command, 1 if "-vf" in command else 0, "", listing))
    assert ffstage.vulkan_device.__wrapped__() is None


def test_the_launcher_finds_a_recent_python(tmp_path):
    launcher = Path(__file__).parents[1] / "dji-studio"

    def python(folder: str, name: str, works: bool) -> Path:
        path = tmp_path / folder / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(f'#!/bin/sh\n{f"""exec "{sys.executable}" "$@" """ if works else "exit 1"}\n')
        path.chmod(0o755)
        return path

    def run(path: str, **env):
        return subprocess.run([launcher, "--version"], capture_output=True, text=True, timeout=60,
                              env={"PATH": path, "HOME": str(tmp_path), **env})
    python("bin", "python3", False)
    python("bin", "python3.12", True)
    result = run(f"{tmp_path / 'bin'}:/usr/bin:/bin")
    assert result.returncode == 0 and result.stdout.startswith("dji-studio "), result.stderr
    # An explicit choice is never replaced by another Python.
    refused = run(f"{tmp_path / 'bin'}:/usr/bin:/bin", DJI_STUDIO_PYTHON=str(tmp_path / "bin" / "python3"))
    assert refused.returncode == 3 and "DJI_STUDIO_PYTHON" in refused.stderr


def test_png_colours_and_rows_are_in_order(tmp_path):
    import struct
    import zlib
    picture = macos.Picture(2, 2, bytes([1, 2, 3, 255, 4, 5, 6, 255, 7, 8, 9, 255, 10, 11, 12, 255]))
    picture.save_png(tmp_path / "a.png")
    data, at, body = (tmp_path / "a.png").read_bytes(), 8, b""
    while at < len(data):
        size, kind = struct.unpack(">I4s", data[at:at + 8])
        body += data[at + 8:at + 8 + size] if kind == b"IDAT" else b""
        at += 12 + size
    assert zlib.decompress(body) == bytes([0, 1, 2, 3, 4, 5, 6, 0, 7, 8, 9, 10, 11, 12])


def test_scrolling_is_measured_as_the_plain_comparison_would():
    import random
    rng = random.Random(4)
    width, height = 1280, 720
    base = bytes(rng.randrange(256) for _ in range(width * 4))
    rows = [base[(at := rng.randrange(width) * 4):] + base[:at] for _ in range(height + 200)]
    noisy = lambda data: bytes(value ^ (index % 4099 == 0) for index, value in enumerate(data))
    before = macos.Picture(width, height, b"".join(rows[:height]))
    for shift in (0, 1, 53, 167):
        after = macos.Picture(width, height, noisy(b"".join(rows[shift:shift + height])))
        assert macbackend.MacStudioBackend._scrolled(before, after) == shift
    flat = macos.Picture(width, height, bytes(width * height * 4))
    assert macbackend.MacStudioBackend._scrolled(flat, flat) == 0
