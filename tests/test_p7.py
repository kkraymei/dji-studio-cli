import os

import pytest

from dji_studio_cli import PANORAMA_8K, PANORAMA_PRESET, media
from dji_studio_cli.backend import _library_card
from dji_studio_cli.errors import CliError
from dji_studio_cli.host import desktop


def test_worker_detection():
    assert desktop.process_active(os.getpid())


def test_library_anchors_are_inside_visible_panel():
    for size in range(1, 13):
        positions = [_library_card(i, size) for i in range(size)]
        assert len(set(positions)) == size
        for x, y, direction in positions:
            assert 560 <= x < x + 122 < 1250
            assert 380 < y < y + 48 < 1330
            assert direction in (-1, 0, 1)
    assert _library_card(9, 10)[2] == -1
    assert _library_card(0, 10)[2] == 1


def test_native_8k_contract(tmp_path, monkeypatch):
    from test_media import panorama_probe
    video = tmp_path / "sample.mp4"
    video.write_bytes(b"x")
    data = panorama_probe()
    data["streams"][0].update(width=7680, height=3840)
    monkeypatch.setattr(media, "probe", lambda *a, **kw: data)
    monkeypatch.setattr(media, "full_decode", lambda p, **kw: None)
    assert media.validate_output(video, 16.2, PANORAMA_8K)["video"]["width"] == 7680
    with pytest.raises(CliError, match="width"):
        media.validate_output(video, 16.2, PANORAMA_PRESET)
    data["streams"][0]["side_data_list"] = []
    with pytest.raises(CliError):
        media.validate_output(video, 16.2, PANORAMA_8K)
