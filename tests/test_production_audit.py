"""Production-record regressions; never needs Studio or any existing project."""
import json
import subprocess
from pathlib import Path

import pytest

from dji_studio_cli import audio, cli, media, workflow
from dji_studio_cli.errors import EXIT_INPUT, EXIT_OK, EXIT_PARTIAL


def invoke(capsys, *argv):
    code = cli.main(list(argv))
    return code, [json.loads(line) for line in capsys.readouterr().out.splitlines()]


@pytest.fixture
def source(tmp_path):
    ffmpeg = media.find_tool("ffmpeg")
    if not ffmpeg or not media.find_tool("ffprobe"):
        pytest.skip("requires ffmpeg and ffprobe")
    path = tmp_path / "pattern.mp4"
    subprocess.run([ffmpeg, "-v", "error", "-nostdin", "-f", "lavfi", "-i",
                    "color=c=teal:s=64x48:r=30000/1001:d=1", "-f", "lavfi", "-i",
                    "anoisesrc=d=1:c=pink:r=48000:seed=9", "-c:v", "libx264",
                    "-c:a", "aac", "-shortest", str(path)], check=True)
    return path


def test_workflow_approval_and_frame_audit_then_source_denied(source, tmp_path, capsys, monkeypatch):
    spec = tmp_path / "spec.json"
    spec.write_text(json.dumps({"spec_version": 1, "output_dir": "out", "clips": [
        {"id": "c", "source": source.name, "dji": False, "audio": {"gain_db": -6}}],
        "timeline": {"items": [{"clip":"c","in":0,"out":0.51}], "video": {"encoder":"libx264"},
                     "output":"rough.mp4","xml":"rough.xml"}}))
    code, (before,) = invoke(capsys, "plan", str(spec), "--json")
    assert code == EXIT_OK and before["status"] == "ready"
    code, _ = invoke(capsys, "apply", str(spec), "--approve", before["spec_hash"], "--headless", "--json")
    assert code == EXIT_INPUT
    code, events = invoke(capsys, "apply", str(spec), "--approve", before["plan_hash"], "--headless", "--json")
    assert code == EXIT_OK, events
    event = next(event for event in events if event.get("type") == "timeline")
    cut, verify = event["cut"], event["verification"]
    assert cut["requested_seconds"] == 0.51 and cut["xml_sequence_frames"] == 15
    assert cut["pieces"][0]["requested_out"] == .51
    assert verify["video_frames"] == 15 and verify["duration_delta_seconds"] == pytest.approx(-.0095, abs=.001)
    assert verify["frame_duration_seconds"] == pytest.approx(.5005, abs=.001)
    code, (after,) = invoke(capsys, "plan", str(spec), "--json")
    assert after["status"] == "noop" and after["spec_hash"] == before["spec_hash"]
    assert after["plan_hash"] != before["plan_hash"]
    code, (found,) = invoke(capsys, "outputs", str(spec))
    assert code == EXIT_OK and found["timeline_timing"]["rendered"]["video_frames"] == 15
    def denied(path):
        raise PermissionError("test-only denial")
    monkeypatch.setattr(workflow, "_file_fingerprint", denied)
    code, (found,) = invoke(capsys, "outputs", str(spec), "--json")
    assert code == EXIT_PARTIAL and found["outputs"] == found["missing"] == found["cuts"] == []
    assert set(found["unverified"]) == {"c","timeline.output","timeline.xml"}
    assert found["unverified"]["c"]["reasons"][0]["code"] == "source_permission_denied"
    assert found["unverified"]["timeline.xml"]["reasons"] == [{"code":"timeline_input_unverified","clips":["c"]}]
    Path(found["unverified"]["timeline.output"]["recorded_output"]).unlink()
    _, (found,) = invoke(capsys, "outputs", str(spec), "--json")
    assert found["missing"] == ["timeline.output"]


@pytest.mark.parametrize("peak,should_warn", [(2.5, True),(0.0,True),(-0.1,False),(None,False)])
def test_full_clip_peak_warning_without_normalization(source, tmp_path, peak, should_warn, monkeypatch):
    monkeypatch.setattr(audio, "measure_output", lambda *_: {"integrated_lufs":-17.4, "true_peak_dbfs":peak})
    v = audio.render(source, tmp_path / "audio.mp4", audio.normalize("a", {}, {"gain_db": 0}))
    assert v["output_loudness_scope"] == "full_processed_clip"
    assert v["output_loudness"]["true_peak_dbfs"] == peak
    assert bool(v["warnings"]) is should_warn


