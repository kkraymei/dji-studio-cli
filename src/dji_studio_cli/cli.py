from __future__ import annotations

import argparse
import contextlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from . import PANORAMA_8K, PANORAMA_PRESETS, DEFAULT_PRESET, PANORAMA_PRESET, AVC_PRESET, EIGHT_BIT_PRESET, PRESETS, SUPPORTED_STUDIO_VERSION, __version__
from .draft_verify import verify_draft
from .backend import StudioGuiBackend
from .core import Ledger, execute_job, job_identity, prepare_job
from .errors import (
    CliError, EXIT_EXPORT, EXIT_INPUT, EXIT_OK, EXIT_PARTIAL, EXIT_TIMEOUT,
    EXIT_UNSUPPORTED,
)
from .models import JobResult, JobSpec, last_json_object
from . import ffstage, headless, media, studio, updater
from .host import IS_MAC, desktop as platform, is_system_file, same_name_key

STUDIO_LOCK, exclusive, keep_awake = platform.STUDIO_LOCK, platform.exclusive, platform.keep_awake
close_window, find_dji_window = platform.close_window, platform.find_dji_window
desktop_report, studio_windows_by_desktop = platform.desktop_report, platform.studio_windows_by_desktop
window_process_path = platform.window_process_path


FORBID_GUI_ENV = "DJI_CLI_FORBID_GUI"
# Commands that drive Studio's window and would use the real mouse/keyboard
# without --headless.
GUI_COMMANDS = frozenset({"export", "batch", "create-draft", "apply"})


def gui_forbidden() -> bool:
    return os.environ.get(FORBID_GUI_ENV, "").strip().lower() in {"1", "true", "yes", "on"}


def gui_refusal() -> str:
    return (f"{FORBID_GUI_ENV}=1 forbids the GUI mode, which uses your mouse, keyboard and {'foreground' if IS_MAC else 'clipboard'}. "
            "Add --headless (MCP: headless=true).")


STUDIO_HELD_ENV = "DJI_CLI_STUDIO_HELD"  # set for the export commands that batch and apply start themselves


@contextlib.contextmanager
def hold_studio():
    """Yield True while this command alone may drive Studio (see :func:`_run` for who asks)."""
    with exclusive(STUDIO_LOCK) as free:
        if not free or not IS_MAC:
            yield free
            return
        before = os.environ.get(STUDIO_HELD_ENV)
        os.environ[STUDIO_HELD_ENV] = "1"
        try:
            with keep_awake(display=True):  # a screen that turns off locks itself, and the next clip fails
                yield True
        finally:
            if before is None:
                os.environ.pop(STUDIO_HELD_ENV, None)
            else:
                os.environ[STUDIO_HELD_ENV] = before


def parse_range(value: str | None) -> tuple[int, int] | None:
    if value is None:
        return None
    try:
        left, right = value.split(":", 1)
        start, end = float(left), float(right)
    except ValueError:
        raise CliError(EXIT_INPUT, "invalid_range", "Range must be START:END in seconds, for example 0:3")
    ticks = []
    for seconds in (start, end):
        frames = round(seconds * 30)
        if seconds < 0 or abs(seconds - frames / 30.0) > 1e-6:
            raise CliError(EXIT_INPUT, "invalid_range", "Range bounds must align to the draft's 30 fps project frames")
        ticks.append(frames * 1000)
    if ticks[1] <= ticks[0]:
        raise CliError(EXIT_INPUT, "invalid_range", "Range end must be after range start")
    return ticks[0], ticks[1]


def _print_json(value: dict) -> None:
    print(json.dumps(value, ensure_ascii=False, separators=(",", ":")), flush=True)


def _update_error(args, code: str, message: str) -> int:
    if getattr(args, "json", False):
        _print_json({"status": "error", "error": {"code": code, "message": message}})
    else:
        print(f"error [{code}]: {message}", file=sys.stderr)
    return EXIT_UNSUPPORTED


def cmd_update(args) -> int:
    try:
        return updater.run_update(
            __version__,
            mode=getattr(args, "update_mode", None),
            json_output=getattr(args, "json", False),
            yes=getattr(args, "yes", False),
        )
    except updater.UpdateUnavailable as exc:
        return _update_error(args, "update_helper_missing", str(exc))
    except OSError as exc:
        return _update_error(args, "update_launch_failed",
                             f"could not launch {updater.UPDATE_SCRIPT_NAME}: {exc}")


def _error_result(error: CliError, backend: str = "dji-studio-gui", input_value=None, output=None, version=None, elapsed_ms: int = 0) -> JobResult:
    return JobResult(None, "timeout" if error.exit_code == EXIT_TIMEOUT else "failed", input_value, output, backend, version, elapsed_ms, error.as_error())


