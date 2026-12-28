"""P14: the ffmpeg effects stage (reframe, stabilise, crop, scale, grade, LUT, sharpen) in plan/apply."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from dji_studio_cli import cli, effects, ffstage, media, workflow
from dji_studio_cli.errors import CliError, EXIT_INPUT, EXIT_OK
from dji_studio_cli.host import desktop

pytestmark = pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="needs ffmpeg")

_CUBE = "LUT_3D_SIZE 2\n" + "\n".join(f"{r} {g} {b}" for b in (0, 1) for g in (0, 1) for r in (0, 1)) + "\n"


def _ffmpeg(*args):
    subprocess.run(["ffmpeg", "-v", "error", "-y", *args], check=True)


@pytest.fixture(scope="module")
def media_files(tmp_path_factory):
    folder = tmp_path_factory.mktemp("fx")
    still = folder / "still.mp4"  # a static 2:1 panorama, so views can be compared frame to frame
    _ffmpeg("-f", "lavfi", "-i", "testsrc2=size=1024x512:rate=30:duration=0.04", "-frames:v", "1", str(folder / "p.png"))
    _ffmpeg("-loop", "1", "-i", str(folder / "p.png"), "-f", "lavfi", "-i", "sine=duration=3", "-t", "3", "-r", "30",
            "-c:v", "libx264", "-preset", "ultrafast", "-qp", "0", "-pix_fmt", "yuv420p", "-c:a", "aac", str(still))
    flat = folder / "flat.mp4"
    _ffmpeg("-f", "lavfi", "-i", "testsrc2=size=640x360:rate=30:duration=2", "-f", "lavfi", "-i", "sine=duration=2",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(flat))
    return {"still": still, "flat": flat}


@pytest.fixture(autouse=True)
def cpu_encoder(monkeypatch):
    monkeypatch.setattr(ffstage, "pick_encoder", lambda requested: "libx264")


def _psnr(a: Path, b: Path, at: float, fps: int = 30) -> float:
    """PSNR of frame number round(at * fps) of both files (by index: seeking by time may land a frame apart)."""
    n = round(at * fps)
    pick = f"select=eq(n\\,{n})"
    out = subprocess.run(["ffmpeg", "-hide_banner", "-i", str(a), "-i", str(b), "-lavfi",
                          f"[0:v]{pick},setpts=N[x];[1:v]{pick},setpts=N[y];[x][y]psnr", "-frames:v", "1",
                          "-f", "null", "-"], capture_output=True, text=True).stderr
    value = re.search(r"average:(\S+)", out).group(1)
    return 100.0 if value == "inf" else float(value)


# --- parameters -----------------------------------------------------------------

@pytest.mark.parametrize("bad", [
    {}, {"blur": 2}, {"crop": {"width": 100}}, {"grade": {"contrast": 5}}, {"lut": "x.png"},
    {"reframe": {"keyframes": [{"t": 1, "yaw": 0}, {"t": 1, "yaw": 9}]}}, {"video": {"encoder": "prores"}},
])
def test_invalid_effects_are_rejected(tmp_path, bad):
    with pytest.raises(CliError) as exc:
        effects.normalize("c", {}, bad, tmp_path)
    assert exc.value.error_code == "spec_invalid"


def test_lut_is_fingerprinted_and_must_exist(tmp_path):
    with pytest.raises(CliError) as exc:
        effects.normalize("c", {}, {"lut": "none.cube"}, tmp_path)
    assert exc.value.error_code == "lut_missing"
    (tmp_path / "a.cube").write_text(_CUBE, encoding="utf-8")
    params = effects.normalize("c", {}, {"lut": {"path": "a.cube", "strength": 0.4}}, tmp_path)
    assert params["lut"]["path"] == str(tmp_path / "a.cube") and len(params["lut"]["sha256"]) == 64


def test_fixed_filter_order():
    params = effects.normalize("c", {}, {
        "sharpen": 0.5, "lut": None, "grade": {"contrast": 1.2, "temperature_k": 5000}, "denoise": 2,
        "scale": {"width": 1280}, "crop": {"width": 1600, "height": 900}, "stabilize": True,
        "reframe": {"h_fov": 90}}, Path("."))
    names = [part.split("=")[0].split("@")[0] for part in effects.graph(params).split(",") if "=" in part or part]
    order = [n for n in names if n in {"v360", "vidstabtransform", "crop", "scale", "hqdn3d", "lutyuv",
                                       "colortemperature", "cas"}]
    assert order == ["v360", "vidstabtransform", "crop", "scale", "hqdn3d", "lutyuv", "colortemperature", "cas"]
    assert "vidstabdetect" in effects.graph(params, stab_pass=1) and "crop" not in effects.graph(params, stab_pass=1)
    assert abs(effects.v_fov(90, 1920, 1080) - 58.7155) < 0.01


# --- rendering ------------------------------------------------------------------

def test_reframe_keyframes_move_the_view(media_files, tmp_path, engine):
    def render(name, spec):
        out = tmp_path / f"{name}.mp4"
        result = effects.render(media_files["still"], out, effects.normalize("c", {}, {"reframe": spec}, tmp_path))
        assert ("v360_vulkan" in result["filter_chain"]) == (engine == "gpu") and not result["warnings"]
        return out
    size = {"width": 320, "height": 180}
    moving = render("moving", {**size, "keyframes": [{"t": 0, "yaw": 0, "h_fov": 100},
                                                     {"t": 2, "yaw": 90, "pitch": 35, "roll": 10, "h_fov": 60}]})
    start = render("start", {**size, "yaw": 0, "h_fov": 100})
    end = render("end", {**size, "yaw": 90, "pitch": 35, "roll": 10, "h_fov": 60})
    middle = render("middle", {**size, "yaw": 45, "pitch": 17.5, "roll": 5, "h_fov": 80})
    assert _psnr(moving, start, 0) > 40 and _psnr(moving, end, 2.5) > 40
    assert _psnr(moving, middle, 1.0) > 40  # linear interpolation half-way
    assert _psnr(moving, end, 0) < 25 and _psnr(moving, start, 1.0) < 30  # it really moved
    info = json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(moving)],
                                     capture_output=True, text=True).stdout)
    assert {s["codec_type"] for s in info["streams"]} == {"video", "audio"}


def test_gpu_and_cpu_show_the_same_view(media_files, tmp_path, monkeypatch):
    if ffstage.vulkan_device() is None:
        pytest.skip("needs a GPU with Vulkan")
    params = effects.normalize("c", {}, {"reframe": {"width": 320, "height": 180, "yaw": 25, "pitch": -20, "roll": 15,
                                                     "h_fov": 80}}, tmp_path)
    # Soft, so that directions count and not v360's own grid, which is up to half a source pixel off.
    soft = tmp_path / "soft.mp4"
    _ffmpeg("-i", str(media_files["still"]), "-t", "0.2", "-vf", "gblur=sigma=6", "-c:v", "libx264", "-qp", "0", str(soft))
    effects.render(soft, tmp_path / "gpu.mp4", params)
    monkeypatch.setattr(ffstage, "vulkan_device", lambda: None)
    effects.render(soft, tmp_path / "cpu.mp4", params)
    turned = effects.normalize("c", {}, {"reframe": {**params["reframe"], "yaw": 27}}, tmp_path)
    effects.render(soft, tmp_path / "turned.mp4", turned)
    same, other = (_psnr(tmp_path / "cpu.mp4", tmp_path / f"{name}.mp4", 0) for name in ("gpu", "turned"))
    assert same > 40 and same > other + 10


@pytest.mark.parametrize("tags", [None, ("tv", "bt709", "bt709", "bt709"), ("tv", "bt2020nc", "bt2020", "smpte2084")])
def test_the_view_keeps_colours_and_their_tags(tmp_path, engine, tags):
    """Codes beyond white and saturated ones too: a panorama of one colour stays that colour."""
    codes, source, out = (1000, 850, 300), tmp_path / "one.mkv", tmp_path / "view.mp4"
    frame = b"".join(code.to_bytes(2, "little") * n for code, n in zip(codes, (1024 * 512, 512 * 256, 512 * 256)))
    (tmp_path / "one.yuv").write_bytes(frame * 3)
    label = "setparams=" + ":".join(f"{k}={v}" for k, v in zip(("range", "colorspace", "color_primaries", "color_trc"), tags or ("tv",)))
    _ffmpeg("-f", "rawvideo", "-pix_fmt", "yuv420p10le", "-s", "1024x512", "-r", "30", "-i", str(tmp_path / "one.yuv"),
            "-c:v", "libx265", "-x265-params", "lossless=1:log-level=error", "-vf", label, str(source))
    effects.render(source, out, effects.normalize("c", {}, {
        "reframe": {"width": 320, "height": 180, "yaw": 30}, "video": {"encoder": "libx265", "quality": 0}}, tmp_path))
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(out), "-frames:v", "1", "-f", "rawvideo", "-pix_fmt",
                          "yuv420p10le", "-"], capture_output=True, check=True).stdout
    shown = [int.from_bytes(raw[2 * at:2 * at + 2], "little") for at in (320 * 90 + 160, 320 * 180 + 160 * 45, 320 * 180 * 5 // 4 + 160 * 45)]
    assert all(abs(a - b) <= 2 for a, b in zip(shown, codes))
    keys = ("color_range", "color_space", "color_primaries", "color_transfer")
    before, after = (next(s for s in media.probe(p)["streams"] if s["codec_type"] == "video") for p in (source, out))
    assert [after.get(k) for k in keys[1:]] == [before.get(k) for k in keys[1:]] == list((tags or (None,) * 4)[1:])
    assert after.get("color_range", "tv") == "tv"


def test_a_failing_gpu_leaves_the_view_to_the_cpu(media_files, tmp_path, monkeypatch):
    monkeypatch.setattr(ffstage, "vulkan_device", lambda: "99")
    params = effects.normalize("c", {}, {"reframe": {"width": 320, "height": 180, "keyframes": [
        {"t": 0, "yaw": 0}, {"t": 2, "yaw": 90}]}}, tmp_path)
    result = effects.render(media_files["still"], tmp_path / "x.mp4", params)
    assert "v360@view" in result["filter_chain"] and "vulkan" not in result["filter_chain"]
    assert "GPU could not render" in result["warnings"][0] and result["video_frames"] == 90


def test_the_discrete_gpu_is_chosen(monkeypatch):
    listing = "[Vulkan @ 0a] GPU listing:\n[Vulkan @ 0a]     0: Intel(R) Xe (integrated) (0x46a6)\n"
    for text, code, expected in ((listing + "[Vulkan @ 0a]     1: NVIDIA (R) GPU (discrete) (0x2460)\n", 0, "1"),
                                 (listing, 0, "0"), ("[Vulkan @ 0a]     0: llvmpipe (software) (0x0)\n", 0, None),
                                 (listing, 1, None)):
        monkeypatch.setattr(ffstage.subprocess, "run", lambda c, **k: subprocess.CompletedProcess(c, code, "", text))
        assert ffstage.vulkan_device.__wrapped__() == expected


def test_reframe_refuses_a_flat_source(media_files, tmp_path):
    with pytest.raises(CliError) as exc:
        effects.render(media_files["flat"], tmp_path / "x.mp4", effects.normalize("c", {}, {"reframe": {}}, tmp_path))
    assert exc.value.error_code == "reframe_needs_equirect" and not (tmp_path / "x.mp4").exists()


def test_grade_lut_crop_scale_render_keeps_frames_and_audio(media_files, tmp_path):
    (tmp_path / "a.cube").write_text(_CUBE, encoding="utf-8")
    params = effects.normalize("c", {}, {"crop": {"width": 480, "height": 270}, "scale": {"width": 320},
                                         "denoise": 2, "grade": {"exposure_ev": 0.5, "saturation": 1.3},
                                         "lut": {"path": "a.cube", "strength": 0.5}, "sharpen": 0.3}, tmp_path)
    result = effects.render(media_files["flat"], tmp_path / "g.mp4", params)
    assert (result["width"], result["height"]) == (320, 180)
    assert result["video_frames"] == result["source_frames"] == 60
    assert result["sha256"] == media.sha256_file(tmp_path / "g.mp4")


# --- in plan / apply ------------------------------------------------------------

@pytest.fixture
def project(tmp_path, media_files, monkeypatch):
    from dji_studio_cli import studio
    monkeypatch.setattr(studio, "find_install", lambda: {"supported": True, "version": "test-only"})
    monkeypatch.setattr(desktop, "find_dji_window", lambda: None)
    monkeypatch.setattr(cli, "_close_test_studio", lambda *a: True)
    for path in media_files.values():
        shutil.copy2(path, tmp_path / path.name)
    spec = tmp_path / "fx.json"

    def write(clips):
        spec.write_text(json.dumps({"spec_version": 1, "output_dir": "out", "clips": clips}), encoding="utf-8")
        return spec
    return write


def _plan(spec, capsys):
    code = cli.main(["plan", str(spec), "--json"])
    return code, json.loads(capsys.readouterr().out)


def _apply(spec, approve, capsys):
    code = cli.main(["apply", str(spec), "--approve", approve, "--json"])
    return code, [json.loads(line) for line in capsys.readouterr().out.splitlines()]


def _stages(plan):
    return [(s["stage"], s["action"]) for s in plan["items"][0]["stages"]]


def test_three_stage_chain_reuses_what_did_not_change(project, capsys, monkeypatch, media_files, tmp_path):
    exports = []

    def fake_export(item):
        exports.append(item["output"])
        shutil.copy2(media_files["still"], item["output"])
        return {"job_id": "j", "status": "success", "input": item["export_input"], "output": item["output"],
                "verification": {"sha256": media.sha256_file(Path(item["output"]))}}, EXIT_OK
    from dji_studio_cli import studio
    monkeypatch.setattr(studio, "find_install", lambda: {"supported": True, "version": "test-only"})
    monkeypatch.setattr(workflow, "_run_export", fake_export)
    clip = {"id": "a", "source": "still.mp4", "dji": {"preset": "panorama"},
            "effects": {"reframe": {"width": 320, "height": 180, "yaw": 30}}, "audio": {"gain_db": 1}}
    spec = project([clip])
    _code, plan = _plan(spec, capsys)
    assert _stages(plan) == [("dji", "render"), ("effects", "render"), ("audio", "render")]
    code, events = _apply(spec, plan["plan_hash"], capsys)
    assert code == EXIT_OK and len(exports) == 1
    assert [(s["stage"], s["status"]) for s in events[0]["stages"]] == [("dji", "success"), ("effects", "success"),
                                                                        ("audio", "success")]
    assert json.loads(subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                                      "stream=width", "-of", "json", str(tmp_path / "out" / "a.mp4")],
                                     capture_output=True, text=True).stdout)["streams"][0]["width"] == 320

    # Only audio changed: the effects result is reused and Studio is not needed at all.
    spec = project([{**clip, "audio": {"gain_db": 2}}])
    _code, plan = _plan(spec, capsys)
    assert _stages(plan) == [("dji", "unused"), ("effects", "reuse"), ("audio", "render")]
    assert _apply(spec, plan["plan_hash"], capsys)[0] == EXIT_OK and len(exports) == 1

    # The view changed: the Studio export is reused, effects and audio run again.
    spec = project([{**clip, "effects": {"reframe": {"width": 320, "height": 180, "yaw": 60}}, "audio": {"gain_db": 2}}])
    _code, plan = _plan(spec, capsys)
    assert _stages(plan) == [("dji", "reuse"), ("effects", "render"), ("audio", "render")]
    assert plan["items"][0]["changes"] == [{"param": "effects.reframe.yaw", "from": 30.0, "to": 60.0}]
    assert _apply(spec, plan["plan_hash"], capsys)[0] == EXIT_OK and len(exports) == 1


def test_effects_only_clip_and_lut_edits_trigger_a_rerender(project, capsys, tmp_path):
    (tmp_path / "look.cube").write_text(_CUBE, encoding="utf-8")
    spec = project([{"id": "f", "source": "flat.mp4", "dji": False, "effects": {"lut": "look.cube"}}])
    _code, plan = _plan(spec, capsys)
    assert _stages(plan) == [("effects", "render")]
    assert _apply(spec, plan["plan_hash"], capsys)[0] == EXIT_OK
    assert _plan(spec, capsys)[1]["status"] == "noop"
    (tmp_path / "look.cube").write_text(_CUBE.replace("1 1 1", "1 0.9 0.8"), encoding="utf-8")
    _code, plan = _plan(spec, capsys)
    assert plan["items"][0]["action"] == "rerender"
    assert [c["param"] for c in plan["items"][0]["changes"]] == ["effects.lut.sha256"]


def test_reframe_blockers(project, capsys):
    spec = project([{"id": "f", "source": "flat.mp4", "dji": False, "effects": {"reframe": {}}},
                    {"id": "g", "source": "still.mp4", "dji": {"preset": "draft-video-4k60-high-sdr", "range": "0:1"},
                     "effects": {"reframe": {}}}])
    code, plan = _plan(spec, capsys)
    assert code == EXIT_INPUT
    assert [i["blockers"][0]["code"] for i in plan["items"]] == ["reframe_needs_equirect", "reframe_needs_panorama"]


def test_rotation_decomposition_round_trips():
    for angles in [(0, 0, 0), (90, 35, 10), (-150, -60, 170), (45, 89, -30)]:
        back = effects._angles(effects._rotation(*angles))
        assert all(abs(a - b) < 1e-6 for a, b in zip(angles, back))


def test_keyframe_commands_send_only_what_changes():
    def count(frames, **extra):
        reframe = effects.normalize("c", {}, {"reframe": {"width": 320, "height": 180, "keyframes": frames, **extra}},
                                    Path("."))["reframe"]
        return effects.keyframe_commands(reframe, 2.0, 30)
    pan = count([{"t": 0, "yaw": 0}, {"t": 2, "yaw": 90}])
    assert pan.count("[enter]") == 60 and "pitch" not in pan and "h_fov" not in pan
    zoom = count([{"t": 0, "h_fov": 100}, {"t": 2, "h_fov": 60}])
    assert zoom.count("h_fov") == zoom.count("v_fov") == 60 and "yaw" not in zoom
    assert count([{"t": 0, "yaw": 0}, {"t": 2, "yaw": 90}], update_hz=10).count("[enter]") == 20


def test_gpu_commands_are_absolute_and_come_right_before_the_view():
    params = effects.normalize("c", {}, {"reframe": {"width": 320, "height": 180, "keyframes": [
        {"t": 0, "yaw": 10}, {"t": 1, "yaw": 40, "pitch": 5}, {"t": 2, "yaw": 40, "pitch": 5}]}}, Path("."))
    lines = effects.keyframe_commands(params["reframe"], 2.0, 30, gpu=True).splitlines()
    assert len(lines) == 30  # nothing is sent while the view rests
    assert lines[-1].endswith("[enter] v360_vulkan@view yaw -40.000000, [enter] v360_vulkan@view pitch -5.000000;")
    steps = effects.graph(params, gpu_tags="range=tv").split(",")
    assert steps[steps.index("sendcmd=f=view.cmd") + 1].startswith("v360_vulkan@view")