def test_analyze_noise_is_not_speech_recognition(source, capsys):
    code, (found,) = invoke(capsys, "analyze", str(source), "--json")
    assert code == EXIT_OK and found["non_silent_segments"] == found["speech_segments"]
    assert found["non_silent_seconds"] == found["speech_seconds"] > 0
    assert "not_speech_recognition" in found["segment_method"]


def test_delivery_launcher_preview_then_verify_new_file(source, tmp_path):
    launcher = Path(__file__).resolve().parents[1] / "dji-studio.cmd"
    if not launcher.exists() or __import__("os").name != "nt":
        pytest.skip("Windows production launcher")
    output = tmp_path / "delivery" / "share.mp4"
    args = [str(launcher), "package", str(source), "-o", str(output), "--json"]
    def run(*extra):
        result = subprocess.run([*args, *extra], capture_output=True, encoding="utf-8")
        return result.returncode, json.loads(result.stdout)
    code, preview = run()
    assert code == EXIT_OK and preview["status"] == "preview" and not output.parent.exists()
    code, result = run("--apply")
    assert code == EXIT_OK, result
    assert result["status"] == "verified" and len(result["video_stream_sha256"]) == 64
    original_frames = int(next(s for s in media.probe(source, count_frames=True)["streams"]
                               if s["codec_type"] == "video")["nb_read_frames"])
    assert result["video_frames"] == original_frames and result["output_loudness_scope"] == "delivery_mix"
    before = media.sha256_file(output)
    code, err = run("--apply")
    assert code != EXIT_OK and err["error"]["code"] == "output_exists"
    assert before == media.sha256_file(output)


def test_delivery_replace_only_explicit_mix_and_refuse_mismatch(source, tmp_path, capsys):
    def noise(path, duration):
        subprocess.run([media.find_tool("ffmpeg"), "-v", "error", "-nostdin", "-f", "lavfi", "-i",
                        f"anoisesrc=d={duration}:c=white:r=48000:seed=7", str(path)], check=True)
    mix, short = tmp_path / "mix.wav", tmp_path / "short.wav"
    noise(mix, 1); noise(short, .5)
    output = tmp_path / "share.mp4"
    args = ["package", str(source), "--output", str(output), "--json", "--apply"]
    code, (err,) = invoke(capsys, *args, "--audio", str(short))
    assert code != EXIT_OK and err["error"]["code"] == "package_length_mismatch" and not output.exists()
    code, (done,) = invoke(capsys, *args, "--audio", str(mix))
    assert code == EXIT_OK and done["audio_mode"] == "replace"
    assert done["audio_channels"] == 1 and done["audio_codec"] == "aac-lc"


def test_delivery_no_overwrite_or_publish_on_hash_failure(source, tmp_path, monkeypatch, capsys):
    from dji_studio_cli import delivery
    before = media.sha256_file(source)
    code, (err,) = invoke(capsys, "package", str(source), "-o", str(source), "--apply", "--json")
    assert code != EXIT_OK and err["error"]["code"] == "package_output_path" and before == media.sha256_file(source)
    hashes = iter(["0" * 64, "1" * 64])
    monkeypatch.setattr(delivery, "_video_digest", lambda *args: next(hashes))
    out = tmp_path / "share.mp4"
    code, (err,) = invoke(capsys, "package", str(source), "-o", str(out), "--apply", "--json")
    assert code != EXIT_OK and err["error"]["code"] == "package_video_changed"
    assert not out.exists() and not list(tmp_path.glob(".dji-package-*"))