def cmd_doctor(args) -> int:
    from . import capabilities
    if getattr(args, "request_permissions", False):
        platform.request_permissions()
    install = studio.find_install()
    window = find_dji_window()
    try:
        drafts = studio.discover_drafts()
    except CliError as exc:
        drafts = []
        draft_error = exc.as_error()
    else:
        draft_error = None
    ffmpeg = media.tool_version("ffmpeg")
    ffprobe = media.tool_version("ffprobe")
    running_path = window_process_path(window[0]) if window else None
    tools_ok = bool(ffmpeg and ffprobe)
    desktop = desktop_report()
    tools = {"ffmpeg": ffmpeg, "ffprobe": ffprobe}
    blockers = studio.native_blockers(install, screen=desktop, tools=tools, require_interactive=True)
    hidden_blockers = studio.native_blockers(install, screen=desktop, tools=tools)
    supported = not blockers
    version_verified = bool(install.get("version_verified"))
    report = {
        "cli_version": __version__,
        "status": "ready" if supported else "unsupported",
        "studio": install,
        "running": {"detected": bool(window), "path": running_path, "window_rect": window[1].__dict__ if window else None},
        "verified_studio_versions": [SUPPORTED_STUDIO_VERSION],
        "blockers": blockers,
        "warnings": (["Studio build has no historical UI validation. Verify a short export before batch use."]
                     if install.get("supported") and not version_verified else []),
        "capability_contract": capabilities.contract(ffmpeg, ffprobe, install, supported),
        "capabilities": {
            "native_studio": {"supported": supported, "requires_studio": True},
            "ffmpeg": {"tools_available": tools_ok, "requires_studio": False,
                       "operations": ["analyze", "effects", "audio", "timeline", "preview", "package"]},
        },
        "backend": {
            "type": "dji-studio-gui",
            "verified": version_verified,
            "verification_scope": "installed_version_in_historical_support_matrix",
            # These two describe the default GUI mode; --headless needs neither
            # (see "headless" and "modes" below).
            "requires_interactive_desktop": True,
            "requires_visible_window": True,
            "modes": {
                "gui": {"default": True, "uses_user_input": True, "requires_visible_window": True,
                        "requires_unlocked_desktop": True},
                "headless": {"default": False, "flag": "--headless", "uses_user_input": False,
                             "requires_visible_window": False,
                             "commands": ["export", "batch", "create-draft"]},
            },
            "native_cli": False,
            "documented_ipc": False,
            "direct_project_edit": False,
            "accepts": ["registered drafts (id, name, folder or .proj), optionally with --range",
                        "raw OSV/MP4/MOV/M4V files (a new draft is created first)",
                        "directories and JSON job manifests (batch)"],
            "raw_source_export": True,
            "raw_source_mode": "creates a new registered Studio draft on the home screen; requires no other draft active",
        },
        "presets": {
            DEFAULT_PRESET: {
                "verified": True,
                "output": {"container": "mp4", "video": "HEVC Main 10 4K 60fps 10-bit", "color": "SDR Rec.709", "audio": "AAC stereo 48kHz"},
                "estimate_mb_per_3s": 38.8,
            },
            AVC_PRESET: {
                "verified": True,
                "input": "8-bit AVC sources where Studio selects H.264 Main",
                "output": {"container": "mp4", "video": "H.264 Main 4K60 8-bit", "audio": "AAC stereo 48kHz"},
            },
            PANORAMA_8K: {
                "verified": True,
                "output": {"container": "mp4", "video": "native panorama 7680x3840 60fps", "audio": "AAC stereo 48kHz"},
            },
            PANORAMA_PRESET: {
                "verified": True,
                "output": {"container": "mp4", "video": "native panorama 6K60", "color": "SDR Rec.709", "audio": "AAC stereo 48kHz"},
                "input": "raw OSV, or a panorama draft with a marked region or a full-timeline --range",
            },
        },
        "tools": {
            "ffmpeg": {"available": bool(ffmpeg), "version": ffmpeg},
            "ffprobe": {"available": bool(ffprobe), "version": ffprobe},
        },
        "desktop": desktop,
        "headless": {
            "available": True,
            "ready": not hidden_blockers,
            "blockers": hidden_blockers,
            "flag": "--headless",
            "desktop": f"WinSta0\\{headless.DESKTOP_NAME}",
            "requires_unlocked_desktop": False,
            "studio_windows_by_desktop": studio_windows_by_desktop(),
            "verified": [
                "registered-draft export (standard preset)",
                "raw OSV export (panorama 6K)",
                "raw OSV export (panorama-8k)",
                "create-draft (two clips; ten OSV clips, 403 s, library scrolling)",
                "full-timeline panorama export of a 403 s draft",
                "manifest batch across drafts",
                "--resume after a timeout, and after Studio was killed while encoding",
                "crash-recovery and missing-proxy dialogs (declined automatically)",
                "locked desktop with the display off (export and create-draft)",
            ],
            "unverified": ["a real update prompt (only a simulated one was dismissed)",
                           "first-use tutorials (reported as studio_dialog_blocking if not recognised)"],
        },
        "drafts": drafts,
        "drafts_error": draft_error,
        "environment": studio.environment_summary(),
    }
    if IS_MAC:
        _describe_mac(report)
    if args.json:
        _print_json(report)
    else:
        print(f"dji-studio {__version__}: {report['status']}")
        for warning in report["warnings"]:
            print(f"Warning: {warning}")
        for issue in blockers:
            print(f"{issue['code']}: {issue['message']}")
        print(f"Studio {install.get('version')}: {install.get('worker')}")
        print("Backend: dji-studio-gui " + (
              "(uses the mouse, keyboard and foreground while it works in Studio, not while encoding; "
              "--headless keeps Studio on a private display)" if IS_MAC else
              "(default mode needs a visible, unlocked desktop; "
              f"--headless runs Studio on WinSta0\\{headless.DESKTOP_NAME} without user input)"))
        print(f"Tools: ffmpeg={'ok' if ffmpeg else 'missing'}, ffprobe={'ok' if ffprobe else 'missing'}")
        if IS_MAC:
            reframe = report["tools"]["reframe"]
            print(f"Reframe: {reframe['engine']}" + (f" ({reframe['hint']})" if "hint" in reframe else ""))
            granted = desktop["permissions"]
            if desktop.get("accessibility_limited"):
                print("Accessibility covers chosen programs only: use --headless" + (
                      " (ready)" if report["headless"]["ready"] else ""))
            print(f"Desktop: {desktop['width']}x{desktop['height']} points, {'unlocked' if desktop['interactive'] else 'LOCKED'}; "
                  + ", ".join(f"{name.replace('_', ' ')} {'allowed' if ok else 'NOT ALLOWED'}" for name, ok in granted.items()))
        else:
            print(f"Desktop: {desktop['width']}x{desktop['height']} @ {desktop['scale_percent']}%, "
                  f"{'verified' if desktop['verified'] else 'NOT the verified 3840x2160 @ 250% layout'}, "
                  f"{'unlocked' if desktop['interactive'] else 'LOCKED'}")
        print(f"Drafts: " + (", ".join(f"{d['name']} (#{d['id']})" for d in drafts) or "none"))
    return EXIT_OK if supported else EXIT_UNSUPPORTED


