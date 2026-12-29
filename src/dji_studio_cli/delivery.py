"""Publish one local H.264 picture track and a finished mono/stereo mix as a sharing MP4."""
from __future__ import annotations

import math
import re
import subprocess
import sys
import tempfile
from pathlib import Path

from . import audio, ffstage, media
from .errors import CliError, EXIT_INPUT, EXIT_OK, EXIT_TIMEOUT, EXIT_VALIDATION


def _streams(report, kind):
    return [s for s in report["streams"] if s.get("codec_type") == kind]


def _number(stream, key):
    try:
        value = float(stream[key])
        if not math.isfinite(value):
            raise ValueError()
        return value
    except (KeyError, TypeError, ValueError) as exc:
        raise CliError(EXIT_INPUT, "package_timing_unknown", f"Cannot verify stream {key}") from exc


def _probe(path):
    if not path.is_file():
        raise CliError(EXIT_INPUT, "package_input_missing", f"No local input file: {path}")
    # Limit probing/rendering to ordinary local containers, not playlists or URLs.
    with path.open("rb") as f:
        header = f.read(12)
    if header[4:8] != b"ftyp" and not (header[:4] in {b"RIFF", b"RF64"} and header[8:12] == b"WAVE"):
        raise CliError(EXIT_INPUT, "package_input_format", "Expected a local MP4/MOV (ftyp) or WAV file")
    return media.probe(path)


def _video_digest(ffmpeg, path, timeout):
    cmd = [ffmpeg, "-v", "error", "-nostdin", "-protocol_whitelist", "file", "-i", str(path), "-map", "0:v:0",
           "-c", "copy", "-f", "hash", "-hash", "sha256", "-"]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired as exc:
        raise CliError(EXIT_TIMEOUT, "package_hash_timeout", "Video stream hash timed out") from exc
    match = re.fullmatch(r"SHA256=([0-9a-fA-F]{64})", result.stdout.strip())
    if result.returncode or not match:
        raise CliError(EXIT_VALIDATION, "package_hash_failed", "Could not hash video packets")
    return match[1].lower()


