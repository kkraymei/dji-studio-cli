"""Regression tests for the P9 reliability fixes.

1. Synthetic input is never sent when DJI Studio does not own the foreground.
2. Drafts are opened from their real recent-card position and verified.
3. A validation failure can be resumed without a dead end or resubmission.
4. A corrupt ledger stops the job instead of being silently emptied.
5. Validation budgets scale with duration and count decoded frames once.
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import windows_only
from dji_studio_cli import DEFAULT_PRESET, backend, cli, core, media, studio
from dji_studio_cli.host import desktop as windows
from dji_studio_cli.errors import CliError, EXIT_INPUT, EXIT_OK, EXIT_TIMEOUT, EXIT_UNSUPPORTED, EXIT_VALIDATION
from dji_studio_cli.models import DraftInfo, JobResult, NativeTask


def draft(tmp_path: Path, draft_id: int = 5) -> DraftInfo:
    root = tmp_path / f"draft{draft_id}"
    root.mkdir(exist_ok=True)
    return DraftInfo(draft_id, f"d{draft_id}", str(root), str(root / "a.proj"), f"fp{draft_id}",
                     True, 0, 90000, ["a.mp4"], timeline_ticks=90000)


# 1. Foreground guard ---------------------------------------------------------

@windows_only
def test_keys_are_not_sent_to_another_application(monkeypatch):
    sent = []
    monkeypatch.setattr(windows.user32, "keybd_event", lambda *a: sent.append(a), raising=False)
    monkeypatch.setattr(windows, "window_pid", lambda hwnd: 4242)
    monkeypatch.setattr(windows, "input_desktop_available", lambda: True)
    windows.set_input_target(1)
    try:
        monkeypatch.setattr(windows, "foreground_pid", lambda: 999)  # e.g. the user's editor
        with pytest.raises(CliError) as exc:
            windows.press("alt+f4")
        assert exc.value.error_code == "focus_lost" and sent == []
        with pytest.raises(CliError):
            windows.paste_text("secret")
        monkeypatch.setattr(windows, "foreground_pid", lambda: 4242)
        windows.press("i")
        assert len(sent) == 2
        monkeypatch.setattr(windows, "input_desktop_available", lambda: False)
        with pytest.raises(CliError) as exc:
            windows.press("i")
        assert exc.value.error_code == "desktop_locked"
    finally:
        windows.set_input_target(None)


@windows_only
def test_backend_stops_before_input_when_focus_cannot_be_taken(monkeypatch):
    gui = backend.StudioGuiBackend.__new__(backend.StudioGuiBackend)
    monkeypatch.setattr(backend, "input_desktop_available", lambda: True)
    monkeypatch.setattr(backend, "activate_window", lambda hwnd: False)
    monkeypatch.setattr(backend, "set_input_target", lambda hwnd: None)
    with pytest.raises(CliError) as exc:
        gui._activate(123)
    assert exc.value.error_code == "focus_lost" and exc.value.exit_code == EXIT_UNSUPPORTED


@windows_only
def test_closing_studio_posts_a_window_message_and_sends_no_keys(monkeypatch):
    windows_seen = [(7, backend.BASE), None]
    closed = []
    monkeypatch.setattr(cli, "find_dji_window", lambda: windows_seen.pop(0) if windows_seen else None)
    monkeypatch.setattr(cli, "close_window", lambda hwnd: closed.append(hwnd) or True)
    monkeypatch.setattr(cli.time, "sleep", lambda s: None)
    monkeypatch.setattr(windows, "press", lambda *a, **k: pytest.fail("no keyboard input when closing"))
    assert cli._close_test_studio() is True and closed == [7]


# 2. Opening the requested draft ---------------------------------------------

def test_recent_card_grid_matches_recent_draft_view_layout():
    assert backend._recent_card(0, backend.BASE) == (1010, 850)  # physically verified card
    assert backend._recent_card(1, backend.BASE) == (1390, 850)
    assert backend._recent_card(7, backend.BASE) == (1010, 1345)  # 7 columns at the verified width
    with pytest.raises(CliError) as exc:
        backend._recent_card(14, backend.BASE)
    assert exc.value.error_code == "recent_draft_not_visible"


@pytest.fixture
def gui(monkeypatch, tmp_path):
    state = {"active": [], "clicks": [], "order": [5, 7, 9], "opens": None}
    g = backend.StudioGuiBackend.__new__(backend.StudioGuiBackend)
    g.install = {"worker": __file__}
    g.launch_timeout = 1
    monkeypatch.setattr(backend, "find_dji_window", lambda: (1, backend.BASE))
    monkeypatch.setattr(backend, "window_process_path", lambda hwnd: __file__)
    monkeypatch.setattr(g, "_activate", lambda hwnd: None)
    monkeypatch.setattr(backend.time, "sleep", lambda s: None)
    monkeypatch.setattr(backend, "wait_until", lambda f, timeout, interval=0.1: f())
    monkeypatch.setattr(studio, "active_draft_ids", lambda: list(state["active"]))
    monkeypatch.setattr(studio, "query_database", lambda sql, *a: [{"id": i} for i in state["order"]])

    def fake_click(x, y):
        state["clicks"].append((x, y))
        index = round((x - backend._recent_card(0, backend.BASE)[0]) / 380)
        state["active"] = [state["opens"] if state["opens"] is not None else state["order"][index]]

    monkeypatch.setattr(backend, "click", fake_click)
    return g, state


@windows_only
def test_draft_is_opened_from_its_own_card_not_the_first(gui, tmp_path):
    g, state = gui
    g.ensure_draft_open(draft(tmp_path, 7))
    assert state["clicks"] == [(1390, 850)] and state["active"] == [7]


@windows_only
def test_wrong_opened_draft_is_reported_and_not_exported(gui, tmp_path):
    g, state = gui
    state["opens"] = 5
    with pytest.raises(CliError) as exc:
        g.ensure_draft_open(draft(tmp_path, 9))
    assert exc.value.error_code == "wrong_draft_opened" and exc.value.details["opened"] == [5]


@windows_only
def test_several_open_tabs_are_refused_even_if_target_is_one(gui, tmp_path):
    g, state = gui
    state["active"] = [5, 7]
    with pytest.raises(CliError) as exc:
        g.ensure_draft_open(draft(tmp_path, 7))
    assert exc.value.error_code == "another_draft_active" and state["clicks"] == []


class GuiBatchBackend:
    name = "dji-studio-gui"
    version = "1.0.0.25947"

    def __init__(self, active, statuses):
        self.active, self.statuses, self.calls = active, statuses, []


def _run_manifest(monkeypatch, tmp_path, specs_drafts, statuses, open_before):
    active = list(open_before)
    events = []
    monkeypatch.setattr(studio, "active_draft_ids", lambda: list(active))
    monkeypatch.setattr(cli, "find_dji_window", lambda: (1, backend.BASE) if active is not None else None)

    def close():
        events.append(("close", list(active)))
        active.clear()
        return True

    monkeypatch.setattr(cli, "_close_test_studio", close)
    status_iter = iter(statuses)

    def fake_execute(spec, *a, **k):
        if active and active != [spec.metadata["draft_id"]]:
            events.append(("refused", spec.metadata["draft_id"]))
            return JobResult(spec.job_id, "failed", spec.input, spec.output, "dji-studio-gui", "v", 0,
                             {"code": "another_draft_active"}), EXIT_UNSUPPORTED
        active[:] = [spec.metadata["draft_id"]]
        events.append(("export", spec.metadata["draft_id"]))
        status = next(status_iter)
        return JobResult(spec.job_id, status, spec.input, spec.output, "dji-studio-gui", "v", 0), \
            EXIT_TIMEOUT if status == "timeout" else EXIT_OK

    monkeypatch.setattr(cli, "execute_job", fake_execute)
    items = []
    for index, draft_id in enumerate(specs_drafts):
        spec = core.prepare_job(draft(tmp_path, draft_id), tmp_path / f"o{index}.mp4", "dji-studio-gui", "v")
        items.append((spec, None))
    backend_obj = SimpleNamespace(name="dji-studio-gui", version="v")
    cli.run_batch_specs(items, backend_obj, core.Ledger(tmp_path), 5, False, lambda obj: None)
    return events


def test_manifest_batch_switches_between_drafts_it_opened(monkeypatch, tmp_path):
    events = _run_manifest(monkeypatch, tmp_path, [5, 7, 7, 9], ["success"] * 4, [])
    assert events == [("export", 5), ("close", [5]), ("export", 7), ("export", 7), ("close", [7]), ("export", 9)]


def test_manifest_batch_never_closes_a_draft_the_user_had_open(monkeypatch, tmp_path):
    events = _run_manifest(monkeypatch, tmp_path, [5, 7], ["success"], [5])
    assert events == [("export", 5), ("refused", 7)]


def test_manifest_batch_never_closes_studio_while_an_export_may_run(monkeypatch, tmp_path):
    events = _run_manifest(monkeypatch, tmp_path, [5, 7], ["timeout"], [])
    assert events == [("export", 5), ("refused", 7)]


# 3. Validation failure is resumable -----------------------------------------

class QueueBackend:
    name = "fake"
    version = "v"

    def __init__(self):
        self.exports = 0

    def export(self, spec, deadline, target_range=None):
        self.exports += 1
        Path(spec.staging_path).write_bytes(b"encoded")
        return NativeTask(41, 2, spec.staging_path, export_id="e41")

    def wait_existing(self, spec, deadline):
        row = spec.metadata["native_row"]
        assert row["id"] == 41
        return NativeTask(41, 2, spec.staging_path, export_id="e41")


def test_validation_failure_resumes_by_revalidating_the_same_task(tmp_path):
    gui = QueueBackend()
    spec = core.prepare_job(draft(tmp_path), tmp_path / "out.mp4", gui.name, gui.version)

    def timeout_validator(path, duration, preset):
        raise CliError(EXIT_VALIDATION, "decode_timeout", "Full decode exceeded 120s")

    result, code = core.execute_job(spec, gui, core.Ledger(tmp_path), validator=timeout_validator)
    assert code == EXIT_VALIDATION and core.Ledger(tmp_path).get(spec.job_id)["status"] == "validation_failed"

    spec = core.prepare_job(draft(tmp_path), tmp_path / "out.mp4", gui.name, gui.version, allow_existing=True)
    result, code = core.execute_job(spec, gui, core.Ledger(tmp_path), resume=True,
                                    validator=lambda p, d, preset: {"sha256": media.sha256_file(p)})
    assert code == EXIT_OK and result.status == "success"
    assert gui.exports == 1 and (tmp_path / "out.mp4").read_bytes() == b"encoded"
    entry = core.Ledger(tmp_path).get(spec.job_id)
    assert entry["status"] == "success" and entry["native_id"] == 41 and entry["reconciled"] is True


def test_real_media_mismatch_still_fails_on_resume_without_resubmission(tmp_path):
    gui = QueueBackend()
    spec = core.prepare_job(draft(tmp_path), tmp_path / "out.mp4", gui.name, gui.version)

    def mismatch(path, duration, preset):
        raise CliError(EXIT_VALIDATION, "media_mismatch", "width: expected 3840, got 1920")

    core.execute_job(spec, gui, core.Ledger(tmp_path), validator=mismatch)
    spec = core.prepare_job(draft(tmp_path), tmp_path / "out.mp4", gui.name, gui.version, allow_existing=True)
    result, code = core.execute_job(spec, gui, core.Ledger(tmp_path), resume=True, validator=mismatch)
    assert code == EXIT_VALIDATION and result.error["code"] == "media_mismatch"
    assert gui.exports == 1 and not (tmp_path / "out.mp4").exists()


# 4. Corrupt ledger ------------------------------------------------------------

@pytest.mark.parametrize("content", ["{broken", "[]", '{"jobs": {"x": 3}}'])
def test_corrupt_ledger_is_not_silently_replaced(tmp_path, content):
    path = tmp_path / ".dji-studio-cli" / "ledger.json"
    path.parent.mkdir()
    path.write_text(content, encoding="utf-8")
    with pytest.raises(CliError) as exc:
        core.Ledger(tmp_path)
    assert exc.value.error_code == "ledger_corrupt" and exc.value.exit_code == EXIT_INPUT
    assert path.read_text(encoding="utf-8") == content


def test_export_reports_corrupt_ledger_as_json(tmp_path, monkeypatch, capsys):
    ledger = tmp_path / ".dji-studio-cli" / "ledger.json"
    ledger.parent.mkdir()
    ledger.write_text("{broken", encoding="utf-8")
    monkeypatch.setattr(cli, "_build_backend", lambda: SimpleNamespace(name="dji-studio-gui", version="v"))
    monkeypatch.setattr(studio, "read_draft", lambda value: draft(tmp_path))
    code = cli.main(["export", "5", "--output", str(tmp_path / "out.mp4"), "--json"])
    payload = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert code == EXIT_INPUT and payload["error"]["code"] == "ledger_corrupt"


# 5. Validation time budget and decoded frame count ----------------------------

def test_decode_budget_covers_long_exports_with_measured_headroom():
    assert media.decode_timeout(3) >= 120
    # Measured worst case: 8K60 decodes at 2.31 s per second of video.
    for seconds in (60, 403, 1800):
        assert media.decode_timeout(seconds) >= 2.31 * seconds * 2.5


def test_decoded_frame_count_mismatch_is_rejected(tmp_path, monkeypatch):
    from test_media import panorama_probe
    output = tmp_path / "p.mp4"
    output.write_bytes(b"x")
    budget = {}
    monkeypatch.setattr(media, "probe", lambda *a, **k: panorama_probe())
    monkeypatch.setattr(media, "full_decode", lambda p, timeout: budget.setdefault("t", timeout) and 960)
    with pytest.raises(CliError) as exc:
        media.validate_output(output, 16.2, "panorama")
    assert "decoded_frame_count" in exc.value.message and budget["t"] == media.decode_timeout(16.2)


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg required")
def test_full_decode_counts_frames_with_real_ffmpeg(tmp_path):
    clip = tmp_path / "clip.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=60:duration=0.5",
                    "-f", "lavfi", "-i", "sine=duration=0.5", "-shortest", "-c:v", "libx264", "-c:a", "aac", str(clip)],
                   check=True)
    assert media.full_decode(clip, timeout=60) == 30
    clip.write_bytes(clip.read_bytes()[: clip.stat().st_size // 2])
    with pytest.raises(CliError) as exc:
        media.full_decode(clip, timeout=60)
    assert exc.value.error_code == "decode_failed"
