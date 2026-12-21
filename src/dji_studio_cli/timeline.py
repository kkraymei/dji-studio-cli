"""Rough-cut stage: assemble clip outputs into one timeline.

A spec's ``timeline`` lists pieces of clips (``clip``, optional ``in``/``out``
seconds and a ``remove_silence`` rule). The result is

* ``output``: a rendered MP4 (re-encoded; NVENC HEVC when available), and/or
* ``xml``: an FCP7 XML (xmeml v4) sequence that Premiere Pro, Resolve and
  Final Cut import, referencing the clip files with the same cuts, so the
  rough cut can be refined in an editor without re-rendering anything.

ffmpeg only; no window, mouse or clipboard is involved.
"""
from __future__ import annotations

import functools
import os
import subprocess
import tempfile
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import quote

from . import analysis, media
from .errors import CliError, EXIT_INPUT, EXIT_TIMEOUT, EXIT_VALIDATION

TIMELINE_KEYS = {"name", "output", "xml", "items", "remove_silence", "video", "audio_bitrate_kbps", "timeout"}
ITEM_KEYS = {"clip", "in", "out", "remove_silence"}
VIDEO_KEYS = {"encoder", "quality", "fps", "width", "height"}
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


def normalize(raw, clip_ids: list[str], output_dir: Path) -> dict | None:
    """Validate ``timeline``; paths are resolved against ``output_dir``."""
    if raw is None:
        return None
    _keys("timeline", raw, TIMELINE_KEYS)
    output, xml = raw.get("output"), raw.get("xml")
    if output is None and xml is None:
        raise _error("timeline needs output (.mp4), xml (.xml) or both")
    if output is not None and (not isinstance(output, str) or not output.lower().endswith(".mp4")):
        raise _error("timeline.output must be a .mp4 path")
    if xml is not None and (not isinstance(xml, str) or not xml.lower().endswith(".xml")):
        raise _error("timeline.xml must be a .xml path")
    rule = analysis.silence_params("timeline.remove_silence", raw.get("remove_silence"))
    items_in = raw.get("items")
    if items_in is None:
        items_in = [{"clip": clip_id} for clip_id in clip_ids]
    if not isinstance(items_in, list) or not items_in:
        raise _error("timeline.items must be a non-empty array")
    items = []
    for index, item in enumerate(items_in, 1):
        where = f"timeline.items[{index}]"
        if isinstance(item, str):
            item = {"clip": item}
        _keys(where, item, ITEM_KEYS)
        if item.get("clip") not in clip_ids:
            raise _error(f"{where}.clip must be one of the clip ids: {', '.join(clip_ids)}")
        start = _num(f"{where}.in", item.get("in"), 0, 86400, 0.0)
        end = _num(f"{where}.out", item.get("out"), 0, 86400)
        if end is not None and end <= start:
            raise _error(f"{where}.out must be after in")
        item_rule = rule if "remove_silence" not in item else analysis.silence_params(
            f"{where}.remove_silence", item["remove_silence"])
        items.append({"clip": item["clip"], "in": start, "out": end, "remove_silence": item_rule})
    video = raw.get("video", {})
    _keys("timeline.video", video, VIDEO_KEYS)
    encoder = video.get("encoder", "auto")
    if encoder not in ENCODERS:
        raise _error(f"timeline.video.encoder must be one of {', '.join(ENCODERS)}")
    name = raw.get("name", "Rough cut")
    if not isinstance(name, str) or not name.strip():
        raise _error("timeline.name must be text")
    return {
        "name": name,
        "output": str((output_dir / output).resolve()) if output else None,
        "xml": str((output_dir / xml).resolve()) if xml else None,
        "items": items,
        "video": {"encoder": encoder, "quality": _num("timeline.video.quality", video.get("quality"), 0, 51, 22.0),
                  "fps": _num("timeline.video.fps", video.get("fps"), 1, 240),
                  "width": _num("timeline.video.width", video.get("width"), 16, 16384),
                  "height": _num("timeline.video.height", video.get("height"), 16, 16384)},
        "audio_bitrate_kbps": _num("timeline.audio_bitrate_kbps", raw.get("audio_bitrate_kbps"), 64, 512, 256.0),
        "timeout": _num("timeline.timeout", raw.get("timeout"), 10, 86400, 7200.0),
    }


