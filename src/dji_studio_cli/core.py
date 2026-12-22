from __future__ import annotations

import hashlib
import json
import os
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from . import DEFAULT_PRESET
from .errors import (
    CliError, EXIT_EXPORT, EXIT_INPUT, EXIT_OK, EXIT_TIMEOUT, EXIT_VALIDATION,
)
from .models import DraftInfo, JobResult, JobSpec
from .media import sha256_file
from . import studio


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Ledger:
    def __init__(self, output_dir: Path):
        self.state_dir = output_dir / ".dji-studio-cli"
        self.path = self.state_dir / "ledger.json"
        self.data = {"version": 1, "jobs": {}}
        if self.path.exists():
            # The ledger binds jobs to native queue rows. Treating an unreadable
            # ledger as empty would forget those bindings and could submit a
            # duplicate export, so stop and let the user restore or move it.
            try:
                loaded = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise CliError(EXIT_INPUT, "ledger_corrupt",
                               f"Job ledger {self.path} is unreadable ({exc}). Restore it from a backup, or move it aside only if no export in this folder is still running.",
                               ledger=str(self.path)) from exc
            if not (isinstance(loaded, dict) and isinstance(loaded.get("jobs"), dict)
                    and all(isinstance(entry, dict) for entry in loaded["jobs"].values())):
                raise CliError(EXIT_INPUT, "ledger_corrupt",
                               f"Job ledger {self.path} does not have the expected structure",
                               ledger=str(self.path))
            self.data = loaded

    def get(self, job_id: str) -> dict | None:
        return self.data["jobs"].get(job_id)

    def put(self, job_id: str, entry: dict) -> None:
        missing = object()
        previous = self.data["jobs"].get(job_id, missing)
        self.data["jobs"][job_id] = entry
        try:
            self.save()
        except Exception:
            if previous is missing:
                self.data["jobs"].pop(job_id, None)
            else:
                self.data["jobs"][job_id] = previous
            raise

    def save(self) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(self.data, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        fd, temp_name = tempfile.mkstemp(prefix="ledger-", suffix=".tmp", dir=str(self.state_dir))
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_name, self.path)
        finally:
            if os.path.exists(temp_name):
                os.unlink(temp_name)


def job_identity(source_fingerprint: str, preset: str, studio_version: str, output: Path, range_ticks: tuple[int, int]) -> str:
    material = "\n".join([
        source_fingerprint,
        preset,
        studio_version,
        os.path.normcase(str(output.resolve())),
        f"{range_ticks[0]}:{range_ticks[1]}",
    ])
    return "job-" + hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]


def prepare_job(
    draft: DraftInfo,
    output: str | Path,
    backend_name: str,
    studio_version: str,
    preset: str = DEFAULT_PRESET,
    target_range: tuple[int, int] | None = None,
    allow_existing: bool = False,
) -> JobSpec:
    final = Path(output).expanduser()
    if final.suffix.lower() != ".mp4":
        raise CliError(EXIT_INPUT, "invalid_output", "Output must end with .mp4")
    if (final.exists() or final.is_symlink()) and not allow_existing:
        raise CliError(EXIT_INPUT, "output_exists", f"Refusing to overwrite existing output: {final}")
    if target_range is not None:
        start, end = target_range
        if start < 0 or end <= start or start % 1000 or end % 1000:
            raise CliError(EXIT_INPUT, "invalid_range", "Range bounds must be positive frame-aligned tick values")
        range_ticks = target_range
    elif draft.range_enabled and draft.range_out > draft.range_in:
        range_ticks = (draft.range_in, draft.range_out)
    else:
        raise CliError(EXIT_INPUT, "marked_region_required", "The draft has no marked region. Pass --range START:END or mark a region in Studio.")
    final = final.resolve()
    job_id = job_identity(draft.fingerprint, preset, studio_version, final, range_ticks)
    state_dir = final.parent / ".dji-studio-cli"
    staging = state_dir / "staging" / f"{job_id}.mp4"
    return JobSpec(
        job_id=job_id,
        input=draft.root,
        output=str(final),
        backend=backend_name,
        studio_version=studio_version,
        preset=preset,
        source_fingerprint=draft.fingerprint,
        expected_duration=(range_ticks[1] - range_ticks[0]) / 30000.0,
        staging_path=str(staging),
        metadata={"draft_id": draft.draft_id, "draft_name": draft.name, "range_ticks": range_ticks, "project_file": draft.project_path},
    )