def package(args):
    picture = Path(args.input).expanduser().resolve()
    mix = Path(args.audio).expanduser().resolve() if args.audio else picture
    output = Path(args.output).expanduser().absolute()
    if output.suffix.lower() != ".mp4" or output.is_symlink() or output.resolve() in {picture, mix}:
        raise CliError(EXIT_INPUT, "package_output_path", "Choose a new .mp4 file distinct from both inputs")
    ffstage.refuse_existing(output)
    if not math.isfinite(args.timeout) or args.timeout <= 0 or not 64 <= args.audio_kbps <= 512:
        raise CliError(EXIT_INPUT, "package_parameters", "Timeout must be positive and audio bitrate 64-512 kb/s")
    ffmpeg = ffstage.ffmpeg_path("delivery packaging")
    pic = _probe(picture)
    videos = _streams(pic, "video")
    sounds = _streams(_probe(mix) if mix != picture else pic, "audio")
    if len(videos) != 1 or videos[0].get("codec_name") != "h264":
        raise CliError(EXIT_INPUT, "package_picture", "Expected exactly one H.264 picture stream; no video transcoding")
    if len(sounds) != 1 or sounds[0].get("channels") not in {1, 2}:
        raise CliError(EXIT_INPUT, "package_audio", "Choose one mono or stereo finished mix for delivery")
    video, sound = videos[0], sounds[0]
    seconds, sound_seconds = _number(video, "duration"), _number(sound, "duration")
    # WAV has no explicit start_time and starts at zero by definition.
    start = lambda s: _number(s, "start_time") if "start_time" in s else 0.
    if min(seconds, sound_seconds) <= 0 or abs(start(video)) > .001 or abs(start(sound)) > .001:
        raise CliError(EXIT_INPUT, "package_timing", "Both streams must start at zero and have positive durations")
    if abs(seconds - sound_seconds) > .05:
        raise CliError(EXIT_INPUT, "package_length_mismatch", "Picture and mix differ by more than 50 ms; align them first")
    plan = {"type": "package", "backend": "ffmpeg", "output": str(output), "picture": str(picture), "audio": str(mix),
            "audio_mode": "replace" if args.audio else "source", "video_mode": "copy",
            "audio_codec": "aac-lc", "audio_kbps": args.audio_kbps, "video_seconds": seconds,
            "audio_seconds": sound_seconds, "faststart": True}
    if not args.apply:
        return {**plan, "status": "preview"}
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent, prefix=".dji-package-") as scratch:
        staged = Path(scratch) / "verified.mp4"
        command = [ffmpeg, "-nostdin", "-v", "error", "-xerror", "-protocol_whitelist", "file", "-i", str(picture)]
        if mix != picture:
            command += ["-protocol_whitelist", "file", "-i", str(mix)]
        command += ["-map", "0:v:0", "-map", f"{int(mix != picture)}:a:0", "-map_metadata", "-1",
                    "-map_chapters", "-1", "-c:v", "copy", "-c:a", "aac", "-profile:a", "aac_low", "-ar", "48000",
                    "-b:a", f"{args.audio_kbps}k", "-movflags", "+faststart", "-f", "mp4", str(staged)]
        ffstage.run(command, args.timeout, "delivery packaging", timeout_code="package_timeout", failed_code="package_failed")
        out = media.probe(staged)
        v, a = _streams(out, "video"), _streams(out, "audio")
        if (len(v) != 1 or len(a) != 1 or v[0]["codec_name"] != "h264" or
                (a[0]["codec_name"], a[0].get("profile"), a[0]["channels"]) != ("aac", "LC", sound["channels"]) or
                (v[0].get("width"), v[0].get("height")) != (video.get("width"), video.get("height")) or
                abs(start(v[0])) > .001 or abs(start(a[0])) > .001 or
                abs(_number(v[0], "duration") - seconds) > .002 or abs(_number(a[0], "duration") - sound_seconds) > .05):
            raise CliError(EXIT_VALIDATION, "package_streams_changed", "Output stream format or duration does not match")
        source_video = _video_digest(ffmpeg, picture, args.timeout)
        if source_video != _video_digest(ffmpeg, staged, args.timeout):
            raise CliError(EXIT_VALIDATION, "package_video_changed", "Video packet payloads changed; file not published")
        frames = media.full_decode(staged, timeout=args.timeout)
        if not frames or (str(video.get("nb_frames", "")).isdigit() and frames != int(video["nb_frames"])):
            raise CliError(EXIT_VALIDATION, "package_frames_changed", "Output frame count could not be verified")
        loudness = audio.measure_output(staged, args.timeout)
        peak = loudness.get("true_peak_dbfs")
        warnings = [f"Delivery mix reaches {peak:g} dBTP"] if peak is not None and peak >= 0 else []
        digest = ffstage.publish(staged, output)
    return {**plan, "status": "verified", "sha256": digest, "video_stream_sha256": source_video, "video_frames": frames,
            "audio_channels": a[0]["channels"], "output_loudness": loudness, "output_loudness_scope": "delivery_mix",
            "warnings": warnings}


def cmd_package(args):
    from .cli import _print_json
    try:
        payload = package(args)
    except (CliError, OSError) as exc:
        if not isinstance(exc, CliError):
            exc = CliError(EXIT_INPUT, "package_io_failure", str(exc))
        payload = {"type": "package", "status": "failed", "error": exc.as_error()}
        if args.json:
            _print_json(payload)
        else:
            print(f"error [{exc.error_code}]: {exc.message}", file=sys.stderr)
        return exc.exit_code
    if args.json:
        _print_json(payload)
    else:
        print(f"{payload['status']}: copy H.264 + AAC-LC {args.audio_kbps} kb/s -> {payload['output']}")
    return EXIT_OK
