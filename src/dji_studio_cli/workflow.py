"""Declarative workflow spec with a read-only ``plan`` and an approval-gated ``apply``.

A spec (UTF-8 JSON) is the single source of truth for what to render and with
which parameters. An AI changes parameters by editing the spec, never by
running exports directly:

1. ``plan SPEC`` is read-only. It resolves every clip, compares it with what
   the last ``apply`` produced, and prints the actions (create / rerender /
   skip / blocked), each parameter change, and a ``plan_hash``.
2. The user reviews that plan and approves the hash.
3. ``apply SPEC --approve HASH`` recomputes the plan and refuses unless it
   still has exactly that hash, so a spec, source or output that changed after
   approval cannot slip through.

Outputs are never overwritten: a clip whose parameters changed is rendered to
the next ``name.vN.mp4``. Per-clip results live in
``<spec dir>/.dji-studio-cli/<spec stem>.state.json``.

Each clip runs up to three stages, in this order:

* ``dji``: native DJI Studio export (GUI automation; use ``--headless``).
  ``"dji": false`` skips it for an MP4/MOV source that needs no Studio work.
* ``effects``: ffmpeg filters on the picture, audio copied (see :mod:`effects`).
* ``audio``: ffmpeg filters on the audio, video stream copied untouched
  (see :mod:`audio`). It never touches the desktop.

Every stage but the last writes a cached intermediate under
``<output_dir>/.stages/<clip id>/`` named by its parameters, so changing only
audio parameters re-runs only the audio stage.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

from . import audio, effects as effects_stage, level, timeline as timeline_stage
from .capabilities import BACKENDS, STAGE_BACKENDS
from . import DEFAULT_PRESET, PANORAMA_PRESETS, PRESETS
from .errors import CliError, EXIT_INPUT, EXIT_OK, EXIT_TIMEOUT, EXIT_UNSUPPORTED
from .host import desktop, same_name_key
from .ffstage import check_keys as _check_keys, spec_error as _spec_error
from .models import JobResult, last_json_object

SPEC_VERSION = 1
RAW_SUFFIXES = {".osv", ".mp4", ".mov", ".m4v"}
TOP_KEYS = {"spec_version", "name", "output_dir", "defaults", "clips", "timeline", "backend"}
CLIP_KEYS = {"id", "source", "output", "dji", "effects", "audio", "note"}
DEFAULT_KEYS = {"dji", "effects", "audio"}
STAGES_DIR = ".stages"
DJI_KEYS = {"preset", "range", "timeout"}
_ID = re.compile(r"[\w.-]{1,64}")
_MIN_APPROVAL = 12


def _canonical(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _digest(value) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def _seconds_text(ticks: int) -> str:
    """Seconds as text that ``parse_range`` reads back as the same project frame.

    ``:g`` keeps six digits, too few for most frames past 10 s. It stays where
    it is exact enough, so the parameter hashes of finished clips do not change.
    """
    seconds = ticks / 30000
    short = f"{seconds:g}"
    return short if abs(float(short) - seconds) <= 1e-6 else f"{seconds:.9f}".rstrip("0")


def _dji_params(where: str, defaults: dict | None, override) -> dict | None:
    if override is False or (override is None and defaults is None):
        return None  # stage skipped
    override = override or {}
    defaults = defaults or {}
    _check_keys(f"{where}.dji", override, DJI_KEYS)
    merged = {**defaults, **override}
    preset = merged.get("preset", DEFAULT_PRESET)
    if preset not in PRESETS:
        raise _spec_error(f"{where}.dji.preset {preset!r} is not one of {', '.join(PRESETS)}")
    value = merged.get("range")
    if value is not None:
        from .cli import parse_range  # cli imports this module
        if isinstance(value, list) and len(value) == 2 and all(isinstance(v, (int, float)) for v in value):
            value = f"{value[0]!r}:{value[1]!r}"
        if not isinstance(value, str):
            raise _spec_error(f"{where}.dji.range must be \"START:END\" or [start, end] in seconds")
        try:
            start, end = parse_range(value)
        except CliError as exc:
            raise _spec_error(f"{where}.dji.range: {exc.message}") from exc
        value = f"{_seconds_text(start)}:{_seconds_text(end)}"
    timeout = merged.get("timeout", 1800.0 if preset in PANORAMA_PRESETS else 900.0)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
        raise _spec_error(f"{where}.dji.timeout must be a positive number of seconds")
    return {"preset": preset, "range": value, "timeout": float(timeout)}


def load_spec(spec_path: Path) -> dict:
    """Read and validate a spec; return it with paths resolved and defaults applied."""
    try:
        raw = json.loads(spec_path.read_text(encoding="utf-8-sig"))
    except OSError as exc:
        raise CliError(EXIT_INPUT, "spec_unreadable", f"Cannot read spec {spec_path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise _spec_error(f"{spec_path} is not valid JSON: {exc}") from exc
    _check_keys("spec", raw, TOP_KEYS)
    if raw.get("spec_version") != SPEC_VERSION:
        raise _spec_error(f"spec_version must be {SPEC_VERSION}")
    backend = raw.get("backend", "auto")
    if backend not in BACKENDS:
        raise _spec_error(f"backend must be one of {BACKENDS}")
    base = spec_path.parent
    output_dir = raw.get("output_dir")
    if not isinstance(output_dir, str) or not output_dir.strip():
        raise _spec_error("output_dir is required")
    output_dir = (base / Path(output_dir).expanduser()).resolve()
    defaults = raw.get("defaults", {})
    _check_keys("defaults", defaults, DEFAULT_KEYS)
    dji_defaults = defaults.get("dji", False if backend == "ffmpeg" else {})
    if dji_defaults is False:
        dji_defaults = None
    else:
        _check_keys("defaults.dji", dji_defaults, DJI_KEYS)
    audio_defaults = defaults.get("audio")
    if audio_defaults is not None:
        _check_keys("defaults.audio", audio_defaults, audio.AUDIO_KEYS)
    effects_defaults = defaults.get("effects")
    if effects_defaults is not None:
        _check_keys("defaults.effects", effects_defaults, effects_stage.EFFECT_KEYS)
    clips_in = raw.get("clips")
    if not isinstance(clips_in, list) or not clips_in:
        raise _spec_error("clips must be a non-empty array")
    clips, seen = [], set()
    for index, clip in enumerate(clips_in, 1):
        where = f"clips[{index}]"
        _check_keys(where, clip, CLIP_KEYS)
        clip_id = clip.get("id")
        if not isinstance(clip_id, str) or not _ID.fullmatch(clip_id):
            raise _spec_error(f"{where}.id must be 1-64 letters, digits, '_', '.' or '-'")
        if clip_id in seen:
            raise _spec_error(f"{where}.id {clip_id!r} is used twice")
        seen.add(clip_id)
        source = clip.get("source")
        if not isinstance(source, (str, int)) or isinstance(source, bool) or str(source).strip() == "":
            raise _spec_error(f"{where}.source must be a file path or a registered draft id/name")
        source = str(source)
        candidate = base / Path(source).expanduser()
        if Path(source).suffix.lower() in RAW_SUFFIXES:
            kind, source = "file", str(candidate.resolve())
        else:
            kind = "draft"
        output = clip.get("output", f"{clip_id}.mp4")
        if not isinstance(output, str) or not output.lower().endswith(".mp4"):
            raise _spec_error(f"{where}.output must be a .mp4 path")
        dji = clip.get("dji")
        if dji is not None and dji is not False and not isinstance(dji, dict):
            raise _spec_error(f"{where}.dji must be an object or false")
        audio_value = clip.get("audio")
        if audio_value is not None and audio_value is not False and not isinstance(audio_value, dict):
            raise _spec_error(f"{where}.audio must be an object or false")
        if audio_value is False or (audio_value is None and audio_defaults is None):
            audio_params = None
        else:
            audio_params = audio.normalize(where, audio_defaults or {}, audio_value or {})
        effects_value = clip.get("effects")
        if effects_value is not None and effects_value is not False and not isinstance(effects_value, dict):
            raise _spec_error(f"{where}.effects must be an object or false")
        if effects_value is False or (effects_value is None and effects_defaults is None):
            effects_params = None
        else:
            effects_params = effects_stage.normalize(where, effects_defaults or {}, effects_value or {}, base)
        dji_params = _dji_params(where, dji_defaults, dji)
        if dji_params is None and audio_params is None and effects_params is None:
            raise _spec_error(f"{where} has no stage: set dji, effects, audio or a combination")
        clips.append({
            "id": clip_id, "source_kind": kind, "source": source,
            "output": str((output_dir / Path(output).expanduser()).resolve()),
            "dji": dji_params, "effects": effects_params, "audio": audio_params,
        })
    timeline = timeline_stage.normalize(raw.get("timeline"), [clip["id"] for clip in clips], output_dir)
    if timeline:
        clip_outputs = {clip["output"] for clip in clips}
        for path in (timeline["output"], timeline["xml"]):
            if path in clip_outputs:
                raise _spec_error(f"timeline writes {path}, which is also a clip output")
    return {"backend": backend, "spec": str(spec_path.resolve()), "spec_hash": _digest(raw), "name": raw.get("name"), "output_dir": str(output_dir), "clips": clips,
            "timeline": timeline}


def state_path(spec_path: Path) -> Path:
    return spec_path.resolve().parent / ".dji-studio-cli" / f"{spec_path.stem}.state.json"


def read_state(spec_path: Path) -> dict:
    path = state_path(spec_path)
    if not path.exists():
        return {"clips": {}}
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(state, dict) or not isinstance(state.get("clips"), dict):
            raise ValueError("missing clips object")
    except (OSError, ValueError) as exc:
        raise CliError(EXIT_INPUT, "state_corrupt", f"Workflow state {path} is unreadable ({exc}); it was left untouched") from exc
    _follow_moved_paths(state)
    return state


def _real(path: str | None) -> str | None:
    return str(Path(path).resolve()) if path else path


def _follow_moved_paths(state: dict) -> None:
    """Rewrite records made under a path that now leads elsewhere, as if made at the real one.

    Hashes cover absolute paths. When a project directory is renamed and a
    junction keeps the old name, the recorded files are still the very same
    ones, but every hash would differ and everything would render again. Only
    what the file system itself resolves to the new place is rewritten, and a
    source only while it still has its recorded size and time.
    """
    hashes = {}
    for entry in state["clips"].values():
        params = entry.get("params")
        if not params or not entry.get("output") or _digest(params) != entry.get("params_hash"):
            continue
        moved = json.loads(json.dumps(params))
        moved["output"] = _real(params["output"])
        if Path(params["source"]).suffix.lower() in RAW_SUFFIXES:
            moved["source"] = _real(params["source"])
            if moved["source"] != params["source"]:
                try:
                    if _file_fingerprint(Path(params["source"])) != params["source_fingerprint"]:
                        continue
                    moved["source_fingerprint"] = _file_fingerprint(Path(moved["source"]))
                except OSError:
                    continue
        lut = (moved.get("effects") or {}).get("lut")
        if lut:
            lut["path"] = _real(lut["path"])
        entry["output"] = _real(entry["output"])
        before, after = _stage_hashes(params), _stage_hashes(moved)
        for name, record in (entry.get("stages") or {}).items():
            record["output"] = _real(record["output"])
            if record["params_hash"] == before.get(name):
                record["params_hash"] = after[name]
        hashes[entry["params_hash"]] = entry["params_hash"] = _digest(moved)
        entry["params"] = moved
    timeline = state.get("timeline") or {}
    params = timeline.get("params")
    if params and _digest(params) == timeline.get("params_hash"):
        spec = {**params["timeline"], **{key: _real(params["timeline"].get(key)) for key in ("output", "xml")}}
        moved = {"timeline": spec, "inputs": {cid: hashes.get(value, value) for cid, value in params["inputs"].items()}}
        timeline.update(params=moved, params_hash=_digest(moved))
        for record in (timeline.get("outputs") or {}).values():
            record.update(output=_real(record["output"]), params_hash=timeline["params_hash"])


def write_state(spec_path: Path, state: dict) -> None:
    path = state_path(spec_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    with open(temp, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(state, ensure_ascii=False, indent=1))
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temp, path)


def _file_duration(path: Path) -> float | None:
    from . import media
    try:
        return float(media.probe(path)["format"]["duration"])
    except (CliError, KeyError, TypeError, ValueError):
        return None


def _file_fingerprint(path: Path) -> str:
    stat = path.stat()
    return hashlib.sha256(f"{same_name_key(path)}|{stat.st_size}|{stat.st_mtime_ns}".encode("utf-8")).hexdigest()


def _resolve_source(clip: dict) -> dict:
    """Fingerprint a clip's source; ``blockers`` explains why it cannot run."""
    if clip["source_kind"] == "file":
        path = Path(clip["source"])
        try:
            fingerprint = _file_fingerprint(path)
        except (FileNotFoundError, NotADirectoryError):
            return {"blockers": [{"code": "source_missing", "message": f"Source file not found: {path}"}]}
        except OSError as exc:
            code = "source_permission_denied" if isinstance(exc, PermissionError) else "source_unreadable"
            return {"blockers": [{"code": code, "message": f"Cannot verify source {path}: {exc}"}]}
        blockers = []
        if clip["dji"] is None:
            if path.suffix.lower() == ".osv":
                blockers.append({"code": "osv_needs_dji", "message": "An OSV file needs the dji stage to become a video"})
            else:
                try:
                    info = None
                    if clip["audio"] is not None or (clip["effects"] or {}).get("reframe"):
                        from . import analysis
                        info = analysis.describe(path)
                    if clip["audio"] is not None and not info["has_audio"]:
                        blockers.append({"code": "source_has_no_audio", "message": f"{path} has no audio stream"})
                    if (clip["effects"] or {}).get("reframe") and not effects_stage.is_equirectangular(info):
                        blockers.append({"code": "reframe_needs_equirect",
                                         "message": f"reframe needs a 2:1 equirectangular panorama; {path.name} is "
                                                    f"{info['width']}x{info['height']}"})
                except CliError as exc:
                    blockers.append({"code": "source_unreadable", "message": exc.message})
        return {"fingerprint": fingerprint,
                "duration": _file_duration(path), "export_input": str(path), "blockers": blockers}
    if clip["dji"] is None:
        return {"blockers": [{"code": "draft_needs_dji", "message": "A draft source needs the dji stage"}]}
    from . import studio
    try:
        draft = studio.read_draft(clip["source"])
    except CliError as exc:
        return {"blockers": [{"code": "draft_unreadable", "message": exc.message}]}
    blockers = []
    if clip["dji"]["range"] is None and not draft.range_enabled:
        blockers.append({"code": "draft_range_missing",
                         "message": f"Draft #{draft.draft_id} has no marked region; set dji.range"})
    duration = draft.duration_seconds if draft.range_enabled else draft.timeline_seconds
    return {"fingerprint": draft.fingerprint, "duration": duration, "export_input": str(draft.draft_id),
            "draft_id": draft.draft_id, "blockers": blockers}


