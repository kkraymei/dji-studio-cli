from __future__ import annotations

import copy

import pytest

from dji_studio_cli import PANORAMA_PRESET, media
from dji_studio_cli.errors import CliError, EXIT_VALIDATION


def panorama_probe():
    return {
        "streams": [
            {
                "index": 0, "codec_type": "video", "codec_name": "hevc", "profile": "Main 10",
                "width": 6000, "height": 3000, "pix_fmt": "yuv420p10le", "avg_frame_rate": "60/1",
                "color_space": "bt709", "color_transfer": "bt709", "color_primaries": "bt709",
                "duration": "16.200000", "nb_frames": "972",
                "side_data_list": [{"side_data_type": "Spherical Mapping", "projection": "equirectangular", "yaw": 0, "pitch": 0, "roll": 0}],
            },
            {"index": 1, "codec_type": "audio", "codec_name": "aac", "channels": 2, "sample_rate": "48000", "duration": "16.213000"},
        ],
        "format": {"size": "1", "duration": "16.213000"},
    }


def test_panorama_validator_accepts_native_6k_equirectangular_contract(tmp_path, monkeypatch):
    output = tmp_path / "panorama.mp4"
    output.write_bytes(b"x")
    seen = {}
    monkeypatch.setattr(media, "probe", lambda path, count_frames=False: (seen.setdefault("count_frames", count_frames), panorama_probe())[1])
    monkeypatch.setattr(media, "full_decode", lambda path, **kw: seen.setdefault("decoded", str(path)) and None)
    monkeypatch.setattr(media, "sha256_file", lambda path: "mock-sha")
    result = media.validate_output(output, 16.2, PANORAMA_PRESET)
    assert seen["count_frames"] is False and seen["decoded"] == str(output)
    assert result["video"] == {
        "codec": "hevc", "profile": "Main 10", "width": 6000, "height": 3000,
        "pix_fmt": "yuv420p10le", "frame_rate": "60/1", "frames": 972,
        "duration": 16.2, "color": "bt709/sdr", "projection": "equirectangular",
    }
    assert result["duration_error_frames"] == 0.0


@pytest.mark.parametrize("mutation,needle", [
    ("missing_projection", "spherical mapping"),
    ("wrong_projection", "projection"),
    ("short_frame_count", "frame_count"),
    ("wrong_resolution", "width"),
])
def test_panorama_validator_rejects_bad_projection_or_format(tmp_path, monkeypatch, mutation, needle):
    output = tmp_path / "panorama.mp4"
    output.write_bytes(b"x")
    payload = copy.deepcopy(panorama_probe())
    video = payload["streams"][0]
    if mutation == "missing_projection":
        video["side_data_list"] = []
    elif mutation == "wrong_projection":
        video["side_data_list"][0]["projection"] = "rectilinear"
    elif mutation == "short_frame_count":
        video["nb_frames"] = "971"
    elif mutation == "wrong_resolution":
        video["width"] = 3840
    monkeypatch.setattr(media, "probe", lambda path, count_frames=False: payload)
    monkeypatch.setattr(media, "full_decode", lambda path, **kw: pytest.fail("decode must not run after metadata mismatch"))
    with pytest.raises(CliError) as error:
        media.validate_output(output, 16.2, PANORAMA_PRESET)
    assert error.value.exit_code == EXIT_VALIDATION
    assert needle in error.value.message


def test_m4v_import_copy_preserves_original(tmp_path, monkeypatch):
    source = tmp_path / "中文.M4V"
    source.write_bytes(b"sample")
    state = tmp_path / ".dji-studio-cli"
    monkeypatch.setattr(media, "probe", lambda _: {
        "format": {"format_name": "mov,mp4,m4a,3gp,3g2,mj2"},
        "streams": [{"codec_type": "video", "codec_name": "h264"}],
    })
    alias = media.studio_import_path(source, state)
    assert alias.parent == state / "imports" and alias.suffix == ".mp4"
    assert alias.read_bytes() == source.read_bytes()
    assert alias == media.studio_import_path(source, state)
    alias.write_bytes(b"changed")
    with pytest.raises(CliError, match="differs"):
        media.studio_import_path(source, state)
    assert source.read_bytes() == b"sample"


def test_m4v_elementary_stream_is_not_relabelled(tmp_path, monkeypatch):
    monkeypatch.setattr(media, "probe", lambda _: {"format": {"format_name": "m4v"}})
    with pytest.raises(CliError, match="MP4-family"):
        media.studio_import_path(tmp_path / "raw.m4v", tmp_path)
    assert not list(tmp_path.iterdir())


def test_avc_preset_requires_explicit_opt_in(tmp_path, monkeypatch):
    output = tmp_path / "avc.mp4"
    output.write_bytes(b"x")
    payload = panorama_probe()
    video = payload["streams"][0]
    video.update(codec_name="h264", profile="Main", width=3840, height=2160,
                 pix_fmt="yuv420p", nb_read_frames="972", side_data_list=[])
    monkeypatch.setattr(media, "probe", lambda *a, **kw: payload)
    monkeypatch.setattr(media, "full_decode", lambda path, **kw: None)
    with pytest.raises(CliError, match="hevc"):
        media.validate_output(output, 16.2)
    assert media.validate_output(output, 16.2, media.AVC_PRESET)["video"]["codec"] == "h264"
    video["pix_fmt"] = "yuv420p10le"
    with pytest.raises(CliError, match="pixel_format"):
        media.validate_output(output, 16.2, media.AVC_PRESET)
