"""Read-only media analysis for rough cuts: silences, speech segments, scene cuts.

ffmpeg/ffprobe only; nothing is written. Segment boundaries are snapped to the
video frame grid so that cut video and cut audio keep the same length.
"""
from __future__ import annotations

import json
import math
import re
import subprocess
import sys
import time
from pathlib import Path

from . import media
from .errors import CliError, EXIT_INPUT, EXIT_OK, EXIT_TIMEOUT, EXIT_VALIDATION

SILENCE_KEYS = {"noise_db", "min_silence_s", "pad_s", "min_keep_s"}
SILENCE_DEFAULTS = {"noise_db": -35.0, "min_silence_s": 0.5, "pad_s": 0.15, "min_keep_s": 0.3}
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_SILENCE_START = re.compile(r"silence_start:\s*(-?[\d.]+)")
_SILENCE_END = re.compile(r"silence_end:\s*(-?[\d.]+)")
_SCENE = re.compile(r"lavfi\.scd\.score:\s*([\d.]+),\s*lavfi\.scd\.time:\s*([\d.]+)")


def silence_params(where: str, value) -> dict | None:
    """Validate a ``remove_silence`` rule; ``True``/``{}`` mean the defaults."""
    if value is None or value is False:
        return None
    if value is True:
        value = {}
    if not isinstance(value, dict):
        raise CliError(EXIT_INPUT, "spec_invalid", f"{where} must be an object, true or false")
    unknown = sorted(set(value) - SILENCE_KEYS)
    if unknown:
        raise CliError(EXIT_INPUT, "spec_invalid",
                       f"{where}: unknown key(s) {', '.join(unknown)}; allowed: {', '.join(sorted(SILENCE_KEYS))}")
    limits = {"noise_db": (-90, -10), "min_silence_s": (0.1, 30), "pad_s": (0, 2), "min_keep_s": (0, 10)}
    result = {}
    for key, default in SILENCE_DEFAULTS.items():
        number = value.get(key, default)
        low, high = limits[key]
        if isinstance(number, bool) or not isinstance(number, (int, float)) or not low <= number <= high:
            raise CliError(EXIT_INPUT, "spec_invalid", f"{where}.{key} must be a number from {low:g} to {high:g}")
        result[key] = float(number)
    return result


def _ffmpeg() -> str:
    path = media.find_tool("ffmpeg")
    if not path:
        raise CliError(EXIT_VALIDATION, "ffmpeg_missing", "ffmpeg is required for analysis")
    return path


def _run(command: list[str], timeout: float, what: str) -> str:
    try:
        completed = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", errors="replace",
                                   timeout=timeout, creationflags=_NO_WINDOW)
    except subprocess.TimeoutExpired as exc:
        raise CliError(EXIT_TIMEOUT, "analysis_timeout", f"{what} exceeded {timeout:g} seconds") from exc
    if completed.returncode != 0:
        tail = "\n".join((completed.stderr or "").strip().splitlines()[-6:])
        raise CliError(EXIT_VALIDATION, "analysis_failed", f"{what} failed: {tail[-600:]}")
    return completed.stderr or ""


def _rate(value: str | None) -> float | None:
    try:
        num, _, den = (value or "").partition("/")
        rate = float(num) / float(den or 1)
        return rate if rate > 0 else None
    except (ValueError, ZeroDivisionError):
        return None


def describe(path: Path) -> dict:
    """Duration, frame rate, size and audio presence of a media file."""
    info = media.probe(path)
    video = next((s for s in info.get("streams", []) if s.get("codec_type") == "video"), None)
    audio = next((s for s in info.get("streams", []) if s.get("codec_type") == "audio"), None)
    if video is None:
        raise CliError(EXIT_INPUT, "source_has_no_video", f"{path} has no video stream")
    fps = _rate(video.get("r_frame_rate")) or _rate(video.get("avg_frame_rate"))
    duration = float(video.get("duration") or info.get("format", {}).get("duration") or 0)
    return {
        "path": str(path), "duration": duration, "fps": fps, "fps_fraction": video.get("r_frame_rate"),
        "frames": int(video["nb_frames"]) if str(video.get("nb_frames", "")).isdigit() else round(duration * (fps or 0)),
        "width": video.get("width"), "height": video.get("height"), "video_codec": video.get("codec_name"),
        "pix_fmt": video.get("pix_fmt"), "has_audio": audio is not None,
        "audio_channels": audio.get("channels") if audio else None,
        "audio_sample_rate": int(audio["sample_rate"]) if audio and audio.get("sample_rate") else None,
        "size": path.stat().st_size,
    }


