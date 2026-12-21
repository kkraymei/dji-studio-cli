"""Effects stage: video filters with ffmpeg, audio copied untouched.

Fixed order (the spec only sets values):

    reframe (360 equirectangular -> flat view, optional keyframes)
    -> stabilize (two-pass vidstab) -> crop -> scale -> denoise (hqdn3d)
    -> grade (exposure / contrast / saturation / gamma on 10-bit YUV,
       then temperature and vibrance) -> lut (.cube, with strength)
    -> sharpen (cas)

Everything stays at 10 bits. Files a filter must read (LUT, keyframe command
list, stabilisation data) are put in a private temporary directory and named
relatively, so Windows drive letters never need escaping inside the graph.
No window, mouse or clipboard is involved.
"""
from __future__ import annotations

import hashlib
import math
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from . import analysis, media
from .errors import CliError, EXIT_INPUT, EXIT_TIMEOUT, EXIT_VALIDATION

EFFECT_KEYS = {"reframe", "stabilize", "crop", "scale", "denoise", "grade", "lut", "sharpen", "video", "timeout"}
REFRAME_KEYS = {"yaw", "pitch", "roll", "h_fov", "width", "height", "keyframes", "update_hz"}
KEYFRAME_KEYS = {"t", "yaw", "pitch", "roll", "h_fov"}
GRADE_KEYS = {"exposure_ev", "contrast", "saturation", "gamma", "temperature_k", "vibrance"}
VIDEO_KEYS = {"encoder", "quality"}
ENCODERS = ("auto", "hevc_nvenc", "libx265", "h264_nvenc", "libx264")
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _error(message: str) -> CliError:
    return CliError(EXIT_INPUT, "spec_invalid", message)


def _keys(where: str, value, allowed: set[str]) -> None:
    if not isinstance(value, dict):
        raise _error(f"{where} must be an object")
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise _error(f"{where}: unknown key(s) {', '.join(unknown)}; allowed: {', '.join(sorted(allowed))}")


def _num(where: str, value, low: float, high: float, default=None):
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
        raise _error(f"{where} must be a number from {low:g} to {high:g}")
    return float(value)


def _even(where: str, value, default=None):
    number = _num(where, value, 16, 16384, default)
    return None if number is None else int(number) - int(number) % 2