REFRAME_HINT = ("effects.reframe works on the CPU. It uses the GPU once ffmpeg has v360_vulkan and libplacebo "
                "(Homebrew: ffmpeg-full) and a Vulkan 1.3 driver (Homebrew: molten-vk)")


def _describe_mac(report: dict) -> None:
    """What differs on macOS in the doctor report."""
    report["backend"]["modes"]["headless"].update(
        requires_unlocked_desktop=True,
        borrows_pointer="for about a tenth of a second per click in Studio's dialogs, only while the mouse rests")
    report["backend"]["requires_permissions"] = ["accessibility", "screen_recording"]
    report["backend"]["accepts"][0] = "registered drafts (id, name or folder), optionally with --range (default: the whole timeline)"
    gpu = ffstage.vulkan_device() is not None
    report["tools"]["reframe"] = {"engine": "gpu" if gpu else "cpu", **({} if gpu else {"hint": REFRAME_HINT})}
    report["presets"].pop(AVC_PRESET)
    report["presets"][EIGHT_BIT_PRESET] = {
        "verified": True, "input": "8-bit sources, for which Studio cannot switch to 10 bits",
        "output": {"container": "mp4", "video": "HEVC Main 4K60 8-bit", "color": "SDR Rec.709", "audio": "AAC stereo 48kHz"}}
    report["headless"] = {"available": True, "flag": "--headless", "desktop": "a private virtual display",
                          "ready": report["headless"]["ready"], "blockers": report["headless"]["blockers"],
                          "requires_unlocked_desktop": True}


def _validate_preset(value: str) -> None:
    if IS_MAC and value == AVC_PRESET:
        raise CliError(EXIT_INPUT, "preset_unsupported",
                       f"DJI Studio on macOS writes 8-bit material as HEVC, never H.264; use {EIGHT_BIT_PRESET!r}")
    if value not in PRESETS:
        raise CliError(EXIT_INPUT, "preset_unsupported", f"Unverified preset {value!r}; supported presets are {', '.join(map(repr, PRESETS))}")


def _build_backend() -> StudioGuiBackend:
    if IS_MAC:
        from .macbackend import MacStudioBackend
        return MacStudioBackend()
    return StudioGuiBackend()


def _raw_identity(raw_source, final, preset, target_range, backend):
    try:
        stat = raw_source.stat()
    except OSError as exc:
        raise CliError(EXIT_INPUT, "material_unreadable", str(exc)) from exc
    request = {
        "path": studio.normalize_win_path(raw_source),
        "size": stat.st_size, "mtime_ns": stat.st_mtime_ns,
        "range": list(target_range) if target_range else None,
    }
    ledger = Ledger(final.parent)
    request_key = json.dumps(request, sort_keys=True)
    jid = job_identity(f"raw:{backend.name}:{request_key}", preset,
                       backend.version, final, target_range or (0, 0))
    return ledger, jid, request


def cmd_export(args) -> int:
    started = time.monotonic()
    backend_name = "dji-studio-gui"
    backend = None
    try:
        _validate_preset(args.preset)
        if args.timeout <= 0:
            raise CliError(EXIT_INPUT, "invalid_timeout", "--timeout must be positive")
        deadline = started + args.timeout
        target_range = parse_range(args.range)
        backend = _build_backend()
        candidate = Path(args.input).expanduser()
        raw_source = candidate.resolve() if candidate.is_file() and candidate.suffix.lower() in {".osv", ".mp4", ".mov", ".m4v"} else None
        if raw_source is not None:
            final = Path(args.output).expanduser().resolve()
            if final.suffix.lower() != ".mp4":
                raise CliError(EXIT_INPUT, "invalid_output", "Output must end with .mp4")
            ledger, jid, request = _raw_identity(raw_source, final, args.preset, target_range, backend)
            previous = ledger.get(jid) if args.resume else None
            if previous and previous.get("status") in {"success", "running", "timeout", "validated", "validation_failed"}:
                actual_range = tuple(previous["range_ticks"])
                spec = JobSpec(
                    jid, previous["input"], str(final), backend.name, backend.version,
                    args.preset, previous["source_fingerprint"], previous["expected_duration"],
                    str(ledger.state_dir / "staging" / f"{jid}.mp4"),
                )
            else:
                if final.exists() or Path(args.output).expanduser().is_symlink():
                    raise CliError(EXIT_INPUT, "output_exists", f"Refusing to overwrite existing output: {final}")
                import_path = media.studio_import_path(raw_source, ledger.state_dir)
                backend.export_folder = ledger.state_dir / "staging"  # macOS: Studio starts with it
                draft = backend.create_draft([import_path], deadline)
                if target_range is None or target_range == (0, draft.timeline_ticks):
                    draft = backend.mark_full_range(draft, deadline)
                    actual_range = (draft.range_in, draft.range_out)
                elif args.preset in PANORAMA_PRESETS:
                    raise CliError(
                        EXIT_UNSUPPORTED, "panorama_partial_range_needs_draft",
                        f"Raw panorama draft {draft.draft_id} was created. Its full timeline was not auto-exported; mark a partial range in Studio or pass the complete timeline duration.",
                        draft_id=draft.draft_id,
                    )
                else:
                    draft = backend._drive_range(draft, *target_range)
                    actual_range = (draft.range_in, draft.range_out)
                spec = prepare_job(draft, args.output, backend.name, backend.version, args.preset, actual_range, allow_existing=args.resume)
                spec.job_id = jid
                spec.staging_path = str(ledger.state_dir / "staging" / f"{jid}.mp4")
            spec.metadata.update(raw_source=str(raw_source), raw_request=request)
            batch_source = os.environ.get("DJI_CLI_BATCH_SOURCE")
            if batch_source and raw_source.is_relative_to(Path(batch_source)):
                window = find_dji_window()
                if window:
                    spec.metadata.update(batch_source=batch_source, batch_window=window[0],
                                         batch_worker=os.getpid())
        else:
            draft = studio.read_draft(args.input)
            spec = prepare_job(draft, args.output, backend.name, backend.version, args.preset, target_range, allow_existing=args.resume)
            actual_range = target_range or (draft.range_in, draft.range_out)
        spec.metadata.update({"range_ticks": actual_range})
        ledger = Ledger(Path(spec.output).parent)
        if time.monotonic() >= deadline:
            raise CliError(EXIT_TIMEOUT, "draft_timeout", "Timeout before native export")
    except CliError as exc:
        result = _error_result(exc, backend_name, args.input, args.output, getattr(backend, "version", None), round((time.monotonic() - started) * 1000))
        if args.json:
            _print_json(result.public())
        else:
            print(f"error [{exc.error_code}]: {exc.message}", file=sys.stderr)
        return exc.exit_code

    # execute_job reads the actual range from metadata, including a requested one.
    if raw_source is None and target_range is not None and not (draft.range_enabled and (draft.range_in, draft.range_out) == actual_range):
        spec.metadata["target_range"] = True
    result, code = execute_job(spec, backend, ledger, timeout=deadline - time.monotonic(), resume=args.resume)
    result.elapsed_ms = round((time.monotonic() - started) * 1000)
    if args.json:
        _print_json(result.public())
    elif result.status in {"success", "skipped"}:
        v = result.verification or {}
        print(f"{result.status}: {result.output} ({v.get('size_bytes', 0)} bytes, {result.elapsed_ms} ms)")
    else:
        error = result.error or {}
        print(f"{result.status}: [{error.get('code', 'error')}] {error.get('message', 'export failed')}", file=sys.stderr)
    return code