def silences(path: Path, noise_db: float, min_silence_s: float, start: float = 0.0, end: float | None = None,
             timeout: float = 600.0) -> list[list[float]]:
    """Silent intervals within [start, end), in seconds of the file."""
    command = [_ffmpeg(), "-hide_banner", "-nostdin", "-nostats", "-v", "info"]
    if start:
        command += ["-ss", f"{start:.6f}"]
    if end is not None:
        command += ["-to", f"{end:.6f}"]
    command += ["-i", str(path), "-map", "0:a:0", "-af", f"silencedetect=noise={noise_db:g}dB:d={min_silence_s:g}",
                "-f", "null", "-"]
    text = _run(command, timeout, "silence detection")
    result, opened = [], None
    for line in text.splitlines():
        found = _SILENCE_START.search(line)
        if found:
            opened = max(0.0, float(found.group(1)))
            continue
        found = _SILENCE_END.search(line)
        if found and opened is not None:
            result.append([opened + start, float(found.group(1)) + start])
            opened = None
    if opened is not None:
        result.append([opened + start, end if end is not None else math.inf])
    return result


def scenes(path: Path, threshold: float = 10.0, timeout: float = 1800.0) -> list[dict]:
    """Scene cut times (scdet on a 320 px wide copy of the video)."""
    text = _run([_ffmpeg(), "-hide_banner", "-nostdin", "-nostats", "-v", "info", "-i", str(path), "-map", "0:v:0",
                 "-vf", f"scale=320:-2,scdet=threshold={threshold:g}", "-f", "null", "-"], timeout, "scene detection")
    return [{"time": round(float(t), 3), "score": round(float(s), 2)} for s, t in _SCENE.findall(text)]


def snap(seconds: float, fps: float) -> float:
    return round(seconds * fps) / fps


def keep_segments(start: float, end: float, silent: list[list[float]], rule: dict, fps: float) -> list[list[float]]:
    """Complement of ``silent`` within [start, end), padded, merged and frame-snapped."""
    pad, min_keep = rule["pad_s"], rule["min_keep_s"]
    kept, cursor = [], start
    for s, e in sorted(silent):
        if s > cursor:
            kept.append([cursor, min(s, end)])
        cursor = max(cursor, e)
    if cursor < end:
        kept.append([cursor, end])
    padded = []
    for s, e in kept:
        s, e = max(start, s - pad), min(end, e + pad)
        if padded and s <= padded[-1][1]:
            padded[-1][1] = max(padded[-1][1], e)
        else:
            padded.append([s, e])
    result = []
    for s, e in padded:
        s, e = snap(s, fps), snap(e, fps)
        if e - s >= max(min_keep, 1 / fps):
            result.append([round(s, 6), round(e, 6)])
    return result


def cmd_analyze(args) -> int:
    from .cli import _print_json
    started = time.monotonic()
    path = Path(args.input).expanduser().resolve()
    try:
        if not path.is_file():
            raise CliError(EXIT_INPUT, "input_missing", f"Input file not found: {path}")
        info = describe(path)
        rule = silence_params("analyze", {"noise_db": args.noise_db, "min_silence_s": args.min_silence,
                                          "pad_s": args.pad, "min_keep_s": args.min_keep})
        payload = {"type": "analysis", "status": "success", **info, "silence_rule": rule}
        if info["has_audio"]:
            silent = silences(path, rule["noise_db"], rule["min_silence_s"], timeout=args.timeout)
            silent = [[round(s, 3), round(min(e, info["duration"]), 3)] for s, e in silent]
            speech = keep_segments(0.0, info["duration"], silent, rule, info["fps"] or 30.0)
            payload.update(silences=silent, speech_segments=speech,
                           silent_seconds=round(sum(e - s for s, e in silent), 3),
                           speech_seconds=round(sum(e - s for s, e in speech), 3))
        else:
            payload.update(silences=None, speech_segments=None)
        if args.scenes:
            payload["scenes"] = scenes(path, args.scene_threshold, timeout=args.timeout)
        payload["elapsed_ms"] = round((time.monotonic() - started) * 1000)
    except CliError as exc:
        payload = {"type": "analysis", "status": "failed", "path": str(path), "error": exc.as_error()}
        if args.json:
            _print_json(payload)
        else:
            print(f"error [{exc.error_code}]: {exc.message}", file=sys.stderr)
        return exc.exit_code
    if args.json:
        _print_json(payload)
    else:
        print(f"{path.name}: {info['duration']:.3f}s {info['width']}x{info['height']} {info['fps']:g} fps")
        if payload.get("speech_segments") is not None:
            print(f"  speech {payload['speech_seconds']:.2f}s in {len(payload['speech_segments'])} segment(s); "
                  f"silence {payload['silent_seconds']:.2f}s")
            for s, e in payload["speech_segments"]:
                print(f"    keep {s:.3f} - {e:.3f}")
        if "scenes" in payload:
            print("  scenes: " + ", ".join(f"{s['time']:.2f}" for s in payload["scenes"]))
    return EXIT_OK