def normalize(where: str, defaults: dict, override: dict, base: Path) -> dict:
    """Validate effects; every known key is present (None = off). LUT files are fingerprinted."""
    w = f"{where}.effects"
    _keys(w, override, EFFECT_KEYS)
    merged = {**defaults, **override}
    result = {key: None for key in ("reframe", "stabilize", "crop", "scale", "grade", "lut")}
    reframe = merged.get("reframe")
    if reframe is not None:
        _keys(f"{w}.reframe", reframe, REFRAME_KEYS)
        r = {"yaw": _num(f"{w}.reframe.yaw", reframe.get("yaw"), -180, 180, 0.0),
             "pitch": _num(f"{w}.reframe.pitch", reframe.get("pitch"), -90, 90, 0.0),
             "roll": _num(f"{w}.reframe.roll", reframe.get("roll"), -180, 180, 0.0),
             "h_fov": _num(f"{w}.reframe.h_fov", reframe.get("h_fov"), 10, 170, 100.0),
             "width": _even(f"{w}.reframe.width", reframe.get("width"), 3840),
             "height": _even(f"{w}.reframe.height", reframe.get("height"), 2160),
             "keyframes": None,
             "update_hz": _num(f"{w}.reframe.update_hz", reframe.get("update_hz"), 1, 240)}
        frames = reframe.get("keyframes")
        if frames is not None:
            if not isinstance(frames, list) or len(frames) < 2:
                raise _error(f"{w}.reframe.keyframes must list at least two {{t, yaw, pitch, roll, h_fov}} points")
            points, last = [], -1.0
            for i, frame in enumerate(frames, 1):
                k = f"{w}.reframe.keyframes[{i}]"
                _keys(k, frame, KEYFRAME_KEYS)
                t = _num(f"{k}.t", frame.get("t"), 0, 86400)
                if t is None or t <= last:
                    raise _error(f"{k}.t is required and must increase")
                last = t
                points.append({"t": t, "yaw": _num(f"{k}.yaw", frame.get("yaw"), -720, 720, r["yaw"]),
                               "pitch": _num(f"{k}.pitch", frame.get("pitch"), -90, 90, r["pitch"]),
                               "roll": _num(f"{k}.roll", frame.get("roll"), -180, 180, r["roll"]),
                               "h_fov": _num(f"{k}.h_fov", frame.get("h_fov"), 10, 170, r["h_fov"])})
            r["keyframes"] = points
        result["reframe"] = r
    stabilize = merged.get("stabilize")
    if stabilize is not None and stabilize is not False:
        stabilize = {} if stabilize is True else stabilize
        _keys(f"{w}.stabilize", stabilize, {"shakiness", "smoothing", "zoom"})
        result["stabilize"] = {"shakiness": _num(f"{w}.stabilize.shakiness", stabilize.get("shakiness"), 1, 10, 5.0),
                               "smoothing": _num(f"{w}.stabilize.smoothing", stabilize.get("smoothing"), 1, 100, 15.0),
                               "zoom": _num(f"{w}.stabilize.zoom", stabilize.get("zoom"), 0, 30, 0.0)}
    crop = merged.get("crop")
    if crop is not None:
        _keys(f"{w}.crop", crop, {"width", "height", "x", "y"})
        result["crop"] = {"width": _even(f"{w}.crop.width", crop.get("width")),
                          "height": _even(f"{w}.crop.height", crop.get("height")),
                          "x": _num(f"{w}.crop.x", crop.get("x"), 0, 16384), "y": _num(f"{w}.crop.y", crop.get("y"), 0, 16384)}
        if result["crop"]["width"] is None or result["crop"]["height"] is None:
            raise _error(f"{w}.crop needs width and height")
    scale = merged.get("scale")
    if scale is not None:
        _keys(f"{w}.scale", scale, {"width", "height"})
        result["scale"] = {"width": _even(f"{w}.scale.width", scale.get("width")),
                           "height": _even(f"{w}.scale.height", scale.get("height"))}
        if result["scale"]["width"] is None and result["scale"]["height"] is None:
            raise _error(f"{w}.scale needs width, height or both")
    result["denoise"] = _num(f"{w}.denoise", merged.get("denoise"), 0, 10)
    grade = merged.get("grade")
    if grade is not None:
        _keys(f"{w}.grade", grade, GRADE_KEYS)
        g = f"{w}.grade"
        result["grade"] = {"exposure_ev": _num(f"{g}.exposure_ev", grade.get("exposure_ev"), -3, 3, 0.0),
                           "contrast": _num(f"{g}.contrast", grade.get("contrast"), 0.5, 2, 1.0),
                           "saturation": _num(f"{g}.saturation", grade.get("saturation"), 0, 3, 1.0),
                           "gamma": _num(f"{g}.gamma", grade.get("gamma"), 0.3, 3, 1.0),
                           "temperature_k": _num(f"{g}.temperature_k", grade.get("temperature_k"), 2000, 12000),
                           "vibrance": _num(f"{g}.vibrance", grade.get("vibrance"), -2, 2, 0.0)}
    lut = merged.get("lut")
    if lut is not None:
        if isinstance(lut, str):
            lut = {"path": lut}
        _keys(f"{w}.lut", lut, {"path", "strength"})
        if not isinstance(lut.get("path"), str) or not lut["path"].lower().endswith(".cube"):
            raise _error(f"{w}.lut.path must be a .cube file")
        path = (base / Path(lut["path"]).expanduser()).resolve()
        try:
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError as exc:
            raise CliError(EXIT_INPUT, "lut_missing", f"{w}.lut: cannot read {path}: {exc}") from exc
        result["lut"] = {"path": str(path), "sha256": digest,
                         "strength": _num(f"{w}.lut.strength", lut.get("strength"), 0, 1, 1.0)}
    result["sharpen"] = _num(f"{w}.sharpen", merged.get("sharpen"), 0, 1)
    video = merged.get("video", {})
    _keys(f"{w}.video", video, VIDEO_KEYS)
    if video.get("encoder", "auto") not in ENCODERS:
        raise _error(f"{w}.video.encoder must be one of {', '.join(ENCODERS)}")
    result["video"] = {"encoder": video.get("encoder", "auto"),
                       "quality": _num(f"{w}.video.quality", video.get("quality"), 0, 51, 20.0)}
    result["timeout"] = _num(f"{w}.timeout", merged.get("timeout"), 10, 86400, 7200.0)
    if not any(result[key] for key in ("reframe", "stabilize", "crop", "scale", "denoise", "grade", "lut", "sharpen")):
        raise _error(f"{w} sets no effect")
    return result