# --- cut list -------------------------------------------------------------------

def resolve(timeline: dict, files: dict[str, str]) -> dict:
    """Turn items into frame-snapped segments of real files (runs silence detection)."""
    infos, pieces, dropped = {}, [], []
    for index, item in enumerate(timeline["items"], 1):
        path = files[item["clip"]]
        if path not in infos:
            infos[path] = analysis.describe(Path(path))
        info = infos[path]
        fps = info["fps"] or 30.0
        start = analysis.snap(item["in"], fps)
        end = analysis.snap(min(item["out"] if item["out"] is not None else info["duration"], info["duration"]), fps)
        if end - start < 1 / fps:
            raise CliError(EXIT_INPUT, "timeline_item_empty",
                           f"timeline.items[{index}] ({item['clip']}) is empty: the clip is {info['duration']:.3f}s long")
        rule = item["remove_silence"]
        if rule and info["has_audio"]:
            silent = analysis.silences(Path(path), rule["noise_db"], rule["min_silence_s"], start, end,
                                       timeout=timeline["timeout"])
            segments = analysis.keep_segments(start, end, silent, rule, fps)
        else:
            segments = [[round(start, 6), round(end, 6)]]
        if not segments:
            dropped.append({"item": index, "clip": item["clip"], "in": start, "out": end, "reason": "all silent"})
            continue
        pieces.append({"clip": item["clip"], "file": path, "in": start, "out": end, "segments": segments,
                       "removed_seconds": round((end - start) - sum(e - s for s, e in segments), 3)})
    if not pieces:
        raise CliError(EXIT_INPUT, "timeline_empty", "Nothing is left after silence removal; lower noise_db")
    first = infos[pieces[0]["file"]]
    video = timeline["video"]
    fps = video["fps"] or first["fps"] or 30.0
    width = int(video["width"] or first["width"])
    height = int(video["height"] or first["height"])
    seconds = sum(e - s for piece in pieces for s, e in piece["segments"])
    return {"pieces": pieces, "dropped": dropped, "files": infos, "fps": fps, "width": width - width % 2, "height": height - height % 2,
            "segment_count": sum(len(p["segments"]) for p in pieces), "output_seconds": round(seconds, 3)}


def public_cut(cut: dict) -> dict:
    return {"fps": cut["fps"], "width": cut["width"], "height": cut["height"],
            "segment_count": cut["segment_count"], "output_seconds": cut["output_seconds"],
            "pieces": [{k: p[k] for k in ("clip", "in", "out", "segments", "removed_seconds")} for p in cut["pieces"]],
            "dropped": cut["dropped"]}


# --- render ---------------------------------------------------------------------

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


def _encoder_args(encoder: str, quality: float) -> list[str]:
    q = f"{quality:g}"
    if encoder == "hevc_nvenc":
        return ["-c:v", "hevc_nvenc", "-preset", "p5", "-rc", "vbr", "-cq", q, "-b:v", "0",
                "-profile:v", "main10", "-pix_fmt", "p010le", "-tag:v", "hvc1"]
    if encoder == "libx265":
        return ["-c:v", "libx265", "-preset", "medium", "-crf", q, "-pix_fmt", "yuv420p10le", "-tag:v", "hvc1"]
    if encoder == "h264_nvenc":
        return ["-c:v", "h264_nvenc", "-preset", "p5", "-rc", "vbr", "-cq", q, "-b:v", "0", "-pix_fmt", "yuv420p"]
    return ["-c:v", "libx264", "-preset", "medium", "-crf", q, "-pix_fmt", "yuv420p"]


