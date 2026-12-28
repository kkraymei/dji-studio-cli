from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from dji_studio_cli import DEFAULT_PRESET, core
from dji_studio_cli.core import Ledger, execute_job
from dji_studio_cli.errors import CliError, EXIT_INPUT, EXIT_OK, EXIT_TIMEOUT, EXIT_VALIDATION
from dji_studio_cli.models import JobSpec, NativeTask


def make_spec(tmp_path: Path, job_id: str = "job-p6-recovery") -> JobSpec:
    output = (tmp_path / "out" / "成片.mp4").resolve()
    staging = output.parent / ".dji-studio-cli" / "staging" / f"{job_id}.mp4"
    return JobSpec(
        job_id=job_id,
        input=str(tmp_path / "draft"),
        output=str(output),
        backend="mock-p6",
        studio_version="1.0.0-test",
        preset=DEFAULT_PRESET,
        source_fingerprint="source-p6",
        expected_duration=1.0,
        staging_path=str(staging),
        metadata={"range_ticks": (0, 30000)},
    )


def make_task(
    spec: JobSpec,
    *,
    native_id: int = 42,
    state: int = 2,
    export_id: str | None = "export-42",
    output_path: str | Path | None = None,
    details: dict | None = None,
) -> NativeTask:
    return NativeTask(
        native_id=native_id,
        state=state,
        output_path=str(output_path if output_path is not None else spec.staging_path),
        export_id=export_id,
        details=details if details is not None else {},
    )


class RecordingBackend:
    name = "mock-p6"
    version = "1.0.0-test"

    def __init__(self, *, result=b"verified-video-123", wait_task=None, wait_error=None):
        self.result = result
        self.wait_task = wait_task
        self.wait_error = wait_error
        self.calls = 0
        self.wait_calls = 0
        self.waited_specs: list[JobSpec] = []

    def export(self, spec: JobSpec, deadline: float, target_range=None) -> NativeTask:
        self.calls += 1
        staging = Path(spec.staging_path or "")
        staging.parent.mkdir(parents=True, exist_ok=True)
        staging.write_bytes(self.result)
        return make_task(spec)

    def wait_existing(self, spec: JobSpec, deadline: float):
        self.wait_calls += 1
        self.waited_specs.append(spec)
        if self.wait_error is not None:
            raise self.wait_error
        if callable(self.wait_task):
            return self.wait_task(spec)
        return self.wait_task


class NoWaitBackend:
    name = "no-wait"
    version = "1.0.0-test"

    def __init__(self):
        self.calls = 0

    def export(self, spec: JobSpec, deadline: float, target_range=None):
        self.calls += 1
        raise AssertionError("a running job must not be submitted again")


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def reading_validator(calls: list[tuple[Path, float, str]] | None = None):
    def validate(path: Path, expected: float, preset: str) -> dict:
        if calls is not None:
            calls.append((Path(path), expected, preset))
        data = Path(path).read_bytes()
        return {
            "sha256": sha256(data),
            "size_bytes": len(data),
            "expected_duration": expected,
            "preset": preset,
            "full_decode": "ok",
        }

    return validate


def put_running(ledger: Ledger, spec: JobSpec, native_row: dict | None) -> None:
    ledger.put(
        spec.job_id,
        {
            "status": "running",
            "input": spec.input,
            "output": spec.output,
            "staging_path": spec.staging_path,
            "backend": spec.backend,
            "studio_version": spec.studio_version,
            "preset": spec.preset,
            "source_fingerprint": spec.source_fingerprint,
            "expected_duration": spec.expected_duration,
            "range_ticks": [0, 30000],
            "native_row": native_row,
        },
    )


