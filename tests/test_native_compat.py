"""Studio release history must never decide native eligibility."""
import json

import pytest

from dji_studio_cli import backend, cli, studio, workflow
from dji_studio_cli.errors import CliError


@pytest.fixture
def host(tmp_path, monkeypatch):
    worker = tmp_path / "DJI Studio.exe"
    worker.write_bytes(b"test fixture")
    install = {"worker": str(worker), "worker_sha256": "mock", "version": "99.10.0.12345"}
    monkeypatch.setattr(studio, "_windows_install" if studio.IS_WINDOWS else "_mac_install", lambda: install.copy())
    monkeypatch.setattr(studio.desktop, "desktop_report", lambda: {"verified": True, "interactive": True})
    monkeypatch.setattr(studio.media, "find_tool", lambda name: name)
    return install


@pytest.mark.parametrize("version", ["1.2.50.36840", "99.10.0.12345", studio.SUPPORTED_STUDIO_VERSION])
def test_native_plan_and_backend_ignore_release_history(host, tmp_path, monkeypatch, version):
    host["version"] = version
    assert studio.find_install()["version_verified"] == (version == studio.SUPPORTED_STUDIO_VERSION)
    assert backend.StudioGuiBackend().version == version
    monkeypatch.setattr(workflow, "_file_duration", lambda *_: 5.0)
    (tmp_path / "raw.OSV").write_bytes(b"mock")
    spec = tmp_path / "spec.json"
    spec.write_text(json.dumps({"spec_version": 1, "backend": "native", "output_dir": "out",
        "clips": [{"id": "a", "source": "raw.OSV", "dji": {"preset": "panorama"}}]}))
    assert workflow.build_plan(spec)["status"] == "ready"
    assert workflow.apply_needs_hidden_desktop(str(spec))
    assert not (tmp_path / "out").exists()


def test_known_version_still_requires_worker_layout_and_tools(host, monkeypatch):
    host.update(version=studio.SUPPORTED_STUDIO_VERSION, worker=None, worker_sha256=None)
    with pytest.raises(CliError, match="worker"):
        backend.StudioGuiBackend()
    blockers = studio.native_blockers(studio.find_install(), screen={"verified": False, "interactive": False},
                                      tools={"ffmpeg": True, "ffprobe": False}, require_interactive=True)
    assert [b["code"] for b in blockers] == ["studio_missing", "desktop_incompatible", "desktop_locked", "ffprobe_missing"]


def test_doctor_separates_build_history_from_readiness(host, monkeypatch, capsys):
    monkeypatch.setattr(cli, "desktop_report", studio.desktop.desktop_report)
    monkeypatch.setattr(cli, "find_dji_window", lambda: None)
    monkeypatch.setattr(cli, "studio_windows_by_desktop", lambda: {})
    monkeypatch.setattr(studio, "discover_drafts", lambda: [])
    monkeypatch.setattr(studio, "environment_summary", lambda: {})
    monkeypatch.setattr(cli.media, "tool_version", lambda _: "available")
    assert cli.main(["doctor", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["headless"]["ready"] and not report["blockers"]
    assert report["warnings"] and not report["backend"]["verified"]
    assert report["capability_contract"]["backends"]["native"]["ready"]


@pytest.mark.skipif(not studio.IS_WINDOWS, reason="Windows editor")
def test_recover_only_the_original_worker_and_layout(host, monkeypatch):
    gui = backend.StudioGuiBackend()
    rect = backend.BASE
    states = iter([None, (2, rect), (3, backend.WindowRect(0, 0, 600, 400)), (4, rect), (5, rect)])
    monkeypatch.setattr(backend, "find_dji_window", lambda: next(states))
    monkeypatch.setattr(backend, "window_pid", lambda h: 9 if h == 2 else 8)
    monkeypatch.setattr(backend, "window_process_path", lambda h: host["worker"])
    monkeypatch.setattr(gui, "_backdrop", lambda h: "blank" if h == 4 else "normal")
    cleared = []
    monkeypatch.setattr(gui, "_clear_dialogs", cleared.append)
    monkeypatch.setattr(backend, "wait_until", lambda fn, **kw: next(filter(bool, (fn() for _ in range(5)))))
    assert gui._editor_after_import(8, rect, 5) == 5
    assert cleared == [5]


@pytest.mark.skipif(not studio.IS_WINDOWS, reason="Windows Qt window enumeration")
def test_video_surface_does_not_hide_editor(monkeypatch):
    rows = [(1, 42, "DJI Studio", "Qt653QWindowIcon", backend.WindowRect(1300, 270, 2883, 1163)),
            (2, 42, "DJI Studio", "Qt653QWindowIcon", backend.BASE),
            (3, 99, "DJI Studio", "Qt653QWindowIcon", backend.WindowRect(0, 0, 3840, 2160))]
    monkeypatch.setattr(studio.desktop, "list_visible_windows", lambda: rows)
    assert studio.desktop.find_dji_window() == (2, backend.BASE)