def _result(spec: JobSpec, status: str, elapsed_ms: int, error=None, verification=None) -> JobResult:
    return JobResult(
        job_id=spec.job_id,
        status=status,
        input=spec.input,
        output=spec.output,
        backend=spec.backend,
        studio_version=spec.studio_version,
        elapsed_ms=elapsed_ms,
        error=error,
        verification=verification,
    )


def _same_path(left: str | os.PathLike | None, right: str | os.PathLike | None) -> bool:
    if not left or not right:
        return False
    try:
        left_path = os.path.normcase(str(Path(left).expanduser().resolve(strict=False)))
        right_path = os.path.normcase(str(Path(right).expanduser().resolve(strict=False)))
        return left_path == right_path
    except (OSError, TypeError, ValueError):
        return False


def _integer_value(value) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if value.is_integer() else None
    if isinstance(value, str):
        text = value.strip()
        digits = text[1:] if text[:1] in {"+", "-"} else text
        if digits.isdigit():
            return int(text)
    return None


def _native_row_id(row: dict) -> int | None:
    if not isinstance(row, dict):
        return None
    value = _integer_value(row.get("id"))
    return value if value is not None and value > 0 else None


def _normalize_native_row(row, staging: Path | None) -> dict:
    if not isinstance(row, dict):
        raise CliError(EXIT_INPUT, "native_row_binding_invalid", "The native queue row binding is not an object")
    native_id = _native_row_id(row)
    if native_id is None:
        raise CliError(EXIT_INPUT, "native_row_binding_invalid", "The native queue row binding has no valid positive integer id")
    normalized = dict(row)
    normalized["id"] = native_id
    output_path = normalized.get("outPath")
    if output_path and staging is not None and not _same_path(output_path, staging):
        raise CliError(
            EXIT_INPUT,
            "native_row_mismatch",
            "The native queue row is bound to a different output path",
            native_id=native_id,
            native_output=str(output_path),
            staging_path=str(staging),
        )
    if normalized.get("state") is not None and _integer_value(normalized.get("state")) is None:
        raise CliError(EXIT_INPUT, "native_row_binding_invalid", "The native queue row has an invalid state", native_id=native_id)
    export_id = normalized.get("exportId")
    if export_id is not None and not isinstance(export_id, str):
        raise CliError(EXIT_INPUT, "native_row_binding_invalid", "The native queue row has an invalid export id", native_id=native_id)
    return normalized


def _discover_native_row(backend, staging: Path) -> dict | None:
    """Recover an unambiguous binding for a GUI export interrupted mid-wait."""
    if getattr(backend, "name", "") != "dji-studio-gui":
        return None
    try:
        rows = studio.compose_rows_for_output(staging)
    except Exception as exc:
        raise CliError(
            EXIT_EXPORT,
            "native_row_lookup_failed",
            f"Could not inspect Studio's native queue while recovering the job: {exc}",
        ) from exc
    candidates: dict[tuple[int, str | None], dict] = {}
    for raw in rows:
        row = _normalize_native_row(raw, staging)
        key = (row["id"], row.get("exportId"))
        candidates[key] = row
    if len(candidates) > 1:
        raise CliError(
            EXIT_INPUT,
            "native_row_ambiguous",
            "More than one native queue row claims this staging path",
            native_ids=sorted(key[0] for key in candidates),
        )
    return next(iter(candidates.values()), None)


def _native_rows_match(expected: dict, candidate: dict) -> bool:
    if _native_row_id(expected) != _native_row_id(candidate):
        return False
    expected_export_id = expected.get("exportId")
    if expected_export_id and candidate.get("exportId") != expected_export_id:
        return False
    return True


