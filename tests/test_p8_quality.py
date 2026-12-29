"""Offline paired color-bar checks only. No Studio or production backend."""
import json
from pathlib import Path
import re
import shutil
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(
    not all(shutil.which(tool) for tool in ("ffmpeg", "ffprobe")),
    reason="P8 requires local FFmpeg and ffprobe",
)


def run(*args):
    return subprocess.check_output(args, text=True, timeout=90)


def decoded_shape(path):
    # A valid container alone cannot establish successful decoding.
    info = json.loads(run(
        "ffprobe", "-v", "error", "-select_streams", "v:0", "-count_frames",
        "-show_entries", "stream=width,height,nb_read_frames", "-of", "json", path,
    ))["streams"][0]
    return info["width"], info["height"], int(info["nb_read_frames"])


def bar_differences(reference, output, frames):
    """Extra checks calibrated only for the 320x180 synthetic bars."""
    raw = subprocess.check_output([
        "ffmpeg", "-nostdin", "-v", "error", "-xerror", "-i", reference, "-i", output,
        "-filter_complex", "[0:v]format=yuv420p,settb=1/30,setpts=N[a];"
        "[1:v]format=yuv420p,settb=1/30,setpts=N[b];"
        "[a][b]blend=all_mode=difference:shortest=1", "-fps_mode", "passthrough",
        "-f", "rawvideo", "-pix_fmt", "yuv420p", "-",
    ], timeout=90)
    size = 320 * 180
    stride = size * 3 // 2
    assert len(raw) == frames * stride
    hits = {}
    for i in range(frames):
        frame = raw[i * stride:(i + 1) * stride]
        planes = (frame[:size], frame[size:size * 5 // 4], frame[size * 5 // 4:])
        mae = [sum(p) / len(p) for p in planes]
        if max(mae) >= 3:
            hits[i + 1] = {"mae_yuv": mae}
            continue
        # Two offsets per axis keep a small defect together across tile seams.
        tiles = {}
        for pos, delta in enumerate(planes[0]):
            if delta < 48:
                continue
            y, x = divmod(pos, 320)
            for left in (x // 16 * 16, (x + 8) // 16 * 16 - 8):
                for top in (y // 16 * 16, (y + 8) // 16 * 16 - 8):
                    key = (left, top)
                    tiles[key] = tiles.get(key, 0) + 1
        if tiles and max(tiles.values()) >= 16:
            left, top = max(tiles, key=tiles.get)
            hits[i + 1] = {"tile_xy": [left, top], "pixels": tiles[left, top]}
    return hits


def assess(reference, output, *, synthetic=False):
    shape = decoded_shape(output)
    run("ffmpeg", "-nostdin", "-v", "error", "-xerror", "-i", output,
        "-map", "0:v:0", "-f", "null", "-")
    assert shape == decoded_shape(reference) and shape[2] > 0
    # Pair by frame index. Normalize depth explicitly for Main vs Main10.
    stats = run(
        "ffmpeg", "-nostdin", "-v", "error", "-xerror", "-i", reference, "-i", output,
        "-filter_complex",
        "[0:v:0]format=yuv420p,settb=1/30,setpts=N[a];"
        "[1:v:0]format=yuv420p,settb=1/30,setpts=N[b];"
        "[a][b]ssim=stats_file=-:shortest=1", "-an", "-f", "null", "-",
    )
    rows = re.findall(r"Y:([\d.-]+) U:([\d.-]+) V:([\d.-]+)", stats)
    assert len(rows) == shape[2], "missing per-frame SSIM"
    means = {k: sum(map(float, values)) / len(rows)
             for k, values in zip("YUV", zip(*rows))}
    # Fixture-specific limits. Independent chroma gates catch luma-preserving casts.
    mean_pass = means["Y"] >= .90 and min(means["U"], means["V"]) >= .85
    # One-based indices match FFmpeg's SSIM log. Allow mild frame variation.
    bad_frames = [i for i, (y, u, v) in enumerate(rows, 1)
                  if float(y) < .80 or min(float(u), float(v)) < .75]
    details = {}
    if synthetic:
        assert shape[:2] == (320, 180)
        details = bar_differences(reference, output, shape[2])
    rejected = sorted(set(bad_frames).union(details))
    return dict(decoded=True, frames=len(rows), ssim=means, mean_pass=mean_pass,
                ssim_bad_frames=bad_frames, details=details,
                bad_frames=rejected, picture_pass=mean_pass and not rejected)


def check(reference, output, expected, *, synthetic=False):
    result = assess(reference, output, synthetic=synthetic)
    print(output.parent.name, output.name, json.dumps(result))
    assert result["decoded"] and result["picture_pass"] is expected
    return result


@pytest.mark.parametrize("case,filtergraph,expected_bad", [
    ("normal", "null", []),
    ("placeholder", "drawbox=color=black:t=fill", None),
    ("repeat", "scale=160:180,split[l][r];[l][r]hstack", None),
    ("cast", "hue=h=120", None),
    ("flash", "drawbox=color=black:t=fill:enable='eq(n,5)'", [6]),
    ("brief_cast", "hue=h=120:enable='between(n,9,10)'", [10, 11]),
])
def test_synthetic_bars(tmp_path, case, filtergraph, expected_bad):
    source = tmp_path / "bars.mkv"
    output = tmp_path / f"{case}.mkv"
    run("ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
        "smptebars=size=320x180:rate=30:duration=0.4", "-c:v", "ffv1", source)
    run("ffmpeg", "-nostdin", "-v", "error", "-i", source, "-vf", filtergraph,
        "-c:v", "mpeg4", "-q:v", "2", output)
    result = check(source, output, case == "normal", synthetic=True)
    if expected_bad is not None:
        assert result["mean_pass"], "control must pass the original mean-only gate"
        assert result["bad_frames"] == expected_bad


@pytest.mark.parametrize("effect,level,reject", [
    ("patch", 2, False), ("patch", 3, False),
    ("patch", 4, True), ("patch", 8, True),
    ("Y", 2, False), ("Y", 3, True), ("Y", 4, True),
    ("U", 2, False), ("U", 3, True),
])
def test_bar_boundary(tmp_path, effect, level, reject):
    source = tmp_path / "reference.mkv"
    output = tmp_path / f"{effect}-{level}.mkv"
    run("ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
        "smptebars=size=320x180:rate=30:duration=0.4", "-c:v", "ffv1", source)
    # Straddle both tile boundaries. Lossless encoding preserves the exact step.
    change = (f"drawbox=x=14:y=14:w={level}:h={level}:color=black:t=fill"
              if effect == "patch" else f"lutyuv={effect.lower()}=val+{level}")
    run("ffmpeg", "-nostdin", "-v", "error", "-i", source, "-vf",
        change + ":enable='eq(n,5)'", "-c:v", "ffv1", output)
    result = check(source, output, not reject, synthetic=True)
    assert result["mean_pass"] and not result["ssim_bad_frames"]
    assert result["bad_frames"] == ([6] if reject else [])
    if reject:
        hit = result["details"][6]
        if effect == "patch":
            assert hit["pixels"] == level ** 2
            assert hit["tile_xy"] == [8, 8]
        else:
            assert hit["mae_yuv"]["YUV".index(effect)] == level
