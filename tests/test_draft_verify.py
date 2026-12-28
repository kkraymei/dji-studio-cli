from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from dji_studio_cli.draft_verify import TICKS_PER_SECOND, verify_draft
from dji_studio_cli.errors import CliError, EXIT_INPUT, EXIT_VALIDATION


def make_project(tmp_path: Path) -> tuple[Path, list[Path], dict[str, Any]]:
    materials = [
        tmp_path / "素材" / "赛车" / "CAM_20260918141256_0058_D.OSV",
        tmp_path / "素材" / "大同石窟" / "CAM_20260821085440_0033_D.OSV",
    ]
    for index, path in enumerate(materials):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes((f"source-{index}-".encode() * 37))

    lengths = [453_000, 234_000]
    framein = 0
    fragments: list[dict[str, Any]] = []
    for index, (path, length) in enumerate(zip(materials, lengths, strict=True)):
        tf_info = {
            "checksum": f"{index + 1:032x}",
            "duration": length + (954 if index == 0 else 735),
            "fileSize": path.stat().st_size,
            "fileType": 65792,
            "path": path.as_posix(),
        }
        fragments.append(
            {
                "agencySourceExists": True,
                "blankin": 0,
                "blankout": 0,
                "framein": framein,
                "in": 0,
                "length": length,
                "mediaSourceExists": True,
                "out": length - 1,
                "path": path.as_posix(),
                "speed": 1,
                "tfInfo": json.dumps(tf_info, ensure_ascii=False),
            }
        )
        framein += length

    document: dict[str, Any] = {
        "profile": {"framerate": 30},
        "rangeCompose": {"enable": True, "rangeIn": 0, "rangeOut": 486_000},
        "resources": {"audio": []},
        "video": {"filters": [], "para": [], "tractor": [{"filters": [], "fragments": fragments, "para": []}]},
    }
    project = tmp_path / "project" / "local-7.proj"
    project.parent.mkdir(parents=True, exist_ok=True)
    save_project(project, document)
    return project, materials, document


def save_project(project: Path, document: dict[str, Any]) -> None:
    project.write_text(json.dumps(document, ensure_ascii=False, indent=2), encoding="utf-8")


def test_verify_draft_returns_json_summary_for_contiguous_local_7_shape(tmp_path):
    project, sources, _document = make_project(tmp_path)
    project_before = project.read_bytes()
    sources_before = [path.read_bytes() for path in sources]

    summary = verify_draft(project, sources)

    assert summary["ok"] is True
    assert summary["project"] == str(project.resolve())
    assert summary["project_sha256"] == hashlib.sha256(project_before).hexdigest()
    assert summary["tick_rate"] == TICKS_PER_SECOND == 30_000
    assert summary["clip_count"] == 2
    assert summary["total_ticks"] == 687_000
    assert summary["total_seconds"] == 22.9
    assert summary["source_paths"] == [str(path.resolve()) for path in sources]
    assert summary["checks"] == {
        "timeline_order": True,
        "source_paths": True,
        "contiguous": True,
        "integrity": True,
    }
    assert [(item["start_tick"], item["end_tick"], item["length_ticks"]) for item in summary["timeline"]] == [
        (0, 453_000, 453_000),
        (453_000, 687_000, 234_000),
    ]
    assert summary["timeline"][0]["duration_seconds"] == 15.1
    assert summary["timeline"][1]["duration_seconds"] == 7.8
    assert json.loads(json.dumps(summary, ensure_ascii=False)) == summary
    assert project.read_bytes() == project_before
    assert [path.read_bytes() for path in sources] == sources_before


def test_verify_draft_rejects_wrong_source_order(tmp_path):
    project, sources, _document = make_project(tmp_path)

    with pytest.raises(CliError) as error:
        verify_draft(project, list(reversed(sources)))

    assert error.value.exit_code == EXIT_VALIDATION
    assert error.value.error_code == "timeline_order_mismatch"
    assert error.value.details["expected"] == [str(path.resolve()) for path in reversed(sources)]
    assert error.value.details["actual"] == [str(path.resolve()) for path in sources]


def test_verify_draft_compares_full_paths_not_just_basenames(tmp_path):
    project, sources, document = make_project(tmp_path)
    other = tmp_path / "other" / sources[0].name
    other.parent.mkdir(parents=True)
    other.write_bytes(sources[0].read_bytes())

    with pytest.raises(CliError) as error:
        verify_draft(project, [other, sources[1]])

    assert error.value.error_code == "timeline_order_mismatch"
    assert error.value.exit_code == EXIT_VALIDATION
    assert document["video"]["tractor"][0]["fragments"][0]["path"] == sources[0].as_posix()


@pytest.mark.parametrize(
    ("action", "code"),
    [
        ("pop", "timeline_count_mismatch"),
        ("clear", "timeline_empty"),
    ],
)
def test_verify_draft_rejects_missing_timeline_clips(tmp_path, action, code):
    project, sources, document = make_project(tmp_path)
    fragments = document["video"]["tractor"][0]["fragments"]
    if action == "pop":
        fragments.pop()
    else:
        fragments.clear()
    save_project(project, document)

    with pytest.raises(CliError) as error:
        verify_draft(project, sources)

    assert error.value.exit_code == EXIT_VALIDATION
    assert error.value.error_code == code


