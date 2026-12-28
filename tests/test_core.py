from __future__ import annotations

import json
from pathlib import Path

import pytest

from dji_studio_cli import DEFAULT_PRESET, studio
from dji_studio_cli.cli import parse_range, run_batch_specs
from dji_studio_cli.core import Ledger, execute_job, prepare_job
from dji_studio_cli.errors import CliError, EXIT_EXPORT, EXIT_INPUT, EXIT_OK, EXIT_PARTIAL, EXIT_TIMEOUT, EXIT_VALIDATION
from dji_studio_cli.models import DraftInfo, NativeTask


def make_draft(tmp_path: Path, enabled=True, start=0, out=90000) -> DraftInfo:
    document = {
        "profile": {"width": 1920, "height": 1080},
        "rangeCompose": {"enable": enabled, "rangeIn": start, "rangeOut": out},
        "resources": {"audio": []},
        "video": {"tractor": [{"fragments": [{"path": "D:/素材/片段 01.OSV", "length": 900000}]}]},
    }
    root = tmp_path / "draft"
    root.mkdir()
    project = root / "sample.proj"
    project.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
    raw_hash = __import__("hashlib").sha256(project.read_bytes()).hexdigest()
    return DraftInfo(5, "mock draft", str(root), str(project), "source-fingerprint", enabled, start, out,
                     ["D:/素材/片段 01.OSV"], project_raw_sha256=raw_hash)


def mock_validator(path: Path, expected: float, preset: str) -> dict:
    data = path.read_bytes()
    if data == b"corrupt-result":
        raise CliError(EXIT_VALIDATION, "media_mismatch", "simulated media mismatch")
    return {"sha256": "mock-sha", "size_bytes": len(data), "expected_duration": expected, "full_decode": "ok"}


class MockBackend:
    name = "mock"
    version = "1.0.0-test"

    def __init__(self, mode="success", result=b"verified-video", reconcile=None):
        self.mode = mode
        self.result = result
        self.calls = 0
        self.reconcile = reconcile
        self.wait_calls = 0

    def _task(self, spec: JobSpec, native_id=101):
        return NativeTask(native_id, 2, spec.staging_path or spec.output, export_id="mock-export", details={"observed_states": [1, 2]})

    def export(self, spec: JobSpec, deadline: float, target_range=None):
        self.calls += 1
        staging = Path(spec.staging_path)
        if self.mode == "failure":
            raise CliError(EXIT_EXPORT, "mock_failure", "simulated native encoder failure")
        if self.mode == "timeout":
            if self.result is not None:
                staging.write_bytes(self.result)
            raise CliError(EXIT_TIMEOUT, "native_export_timeout", "simulated timeout", staging_path=str(staging))
        staging.write_bytes(self.result)
        return self._task(spec)

    def wait_existing(self, spec: JobSpec, deadline: float):
        self.wait_calls += 1
        if self.reconcile == "timeout":
            raise CliError(EXIT_TIMEOUT, "native_export_timeout", "simulated still running")
        if self.reconcile == "success":
            staging = Path(spec.staging_path)
            if not staging.exists():
                staging.write_bytes(self.result)
            return self._task(spec, native_id=77)
        return None


def prepare(tmp_path: Path, draft: DraftInfo | None = None, output_name="成片 01.mp4", allow_existing=False):
    draft = draft or make_draft(tmp_path)
    output = tmp_path / "out" / output_name
    spec = prepare_job(draft, output, "mock", "1.0.0-test", DEFAULT_PRESET, (0, 90000), allow_existing=allow_existing)
    return draft, spec, Ledger(output.parent)


@pytest.mark.parametrize("value,expected", [("0:3", (0, 90000)), ("0:1/30", None), ("1.5:2.5", (45000, 75000))])
def test_parse_range_alignment(value, expected):
    if expected is None:
        with pytest.raises(CliError) as error:
            parse_range(value)
        assert error.value.exit_code == EXIT_INPUT
    else:
        assert parse_range(value) == expected


@pytest.mark.parametrize("value", ["", "a:b", "-1:3", "3:3", "4:1", "0:0.01"])
def test_parse_range_rejects_bad_boundaries(value):
    with pytest.raises(CliError) as error:
        parse_range(value)
    assert error.value.exit_code == EXIT_INPUT


