"""P17: levelling handheld panoramas (reframe.level): measuring, correcting, and in plan/apply."""
from __future__ import annotations

import json
import math
import shutil
import subprocess
from pathlib import Path

import pytest

from dji_studio_cli import cli, effects, ffstage, level, mcp_server
from dji_studio_cli.errors import CliError, EXIT_INPUT, EXIT_OK
from dji_studio_cli.host import desktop

np = pytest.importorskip("numpy")
pytestmark = pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="needs ffmpeg")

W, H = 1920, 960
FPS, SECONDS = 10, 4


def _truth(t: float):
    """Scene -> panorama rotation of the simulated camera: turning 24 degrees, tilting up to 11."""
    turn, pitch, roll = 6 * t, 4 + 4 * math.sin(t), -7 + 2 * t
    return np.array(effects._rotation(turn, pitch, roll))


def _directions(width: int):
    lon = ((np.arange(width) + 0.5) / width - 0.5) * 2 * np.pi
    lat = (0.5 - (np.arange(width // 2) + 0.5) / (width // 2)) * np.pi
    la, lo = np.meshgrid(lat, lon, indexing="ij")
    return np.stack([np.sin(lo) * np.cos(la), -np.sin(la), np.cos(lo) * np.cos(la)], -1)


def _town():
    """A level scene as a double-size panorama: posts of many widths and heights under a sky."""
    rng = np.random.default_rng(3)
    az = (np.arange(2 * W) + 0.5) / (2 * W) * 360 - 180
    el = (90 - (np.arange(2 * H) + 0.5) / (2 * H) * 180)[:, None]
    picture = np.where(el > 0, 170.0, 90.0) + 6 * np.sin(np.radians(az * 5)) * np.cos(np.radians(el * 7))
    for _ in range(60):
        centre, width, top, bottom = rng.uniform(-180, 180), rng.uniform(1, 4), rng.uniform(5, 40), rng.uniform(-30, -5)
        columns = np.abs((az - centre + 180) % 360 - 180) < width / 2
        picture[np.ix_(((el < top) & (el > bottom)).ravel(), columns)] = rng.uniform(20, 240)
    return level._blur(level._blur(picture.astype(np.float32)))  # a lens has no staircase edges


def _seen(picture, d):
    """The picture's brightness in directions ``d`` (bilinear)."""
    h, w = picture.shape
    x = (np.arctan2(d[..., 0], d[..., 2]) / (2 * np.pi) + 0.5) * w - 0.5
    y = (0.5 - np.arcsin(np.clip(-d[..., 1], -1, 1)) / np.pi) * h - 0.5
    x0, y0 = np.floor(x).astype(int), np.clip(np.floor(y).astype(int), 0, h - 2)
    u, v = x - x0, y - y0
    x0, x1 = x0 % w, (x0 + 1) % w
    return ((picture[y0, x0] * (1 - u) + picture[y0, x1] * u) * (1 - v)
            + (picture[y0 + 1, x0] * (1 - u) + picture[y0 + 1, x1] * u) * v)


def _encode(path: Path, frames, fps: int = FPS):
    process = subprocess.Popen(["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "gray", "-s", f"{W}x{H}",
                                "-r", str(fps), "-i", "-", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "12",
                                "-pix_fmt", "yuv420p", str(path)], stdin=subprocess.PIPE)
    for frame in frames:
        process.stdin.write(np.clip(frame, 0, 255).astype(np.uint8).tobytes())
    process.stdin.close()
    assert process.wait() == 0


@pytest.fixture(scope="module")
def clips(tmp_path_factory):
    folder = tmp_path_factory.mktemp("level")
    d, town = _directions(W), _town()
    # A panorama pixel in direction d shows the scene in direction R^T d.
    _encode(folder / "handheld.mp4", (_seen(town, d @ _truth(n / FPS)) for n in range(FPS * SECONDS)))
    noise = np.random.default_rng(1).normal(size=(H, W))
    fy, fx = np.fft.fftfreq(H)[:, None], np.fft.rfftfreq(W)[None]
    noise = np.fft.irfft2(np.fft.rfft2(noise) * np.exp(-2 * (np.pi * 8) ** 2 * (fx ** 2 + fy ** 2)), s=(H, W))
    _encode(folder / "clouds.mp4", [128 + 70 * noise / noise.std()] * 8)
    return folder


@pytest.fixture(autouse=True)
def cpu_encoder(monkeypatch):
    monkeypatch.setattr(ffstage, "pick_encoder", lambda requested: "libx264")


@pytest.fixture(scope="module")
def track(clips):
    return level.measure(clips / "handheld.mp4")


def _apart(a, b) -> float:
    return math.degrees(math.acos(max(-1.0, min(1.0, (float(np.trace(np.asarray(a).T @ np.asarray(b))) - 1) / 2))))


# --- parameters -----------------------------------------------------------------

@pytest.mark.parametrize("bad", [
    {"tilt": True}, {"horizon": 1}, {"horizon": False, "heading": False}, {"ranges": []}, {"ranges": [[3, 2]]},
    {"ranges": [[0, 5], [4, 6]]}, {"ranges": [[0]]}, "yes",
])
def test_invalid_level_is_rejected(tmp_path, bad):
    with pytest.raises(CliError) as exc:
        effects.normalize("c", {}, {"reframe": {"level": bad}}, tmp_path)
    assert exc.value.error_code == "spec_invalid"


def test_level_is_absent_unless_asked_for(tmp_path):
    """The hash of every spec written before this feature must stay the same."""
    for value in ({}, {"level": False}, {"level": None}):
        assert "level" not in effects.normalize("c", {}, {"reframe": value}, tmp_path)["reframe"]
    assert effects.normalize("c", {}, {"reframe": {"level": True}}, tmp_path)["reframe"]["level"] == {
        "horizon": True, "heading": True, "ranges": None}


def test_view_holds_outside_ranges():
    ranges = [[1, 2], [5, 6]]
    assert [level.hold(ranges, t) for t in (0, 1, 1.5, 2, 3, 4.99, 5, 9)] == [1, 1, 1.5, 2, 2, 2, 5, 6]
    assert level.hold(ranges, 4.99, 0.02) == 5 and level.hold(None, 7) == 7


# --- measuring ------------------------------------------------------------------

def test_measures_a_known_camera_movement(track):
    matrices = level.corrections(track, True, True)
    # Straight ahead is the first frame's centre, so the true heading starts at zero too.
    start = _truth(0).T @ np.array([0.0, 0.0, 1.0])
    zero = np.array(effects._rotation(math.degrees(math.atan2(start[0], start[2])), 0, 0))
    errors = [_apart(level.correction_at(track, matrices, n / FPS), _truth(n / FPS) @ zero) for n in range(FPS * SECONDS)]
    assert max(errors) < 0.5
    found = level.summary(track)
    assert found["horizon_reliable"] and found["section_starts"] == [0.0] and found["tilt_deg_max"] > 7
    json.dumps(found)


def test_horizon_and_heading_can_be_corrected_alone(track):
    last = FPS * SECONDS - 1
    level_only = level.corrections(track, True, False)[last]
    assert _apart(level_only, level._tilt(np, level_only @ np.array([0.0, -1.0, 0.0]))) < 1e-3  # no turn in it
    turn_only = level.corrections(track, False, True)[last]
    assert abs(turn_only[1, 1] - 1) < 1e-9 and math.degrees(math.atan2(turn_only[0, 2], turn_only[2, 2])) > 15


def test_scene_without_uprights_is_refused(clips, tmp_path):
    assert not level.summary(level.measure(clips / "clouds.mp4"))["horizon_reliable"]
    params = effects.normalize("c", {}, {"reframe": {"width": 320, "height": 180, "level": True}}, tmp_path)
    with pytest.raises(CliError) as exc:
        effects.render(clips / "clouds.mp4", tmp_path / "x.mp4", params)
    assert exc.value.error_code == "level_no_vertical" and not (tmp_path / "x.mp4").exists()


def _edges(rng, up, count, third, spread=0.5):
    """Gradients of ``count`` edges parallel to ``up``, give or take ``spread`` degrees."""
    ahead = rng.normal(size=(count, 3)) * (1, 0.1, 1)
    across = np.cross(up, ahead)
    across /= np.linalg.norm(across, axis=1)[:, None]
    across += np.radians(rng.normal(0, spread, count))[:, None] * up
    return across / np.linalg.norm(across, axis=1)[:, None], np.ones(count), np.full(count, third)


def test_one_side_full_of_slopes_does_not_hide_the_vertical():
    # The stands of a race track: alone, that third of the horizon prefers their slope.
    rng, solver = np.random.default_rng(5), level._Verticals(np)
    up = np.array([0.15, -0.98, -0.1]) / np.linalg.norm([0.15, -0.98, -0.1])
    slope = np.array(effects._rotation(0, 0, -24)) @ up
    parts = [_edges(rng, up, 1000, 0), _edges(rng, up, 450, 1), _edges(rng, slope, 550, 1), _edges(rng, up, 1000, 2)]
    gradients, weight, third = (np.concatenate(x) for x in zip(*parts))
    alone = solver._agree(gradients[third == 1], weight[third == 1])
    assert math.degrees(math.acos(min(1, alone @ up))) > 15
    found, uncertain = solver.solve(gradients, weight, third)
    assert math.degrees(math.acos(min(1, found @ up))) < 0.5 and uncertain < 1


def test_edges_in_all_directions_have_no_vertical():
    solver = level._Verticals(np)
    for seed in range(5):
        rng = np.random.default_rng(seed)
        gradients = rng.normal(size=(6000, 3))
        gradients /= np.linalg.norm(gradients, axis=1)[:, None]
        gradients = gradients[np.abs(gradients[:, 1]) < math.sin(math.radians(27))]
        third = np.arange(len(gradients)) % 3
        assert solver.solve(gradients, np.ones(len(gradients)), third)[1] > level.MAX_UNCERTAIN


def test_follows_a_camera_swung_fast(tmp_path):
    """A 25 degree jump between frames is the same scene, not a new one."""
    small, town = _directions(W), _town()
    poses = [effects._rotation(*a) for a in ((0, 3, -4), (1, 3, -4), (26, 1, -3), (52, 2, -5), (53, 2, -5))]
    _encode(tmp_path / "swing.mp4", (_seen(town, small @ np.array(p)) for p in poses))
    track = level.measure(tmp_path / "swing.mp4")
    assert track["sections"] == [0]
    for pose, found in zip(poses, track["rotation"]):
        assert _apart(found, np.array(pose) @ np.array(poses[0]).T) < 0.3


def test_frames_between_samples_are_exact_when_it_matters(tmp_path):
    """At 60 fps every third frame is sampled: a sudden turn and a cut in between must still land on their frame."""
    small, town = _directions(W), _town()
    turned = [np.array(effects._rotation(0 if n < 5 else 14, 3, -4)) for n in range(8)]
    other = np.roll(town[:, ::-1], 700, 1)  # another place
    _encode(tmp_path / "cut.mp4", [*(_seen(town, small @ pose) for pose in turned), *[_seen(other, small)] * 5], 60)
    track = level.measure(tmp_path / "cut.mp4")
    assert track["sections"] == [0, 8] and len(track["rotation"]) == 13
    for pose, found in zip(turned, track["rotation"]):
        assert _apart(found, pose @ turned[0].T) < 0.3
    matrices = level.corrections(track, False, True)
    assert _apart(matrices[8], np.eye(3)) < 0.3  # straight ahead starts anew
    assert _apart(level.correction_at(track, matrices, 7.5 / 60), matrices[7]) < 1e-6  # and never blends across the cut


# --- rendering ------------------------------------------------------------------

def _frames(path: Path, width: int, height: int):
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-f", "rawvideo", "-pix_fmt", "gray", "-"],
                         capture_output=True, check=True).stdout
    return np.frombuffer(raw, np.uint8).reshape(-1, height, width).astype(float)


def test_levelled_view_stays_on_the_scene(clips, tmp_path, engine):
    def render(name, **extra):
        params = effects.normalize("c", {}, {"reframe": {"width": 640, "height": 360, "h_fov": 80, "yaw": 20, **extra}},
                                   tmp_path)
        out = tmp_path / f"{name}.mp4"
        return effects.render(clips / "handheld.mp4", out, params), _frames(out, 640, 360)
    result, steady = render("steady", level=True)
    _plain, moving = render("moving")
    change = lambda f: float(np.abs(f[-1] - f[0]).mean())
    assert len(steady) == FPS * SECONDS and result["level"]["horizon_reliable"]
    assert change(steady) < 4 < 12 < change(moving)
    # Upright posts are upright in the picture: columns line up from top to bottom.
    upper, lower = (np.diff(steady[-1][rows].mean(0)) for rows in (slice(150, 175), slice(185, 210)))
    shifts = {s: float((upper[10:-10] * np.roll(lower, s)[10:-10]).sum()) for s in range(-8, 9)}
    assert abs(max(shifts, key=shifts.get)) <= 1


def test_analyze_level_and_plan_blocker(clips, tmp_path, capsys, monkeypatch):
    assert cli.main(["analyze", str(clips / "handheld.mp4"), "--level", "--json"]) == EXIT_OK
    found = json.loads(capsys.readouterr().out)["level"]
    assert found["horizon_reliable"] and found["samples"][0]["t"] == 0
    monkeypatch.setattr(desktop, "find_dji_window", lambda: None)
    spec = tmp_path / "s.json"
    spec.write_text(json.dumps({"spec_version": 1, "output_dir": "out", "clips": [
        {"id": "a", "source": str(clips / "handheld.mp4"), "dji": False,
         "effects": {"reframe": {"width": 320, "height": 180, "level": {"ranges": [[1, 2]]}}}}]}), encoding="utf-8")
    monkeypatch.setattr(level, "numpy_available", lambda: False)
    assert cli.main(["plan", str(spec), "--json"]) == EXIT_INPUT
    assert json.loads(capsys.readouterr().out)["items"][0]["blockers"][0]["code"] == "numpy_missing"
    monkeypatch.undo()
    monkeypatch.setattr(ffstage, "pick_encoder", lambda requested: "libx264")
    assert cli.main(["plan", str(spec), "--json"]) == EXIT_OK
    plan = json.loads(capsys.readouterr().out)
    assert cli.main(["apply", str(spec), "--approve", plan["plan_hash"], "--json"]) == EXIT_OK
    event = json.loads(capsys.readouterr().out.splitlines()[0])
    assert event["verification"]["level"]["horizon_reliable"] and (tmp_path / "out" / "a.mp4").exists()


def test_mcp_analyze_passes_level_on():
    argv = mcp_server.build_cli_args("analyze", {"input": "p.mp4", "level": True})
    assert argv == ["analyze", "--json", "--level", "--", "p.mp4"]


def test_hardware_decoder_falls_back(monkeypatch, tmp_path):
    """``-hwaccel auto`` crashes ffmpeg on 8K here: another decoder, or none, is used instead."""
    tried = []

    def run(command, **_kwargs):
        tried.append(command[command.index("-hwaccel") + 1])
        return subprocess.CompletedProcess(command, 0 if tried[-1] in works else 3221225477)
    monkeypatch.setattr(ffstage.subprocess, "run", run)
    cases = (({"videotoolbox"}, ("-hwaccel", "videotoolbox")), (set(), ())) if ffstage.IS_MAC else (
        ({"auto", "cuda"}, ("-hwaccel", "auto")), ({"cuda"}, ("-hwaccel", "cuda")), (set(), ()))
    for works, expected in cases:
        assert ffstage.hwaccel_args(str(tmp_path / f"{len(works)}.mp4")) == expected