@pytest.mark.parametrize(
    ("mutation", "code"),
    [
        ("gap", "timeline_gap"),
        ("first_gap", "timeline_gap"),
        ("overlap", "timeline_overlap"),
        ("blank", "timeline_gap"),
    ],
)
def test_verify_draft_rejects_gaps_overlaps_and_blank_padding(tmp_path, mutation, code):
    project, sources, document = make_project(tmp_path)
    fragments = document["video"]["tractor"][0]["fragments"]
    if mutation == "gap":
        fragments[1]["framein"] += 1_000
    elif mutation == "first_gap":
        fragments[0]["framein"] = 1_000
    elif mutation == "overlap":
        fragments[1]["framein"] -= 1_000
    else:
        fragments[0]["blankout"] = 1
    save_project(project, document)

    with pytest.raises(CliError) as error:
        verify_draft(project, sources)

    assert error.value.exit_code == EXIT_VALIDATION
    assert error.value.error_code == code


@pytest.mark.parametrize(
    "mutation",
    [
        "length_range",
        "tf_size",
        "tf_path",
        "tf_duration",
        "media_flag",
        "agency_flag",
        "bad_tf_json",
        "missing_checksum",
    ],
)
def test_verify_draft_rejects_incomplete_fragment_integrity(tmp_path, mutation):
    project, sources, document = make_project(tmp_path)
    fragment = document["video"]["tractor"][0]["fragments"][0]
    tf_info = json.loads(fragment["tfInfo"])
    if mutation == "length_range":
        fragment["length"] += 1
    elif mutation == "tf_size":
        tf_info["fileSize"] += 1
    elif mutation == "tf_path":
        tf_info["path"] = sources[1].as_posix()
    elif mutation == "tf_duration":
        tf_info["duration"] = fragment["out"]
    elif mutation == "media_flag":
        fragment["mediaSourceExists"] = False
    elif mutation == "agency_flag":
        fragment["agencySourceExists"] = False
    elif mutation == "bad_tf_json":
        fragment["tfInfo"] = "{broken"
    else:
        tf_info.pop("checksum")
    if mutation != "bad_tf_json":
        fragment["tfInfo"] = json.dumps(tf_info, ensure_ascii=False)
    save_project(project, document)

    with pytest.raises(CliError) as error:
        verify_draft(project, sources)

    assert error.value.exit_code == EXIT_VALIDATION
    assert error.value.error_code == "draft_integrity_error"


def test_verify_draft_reports_missing_referenced_source(tmp_path):
    project, sources, document = make_project(tmp_path)
    fragment = document["video"]["tractor"][0]["fragments"][0]
    missing = tmp_path / "moved" / sources[0].name
    fragment["path"] = missing.as_posix()
    tf_info = json.loads(fragment["tfInfo"])
    tf_info["path"] = missing.as_posix()
    fragment["tfInfo"] = json.dumps(tf_info, ensure_ascii=False)
    save_project(project, document)

    with pytest.raises(CliError) as error:
        verify_draft(project, sources)

    assert error.value.exit_code == EXIT_VALIDATION
    assert error.value.error_code == "source_missing"
    assert error.value.details["index"] == 0


@pytest.mark.parametrize(
    ("project_kind", "code"),
    [("wrong_suffix", "draft_unreadable"), ("missing", "draft_unreadable"), ("corrupt", "draft_corrupt")],
)
def test_verify_draft_uses_cli_error_for_bad_project(tmp_path, project_kind, code):
    project, sources, _document = make_project(tmp_path)
    if project_kind == "wrong_suffix":
        wrong = project.with_suffix(".json")
        wrong.write_bytes(project.read_bytes())
        project = wrong
    elif project_kind == "missing":
        project = tmp_path / "missing.proj"
    else:
        project.write_text("{not-json", encoding="utf-8")

    with pytest.raises(CliError) as error:
        verify_draft(project, sources)

    assert error.value.exit_code == EXIT_INPUT
    assert error.value.error_code == code


def test_verify_draft_requires_existing_material_arguments(tmp_path):
    project, sources, _document = make_project(tmp_path)

    with pytest.raises(CliError) as empty:
        verify_draft(project, [])
    assert empty.value.exit_code == EXIT_INPUT
    assert empty.value.error_code == "materials_required"

    missing = tmp_path / "not-there.OSV"
    with pytest.raises(CliError) as absent:
        verify_draft(project, [missing, sources[1]])
    assert absent.value.exit_code == EXIT_INPUT
    assert absent.value.error_code == "material_missing"
    assert absent.value.details["index"] == 0


def test_mp4_without_proxy_still_requires_online_original(tmp_path):
    project, sources, document = make_project(tmp_path)
    clip = document["video"]["tractor"][0]["fragments"][0]
    sources[0] = sources[0].rename(sources[0].with_suffix(".mp4"))
    clip.update(path=sources[0].as_posix(), agencySourceExists=False)
    clip["tfInfo"] = json.dumps({**json.loads(clip["tfInfo"]), "path": clip["path"]})
    save_project(project, document)
    assert verify_draft(project, sources)["ok"]
    clip["mediaSourceExists"] = False
    save_project(project, document)
    with pytest.raises(CliError):
        verify_draft(project, sources)
