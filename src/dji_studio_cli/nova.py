"""Read-only access to the draft format of DJI Studio 1.2 (macOS).

Studio 1.0 on Windows keeps a draft in one ``*.proj`` JSON file. Studio 1.2
keeps a directory, ``<draft>/nova/draft.proj``: ``project.meta`` names the
current generation and ``<generation>/draft.json`` lists the timeline as nodes
(Draft, Track, VideoClip, Asset, filters) that refer to each other by id. Times
are microseconds. Every autosave writes a new generation and deletes the old
one. The marked region is not saved at all; see :func:`studio.read_draft`.
"""
from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

from .errors import CliError, EXIT_INPUT

PACKAGE = Path("nova") / "draft.proj"
VIDEO = {"VideoClip", "PanoramaVideo"}


def to_ticks(microseconds: int) -> int:
    """Studio 1.0's unit, 1/30000 s, which the rest of the program counts in."""
    return round(microseconds * 3 / 100)


@dataclass(frozen=True)
class Clip:
    path: str
    start: int  # on the timeline, in ticks
    length: int
    speed: float
    source_start: int
    source_length: int  # of the part the clip refers to; may exceed the picture by the audio's tail
    checksum: str | None


@dataclass(frozen=True)
class Project:
    package: Path
    raw: bytes
    nodes: list[dict]
    clips: list[Clip]  # of the main video track, in timeline order


def package_of(path: Path) -> Path | None:
    """The draft package for a draft folder or the package itself."""
    for candidate in (path, path / PACKAGE):
        if (candidate / "project.meta").is_file():
            return candidate
    return None


def draft_folder(package: Path) -> Path:
    return package.parents[1]


def read(package: Path, attempts: int = 10) -> Project:
    """The draft as last saved; retried while Studio replaces one generation with the next."""
    for attempt in range(attempts):
        try:
            meta = dict(line.split("=", 1) for line in (package / "project.meta").read_text(encoding="utf-8").splitlines()
                        if "=" in line)
            raw = (package / str(int(meta["generation"])) / "draft.json").read_bytes()
            nodes = json.loads(raw)["data"]["nodes"]
            return Project(package, raw, nodes, _main_track(nodes))
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            if attempt + 1 == attempts:
                raise CliError(EXIT_INPUT, "draft_corrupt", f"Draft {package} is unreadable: {type(exc).__name__}: {exc}") from exc
            time.sleep(0.1)
    raise AssertionError("unreachable")


def _main_track(nodes: list[dict]) -> list[Clip]:
    by_id = {node["id"]: node for node in nodes}
    draft = next(node for node in nodes if node["__type__"] == "Draft")
    tracks = [by_id[track] for track in draft.get("tracks") or []]
    video = next((track for track in tracks
                  if any(by_id[entry["id"]]["__type__"] in VIDEO for entry in track.get("clips") or [])), None)
    clips = []
    for entry in (video or {}).get("clips") or []:
        node = by_id[entry["id"]]
        if node["__type__"] not in VIDEO:
            continue
        asset = by_id[node["resource_asset"]]
        source = next((by_id[item["v"]] for item in node.get("filters") or [] if item["k"] == "SourceRangeFilter"), {})
        start, end = node["time_range"]
        source_start, source_end = source.get("source_range") or (0, asset["duration_us"])
        clips.append(Clip(asset["locator"], to_ticks(start), to_ticks(end) - to_ticks(start),
                          float(source.get("speed", 1.0)), to_ticks(source_start),
                          to_ticks(source_end) - to_ticks(source_start), asset.get("checksum")))
    return sorted(clips, key=lambda clip: clip.start)


def canonical(project: Project) -> str:
    """The draft's content in a form that only changes when the draft does."""
    nodes = sorted(project.nodes, key=lambda node: node["id"])
    return json.dumps(nodes, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def imported_sizes(package: Path) -> dict[str, int]:
    """File sizes Studio noted when the materials were imported, by path."""
    database = draft_folder(package) / "proj.db"
    try:
        connection = sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True, timeout=5)
        try:
            return {path: size for path, size in connection.execute("SELECT path, size FROM mediaAssetInfo_v3")}
        finally:
            connection.close()
    except sqlite3.Error as exc:
        raise CliError(EXIT_INPUT, "draft_corrupt", f"Draft material list {database} is unreadable: {exc}") from exc
