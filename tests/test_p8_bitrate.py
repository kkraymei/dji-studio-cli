"""Paired offline compression controls. Frame numbers are one-based."""
import json
from pathlib import Path
import re
import subprocess
import shutil

import pytest

ROOT = Path(__file__).resolve().parents[1]
SOURCES = {"temple": "outputs/p4/direct/temple.mp4", "race": "outputs/p4/recovery/race.mp4"}
W, H, N = 320, 180, 90
AREA = W * H
STRIDE = AREA * 3 // 2
EVENTS = {12: "box2", 24: "box4", 36: "box8", 48: "box16",
          60: "Y+2", 72: "Y+3", 84: "Y+5"}


def ff(*args, data=None):
    return subprocess.check_output(
        ["ffmpeg", "-nostdin", "-v", "error", "-xerror", *args],
        input=data, timeout=120)


def reference(path):
    data = ff("-i", path, "-an", "-vf",
              "fps=30,scale=640:320:flags=area,crop=320:180,format=yuv420p",
              "-frames:v", str(N), "-f", "rawvideo", "-")
    assert len(data) == N * STRIDE
    return data


def damaged(src):
    buf = bytearray(src)
    for n, event in EVENTS.items():
        start = (n - 1) * STRIDE
        if event.startswith("box"):
            size = int(event[3:])
            at = start + 78 * W + 158
            # Use the contrasting legal luma extreme, leaving chroma unchanged.
            value = 235 if src[at] < 126 else 16
            for y in range(size):
                pos = at + y * W
                buf[pos:pos + size] = bytes([value]) * size
        else:
            delta = int(event[2:])
            lut = bytes(min(255, x + delta) for x in range(256))
            buf[start:start + AREA] = src[start:start + AREA].translate(lut)
    return bytes(buf)


def encode(src, path, rate):
    ff("-f", "rawvideo", "-pix_fmt", "yuv420p", "-s", "320x180", "-r", "30",
       "-i", "-", "-c:v", "libx264", "-threads", "1", "-preset", "veryfast",
       "-b:v", f"{rate}k", "-minrate", f"{rate}k", "-maxrate", f"{rate}k",
       "-bufsize", f"{rate}k", "-x264-params", "nal-hrd=cbr", path, data=src)
    stream = json.loads(subprocess.check_output([
        "ffprobe", "-v", "error", "-show_entries", "stream=bit_rate,nb_frames",
        "-of", "json", path], timeout=30))["streams"][0]
    assert int(stream["nb_frames"]) == N
    raw = ff("-i", path, "-f", "rawvideo", "-pix_fmt", "yuv420p", "-")
    assert len(raw) == len(src)
    return raw, int(stream["bit_rate"])


def metrics(src, dst):
    for i in range(N):
        start = i * STRIDE
        a, b = src[start:start + STRIDE], dst[start:start + STRIDE]
        bias = max(abs(sum(a[l:r]) - sum(b[l:r])) / (r-l)
                   for l, r in ((0, AREA), (AREA, AREA*5//4), (AREA*5//4, STRIDE)))
        diff = bytes(abs(x-y) for x, y in zip(a, b))
        mae = max(sum(diff[:AREA])/AREA, sum(diff[AREA:AREA*5//4])*4/AREA,
                  sum(diff[AREA*5//4:])*4/AREA)
        tiles = {}
        for m in re.finditer(rb"[\x30-\xff]", diff[:AREA]):
            y, x = divmod(m.start(), W)
            for u in (x//8, x//8-1):
                for v in (y//8, y//8-1):
                    tiles[u,v] = tiles.get((u,v), 0) + 1
        yield round(mae, 4), round(bias, 4), max(tiles.values(), default=0)


def measure(scene, folder):
    src = reference(ROOT / SOURCES[scene])
    altered = damaged(src)
    results = {}
    for rate in (80, 200, 600, 1800):
        for label, data in (("clean", src), ("events", altered)):
            decoded, actual = encode(data, folder / f"{scene}-{rate}-{label}.mp4", rate)
            results[f"{rate}-{label}"] = dict(bps=actual, rows=list(metrics(src, decoded)))
    return results


def flagged(row, rate):
    _, bias, pixels = row
    if rate < 150:
        return bias >= 2 or pixels >= 32
    return bias >= (1.5 if rate < 400 else 1.2) or pixels >= 16


@pytest.mark.parametrize("scene", SOURCES)
def test_real_compression(tmp_path, scene):
    if not all(shutil.which(tool) for tool in ("ffmpeg", "ffprobe")):
        pytest.skip("local FFmpeg tools missing")
    if not (ROOT / SOURCES[scene]).is_file():
        pytest.skip(f"missing P4 control: {scene}")
    expected = {80: {36, 48, 84}, 200: {24, 36, 48, 72, 84},
                600: {24, 36, 48, 60, 72, 84}, 1800: {24, 36, 48, 60, 72, 84}}
    for key, sample in measure(scene, tmp_path).items():
        rate, label = key.split("-")
        kbps = sample["bps"] / 1000
        assert .75 * int(rate) < kbps < 1.25 * int(rate)
        rows = sample["rows"]
        hits = {i for i, row in enumerate(rows, 1) if flagged(row, kbps)}
        old = sum(mae >= 3 or pixels >= 16 for mae, _, pixels in rows)
        print(scene, key, kbps, "old alarms", old, "new frames", sorted(hits))
        if label == "clean":
            assert not hits, (scene, key, hits)
        else:
            assert not hits.difference(EVENTS), (scene, key, hits)
            assert expected[int(rate)] <= hits, (scene, key, hits)
