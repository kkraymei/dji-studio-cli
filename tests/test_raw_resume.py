from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import windows_only
from dji_studio_cli import DEFAULT_PRESET, PANORAMA_PRESET, cli, core, studio
from dji_studio_cli.errors import CliError, EXIT_INPUT, EXIT_OK, EXIT_TIMEOUT
from dji_studio_cli.models import DraftInfo, NativeTask


class FakeRawBackend:
    name = "fake-raw-backend"
    version = "1.0.0-fake"
    result = b"fake-verified-export"
    timeline_ticks = 90000

    def __init__(self, tmp_path: Path):
        self.tmp_path = tmp_path
        self.mode = "success"
        self.create_calls = 0
        self.export_calls = 0
        self.wait_calls = 0
        self.exported_specs = []
        self.waited_specs = []

    def create_draft(self, materials, deadline):
        self.create_calls += 1
        source = Path(materials[0]).resolve()
        root = self.tmp_path / f"fake-draft-{self.create_calls}"
        return DraftInfo(
            draft_id=self.create_calls,
            name=root.name,
            root=str(root),
            project_path=str(root / "fake.proj"),
            fingerprint=f"fake-raw-draft-{self.create_calls}",
            range_enabled=False,
            range_in=0,
            range_out=0,
            fragments=[str(source)],
            studio_version=self.version,
            timeline_ticks=self.timeline_ticks,
        )

    def mark_full_range(self, draft, deadline):
        return replace(draft, range_enabled=True, range_in=0, range_out=self.timeline_ticks)

    def _drive_range(self, draft, start_tick, end_tick):
        return replace(draft, range_enabled=True, range_in=start_tick, range_out=end_tick)

    def _task(self, spec, native_id=41):
        return NativeTask(
            native_id=native_id,
            state=2,
            output_path=spec.staging_path or spec.output,
            export_id="fake-export",
            details={"observed_states": [1, 2]},
        )

    def export(self, spec, deadline, target_range=None):
        self.export_calls += 1
        self.exported_specs.append(spec)
        if self.mode == "timeout":
            raise CliError(
                EXIT_TIMEOUT,
                "fake_export_timeout",
                "simulated raw export timeout",
                staging_path=spec.staging_path,
                native_row={"id": 1, "state": 1},
            )
        staging = Path(spec.staging_path or "")
        staging.parent.mkdir(parents=True, exist_ok=True)
        staging.write_bytes(self.result)
        return self._task(spec)

    def wait_existing(self, spec, deadline, orphan_grace=8.0):
        self.wait_calls += 1
        self.waited_specs.append(spec)
        staging = Path(spec.staging_path or "")
        staging.parent.mkdir(parents=True, exist_ok=True)
        staging.write_bytes(self.result)
        return self._task(spec, native_id=77)


@pytest.fixture
def harness(tmp_path, monkeypatch):
    source = tmp_path / "source.OSV"
    source.write_bytes(b"raw-source-video")
    output = tmp_path / "exports" / "result.mp4"
    backend = FakeRawBackend(tmp_path)
    validation_calls = []

    def fake_validate(path, expected_duration, preset):
        path = Path(path)
        data = path.read_bytes()
        validation_calls.append((path, expected_duration, preset))
        return {
            "sha256": hashlib.sha256(data).hexdigest(),
            "size_bytes": len(data),
            "expected_duration": expected_duration,
            "preset": preset,
        }

    def forbid_read_draft(*args, **kwargs):
        raise AssertionError("raw export must not call studio.read_draft")

    monkeypatch.setattr(cli.media, "validate_output", fake_validate)
    monkeypatch.setattr(studio, "read_draft", forbid_read_draft)
    monkeypatch.setattr(cli, "_build_backend", lambda: backend)
    return SimpleNamespace(
        source=source,
        output=output,
        backend=backend,
        validation_calls=validation_calls,
    )


def run_export(capsys, *, source, output, preset=DEFAULT_PRESET, range_value=None, timeout=5.0, resume=False):
    argv = [
        "export",
        str(source),
        "--output",
        str(output),
        "--preset",
        preset,
        "--timeout",
        str(timeout),
        "--json",
    ]
    if range_value is not None:
        argv.extend(["--range", range_value])
    if resume:
        argv.append("--resume")
    args = cli.build_parser().parse_args(argv)
    code = cli.cmd_export(args)
    lines = capsys.readouterr().out.strip().splitlines()
    payload = json.loads(lines[-1]) if lines else {}
    return code, payload


def test_raw_success_then_same_resume_skips_without_creating_again(harness, capsys):
    code, first = run_export(capsys, source=harness.source, output=harness.output)

    assert code == EXIT_OK
    assert first["status"] == "success"
    assert harness.output.read_bytes() == harness.backend.result
    assert harness.backend.create_calls == 1
    assert harness.backend.export_calls == 1
    assert harness.backend.wait_calls == 0
    assert len(harness.validation_calls) == 1

    code, resumed = run_export(capsys, source=harness.source, output=harness.output, resume=True)

    assert code == EXIT_OK
    assert resumed["status"] == "skipped"
    assert harness.output.read_bytes() == harness.backend.result
    assert harness.backend.create_calls == 1
    assert harness.backend.export_calls == 1
    assert harness.backend.wait_calls == 0
    assert len(harness.validation_calls) == 2
    assert harness.validation_calls[-1][0] == harness.output.resolve()
    assert harness.validation_calls[-1][1] == pytest.approx(3.0)
    assert harness.validation_calls[-1][2] == DEFAULT_PRESET