def put_validated(
    ledger: Ledger,
    spec: JobSpec,
    data: bytes,
    *,
    reported_sha: str | None = None,
) -> str:
    artifact_sha = sha256(data)
    ledger.put(
        spec.job_id,
        {
            "status": "validated",
            "input": spec.input,
            "output": spec.output,
            "staging_path": spec.staging_path,
            "backend": spec.backend,
            "studio_version": spec.studio_version,
            "preset": spec.preset,
            "source_fingerprint": spec.source_fingerprint,
            "expected_duration": spec.expected_duration,
            "range_ticks": [0, 30000],
            "native_id": 42,
            "native_state": 2,
            "native_export_id": "export-42",
            "native_row": {"id": 42, "state": 2, "exportId": "export-42"},
            "verification": {
                "sha256": reported_sha or artifact_sha,
                "size_bytes": len(data),
                "expected_duration": spec.expected_duration,
                "full_decode": "ok",
            },
            "artifact_sha256": artifact_sha,
            "artifact_size": len(data),
            "validated_at": "2026-12-20T00:00:00+00:00",
        },
    )
    return artifact_sha


@pytest.mark.parametrize(
    ("native_id", "export_id", "output_path"),
    [
        (43, "export-42", None),
        (42, "export-other", None),
        (42, "export-42", "other-path.mp4"),
    ],
)
def test_running_recovery_rejects_mismatched_native_row_binding(
    tmp_path,
    native_id,
    export_id,
    output_path,
):
    spec = make_spec(tmp_path)
    ledger = Ledger(Path(spec.output).parent)
    staging = Path(spec.staging_path)
    staging.parent.mkdir(parents=True, exist_ok=True)
    staging.write_bytes(b"verified-video-123")
    original = {
        "id": 42,
        "exportId": "export-42",
        "outPath": str(staging),
        "state": 1,
    }
    put_running(ledger, spec, original)
    task_output = tmp_path / output_path if output_path else staging
    backend = RecordingBackend(
        wait_task=lambda current: make_task(
            current,
            native_id=native_id,
            export_id=export_id,
            output_path=task_output,
        )
    )
    validations: list[tuple[Path, float, str]] = []

    result, code = execute_job(
        spec,
        backend,
        ledger,
        timeout=2,
        resume=True,
        validator=reading_validator(validations),
    )

    assert code == EXIT_INPUT
    assert result.status == "failed"
    assert result.error["code"] == "native_row_mismatch"
    assert backend.calls == 0
    assert backend.wait_calls == 1
    assert backend.waited_specs[0].metadata["native_row"]["id"] == 42
    assert not Path(spec.output).exists()
    assert staging.read_bytes() == b"verified-video-123"
    assert validations == []
    persisted = Ledger(Path(spec.output).parent).get(spec.job_id)
    assert persisted["status"] == "running"
    assert persisted["native_row"]["id"] == 42
    assert persisted["native_row_verified"] is True


def test_running_gui_recovery_discovers_and_persists_unique_native_row(tmp_path, monkeypatch):
    spec = make_spec(tmp_path)
    ledger = Ledger(Path(spec.output).parent)
    staging = Path(spec.staging_path)
    staging.parent.mkdir(parents=True, exist_ok=True)
    staging.write_bytes(b"native-completed-file")
    put_running(ledger, spec, None)

    discovered_row = {
        "id": 42,
        "exportId": "export-42",
        "state": 2,
        "outPath": str(staging),
    }
    monkeypatch.setattr(core.studio, "compose_rows_for_output", lambda path: [dict(discovered_row)])

    class GuiRecoveryBackend(RecordingBackend):
        name = "dji-studio-gui"

        def wait_existing(self, current_spec: JobSpec, deadline: float):
            self.wait_calls += 1
            assert current_spec.metadata["native_row"]["id"] == 42
            on_disk = Ledger(Path(current_spec.output).parent).get(current_spec.job_id)
            assert on_disk["native_row"]["id"] == 42
            assert on_disk["native_row_verified"] is True
            return make_task(current_spec, details=dict(discovered_row))

    backend = GuiRecoveryBackend()
    result, code = execute_job(spec, backend, ledger, timeout=2, resume=True, validator=reading_validator())

    assert code == EXIT_OK
    assert result.status == "success"
    assert backend.calls == 0 and backend.wait_calls == 1
    assert Path(spec.output).read_bytes() == b"native-completed-file"
    assert not staging.exists()
    entry = Ledger(Path(spec.output).parent).get(spec.job_id)
    assert entry["status"] == "success"
    assert entry["native_id"] == 42
    assert entry["native_row"]["exportId"] == "export-42"
    assert entry["reconciled"] is True