def _range_seconds(value: str | None) -> tuple[float, float] | None:
    if value is None:
        return None
    left, right = value.split(":", 1)
    return float(left), float(right)


def _flatten(params: dict, prefix: str = "") -> dict:
    flat = {}
    for key, value in params.items():
        if isinstance(value, dict):
            flat.update(_flatten(value, f"{prefix}{key}."))
        else:
            flat[f"{prefix}{key}"] = value
    return flat


def _changes(before: dict, after: dict) -> list[dict]:
    old, new = _flatten(before), _flatten(after)
    return [{"param": key, "from": old.get(key), "to": new.get(key)}
            for key in sorted(set(old) | set(new)) if old.get(key) != new.get(key)]


def _next_version(base: Path, version: int, taken: set[str]) -> tuple[Path, int]:
    while True:
        version += 1
        candidate = base.with_name(f"{base.stem}.v{version}{base.suffix}")
        if str(candidate) not in taken and not candidate.exists():
            return candidate, version


def _output_intact(entry: dict) -> bool:
    try:
        stat = Path(entry["output"]).stat()
    except (OSError, KeyError, TypeError):
        return False
    return stat.st_size == entry.get("output_size") and stat.st_mtime_ns == entry.get("output_mtime_ns")


def _xml_current(recorded: dict, clip_files: list[str]) -> bool:
    """False when the recorded timeline XML names a clip file that has since been replaced."""
    xml = recorded.get("xml")
    return xml is None or timeline_stage.xml_references_only(xml["output"], clip_files)