def cmd_verify_draft(args) -> int:
    try:
        report = verify_draft(Path(args.project), [Path(item) for item in args.materials])
    except CliError as exc:
        if args.json:
            _print_json({"type": "draft_verification", "status": "failed", "error": exc.as_error()})
        else:
            print(f"error [{exc.error_code}]: {exc.message}", file=sys.stderr)
        return exc.exit_code
    if args.json:
        _print_json({"type": "draft_verification", "status": "success", **report})
    else:
        print(f"verified {report['clip_count']} clip(s), {report['total_seconds']:.3f}s")
    return EXIT_OK


def cmd_create_draft(args) -> int:
    started = time.monotonic()
    backend = None
    try:
        if args.timeout <= 0:
            raise CliError(EXIT_INPUT, "invalid_timeout", "--timeout must be positive")
        backend = _build_backend()
        materials = [str(Path(item).expanduser().resolve()) for item in args.materials]
        draft = backend.create_draft(materials, started + args.timeout)
        payload = {
            "type": "draft", "status": "success", "draft_id": draft.draft_id, "name": draft.name,
            "root": draft.root, "project": draft.project_path, "fragments": draft.fragments,
            "timeline_ticks": draft.timeline_ticks, "timeline_seconds": draft.timeline_seconds,
            "elapsed_ms": round((time.monotonic() - started) * 1000),
        }
        if args.json:
            _print_json(payload)
        else:
            print(f"created draft #{draft.draft_id} {draft.name}: {len(draft.fragments)} clip(s), {draft.timeline_seconds:.3f}s")
        return EXIT_OK
    except CliError as exc:
        payload = {"type": "draft", "status": "timeout" if exc.exit_code == EXIT_TIMEOUT else "failed", "error": exc.as_error(), "elapsed_ms": round((time.monotonic() - started) * 1000)}
        if args.json:
            _print_json(payload)
        else:
            print(f"error [{exc.error_code}]: {exc.message}", file=sys.stderr)
        return exc.exit_code


def _result_summary(results: list[tuple[JobResult, int]], elapsed_ms: int) -> tuple[dict, int]:
    succeeded = sum(1 for r, _ in results if r.status == "success")
    skipped = sum(1 for r, _ in results if r.status == "skipped")
    succeeded_or_skipped = succeeded + skipped
    failed = len(results) - succeeded_or_skipped
    if failed == 0:
        code = EXIT_OK
    elif succeeded_or_skipped:
        code = EXIT_PARTIAL
    else:
        code = next((c for _r, c in results if c != EXIT_OK), EXIT_EXPORT)
    summary = {
        "type": "summary", "total": len(results), "succeeded": succeeded, "skipped": skipped,
        "failed": failed, "partial": bool(succeeded_or_skipped and failed), "exit_code": code, "elapsed_ms": elapsed_ms,
    }
    return summary, code


def run_batch_specs(items: list[tuple[JobSpec | None, CliError | None]], backend, ledger: Ledger, timeout: float, resume: bool, emit, validator=None) -> tuple[list[tuple[JobResult, int]], dict, int]:
    started = time.monotonic()
    results: list[tuple[JobResult, int]] = []
    opened_by_batch: set[int] = set()
    encoder_may_run = False
    gui = getattr(backend, "name", "") == "dji-studio-gui"
    open_before_batch = set(studio.active_draft_ids()) if gui and find_dji_window() else set()
    for spec, preparation_error in items:
        if preparation_error is None and gui:
            target = spec.metadata.get("draft_id")
            active = studio.active_draft_ids()
            # Switching drafts needs Studio's home screen. Only a draft this
            # batch opened itself is closed, and never while an earlier item
            # may still be encoding in Studio's queue.
            if (active and active != [target] and set(active) <= opened_by_batch
                    and not encoder_may_run and not _close_test_studio()):
                preparation_error = CliError(EXIT_EXPORT, "studio_close_failed",
                                             "Studio did not close before switching to the next draft")
        if preparation_error is not None:
            result = _error_result(preparation_error, getattr(backend, "name", "dji-studio-gui"))
            code = preparation_error.exit_code
        else:
            try:
                result, code = execute_job(spec, backend, ledger, timeout=timeout, resume=resume, validator=validator)
            except Exception as exc:  # Keep a batch alive if one item hits an unexpected backend error.
                error = CliError(EXIT_EXPORT, "internal_error", f"{type(exc).__name__}: {exc}")
                result = JobResult(spec.job_id, "failed", spec.input, spec.output, spec.backend, spec.studio_version, 0, error.as_error())
                code = EXIT_EXPORT
            draft_id = spec.metadata.get("draft_id")
            if isinstance(draft_id, int) and draft_id not in open_before_batch:
                opened_by_batch.add(draft_id)
            if result.status == "timeout":
                encoder_may_run = True
        results.append((result, code))
        emit(result.public())
    summary, code = _result_summary(results, round((time.monotonic() - started) * 1000))
    emit(summary)
    return results, summary, code