# --- filter graph ---------------------------------------------------------------

def v_fov(h_fov: float, width: int, height: int) -> float:
    """Vertical field of view that keeps a rectilinear view undistorted."""
    return math.degrees(2 * math.atan(math.tan(math.radians(h_fov) / 2) * height / width))


def _rotation(yaw: float, pitch: float, roll: float) -> list[list[float]]:
    """v360's view orientation: Ry(yaw) * Rx(pitch) * Rz(roll)."""
    y, p, r = (math.radians(v) for v in (yaw, pitch, roll))
    cy, sy, cp, sp, cr, sr = math.cos(y), math.sin(y), math.cos(p), math.sin(p), math.cos(r), math.sin(r)
    ry = [[cy, 0, sy], [0, 1, 0], [-sy, 0, cy]]
    rx = [[1, 0, 0], [0, cp, -sp], [0, sp, cp]]
    rz = [[cr, -sr, 0], [sr, cr, 0], [0, 0, 1]]
    return _mul(_mul(ry, rx), rz)


def _mul(a, b):
    return [[sum(a[i][k] * b[k][j] for k in range(3)) for j in range(3)] for i in range(3)]


def _angles(m) -> tuple[float, float, float]:
    """Inverse of :func:`_rotation`."""
    pitch = math.asin(max(-1.0, min(1.0, -m[1][2])))
    return (math.degrees(math.atan2(m[0][2], m[2][2])), math.degrees(pitch),
            math.degrees(math.atan2(m[1][0], m[1][1])))


def _view_at(points: list[dict], t: float) -> dict:
    if t <= points[0]["t"]:
        return dict(points[0])
    if t >= points[-1]["t"]:
        return dict(points[-1])
    i = next(i for i in range(len(points) - 1) if points[i]["t"] <= t < points[i + 1]["t"])
    a, b = points[i], points[i + 1]
    u = (t - a["t"]) / (b["t"] - a["t"])
    return {key: a[key] + (b[key] - a[key]) * u for key in ("yaw", "pitch", "roll", "h_fov")}


def keyframe_commands(reframe: dict, duration: float, fps: float) -> str:
    """sendcmd lines that move the v360 view between keyframes, once per frame.

    v360 applies a yaw/pitch/roll command as a rotation relative to the current
    view (right-multiplied), while field-of-view commands are absolute. So each
    frame sends the relative rotation from the previous view to the interpolated
    one, decomposed into yaw/pitch/roll, plus the absolute fields of view. The
    filter starts at the view of t=0 (see :func:`graph`).
    """
    points = reframe["keyframes"]
    # Each command rebuilds v360's whole remap table (~0.1 s at 4K), so only
    # parameters that changed are sent, at most ``update_hz`` times a second.
    rate = min(fps, reframe.get("update_hz") or fps)
    lines = []
    current = _view_at(points, 0.0)
    orientation = _rotation(current["yaw"], current["pitch"], current["roll"])
    fov = current["h_fov"]
    for n in range(1, int(math.ceil(duration * rate)) + 1):
        t = n / rate
        view = _view_at(points, t)
        target = _rotation(view["yaw"], view["pitch"], view["roll"])
        inverse = [list(row) for row in zip(*orientation)]
        deltas = dict(zip(("yaw", "pitch", "roll"), _angles(_mul(inverse, target))))
        commands = [f"[enter] v360@view {key} {value:.6f}" for key, value in deltas.items() if abs(value) > 1e-6]
        if commands:
            orientation = target
        if abs(view["h_fov"] - fov) > 1e-6:
            fov = view["h_fov"]
            # h_fov + v_fov rather than a single d_fov: d_fov sent in the same
            # frame as a rotation is close but not exact (49 dB vs identical).
            commands += [f"[enter] v360@view h_fov {fov:.4f}",
                         f"[enter] v360@view v_fov {v_fov(fov, reframe['width'], reframe['height']):.4f}"]
        if commands:
            lines.append(f"{t - 0.5 / fps:.6f} " + ", ".join(commands) + ";")
    return "\n".join(lines) + "\n"


