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
from .host import IS_MAC, rename_new, vulkan_environment

ENCODERS = ("auto", "hevc_nvenc", "hevc_videotoolbox", "libx265", "h264_nvenc", "h264_videotoolbox", "libx264")
_GPU_HEVC = "hevc_videotoolbox" if IS_MAC else "hevc_nvenc"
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
        cwd: str | None = None, env: dict[str, str] | None = None) -> str:
    """Run ffmpeg and return its stderr; a timeout or a failure raises CliError."""
    try:
        completed = subprocess.run(command, cwd=cwd, env=env, capture_output=True, text=True, encoding="utf-8",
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
    On a Mac there is one decoder to try.
    """
    ffmpeg = media.find_tool("ffmpeg")
    for name in (("videotoolbox",) if IS_MAC else ("auto", "cuda")) if ffmpeg else ():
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
    """Index of the GPU for Vulkan filters, the discrete one if there is one; None without a usable GPU.

    ffmpeg takes device 0 by itself, which is the slow integrated GPU here. One
    small frame goes through the filters the view needs: an old driver (such as
    MoltenVK for Vulkan 1.2) offers a device that then cannot take a picture.
    """
    ffmpeg = media.find_tool("ffmpeg")
    if not ffmpeg:
        return None

    def attempt(device: str, *filters: str) -> str | None:
        try:
            result = subprocess.run([ffmpeg, "-hide_banner", "-nostdin", "-v", "verbose", "-init_hw_device", device,
                                     "-filter_hw_device", "vk", "-f", "lavfi", "-i", "nullsrc=s=64x32", *filters,
                                     "-frames:v", "1", "-f", "null", "-"],
                                    capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
                                    env=vulkan_environment(), creationflags=_NO_WINDOW)
        except (OSError, subprocess.SubprocessError):
            return None
        return result.stderr if result.returncode == 0 else None
    listing = attempt("vulkan=vk")
    found = re.findall(r"\]\s+(\d+): .*\((discrete|integrated)\)", listing or "")
    index = next((index for kind in ("discrete", "integrated") for index, k in found if k == kind), None)
    if index is None or attempt(f"vulkan=vk:{index}", "-vf",
                                "format=p010le,hwupload,libplacebo=w=iw*2:h=ih*2:format=p016le,"
                                "v360_vulkan=input=e:output=flat:w=32:h=16,hwdownload,format=p016le") is None:
        return None
    return index


@functools.lru_cache(maxsize=None)
def encoder_works(name: str) -> bool:
    ffmpeg = media.find_tool("ffmpeg")
    if not ffmpeg:
        return False
    pix = "p010le" if name.startswith("hevc_") else "yuv420p"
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
    return _GPU_HEVC if encoder_works(_GPU_HEVC) else "libx265"


def encoder_args(encoder: str, quality: float) -> list[str]:
    q = f"{quality:g}"
    # VideoToolbox counts the other way, 1 to 100. These lines give the PSNR that libx265 and
    # libx264 have at the same CRF (measured from 18 to 26 on two clips, up to 3 times the size).
    if encoder == "hevc_videotoolbox":
        return ["-c:v", "hevc_videotoolbox", "-q:v", f"{max(1.0, 82 - 1.15 * quality):g}",
                "-profile:v", "main10", "-pix_fmt", "p010le", "-tag:v", "hvc1"]
    if encoder == "h264_videotoolbox":
        return ["-c:v", "h264_videotoolbox", "-q:v", f"{max(1.0, 100 - 1.75 * quality):g}",
                "-profile:v", "high", "-pix_fmt", "yuv420p"]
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
        rename_new(temp, output)  # fails instead of replacing an existing file
    except FileExistsError as exc:
        raise CliError(EXIT_VALIDATION, "output_exists", f"{output} appeared during the render") from exc
    return digest