def _manifest_batch_items(manifest: Path, output_dir: Path, preset: str, backend, allow_existing: bool = False) -> list[tuple[JobSpec | None, CliError | None]]:
    try:
        payload = json.loads(manifest.read_text(encoding="utf-8-sig"))
        entries = payload.get("jobs") if isinstance(payload, dict) else payload
        if not isinstance(entries, list):
            raise ValueError("manifest must be a JSON array or an object with a jobs array")
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        return [(None, CliError(EXIT_INPUT, "manifest_invalid", f"Cannot read batch manifest: {exc}"))]
    items: list[tuple[JobSpec | None, CliError | None]] = []
    for index, entry in enumerate(entries, 1):
        try:
            if not isinstance(entry, dict) or not entry.get("input"):
                raise CliError(EXIT_INPUT, "manifest_entry_invalid", f"Job #{index} needs an input draft")
            draft = studio.read_draft(entry["input"])
            output = Path(entry.get("output") or f"{draft.name}.mp4")
            if not output.is_absolute():
                output = output_dir / output
            target_range = None
            if "range" in entry:
                if isinstance(entry["range"], list) and len(entry["range"]) == 2:
                    target_range = (int(round(float(entry["range"][0]) * 30000)), int(round(float(entry["range"][1]) * 30000)))
                else:
                    target_range = parse_range(str(entry["range"]))
            item_preset = entry.get("preset", preset)
            _validate_preset(item_preset)
            spec = prepare_job(draft, output, backend.name, backend.version, item_preset, target_range, allow_existing=allow_existing)
            items.append((spec, None))
        except CliError as exc:
            items.append((None, exc))
        except (TypeError, ValueError) as exc:
            items.append((None, CliError(EXIT_INPUT, "manifest_entry_invalid", f"Job #{index}: {exc}")))
    if not items:
        items.append((None, CliError(EXIT_INPUT, "batch_empty", "Batch manifest has no jobs")))
    return items


def _close_test_studio(wait_seconds: float = 7.0) -> bool:
    """Close Studio's main window by message; never sends keys to the foreground."""
    if IS_MAC:
        return platform.quit_studio(wait_seconds)
    found = find_dji_window()
    if not found:
        return True
    hwnd, _rect = found
    close_window(hwnd)
    deadline = time.monotonic() + wait_seconds
    while time.monotonic() < deadline:
        if not find_dji_window():
            # Studio still flushes its project index after the window vanishes.
            time.sleep(3.0)
            return True
        time.sleep(0.25)
    return False


def relay_screenshots(stderr: str | None) -> None:
    """Pass on where an export child on macOS saved pictures of what went wrong."""
    for line in (stderr or "").splitlines() if IS_MAC else ():
        if line.startswith("Studio screenshot saved to "):
            print(line, file=sys.stderr, flush=True)