def command_count(reframe: dict, duration: float, fps: float) -> int:
    return keyframe_commands(reframe, duration, fps).count("[enter]")


def _lutyuv(grade: dict) -> str | None:
    gain = 2 ** grade["exposure_ev"]
    if gain == 1 and grade["contrast"] == 1 and grade["gamma"] == 1 and grade["saturation"] == 1:
        return None
    # Limited-range 10-bit: luma 64-940, chroma 64-960 around 512.
    y = (f"clip(pow(clip(((val-64)/876*{gain:.6f}-0.5)*{grade['contrast']:.6f}+0.5,0,1),{1 / grade['gamma']:.6f})"
         f"*876+64,64,940)")
    c = f"clip((val-512)*{grade['saturation']:.6f}+512,64,960)"
    return f"lutyuv=y='{y}':u='{c}':v='{c}'"


def graph(params: dict, stab_pass: int | None = None) -> str:
    """The -vf chain. ``stab_pass`` 1 ends at vidstabdetect (analysis pass)."""
    chain = []
    r = params["reframe"]
    if r:
        view = _view_at(r["keyframes"], 0.0) if r["keyframes"] else r  # keyframes start from their t=0 view
        chain.append(f"v360@view=input=e:output=flat:yaw={view['yaw']:g}:pitch={view['pitch']:g}:roll={view['roll']:g}"
                     f":h_fov={view['h_fov']:g}:v_fov={v_fov(view['h_fov'], r['width'], r['height']):.4f}"
                     f":w={r['width']}:h={r['height']}:interp=cubic")
        if r["keyframes"]:
            chain.insert(0, "sendcmd=f=view.cmd")
    s = params["stabilize"]
    if s:
        if stab_pass == 1:
            chain.append(f"vidstabdetect=shakiness={s['shakiness']:g}:result=transforms.trf")
            return ",".join(chain)
        chain.append(f"vidstabtransform=input=transforms.trf:smoothing={s['smoothing']:g}:zoom={s['zoom']:g}:optzoom=0")
    c = params["crop"]
    if c:
        x = f"{c['x']:g}" if c["x"] is not None else "(iw-ow)/2"
        y = f"{c['y']:g}" if c["y"] is not None else "(ih-oh)/2"
        chain.append(f"crop={c['width']}:{c['height']}:{x}:{y}")
    sc = params["scale"]
    if sc:
        chain.append(f"scale={sc['width'] or -2}:{sc['height'] or -2}:flags=lanczos")
    if params["denoise"]:
        d = params["denoise"]
        chain.append(f"hqdn3d={d:g}:{d * 0.75:g}:{d * 1.5:g}:{d * 1.125:g}")
    g = params["grade"]
    if g:
        lut = _lutyuv(g)
        if lut:
            chain.append(lut)
        if g["temperature_k"]:
            chain.append(f"colortemperature=temperature={g['temperature_k']:g}")
        if g["vibrance"]:
            chain.append(f"vibrance=intensity={g['vibrance']:g}")
    lut = params["lut"]
    if lut:
        if lut["strength"] >= 1:
            chain.append("lut3d=file=grade.cube:interp=tetrahedral")
        else:
            chain.append(f"format=gbrp10le,split[orig][tolut];[tolut]lut3d=file=grade.cube:interp=tetrahedral[graded];"
                         f"[graded][orig]blend=all_mode=normal:all_opacity={lut['strength']:g}")
    if params["sharpen"]:
        chain.append(f"cas=strength={params['sharpen']:g}")
    chain.append("format=yuv420p10le")
    return ",".join(chain)


# --- render ---------------------------------------------------------------------

def _encoder_args(encoder: str, quality: float) -> list[str]:
    from .timeline import _encoder_args as shared
    return shared(encoder, quality)


def _ffmpeg(command: list[str], cwd: str, timeout: float, what: str) -> None:
    try:
        completed = subprocess.run(command, cwd=cwd, capture_output=True, text=True, encoding="utf-8",
                                   errors="replace", timeout=timeout, creationflags=_NO_WINDOW)
    except subprocess.TimeoutExpired as exc:
        raise CliError(EXIT_TIMEOUT, "effects_timeout", f"{what} exceeded {timeout:g} seconds") from exc
    if completed.returncode != 0:
        tail = "\n".join((completed.stderr or "").strip().splitlines()[-8:])
        raise CliError(EXIT_VALIDATION, "effects_ffmpeg_failed", f"{what} failed: {tail[-800:]}")


