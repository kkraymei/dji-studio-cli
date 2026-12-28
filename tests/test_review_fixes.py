"""Regressions found in the 2026-12-22 review of the P10-P18 additions."""
from __future__ import annotations

import codecs
import io
import xml.etree.ElementTree as ET

from dji_studio_cli import cli, headless, mcp_server, timeline, workflow


def test_headless_relay_keeps_a_chinese_character_split_across_reads(tmp_path):
    data = '{"output":"D:\\\\成片\\\\第一集.mp4"}\n'.encode("utf-8")
    cut = data.index("成".encode("utf-8")) + 1  # inside the 3-byte character
    path = tmp_path / "stdout"
    sink = io.StringIO()
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    with open(path, "wb") as writer, open(path, "rb") as reader:
        writer.write(data[:cut])
        writer.flush()
        position = headless._forward(reader, sink, 0, decoder)
        writer.write(data[cut:])
        writer.flush()
        headless._forward(reader, sink, position, decoder, final=True)
    assert sink.getvalue() == data.decode("utf-8")
    assert "\ufffd" not in sink.getvalue()


def test_headless_relay_passes_child_bytes_without_doubling_line_ends(tmp_path):
    # Found live: the child writes "\r\n"; relaying it as text gave "\r\r\n".
    data = '{"output":"成片\\\\第一段.mp4"}\r\n{"type":"summary"}\r\n'.encode("utf-8")
    path = tmp_path / "stdout"
    path.write_bytes(data)
    raw = io.BytesIO()
    sink = io.TextIOWrapper(raw, encoding="utf-8", newline="\r\n")
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    with open(path, "rb") as reader:
        headless._forward(reader, sink, 0, decoder, final=True)
    assert raw.getvalue() == data


def _info(has_audio: bool) -> dict:
    return {"duration": 10.0, "fps": 30.0, "width": 1920, "height": 1080, "has_audio": has_audio,
            "audio_sample_rate": 48000 if has_audio else None, "audio_channels": 2 if has_audio else None}


def test_xml_audio_links_use_the_position_in_the_audio_track():
    # Piece 1 has no audio, so the second segment is the 2nd video clip but the 1st audio clip.
    cut = {"fps": 30.0, "width": 1920, "height": 1080, "segment_count": 2, "files": {
        "a.mp4": _info(False), "b.mp4": _info(True)},
        "pieces": [{"clip": "a", "file": "a.mp4", "in": 0.0, "out": 2.0, "segments": [[0.0, 2.0]]},
                   {"clip": "b", "file": "b.mp4", "in": 0.0, "out": 3.0, "segments": [[0.0, 3.0]]}]}
    root = ET.fromstring(timeline.build_xml({"name": "t"}, cut).split(b"\n", 2)[2])
    links = {}
    for item in root.iter("clipitem"):
        for link in item.findall("link"):
            links[(item.get("id"), link.findtext("mediatype"))] = int(link.findtext("clipindex"))
    assert links[("clipitem-a2", "audio")] == 1
    assert links[("clipitem-a2", "video")] == 2
    assert links[("clipitem-v2", "audio")] == 1
    audio_track = root.find("sequence/media/audio/track")
    assert [c.get("id") for c in audio_track.findall("clipitem")] == ["clipitem-a2"]


def test_mcp_analyze_passes_the_full_silence_rule():
    schema = mcp_server.TOOL_BY_NAME["analyze"].input_schema
    arguments = {"input": "x.mp4", "min_keep": 0.5, "scenes": True, "scene_threshold": 20}
    assert mcp_server.validate_schema(arguments, schema) == []
    args = mcp_server.build_cli_args("analyze", arguments)
    assert "--min-keep=0.5" in args and "--scene-threshold=20" in args and args[-2:] == ["--", "x.mp4"]
    parsed = cli.build_parser().parse_args(args)
    assert parsed.min_keep == 0.5 and parsed.scene_threshold == 20


def test_apply_headless_runs_an_ffmpeg_only_plan_in_process(monkeypatch):
    monkeypatch.setattr(workflow, "apply_needs_hidden_desktop", lambda spec: False)
    monkeypatch.setattr(headless, "run_headless", lambda argv: (_ for _ in ()).throw(AssertionError("relaunched")))
    ran = []
    monkeypatch.setattr(workflow, "cmd_apply", lambda args: ran.append(args.spec) or 0)
    assert cli.main(["apply", "s.json", "--approve", "a" * 12, "--headless", "--json"]) == 0
    assert ran == ["s.json"]


def test_apply_headless_relaunches_when_studio_is_needed(monkeypatch):
    monkeypatch.setattr(workflow, "apply_needs_hidden_desktop", lambda spec: True)
    relayed = []
    monkeypatch.setattr(headless, "run_headless", lambda argv: relayed.append(argv) or 0)
    assert cli.main(["apply", "s.json", "--approve", "a" * 12, "--headless", "--json"]) == 0
    assert relayed and relayed[0][0] == "apply"


def test_plan_needs_studio_only_for_a_dji_render():
    stage = lambda name, action: {"stage": name, "action": action}
    plan = {"items": [{"action": "create", "stages": [stage("dji", "reuse"), stage("audio", "render")]},
                      {"action": "skip"}]}
    assert not workflow.plan_needs_studio(plan)
    plan["items"].append({"action": "rerender", "stages": [stage("dji", "render")]})
    assert workflow.plan_needs_studio(plan)