def _validate_native_task(
    task,
    staging: Path,
    expected_row: dict | None = None,
    *,
    require_output_path: bool = False,
) -> dict:
    if task is None:
        raise CliError(EXIT_EXPORT, "native_task_missing", "Native export returned no task")
    native_id = _integer_value(getattr(task, "native_id", None))
    if native_id is None or native_id <= 0:
        raise CliError(EXIT_INPUT, "native_row_binding_invalid", "Native task has no valid positive integer id")
    state = _integer_value(getattr(task, "state", None))
    if state != 2:
        raise CliError(
            EXIT_EXPORT,
            "native_task_not_terminal",
            f"Native task {native_id} is not in the successful terminal state",
            native_id=native_id,
            native_state=getattr(task, "state", None),
        )
    output_path = str(getattr(task, "output_path", "") or "")
    if require_output_path and not output_path:
        raise CliError(EXIT_INPUT, "native_row_binding_invalid", "Native task has no output path binding", native_id=native_id)
    if output_path and staging is not None and not _same_path(output_path, staging):
        raise CliError(
            EXIT_INPUT,
            "native_row_mismatch",
            "Native task is bound to a different output path",
            native_id=native_id,
            native_output=output_path,
            staging_path=str(staging),
        )
    export_id = getattr(task, "export_id", None)
    details = getattr(task, "details", None)
    details = details if isinstance(details, dict) else {}
    if "id" in details and _native_row_id(details) != native_id:
        raise CliError(EXIT_INPUT, "native_row_mismatch", "Native task id differs from its native queue row", native_id=native_id)
    if details.get("outPath") and staging is not None and not _same_path(details["outPath"], staging):
        raise CliError(EXIT_INPUT, "native_row_mismatch", "Native queue row output differs from the job staging path", native_id=native_id)
    if "state" in details and _integer_value(details.get("state")) != state:
        raise CliError(EXIT_INPUT, "native_row_mismatch", "Native task state differs from its native queue row", native_id=native_id)
    detail_export_id = details.get("exportId")
    if detail_export_id and export_id and detail_export_id != export_id:
        raise CliError(EXIT_INPUT, "native_row_mismatch", "Native task export id differs from its native queue row", native_id=native_id)
    export_id = export_id or detail_export_id

    if expected_row is not None:
        expected_id = _native_row_id(expected_row)
        if expected_id is None or native_id != expected_id:
            raise CliError(
                EXIT_INPUT,
                "native_row_mismatch",
                "Recovered native task id does not match the original queue row binding",
                expected_native_id=expected_id,
                actual_native_id=native_id,
            )
        expected_export_id = expected_row.get("exportId")
        if expected_export_id and export_id != expected_export_id:
            raise CliError(
                EXIT_INPUT,
                "native_row_mismatch",
                "Recovered native export id does not match the original queue row binding",
                expected_export_id=expected_export_id,
                actual_export_id=export_id,
            )

    row = dict(details)
    row["id"] = native_id
    row["state"] = state
    if export_id:
        row["exportId"] = export_id
    if output_path:
        row["outPath"] = output_path
    return row


def _checkpoint_sha(entry: dict) -> str:
    verification = entry.get("verification")
    candidates = [
        entry.get("artifact_sha256"),
        entry.get("validated_sha256"),
        entry.get("sha256"),
        verification.get("sha256") if isinstance(verification, dict) else None,
    ]
    for candidate in candidates:
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    raise CliError(EXIT_VALIDATION, "validated_checkpoint_invalid", "The validated checkpoint has no artifact SHA-256")


def _verify_artifact(path: Path, expected_sha: str, expected_size=None, *, final: bool) -> str:
    try:
        size = path.stat().st_size
        actual_sha = sha256_file(path)
    except OSError as exc:
        raise CliError(
            EXIT_VALIDATION,
            "validated_artifact_missing" if not path.exists() and not path.is_symlink() else "validated_artifact_unreadable",
            f"Cannot read the validated export artifact: {exc}",
        ) from exc
    mismatch_code = "output_changed" if final else "validated_artifact_changed"
    mismatch_message = "Output differs from the previously verified file" if final else "Validated staging artifact changed before publication"
    if expected_size is not None:
        expected_size_int = _integer_value(expected_size)
        if expected_size_int is not None and size != expected_size_int:
            raise CliError(EXIT_VALIDATION, mismatch_code, mismatch_message, expected_size=expected_size_int, actual_size=size)
    if actual_sha != expected_sha:
        raise CliError(EXIT_VALIDATION, mismatch_code, mismatch_message, expected_sha256=expected_sha, actual_sha256=actual_sha)
    return actual_sha