def test_semantic_fingerprint_ignores_range_but_changes_with_media(tmp_path, monkeypatch):
    draft = make_draft(tmp_path)
    monkeypatch.setattr(studio, "app_paths", lambda: {"projects": tmp_path / "unused", "project_index": tmp_path / "index.json", "media_db": tmp_path / "x.db"})
    first = studio.read_draft(draft.root)
    document = json.loads(Path(draft.project_path).read_text(encoding="utf-8"))
    document["rangeCompose"] = {"enable": True, "rangeIn": 30000, "rangeOut": 60000}
    Path(draft.project_path).write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
    second = studio.read_draft(draft.root)
    assert first.fingerprint == second.fingerprint
    assert first.project_raw_sha256 != second.project_raw_sha256
    document["video"]["tractor"][0]["fragments"][0]["path"] = "D:/other.OSV"
    Path(draft.project_path).write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
    assert studio.read_draft(draft.root).fingerprint != first.fingerprint


def test_success_publish_ledger_and_unicode_target(tmp_path):
    draft, spec, ledger = prepare(tmp_path)
    backend = MockBackend()
    result, code = execute_job(spec, backend, ledger, timeout=5, validator=mock_validator)
    assert code == EXIT_OK and result.status == "success" and backend.calls == 1
    assert Path(spec.output).read_bytes() == b"verified-video"
    assert not Path(spec.staging_path).exists()
    entry = ledger.get(spec.job_id)
    assert entry["status"] == "success" and entry["native_export_id"] == "mock-export"
    assert result.verification["sha256"] == "mock-sha"


def test_existing_output_is_preserved_even_for_resume_without_success_entry(tmp_path):
    draft, spec, ledger = prepare(tmp_path)
    final = Path(spec.output)
    final.parent.mkdir(parents=True, exist_ok=True)
    final.write_bytes(b"user-original")
    backend = MockBackend()
    result, code = execute_job(spec, backend, ledger, validator=mock_validator)
    assert result.status == "failed" and code == EXIT_INPUT and backend.calls == 0
    assert final.read_bytes() == b"user-original"
    assert result.error["code"] == "output_exists"


def test_export_failure_preserves_existing_and_has_exit4(tmp_path):
    draft, spec, ledger = prepare(tmp_path)
    result, code = execute_job(spec, MockBackend(mode="failure"), ledger, validator=mock_validator)
    assert code == EXIT_EXPORT and result.status == "failed"
    assert not Path(spec.output).exists()
    assert ledger.get(spec.job_id)["status"] == "failed"


def test_timeout_then_resume_reconciles_original_task_without_resubmit(tmp_path):
    draft, spec, ledger = prepare(tmp_path)
    backend = MockBackend(mode="timeout", result=b"late-verified")
    result, code = execute_job(spec, backend, ledger, timeout=0.01, validator=mock_validator)
    assert code == EXIT_TIMEOUT and result.status == "timeout"
    assert not Path(spec.output).exists() and Path(spec.staging_path).exists()
    backend.mode = "success"
    backend.reconcile = "success"
    resumed, code = execute_job(spec, backend, ledger, timeout=5, resume=True, validator=mock_validator)
    assert code == EXIT_OK and resumed.status == "success"
    assert backend.calls == 1 and backend.wait_calls == 1
    assert ledger.get(spec.job_id)["reconciled"] is True
    assert Path(spec.output).read_bytes() == b"late-verified"


def test_successful_resume_revalidates_and_skips(tmp_path):
    draft, spec, ledger = prepare(tmp_path)
    backend = MockBackend()
    assert execute_job(spec, backend, ledger, validator=mock_validator)[1] == EXIT_OK
    resumed, code = execute_job(spec, backend, ledger, resume=True, validator=mock_validator)
    assert code == EXIT_OK and resumed.status == "skipped" and backend.calls == 1
    Path(spec.output).write_bytes(b"corrupt-result")
    failed, code = execute_job(spec, backend, ledger, resume=True, validator=mock_validator)
    assert code == EXIT_VALIDATION and failed.status == "failed" and backend.calls == 1
    assert Path(spec.output).read_bytes() == b"corrupt-result"


def test_validation_failure_never_publishes(tmp_path):
    draft, spec, ledger = prepare(tmp_path)
    result, code = execute_job(spec, MockBackend(result=b"corrupt-result"), ledger, validator=mock_validator)
    assert code == EXIT_VALIDATION and result.status == "failed"
    assert not Path(spec.output).exists() and Path(spec.staging_path).exists()
    assert ledger.get(spec.job_id)["status"] == "validation_failed"


