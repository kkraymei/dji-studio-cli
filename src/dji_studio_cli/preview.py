"""Read-only rough-cut preview on processed or provisional ordinary media."""
from __future__ import annotations

from pathlib import Path

from . import audio, timeline, workflow
from .errors import CliError, EXIT_INPUT, EXIT_OK


def build_preview(spec_path, loudness=False):
    spec = workflow.load_spec(spec_path)
    if spec["timeline"] is None:
        raise CliError(EXIT_INPUT, "preview_no_timeline", "The spec has no timeline")
    if spec["backend"] == "native" or any(
        clip["dji"] is not None or clip["source_kind"] != "file" or Path(clip["source"]).suffix.lower() == ".osv"
        for clip in spec["clips"]
    ):
        raise CliError(EXIT_INPUT, "preview_native_required",
                       "This preview only accepts workflows without native DJI stages; no implicit fallback")
    plan = workflow.build_plan(spec_path)
    if plan["status"] == "blocked":
        return {"type": "preview", "status": "blocked", "plan": workflow._public_plan(plan)}, EXIT_INPUT
    needed = set(plan["timeline"]["clips"])
    files = {item["id"]: item["output"] if item["action"] == "skip" else item["source"]
             for item in plan["items"] if item["id"] in needed}
    basis = {item["id"]: "processed_clip" if item["action"] == "skip" else "source_before_processing"
             for item in plan["items"] if item["id"] in needed}
    cut = timeline.resolve(spec["timeline"], files)
    public = timeline.public_cut(cut)
    provisional = any(mode != "processed_clip" for mode in basis.values())
    for piece in public["pieces"]:
        piece["basis"] = basis[piece["clip"]]
    result = {"type": "preview", "status": "provisional" if provisional else "ready",
              "backend": "ffmpeg", "requires_studio": False, "spec_hash": plan["spec_hash"],
              "approval_hash": plan["plan_hash"], "rendered": False, "cut": public,
              "basis": basis,
              "note": "Pending audio/effects are not applied here; silence cuts and measurements can change after processing"
                      if provisional else "Cuts resolved from verified current processed clips"}
    if loudness:
        measurements, full = [], {}
        timeout = spec["timeline"]["timeout"]
        for index, piece in enumerate(cut["pieces"], 1):
            path = Path(piece["file"])
            if not cut["files"][piece["file"]]["has_audio"]:
                measurements.append({"piece": index, "clip": piece["clip"], "status": "no_audio",
                                     "note": "Timeline render inserts silent audio"})
                continue
            if path not in full:
                full[path] = audio.measure_output(path, timeout)
            selected = audio.measure_segments(path, piece["segments"], timeout)
            measurements.append({"piece": index, "clip": piece["clip"], "basis": basis[piece["clip"]],
                                 "full_clip": full[path], "selected_segments": selected,
                                 "selected_scope": "concatenated_selected_audio_before_timeline_mix"})
        result["loudness"] = measurements
        step = plan["timeline"]
        state = workflow.read_state(spec_path)
        found = workflow.current_outputs(plan, state)
        output = (found.get("timeline") or {}).get("output")
        result["final_timeline_loudness"] = (
            {"scope": "rendered_rough_cut", **audio.measure_output(Path(output), timeout)}
            if step["action"] == "skip" and output else None)
    return result, EXIT_OK


def cmd_preview(args):
    from .cli import _print_json
    try:
        report, code = build_preview(Path(args.spec).expanduser(), args.loudness)
    except (CliError, OSError) as exc:
        if not isinstance(exc, CliError):
            exc = CliError(EXIT_INPUT, "preview_io_failed", str(exc))
        report, code = {"type": "preview", "status": "failed", "error": exc.as_error()}, exc.exit_code
    _print_json(report)
    return code
