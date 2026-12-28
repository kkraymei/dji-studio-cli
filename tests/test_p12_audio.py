"""P12: the ffmpeg audio stage and its place in plan/apply."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from dji_studio_cli import audio, cli, headless, media, studio, workflow
from dji_studio_cli.errors import EXIT_INPUT, EXIT_OK, EXIT_UNSUPPORTED
from dji_studio_cli.models import DraftInfo
from dji_studio_cli.host import desktop

pytestmark = pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="needs ffmpeg")


def _make(path: Path, audio_stream: bool = True, seconds: int = 4) -> Path:
    command = ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=size=320x180:rate=30:duration={seconds}"]
    if audio_stream:
        command += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds},volume=-28dB"]
    command += ["-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p"]
    command += ["-c:a", "aac", "-shortest"] if audio_stream else []
    subprocess.run(command + [str(path)], check=True)
    return path


@pytest.fixture(scope="module")
def clips(tmp_path_factory):
    folder = tmp_path_factory.mktemp("media")
    return {"talk": _make(folder / "talk.mp4"), "mute": _make(folder / "mute.mp4", audio_stream=False)}


@pytest.fixture
def project(tmp_path, clips, monkeypatch):
    monkeypatch.setattr(studio, "find_install", lambda: {"supported": True, "version": "test-only"})
    monkeypatch.setattr(desktop, "find_dji_window", lambda: None)
    monkeypatch.setattr(cli, "_close_test_studio", lambda *a: True)
    for name, path in clips.items():
        shutil.copy2(path, tmp_path / f"{name}.mp4")
    spec = tmp_path / "audio.json"

    def write(clip_list, defaults=None):
        spec.write_text(json.dumps({"spec_version": 1, "output_dir": "out", "defaults": defaults or {},
                                    "clips": clip_list}, ensure_ascii=False), encoding="utf-8")
        return spec
    return write


def _plan(spec, capsys):
    code = cli.main(["plan", str(spec), "--json"])
    return code, json.loads(capsys.readouterr().out)


def _apply(spec, approve, capsys, *extra):
    code = cli.main(["apply", str(spec), "--approve", approve, "--json", *extra])
    return code, [json.loads(line) for line in capsys.readouterr().out.splitlines()]


# --- parameters -----------------------------------------------------------------

def test_defaults_and_fixed_filter_order():
    params = audio.normalize("c", {"gain_db": 2}, {"highpass_hz": 80, "denoise_db": 12, "compressor": {}, "loudness": {}})
    assert params["loudness"] == {"integrated_lufs": -16.0, "true_peak_db": -1.5, "lra": 11.0}
    assert params["compressor"]["ratio"] == 3.0 and params["bitrate_kbps"] == 256.0
    chain = audio.filter_chain(params)
    names = [part.split("=")[0] for part in chain.split(",")]
    assert names == ["highpass", "afftdn", "acompressor", "volume", "loudnorm", "aresample"]


@pytest.mark.parametrize("bad", [
    {"gain": 3}, {"gain_db": 40}, {"highpass_hz": 500, "lowpass_hz": 400}, {"loudness": {"I": -16}},
    {"compressor": {"ratio": 0.5}}, {"denoise_db": True},
])
def test_invalid_audio_parameters_are_rejected(project, capsys, bad):
    code, plan = _plan(project([{"id": "a", "source": "talk.mp4", "dji": False, "audio": bad}]), capsys)
    assert code == EXIT_INPUT and plan["error"]["code"] == "spec_invalid"


def test_a_clip_needs_a_stage(project, capsys):
    code, plan = _plan(project([{"id": "a", "source": "talk.mp4", "dji": False}]), capsys)
    assert code == EXIT_INPUT and "no stage" in plan["error"]["message"]


def test_audio_only_blockers(project, capsys, monkeypatch, tmp_path):
    (tmp_path / "x.OSV").write_bytes(b"osv")
    monkeypatch.setattr(studio, "read_draft", lambda value: pytest.fail("draft read"))
    spec = project([{"id": "osv", "source": "x.OSV"}, {"id": "mute", "source": "mute.mp4"}, {"id": "d", "source": "7"}],
                   defaults={"dji": False, "audio": {"gain_db": 1}})
    _code, plan = _plan(spec, capsys)
    assert [i["blockers"][0]["code"] for i in plan["items"]] == ["osv_needs_dji", "source_has_no_audio", "draft_needs_dji"]


# --- rendering ------------------------------------------------------------------

def test_render_normalises_loudness_and_copies_video(clips, tmp_path):
    params = audio.normalize("c", {}, {"highpass_hz": 80, "loudness": {"integrated_lufs": -16}})
    out = tmp_path / "o.mp4"
    result = audio.render(clips["talk"], out, params)
    assert result["source_loudness"]["integrated_lufs"] < -25
    assert abs(result["output_loudness"]["integrated_lufs"] + 16) <= 1 and result["loudness_within_tolerance"]
    assert result["video_frames"] == "120" and result["sha256"] == media.sha256_file(out)
    assert result["filter_chain"].endswith(",atrim=duration=4.000000")
    assert not list(tmp_path.glob("*.partial-*"))
    with pytest.raises(audio.CliError) as exc:
        audio.render(clips["talk"], out, params)
    assert exc.value.error_code == "output_exists"


def test_audio_only_apply_runs_without_studio_even_when_gui_is_forbidden(project, capsys, monkeypatch):
    monkeypatch.setenv(cli.FORBID_GUI_ENV, "1")
    monkeypatch.delenv(headless.CHILD_ENV, raising=False)
    monkeypatch.setattr(workflow, "_run_export", lambda item: pytest.fail("Studio export started"))
    spec = project([{"id": "a", "source": "talk.mp4", "dji": False, "audio": {"loudness": {}}}])
    _code, plan = _plan(spec, capsys)
    assert plan["items"][0]["stages"] == [{"stage": "audio", "action": "render", "output": plan["items"][0]["output"], "backend": "ffmpeg"}]
    code, events = _apply(spec, plan["plan_hash"], capsys)
    assert code == EXIT_OK and events[0]["stage"] == "audio" and events[0]["backend"] == "ffmpeg-audio"
    assert events[-1]["succeeded"] == 1

    spec = project([{"id": "a", "source": "talk.mp4", "dji": False, "audio": {"loudness": {"integrated_lufs": -20}}}])
    _code, changed = _plan(spec, capsys)
    item = changed["items"][0]
    assert item["action"] == "rerender" and item["output"].endswith("a.v2.mp4")
    assert item["changes"] == [{"param": "audio.loudness.integrated_lufs", "from": -16.0, "to": -20.0}]
    code, events = _apply(spec, changed["plan_hash"], capsys)
    assert code == EXIT_OK and abs(events[0]["verification"]["output_loudness"]["integrated_lufs"] + 20) <= 1


@pytest.fixture
def fake_studio(monkeypatch, clips):
    calls = []

    def export(item):
        calls.append(dict(item))
        shutil.copy2(clips["talk"], item["output"])
        return {"job_id": "j", "status": "success", "input": item["export_input"], "output": item["output"],
                "verification": {"sha256": media.sha256_file(Path(item["output"]))}}, EXIT_OK
    from dji_studio_cli import studio
    monkeypatch.setattr(studio, "find_install", lambda: {"supported": True, "version": "test-only"})
    monkeypatch.setattr(workflow, "_run_export", export)
    return calls


def test_dji_then_audio_caches_the_studio_export(project, capsys, fake_studio, tmp_path):
    spec = project([{"id": "a", "source": "talk.mp4", "dji": {"range": "0:3"}, "audio": {"gain_db": 3}}])
    _code, plan = _plan(spec, capsys)
    stages = plan["items"][0]["stages"]
    assert [(s["stage"], s["action"]) for s in stages] == [("dji", "render"), ("audio", "render")]
    assert "\\.stages\\a\\dji-" in stages[0]["output"] or "/.stages/a/dji-" in stages[0]["output"]
    code, events = _apply(spec, plan["plan_hash"], capsys)
    assert code == EXIT_OK and len(fake_studio) == 1 and fake_studio[0]["output"] == stages[0]["output"]
    assert events[0]["stage"] == "audio" and (tmp_path / "out" / "a.mp4").exists()
    assert [(s["stage"], s["status"]) for s in events[0]["stages"]] == [("dji", "success"), ("audio", "success")]

    # Only the audio changed: Studio is not run again.
    spec = project([{"id": "a", "source": "talk.mp4", "dji": {"range": "0:3"}, "audio": {"gain_db": 5}}])
    _code, plan = _plan(spec, capsys)
    assert [(s["stage"], s["action"]) for s in plan["items"][0]["stages"]] == [("dji", "reuse"), ("audio", "render")]
    code, events = _apply(spec, plan["plan_hash"], capsys)
    assert code == EXIT_OK and len(fake_studio) == 1 and (tmp_path / "out" / "a.v2.mp4").exists()
    assert events[0]["stages"][0]["status"] == "reused"

    # The Studio parameters changed: both stages run.
    spec = project([{"id": "a", "source": "talk.mp4", "dji": {"range": "0:2"}, "audio": {"gain_db": 5}}])
    _code, plan = _plan(spec, capsys)
    assert plan["items"][0]["stages"][0]["action"] == "render"
    assert _apply(spec, plan["plan_hash"], capsys)[0] == EXIT_OK and len(fake_studio) == 2


def test_studio_stage_still_needs_headless_when_gui_is_forbidden(project, capsys, fake_studio, monkeypatch):
    monkeypatch.setenv(cli.FORBID_GUI_ENV, "1")
    monkeypatch.delenv(headless.CHILD_ENV, raising=False)
    spec = project([{"id": "a", "source": "talk.mp4", "audio": {"gain_db": 1}}])
    _code, plan = _plan(spec, capsys)
    code, events = _apply(spec, plan["plan_hash"], capsys)
    assert code == EXIT_UNSUPPORTED and events[0]["error"]["code"] == "gui_forbidden" and not fake_studio


def test_interrupted_publish_is_reconciled_by_hash(project, capsys, tmp_path):
    spec = project([{"id": "a", "source": "talk.mp4", "dji": False, "audio": {"gain_db": 2}}])
    _code, plan = _plan(spec, capsys)
    assert _apply(spec, plan["plan_hash"], capsys)[0] == EXIT_OK
    path = workflow.state_path(spec)
    state = json.loads(path.read_text(encoding="utf-8"))
    done = state["clips"]["a"]
    # As if the process died after the rename but before recording success.
    state["clips"]["a"] = {"pending": {"params_hash": done["params_hash"], "output": done["output"], "action": "create",
                                       "reason": "new", "version": 1, "audio_sha256": done["sha256"]}}
    path.write_text(json.dumps(state), encoding="utf-8")
    _code, plan = _plan(spec, capsys)
    assert plan["items"][0]["resume"] is True
    code, events = _apply(spec, plan["plan_hash"], capsys)
    assert code == EXIT_OK and events[0]["verification"]["reconciled"] is True
    assert json.loads(path.read_text(encoding="utf-8"))["clips"]["a"]["sha256"] == done["sha256"]
