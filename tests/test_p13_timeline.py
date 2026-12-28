"""P13: analysis and the rough-cut timeline (render + FCP7 XML) in plan/apply."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from dji_studio_cli import analysis, cli, ffstage, timeline, workflow
from dji_studio_cli.errors import EXIT_INPUT, EXIT_OK
from dji_studio_cli.host import desktop

pytestmark = pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="needs ffmpeg")

# Tone with two silent gaps: 1.0-2.0 s and 3.5-4.5 s of a 6 s clip.
_GAPS = "between(t,1,2)+between(t,3.5,4.5)"


def _make(path: Path, rate: int, gaps: bool = True, seconds: int = 6) -> Path:
    tone = f"sine=frequency=330:duration={seconds}"
    if gaps:
        tone += f",volume=enable='{_GAPS}':volume=0"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=size=320x180:rate={rate}:duration={seconds}",
                    "-f", "lavfi", "-i", tone, "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-shortest", str(path)], check=True)
    return path


@pytest.fixture(scope="module")
def media_files(tmp_path_factory):
    folder = tmp_path_factory.mktemp("tl")
    return {"talk": _make(folder / "talk.mp4", 30), "b60": _make(folder / "b60.mp4", 60, gaps=False, seconds=3)}


@pytest.fixture
def project(tmp_path, media_files, monkeypatch):
    monkeypatch.setattr(desktop, "find_dji_window", lambda: None)
    monkeypatch.setattr(cli, "_close_test_studio", lambda *a: True)
    monkeypatch.setattr(ffstage, "pick_encoder", lambda requested: "libx264")  # fast and GPU-independent
    for name, path in media_files.items():
        shutil.copy2(path, tmp_path / path.name)
    spec = tmp_path / "cut.json"

    def write(tl, clips=None):
        spec.write_text(json.dumps({
            "spec_version": 1, "output_dir": "out", "defaults": {"dji": False, "audio": {"gain_db": 0}},
            "clips": clips or [{"id": "talk", "source": "talk.mp4"}, {"id": "b60", "source": "b60.mp4"}],
            "timeline": tl}), encoding="utf-8")
        return spec
    return write


def _plan(spec, capsys):
    code = cli.main(["plan", str(spec), "--json"])
    return code, json.loads(capsys.readouterr().out)


def _apply(spec, approve, capsys):
    code = cli.main(["apply", str(spec), "--approve", approve, "--json"])
    return code, [json.loads(line) for line in capsys.readouterr().out.splitlines()]


def test_keep_segments_pads_merges_snaps_and_drops_short_bits():
    rule = {"noise_db": -35, "min_silence_s": 0.5, "pad_s": 0.1, "min_keep_s": 0.3}
    kept = analysis.keep_segments(0, 6, [[1.0, 2.0], [2.15, 2.9], [3.5, 4.5]], rule, 30)
    # 2.0-2.15 padded to 1.9-2.25 (0.35 s >= min_keep) is kept; 2.25 snaps to frame 68.
    assert kept == [[0.0, 1.1], [1.9, 2.266667], [2.8, 3.6], [4.4, 6.0]]
    assert analysis.keep_segments(0, 6, [[0.0, 6.0]], rule, 30) == []


def test_analyze_command_reports_speech(media_files, capsys):
    assert cli.main(["analyze", str(media_files["talk"]), "--json", "--pad", "0"]) == EXIT_OK
    report = json.loads(capsys.readouterr().out)
    assert report["fps"] == 30 and report["has_audio"]
    starts = [round(s, 1) for s, _e in report["silences"]]
    assert starts == [1.0, 3.5]
    assert len(report["speech_segments"]) == 3 and 3.8 <= report["speech_seconds"] <= 4.2


@pytest.mark.parametrize("bad", [
    {}, {"output": "a.mov"}, {"output": "a.mp4", "items": [{"clip": "nope"}]},
    {"output": "a.mp4", "items": [{"clip": "talk", "in": 3, "out": 2}]},
    {"output": "a.mp4", "video": {"encoder": "prores"}}, {"output": "a.mp4", "remove_silence": {"pad": 1}},
])
def test_invalid_timelines_are_rejected(project, capsys, bad):
    code, plan = _plan(project(bad), capsys)
    assert code == EXIT_INPUT and plan["error"]["code"] == "spec_invalid"


def _xml_audio(*channels):
    """Audio tracks of an XML with a one-second piece per channel count (0: no audio)."""
    files = {f"{i}.mp4": {"duration": 1.0, "fps": 30, "width": 320, "height": 180, "has_audio": bool(n),
                          "audio_channels": n or None, "audio_sample_rate": 48000 if n else None}
             for i, n in enumerate(channels)}
    cut = {"fps": 30, "width": 320, "height": 180, "files": files,
           "pieces": [{"file": f, "segments": [[0.0, 1.0]]} for f in files]}
    root = ET.fromstring(timeline.build_xml({"name": "t"}, cut).split(b"\n", 2)[2])
    ids = [e.get("id") for e in root.iter("clipitem")]
    assert len(ids) == len(set(ids))
    # Every link names a clip that sits where the link says it does.
    for link in root.iter("link"):
        kind, number, index = (link.findtext(k) for k in ("mediatype", "trackindex", "clipindex"))
        track = root.findall(f"sequence/media/{kind}/track")[int(number) - 1]
        assert track.findall("clipitem")[int(index) - 1].get("id") == link.findtext("linkclipref")
    return root.findall("sequence/media/audio/track")


def test_xml_keeps_both_channels_of_stereo_clips():
    # One clipitem per clip made Premiere import the left channel only, as mono.
    left, right = _xml_audio(2, 0, 1, 2)
    source = lambda track: [(i.get("premiereChannelType"), i.findtext("start"), i.findtext("sourcetrack/trackindex"))
                            for i in track.findall("clipitem")]
    assert source(left) == [("stereo", "0", "1"), ("mono", "60", "1"), ("stereo", "90", "1")]
    assert source(right) == [("stereo", "0", "2"), ("stereo", "90", "2")]
    assert [t.findtext("outputchannelindex") for t in (left, right)] == ["1", "2"]
    assert {t.get("premiereTrackType") for t in (left, right)} == {"Stereo"}


def test_xml_of_mono_clips_has_one_plain_track():
    track, = _xml_audio(1, 1)
    assert not track.attrib and len(track.findall("clipitem")) == 2


def test_rough_cut_render_and_xml(project, capsys, tmp_path):
    spec = project({"name": "粗剪", "output": "rough.mp4", "xml": "rough.xml",
                    "remove_silence": {"pad_s": 0, "min_silence_s": 0.5},
                    "items": ["talk", {"clip": "b60", "in": 0.5, "out": 2.5, "remove_silence": False}]})
    code, plan = _plan(spec, capsys)
    assert code == EXIT_OK and plan["timeline"]["action"] == "create" and plan["timeline"]["cut"] is None
    code, events = _apply(spec, plan["plan_hash"], capsys)
    assert code == EXIT_OK and events[-1]["succeeded"] == 3
    tl = events[-2]
    assert tl["type"] == "timeline" and tl["status"] == "success"
    cut = tl["cut"]
    assert cut["fps"] == 30 and [len(p["segments"]) for p in cut["pieces"]] == [3, 1]
    assert 5.8 <= cut["output_seconds"] <= 6.2  # ~4 s of tone + 2 s of b60
    info = analysis.describe(tmp_path / "out" / "rough.mp4")
    assert abs(info["duration"] - cut["output_seconds"]) < 0.1 and info["fps"] == 30
    assert tl["verification"]["video_frames"] == tl["verification"]["expected_frames"]
    # The rendered cut has (almost) no silence left.
    silent = analysis.silences(tmp_path / "out" / "rough.mp4", -35, 0.3)
    assert sum(e - s for s, e in silent) < 0.3

    root = ET.parse(tmp_path / "out" / "rough.xml").getroot()
    assert root.tag == "xmeml" and root.find("sequence/name").text == "粗剪"
    video_items = root.findall("sequence/media/video/track/clipitem")
    audio_items = root.findall("sequence/media/audio/track/clipitem")
    assert len(video_items) == len(audio_items) == 4
    ends = [int(i.find("end").text) for i in video_items]
    starts = [int(i.find("start").text) for i in video_items]
    assert starts[1:] == ends[:-1] and int(root.find("sequence/duration").text) == ends[-1]
    assert video_items[0].find("file/pathurl").text.startswith("file://localhost/")
    assert video_items[3].find("in").text == "15"  # b60 from 0.5 s on the 30 fps sequence

    _code, again = _plan(spec, capsys)
    assert again["status"] == "noop" and again["timeline"]["action"] == "skip"


def test_changing_the_cut_rerenders_only_the_timeline(project, capsys, tmp_path):
    spec = project({"xml": "cut.xml", "items": [{"clip": "talk", "out": 3}]})
    _code, plan = _plan(spec, capsys)
    assert _apply(spec, plan["plan_hash"], capsys)[0] == EXIT_OK
    spec = project({"xml": "cut.xml", "items": [{"clip": "talk", "out": 4}]})
    _code, plan = _plan(spec, capsys)
    assert [i["action"] for i in plan["items"]] == ["skip", "skip"]
    step = plan["timeline"]
    assert step["action"] == "rerender" and step["xml"].endswith("cut.v2.xml")
    assert step["cut"]["output_seconds"] == 4.0  # clips are ready: the cut is shown before approval
    assert step["changes"] == [{"param": "timeline.items", "from": step["changes"][0]["from"], "to": step["changes"][0]["to"]}]
    code, events = _apply(spec, plan["plan_hash"], capsys)
    assert code == EXIT_OK and (tmp_path / "out" / "cut.xml").exists() and (tmp_path / "out" / "cut.v2.xml").exists()


def _outputs(spec, capsys):
    code = cli.main(["outputs", str(spec)])
    out = capsys.readouterr().out
    assert len(out.splitlines()) == 1  # one JSON document, so 'adobe pr import --files -' can read it
    return code, json.loads(out)


def test_outputs_lists_current_files_for_other_clis(project, capsys, tmp_path):
    from dji_studio_cli.errors import EXIT_PARTIAL
    spec = project({"output": "rough.mp4", "xml": "rough.xml", "items": [{"clip": "talk", "out": 3}, "b60"]})
    code, before = _outputs(spec, capsys)
    assert code == EXIT_PARTIAL and before["status"] == "incomplete" and before["outputs"] == []
    assert before["missing"] == ["talk", "b60", "timeline.output", "timeline.xml"]

    _code, plan = _plan(spec, capsys)
    code, events = _apply(spec, plan["plan_hash"], capsys)
    out = tmp_path / "out"
    expected = [str(out / "talk.mp4"), str(out / "b60.mp4"), str(out / "rough.mp4")]
    assert code == EXIT_OK
    assert [str(Path(p)) for p in events[-1]["outputs"]] == expected
    assert [str(Path(p)) for p in events[-1]["xml"]] == [str(out / "rough.xml")]

    code, after = _outputs(spec, capsys)
    assert code == EXIT_OK and after["complete"] and after["status"] == "complete"
    assert [str(Path(p)) for p in after["outputs"]] == expected and all(Path(p).is_absolute() for p in after["outputs"])
    assert set(after["clips"]) == {"talk", "b60"} and after["timeline"]["xml"] == after["xml"][0]
    # The cut list for 'adobe pr assemble --cuts -': talk 0-3 s then all of b60 (3 s).
    assert [(Path(c["file"]).name, c["in"], c["out"]) for c in after["cuts"]] == [("talk.mp4", 0.0, 3.0), ("b60.mp4", 0.0, 3.0)]
    assert before["cuts"] == []

    # A changed cut: the old rough cut is no longer current, the clips still are.
    spec = project({"output": "rough.mp4", "xml": "rough.xml", "items": [{"clip": "talk", "out": 2}, "b60"]})
    code, stale = _outputs(spec, capsys)
    assert code == EXIT_PARTIAL and stale["missing"] == ["timeline.output", "timeline.xml"]
    assert [str(Path(p)) for p in stale["outputs"]] == expected[:2] and stale["xml"] == [] and stale["cuts"] == []


def test_outputs_does_not_offer_a_damaged_clip(project, capsys, tmp_path):
    from dji_studio_cli.errors import EXIT_PARTIAL
    spec = project({"output": "rough.mp4", "items": [{"clip": "talk", "out": 3}]})
    _code, plan = _plan(spec, capsys)
    assert _apply(spec, plan["plan_hash"], capsys)[0] == EXIT_OK
    clip = tmp_path / "out" / "talk.mp4"
    clip.write_bytes(clip.read_bytes()[:-1000])
    code, found = _outputs(spec, capsys)
    assert code == EXIT_PARTIAL and found["missing"] == ["talk"]
    assert "talk" not in found["clips"] and found["cuts"] == []


def test_xml_follows_a_clip_rendered_again_under_a_new_name(project, capsys, tmp_path):
    spec = project({"xml": "cut.xml", "items": [{"clip": "talk", "out": 3}, "b60"]})
    _code, plan = _plan(spec, capsys)
    assert _apply(spec, plan["plan_hash"], capsys)[0] == EXIT_OK
    out = tmp_path / "out"
    (out / "talk.mp4").unlink()
    _code, plan = _plan(spec, capsys)
    assert plan["items"][0]["output"].endswith("talk.v2.mp4")
    assert plan["timeline"]["action"] == "rerender" and plan["timeline"]["reason"] == "clip_files_changed"
    assert _apply(spec, plan["plan_hash"], capsys)[0] == EXIT_OK
    urls = [e.text for e in ET.parse(out / "cut.v2.xml").iter("pathurl")]
    assert [u.rsplit("/", 1)[1] for u in urls] == ["talk.v2.mp4", "b60.mp4"]
    assert _plan(spec, capsys)[1]["status"] == "noop"
    code, found = _outputs(spec, capsys)
    assert code == EXIT_OK and found["xml"] == [str(out / "cut.v2.xml")]


@pytest.mark.skipif(os.name != "nt", reason="needs directory junctions")
def test_renamed_project_with_a_junction_at_the_old_name_is_unchanged(tmp_path, media_files, monkeypatch, capsys):
    import _winapi
    monkeypatch.setattr(desktop, "find_dji_window", lambda: None)
    monkeypatch.setattr(cli, "_close_test_studio", lambda *a: True)
    monkeypatch.setattr(ffstage, "pick_encoder", lambda requested: "libx264")
    old, new = tmp_path / "old name", tmp_path / "new-name"
    old.mkdir()
    shutil.copy2(media_files["b60"], old / "b60.mp4")
    (old / "a.cube").write_text("LUT_3D_SIZE 2\n" + "0.5 0.5 0.5\n" * 8, encoding="utf-8")

    def write(folder, gain=1):
        (folder / "cut.json").write_text(json.dumps({
            "spec_version": 1, "output_dir": "out",
            "clips": [{"id": "b60", "source": "b60.mp4", "dji": False, "effects": {"lut": "a.cube"}, "audio": {"gain_db": gain}}],
            "timeline": {"output": "rough.mp4", "xml": "rough.xml", "items": [{"clip": "b60", "out": 2}]}}), encoding="utf-8")
        return folder / "cut.json"
    spec = write(old)
    assert _apply(spec, _plan(spec, capsys)[1]["plan_hash"], capsys)[0] == EXIT_OK
    recorded = workflow.state_path(spec).read_bytes()
    old.rename(new)
    _winapi.CreateJunction(str(new), str(old))
    try:
        for folder in (new, old):
            assert _plan(folder / "cut.json", capsys)[1]["status"] == "noop"
        found = _outputs(new / "cut.json", capsys)[1]
        assert found["complete"] and all(Path(p).is_relative_to(new) for p in found["outputs"] + found["xml"])
        assert workflow.state_path(new / "cut.json").read_bytes() == recorded  # planning never writes

        # A real change shows as just that, and still reuses the finished effects stage.
        plan = _plan(write(new, gain=2), capsys)[1]
        assert plan["items"][0]["changes"] == [{"param": "audio.gain_db", "from": 1.0, "to": 2.0}]
        assert [(s["stage"], s["action"]) for s in plan["items"][0]["stages"]] == [("effects", "reuse"), ("audio", "render")]
        assert _apply(new / "cut.json", plan["plan_hash"], capsys)[0] == EXIT_OK
        assert _plan(new / "cut.json", capsys)[1]["status"] == "noop"

        # A source that was replaced is not taken for the recorded one.
        with open(new / "b60.mp4", "ab") as handle:
            handle.write(b"\0" * 8)
        assert _plan(new / "cut.json", capsys)[1]["items"][0]["action"] == "rerender"
    finally:
        os.rmdir(old)  # the junction only


def test_xml_paths_match_whatever_the_escaping_or_case(tmp_path):
    xml = tmp_path / "a.xml"
    root, media, other = ("C%3a/", "c:\\成片\\a b.mp4", "c:\\other.mp4") if os.name == "nt" else ("", "/成片/a b.mp4", "/other.mp4")
    xml.write_text(f"<x><pathurl>file://localhost/{root}%E6%88%90%E7%89%87/A%20b.mp4</pathurl></x>", encoding="utf-8")
    assert timeline.xml_references_only(str(xml), [media, other])
    assert not timeline.xml_references_only(str(xml), [other])
    xml.write_text("<x>", encoding="utf-8")
    assert not timeline.xml_references_only(str(xml), [])


def test_timeline_is_blocked_by_a_blocked_clip_and_by_foreign_files(project, capsys, tmp_path):
    spec = project({"xml": "x.xml"}, clips=[{"id": "talk", "source": "missing.mp4"}])
    _code, plan = _plan(spec, capsys)
    assert plan["timeline"]["blockers"][0]["code"] == "timeline_clip_blocked"
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "x.xml").write_text("mine", encoding="utf-8")
    spec = project({"xml": "x.xml"})
    _code, plan = _plan(spec, capsys)
    assert plan["status"] == "blocked" and plan["timeline"]["blockers"][0]["code"] == "output_exists"
    assert (tmp_path / "out" / "x.xml").read_text(encoding="utf-8") == "mine"


def test_spec_without_timeline_keeps_its_plan_hash(project, capsys, tmp_path):
    spec = tmp_path / "plain.json"
    spec.write_text(json.dumps({"spec_version": 1, "output_dir": "o", "clips": [
        {"id": "talk", "source": "talk.mp4", "dji": False, "audio": {}}]}), encoding="utf-8")
    plan = workflow.build_plan(spec)
    assert "timeline" not in plan


def test_all_silent_pieces_are_dropped_and_an_empty_cut_is_blocked(project, capsys, tmp_path, media_files):
    spec = project({"xml": "a.xml", "remove_silence": {"pad_s": 0},
                    "items": [{"clip": "talk", "in": 1.1, "out": 1.9}, {"clip": "talk", "in": 0, "out": 1}]})
    _code, plan = _plan(spec, capsys)
    assert _apply(spec, plan["plan_hash"], capsys)[0] == EXIT_OK
    _code, plan = _plan(project({"xml": "b.xml", "remove_silence": {"pad_s": 0},
                                 "items": [{"clip": "talk", "in": 1.1, "out": 1.9}]}), capsys)
    assert plan["timeline"]["action"] == "blocked" and plan["timeline"]["blockers"][0]["code"] == "timeline_empty"
    state = json.loads(workflow.state_path(spec).read_text(encoding="utf-8"))
    assert state["timeline"]["cut"]["dropped"][0]["reason"] == "all silent"


def test_mcp_analyze_mapping():
    from dji_studio_cli import mcp_server
    assert mcp_server.build_cli_args("analyze", {"input": "-x.mp4", "noise_db": -40, "scenes": True}) == [
        "analyze", "--json", "--noise-db=-40", "--scenes", "--", "-x.mp4"]
    assert mcp_server.TOOL_BY_NAME["analyze"].annotations["readOnlyHint"] is True