def _between(segments: list[list[float]], offset: float) -> str:
    # A tenth of a millisecond inside each boundary: the frame at the in point is
    # kept and the frame at the out point is not, despite float rounding.
    return "+".join(f"between(t,{s - offset - 1e-4:.6f},{e - offset - 1e-4:.6f})" for s, e in segments)


def filter_graph(cut: dict) -> str:
    """One input per piece (input-seeked to its in point), selected, conformed, concatenated."""
    fps, width, height = cut["fps"], cut["width"], cut["height"]
    chains, labels = [], []
    for index, piece in enumerate(cut["pieces"]):
        info = cut["files"][piece["file"]]
        selector = _between(piece["segments"], piece["in"])
        seconds = sum(e - s for s, e in piece["segments"])
        chains.append(
            f"[{index}:v:0]select='{selector}',setpts=N/FRAME_RATE/TB,fps={fps:g},"
            f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1,format=yuv420p10le[v{index}]")
        if info["has_audio"]:
            chains.append(f"[{index}:a:0]aselect='{selector}',asetpts=N/SR/TB,aresample=48000,"
                          f"aformat=sample_fmts=fltp:channel_layouts=stereo,atrim=duration={seconds:.6f},"
                          f"apad=whole_dur={seconds:.6f}[a{index}]")
        else:
            chains.append(f"anullsrc=r=48000:cl=stereo,atrim=duration={seconds:.6f}[a{index}]")
        labels.append(f"[v{index}][a{index}]")
    chains.append(f"{''.join(labels)}concat=n={len(labels)}:v=1:a=1[vout][aout]")
    return ";\n".join(chains)


def render(timeline: dict, cut: dict, output: Path, on_verified=None) -> dict:
    started = time.monotonic()
    if output.exists():
        raise CliError(EXIT_VALIDATION, "output_exists", f"{output} already exists; it is never overwritten")
    ffmpeg = media.find_tool("ffmpeg")
    if not ffmpeg:
        raise CliError(EXIT_VALIDATION, "ffmpeg_missing", "ffmpeg is required for the timeline render")
    encoder = pick_encoder(timeline["video"]["encoder"])
    output.parent.mkdir(parents=True, exist_ok=True)
    temp = output.with_name(f"{output.stem}.partial-{os.getpid()}-{int(time.time())}.mp4")
    with tempfile.TemporaryDirectory() as scratch:
        script = Path(scratch) / "graph.txt"
        script.write_text(filter_graph(cut), encoding="utf-8")
        command = [ffmpeg, "-hide_banner", "-nostdin", "-nostats", "-v", "error"]
        for piece in cut["pieces"]:
            command += ["-hwaccel", "auto", "-ss", f"{piece['in']:.6f}", "-to", f"{piece['out']:.6f}", "-i", piece["file"]]
        command += ["-/filter_complex", str(script), "-map", "[vout]", "-map", "[aout]",
                    *_encoder_args(encoder, timeline["video"]["quality"]),
                    "-c:a", "aac", "-b:a", f"{int(timeline['audio_bitrate_kbps'])}k", "-ar", "48000",
                    "-movflags", "+faststart", "-f", "mp4", str(temp)]
        try:
            try:
                completed = subprocess.run(command, capture_output=True, text=True, encoding="utf-8",
                                           errors="replace", timeout=timeline["timeout"], creationflags=_NO_WINDOW)
            except subprocess.TimeoutExpired as exc:
                raise CliError(EXIT_TIMEOUT, "timeline_timeout",
                               f"Timeline render exceeded {timeline['timeout']:g} seconds") from exc
            if completed.returncode != 0:
                tail = "\n".join((completed.stderr or "").strip().splitlines()[-8:])
                raise CliError(EXIT_VALIDATION, "timeline_ffmpeg_failed", f"ffmpeg timeline render failed: {tail[-800:]}")
            verification = _verify(temp, cut, timeline["timeout"])
            verification["encoder"] = encoder
            if on_verified:
                on_verified(verification["sha256"])
            try:
                os.rename(temp, output)  # never replaces an existing file
            except FileExistsError as exc:
                raise CliError(EXIT_VALIDATION, "output_exists", f"{output} appeared during the render") from exc
        finally:
            if temp.exists():
                temp.unlink()
    verification["elapsed_ms"] = round((time.monotonic() - started) * 1000)
    return verification


def _verify(path: Path, cut: dict, timeout: float) -> dict:
    info = analysis.describe(path)
    expected_frames = sum(round((e - s) * cut["fps"]) for p in cut["pieces"] for s, e in p["segments"])
    failures = []
    if (info["width"], info["height"]) != (cut["width"], cut["height"]):
        failures.append(f"size {info['width']}x{info['height']} is not {cut['width']}x{cut['height']}")
    decoded = media.full_decode(path, timeout=timeout)
    frames = decoded if decoded is not None else info["frames"]
    # fps conversion of each piece may round one frame either way.
    if abs(frames - expected_frames) > len(cut["pieces"]):
        failures.append(f"{frames} video frames, expected {expected_frames}")
    if not info["has_audio"]:
        failures.append("no audio stream")
    if failures:
        raise CliError(EXIT_VALIDATION, "timeline_validation_failed", "; ".join(failures))
    return {"ok": True, "sha256": media.sha256_file(path), "size": info["size"], "duration": info["duration"],
            "video_frames": frames, "expected_frames": expected_frames, "fps": info["fps"],
            "width": info["width"], "height": info["height"], "video_codec": info["video_codec"],
            "segment_count": cut["segment_count"]}


# --- FCP7 XML -------------------------------------------------------------------

def _timebase(fps: float) -> tuple[int, bool]:
    for base in (24, 30, 60, 120):
        if abs(fps - base * 1000 / 1001) < 0.01:
            return base, True
    return round(fps), False


def _rate(parent: ET.Element, fps: float) -> None:
    base, ntsc = _timebase(fps)
    rate = ET.SubElement(parent, "rate")
    ET.SubElement(rate, "timebase").text = str(base)
    ET.SubElement(rate, "ntsc").text = "TRUE" if ntsc else "FALSE"


def _text(parent: ET.Element, tag: str, value) -> ET.Element:
    element = ET.SubElement(parent, tag)
    element.text = str(value)
    return element


def path_url(path: str) -> str:
    return "file://localhost/" + quote(Path(path).as_posix().lstrip("/"), safe="/:")


def build_xml(timeline: dict, cut: dict) -> bytes:
    """FCP7 XML (xmeml v4): one video and one stereo audio track, a clipitem per kept segment."""
    fps = cut["fps"]
    to_frames = lambda seconds: round(seconds * fps)
    root = ET.Element("xmeml", version="4")
    sequence = ET.SubElement(root, "sequence", id="sequence-1")
    _text(sequence, "name", timeline["name"])
    total = sum(to_frames(e) - to_frames(s) for p in cut["pieces"] for s, e in p["segments"])
    _text(sequence, "duration", total)
    _rate(sequence, fps)
    media_el = ET.SubElement(sequence, "media")
    video = ET.SubElement(media_el, "video")
    vformat = ET.SubElement(ET.SubElement(video, "format"), "samplecharacteristics")
    _rate(vformat, fps)
    _text(vformat, "width", cut["width"])
    _text(vformat, "height", cut["height"])
    _text(vformat, "pixelaspectratio", "square")
    vtrack = ET.SubElement(video, "track")
    audio = ET.SubElement(media_el, "audio")
    _text(audio, "numOutputChannels", 2)
    aformat = ET.SubElement(ET.SubElement(audio, "format"), "samplecharacteristics")
    _text(aformat, "depth", 16)
    _text(aformat, "samplerate", 48000)
    atrack = ET.SubElement(audio, "track")
    file_ids, declared, position, counter = {}, set(), 0, 0
    # A link's clipindex is the clip's 1-based position in its own track; the
    # audio track skips pieces without audio, so it counts separately.
    track_index = {"video": 0, "audio": 0}
    for piece in cut["pieces"]:
        info = cut["files"][piece["file"]]
        file_id = file_ids.setdefault(piece["file"], f"file-{len(file_ids) + 1}")
        name = Path(piece["file"]).name
        for s, e in piece["segments"]:
            counter += 1
            length = to_frames(e) - to_frames(s)
            ids = {"video": f"clipitem-v{counter}", "audio": f"clipitem-a{counter}"}
            track_index["video"] += 1
            if info["has_audio"]:
                track_index["audio"] += 1
            for kind, track in (("video", vtrack), ("audio", atrack)):
                if kind == "audio" and not info["has_audio"]:
                    continue
                item = ET.SubElement(track, "clipitem", id=ids[kind])
                _text(item, "name", name)
                _text(item, "enabled", "TRUE")
                _text(item, "duration", to_frames(info["duration"]))
                _rate(item, fps)
                _text(item, "start", position)
                _text(item, "end", position + length)
                _text(item, "in", to_frames(s))
                _text(item, "out", to_frames(s) + length)
                if file_id in declared:
                    ET.SubElement(item, "file", id=file_id)
                else:
                    declared.add(file_id)
                    file_el = ET.SubElement(item, "file", id=file_id)
                    _text(file_el, "name", name)
                    _text(file_el, "pathurl", path_url(piece["file"]))
                    _rate(file_el, info["fps"] or fps)
                    _text(file_el, "duration", round(info["duration"] * (info["fps"] or fps)))
                    file_media = ET.SubElement(file_el, "media")
                    fv = ET.SubElement(ET.SubElement(file_media, "video"), "samplecharacteristics")
                    _rate(fv, info["fps"] or fps)
                    _text(fv, "width", info["width"])
                    _text(fv, "height", info["height"])
                    if info["has_audio"]:
                        fa = ET.SubElement(file_media, "audio")
                        fac = ET.SubElement(fa, "samplecharacteristics")
                        _text(fac, "depth", 16)
                        _text(fac, "samplerate", info["audio_sample_rate"] or 48000)
                        _text(fa, "channelcount", info["audio_channels"] or 2)
                if kind == "audio":
                    source = ET.SubElement(item, "sourcetrack")
                    _text(source, "mediatype", "audio")
                    _text(source, "trackindex", 1)
                if info["has_audio"]:
                    for link_kind, link_id in ids.items():
                        link = ET.SubElement(item, "link")
                        _text(link, "linkclipref", link_id)
                        _text(link, "mediatype", link_kind)
                        _text(link, "trackindex", 1)
                        _text(link, "clipindex", track_index[link_kind])
            position += length
    ET.indent(root)
    return b'<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE xmeml>\n' + ET.tostring(root, encoding="utf-8")


def write_xml(timeline: dict, cut: dict, output: Path) -> dict:
    if output.exists():
        raise CliError(EXIT_VALIDATION, "output_exists", f"{output} already exists; it is never overwritten")
    data = build_xml(timeline, cut)
    ET.fromstring(data.split(b"\n", 2)[2])  # must parse back
    output.parent.mkdir(parents=True, exist_ok=True)
    temp = output.with_name(f"{output.stem}.partial-{os.getpid()}.xml")
    temp.write_bytes(data)
    try:
        os.rename(temp, output)
    except FileExistsError as exc:
        temp.unlink()
        raise CliError(EXIT_VALIDATION, "output_exists", f"{output} appeared while writing") from exc
    return {"sha256": media.sha256_file(output), "size": output.stat().st_size,
            "clipitems": cut["segment_count"]}