def is_equirectangular(info: dict) -> bool:
    return bool(info["width"] and info["height"] and abs(info["width"] / info["height"] - 2.0) < 0.01)


def render(source: Path, output: Path, params: dict, on_verified=None) -> dict:
    from .timeline import pick_encoder
    started = time.monotonic()
    if output.exists():
        raise CliError(EXIT_VALIDATION, "output_exists", f"{output} already exists; it is never overwritten")
    ffmpeg = media.find_tool("ffmpeg")
    if not ffmpeg:
        raise CliError(EXIT_VALIDATION, "ffmpeg_missing", "ffmpeg is required for the effects stage")
    info = analysis.describe(source)
    warnings = []
    if params["reframe"] and not is_equirectangular(info):
        raise CliError(EXIT_INPUT, "reframe_needs_equirect",
                       f"reframe needs a 2:1 equirectangular panorama; {source.name} is {info['width']}x{info['height']}")
    if not params["reframe"] and is_equirectangular(info):
        warnings.append("the source looks like a 360 panorama; re-encoding drops its 360 metadata")
    if params["stabilize"]:
        warnings.append("stabilize (vidstab) works in 8 bits: the stabilised video is 8-bit precision")
    encoder = pick_encoder(params["video"]["encoder"])
    output.parent.mkdir(parents=True, exist_ok=True)
    temp = output.with_name(f"{output.stem}.partial-{os.getpid()}-{int(time.time())}.mp4")
    timeout = params["timeout"]
    with tempfile.TemporaryDirectory() as work:
        if params["lut"]:
            shutil.copyfile(params["lut"]["path"], Path(work) / "grade.cube")
        if params["reframe"] and params["reframe"]["keyframes"]:
            (Path(work) / "view.cmd").write_text(
                keyframe_commands(params["reframe"], info["duration"], info["fps"] or 30.0), encoding="utf-8")
        # Hardware decoding when a GPU decoder exists (filters still run on the CPU).
        base = [ffmpeg, "-hide_banner", "-nostdin", "-nostats", "-v", "error", "-hwaccel", "auto", "-i", str(source)]
        try:
            if params["stabilize"]:
                _ffmpeg(base + ["-map", "0:v:0", "-vf", graph(params, stab_pass=1), "-f", "null", "-"],
                        work, timeout, "stabilisation analysis")
            _ffmpeg(base + ["-map", "0:v:0", "-map", "0:a?", "-map_metadata", "0", "-vf", graph(params),
                            *_encoder_args(encoder, params["video"]["quality"]), "-c:a", "copy",
                            "-movflags", "+faststart", "-f", "mp4", str(temp)], work, timeout, "effects render")
            out = analysis.describe(temp)
            frames = media.full_decode(temp, timeout=timeout)
            failures = []
            source_frames = info["frames"]
            if frames is not None and frames != source_frames:
                # The header count includes frames an edit list hides (e.g. a cut
                # that does not start on a keyframe): count what really decodes.
                source_frames = media.full_decode(source, timeout=timeout)
            if frames is not None and source_frames is not None and frames != source_frames:
                failures.append(f"{frames} video frames, the source decodes to {source_frames}")
            if info["has_audio"] and not out["has_audio"]:
                failures.append("the audio stream was lost")
            if failures:
                raise CliError(EXIT_VALIDATION, "effects_validation_failed", "; ".join(failures))
            digest = media.sha256_file(temp)
            if on_verified:
                on_verified(digest)
            try:
                os.rename(temp, output)
            except FileExistsError as exc:
                raise CliError(EXIT_VALIDATION, "output_exists", f"{output} appeared during the render") from exc
        finally:
            if temp.exists():
                temp.unlink()
    return {"ok": True, "sha256": digest, "size": out["size"], "duration": out["duration"], "video_frames": frames,
            "source_frames": source_frames, "width": out["width"], "height": out["height"], "fps": out["fps"],
            "video_codec": out["video_codec"], "pix_fmt": out["pix_fmt"], "encoder": encoder,
            "filter_chain": graph(params), "warnings": warnings,
            "elapsed_ms": round((time.monotonic() - started) * 1000)}
