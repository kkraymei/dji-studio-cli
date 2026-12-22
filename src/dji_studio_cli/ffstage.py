"""What the ffmpeg stages (audio, effects, timeline) and the analysis share.

Spec value checks, running ffmpeg with uniform errors, choosing a video
encoder, and publishing a finished file without ever replacing an existing one.
"""
from __future__ import annotations

import functools
import os
import re
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path

from . import media
from .errors import CliError, EXIT_INPUT, EXIT_TIMEOUT, EXIT_VALIDATION

ENCODERS = ("auto", "hevc_nvenc", "libx265", "h264_nvenc", "libx264")
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


# --- spec values ----------------------------------------------------------------

def spec_error(message: str) -> CliError:
    return CliError(EXIT_INPUT, "spec_invalid", message)


def check_keys(where: str, value, allowed: set[str]) -> None:
    if not isinstance(value, dict):
        raise spec_error(f"{where} must be an object")
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise spec_error(f"{where}: unknown key(s) {', '.join(unknown)}; allowed: {', '.join(sorted(allowed))}")


def number(where: str, value, low: float, high: float, default=None):
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
        raise spec_error(f"{where} must be a number from {low:g} to {high:g}")
    return float(value)


# --- ffmpeg ---------------------------------------------------------------------

def ffmpeg_path(purpose: str) -> str:
    path = media.find_tool("ffmpeg")
    if not path:
        raise CliError(EXIT_VALIDATION, "ffmpeg_missing", f"ffmpeg is required for {purpose}")
    return path


def run(command: list[str], timeout: float, what: str, *, timeout_code: str, failed_code: str,
        cwd: str | None = None) -> str:
    """Run ffmpeg and return its stderr; a timeout or a failure raises CliError."""
    try:
        completed = subprocess.run(command, cwd=cwd, capture_output=True, text=True, encoding="utf-8",
                                   errors="replace", timeout=timeout, creationflags=_NO_WINDOW)
    except subprocess.TimeoutExpired as exc:
        raise CliError(EXIT_TIMEOUT, timeout_code, f"{what} exceeded {timeout:g} seconds") from exc
    if completed.returncode != 0:
        tail = "\n".join((completed.stderr or "").strip().splitlines()[-8:])
        raise CliError(EXIT_VALIDATION, failed_code, f"{what} failed: {tail[-800:]}")
    return completed.stderr or ""


@functools.lru_cache(maxsize=64)
def hwaccel_args(source: str) -> tuple[str, ...]:
    """Hardware decoding options that really decode ``source``; none if nothing does.

    ``-hwaccel auto`` crashes ffmpeg 9.1 on 7680x3840 HEVC here (it picks a
    decoder that cannot do that size), so a few frames are tried first. d3d11va
    is no substitute: it takes the integrated GPU, and NVENC then finds no device.
    """
    ffmpeg = media.find_tool("ffmpeg")
    for name in ("auto", "cuda") if ffmpeg else ():
        try:
            result = subprocess.run([ffmpeg, "-hide_banner", "-nostdin", "-v", "error", "-hwaccel", name, "-i", source,
                                     "-map", "0:v:0", "-frames:v", "3", "-f", "null", "-"],
                                    capture_output=True, timeout=60, creationflags=_NO_WINDOW)
        except (OSError, subprocess.SubprocessError):
            continue
        if result.returncode == 0:
            return ("-hwaccel", name)
    return ()


@functools.lru_cache(maxsize=None)
def vulkan_device() -> str | None:
    """Index of the GPU for Vulkan filters, the discrete one if there is one; None without a GPU.

    ffmpeg takes device 0 by itself, which is the slow integrated GPU here.
    """
    ffmpeg = media.find_tool("ffmpeg")
    if not ffmpeg:
        return None
    try:
        result = subprocess.run([ffmpeg, "-hide_banner", "-nostdin", "-v", "verbose", "-init_hw_device", "vulkan=vk",
                                 "-f", "lavfi", "-i", "nullsrc=s=16x16", "-frames:v", "1", "-f", "null", "-"],
                                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
                                creationflags=_NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    found = re.findall(r"\]\s+(\d+): .*\((discrete|integrated)\)", result.stderr)
    return next((index for kind in ("discrete", "integrated") for index, k in found if k == kind), None)


@functools.lru_cache(maxsize=None)
def encoder_works(name: str) -> bool:
    ffmpeg = media.find_tool("ffmpeg")
    if not ffmpeg:
        return False
    pix = "p010le" if name == "hevc_nvenc" else "yuv420p"
    try:
        result = subprocess.run([ffmpeg, "-hide_banner", "-v", "error", "-f", "lavfi", "-i",
                                 "color=c=black:s=256x256:r=30:d=0.2", "-pix_fmt", pix, "-c:v", name, "-f", "null", "-"],
                                capture_output=True, timeout=30, creationflags=_NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def pick_encoder(requested: str) -> str:
    if requested != "auto":
        return requested
    return "hevc_nvenc" if encoder_works("hevc_nvenc") else "libx265"


def encoder_args(encoder: str, quality: float) -> list[str]:
    q = f"{quality:g}"
    if encoder == "hevc_nvenc":
        return ["-c:v", "hevc_nvenc", "-preset", "p5", "-rc", "vbr", "-cq", q, "-b:v", "0",
                "-profile:v", "main10", "-pix_fmt", "p010le", "-tag:v", "hvc1"]
    if encoder == "libx265":
        return ["-c:v", "libx265", "-preset", "medium", "-crf", q, "-pix_fmt", "yuv420p10le", "-tag:v", "hvc1"]
    if encoder == "h264_nvenc":
        return ["-c:v", "h264_nvenc", "-preset", "p5", "-rc", "vbr", "-cq", q, "-b:v", "0", "-pix_fmt", "yuv420p"]
    return ["-c:v", "libx264", "-preset", "medium", "-crf", q, "-pix_fmt", "yuv420p"]


# --- output files ---------------------------------------------------------------

def refuse_existing(output: Path) -> None:
    if output.exists():
        raise CliError(EXIT_VALIDATION, "output_exists", f"{output} already exists; it is never overwritten")


@contextmanager
def partial_file(output: Path):
    """A temporary path beside ``output``; whatever is left there afterwards is removed."""
    output.parent.mkdir(parents=True, exist_ok=True)
    temp = output.with_name(f"{output.stem}.partial-{os.getpid()}-{int(time.time())}{output.suffix}")
    try:
        yield temp
    finally:
        if temp.exists():
            temp.unlink()


def publish(temp: Path, output: Path, on_verified=None) -> str:
    """Hash a validated file, report the hash, then rename it into place."""
    digest = media.sha256_file(temp)
    if on_verified:
        on_verified(digest)
    try:
        os.rename(temp, output)  # fails instead of replacing an existing file
    except FileExistsError as exc:
        raise CliError(EXIT_VALIDATION, "output_exists", f"{output} appeared during the render") from exc
    return digest
