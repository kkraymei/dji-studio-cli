"""Command line control for the locally installed DJI Studio application."""

import sys

__version__ = "0.1.0"
# The builds whose window layout was verified; Windows and macOS number them differently.
SUPPORTED_STUDIO_VERSION = "1.2.45" if sys.platform == "darwin" else "1.0.0.25947"
DEFAULT_PRESET = "draft-video-4k60-high-sdr"
PANORAMA_PRESET = "panorama"
AVC_PRESET = "standard-h264"
PANORAMA_8K = "panorama-8k"
PANORAMA_PRESETS = (PANORAMA_PRESET, PANORAMA_8K)
# For 8-bit material Studio 1.0 on Windows writes H.264, Studio 1.2 on macOS HEVC; neither offers a choice.
HEVC8_PRESET = "standard-hevc-8bit"
EIGHT_BIT_PRESET = HEVC8_PRESET if sys.platform == "darwin" else AVC_PRESET
PRESETS = (DEFAULT_PRESET, PANORAMA_PRESET, PANORAMA_8K, EIGHT_BIT_PRESET)