def test_doctor_keeps_native_gate_and_reports_hostless_tools(monkeypatch, capsys):
    from dji_studio_cli.errors import EXIT_UNSUPPORTED
    monkeypatch.setattr(cli.studio, "find_install", lambda: {"version": "1.2.46.36626", "supported": False})
    monkeypatch.setattr(cli, "find_dji_window", lambda: None)
    monkeypatch.setattr(cli.studio, "discover_drafts", lambda: [])
    monkeypatch.setattr(cli.studio, "environment_summary", lambda: {})
    monkeypatch.setattr(cli, "desktop_report", lambda: {"verified": True, "interactive": True})
    monkeypatch.setattr(cli.media, "tool_version", lambda _: "present")
    monkeypatch.setattr(cli, "IS_MAC", False)
    code, (report,) = invoke(capsys, "doctor", "--json")
    assert code == EXIT_UNSUPPORTED and report["status"] == "unsupported"
    assert not report["capabilities"]["native_studio"]["supported"]
    assert report["backend"]["verified"] is False
    assert report["capability_contract"]["backends"]["native"]["ready"] is False
    assert report["capabilities"]["ffmpeg"]["tools_available"]
    assert "package" in report["capabilities"]["ffmpeg"]["operations"]


def test_ffmpeg_policy_refuses_native_before_resolving(tmp_path, capsys, monkeypatch):
    from dji_studio_cli import studio, headless
    monkeypatch.setattr(studio, "read_draft", lambda *_: pytest.fail("draft accessed"))
    monkeypatch.setattr(studio, "find_install", lambda *_: pytest.fail("Studio installation probed"))
    monkeypatch.setattr(headless, "run_headless", lambda *_: pytest.fail("hidden desktop launched"))
    spec = tmp_path / "spec.json"
    spec.write_text(json.dumps({"spec_version": 1, "backend": "ffmpeg", "output_dir": "out",
        "defaults": {"audio": {"gain_db": 0}}, "clips": [
            {"id": "draft", "source": "my-draft"},
            {"id": "osv", "source": "raw.OSV"},
            {"id": "opted_in_native", "source": "ordinary.mp4", "dji": {"preset": "panorama"}}]}))
    code, (plan,) = invoke(capsys, "plan", str(spec), "--json")
    assert code == EXIT_INPUT and plan["backend"] == "ffmpeg"
    assert all(i["blockers"][0]["code"] == "backend_conflict" for i in plan["items"])
    code, events = invoke(capsys, "apply", str(spec), "--headless", "--approve", plan["plan_hash"], "--json")
    assert code == EXIT_INPUT and events[0]["error"]["code"] == "plan_blocked"
    assert not (tmp_path / "out").exists() and not (tmp_path / ".dji-studio-cli").exists()


@pytest.mark.parametrize("backend", ["auto", "native"])
def test_missing_worker_blocks_before_any_desktop_start(tmp_path, capsys, monkeypatch, backend):
    from dji_studio_cli import studio, headless
    from dji_studio_cli.errors import EXIT_UNSUPPORTED
    monkeypatch.setattr(studio, "find_install", lambda: {"supported": False, "version": "1.2.46.36626"})
    monkeypatch.setattr(headless, "run_headless", lambda *_: pytest.fail("hidden desktop launched"))
    monkeypatch.setattr(cli, "_close_test_studio", lambda *_: pytest.fail("Studio touched"))
    monkeypatch.setattr(workflow, "_file_duration", lambda *_: 5.0)
    (tmp_path / "raw.OSV").write_bytes(b"mock OSV")
    spec = tmp_path / "spec.json"
    spec.write_text(json.dumps({"spec_version": 1, "backend": backend, "output_dir": "out",
        "clips": [{"id": "a", "source": "raw.OSV", "dji": {"preset": "panorama"}}]}))
    code, (plan,) = invoke(capsys, "plan", str(spec), "--json")
    assert code == EXIT_INPUT and plan["items"][0]["blockers"][0]["code"] == "studio_missing"
    code, events = invoke(capsys, "apply", str(spec), "--headless", "--approve", plan["plan_hash"], "--json")
    assert code == EXIT_INPUT
    assert events[0]["error"]["code"] in {"plan_blocked", "studio_missing"}
    assert not (tmp_path / "out").exists()