@pytest.mark.parametrize(
    "mutation",
    ["source-path", "source-size", "range", "preset", "non-resume-existing"],
)
def test_raw_resume_rejects_changed_input_or_non_resume_existing_without_creating(harness, capsys, mutation):
    code, first = run_export(capsys, source=harness.source, output=harness.output)
    assert code == EXIT_OK
    assert first["status"] == "success"
    assert harness.backend.create_calls == 1
    assert harness.backend.export_calls == 1

    source = harness.source
    preset = DEFAULT_PRESET
    range_value = None
    resume = True
    if mutation == "source-path":
        source = harness.source.with_name("other.OSV")
        source.write_bytes(harness.source.read_bytes())
    elif mutation == "source-size":
        harness.source.write_bytes(harness.source.read_bytes() + b"-changed-size")
    elif mutation == "range":
        range_value = "0:2"
    elif mutation == "preset":
        preset = PANORAMA_PRESET
    elif mutation == "non-resume-existing":
        resume = False

    code, _payload = run_export(
        capsys,
        source=source,
        output=harness.output,
        preset=preset,
        range_value=range_value,
        resume=resume,
    )

    assert code == EXIT_INPUT == 2
    assert harness.backend.create_calls == 1
    assert harness.backend.export_calls == 1
    assert harness.backend.wait_calls == 0
    assert harness.output.read_bytes() == harness.backend.result
    assert list(harness.output.parent.glob("*.mp4")) == [harness.output]


def test_raw_timeout_resume_reuses_wait_existing_without_creating(harness, capsys):
    harness.backend.mode = "timeout"

    code, first = run_export(capsys, source=harness.source, output=harness.output)

    assert code == EXIT_TIMEOUT == 5
    assert first["status"] == "timeout"
    assert not harness.output.exists()
    assert harness.backend.create_calls == 1
    assert harness.backend.export_calls == 1
    assert harness.backend.wait_calls == 0

    harness.backend.mode = "success"
    code, resumed = run_export(capsys, source=harness.source, output=harness.output, resume=True)

    assert code == EXIT_OK
    assert resumed["status"] == "success"
    assert harness.output.read_bytes() == harness.backend.result
    assert harness.backend.create_calls == 1
    assert harness.backend.export_calls == 1
    assert harness.backend.wait_calls == 1
    assert Path(harness.backend.waited_specs[0].staging_path) == Path(
        harness.backend.exported_specs[0].staging_path
    )


def test_resume_rejects_replaced_output(harness, capsys):
    assert run_export(capsys, source=harness.source, output=harness.output)[0] == EXIT_OK
    harness.output.write_bytes(b"changed but still decodable")
    code, report = run_export(capsys, source=harness.source, output=harness.output, resume=True)
    assert code == 6
    assert report["error"]["code"] == "output_changed"
    assert harness.backend.create_calls == 1


def test_raw_batch_timeout_leaves_encoder_running(tmp_path, monkeypatch, capsys):
    output = tmp_path / "results"
    output.mkdir()
    (output / "old.mp4").touch()
    for name in ("a.osv", "b.osv"):
        (tmp_path / name).touch()
    calls = []
    monkeypatch.setattr(cli, "find_dji_window", lambda: None)
    monkeypatch.setattr(cli, "_close_test_studio", lambda: calls.append("close"))

    def timeout(*args, **kwargs):
        calls.append("child")
        return SimpleNamespace(returncode=EXIT_TIMEOUT, stdout='{"status":"timeout"}')

    monkeypatch.setattr(cli.subprocess, "run", timeout)
    args = SimpleNamespace(json=True, preset=DEFAULT_PRESET, timeout=1, resume=False, range=None)
    assert cli._run_raw_batch(tmp_path, output, args) == EXIT_TIMEOUT
    assert calls == ["close", "child"]
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["unprocessed"] == 1


@windows_only
def test_batch_close_shortcut():
    from dji_studio_cli.windows import _vk
    assert [_vk(key) for key in ("alt", "f4")] == [0x12, 0x73]


def test_resume_only_matches_original_queue_row(monkeypatch, tmp_path):
    import time
    from dji_studio_cli.backend import StudioGuiBackend

    original = {"id": 15, "exportId": "first", "state": 1}
    spec = SimpleNamespace(staging_path=str(tmp_path / "job.mp4"),
                           metadata={"native_row": original})
    rows = [{**original, "state": 2}, {"id": 16, "exportId": "second", "state": 2}]
    monkeypatch.setattr(studio, "compose_rows_for_output", lambda path: rows)
    backend = StudioGuiBackend.__new__(StudioGuiBackend)
    assert backend.wait_existing(spec, time.monotonic() + 1).native_id == 15
    rows.pop(0)
    with pytest.raises(CliError) as exc:
        backend.wait_existing(spec, time.monotonic() + 0.05, orphan_grace=0)
    assert exc.value.exit_code == EXIT_TIMEOUT