def test_running_gui_recovery_rejects_ambiguous_or_idless_binding(tmp_path, monkeypatch):
    spec = make_spec(tmp_path)
    ledger = Ledger(Path(spec.output).parent)
    staging = Path(spec.staging_path)
    staging.parent.mkdir(parents=True, exist_ok=True)
    staging.write_bytes(b"native-file")
    put_running(ledger, spec, None)
    rows = [
        {"id": 42, "exportId": "export-a", "state": 2, "outPath": str(staging)},
        {"id": 43, "exportId": "export-b", "state": 2, "outPath": str(staging)},
    ]
    monkeypatch.setattr(core.studio, "compose_rows_for_output", lambda path: rows)

    class GuiBackend(RecordingBackend):
        name = "dji-studio-gui"

    backend = GuiBackend()
    result, code = execute_job(spec, backend, ledger, timeout=2, resume=True, validator=reading_validator())
    assert code == EXIT_INPUT
    assert result.error["code"] == "native_row_ambiguous"
    assert backend.calls == 0 and backend.wait_calls == 0
    assert not Path(spec.output).exists()

    put_running(ledger, spec, {"exportId": "export-without-id", "outPath": str(staging)})
    result, code = execute_job(spec, backend, ledger, timeout=2, resume=True, validator=reading_validator())
    assert code == EXIT_INPUT
    assert result.error["code"] == "native_row_binding_invalid"
    assert backend.calls == 0 and backend.wait_calls == 0
    assert not Path(spec.output).exists()


def test_running_without_reconciliation_support_is_never_resubmitted(tmp_path):
    spec = make_spec(tmp_path)
    ledger = Ledger(Path(spec.output).parent)
    staging = Path(spec.staging_path)
    staging.parent.mkdir(parents=True, exist_ok=True)
    staging.write_bytes(b"unpublished")
    put_running(ledger, spec, {"id": 42, "exportId": "export-42", "outPath": str(staging)})
    backend = NoWaitBackend()

    result, code = execute_job(spec, backend, ledger, timeout=2, resume=True, validator=reading_validator())

    assert code == EXIT_INPUT
    assert result.error["code"] == "recovery_unavailable"
    assert backend.calls == 0
    assert not Path(spec.output).exists()
    assert staging.exists()


def test_validated_checkpoint_is_fsynced_before_publish(tmp_path, monkeypatch):
    spec = make_spec(tmp_path)
    ledger = Ledger(Path(spec.output).parent)
    backend = RecordingBackend(result=b"checksum-before-rename")
    original_publish = core._publish_no_overwrite
    observed: dict = {}

    def spy_publish(staging: Path, final: Path):
        entry = Ledger(final.parent).get(spec.job_id)
        observed.update(entry)
        return original_publish(staging, final)

    monkeypatch.setattr(core, "_publish_no_overwrite", spy_publish)
    result, code = execute_job(spec, backend, ledger, timeout=2, validator=reading_validator())

    assert code == EXIT_OK and result.status == "success"
    assert observed["status"] == "validated"
    assert observed["artifact_sha256"] == sha256(b"checksum-before-rename")
    assert observed["artifact_size"] == len(b"checksum-before-rename")
    assert observed["native_id"] == 42
    assert "finished_at" not in observed
    assert Ledger(Path(spec.output).parent).get(spec.job_id)["status"] == "success"