def _stage_path(clip: dict, stage: str, stage_hash: str) -> str:
    output_dir = Path(clip["output"]).parent
    return str(output_dir / STAGES_DIR / clip["id"] / f"{stage}-{stage_hash[:16]}.mp4")


STAGE_ORDER = ("dji", "effects", "audio")


def _stage_hashes(params: dict) -> dict[str, str]:
    """Hash of each stage a clip runs: its parameters and the hash of its input."""
    hashes, previous = {}, params["source_fingerprint"]
    for name in STAGE_ORDER:
        if params.get(name) is None:
            continue
        if name == "dji":
            previous = _digest({key: params[key] for key in ("source", "source_fingerprint", "dji")})
        else:
            previous = _digest({"input": previous, name: params[name]})
        hashes[name] = previous
    return hashes


def _plan_stages(clip: dict, params: dict, entry: dict, final_output: str) -> list[dict]:
    """Stage steps for a clip that will run; the last one writes the final output.

    An intermediate file is reused exactly when nothing upstream changed (see
    :func:`_stage_hashes`). Stages before a reusable intermediate are not needed
    at all ("unused").
    """
    stages, hashes = [], _stage_hashes(params)
    cached_all = entry.get("stages") or {}
    for index, (name, stage_hash) in enumerate(hashes.items()):
        if index == len(hashes) - 1:
            stages.append({"stage": name, "action": "render", "output": final_output, "params_hash": stage_hash})
            continue
        cached = cached_all.get(name) or {}
        reuse = cached.get("params_hash") == stage_hash and _output_intact(cached)
        stages.append({"stage": name, "action": "reuse" if reuse else "render",
                       "output": cached["output"] if reuse else _stage_path(clip, name, stage_hash),
                       "params_hash": stage_hash})
    last_reuse = max((i for i, s in enumerate(stages) if s["action"] == "reuse"), default=-1)
    for stage in stages[:max(last_reuse, 0)]:
        stage["action"] = "unused"
    return stages


def _versioned(path: str | None, version: int) -> str | None:
    if path is None or version == 1:
        return path
    base = Path(path)
    return str(base.with_name(f"{base.stem}.v{version}{base.suffix}"))


