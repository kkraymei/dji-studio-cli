"""Machine-readable backend contract; describe never inspects Studio or its drafts."""
from __future__ import annotations

from . import PRESETS, SUPPORTED_STUDIO_VERSION, __version__, media

BACKENDS = ("auto", "native", "ffmpeg")
STAGE_BACKENDS = {"dji": "native", "effects": "ffmpeg", "audio": "ffmpeg", "timeline": "ffmpeg"}
NATIVE_ONLY = ["native_draft", "native_osv_stitch", "native_stabilization", "native_horizon_correction", "native_presets"]


def contract(ffmpeg=None, ffprobe=None, install=None, native_ready=None):
    return {
        "contract_version": 1,
        "cli_version": __version__,
        "selection": {"modes": list(BACKENDS), "default": "auto", "automatic_fallback": False,
                      "auto": "Use the declared stages, never substitute one engine for another",
                      "native": "Require a DJI stage on every clip; explicit FFmpeg postprocessing is allowed",
                      "ffmpeg": "Disallow DJI stages and native draft or OSV sources"},
        "stage_backends": dict(STAGE_BACKENDS),
        "backends": {
            "native": {"engine": "dji-studio-gui", "requires_studio": True, "truly_headless": False,
                       "native_only": NATIVE_ONLY, "presets_for_current_platform": list(PRESETS),
                       "verified_version_for_current_platform": SUPPORTED_STUDIO_VERSION,
                       "version_policy": "informational",
                       "version_verified": (install or {}).get("version_verified"),
                       "version_matrix": [
                           {"platform": "windows", "version": "1.0.0.25947", "evidence": "prior_documented_host_validation"},
                           {"platform": "macos", "version": "1.2.45", "evidence": "prior_documented_host_validation"},
                           {"platform": "windows", "version": "1.2.46.36626", "evidence": "unverified"}],
                       "detected_version": (install or {}).get("version"), "ready": native_ready,
                       "evidence": "historical_host_validation_not_retested"},
            "ffmpeg": {"engine": "ffmpeg", "requires_studio": False, "truly_headless": True,
                       "tools_available": bool(ffmpeg and ffprobe), "ffmpeg_version": ffmpeg, "ffprobe_version": ffprobe,
                       "operations": ["analyze", "effects", "audio", "timeline", "preview", "package"],
                       "not_equivalent_to": NATIVE_ONLY, "evidence": "automated_tests_on_synthetic_media",
                       "limitations": ["reframe requires already stitched equirectangular media",
                                       "stabilization and level estimates are independent algorithms, not DJI native results",
                                       "per-file decoding, encoder and optional dependency support must be checked"]},
        },
    }


def cmd_describe(args):
    from .cli import _print_json
    result = contract(media.tool_version("ffmpeg"), media.tool_version("ffprobe"))
    result.update(type="describe", status="success", studio_probed=False)
    _print_json(result)
    return 0
