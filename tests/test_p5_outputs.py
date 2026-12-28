from __future__ import annotations

from types import SimpleNamespace

from dji_studio_cli import DEFAULT_PRESET, cli
from dji_studio_cli.errors import EXIT_INPUT


def _run_raw_batch_without_gui_or_children(monkeypatch, source, output_dir):
    gui_calls = []
    child_calls = []

    def record_gui_call(name):
        def call(*args, **kwargs):
            gui_calls.append(name)

        return call

    for name in ("find_dji_window", "_close_test_studio", "close_window"):
        monkeypatch.setattr(cli, name, record_gui_call(name))

    def fake_run(command, *args, **kwargs):
        child_calls.append(command)
        return SimpleNamespace(returncode=0, stdout='{"status":"success"}', stderr="")

    def forbid_popen(*args, **kwargs):
        child_calls.append("Popen")
        raise AssertionError("raw batch validation must not start a child process")

    monkeypatch.setattr(cli.subprocess, "run", fake_run)
    monkeypatch.setattr(cli.subprocess, "Popen", forbid_popen)
    args = SimpleNamespace(json=True, preset=DEFAULT_PRESET, timeout=5, resume=False, range=None)
    code = cli._run_raw_batch(source, output_dir, args)
    return code, gui_calls, child_calls


def test_raw_batch_rejects_output_conflict_for_same_stem_and_different_extensions(tmp_path, monkeypatch):
    source = tmp_path / "incoming"
    output_dir = tmp_path / "exports"
    source.mkdir()
    output_dir.mkdir()
    (source / "clip.OSV").write_bytes(b"osv-source")
    (source / "clip.mov").write_bytes(b"mov-source")

    code, gui_calls, child_calls = _run_raw_batch_without_gui_or_children(
        monkeypatch, source, output_dir
    )

    assert code == EXIT_INPUT == 2
    assert gui_calls == []
    assert child_calls == []
    assert list(output_dir.iterdir()) == []


def test_raw_batch_rejects_output_directory_equal_to_source_before_gui(tmp_path, monkeypatch):
    source = tmp_path / "materials"
    source.mkdir()
    (source / "clip.OSV").write_bytes(b"osv-source")
    original_entries = {path.name for path in source.iterdir()}

    code, gui_calls, child_calls = _run_raw_batch_without_gui_or_children(
        monkeypatch, source, source
    )

    assert code == EXIT_INPUT == 2
    assert gui_calls == []
    assert child_calls == []
    assert {path.name for path in source.iterdir()} == original_entries


def test_resume_live_batch_binds_window_draft_and_source(tmp_path, monkeypatch):
    source, output = tmp_path / "source", tmp_path / "out"
    source.mkdir()
    material = source / "a.OSV"
    material.write_bytes(b"original")
    (source / "b.OSV").touch()
    args = SimpleNamespace(json=True, preset=DEFAULT_PRESET, timeout=120, resume=True, range=None)
    backend = SimpleNamespace(name="fake", version="1")
    ledger, jid, _ = cli._raw_identity(material, output / "a.mp4", args.preset, None, backend)
    ledger.put(jid, {"status": "timeout", "batch_window": 99, "batch_source": str(source),
                     "input": str(tmp_path / "22"), "native_row": {"id": 21}})
    calls = []
    monkeypatch.setattr(cli, "_build_backend", lambda: backend)
    monkeypatch.setattr(cli.studio, "app_paths", lambda: {"projects": tmp_path})
    monkeypatch.setattr(cli.studio, "active_draft_ids", lambda: [22])
    monkeypatch.setattr(cli, "_close_test_studio", lambda: calls.append("close"))

    def run(cmd, **kw):
        calls.append(cmd[4])
        return SimpleNamespace(returncode=0, stdout='{"status":"success"}')

    monkeypatch.setattr(cli.subprocess, "run", run)
    monkeypatch.setattr(cli, "find_dji_window", lambda: (98, None))
    assert cli._run_raw_batch(source, output, args) == 3
    assert calls == []
    monkeypatch.setattr(cli, "find_dji_window", lambda: (99, None))
    assert cli._run_raw_batch(source, output, args) == 0
    assert calls == [str(material), "close", str(source / "b.OSV"), "close"]
    material.write_bytes(b"replaced source")
    assert cli._run_raw_batch(source, output, args) == 3


def test_batch_child_crash_keeps_live_window_for_resume(tmp_path, monkeypatch):
    source, output = tmp_path / "source", tmp_path / "out"
    source.mkdir()
    material = source / "a.OSV"
    material.write_bytes(b"original")
    args = SimpleNamespace(json=True, preset=DEFAULT_PRESET, timeout=120, resume=False, range=None)
    backend = SimpleNamespace(name="fake", version="1")
    ledger, jid, _ = cli._raw_identity(material, output / "a.mp4", args.preset, None, backend)
    monkeypatch.setattr(cli, "_build_backend", lambda: backend)
    monkeypatch.setattr(cli.studio, "app_paths", lambda: {"projects": tmp_path})
    monkeypatch.setattr(cli.studio, "active_draft_ids", lambda: [27])
    events = []
    monkeypatch.setattr(cli, "_close_test_studio", lambda: events.append("close"))
    monkeypatch.setattr(cli, "find_dji_window", lambda: (55, None) if "crashed" in events else None)

    def child(cmd, **kw):
        if "--resume" in cmd:
            events.append("resumed")
            return SimpleNamespace(returncode=0, stdout='{"status":"success"}')
        ledger.put(jid, {"status": "running", "input": str(tmp_path / "27")})
        events.append("crashed")
        return SimpleNamespace(returncode=1, stdout="", stderr="")

    monkeypatch.setattr(cli.subprocess, "run", child)
    assert cli._run_raw_batch(source, output, args) != 0
    assert events == ["close", "crashed"]
    args.resume = True
    assert cli._run_raw_batch(source, output, args) == 0
    assert events == ["close", "crashed", "resumed", "close"]