def _plan_timeline(spec: dict, items: list[dict], entry: dict) -> dict:
    """The timeline step: action, outputs and (when the clips are ready now) the cut list."""
    timeline = spec["timeline"]
    by_id = {item["id"]: item for item in items}
    used = list(dict.fromkeys(piece["clip"] for piece in timeline["items"]))
    params = {"timeline": timeline, "inputs": {cid: by_id[cid]["params_hash"] for cid in used}}
    params_hash = _digest(params)
    step = {"backend": "ffmpeg", "params_hash": params_hash, "params": params, "clips": used, "blockers": []}
    blocked = [cid for cid in used if by_id[cid]["action"] == "blocked"]
    if blocked:
        step["blockers"].append({"code": "timeline_clip_blocked", "message": f"Blocked clip(s): {', '.join(blocked)}"})
    if not audio.media.find_tool("ffmpeg"):
        step["blockers"].append({"code": "ffmpeg_missing", "message": "ffmpeg is required for the timeline"})
    pending = entry.get("pending") or {}
    recorded = entry.get("outputs") or {}
    intact = bool(recorded) and all(_output_intact(r) for r in recorded.values())
    linked = intact and _xml_current(recorded, [by_id[cid]["output"] for cid in used])
    if step["blockers"]:
        step.update(action="blocked", version=1)
    elif entry.get("params_hash") == params_hash and linked:
        step.update(action="skip", reason="unchanged", version=entry.get("version", 1))
    elif pending.get("params_hash") == params_hash:
        step.update(action=pending["action"], reason=pending.get("reason"), resume=True, version=pending["version"])
    elif entry.get("params_hash"):
        version = int(entry.get("version", 1))
        while True:
            version += 1
            paths = [_versioned(timeline[k], version) for k in ("output", "xml")]
            if not any(p and Path(p).exists() for p in paths):
                break
        reason = ("params_changed" if entry["params_hash"] != params_hash
                  else "clip_files_changed" if intact else "output_missing_or_changed")
        step.update(action="rerender", reason=reason, version=version,
                    changes=_changes(entry.get("params", {}), params))
    else:
        existing = [timeline[k] for k in ("output", "xml") if timeline[k] and Path(timeline[k]).exists()]
        if existing:
            step["blockers"].append({"code": "output_exists",
                                     "message": f"{', '.join(existing)} exist(s) and was not produced by this spec"})
            step.update(action="blocked", version=1)
        else:
            step.update(action="create", reason="new", version=1)
    step["output"] = _versioned(timeline["output"], step["version"])
    step["xml"] = _versioned(timeline["xml"], step["version"])
    if step["action"] in {"create", "rerender"}:
        if all(by_id[cid]["action"] == "skip" for cid in used):
            files = {cid: by_id[cid]["output"] for cid in used}
            try:
                step["cut"] = timeline_stage.public_cut(timeline_stage.resolve(timeline, files))
            except CliError as exc:
                step["blockers"].append({"code": exc.error_code, "message": exc.message})
                step["action"] = "blocked"
        else:
            step["cut"] = None
            step["note"] = "cut list is computed after the clips above are rendered"
    return step


def build_plan(spec_path: Path) -> dict:
    """Read-only: what ``apply`` would do now, and the hash that approves it."""
    spec = load_spec(spec_path)
    state = read_state(spec_path)
    recorded = state["clips"]
    items, taken = [], set()
    base_outputs = [clip["output"] for clip in spec["clips"]]
    for clip in spec["clips"]:
        policy = spec["backend"]
        blocked_by_policy = (
            policy == "ffmpeg" and (clip["dji"] is not None or clip["source_kind"] == "draft"
                                    or Path(clip["source"]).suffix.lower() == ".osv")
            or policy == "native" and clip["dji"] is None)
        if blocked_by_policy:
            resolved = {"blockers": [{"code": "backend_conflict", "message":
                f"Clip {clip['id']} conflicts with backend={policy}; no engine substitution is allowed"}]}
        else:
            resolved = _resolve_source(clip)
        blockers = list(resolved["blockers"])
        if (clip["audio"] is not None or clip["effects"] is not None) and not audio.media.find_tool("ffmpeg"):
            blockers.append({"code": "ffmpeg_missing", "message": "ffmpeg is required for the effects and audio stages"})
        if (clip["effects"] or {}).get("reframe") and clip["dji"] and clip["dji"]["preset"] not in PANORAMA_PRESETS:
            blockers.append({"code": "reframe_needs_panorama",
                             "message": "effects.reframe needs a panorama dji preset (panorama or panorama-8k)"})
        if ((clip["effects"] or {}).get("reframe") or {}).get("level") and not level.numpy_available():
            blockers.append({"code": "numpy_missing", "message": level.NUMPY_HINT})
        params = {"source": clip["source"], "source_fingerprint": resolved.get("fingerprint"),
                  "output": clip["output"], "dji": clip["dji"]}
        for optional in ("effects", "audio"):
            if clip[optional] is not None:
                params[optional] = clip[optional]  # absent otherwise: earlier state stays valid
        params_hash = _digest(params)
        span = _range_seconds(clip["dji"]["range"]) if clip["dji"] else None
        duration = resolved.get("duration")
        output_seconds = (span[1] - span[0]) if span else duration
        if (clip["source_kind"] == "file" and clip["dji"] and clip["dji"]["preset"] in PANORAMA_PRESETS and span
                and duration is not None and (span[0] != 0 or abs(span[1] - duration) > 1 / 30)):
            blockers.append({"code": "panorama_partial_range_needs_draft",
                             "message": "A raw panorama file can only be exported whole; create a draft, "
                                        "mark the region in Studio and use the draft as source"})
        if base_outputs.count(clip["output"]) > 1:
            blockers.append({"code": "output_conflict", "message": f"Several clips write {clip['output']}"})
        entry = recorded.get(clip["id"]) or {}
        pending = entry.get("pending") or {}
        stages_declared = [name for name in STAGE_ORDER if clip[name] is not None]
        item = {"backend": "native" if clip["dji"] is not None else "ffmpeg",
                "declared_stages": [{"stage": name, "backend": STAGE_BACKENDS[name]} for name in stages_declared],
                "id": clip["id"], "source": clip["source"], "source_kind": clip["source_kind"],
                "dji": clip["dji"], "effects": clip["effects"], "audio": clip["audio"], "output_seconds": output_seconds, "params_hash": params_hash, "params": params,
                "export_input": resolved.get("export_input")}
        if blockers:
            item.update(action="blocked", output=clip["output"], blockers=blockers)
        elif entry.get("params_hash") == params_hash and _output_intact(entry):
            item.update(action="skip", output=entry["output"], reason="unchanged")
        elif pending.get("params_hash") == params_hash:
            # An earlier apply of these exact parameters was interrupted:
            # finish that same native job instead of starting another.
            item.update(action=pending["action"], output=pending["output"], reason=pending.get("reason"),
                        resume=True, version=pending.get("version", 1))
            if entry.get("params"):
                item["changes"] = _changes(entry["params"], params)
        elif entry.get("params_hash"):
            output, version = _next_version(Path(clip["output"]), int(entry.get("version", 1)), taken)
            reason = "params_changed" if entry["params_hash"] != params_hash else "output_missing_or_changed"
            item.update(action="rerender", output=str(output), reason=reason, version=version,
                        changes=_changes(entry.get("params", {}), params))
        elif Path(clip["output"]).exists():
            item.update(action="blocked", output=clip["output"], blockers=[{
                "code": "output_exists", "message": f"{clip['output']} exists and was not produced by this spec"}])
        else:
            item.update(action="create", output=clip["output"], reason="new", version=1)
        if item["action"] in {"create", "rerender"}:
            item["stages"] = _plan_stages(clip, params, entry, item["output"])
            for stage in item["stages"]:
                stage["backend"] = STAGE_BACKENDS[stage["stage"]]
        taken.add(item["output"])
        items.append(item)
    # Preflight only when the plan would actually run a native stage. Cached native artifacts do not need Studio.
    if any(s["stage"] == "dji" and s["action"] == "render"
                                         for i in items for s in i.get("stages", [])):
        from . import studio
        installed = studio.find_install()
        blockers = studio.native_blockers(installed)
        if blockers:
            for item in items:
                if any(s["stage"] == "dji" and s["action"] == "render" for s in item.get("stages", [])):
                    item.update(action="blocked", blockers=blockers)
    counts = {name: sum(1 for item in items if item["action"] == name)
              for name in ("create", "rerender", "skip", "blocked")}
    hashed = {"spec_version": SPEC_VERSION, "spec": spec["spec"], "items": [
        {**{key: item.get(key) for key in ("id", "action", "output", "params_hash")},
         **({"stages": [[s["stage"], s["action"], s["output"]] for s in item["stages"]]} if item.get("stages") else {})}
        for item in items]}
    timeline = _plan_timeline(spec, items, state.get("timeline") or {}) if spec["timeline"] else None
    if timeline:
        hashed["timeline"] = {key: timeline.get(key) for key in ("action", "output", "xml", "params_hash")}
    if spec["backend"] != "auto":
        hashed["backend"] = spec["backend"]
    plan_hash = _digest(hashed)
    render = [item for item in items if item["action"] in {"create", "rerender"}]
    seconds = [item["output_seconds"] for item in render]
    timeline_runs = bool(timeline and timeline["action"] in {"create", "rerender"})
    status = ("blocked" if counts["blocked"] or (timeline and timeline["action"] == "blocked")
              else ("ready" if render or timeline_runs else "noop"))
    required = {s["backend"] for i in items if i["action"] in {"create", "rerender"}
                for s in i.get("stages", []) if s["action"] == "render"}
    if timeline_runs:
        required.add("ffmpeg")
    return {
        "backend": spec["backend"], "execution_backends": sorted(required),
        "requires_studio": "native" in required if status != "blocked" else None,
        "truly_headless": "native" not in required if status != "blocked" else None,
        "type": "plan", "status": status, "spec": spec["spec"], "name": spec["name"],
        "spec_hash": spec["spec_hash"],
        "output_dir": spec["output_dir"], "plan_hash": plan_hash, "counts": counts,
        "render_output_seconds": None if any(s is None for s in seconds) else round(sum(seconds), 3),
        "items": items,
        **({"timeline": timeline} if timeline else {}),
        "orphaned": sorted(set(recorded) - {clip["id"] for clip in spec["clips"]}),
        "state_file": str(state_path(spec_path)),
    }