def test_mixed_batch_continues_after_failure_and_summary_exit7(tmp_path):
    draft = make_draft(tmp_path)
    output_dir = tmp_path / "out"
    ledger = Ledger(output_dir)
    good1 = prepare_job(draft, output_dir / "a.mp4", "mock", "1.0.0-test")
    good2 = prepare_job(draft, output_dir / "子目录" / "a.mp4", "mock", "1.0.0-test")
    bad = CliError(EXIT_INPUT, "draft_corrupt", "simulated damaged source")
    # One item fails during export; later independent items still run.
    class SelectiveBackend(MockBackend):
        def export(self, spec, deadline, target_range=None):
            if Path(spec.output).name == "a.mp4" and "子目录" not in spec.output:
                self.calls += 1
                raise CliError(EXIT_EXPORT, "mock_failure", "one bad export")
            return super().export(spec, deadline, target_range)

    backend = SelectiveBackend(result=b"ok")
    emitted = []
    results, summary, code = run_batch_specs([(good1, None), (None, bad), (good2, None)], backend, ledger, timeout=5, resume=False, emit=emitted.append, validator=mock_validator)
    assert len(results) == 3 and len(emitted) == 4
    assert code == EXIT_PARTIAL == 7 and summary["partial"] is True
    assert summary["total"] == 3 and summary["succeeded"] == 1 and summary["failed"] == 2
    assert Path(good2.output).read_bytes() == b"ok"
    assert emitted[-1] == summary


def test_batch_all_fail_uses_specific_exit_code(tmp_path):
    draft = make_draft(tmp_path)
    ledger = Ledger(tmp_path / "out")
    spec = prepare_job(draft, tmp_path / "out" / "a.mp4", "mock", "1.0.0-test")
    emitted = []
    _, summary, code = run_batch_specs([(spec, None)], MockBackend(mode="failure"), ledger, 5, False, emitted.append, mock_validator)
    assert code == EXIT_EXPORT and summary["exit_code"] == EXIT_EXPORT and summary["partial"] is False


def test_resume_mixed_batch_covers_same_names_chinese_corrupt_existing(tmp_path):
    draft = make_draft(tmp_path)
    output_dir = tmp_path / "成片 目录"
    ledger = Ledger(output_dir)
    specs = [
        prepare_job(draft, output_dir / "片段 01.mp4", "mock", "1.0.0-test"),
        prepare_job(draft, output_dir / "甲" / "同名.mp4", "mock", "1.0.0-test"),
        prepare_job(draft, output_dir / "乙" / "同名.mp4", "mock", "1.0.0-test"),
        prepare_job(draft, output_dir / "已存在.mp4", "mock", "1.0.0-test"),
    ]
    existing = Path(specs[3].output)
    existing.parent.mkdir(parents=True, exist_ok=True)
    existing.write_bytes(b"keep-this-original")
    damaged = CliError(EXIT_INPUT, "draft_corrupt", "simulated truncated input")
    items = [(spec, None) for spec in specs[:3]] + [(specs[3], None), (None, damaged)]
    backend = MockBackend(result=b"good")
    first_emit: list[dict] = []
    _results, first_summary, code = run_batch_specs(items, backend, ledger, 5, False, first_emit.append, mock_validator)
    assert code == EXIT_PARTIAL and first_summary["succeeded"] == 3 and first_summary["failed"] == 2
    assert existing.read_bytes() == b"keep-this-original"
    assert len({Path(specs[1].output), Path(specs[2].output)}) == 2
    assert Path(specs[0].output).name == "片段 01.mp4"

    second_emit: list[dict] = []
    _results, resumed_summary, code = run_batch_specs(items, backend, ledger, 5, True, second_emit.append, mock_validator)
    assert code == EXIT_PARTIAL
    assert resumed_summary["skipped"] == 3 and resumed_summary["failed"] == 2
    assert backend.calls == 3  # No successful item was submitted again.
    assert existing.read_bytes() == b"keep-this-original"


def test_job_identity_changes_with_preset_version_target_and_range(tmp_path):
    draft = make_draft(tmp_path)
    a = prepare_job(draft, tmp_path / "a.mp4", "mock", "v1", DEFAULT_PRESET, (0, 90000))
    b = prepare_job(draft, tmp_path / "b.mp4", "mock", "v1", DEFAULT_PRESET, (0, 90000))
    c = prepare_job(draft, tmp_path / "a.mp4", "mock", "v2", DEFAULT_PRESET, (0, 90000))
    d = prepare_job(draft, tmp_path / "a.mp4", "mock", "v1", DEFAULT_PRESET, (30000, 90000))
    assert len({a.job_id, b.job_id, c.job_id, d.job_id}) == 4