def _run_raw_batch(source: Path, output_dir: Path, args) -> int:
    """Export original files one by one through fresh GUI-created drafts."""
    started = time.monotonic()
    emit = (lambda obj: _print_json(obj)) if args.json else (lambda obj: print(format_batch_human(obj), flush=True))
    def reject(code, name, message):
        error = CliError(code, name, message)
        result = _error_result(error, input_value=str(source), output=str(output_dir))
        emit(result.public())
        emit(_result_summary([(result, code)], round((time.monotonic() - started) * 1000))[0])
        return code

    if source.resolve() == output_dir.resolve():
        return reject(EXIT_INPUT, "batch_same_directory", "Use a separate output directory")
    files = sorted(p for p in source.rglob("*") if p.is_file()
                   and ".dji-studio-cli" not in p.parts
                   and not is_system_file(p.relative_to(source))
                   and not (output_dir != source and output_dir.is_relative_to(source) and p.is_relative_to(output_dir))
                   and p.suffix.lower() in {".osv", ".mp4", ".mov", ".m4v"})
    if not files:
        error = CliError(EXIT_INPUT, "batch_empty", f"No video files found under {source}")
        emit(_error_result(error, input_value=str(source), output=str(output_dir)).public())
        emit({"type": "summary", "total": 0, "succeeded": 0, "skipped": 0, "failed": 1, "partial": False, "exit_code": EXIT_INPUT, "elapsed_ms": 0})
        return EXIT_INPUT
    targets = [(output_dir / f.relative_to(source)).with_suffix(".mp4").resolve() for f in files]
    if len({same_name_key(target) for target in targets}) != len(files):
        return reject(EXIT_INPUT, "batch_output_conflict", "Multiple source files map to the same MP4")
    current = find_dji_window()
    recovering = None
    if current and args.resume:
        backend = _build_backend()
        active = studio.active_draft_ids()
        for material, target in zip(files, targets):
            ledger, jid, _ = _raw_identity(material.resolve(), target, args.preset, parse_range(args.range), backend)
            entry = ledger.get(jid) or {}
            if (entry.get("status") in {"running", "timeout", "validated", "validation_failed"} and entry.get("batch_window") == current[0]
                    and entry.get("batch_source") == str(source) and len(active) == 1
                    and Path(entry["input"]) == studio.app_paths()["projects"] / str(active[0])
                    and (entry.get("status") != "timeout" or (entry.get("native_row") or {}).get("id") is not None)):
                recovering = material
                break
    if current and not recovering:
        return reject(EXIT_UNSUPPORTED, "studio_must_be_closed", "Studio is not the timed-out window for this batch")
    if recovering:
        files.remove(recovering)
        files.insert(0, recovering)
    results: list[tuple[JobResult, int]] = []
    for material in files:
        relative = material.relative_to(source)
        output = (output_dir / relative).with_suffix(".mp4")
        if output.exists() and not args.resume:
            error = CliError(EXIT_INPUT, "output_exists", f"Refusing to overwrite existing output: {output}")
            payload = _error_result(error, input_value=str(material), output=str(output)).public()
            emit(payload)
            results.append((JobResult(None, "failed", str(material), str(output), "dji-studio-gui", None, 0, error.as_error()), EXIT_INPUT))
            continue
        if material != recovering:
            _close_test_studio()
        command = [sys.executable, "-m", "dji_studio_cli", "export", str(material), "--preset", args.preset, "--output", str(output), "--timeout", str(args.timeout), "--json"]
        if args.range:
            command += ["--range", args.range]
        if args.resume:
            command.append("--resume")
        child_started = time.monotonic()
        completed = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", errors="replace",
                                   env={**os.environ, "DJI_CLI_BATCH_SOURCE": str(source)})
        relay_screenshots(getattr(completed, "stderr", None))
        payload = last_json_object(completed.stdout)
        if payload is None:
            error = CliError(EXIT_EXPORT, "raw_batch_child_failed", (completed.stderr or "raw export child failed").strip()[:500])
            payload = _error_result(error, input_value=str(material), output=str(output)).public()
        payload["elapsed_ms"] = round((time.monotonic() - child_started) * 1000)
        emit(payload)
        results.append((JobResult.from_payload(payload), completed.returncode))
        crashed = (payload.get("error") or {}).get("code") == "raw_batch_child_failed"
        if completed.returncode == EXIT_TIMEOUT or crashed:
            # Bind an interrupted batch to this exact Studio session.
            window = find_dji_window()
            jid = payload.get("job_id")
            if window and crashed:
                _, jid, _ = _raw_identity(material.resolve(), output.resolve(), args.preset,
                                          parse_range(args.range), _build_backend())
            if window and jid:
                ledger = Ledger(output.parent)
                entry = ledger.get(jid)
                if entry and entry.get("status") in {"running", "timeout", "validated"}:
                    ledger.put(jid, {**entry, "batch_window": window[0], "batch_source": str(source)})
            break
        if completed.returncode != EXIT_OK and (material == recovering or not payload.get("status")):
            # The original encoder may still be running.
            break
    else:
        _close_test_studio()
    summary, code = _result_summary(results, round((time.monotonic() - started) * 1000))
    summary["unprocessed"] = len(files) - len(results)
    emit(summary)
    return code


def cmd_batch(args) -> int:
    started = time.monotonic()
    backend = None
    output_dir = Path(args.output_dir).expanduser().resolve()
    emit = (lambda obj: _print_json(obj)) if args.json else (lambda obj: print(format_batch_human(obj), flush=True))
    try:
        _validate_preset(args.preset)
        if args.timeout <= 0:
            raise CliError(EXIT_INPUT, "invalid_timeout", "--timeout must be positive")
        if args.range is not None:
            target_range = parse_range(args.range)
        else:
            target_range = None
        output_dir.mkdir(parents=True, exist_ok=True)
        backend = _build_backend()
        ledger = Ledger(output_dir)
        source = Path(args.source).expanduser().resolve()
        if source.is_file() and source.suffix.lower() == ".json":
            items = _manifest_batch_items(source, output_dir, args.preset, backend, allow_existing=args.resume)
            for spec, error in items:
                if spec is not None and target_range is not None:
                    spec.metadata["range_ticks"] = target_range
                    spec.expected_duration = (target_range[1] - target_range[0]) / 30000.0
                    spec.metadata["target_range"] = True
                    spec.job_id = job_identity(spec.source_fingerprint, spec.preset, spec.studio_version, Path(spec.output), target_range)
                    spec.staging_path = str(ledger.state_dir / "staging" / f"{spec.job_id}.mp4")
        elif source.is_dir():
            return _run_raw_batch(source, output_dir, args)
        else:
            raise CliError(EXIT_INPUT, "batch_source_invalid", "Batch source must be a material directory or prepared-draft JSON manifest")
    except CliError as exc:
        result = _error_result(exc, getattr(backend, "name", "dji-studio-gui"))
        if args.json:
            _print_json(result.public())
            summary = {"type": "summary", "total": 1, "succeeded": 0, "skipped": 0, "failed": 1, "partial": False, "exit_code": exc.exit_code, "elapsed_ms": round((time.monotonic() - started) * 1000)}
            _print_json(summary)
        else:
            print(f"error [{exc.error_code}]: {exc.message}", file=sys.stderr)
        return exc.exit_code

    _results, _summary, code = run_batch_specs(items, backend, ledger, args.timeout, args.resume, emit)
    return code


def format_batch_human(obj: dict) -> str:
    if obj.get("type") == "summary":
        return f"summary: {obj['succeeded']} succeeded, {obj['skipped']} skipped, {obj['failed']} failed (exit {obj['exit_code']})"
    if obj.get("status") in {"success", "skipped"}:
        return f"{obj.get('job_id')}: {obj['status']} -> {obj.get('output')}"
    error = obj.get("error") or {}
    return f"{obj.get('job_id')}: {obj.get('status')} [{error.get('code', 'error')}] {error.get('message', '')}"


HEADLESS_HELP = ("run Studio on a private virtual display; never uses your keyboard, foreground or clipboard, and the pointer "
                 "only for a tenth of a second per click in Studio's dialogs, while your mouse rests" if IS_MAC else
                 "run Studio on a private hidden desktop driven by window messages; never uses your mouse, keyboard, foreground or clipboard")