def test_validated_recovery_publishes_staging_after_crash_before_rename(tmp_path, monkeypatch):
    spec = make_spec(tmp_path)
    ledger = Ledger(Path(spec.output).parent)
    backend = RecordingBackend(result=b"crash-before-rename")
    original_publish = core._publish_no_overwrite

    def crash_before_rename(staging: Path, final: Path):
        raise RuntimeError("simulated crash after validated checkpoint")

    monkeypatch.setattr(core, "_publish_no_overwrite", crash_before_rename)
    with pytest.raises(RuntimeError, match="simulated crash"):
        execute_job(spec, backend, ledger, timeout=2, validator=reading_validator())
    monkeypatch.setattr(core, "_publish_no_overwrite", original_publish)

    checkpoint = Ledger(Path(spec.output).parent).get(spec.job_id)
    assert checkpoint["status"] == "validated"
    assert Path(spec.staging_path).read_bytes() == b"crash-before-rename"
    assert not Path(spec.output).exists()

    recovery_backend = NoWaitBackend()
    result, code = execute_job(
        spec,
        recovery_backend,
        Ledger(Path(spec.output).parent),
        timeout=2,
        resume=True,
        validator=reading_validator(),
    )

    assert code == EXIT_OK and result.status == "success"
    assert recovery_backend.calls == 0
    assert Path(spec.output).read_bytes() == b"crash-before-rename"
    assert not Path(spec.staging_path).exists()
    completed = Ledger(Path(spec.output).parent).get(spec.job_id)
    assert completed["status"] == "success"
    assert completed["reconciled"] is True
    assert completed["recovered"] is True


def test_validated_recovery_finalizes_after_rename_before_success_ledger(tmp_path, monkeypatch):
    spec = make_spec(tmp_path)
    output_dir = Path(spec.output).parent
    ledger = Ledger(output_dir)
    backend = RecordingBackend(result=b"renamed-before-ledger")
    original_put = Ledger.put

    def crash_on_success(self: Ledger, job_id: str, entry: dict):
        if entry.get("status") == "success":
            raise RuntimeError("simulated crash before success ledger")
        return original_put(self, job_id, entry)

    monkeypatch.setattr(Ledger, "put", crash_on_success)
    with pytest.raises(RuntimeError, match="success ledger"):
        execute_job(spec, backend, ledger, timeout=2, validator=reading_validator())
    monkeypatch.setattr(Ledger, "put", original_put)

    persisted = Ledger(output_dir).get(spec.job_id)
    assert persisted["status"] == "validated"
    assert Path(spec.output).read_bytes() == b"renamed-before-ledger"
    assert not Path(spec.staging_path).exists()

    recovery_backend = NoWaitBackend()
    result, code = execute_job(
        spec,
        recovery_backend,
        Ledger(output_dir),
        timeout=2,
        resume=True,
        validator=reading_validator(),
    )

    assert code == EXIT_OK and result.status == "success"
    assert recovery_backend.calls == 0
    assert Path(spec.output).read_bytes() == b"renamed-before-ledger"
    completed = Ledger(output_dir).get(spec.job_id)
    assert completed["status"] == "success"
    assert completed["native_id"] == 42
    assert completed["reconciled"] is True
    assert completed["recovered"] is True


@pytest.mark.parametrize("artifact_state", ["final-changed", "staging-changed", "missing"])
def test_validated_recovery_verifies_sha_and_filesystem_state(tmp_path, artifact_state):
    spec = make_spec(tmp_path)
    output_dir = Path(spec.output).parent
    ledger = Ledger(output_dir)
    original = b"verified-video-123"
    changed = b"tampered-video-123"
    assert len(original) == len(changed)
    put_validated(ledger, spec, original)
    final = Path(spec.output)
    staging = Path(spec.staging_path)
    final.parent.mkdir(parents=True, exist_ok=True)
    staging.parent.mkdir(parents=True, exist_ok=True)

    if artifact_state == "final-changed":
        final.write_bytes(changed)
        expected_code = "output_changed"
        survivor = final
    elif artifact_state == "staging-changed":
        staging.write_bytes(changed)
        expected_code = "validated_artifact_changed"
        survivor = staging
    else:
        expected_code = "validated_artifact_missing"
        survivor = None

    backend = NoWaitBackend()
    result, code = execute_job(
        spec,
        backend,
        ledger,
        timeout=2,
        resume=True,
        validator=reading_validator(),
    )

    assert code == EXIT_VALIDATION
    assert result.status == "failed"
    assert result.error["code"] == expected_code
    assert backend.calls == 0
    if artifact_state != "final-changed":
        assert not final.exists()
    if survivor is not None:
        assert survivor.read_bytes() == changed
    assert Ledger(output_dir).get(spec.job_id)["status"] == "validated"


