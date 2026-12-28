"""Audio stage: ffmpeg filters on a finished video, video stream copied untouched.

Nothing here touches DJI Studio, the desktop, the mouse or the clipboard: it is
ffmpeg and ffprobe only, so it runs the same on any desktop.

Filter order is fixed (the spec only sets values): highpass -> lowpass ->
denoise (afftdn) -> compressor -> gain -> loudness (two-pass EBU R128
loudnorm). The result is written to a temporary file next to the output,
validated, hashed, and only then renamed into place; an existing file is never
overwritten.
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

from . import ffstage, media
from .errors import CliError, EXIT_INPUT, EXIT_VALIDATION
from .ffstage import check_keys as _keys, number as _number

AUDIO_KEYS = {"highpass_hz", "lowpass_hz", "denoise_db", "compressor", "gain_db", "loudness", "bitrate_kbps", "timeout"}
COMPRESSOR_KEYS = {"threshold_db", "ratio", "attack_ms", "release_ms", "makeup_db"}
LOUDNESS_KEYS = {"integrated_lufs", "true_peak_db", "lra"}
SAMPLE_RATE = 48000
LOUDNESS_TOLERANCE_LU = 1.0


def normalize(where: str, defaults: dict, override: dict) -> dict:
    """Validate and complete audio parameters; every key is always present."""
    _keys(f"{where}.audio", override, AUDIO_KEYS)
    merged = {**defaults, **override}
    result = {
        "highpass_hz": _number(f"{where}.audio.highpass_hz", merged.get("highpass_hz"), 10, 2000),
        "lowpass_hz": _number(f"{where}.audio.lowpass_hz", merged.get("lowpass_hz"), 1000, 23000),
        "denoise_db": _number(f"{where}.audio.denoise_db", merged.get("denoise_db"), 1, 97),
        "gain_db": _number(f"{where}.audio.gain_db", merged.get("gain_db"), -30, 30, 0.0),
        "bitrate_kbps": _number(f"{where}.audio.bitrate_kbps", merged.get("bitrate_kbps"), 64, 512, 256.0),
        "timeout": _number(f"{where}.audio.timeout", merged.get("timeout"), 10, 86400, 900.0),
        "compressor": None, "loudness": None,
    }
    if result["highpass_hz"] and result["lowpass_hz"] and result["highpass_hz"] >= result["lowpass_hz"]:
        raise ffstage.spec_error(f"{where}.audio.highpass_hz must be below lowpass_hz")
    compressor = merged.get("compressor")
    if compressor is not None:
        _keys(f"{where}.audio.compressor", compressor, COMPRESSOR_KEYS)
        c = f"{where}.audio.compressor"
        result["compressor"] = {
            "threshold_db": _number(f"{c}.threshold_db", compressor.get("threshold_db"), -60, 0, -18.0),
            "ratio": _number(f"{c}.ratio", compressor.get("ratio"), 1, 20, 3.0),
            "attack_ms": _number(f"{c}.attack_ms", compressor.get("attack_ms"), 0.01, 2000, 20.0),
            "release_ms": _number(f"{c}.release_ms", compressor.get("release_ms"), 0.01, 9000, 250.0),
            "makeup_db": _number(f"{c}.makeup_db", compressor.get("makeup_db"), 0, 36, 0.0),
        }
    loudness = merged.get("loudness")
    if loudness is not None:
        _keys(f"{where}.audio.loudness", loudness, LOUDNESS_KEYS)
        l = f"{where}.audio.loudness"
        result["loudness"] = {
            "integrated_lufs": _number(f"{l}.integrated_lufs", loudness.get("integrated_lufs"), -70, -5, -16.0),
            "true_peak_db": _number(f"{l}.true_peak_db", loudness.get("true_peak_db"), -9, 0, -1.5),
            "lra": _number(f"{l}.lra", loudness.get("lra"), 1, 50, 11.0),
        }
    return result


def _db_to_linear(db: float) -> float:
    return 10 ** (db / 20)


def pre_filters(params: dict) -> list[str]:
    """Everything before loudnorm, in the fixed order."""
    chain = []
    if params["highpass_hz"]:
        chain.append(f"highpass=f={params['highpass_hz']:g}")
    if params["lowpass_hz"]:
        chain.append(f"lowpass=f={params['lowpass_hz']:g}")
    if params["denoise_db"]:
        chain.append(f"afftdn=nr={params['denoise_db']:g}")
    c = params["compressor"]
    if c:
        threshold = max(_db_to_linear(c["threshold_db"]), 0.000976563)
        chain.append(f"acompressor=threshold={threshold:.6f}:ratio={c['ratio']:g}:attack={c['attack_ms']:g}"
                     f":release={c['release_ms']:g}:makeup={_db_to_linear(c['makeup_db']):.6f}")
    if params["gain_db"]:
        chain.append(f"volume={params['gain_db']:g}dB")
    return chain


def _loudnorm(params: dict, measured: dict | None) -> str:
    l = params["loudness"]
    base = f"loudnorm=I={l['integrated_lufs']:g}:TP={l['true_peak_db']:g}:LRA={l['lra']:g}"
    if measured is None:
        return base + ":print_format=json"
    return (base + f":measured_I={measured['input_i']}:measured_TP={measured['input_tp']}"
            f":measured_LRA={measured['input_lra']}:measured_thresh={measured['input_thresh']}"
            f":offset={measured['target_offset']}:linear=true:print_format=json")


def filter_chain(params: dict, measured: dict | None = None, duration: float | None = None) -> str:
    chain = pre_filters(params)
    if params["loudness"]:
        chain.append(_loudnorm(params, measured))
    chain.append(f"aresample={SAMPLE_RATE}")  # loudnorm's dynamic mode upsamples to 192 kHz
    if duration:
        # loudnorm's dynamic mode pads up to ~0.1 s of tail: keep the source length.
        chain.append(f"atrim=duration={duration:.6f}")
    return ",".join(chain)


def _duration(stream: dict) -> float | None:
    try:
        return float(stream["duration"])
    except (KeyError, TypeError, ValueError):
        return None


def _run(command: list[str], timeout: float, what: str) -> str:
    return ffstage.run([ffstage.ffmpeg_path("the audio stage"), *command], timeout, f"ffmpeg {what}",
                       timeout_code="audio_timeout", failed_code="audio_ffmpeg_failed")


def _last_json(text: str) -> dict:
    end = text.rfind("}")
    start = text.rfind("{", 0, end)
    if start < 0 or end < 0:
        raise CliError(EXIT_VALIDATION, "audio_loudnorm_output", "loudnorm printed no measurement")
    try:
        return json.loads(text[start:end + 1])
    except json.JSONDecodeError as exc:
        raise CliError(EXIT_VALIDATION, "audio_loudnorm_output", f"Unreadable loudnorm measurement: {exc}") from exc


def measure_loudnorm(source: Path, params: dict, timeout: float) -> dict:
    """First loudnorm pass, measured after the other filters."""
    chain = ",".join(pre_filters(params) + [_loudnorm(params, None)])
    text = _run(["-hide_banner", "-nostdin", "-nostats", "-v", "info", "-i", str(source),
                 "-map", "0:a:0", "-af", chain, "-f", "null", "-"], timeout, "loudness measurement")
    measured = _last_json(text)
    for key in ("input_i", "input_tp", "input_lra", "input_thresh", "target_offset"):
        value = measured.get(key)
        try:
            if value is None or not (float(value) == float(value)) or abs(float(value)) == float("inf"):
                raise ValueError
        except (TypeError, ValueError):
            raise CliError(EXIT_VALIDATION, "audio_silent",
                           f"Loudness cannot be measured ({key}={value!r}); the audio may be silent or too short")
    return measured


_EBU_I = re.compile(r"Integrated loudness:\s*I:\s*(-?[\d.]+|-inf)\s*LUFS", re.S)
_EBU_PEAK = re.compile(r"True peak:\s*Peak:\s*(-?[\d.]+|-inf)\s*dBFS", re.S)


def measure_output(path: Path, timeout: float) -> dict:
    """Decode the whole audio stream (errors fail it) and measure R128 loudness."""
    text = _run(["-hide_banner", "-nostdin", "-nostats", "-v", "info", "-xerror", "-i", str(path),
                 "-map", "0:a:0", "-af", "ebur128=peak=true:framelog=quiet", "-f", "null", "-"],
                timeout, "output audio decode")
    return _loudness_summary(text)


def _loudness_summary(text: str) -> dict:
    found_i, found_peak = _EBU_I.findall(text), _EBU_PEAK.findall(text)
    as_float = lambda v: None if v == "-inf" else float(v)
    return {"integrated_lufs": as_float(found_i[-1]) if found_i else None,
            "true_peak_dbfs": as_float(found_peak[-1]) if found_peak else None}


def measure_segments(path: Path, segments: list[list[float]], timeout: float) -> dict:
    """Measure concatenated selected audio, not the entire source or a final render.

    Trim by time after decoding and reset timestamps independently. The
    measured stream includes no discarded intervals, external mix or fades.
    """
    if not segments:
        raise CliError(EXIT_INPUT, "loudness_no_segments", "At least one selected audio interval is required")
    filters, labels = [], [f"[a{i}]" for i in range(len(segments))]
    if len(segments) > 1:
        filters.append(f"[0:a:0]asplit={len(segments)}" + "".join(f"[s{i}]" for i in range(len(segments))))
    for i, (start, end) in enumerate(segments):
        src = f"[s{i}]" if len(segments) > 1 else "[0:a:0]"
        filters.append(f"{src}atrim=start={start:.6f}:end={end:.6f},asetpts=PTS-STARTPTS{labels[i]}")
    joined = labels[0]
    if len(segments) > 1:
        filters.append("".join(labels) + f"concat=n={len(segments)}:v=0:a=1[joined]")
        joined = "[joined]"
    filters.append(f"{joined}ebur128=peak=true:framelog=quiet[measured]")
    log = _run(["-hide_banner", "-nostdin", "-nostats", "-v", "info", "-xerror", "-i", str(path),
                "-filter_complex", ";".join(filters), "-map", "[measured]", "-f", "null", "-"],
               timeout, "selected audio loudness")
    return _loudness_summary(log)


def _streams(info: dict, kind: str) -> list[dict]:
    return [s for s in info.get("streams", []) if s.get("codec_type") == kind]


def has_audio(path: Path) -> bool:
    return bool(_streams(media.probe(path), "audio"))


def render(source: Path, output: Path, params: dict, on_verified=None) -> dict:
    """Process ``source`` into a new ``output``; return verification details.

    ``on_verified(sha256)`` runs after validation and before the rename, so a
    caller can record what it is about to publish.
    """
    started = time.monotonic()
    timeout = params["timeout"]
    ffstage.refuse_existing(output)
    source_info = media.probe(source)
    source_video, source_audio = _streams(source_info, "video"), _streams(source_info, "audio")
    if not source_video:
        raise CliError(EXIT_INPUT, "source_has_no_video", f"{source} has no video stream")
    if not source_audio:
        raise CliError(EXIT_INPUT, "source_has_no_audio", f"{source} has no audio stream to process")
    measured = measure_loudnorm(source, params, timeout) if params["loudness"] else None
    audio_seconds = _duration(source_audio[0])
    chain = filter_chain(params, measured, audio_seconds)
    with ffstage.partial_file(output) as temp:
        log = _run([
            "-hide_banner", "-nostdin", "-nostats", "-v", "info", "-i", str(source),
            "-map", "0:v:0", "-map", "0:a:0", "-map_metadata", "0", "-c:v", "copy",
            "-af", chain, "-c:a", "aac", "-b:a", f"{int(params['bitrate_kbps'])}k",
            "-ar", str(SAMPLE_RATE), "-movflags", "+faststart", "-f", "mp4", str(temp),
        ], timeout, "audio render")
        normalization = _last_json(log).get("normalization_type") if params["loudness"] else None
        out_info = media.probe(temp)
        out_video, out_audio = _streams(out_info, "video"), _streams(out_info, "audio")
        failures = []
        if not out_video or not out_audio:
            failures.append("output lacks a video or an audio stream")
        else:
            if out_video[0].get("codec_name") != source_video[0].get("codec_name"):
                failures.append("video codec changed")
            src_frames, out_frames = source_video[0].get("nb_frames"), out_video[0].get("nb_frames")
            if src_frames and out_frames and src_frames != out_frames:
                failures.append(f"video frame count changed ({src_frames} -> {out_frames})")
            for kind, before, after, tolerance in (
                    ("video", _duration(source_video[0]), _duration(out_video[0]), 0.002),
                    ("audio", audio_seconds, _duration(out_audio[0]), 0.05)):
                if before is not None and after is not None and abs(before - after) > tolerance:
                    failures.append(f"{kind} duration changed ({before:.3f}s -> {after:.3f}s)")
        out_duration = float(out_info.get("format", {}).get("duration") or 0)
        loudness = measure_output(temp, timeout)
        warnings = []
        if normalization == "dynamic":
            warnings.append("loudnorm used dynamic mode: the target needed more than a linear gain within the "
                            "true-peak limit")
        peak = loudness["true_peak_dbfs"]
        if peak is not None and peak >= 0:
            warnings.append(f"measured true peak {peak:g} dBTP reaches or exceeds 0 dBTP on the full processed clip")
        target = params["loudness"]
        within = None
        if target and loudness["integrated_lufs"] is not None:
            within = abs(loudness["integrated_lufs"] - target["integrated_lufs"]) <= LOUDNESS_TOLERANCE_LU
            if not within:
                warnings.append(f"integrated loudness {loudness['integrated_lufs']:g} LUFS is more than "
                                f"{LOUDNESS_TOLERANCE_LU:g} LU from the {target['integrated_lufs']:g} LUFS target")
        if target and loudness["true_peak_dbfs"] is not None and loudness["true_peak_dbfs"] > target["true_peak_db"] + 0.5:
            warnings.append(f"true peak {loudness['true_peak_dbfs']:g} dBTP is above the {target['true_peak_db']:g} dBTP limit")
        if failures:
            raise CliError(EXIT_VALIDATION, "audio_validation_failed", "; ".join(failures))
        digest = ffstage.publish(temp, output, on_verified)
    return {
        "ok": True, "sha256": digest, "size": output.stat().st_size, "duration": out_duration,
        "video_codec": out_video[0].get("codec_name"), "video_frames": out_video[0].get("nb_frames"),
        "audio_codec": out_audio[0].get("codec_name"), "audio_sample_rate": out_audio[0].get("sample_rate"),
        "filter_chain": chain, "source_loudness": (
            {"integrated_lufs": float(measured["input_i"]), "true_peak_dbfs": float(measured["input_tp"]),
             "lra": float(measured["input_lra"])} if measured else None),
        "output_loudness_scope": "full_processed_clip", "output_loudness": loudness, "loudness_within_tolerance": within, "normalization_type": normalization,
        "warnings": warnings, "elapsed_ms": round((time.monotonic() - started) * 1000),
    }