def test_describe_never_reads_host_and_exposes_mcp(capsys, monkeypatch):
    from dji_studio_cli import studio, mcp_server
    monkeypatch.setattr(studio, "find_install", lambda *_: pytest.fail("Studio probed"))
    code, (d,) = invoke(capsys, "describe", "--json")
    assert code == EXIT_OK and d["studio_probed"] is False and d["selection"]["automatic_fallback"] is False
    assert d["backends"]["ffmpeg"]["truly_headless"] and not d["backends"]["native"]["truly_headless"]
    assert d["backends"]["native"]["detected_version"] is None
    assert mcp_server.build_cli_args("describe", {}) == ["describe", "--json"]
    assert mcp_server.build_cli_args("preview", {"spec": "--x", "loudness": True}) == [
        "preview", "--json", "--loudness", "--", "--x"]


def test_ffmpeg_preview_and_apply_loudness_scopes_via_launcher(tmp_path):
    ffmpeg = media.find_tool("ffmpeg")
    if not ffmpeg or not media.find_tool("ffprobe") or __import__("os").name != "nt":
        pytest.skip("needs Windows and ffmpeg")
    path = tmp_path / "noise.mp4"
    subprocess.run([ffmpeg, "-v", "error", "-nostdin", "-f", "lavfi", "-i",
                    "color=c=olive:s=64x48:r=30:d=4", "-f", "lavfi", "-i",
                    "anoisesrc=d=4:c=white:r=48000:seed=9",
                    "-af", "volume='if(lt(t,2),0.05,0.5)':eval=frame",
                    "-c:v", "libx264", "-c:a", "aac", "-shortest", str(path)], check=True)
    spec = tmp_path / "spec.json"
    spec.write_text(json.dumps({"spec_version":1, "backend":"ffmpeg", "output_dir":"out",
        "clips":[{"id":"c", "source":path.name, "audio":{"gain_db":-6}}],
        "timeline":{"items":[{"clip":"c","in":0,"out":1.5}], "video":{"encoder":"libx264"},
                    "output":"rough.mp4"}}))
    launcher = Path(__file__).resolve().parents[1] / "dji-studio.cmd"
    def run(cmd, *argv):
        result = subprocess.run([str(launcher), cmd, str(spec), "--json", *argv], capture_output=True, encoding="utf-8")
        return result.returncode, [json.loads(line) for line in result.stdout.splitlines()]
    code, (initial,) = run("preview", "--loudness")
    assert code == EXIT_OK and initial["status"] == "provisional" and initial["rendered"] is False
    assert initial["cut"]["pieces"][0]["basis"] == "source_before_processing"
    assert initial["final_timeline_loudness"] is None
    measure = initial["loudness"][0]
    assert measure["full_clip"]["integrated_lufs"] - measure["selected_segments"]["integrated_lufs"] > 10
    assert not (tmp_path / "out").exists() and not (tmp_path / ".dji-studio-cli").exists()
    code, (plan,) = run("plan")
    assert code == EXIT_OK and plan["execution_backends"] == ["ffmpeg"] and plan["truly_headless"]
    assert plan["items"][0]["dji"] is None and plan["items"][0]["stages"][0]["backend"] == "ffmpeg"
    code, events = run("apply", "--headless", "--approve", plan["plan_hash"])
    assert code == EXIT_OK and events[-1]["execution_backends"] == ["ffmpeg"]
    assert events[-1]["planned_backends"] == events[-1]["successful_backends"] == ["ffmpeg"]
    assert events[-1]["failed_items"] == events[-1]["unprocessed_items"] == []
    code, (outputs,) = run("outputs")
    assert code == EXIT_OK and outputs["clip_provenance"]["c"]["recorded_stage_evidence"][0]["backend"] == "ffmpeg"
    tv = next(e["verification"] for e in events if e.get("type") == "timeline")
    assert tv["video_frames"] == 45 and tv["output_loudness_scope"] == "rendered_rough_cut"
    code, (after,) = run("preview", "--loudness")
    assert code == EXIT_OK and after["status"] == "ready"
    assert after["cut"]["pieces"][0]["basis"] == "processed_clip"
    assert after["final_timeline_loudness"]["scope"] == "rendered_rough_cut"
    assert after["loudness"][0]["selected_segments"]["integrated_lufs"] < measure["selected_segments"]["integrated_lufs"] - 4
    assert after["final_timeline_loudness"]["integrated_lufs"] == tv["output_loudness"]["integrated_lufs"]