def test_validated_checkpoint_checks_actual_sha_when_validator_reports_alias(tmp_path, monkeypatch):
    spec = make_spec(tmp_path)
    output_dir = Path(spec.output).parent
    ledger = Ledger(output_dir)
    backend = RecordingBackend(result=b"verified-video-123")

    def alias_validator(path: Path, expected: float, preset: str) -> dict:
        return {
            "sha256": "validator-alias",
            "size_bytes": Path(path).stat().st_size,
            "expected_duration": expected,
            "full_decode": "ok",
        }

    original_publish = core._publish_no_overwrite

    def crash_before_rename(staging: Path, final: Path):
        raise RuntimeError("stop before publish")

    monkeypatch.setattr(core, "_publish_no_overwrite", crash_before_rename)
    with pytest.raises(RuntimeError):
        execute_job(spec, backend, ledger, timeout=2, validator=alias_validator)
    monkeypatch.setattr(core, "_publish_no_overwrite", original_publish)

    checkpoint = Ledger(output_dir).get(spec.job_id)
    assert checkpoint["status"] == "validated"
    assert checkpoint["verification"]["sha256"] == "validator-alias"
    assert checkpoint["artifact_sha256"] == sha256(b"verified-video-123")

    staging = Path(spec.staging_path)
    staging.write_bytes(b"tampered-video-123")
    result, code = execute_job(
        spec,
        NoWaitBackend(),
        Ledger(output_dir),
        timeout=2,
        resume=True,
        validator=alias_validator,
    )
    assert code == EXIT_VALIDATION
    assert result.error["code"] == "validated_artifact_changed"
    assert not Path(spec.output).exists()


def test_running_wait_timeout_cannot_replace_original_native_row_binding(tmp_path):
    spec = make_spec(tmp_path)
    output_dir = Path(spec.output).parent
    ledger = Ledger(output_dir)
    staging = Path(spec.staging_path)
    staging.parent.mkdir(parents=True, exist_ok=True)
    original_row = {"id": 42, "exportId": "export-42", "outPath": str(staging), "state": 1}
    put_running(ledger, spec, original_row)
    timeout_backend = RecordingBackend(
        wait_error=CliError(
            EXIT_TIMEOUT,
            "native_export_timeout",
            "still running",
            native_row={"id": 99, "exportId": "export-99", "outPath": str(staging)},
        )
    )

    result, code = execute_job(spec, timeout_backend, ledger, timeout=2, resume=True, validator=reading_validator())

    assert code == EXIT_TIMEOUT
    assert result.status == "timeout"
    timed_out = Ledger(output_dir).get(spec.job_id)
    assert timed_out["status"] == "timeout"
    assert timed_out["native_row"]["id"] == 42
    assert timed_out["native_row_verified"] is True

    mismatch_backend = RecordingBackend(
        wait_task=lambda current: make_task(
            current,
            native_id=99,
            export_id="export-99",
            details={"id": 99, "exportId": "export-99", "state": 2, "outPath": str(staging)},
        )
    )
    result, code = execute_job(spec, mismatch_backend, Ledger(output_dir), timeout=2, resume=True, validator=reading_validator())

    assert code == EXIT_INPUT
    assert result.error["code"] == "native_row_mismatch"
    assert mismatch_backend.calls == 0 and mismatch_backend.wait_calls == 1
    assert not Path(spec.output).exists()