UPDATE_HELP_EPILOG = (
    "更新:\n"
    "  dji-studio update [--check | --rollback | --auto] [--json] [--yes]\n"
    "  默认执行升级；共享更新器 creative_update.py 与说明 UPDATE.md 位于安装根目录。\n"
    f"  设置 {updater.AUTO_CHECK_ENV}=1 后，交互式运行会静默检查，并只在 stderr 提醒（0/false/no/off 关闭）。"
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dji-studio",
        description="Drive the locally installed DJI Studio with verified presets and machine-readable results.",
        epilog=UPDATE_HELP_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"dji-studio {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    doctor = sub.add_parser("doctor", help="report installation, backend, tools, and drafts")
    doctor.add_argument("--json", action="store_true")
    if IS_MAC:
        doctor.add_argument("--request-permissions", action="store_true",
                            help="have macOS ask for Accessibility and Screen Recording if they are missing")
    doctor.set_defaults(func=cmd_doctor)
    from . import capabilities
    describe = sub.add_parser("describe", help="JSON backend contract; no Studio or draft access")
    describe.add_argument("--json", action="store_true", help="accepted for symmetry; always JSON")
    describe.set_defaults(func=capabilities.cmd_describe)

    export = sub.add_parser("export", help="export a Studio draft or original video through the native GUI")
    export.add_argument("input", help="registered draft name/id, project directory, .proj path, or original video")
    export.add_argument("--output", "-o", required=True, help="new .mp4 path, never overwritten")
    export.add_argument("--preset", default=DEFAULT_PRESET)
    export.add_argument("--range", help="optional marked region START:END in project seconds (30 fps frames), e.g. 0:3")
    export.add_argument("--timeout", type=float, default=900.0, help="overall timeout in seconds")
    export.add_argument("--resume", action="store_true", help="verify/reconcile an earlier job for this exact target")
    export.add_argument("--json", action="store_true")
    export.add_argument("--headless", action="store_true", help=HEADLESS_HELP)
    export.set_defaults(func=cmd_export)

    verify = sub.add_parser("verify-draft", help="check a saved .proj against ordered source files without opening Studio")
    verify.add_argument("project", help="path to a saved .proj file")
    verify.add_argument("materials", nargs="+", help="expected original videos in timeline order")
    verify.add_argument("--json", action="store_true")
    verify.set_defaults(func=cmd_verify_draft)

    create = sub.add_parser("create-draft", help="create a new Studio draft from original video files and append them in order")
    create.add_argument("materials", nargs="+", help="original video paths (.OSV/.MP4/.MOV/.M4V), appended in the given order")
    create.add_argument("--timeout", type=float, default=240.0, help="GUI creation timeout in seconds")
    create.add_argument("--json", action="store_true")
    create.add_argument("--headless", action="store_true", help=HEADLESS_HELP)
    create.set_defaults(func=cmd_create_draft)

    batch = sub.add_parser("batch", help="serially export a JSON manifest of prepared drafts or export a raw material directory")
    batch.add_argument("source", help="prepared-draft JSON manifest or raw material directory")
    batch.add_argument("--output-dir", required=True)
    batch.add_argument("--resume", action="store_true")
    batch.add_argument("--preset", default=DEFAULT_PRESET)
    batch.add_argument("--range", help="optional START:END override for manifest jobs")
    batch.add_argument("--timeout", type=float, default=900.0, help="per-item timeout in seconds")
    batch.add_argument("--json", action="store_true")
    batch.add_argument("--headless", action="store_true", help=HEADLESS_HELP)
    batch.set_defaults(func=cmd_batch)

    from . import workflow
    from . import analysis
    analyze = sub.add_parser("analyze", help="read-only: silences, non-silent segments and (optionally) scene cuts of a media file")
    analyze.add_argument("input", help="video file")
    analyze.add_argument("--noise-db", type=float, default=-35.0, help="silence threshold in dBFS (default -35)")
    analyze.add_argument("--min-silence", type=float, default=0.5, help="shortest silence in seconds (default 0.5)")
    analyze.add_argument("--pad", type=float, default=0.15, help="seconds kept around non-silent intervals (default 0.15)")
    analyze.add_argument("--min-keep", type=float, default=0.3, help="drop non-silent segments shorter than this (default 0.3)")
    analyze.add_argument("--scenes", action="store_true", help="also detect scene cuts (decodes the video; slower)")
    analyze.add_argument("--scene-threshold", type=float, default=10.0, help="scdet threshold 0-100 (default 10)")
    analyze.add_argument("--level", action="store_true", help="also measure how far a 360 panorama is tilted and turned (slow; needs numpy)")
    analyze.add_argument("--timeout", type=float, default=1800.0, help="per-pass timeout in seconds")
    analyze.add_argument("--json", action="store_true")
    analyze.set_defaults(func=analysis.cmd_analyze)
    from . import delivery
    package = sub.add_parser("package", help="preview a shareable H.264/AAC MP4; --apply publishes a new file")
    package.add_argument("input", help="local MP4/MOV with one H.264 video stream")
    package.add_argument("--output", "-o", required=True, help="new delivery .mp4 (never overwrites)")
    package.add_argument("--audio", help="optional duration-matched mono/stereo finished mix, replacing source audio")
    package.add_argument("--audio-kbps", type=int, default=320)
    package.add_argument("--timeout", type=float, default=1800, help="maximum seconds per pass")
    package.add_argument("--apply", action="store_true")
    package.add_argument("--json", action="store_true")
    package.set_defaults(func=delivery.cmd_package)
    plan = sub.add_parser("plan", help="read-only: show what a workflow spec would render, every parameter change, and the plan hash to approve")
    plan.add_argument("spec", help="workflow spec (UTF-8 JSON)")
    plan.add_argument("--json", action="store_true")
    plan.set_defaults(func=workflow.cmd_plan)
    from . import preview
    preview_cmd = sub.add_parser("preview", help="read-only rough cut and optional selected audio measurements; no native stages")
    preview_cmd.add_argument("spec")
    preview_cmd.add_argument("--loudness", action="store_true", help="measure full and selected clip audio separately")
    preview_cmd.add_argument("--json", action="store_true", help="accepted for symmetry; always JSON")
    preview_cmd.set_defaults(func=preview.cmd_preview)

    apply = sub.add_parser("apply", help="run a workflow spec, only if its current plan matches the approved hash")
    apply.add_argument("spec", help="workflow spec (UTF-8 JSON)")
    apply.add_argument("--approve", required=True, help="plan_hash (or its first 12+ characters) from an approved plan")
    apply.add_argument("--json", action="store_true")
    apply.add_argument("--headless", action="store_true", help=HEADLESS_HELP)
    apply.set_defaults(func=workflow.cmd_apply)

    outputs = sub.add_parser("outputs", help="read-only: one JSON object with the spec's current output files (outputs[], xml[]), for piping to other CLIs such as 'adobe pr import --files -'")
    outputs.add_argument("spec", help="workflow spec (UTF-8 JSON)")
    outputs.add_argument("--json", action="store_true", help="accepted for symmetry; output is always JSON")
    outputs.set_defaults(func=workflow.cmd_outputs)

    update = sub.add_parser(
        "update",
        help="check for, install, or roll back CLI updates",
        description=f"Run the shared updater for project {updater.PROJECT_ID!r} at CLI version {__version__}.",
        epilog=(
            f"Default action: upgrade. Calls {updater.UPDATE_SCRIPT_NAME} in the installation root with "
            f"project {updater.PROJECT_ID!r} and version {__version__!r}.\n"
            f"Set {updater.AUTO_CHECK_ENV}=1 to enable a quiet interactive check before ordinary commands "
            "(0/false/no/off disable it); automatic reminders use stderr only. "
            "See UPDATE.md for release and rollback details."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    update_mode = update.add_mutually_exclusive_group()
    update_mode.add_argument("--check", dest="update_mode", action="store_const", const="check",
                             help="check for an available update without installing it")
    update_mode.add_argument("--rollback", dest="update_mode", action="store_const", const="rollback",
                             help="roll back to the previous installed version")
    update_mode.add_argument("--auto", dest="update_mode", action="store_const", const="auto",
                             help="run silently, passing reminders only to stderr")
    update.add_argument("--json", action="store_true", help="use the updater's machine-readable JSON output")
    update.add_argument("--yes", action="store_true", help="confirm the selected action without prompting")
    update.set_defaults(func=cmd_update, update_mode=None)
    return parser


def main(argv: list[str] | None = None) -> int:
    # JSON on stdout is always UTF-8, including when redirected on a Chinese
    # Windows code page where Python's legacy pipe encoding would be gbk.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    parser = build_parser()
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    args = parser.parse_args(raw_argv)
    # Automatic checks are opt-in, interactive-only, quiet, and non-fatal.
    updater.maybe_auto_check(args.command, __version__)
    # apply decides itself (workflow.cmd_apply): a plan with only ffmpeg stages
    # never opens Studio and needs no --headless.
    if args.command in GUI_COMMANDS - {"apply"} and not getattr(args, "headless", False) and not headless.is_child() and gui_forbidden():
        error = CliError(EXIT_UNSUPPORTED, "gui_forbidden",
                         gui_refusal())
        if getattr(args, "json", False):
            _print_json(_error_result(error, input_value=getattr(args, "input", None) or getattr(args, "source", None) or getattr(args, "spec", None)).public())
            if args.command in {"batch", "apply"}:
                _print_json({"type": "summary", "total": 0, "succeeded": 0, "skipped": 0, "failed": 1,
                             "partial": False, "exit_code": error.exit_code, "elapsed_ms": 0})
        else:
            print(f"error [{error.error_code}]: {error.message}", file=sys.stderr)
        return error.exit_code
    with keep_awake() if args.command in GUI_COMMANDS | {"analyze"} else contextlib.nullcontext():
        return _run(args, raw_argv)


def _run(args, raw_argv: list[str]) -> int:
    if getattr(args, "headless", False) and not headless.is_child():
        from . import workflow  # workflow imports cli
        if args.command == "apply" and not workflow.apply_needs_hidden_desktop(args.spec):
            return int(args.func(args))
        return headless.run_headless(raw_argv)
    if getattr(args, "headless", False):
        # Refuse here, before the cleanup below: it would close the Studio the
        # other command is using. That command's own exports run without
        # --headless, so they do not meet this lock.
        with hold_studio() as free:
            if not free:
                return headless.refuse(raw_argv, studio_busy())
            return _run_command(args)
    if IS_MAC and args.command in GUI_COMMANDS - {"apply"} and STUDIO_HELD_ENV not in os.environ:
        # apply takes the lock itself, once it knows that its plan needs Studio.
        with hold_studio() as free:
            return _run_command(args) if free else headless.refuse(raw_argv, studio_busy())
    return _run_command(args)


def studio_busy() -> CliError:
    return CliError(EXIT_UNSUPPORTED, "studio_busy",
                    "Another dji-studio command is driving Studio; wait for it to finish, then run this again")


def _still_encoding(code: int) -> bool:
    """Whether the hidden Studio has to stay for --resume after a command that ended with this code."""
    if code == EXIT_PARTIAL and IS_MAC:
        # Some clips failed, which need not mean that one still runs. A Studio left
        # behind with a draft open would refuse the next command.
        return bool(studio.query_database("SELECT id FROM composeList WHERE state=1"))
    return code in (EXIT_TIMEOUT, EXIT_PARTIAL)


def _run_command(args) -> int:
    code = int(args.func(args))
    if getattr(args, "headless", False) and headless.is_child() and code != EXIT_OK:
        # The user cannot see the hidden desktop: keep a picture of Studio's
        # state for diagnosis before anything is closed.
        headless.save_failure_screenshot(args.command)
    if getattr(args, "headless", False) and headless.is_child() and not _still_encoding(code):
        # Nothing is left running in the hidden Studio: close it so it does not
        # hold memory invisibly. A timed-out export keeps it for --resume.
        _close_test_studio(15.0)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