def _public_plan(plan: dict) -> dict:
    items = []
    for item in plan["items"]:
        public = {key: value for key, value in item.items() if key not in {"params_hash", "export_input", "params"}}
        if "stages" in public:
            public["stages"] = [{k: v for k, v in s.items() if k != "params_hash"} for s in public["stages"]]
        items.append(public)
    if plan.get("timeline"):
        timeline = {key: value for key, value in plan["timeline"].items() if key not in {"params_hash", "params"}}
        if not timeline["blockers"]:
            timeline.pop("blockers")
        return {**plan, "items": items, "timeline": timeline}
    return {**plan, "items": items}


def cmd_plan(args) -> int:
    from .cli import _print_json
    try:
        plan = build_plan(Path(args.spec).expanduser())
    except CliError as exc:
        payload = {"type": "plan", "status": "failed", "spec": args.spec, "error": exc.as_error()}
        if args.json:
            _print_json(payload)
        else:
            print(f"error [{exc.error_code}]: {exc.message}", file=sys.stderr)
        return exc.exit_code
    public = _public_plan(plan)
    public["apply_command"] = f'dji-studio apply "{plan["spec"]}" --approve {plan["plan_hash"]} --headless --json'
    if args.json:
        _print_json(public)
    else:
        print(format_plan_human(public))
    return EXIT_INPUT if plan["status"] == "blocked" else EXIT_OK


def format_plan_human(plan: dict) -> str:
    lines = [f"plan {plan['plan_hash'][:16]} ({plan['status']}): " + ", ".join(f"{v} {k}" for k, v in plan["counts"].items())]
    for item in plan["items"]:
        lines.append(f"  {item['action']:<8} {item['id']} -> {item['output']}")
        if item.get("stages"):
            lines.append("           stages: " + ", ".join(f"{s['stage']} {s['action']}" for s in item["stages"]))
        for change in item.get("changes", []):
            lines.append(f"           {change['param']}: {change['from']!r} -> {change['to']!r}")
        for blocker in item.get("blockers", []):
            lines.append(f"           [{blocker['code']}] {blocker['message']}")
    timeline = plan.get("timeline")
    if timeline:
        targets = " + ".join(p for p in (timeline.get("output"), timeline.get("xml")) if p)
        lines.append(f"  {timeline['action']:<8} timeline -> {targets}")
        for change in timeline.get("changes", []):
            lines.append(f"           {change['param']}: {change['from']!r} -> {change['to']!r}")
        for blocker in timeline.get("blockers", []):
            lines.append(f"           [{blocker['code']}] {blocker['message']}")
        cut = timeline.get("cut")
        if cut:
            lines.append(f"           {cut['segment_count']} segment(s), {cut['output_seconds']:.2f}s, "
                         f"{cut['width']}x{cut['height']} {cut['fps']:g} fps")
            for piece in cut["pieces"]:
                lines.append(f"             {piece['clip']} {piece['in']:.2f}-{piece['out']:.2f}: "
                             f"{len(piece['segments'])} segment(s), {piece['removed_seconds']:.2f}s removed")
        elif timeline.get("note"):
            lines.append(f"           {timeline['note']}")
    if plan["orphaned"]:
        lines.append("  no longer in spec (outputs kept): " + ", ".join(plan["orphaned"]))
    return "\n".join(lines)


def _run_export(item: dict) -> tuple[dict, int]:
    command = [sys.executable, "-m", "dji_studio_cli", "export", "--output", item["output"],
               "--preset", item["dji"]["preset"], "--timeout", repr(item["dji"]["timeout"]), "--json"]
    if item["dji"]["range"]:
        command += ["--range", item["dji"]["range"]]
    if item.get("resume"):
        command.append("--resume")
    command += ["--", item["export_input"]]
    completed = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", errors="replace",
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    from .cli import relay_screenshots
    relay_screenshots(completed.stderr)
    payload = last_json_object(completed.stdout)
    if payload is not None:
        return payload, completed.returncode
    error = CliError(4, "apply_child_failed", (completed.stderr or "export child failed").strip()[-500:])
    return {"job_id": None, "status": "failed", "input": item["export_input"], "output": item["output"],
            "error": error.as_error()}, completed.returncode or 4


