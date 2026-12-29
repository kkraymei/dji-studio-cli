from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from . import PANORAMA_8K, PANORAMA_PRESETS, DEFAULT_PRESET, AVC_PRESET, HEVC8_PRESET
from .errors import CliError, EXIT_VALIDATION
from .host import rename_new, tool_directories


def find_tool(name: str) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    return next((str(folder / name) for folder in tool_directories() if os.access(folder / name, os.X_OK)), None)


def tool_version(name: str) -> str | None:
    path = find_tool(name)
    if not path:
        return None
    try:
        result = subprocess.run([path, "-version"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10)
        first = (result.stdout or result.stderr or "").splitlines()
        return first[0].strip() if first else None
    except (OSError, subprocess.SubprocessError):
        return None


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def studio_import_path(source: Path, state_dir: Path) -> Path:
    """Keep an identical MP4-named copy for drafts when Studio filters .m4v."""
    if source.suffix.lower() != ".m4v":
        return source
    info = probe(source)
    if ("mp4" not in info.get("format", {}).get("format_name", "").split(",")
            or not any(s.get("codec_type") == "video" and s.get("codec_name") in {"h264", "hevc"}
                       for s in info.get("streams", []))):
        raise CliError(EXIT_VALIDATION, "unsupported_m4v", "Expected an MP4-family M4V with AVC or HEVC video")
    try:
        digest = sha256_file(source)
        target = state_dir / "imports" / (digest + ".mp4")
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists() and not target.is_symlink():
            # Interrupted copies cannot occupy the permanent draft source path.
            with tempfile.TemporaryDirectory(dir=target.parent) as scratch:
                partial = Path(scratch) / "import.tmp"
                shutil.copyfile(source, partial)
                if sha256_file(partial) != digest:
                    raise CliError(EXIT_VALIDATION, "m4v_copy_mismatch", "Source changed during import")
                rename_new(partial, target)
                return target
        if target.is_symlink() or sha256_file(target) != digest:
            raise CliError(EXIT_VALIDATION, "m4v_copy_mismatch", "Studio import copy differs from original")
        return target
    except OSError as exc:
        raise CliError(EXIT_VALIDATION, "m4v_copy_failed", str(exc)) from exc


def probe(path: Path, count_frames: bool = False) -> dict:
    ffprobe = find_tool("ffprobe")
    if not ffprobe:
        raise CliError(EXIT_VALIDATION, "ffprobe_missing", "ffprobe is required for media validation")
    command = [
        ffprobe, "-v", "error",
    ]
    if count_frames:
        command.append("-count_frames")
    command += [
        "-show_entries",
        "format=format_name,start_time,duration,size,bit_rate:format_tags=major_brand,minor_version,compatible_brands,encoder:"
        "stream=index,codec_type,codec_name,profile,codec_tag_string,width,height,pix_fmt,color_range,color_space,color_transfer,color_primaries,"
        "r_frame_rate,avg_frame_rate,time_base,start_time,duration,duration_ts,nb_frames,nb_read_frames,channels,channel_layout,sample_rate,bit_rate:stream_side_data",
        "-of", "json", str(path),
    ]
    try:
        result = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=180,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired:
        raise CliError(EXIT_VALIDATION, "ffprobe_timeout", "ffprobe exceeded 180 seconds")
    if result.returncode != 0:
        raise CliError(EXIT_VALIDATION, "ffprobe_failed", (result.stderr or "ffprobe failed").strip()[:1000])
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise CliError(EXIT_VALIDATION, "ffprobe_invalid_json", str(exc))


def decode_timeout(expected_duration: float) -> float:
    """Wall-clock budget for one full software decode of an export.

    Measured on the verified machine: 8K60 HEVC Main10 decodes at 2.0-2.3 s
    per second of video, 6K60 at 1.6-1.9 s/s and 4K60 at about 0.5 s/s.
    Six seconds per second plus a two-minute floor leaves roughly 2.5x headroom
    for the slowest preset instead of capping every export at ~50 s.
    """
    return 120.0 + 6.0 * max(0.0, float(expected_duration))


def full_decode(path: Path, timeout: float = 120.0) -> int | None:
    """Decode every video/audio packet once; return the decoded video frame count."""
    ffmpeg = find_tool("ffmpeg")
    if not ffmpeg:
        raise CliError(EXIT_VALIDATION, "ffmpeg_missing", "ffmpeg is required for full decode validation")
    command = [ffmpeg, "-hide_banner", "-nostdin", "-v", "error", "-xerror", "-nostats", "-progress", "pipe:1",
               "-i", str(path), "-map", "0:v:0", "-map", "0:a?", "-f", "null", "-"]
    try:
        result = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", errors="replace",
                                timeout=timeout, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired:
        raise CliError(EXIT_VALIDATION, "decode_timeout",
                       f"Full decode exceeded {timeout:g}s; rerun with --resume to validate the same export again")
    if result.returncode != 0:
        message = (result.stderr or "full decode failed").strip()[:1500]
        raise CliError(EXIT_VALIDATION, "decode_failed", message)
    frames = None
    for line in (result.stdout or "").splitlines():
        key, _, value = line.partition("=")
        if key.strip() == "frame" and value.strip().isdigit():
            frames = int(value.strip())
    return frames


def parse_rate(value: str | None) -> float:
    if not value:
        return 0.0
    try:
        if "/" in value:
            num, den = value.split("/", 1)
            return float(num) / float(den) if float(den) else 0.0
        return float(value)
    except (ValueError, ZeroDivisionError):
        return 0.0


def validate_output(path: Path, expected_duration: float, preset: str = DEFAULT_PRESET) -> dict:
    if not path.exists() or not path.is_file():
        raise CliError(EXIT_VALIDATION, "output_missing", f"Exported file is missing: {path}")
    if path.stat().st_size <= 0:
        raise CliError(EXIT_VALIDATION, "output_empty", f"Exported file is empty: {path}")
    if preset not in {DEFAULT_PRESET, *PANORAMA_PRESETS, AVC_PRESET, HEVC8_PRESET}:
        raise CliError(EXIT_VALIDATION, "preset_unverified", f"No validator is implemented for preset {preset!r}")

    # The container frame count is checked first (cheap rejection); the frames
    # actually decoded by the single full ffmpeg pass are checked afterwards.
    # A separate ffprobe -count_frames pass decoded 4K60 at only ~0.3x real
    # time and capped standard exports at about 52 s.
    data = probe(path, count_frames=False)
    streams = data.get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    failures: list[str] = []
    if not video:
        failures.append("video stream missing")
        video = {}
    expected_frame_rate = 60.0
    expected_frames = round(expected_duration * expected_frame_rate)
    actual_frames = int(video.get("nb_frames") or 0)
    if preset in PANORAMA_PRESETS:
        expected_width, expected_height = (7680, 3840) if preset == PANORAMA_8K else (6000, 3000)
    else:
        expected_width, expected_height = 3840, 2160
    avc = preset == AVC_PRESET
    eight_bit = preset in (AVC_PRESET, HEVC8_PRESET)
    checks = {
        "codec": (video.get("codec_name"), "h264" if avc else "hevc"),
        "profile": (video.get("profile"), "Main" if eight_bit else "Main 10"),
        "width": (video.get("width"), expected_width),
        "height": (video.get("height"), expected_height),
        "pixel_format": (video.get("pix_fmt"), "yuv420p" if eight_bit else "yuv420p10le"),
        "frame_rate": (round(parse_rate(video.get("avg_frame_rate")), 3), expected_frame_rate),
        "color_space": (video.get("color_space"), "bt709"),
        "color_transfer": (video.get("color_transfer"), "bt709"),
        "color_primaries": (video.get("color_primaries"), "bt709"),
        "frame_count": (actual_frames, expected_frames),
    }
    for name, (actual, expected) in checks.items():
        if actual != expected:
            failures.append(f"{name}: expected {expected!r}, got {actual!r}")
    projection = None
    if preset in PANORAMA_PRESETS:
        spherical = next(
            (item for item in video.get("side_data_list") or [] if item.get("side_data_type") == "Spherical Mapping"),
            None,
        )
        if not spherical:
            failures.append("spherical mapping side data missing")
        else:
            projection = spherical.get("projection")
            if projection != "equirectangular":
                failures.append(f"projection: expected 'equirectangular', got {projection!r}")
    video_duration = float(video.get("duration") or 0.0)
    one_frame = 1.0 / expected_frame_rate
    if abs(video_duration - expected_duration) > one_frame + 1e-6:
        failures.append(f"video duration: expected {expected_duration:.6f}s +/- one frame, got {video_duration:.6f}s")
    if not audio:
        failures.append("audio stream missing")
        audio = {}
    for name, actual, expected in (
        ("audio_codec", audio.get("codec_name"), "aac"),
        ("audio_channels", audio.get("channels"), 2),
        ("audio_sample_rate", int(audio.get("sample_rate") or 0), 48000),
    ):
        if actual != expected:
            failures.append(f"{name}: expected {expected!r}, got {actual!r}")
    if int(data.get("format", {}).get("size") or 0) != path.stat().st_size:
        failures.append("ffprobe size does not match filesystem size")
    if failures:
        raise CliError(EXIT_VALIDATION, "media_mismatch", "; ".join(failures), checks=checks)

    decoded_frames = full_decode(path, timeout=decode_timeout(expected_duration))
    if decoded_frames is not None and decoded_frames != expected_frames:
        checks["decoded_frame_count"] = (decoded_frames, expected_frames)
        raise CliError(EXIT_VALIDATION, "media_mismatch",
                       f"decoded_frame_count: expected {expected_frames!r}, got {decoded_frames!r}", checks=checks)
    if decoded_frames is not None:
        actual_frames = decoded_frames
    return {
        "sha256": sha256_file(path),
        "size_bytes": path.stat().st_size,
        "container": "mp4",
        "video": {
            "codec": video.get("codec_name"),
            "profile": video.get("profile"),
            "width": video.get("width"),
            "height": video.get("height"),
            "pix_fmt": video.get("pix_fmt"),
            "frame_rate": video.get("avg_frame_rate"),
            "frames": actual_frames,
            "duration": video_duration,
            "color": "bt709/sdr",
            "projection": projection,
        },
        "audio": {
            "codec": audio.get("codec_name"),
            "channels": audio.get("channels"),
            "sample_rate": int(audio.get("sample_rate") or 0),
            "duration": float(audio.get("duration") or 0.0),
        },
        "container_duration": float(data.get("format", {}).get("duration") or 0.0),
        "full_decode": "ok",
        "expected_duration": expected_duration,
        "duration_error_frames": round((video_duration - expected_duration) * expected_frame_rate, 4),
    }
