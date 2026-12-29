"""Read-only verification of a prepared DJI Studio project draft."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any, NoReturn

from . import nova
from .errors import CliError, EXIT_INPUT, EXIT_VALIDATION
from .host import same_name_key


TICKS_PER_SECOND = 30_000


def _fail(exit_code: int, error_code: str, message: str, **details: Any) -> NoReturn:
    raise CliError(exit_code, error_code, message, **details)


def _integrity(message: str, **details: Any) -> NoReturn:
    _fail(EXIT_VALIDATION, "draft_integrity_error", message, **details)


def _resolve(value: str | os.PathLike[str], base: Path | None = None) -> Path:
    path = Path(value).expanduser()
    if not path.is_absolute() and base is not None:
        path = base / path
    try:
        return path.resolve(strict=False)
    except (OSError, RuntimeError):
        return Path(os.path.abspath(os.fspath(path)))


def _path_key(path: Path) -> str:
    return same_name_key(os.path.normpath(str(path)))


def _require_int(container: dict[str, Any], key: str, index: int, minimum: int, label: str | None = None) -> int:
    value = container.get(key)
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        _integrity(
            f"Fragment {index} field {label or key!r} must be an integer >= {minimum}",
            index=index,
            field=label or key,
            value=value,
        )
    return value


def _expected_sources(sources: list[Path]) -> list[Path]:
    if not isinstance(sources, list) or not sources:
        _fail(EXIT_INPUT, "materials_required", "At least one expected source file is required")
    expected_sources: list[Path] = []
    for index, source in enumerate(sources):
        try:
            candidate = Path(source).expanduser()
        except TypeError:
            _fail(EXIT_INPUT, "material_invalid", f"Source path at index {index} is invalid", index=index)
        try:
            resolved = candidate.resolve(strict=False)
        except (OSError, RuntimeError, ValueError) as exc:
            _fail(EXIT_INPUT, "material_missing", f"Cannot resolve source at index {index}: {exc}", index=index)
        if not resolved.is_file():
            _fail(
                EXIT_INPUT,
                "material_missing",
                f"Source at index {index} is missing: {resolved}",
                index=index,
                path=str(resolved),
            )
        expected_sources.append(resolved)
    return expected_sources


def verify_draft(project: Path, sources: list[Path]) -> dict:
    """Read and verify a DJI Studio project's primary video timeline.

    The project file and all sources are treated as read-only inputs. Every
    rejected input or inconsistent project raises :class:`CliError`.
    """

    try:
        project_candidate = Path(project).expanduser()
    except TypeError:
        _fail(EXIT_INPUT, "draft_unreadable", f"Invalid project path: {project!r}")
    package = nova.package_of(project_candidate)
    if package:
        return _verify_nova(package.resolve(), _expected_sources(sources))
    if project_candidate.suffix.casefold() != ".proj":
        _fail(EXIT_INPUT, "draft_unreadable", f"Project must be a .proj file: {project_candidate}")
    try:
        project_path = project_candidate.resolve(strict=False)
    except (OSError, RuntimeError, ValueError) as exc:
        _fail(EXIT_INPUT, "draft_unreadable", f"Cannot resolve project path: {exc}")
    if not project_path.is_file():
        _fail(EXIT_INPUT, "draft_unreadable", f"Project file is missing: {project_path}")

    try:
        raw_project = project_path.read_bytes()
    except OSError as exc:
        _fail(EXIT_INPUT, "draft_unreadable", f"Project file is unreadable: {exc}")
    try:
        document = json.loads(raw_project.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        _fail(EXIT_INPUT, "draft_corrupt", f"Project JSON is unreadable: {exc}")
    if not isinstance(document, dict):
        _fail(EXIT_INPUT, "draft_corrupt", "Project JSON root must be an object")

    expected_sources = _expected_sources(sources)

    video = document.get("video")
    if not isinstance(video, dict):
        _integrity("Project has no video object")
    tractors = video.get("tractor")
    if not isinstance(tractors, list):
        _integrity("Project video.tractor must be a list")
    if not tractors:
        _fail(EXIT_VALIDATION, "timeline_empty", "Primary video timeline has no tractor")
    main_tractor = tractors[0]
    if not isinstance(main_tractor, dict):
        _integrity("Primary video tractor must be an object")
    fragments = main_tractor.get("fragments")
    if not isinstance(fragments, list):
        _integrity("Primary video tractor has no fragments list")
    if not fragments:
        _fail(EXIT_VALIDATION, "timeline_empty", "Primary video timeline has no clips")

    if len(fragments) != len(expected_sources):
        _fail(
            EXIT_VALIDATION,
            "timeline_count_mismatch",
            f"Primary timeline has {len(fragments)} clip(s); expected {len(expected_sources)}",
            expected=len(expected_sources),
            actual=len(fragments),
        )

    cursor = 0
    actual_sources: list[Path] = []
    timeline: list[dict[str, Any]] = []

    for index, fragment in enumerate(fragments):
        if not isinstance(fragment, dict):
            _integrity(f"Fragment {index} must be an object", index=index)

        raw_path = fragment.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            _integrity(f"Fragment {index} has no usable source path", index=index, path=raw_path)

        if fragment.get("mediaSourceExists") is not True:
            _integrity(f"Fragment {index} is not marked as having its media source", index=index)
        # Ordinary video without a companion proxy has agencySourceExists=false even
        # when the original is online. Verify its path and size below.
        if Path(raw_path).suffix.lower() not in {".mp4", ".mov", ".m4v"} and fragment.get("agencySourceExists") is not True:
            _integrity(f"Fragment {index} is missing its companion source", index=index)

        length = _require_int(fragment, "length", index, 1)
        framein = _require_int(fragment, "framein", index, 0)
        source_in = _require_int(fragment, "in", index, 0)
        source_out = _require_int(fragment, "out", index, 0)
        blank_in = _require_int(fragment, "blankin", index, 0)
        blank_out = _require_int(fragment, "blankout", index, 0)

        if source_out < source_in:
            _integrity(
                f"Fragment {index} source range is reversed: out {source_out} < in {source_in}",
                index=index,
                source_in=source_in,
                source_out=source_out,
            )
        if length != source_out - source_in + 1:
            _integrity(
                f"Fragment {index} length {length} does not cover source range {source_in}..{source_out}",
                index=index,
                length=length,
                source_in=source_in,
                source_out=source_out,
            )

        raw_tf_info = fragment.get("tfInfo")
        if isinstance(raw_tf_info, str):
            try:
                tf_info = json.loads(raw_tf_info)
            except json.JSONDecodeError as exc:
                _integrity(f"Fragment {index} tfInfo is not valid JSON: {exc}", index=index)
        elif isinstance(raw_tf_info, dict):
            tf_info = raw_tf_info
        else:
            _integrity(f"Fragment {index} has no usable tfInfo metadata", index=index)
        if not isinstance(tf_info, dict):
            _integrity(f"Fragment {index} tfInfo must contain an object", index=index)

        tf_path_value = tf_info.get("path")
        if not isinstance(tf_path_value, str) or not tf_path_value.strip():
            _integrity(f"Fragment {index} tfInfo has no source path", index=index)
        tf_size = _require_int(tf_info, "fileSize", index, 1, "tfInfo.fileSize")
        tf_duration = _require_int(tf_info, "duration", index, 1, "tfInfo.duration")
        checksum = tf_info.get("checksum")
        if not isinstance(checksum, str) or not checksum.strip():
            _integrity(f"Fragment {index} tfInfo has no checksum", index=index)
        if source_out >= tf_duration:
            _integrity(
                f"Fragment {index} source out point {source_out} exceeds metadata duration {tf_duration}",
                index=index,
                source_out=source_out,
                metadata_duration=tf_duration,
            )

        fragment_path = _resolve(raw_path, project_path.parent)
        tf_path = _resolve(tf_path_value, project_path.parent)
        if _path_key(fragment_path) != _path_key(tf_path):
            _integrity(
                f"Fragment {index} path disagrees with tfInfo.path",
                index=index,
                path=str(fragment_path),
                tf_path=str(tf_path),
            )

        try:
            if not fragment_path.is_file():
                _fail(
                    EXIT_VALIDATION,
                    "source_missing",
                    f"Fragment {index} source is missing: {fragment_path}",
                    index=index,
                    path=str(fragment_path),
                    project_path=raw_path,
                )
            actual_size = fragment_path.stat().st_size
        except (OSError, ValueError) as exc:
            _integrity(f"Cannot inspect fragment {index} source: {exc}", index=index, path=str(fragment_path))
        if actual_size <= 0:
            _integrity(f"Fragment {index} source is empty: {fragment_path}", index=index, path=str(fragment_path))
        if actual_size != tf_size:
            _integrity(
                f"Fragment {index} source size {actual_size} does not match tfInfo.fileSize {tf_size}",
                index=index,
                path=str(fragment_path),
                actual_size=actual_size,
                expected_size=tf_size,
            )

        if blank_in or blank_out:
            _fail(
                EXIT_VALIDATION,
                "timeline_gap",
                f"Fragment {index} contains blank padding (blankin={blank_in}, blankout={blank_out})",
                index=index,
                blank_in=blank_in,
                blank_out=blank_out,
            )
        if framein != cursor:
            if framein > cursor:
                _fail(
                    EXIT_VALIDATION,
                    "timeline_gap",
                    f"Timeline gap before fragment {index}: expected tick {cursor}, found {framein}",
                    index=index,
                    expected_start_tick=cursor,
                    actual_start_tick=framein,
                )
            _fail(
                EXIT_VALIDATION,
                "timeline_overlap",
                f"Timeline overlap at fragment {index}: expected tick {cursor}, found {framein}",
                index=index,
                expected_start_tick=cursor,
                actual_start_tick=framein,
            )

        actual_sources.append(fragment_path)
        timeline.append(
            {
                "index": index,
                "path": str(fragment_path),
                "project_path": raw_path,
                "start_tick": framein,
                "end_tick": framein + length,
                "length_ticks": length,
                "start_seconds": framein / TICKS_PER_SECOND,
                "duration_seconds": length / TICKS_PER_SECOND,
                "source_in_tick": source_in,
                "source_out_tick": source_out,
                "source_duration_ticks": tf_duration,
                "size_bytes": actual_size,
                "checksum": checksum,
            }
        )
        cursor += length

    expected_keys = [_path_key(path) for path in expected_sources]
    actual_keys = [_path_key(path) for path in actual_sources]
    if actual_keys != expected_keys:
        _fail(
            EXIT_VALIDATION,
            "timeline_order_mismatch",
            "Primary timeline source paths do not match the requested source order",
            expected=[str(path) for path in expected_sources],
            actual=[str(path) for path in actual_sources],
        )

    return {
        "ok": True,
        "project": str(project_path),
        "project_sha256": hashlib.sha256(raw_project).hexdigest(),
        "project_size_bytes": len(raw_project),
        "tick_rate": TICKS_PER_SECOND,
        "clip_count": len(timeline),
        "total_ticks": cursor,
        "total_seconds": cursor / TICKS_PER_SECOND,
        "source_paths": [str(path) for path in actual_sources],
        "timeline": timeline,
        "checks": {
            "timeline_order": True,
            "source_paths": True,
            "contiguous": True,
            "integrity": True,
        },
    }


def _verify_nova(package: Path, expected_sources: list[Path]) -> dict:
    """The same checks on a Studio 1.2 draft (see :mod:`nova`)."""
    project = nova.read(package)
    if not project.clips:
        _fail(EXIT_VALIDATION, "timeline_empty", "Primary video timeline has no clips")
    if len(project.clips) != len(expected_sources):
        _fail(EXIT_VALIDATION, "timeline_count_mismatch",
              f"Primary timeline has {len(project.clips)} clip(s); expected {len(expected_sources)}",
              expected=len(expected_sources), actual=len(project.clips))
    sizes = {_path_key(_resolve(path)): size for path, size in nova.imported_sizes(package).items()}
    actual_sources = [_resolve(clip.path) for clip in project.clips]
    cursor = 0
    timeline: list[dict[str, Any]] = []
    for index, (clip, source) in enumerate(zip(project.clips, actual_sources)):
        if not source.is_file():
            _fail(EXIT_VALIDATION, "source_missing", f"Fragment {index} source is missing: {source}", index=index,
                  path=str(source), project_path=clip.path)
        size, noted = source.stat().st_size, sizes.get(_path_key(source))
        if size <= 0 or size != noted:
            _integrity(f"Fragment {index} source size {size} does not match the imported size {noted}", index=index,
                       path=str(source), actual_size=size, expected_size=noted)
        # The source range runs on to the end of the audio, up to a few frames past the picture.
        if clip.length < 1 or clip.speed <= 0 or clip.source_length < round(clip.length * clip.speed) - 1:
            _integrity(f"Fragment {index} length {clip.length} is not covered by its source range {clip.source_length}",
                       index=index, length=clip.length, source_length=clip.source_length)
        if clip.start != cursor:
            gap = clip.start > cursor
            _fail(EXIT_VALIDATION, "timeline_gap" if gap else "timeline_overlap",
                  f"Timeline {'gap before' if gap else 'overlap at'} fragment {index}: expected tick {cursor}, found {clip.start}",
                  index=index, expected_start_tick=cursor, actual_start_tick=clip.start)
        timeline.append({
            "index": index, "path": str(source), "project_path": clip.path,
            "start_tick": clip.start, "end_tick": clip.start + clip.length, "length_ticks": clip.length,
            "start_seconds": clip.start / TICKS_PER_SECOND, "duration_seconds": clip.length / TICKS_PER_SECOND,
            "source_in_tick": clip.source_start, "source_out_tick": clip.source_start + clip.source_length - 1,
            "source_duration_ticks": clip.source_length, "size_bytes": size, "checksum": clip.checksum,
        })
        cursor += clip.length
    if [_path_key(path) for path in actual_sources] != [_path_key(path) for path in expected_sources]:
        _fail(EXIT_VALIDATION, "timeline_order_mismatch",
              "Primary timeline source paths do not match the requested source order",
              expected=[str(path) for path in expected_sources], actual=[str(path) for path in actual_sources])
    return {
        "ok": True, "project": str(package), "project_sha256": hashlib.sha256(project.raw).hexdigest(),
        "project_size_bytes": len(project.raw), "tick_rate": TICKS_PER_SECOND, "clip_count": len(timeline),
        "total_ticks": cursor, "total_seconds": cursor / TICKS_PER_SECOND,
        "source_paths": [str(path) for path in actual_sources], "timeline": timeline,
        "checks": {"timeline_order": True, "source_paths": True, "contiguous": True, "integrity": True},
    }