def _check_checkpoint_binding(spec: JobSpec, entry: dict) -> None:
    if entry.get("output") and not _same_path(entry["output"], spec.output):
        raise CliError(EXIT_VALIDATION, "validated_checkpoint_invalid", "Validated checkpoint targets a different output path")
    if entry.get("staging_path") and spec.staging_path and not _same_path(entry["staging_path"], spec.staging_path):
        raise CliError(EXIT_VALIDATION, "validated_checkpoint_invalid", "Validated checkpoint references a different staging path")


def _finish_validated_recovery(
    spec: JobSpec,
    ledger: Ledger,
    entry: dict,
    verification: dict,
    artifact_sha: str,
    elapsed_ms: int,
) -> tuple[JobResult, int]:
    finished = utc_now()
    completed = {
        **entry,
        "status": "success",
        "output": spec.output,
        "verification": verification,
        "artifact_sha256": artifact_sha,
        "finished_at": finished,
        "updated_at": finished,
        "reconciled": True,
        "recovered": True,
    }
    completed.pop("error", None)
    ledger.put(spec.job_id, completed)
    return _result(spec, "success", elapsed_ms, verification=verification), EXIT_OK


def _recover_validated(
    spec: JobSpec,
    ledger: Ledger,
    entry: dict,
    started: float,
) -> tuple[JobResult, int]:
    def elapsed() -> int:
        return round((time.monotonic() - started) * 1000)

    final = Path(spec.output)
    staging = Path(spec.staging_path) if spec.staging_path else None
    try:
        _check_checkpoint_binding(spec, entry)
        expected_sha = _checkpoint_sha(entry)
        verification = entry.get("verification")
        if not isinstance(verification, dict):
            verification = {"sha256": expected_sha}
        expected_size = entry.get("artifact_size")

        if final.exists() or final.is_symlink():
            actual_sha = _verify_artifact(final, expected_sha, expected_size, final=True)
            return _finish_validated_recovery(spec, ledger, entry, verification, actual_sha, elapsed())

        if staging is None or not (staging.exists() or staging.is_symlink()):
            raise CliError(
                EXIT_VALIDATION,
                "validated_artifact_missing",
                "Neither the validated staging artifact nor the published output exists",
                staging_path=spec.staging_path,
                output=spec.output,
            )
        actual_sha = _verify_artifact(staging, expected_sha, expected_size, final=False)
        try:
            _publish_no_overwrite(staging, final)
        except CliError as exc:
            if exc.error_code == "output_exists" and (final.exists() or final.is_symlink()):
                try:
                    actual_sha = _verify_artifact(final, expected_sha, expected_size, final=True)
                except CliError as mismatch:
                    return _result(spec, "failed", elapsed(), error=mismatch.as_error()), mismatch.exit_code
                return _finish_validated_recovery(spec, ledger, entry, verification, actual_sha, elapsed())
            ledger.put(spec.job_id, {**entry, "error": exc.as_error(), "updated_at": utc_now()})
            return _result(spec, "failed", elapsed(), error=exc.as_error()), exc.exit_code
        return _finish_validated_recovery(spec, ledger, entry, verification, actual_sha, elapsed())
    except CliError as exc:
        return _result(spec, "failed", elapsed(), error=exc.as_error()), exc.exit_code


def _recovery_failure(
    spec: JobSpec,
    ledger: Ledger,
    previous: dict,
    started: float,
    exc: CliError,
) -> tuple[JobResult, int]:
    current = ledger.get(spec.job_id) or previous
    ledger.put(spec.job_id, {**current, "error": exc.as_error(), "updated_at": utc_now()})
    elapsed_ms = round((time.monotonic() - started) * 1000)
    return _result(spec, "failed", elapsed_ms, error=exc.as_error()), exc.exit_code