def _file_record(path: str, sha256: str | None, params_hash: str) -> dict:
    stat = Path(path).stat()
    return {"params_hash": params_hash, "output": path, "output_size": stat.st_size,
            "output_mtime_ns": stat.st_mtime_ns, "sha256": sha256}


def _run_ffmpeg_stage(item: dict, stage: dict, source: str, pending: dict, save_pending) -> tuple[dict, int]:
    """An ffmpeg stage (effects or audio) for one clip; returns an export-style result payload."""
    started = time.monotonic()
    name = stage["stage"]
    renderer = {"audio": audio.render, "effects": effects_stage.render}[name]
    key = f"{name}_sha256"
    output = Path(stage["output"])
    base = {"job_id": None, "input": source, "output": str(output), "backend": f"ffmpeg-{name}", "studio_version": None}
    try:
        if output.exists():
            # Only a file this apply published before it was interrupted is accepted.
            if pending.get(key) and audio.media.sha256_file(output) == pending[key]:
                return {**base, "status": "success", "elapsed_ms": 0,
                        "verification": {"ok": True, "sha256": pending[key], "reconciled": True}}, EXIT_OK
            raise CliError(EXIT_INPUT, "output_exists", f"{output} exists and was not produced by this apply")

        def verified(digest: str) -> None:
            pending[key] = digest
            save_pending()

        verification = renderer(Path(source), output, item[name], on_verified=verified)
        return {**base, "status": "success", "elapsed_ms": verification["elapsed_ms"],
                "verification": verification}, EXIT_OK
    except CliError as exc:
        return {**base, "status": "timeout" if exc.exit_code == EXIT_TIMEOUT else "failed",
                "elapsed_ms": round((time.monotonic() - started) * 1000), "error": exc.as_error()}, exc.exit_code


def _item_hash(plan: dict, clip_id: str) -> str | None:
    return next((item["params_hash"] for item in plan["items"] if item["id"] == clip_id), None)


def _run_timeline(spec_path: Path, state: dict, plan: dict, step: dict) -> tuple[dict, int]:
    """Cut, render and/or write XML for the timeline; records it in ``state``."""
    started = time.monotonic()
    spec = load_spec(spec_path)
    timeline = spec["timeline"]
    entry = state.get("timeline") or {}
    pending = {"params_hash": step["params_hash"], "action": step["action"], "reason": step.get("reason"),
               "version": step["version"], "plan_hash": plan["plan_hash"]}
    if step.get("resume"):
        pending.update({k: v for k, v in (entry.get("pending") or {}).items() if k.endswith("_sha256")})
    entry["pending"] = pending
    state["timeline"] = entry
    write_state(spec_path, state)
    base = {"type": "timeline", "clip_id": "timeline", "action": step["action"], "input": "timeline",
            "output": step["output"], "xml": step["xml"], "backend": "ffmpeg-timeline"}
    try:
        files = {cid: state["clips"][cid]["output"] for cid in step["clips"]}
        cut = timeline_stage.resolve(timeline, files)
        verification, outputs = {}, {}
        if step["output"]:
            output = Path(step["output"])
            if output.exists() and pending.get("render_sha256") and audio.media.sha256_file(output) == pending["render_sha256"]:
                verification = {"ok": True, "sha256": pending["render_sha256"], "reconciled": True}
            else:
                def verified(digest: str) -> None:
                    pending["render_sha256"] = digest
                    write_state(spec_path, state)
                verification = timeline_stage.render(timeline, cut, output, on_verified=verified)
            outputs["output"] = _file_record(str(output), verification["sha256"], step["params_hash"])
        if step["xml"]:
            xml_path = Path(step["xml"])
            if xml_path.exists() and audio.media.sha256_file(xml_path) == hashlib.sha256(
                    timeline_stage.build_xml(timeline, cut)).hexdigest():
                written = {"sha256": audio.media.sha256_file(xml_path), "reconciled": True}
            else:
                written = timeline_stage.write_xml(timeline, cut, xml_path)
            verification["xml"] = written
            outputs["xml"] = _file_record(str(xml_path), written["sha256"], step["params_hash"])
    except CliError as exc:
        return {**base, "status": "timeout" if exc.exit_code == EXIT_TIMEOUT else "failed",
                "elapsed_ms": round((time.monotonic() - started) * 1000), "error": exc.as_error()}, exc.exit_code
    history = entry.get("history", []) + ([{"outputs": {k: v["output"] for k, v in entry["outputs"].items()},
                                            "params": entry.get("params")}] if entry.get("outputs") else [])
    timing = {"requested_seconds": cut["requested_seconds"], "xml_sequence_frames": cut["xml_sequence_frames"],
              "cut_seconds": cut["output_seconds"], "rendered": {
                  k: verification[k] for k in ("duration", "video_frames", "fps_fraction", "frame_count_source",
                                               "frame_duration_seconds", "duration_delta_seconds", "output_loudness_scope",
                                               "output_loudness", "warnings") if k in verification
              } or None}
    state["timeline"] = {"timing": timing, "params_hash": step["params_hash"], "params": step["params"], "outputs": outputs,
                         "version": step["version"], "plan_hash": plan["plan_hash"], "cut": timeline_stage.public_cut(cut),
                         "applied_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "history": history}
    write_state(spec_path, state)
    return {**base, "status": "success", "elapsed_ms": round((time.monotonic() - started) * 1000),
            "verification": verification, "cut": timeline_stage.public_cut(cut)}, EXIT_OK


def current_outputs(plan: dict, state: dict) -> dict:
    """The files the spec currently describes: recorded with the plan's parameter hash and unchanged since.

    "Unchanged" is the test ``plan`` uses to skip a clip, so a file this calls ready is never one
    that ``plan`` would render again.

    ``outputs`` is the flat media list other CLIs read (Adobe CLI's ``--files`` takes it);
    the timeline XML is listed apart because it is a sequence, not media.
    """
    clips, missing, unverified, provenance = {}, [], {}, {}
    unavailable = {"source_permission_denied", "source_unreadable", "source_missing", "draft_unreadable"}

    blocked_sources = set()

    def verified_record(label, record, reasons):
        # An artifact must exist and match the last state to be reported as
        # present-but-unverified, never handed to an importer as current.
        if record.get("output"):
            try:
                stat = Path(record["output"]).stat()
            except (FileNotFoundError, NotADirectoryError):
                return False
            except OSError as exc:
                reasons = [*reasons, {"code": "output_unreadable", "message": str(exc)}]
            else:
                if (stat.st_size, stat.st_mtime_ns) != (record.get("output_size"), record.get("output_mtime_ns")):
                    return False
                if not reasons:
                    return True
            unverified[label] = {"recorded_output": record["output"], "reasons": reasons}
        return False
    for item in plan["items"]:
        record = state["clips"].get(item["id"]) or {}
        reasons = [error for error in item.get("blockers", []) if error["code"] in unavailable or error["code"] == "backend_conflict"]
        if reasons:
            blocked_sources.add(item["id"])
        if verified_record(item["id"], record, reasons) and record.get("params_hash") == item["params_hash"]:
            clips[item["id"]] = record["output"]
            provenance[item["id"]] = {"declared_stages": item["declared_stages"],
                                      "recorded_stage_evidence": record.get("stage_evidence")}
        elif item["id"] not in unverified:
            missing.append(item["id"])
    timeline = timing = None
    step = plan.get("timeline")
    if step:
        recorded = state.get("timeline") or {}
        all_files = recorded.get("outputs") or {}
        files = all_files if recorded.get("params_hash") == step["params_hash"] else {}
        deps = [cid for cid in step["clips"] if cid in blocked_sources or cid in unverified]
        reasons = [{"code": "timeline_input_unverified", "clips": deps}] if deps else []
        timeline = {}
        for key in ("output", "xml"):
            if step.get(key):
                label = f"timeline.{key}"
                intact = verified_record(label, all_files.get(key) or {}, reasons)
                if intact and key in files and (key != "xml" or _xml_current(files, list(clips.values()))):
                    timeline[key] = files[key]["output"]
                elif label not in unverified:
                    missing.append(label)
    # The approved cut as a plain list of (file, in, out) in source seconds, the format of
    # Adobe CLI's 'pr assemble --cuts'. Only when the timeline is current: its cut was
    # computed from exactly these clip files.
    cuts = []
    if step and timeline is not None and not any(m.startswith("timeline.") for m in [*missing, *unverified]):
        timing = (state.get("timeline") or {}).get("timing")
        for piece in ((state.get("timeline") or {}).get("cut") or {}).get("pieces", []):
            path = clips.get(piece["clip"])
            if path is None:
                cuts = []
                break
            cuts.extend({"file": path, "in": s, "out": e} for s, e in piece["segments"])
    media = list(clips.values()) + ([timeline["output"]] if timeline and timeline.get("output") else [])
    return {"outputs": media, "clips": clips, "clip_provenance": provenance,
            "timeline": timeline, "timeline_timing": timing,
            "xml": [timeline["xml"]] if timeline and timeline.get("xml") else [],
            "cuts": cuts, "missing": missing, "unverified": unverified, "complete": not (missing or unverified)}


def cmd_outputs(args) -> int:
    """Read-only: one JSON object listing the spec's current files, for piping to other CLIs."""
    from .cli import _print_json
    from .errors import EXIT_PARTIAL
    spec_path = Path(args.spec).expanduser()
    try:
        plan = build_plan(spec_path)
        found = current_outputs(plan, read_state(spec_path))
    except CliError as exc:
        _print_json({"type": "outputs", "status": "failed", "spec": str(spec_path), "outputs": [],
                     "error": exc.as_error()})
        return exc.exit_code
    _print_json({"type": "outputs", "status": "complete" if found["complete"] else "incomplete",
                 "spec": str(spec_path), "backend": plan["backend"], "plan_hash": plan["plan_hash"], "spec_hash": plan["spec_hash"], **found})
    return EXIT_OK if found["complete"] else EXIT_PARTIAL


def plan_needs_studio(plan: dict) -> bool:
    """True when applying ``plan`` would run a native DJI Studio export."""
    return any(stage["stage"] == "dji" and stage["action"] == "render"
               for item in plan["items"] if item["action"] in {"create", "rerender"}
               for stage in item["stages"])


def apply_needs_hidden_desktop(spec: str) -> bool:
    """Whether ``apply --headless`` must relaunch on the private desktop.

    A plan with only ffmpeg stages never opens Studio, so it runs in-process
    (and is not refused because Studio is open on the user's desktop). When the
    plan cannot be built, the relaunch reports the same error as before.
    """
    try:
        plan = build_plan(Path(spec).expanduser())
        if plan["status"] != "ready" or not plan_needs_studio(plan):
            return False
        return True
    except CliError:
        return False


def cmd_apply(args) -> int:
    with contextlib.ExitStack() as locks:
        return _apply(args, locks)


def _apply(args, locks: contextlib.ExitStack) -> int:
    from . import headless
    from .cli import FORBID_GUI_ENV, _close_test_studio, _print_json, _result_summary, gui_forbidden, gui_refusal, hold_studio, studio_busy
    started = time.monotonic()
    emit = _print_json if args.json else (lambda obj: print(_human_apply(obj), flush=True))
    spec_path = Path(args.spec).expanduser()

    def refuse(error: CliError, **extra) -> int:
        emit({"type": "apply", "status": "refused", "spec": str(spec_path), "error": error.as_error(), **extra})
        emit({"type": "summary", "total": 0, "succeeded": 0, "skipped": 0, "failed": 1, "partial": False,
              "exit_code": error.exit_code, "elapsed_ms": round((time.monotonic() - started) * 1000)})
        return error.exit_code

    # Taken before planning: two runs of one spec would render to the same files and state.
    lock = "spec-" + _digest(same_name_key(state_path(spec_path)))
    if not locks.enter_context(desktop.exclusive(lock)):
        return refuse(CliError(EXIT_UNSUPPORTED, "apply_in_progress",
                               "Another apply of this spec is still running; wait for it to finish, then run plan again"))
    try:
        plan = build_plan(spec_path)
    except CliError as exc:
        return refuse(exc)
    approval = (args.approve or "").strip().lower()
    if len(approval) < _MIN_APPROVAL or not plan["plan_hash"].startswith(approval):
        return refuse(CliError(EXIT_INPUT, "plan_not_approved",
                               "The current plan does not match the approved hash; the spec, a source or an output "
                               "changed since it was approved. Run plan again and get the new plan approved."),
                      plan_hash=plan["plan_hash"])
    if plan["status"] == "blocked":
        return refuse(CliError(EXIT_INPUT, "plan_blocked", "The plan has blocked clips; fix the spec first"),
                      plan_hash=plan["plan_hash"])
    run = [item for item in plan["items"] if item["action"] in {"create", "rerender"}]
    needs_studio = plan_needs_studio(plan)
    if needs_studio:
        from . import studio
        install = studio.find_install()
        blockers = studio.native_blockers(install)
        if blockers:
            return refuse(CliError(EXIT_UNSUPPORTED, blockers[0]["code"], blockers[0]["message"]),
                          plan_hash=plan["plan_hash"])
    if needs_studio and gui_forbidden() and not getattr(args, "headless", False) and not headless.is_child():
        return refuse(CliError(EXIT_UNSUPPORTED, "gui_forbidden",
                               f"{gui_refusal()} This plan runs DJI Studio."),
                      plan_hash=plan["plan_hash"])
    if needs_studio and not locks.enter_context(hold_studio()):
        return refuse(studio_busy(), plan_hash=plan["plan_hash"])
    resuming = any(item.get("resume") for item in run)
    if needs_studio and desktop.find_dji_window() and not resuming:
        return refuse(CliError(EXIT_UNSUPPORTED, "studio_must_be_closed",
                               "Close DJI Studio before apply; it opens and closes Studio for each clip"))
    state = read_state(spec_path)
    results: list[tuple[JobResult, int]] = []
    attempted, succeeded, finished, failures = set(), set(), set(), []
    for item in plan["items"]:
        if item["action"] == "skip":
            result = JobResult(None, "skipped", item["source"], item["output"], "workflow", None, 0, None)
            emit({**result.public(), "clip_id": item["id"], "action": "skip",
                  "declared_stages": item["declared_stages"], "executed": False})
            results.append((result, EXIT_OK))
    stopped = False
    studio_runs = 0
    for item in run:
        entry = state["clips"].setdefault(item["id"], {})
        pending = {"params_hash": item["params_hash"], "output": item["output"], "action": item["action"],
                   "reason": item.get("reason"), "version": item.get("version", 1), "plan_hash": plan["plan_hash"]}
        if item.get("resume"):
            pending.update({k: v for k, v in (entry.get("pending") or {}).items() if k.endswith("_sha256")})
        entry["pending"] = pending
        write_state(spec_path, state)
        payload, code, stage_records, last_input = None, EXIT_OK, dict(entry.get("stages") or {}), item["export_input"]
        stage_log = []
        for stage in item["stages"]:
            if stage["action"] == "unused":
                continue
            if stage["action"] == "reuse":
                last_input = stage["output"]
                stage_log.append({"stage": stage["stage"], "backend": stage["backend"], "status": "reused", "output": stage["output"],
                                  "sha256": (stage_records.get(stage["stage"]) or {}).get("sha256")})
                continue
            attempted.add(stage["backend"])
            if stage["stage"] == "dji":
                if not (studio_runs == 0 and item.get("resume")):
                    _close_test_studio()
                studio_runs += 1
                Path(stage["output"]).parent.mkdir(parents=True, exist_ok=True)
                payload, code = _run_export({**item, "output": stage["output"]})
                ok = payload.get("status") in {"success", "skipped"} and code == EXIT_OK
                if ok and stage["output"] != item["output"]:
                    stage_records["dji"] = _file_record(stage["output"], (payload.get("verification") or {}).get("sha256"),
                                                        stage["params_hash"])
                    entry["stages"] = stage_records
                    write_state(spec_path, state)
                last_input = stage["output"]
            else:
                payload, code = _run_ffmpeg_stage(item, stage, last_input, pending, lambda: write_state(spec_path, state))
                if (payload.get("status") == "success" and code == EXIT_OK and stage["output"] != item["output"]
                        ):
                    stage_records[stage["stage"]] = _file_record(stage["output"], payload["verification"]["sha256"],
                                                                 stage["params_hash"])
                    entry["stages"] = stage_records
                    write_state(spec_path, state)
                last_input = stage["output"]
            payload["stage"] = stage["stage"]
            stage_log.append({"stage": stage["stage"], "backend": stage["backend"], "status": payload.get("status"), "output": stage["output"],
                              "sha256": (payload.get("verification") or {}).get("sha256"),
                              "elapsed_ms": payload.get("elapsed_ms")})
            if not (payload.get("status") in {"success", "skipped"} and code == EXIT_OK):
                break
            succeeded.add(stage["backend"])
        payload.update(clip_id=item["id"], action=item["action"], declared_stages=item["declared_stages"])
        payload["stages"] = stage_log
        emit(payload)
        if payload.get("status") in {"success", "skipped"} and code == EXIT_OK:
            record = _file_record(item["output"], (payload.get("verification") or {}).get("sha256"), item["params_hash"])
            state["clips"][item["id"]] = {
                **record,
                "params": item["params"],
                "stage_evidence": stage_log,
                "version": item.get("version", 1), "plan_hash": plan["plan_hash"],
                "applied_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                **({"stages": stage_records} if stage_records else {}),
                "history": entry.get("history", []) + ([{"output": entry["output"], "params": entry.get("params")}]
                                                      if entry.get("output") else []),
            }
            write_state(spec_path, state)
        results.append((JobResult.from_payload(payload), code))
        finished.add(item["id"])
        if code != EXIT_OK:
            failures.append(item["id"])
        if payload.get("stage") == "dji" and (
                code == EXIT_TIMEOUT or (payload.get("error") or {}).get("code") == "apply_child_failed"):
            # Studio may still be encoding: stop here and resume with the same approval.
            stopped = True
            break
    if needs_studio and not stopped:
        _close_test_studio()
    unprocessed = len(run) - (len(results) - plan["counts"]["skip"])
    remaining = [i["id"] for i in run if i["id"] not in finished]
    step = plan.get("timeline")
    if step and step["action"] in {"create", "rerender"}:
        failed = [cid for cid in step["clips"] if "params_hash" not in state["clips"].get(cid, {})
                  or state["clips"][cid]["params_hash"] != _item_hash(plan, cid)]
        if stopped or failed:
            unprocessed += 1
            remaining.append("timeline")
        else:
            attempted.add("ffmpeg")
            payload, code = _run_timeline(spec_path, state, plan, step)
            if code == EXIT_OK:
                succeeded.add("ffmpeg")
            else:
                failures.append("timeline")
            emit(payload)
            results.append((JobResult.from_payload(payload), code))
    summary, code = _result_summary(results, round((time.monotonic() - started) * 1000))
    summary.update(plan_hash=plan["plan_hash"], unprocessed=unprocessed,
                   backend=plan["backend"], planned_backends=plan["execution_backends"],
                   execution_backends=sorted(attempted), successful_backends=sorted(succeeded),
                   failed_items=failures, unprocessed_items=remaining,
                   resume_strategy="replan_then_approve_current_hash")
    found = current_outputs(plan, state)
    summary.update(outputs=found["outputs"], xml=found["xml"])
    emit(summary)
    return code


def _human_apply(obj: dict) -> str:
    if obj.get("type") == "summary":
        return (f"summary: {obj['succeeded']} succeeded, {obj['skipped']} skipped, {obj['failed']} failed "
                f"(exit {obj['exit_code']})")
    if obj.get("type") == "apply":
        error = obj.get("error") or {}
        return f"refused [{error.get('code')}]: {error.get('message')}"
    error = obj.get("error") or {}
    tail = f" [{error.get('code')}] {error.get('message', '')}" if error else ""
    return f"{obj.get('clip_id')}: {obj.get('status')} -> {obj.get('output')}{tail}"