def _publish_no_overwrite(staging: Path, final: Path) -> None:
    final.parent.mkdir(parents=True, exist_ok=True)
    try:
        # On Windows os.rename fails when the destination exists.
        os.rename(staging, final)
    except FileExistsError:
        raise CliError(EXIT_INPUT, "output_exists", f"Refusing to overwrite existing output: {final}")
    except OSError as exc:
        raise CliError(EXIT_EXPORT, "publish_failed", f"Could not publish verified export without overwrite: {exc}")


def _set_aside(staging: Path) -> None:
    """Keep an interrupted export's unusable output under another name."""
    if not staging.exists():
        return
    number = 1
    while (aside := staging.with_name(f"{staging.stem}.interrupted-{number}{staging.suffix}")).exists():
        number += 1
    try:
        os.rename(staging, aside)
    except OSError as exc:
        raise CliError(EXIT_INPUT, "staging_locked", f"Cannot move the interrupted export aside: {exc}") from exc


def execute_job(
    spec: JobSpec,
    backend,
    ledger: Ledger,
    timeout: float = 900.0,
    resume: bool = False,
    validator: Callable[[Path, float, str], dict] | None = None,
) -> tuple[JobResult, int]:
    from .media import validate_output

    validator = validator or validate_output
    started = time.monotonic()
    deadline = started + timeout
    final = Path(spec.output)
    staging = Path(spec.staging_path or "")
    previous = ledger.get(spec.job_id)

    def elapsed() -> int:
        return round((time.monotonic() - started) * 1000)

    if previous and previous.get("status") in {"running", "validated"} and previous.get("batch_worker"):
        from .windows import process_active
        if process_active(int(previous["batch_worker"])):
            error = CliError(EXIT_INPUT, "batch_worker_active", "Original batch worker is still running")
            return _result(spec, "failed", elapsed(), error=error.as_error()), EXIT_INPUT

    if resume and previous and previous.get("status") == "success":
        try:
            verification = validator(final, spec.expected_duration, spec.preset)
            digest = (previous.get("verification") or {}).get("sha256")
            if digest and verification.get("sha256") != digest:
                raise CliError(EXIT_VALIDATION, "output_changed", "Output differs from the previously verified file")
            return _result(spec, "skipped", elapsed(), verification=verification), EXIT_OK
        except CliError as exc:
            return _result(spec, "failed", elapsed(), error=exc.as_error()), EXIT_VALIDATION

    if resume and previous and previous.get("status") == "validated":
        return _recover_validated(spec, ledger, previous, started)

    if final.exists() or final.is_symlink():
        error = CliError(EXIT_INPUT, "output_exists", f"Refusing to overwrite existing output: {final}")
        return _result(spec, "failed", elapsed(), error=error.as_error()), EXIT_INPUT

    task = None
    reconciled = False
    if (resume and previous and previous.get("status") == "validation_failed"
            and previous.get("native_row") and (staging.exists() or staging.is_symlink())):
        # Studio finished this task but validation failed (for example a decode
        # timeout). Re-validate the same artifact against the same queue row
        # instead of dead-ending on the leftover staging file.
        previous = {**previous, "status": "timeout", "native_row_verified": True}
    if resume and previous and previous.get("status") in {"running", "timeout"}:
        recovery_status = previous.get("status")
        expected_row = None
        strict_binding = bool(previous.get("native_row_verified"))
        if recovery_status == "running":
            raw_row = previous.get("native_row") or spec.metadata.get("native_row")
            try:
                if raw_row is None or raw_row == {}:
                    expected_row = _discover_native_row(backend, staging)
                else:
                    expected_row = _normalize_native_row(raw_row, staging)
                if expected_row is not None:
                    current = ledger.get(spec.job_id) or previous
                    ledger.put(spec.job_id, {
                        **current,
                        "native_row": expected_row,
                        "native_row_verified": True,
                        "updated_at": utc_now(),
                    })
                    previous = ledger.get(spec.job_id) or previous
                strict_binding = expected_row is not None
            except CliError as exc:
                return _recovery_failure(spec, ledger, previous, started, exc)
        elif strict_binding and previous.get("native_row"):
            try:
                expected_row = _normalize_native_row(previous["native_row"], staging)
            except CliError as exc:
                return _recovery_failure(spec, ledger, previous, started, exc)

        if expected_row is not None:
            spec.metadata["native_row"] = expected_row
        elif recovery_status == "timeout" and previous.get("native_row"):
            spec.metadata["native_row"] = previous["native_row"]

        waiter = getattr(backend, "wait_existing", None)
        if waiter:
            abandoned = False
            try:
                try:
                    task = waiter(spec, deadline)
                    reconciled = task is not None
                except CliError as exc:
                    if exc.error_code not in {"studio_exited", "native_queue_idle"}:
                        raise
                    # Studio crashed or was closed, and only a new submission
                    # restarts its queue. It is first in, first out: the old task
                    # ends before the new one starts writing the same path, and
                    # only the new task's row is accepted below.
                    _set_aside(staging)
                    abandoned = True
            except CliError as exc:
                current = ledger.get(spec.job_id) or previous
                native = current.get("native_row")
                if exc.exit_code == EXIT_TIMEOUT:
                    candidate = exc.details.get("native_row")
                    bound = None
                    try:
                        if candidate:
                            bound = _normalize_native_row(candidate, staging)
                            if expected_row is not None and not _native_rows_match(expected_row, bound):
                                bound = None
                        if bound is None and recovery_status == "running" and expected_row is None:
                            bound = _discover_native_row(backend, staging)
                    except CliError:
                        bound = None
                    if bound is not None:
                        native = bound
                entry = {
                    **current,
                    "status": "timeout" if exc.exit_code == EXIT_TIMEOUT else "failed",
                    "error": exc.as_error(),
                    "native_row": native,
                    "updated_at": utc_now(),
                }
                if recovery_status == "running" and native is not None:
                    entry["native_row_verified"] = True
                ledger.put(spec.job_id, entry)
                status = "timeout" if exc.exit_code == EXIT_TIMEOUT else "failed"
                return _result(spec, status, elapsed(), error=exc.as_error()), exc.exit_code

            if task is not None:
                try:
                    bound = _validate_native_task(
                        task,
                        staging,
                        expected_row if strict_binding else None,
                        require_output_path=recovery_status == "running",
                    )
                except CliError as exc:
                    return _recovery_failure(spec, ledger, previous, started, exc)
                current = ledger.get(spec.job_id) or previous
                ledger.put(spec.job_id, {
                    **current,
                    "native_row": bound,
                    "native_row_verified": bool(current.get("native_row_verified") or recovery_status == "running"),
                    "updated_at": utc_now(),
                })
                previous = ledger.get(spec.job_id) or previous
            elif recovery_status == "running" and not abandoned:
                if expected_row is not None:
                    error = CliError(
                        EXIT_INPUT,
                        "native_row_missing",
                        "The original native queue row bound to this running job could not be found",
                        native_id=expected_row.get("id"),
                    )
                    return _recovery_failure(spec, ledger, previous, started, error)
        elif recovery_status == "running":
            error = CliError(
                EXIT_INPUT,
                "recovery_unavailable",
                "The backend cannot reconcile a running job, so it will not be submitted again",
            )
            return _recovery_failure(spec, ledger, previous, started, error)

    if task is None:
        staging.parent.mkdir(parents=True, exist_ok=True)
        if staging.exists():
            # Never feed Studio an existing staging target. A previous timeout's
            # completed artifact is reconciled above before reaching this point.
            status = (previous or {}).get("status")
            hint = ("Rerun with --resume to reconcile it." if not resume else
                    f"The ledger entry ({status or 'missing'}) has no native queue binding for it, so it cannot be verified automatically; inspect or move it aside, then rerun.")
            error = CliError(EXIT_INPUT, "staging_exists", f"A previous staging file is unaccounted for: {staging}. {hint}",
                             ledger_status=status)
            return _result(spec, "failed", elapsed(), error=error.as_error()), EXIT_INPUT
        ledger.put(spec.job_id, {
            "status": "running", "input": spec.input, "output": spec.output,
            "staging_path": spec.staging_path, "backend": spec.backend,
            "studio_version": spec.studio_version, "preset": spec.preset,
            "source_fingerprint": spec.source_fingerprint,
            "expected_duration": spec.expected_duration, "started_at": utc_now(),
            "raw_source": spec.metadata.get("raw_source"),
            "raw_request": spec.metadata.get("raw_request"),
            **{key: spec.metadata[key] for key in ("batch_source", "batch_window", "batch_worker")
               if key in spec.metadata},
            "range_ticks": spec.metadata["range_ticks"],
        })
        try:
            range_ticks = tuple(spec.metadata["range_ticks"])
            task = backend.export(spec, deadline, target_range=range_ticks)
        except CliError as exc:
            native = None
            if exc.exit_code == EXIT_TIMEOUT:
                candidate = exc.details.get("native_row")
                try:
                    if candidate:
                        native = _normalize_native_row(candidate, staging)
                    if native is None:
                        native = _discover_native_row(backend, staging)
                except CliError:
                    native = None
            entry = {
                **ledger.get(spec.job_id), "status": "timeout" if exc.exit_code == EXIT_TIMEOUT else "failed",
                "error": exc.as_error(), "native_row": native, "updated_at": utc_now(),
            }
            ledger.put(spec.job_id, entry)
            status = "timeout" if exc.exit_code == EXIT_TIMEOUT else "failed"
            return _result(spec, status, elapsed(), error=exc.as_error()), exc.exit_code

    try:
        bound = _validate_native_task(task, staging, require_output_path=True)
        current = ledger.get(spec.job_id) or {}
        ledger.put(spec.job_id, {**current, "native_row": bound, "updated_at": utc_now()})
    except CliError as exc:
        current = ledger.get(spec.job_id) or {}
        ledger.put(spec.job_id, {**current, "status": "failed", "error": exc.as_error(), "updated_at": utc_now()})
        return _result(spec, "failed", elapsed(), error=exc.as_error()), exc.exit_code

    try:
        verification = validator(staging, spec.expected_duration, spec.preset)
        if not isinstance(verification, dict):
            raise CliError(EXIT_VALIDATION, "invalid_verification", "Output validator returned no verification object")
        try:
            artifact_size = staging.stat().st_size
            # validate_output has just hashed this file; any other validator's value is not trusted.
            artifact_sha256 = verification["sha256"] if validator is validate_output else sha256_file(staging)
        except OSError as exc:
            raise CliError(EXIT_VALIDATION, "validated_artifact_unreadable", f"Cannot checkpoint the validated export: {exc}") from exc
    except CliError as exc:
        entry = {**ledger.get(spec.job_id), "status": "validation_failed" if exc.exit_code == EXIT_VALIDATION else "failed", "error": exc.as_error(), "updated_at": utc_now()}
        ledger.put(spec.job_id, entry)
        return _result(spec, "failed", elapsed(), error=exc.as_error()), exc.exit_code

    checkpoint = {
        **ledger.get(spec.job_id), "status": "validated", "output": spec.output,
        "native_id": task.native_id, "native_state": task.state,
        "native_export_id": task.export_id, "native_synthesis_time": task.synthesis_time,
        "verification": verification, "artifact_sha256": artifact_sha256,
        "artifact_size": artifact_size, "validated_at": utc_now(), "updated_at": utc_now(),
        "reconciled": reconciled,
    }
    checkpoint.pop("error", None)
    ledger.put(spec.job_id, checkpoint)

    try:
        _publish_no_overwrite(staging, final)
    except CliError as exc:
        current = ledger.get(spec.job_id) or checkpoint
        ledger.put(spec.job_id, {**current, "error": exc.as_error(), "updated_at": utc_now()})
        return _result(spec, "failed", elapsed(), error=exc.as_error()), exc.exit_code

    finished = utc_now()
    success = {
        **ledger.get(spec.job_id), "status": "success", "output": spec.output,
        "native_id": task.native_id, "native_state": task.state,
        "native_export_id": task.export_id, "native_synthesis_time": task.synthesis_time,
        "verification": verification, "artifact_sha256": artifact_sha256,
        "finished_at": finished, "updated_at": finished, "reconciled": reconciled,
    }
    success.pop("error", None)
    ledger.put(spec.job_id, success)
    return _result(spec, "success", elapsed(), verification=verification), EXIT_OK
