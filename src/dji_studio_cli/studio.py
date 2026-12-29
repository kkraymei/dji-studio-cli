from __future__ import annotations

import copy
import hashlib
import json
import os
import plistlib
import re
import shutil
import sqlite3
import tempfile
import subprocess
import time
from pathlib import Path

from . import SUPPORTED_STUDIO_VERSION, media, nova
from .errors import CliError, EXIT_INPUT, EXIT_UNSUPPORTED
from .host import IS_WINDOWS, desktop, same_name_key
from .media import sha256_file
from .models import DraftInfo, NativeTask


def local_app_dir() -> Path:
    if not IS_WINDOWS:
        return Path.home() / "Library" / "Application Support" / "DJI Studio"
    base = os.environ.get("LOCALAPPDATA")
    if not base:
        raise CliError(EXIT_UNSUPPORTED, "environment", "LOCALAPPDATA is not available")
    return Path(base) / "DJI Studio"


def app_paths() -> dict[str, Path]:
    root = local_app_dir()
    return {
        "root": root,
        "projects": root / "project",
        "project_index": root / "project_json.json",
        "settings": root / "setting.ini",
        "media_db": root / "media_db" / "data.db",
        "compose": root / "compose",
    }


def find_install() -> dict:
    found = _windows_install() if IS_WINDOWS else _mac_install()
    install = found or {"version": None, "install_dir": None, "launcher": None, "worker": None,
                        "launcher_sha256": None, "worker_sha256": None}

    install["supported"] = bool(install["worker"] and install["worker_sha256"])
    install["version_verified"] = install["version"] == SUPPORTED_STUDIO_VERSION
    return install


def native_blockers(install, *, screen=None, tools=None, require_interactive=False):
    """Check prerequisites independently of release history. No Studio launch."""
    blockers = []
    if not install.get("supported"):
        blockers.append({"code": "studio_missing", "message": "No usable DJI Studio worker found"})
    if screen is None:
        screen = desktop.desktop_report()
    if IS_WINDOWS:
        if not screen["verified"]:
            blockers.append({"code": "desktop_incompatible", "message": "Windows requires 3840x2160 at 250% scaling"})
    else:
        missing = [name for name, allowed in (screen.get("permissions") or {}).items() if not allowed]
        if missing:
            blockers.append({"code": "permission_missing", "permissions": missing, "message":
                f"macOS does not allow {' and '.join(name.replace('_', ' ') for name in missing)}. "
                + desktop.permission_advice(missing)})
        # --headless brings its own display and sends input to Studio alone; without it both matter.
        if require_interactive and not missing and screen.get("accessibility_limited"):
            blockers.append({"code": "permission_limited", "permissions": ["accessibility"],
                             "message": desktop.LIMITED + desktop.permission_advice(["accessibility"])})
        if require_interactive and not screen.get("fits", screen["verified"]):
            width, height = desktop.WINDOW_SIZE
            blockers.append({"code": "desktop_incompatible", "message":
                f"The main display must be at least {width}x{height + desktop.MENU_BAR} points; choose a larger "
                "size in System Settings > Displays, or use --headless"})
    if (require_interactive or not IS_WINDOWS) and not screen["interactive"]:
        blockers.append({"code": "desktop_locked", "message": "Unlock the desktop for this mode"})
    if tools is None:
        tools = {name: media.find_tool(name) for name in ("ffmpeg", "ffprobe")}
    for name, available in tools.items():
        if not available:
            blockers.append({"code": name + "_missing", "message": name + " is required for media verification"})
    return blockers


def _mac_install() -> dict | None:
    """DJI Studio.app, from the usual folders or wherever Spotlight knows it."""
    bundles = [folder / "DJI Studio.app" for folder in (Path("/Applications"), Path.home() / "Applications")]
    if not any(bundle.is_dir() for bundle in bundles):
        try:
            listed = subprocess.run(["/usr/bin/mdfind", f"kMDItemCFBundleIdentifier == '{desktop.BUNDLE_ID}'"],
                                    capture_output=True, text=True, timeout=10).stdout
        except (OSError, subprocess.SubprocessError):
            listed = ""
        bundles = [Path(line) for line in listed.splitlines()]
    for bundle in bundles:
        try:
            info = plistlib.loads((bundle / "Contents" / "Info.plist").read_bytes())
        except (OSError, plistlib.InvalidFileException):
            continue
        if info.get("CFBundleIdentifier") != desktop.BUNDLE_ID:
            continue
        version = str(info.get("CFBundleShortVersionString") or "")
        worker = bundle / "Contents" / "MacOS" / str(info.get("CFBundleExecutable"))
        digest = sha256_file(worker) if worker.is_file() else None
        return {
            "version": version,
            "build": info.get("CFBundleVersion"),
            "install_dir": str(bundle),
            "launcher": str(bundle),
            "worker": str(worker) if worker.is_file() else None,
            "launcher_sha256": None,  # a directory
            "worker_sha256": digest,
        }
    return None


def _windows_install() -> dict | None:
    import winreg
    keys = [
        (winreg.HKEY_LOCAL_MACHINE, r"Software\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_LOCAL_MACHINE, r"Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Uninstall"),
    ]
    for hive, prefix in keys:
        try:
            root_key = winreg.OpenKey(hive, prefix)
        except OSError:
            continue
        with root_key:
            index = 0
            while True:
                try:
                    sub_name = winreg.EnumKey(root_key, index)
                except OSError:
                    break
                index += 1
                try:
                    with winreg.OpenKey(root_key, sub_name) as sub:
                        name = _reg_value(sub, "DisplayName")
                        if name != "DJI Studio":
                            continue
                        version = _reg_value(sub, "DisplayVersion") or ""
                        location = _reg_value(sub, "InstallLocation") or ""
                        root = Path(location)
                        if not root.is_absolute():
                            continue
                        launcher = root / "DJI Studio.exe"
                        # Ignore stale *_deprecated folders and never guess between multiple builds.
                        candidates = [p for p in root.glob("*/DJI Studio.exe")
                                      if p.is_file() and re.fullmatch(r"\d+(?:\.\d+)+", p.parent.name)]
                        worker = next((p for p in candidates if p.parent.name == version), None)
                        if worker is None:
                            if len(candidates) != 1:
                                continue
                            worker = candidates[0]
                            version = worker.parent.name
                        return {
                            "version": version,
                            "install_dir": str(root),
                            "launcher": str(launcher) if launcher.exists() else None,
                            "worker": str(worker) if worker.is_file() else None,
                            "launcher_sha256": sha256_file(launcher) if launcher.exists() else None,
                            "worker_sha256": sha256_file(worker) if worker.is_file() else None,
                        }
                except OSError:
                    continue
    return None


def _reg_value(key, name: str):
    import winreg
    try:
        value, _kind = winreg.QueryValueEx(key, name)
        return value
    except OSError:
        return None


def read_project_index() -> dict:
    path = app_paths()["project_index"]
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return {"isNormalClosed": True, "openedProject": []}


def active_draft_ids() -> list[int]:
    raw = read_project_index().get("openedProject") or []
    ids: list[int] = []
    for item in raw:
        try:
            ids.append(int(item))
        except (TypeError, ValueError):
            continue
    return ids


def _copy_database(source: Path) -> Path:
    temp_dir = Path(tempfile.mkdtemp(prefix="dji-studio-db-"))
    destination = temp_dir / "snapshot.db"
    last_error: Exception | None = None
    for _ in range(12):
        try:
            shutil.copy2(source, destination)
            return destination
        except (PermissionError, OSError) as exc:
            last_error = exc
            time.sleep(0.1)
    shutil.rmtree(temp_dir, ignore_errors=True)
    raise CliError(EXIT_INPUT, "studio_db_unreadable", f"Cannot read DJI Studio database: {last_error}")


def query_database(sql: str, parameters: tuple = ()) -> list[dict]:
    source = app_paths()["media_db"]
    if not source.exists():
        return []
    snapshot = _copy_database(source)
    try:
        connection = sqlite3.connect(str(snapshot))
        connection.row_factory = sqlite3.Row
        try:
            return [dict(row) for row in connection.execute(sql, parameters).fetchall()]
        finally:
            connection.close()
    finally:
        shutil.rmtree(snapshot.parent, ignore_errors=True)


# Studio 1.2 keeps deleted drafts in a recycle bin. The Windows query stays as it was verified.
_LIVE_DRAFTS = "" if IS_WINDOWS else "WHERE is_deleted=0"


def drafts_by_recency() -> list[int]:
    """Draft ids in the order of the home screen's cards."""
    return [int(row["id"]) for row in query_database(f"SELECT id FROM project_draft_v2 {_LIVE_DRAFTS} ORDER BY modifyTime DESC")]


def discover_drafts() -> list[dict]:
    rows = query_database(f"SELECT id,name,duration,modifyTime,projectPath FROM project_draft_v2 {_LIVE_DRAFTS} ORDER BY id")
    projects = app_paths()["projects"]
    for row in rows:
        folder = projects / str(row["id"])
        files = _proj_files(folder) if folder.exists() else []
        row["draft_dir"] = str(folder)
        row["project_file"] = str(files[0]) if files else None
    return rows


def _proj_files(folder: Path, attempts: int = 6) -> list[Path]:
    """List autosaved projects without racing Studio's rename-as-save cycle."""
    package = nova.package_of(folder)
    if package:
        return [package]
    for attempt in range(attempts):
        found: list[tuple[float, Path]] = []
        try:
            candidates = list(folder.glob("*.proj"))
        except OSError:
            candidates = []
        for path in candidates:
            try:
                found.append((path.stat().st_mtime, path))
            except OSError:
                continue
        if found:
            return [path for _mtime, path in sorted(found, key=lambda item: item[0], reverse=True)]
        if attempt + 1 < attempts:
            time.sleep(0.08)
    return []


def _settled(document: dict) -> dict:
    """The draft as Studio rewrites it the first time it is reopened.

    A freshly created draft lacks some default parameters, and its
    ``speed_src_length`` is uninitialised memory. Studio fills both in on the
    first reopen without any user edit, which must not look like a changed
    draft. Clips that already carry ``fov_changed`` are left exactly as saved.
    """
    def missing(params: list, defaults: list[tuple]) -> list[dict]:
        names = {item.get("name") for item in params}
        return [{"name": name, "value": value, "value_type": kind} for name, value, kind in defaults if name not in names]

    document = copy.deepcopy(document)
    for tractor in (document.get("video") or {}).get("tractor") or []:
        for clip in tractor.get("fragments") or []:
            if "fov_changed" in clip or not isinstance(clip.get("para"), list):
                continue
            clip["fov_changed"] = False
            if "speed_src_length" in clip and clip.get("speed") == 1:
                clip["speed_src_length"] = 0
            params = clip["para"]
            at = next((i for i, item in enumerate(params) if item.get("name") == "keep_size"), len(params))
            params[at:at] = missing(params, [("rotate", 0, 2), ("scale", "1,1", 4), ("translate", "0,0", 4),
                                             ("output_colorspace", 0, 1)])
            for item in clip.get("filters") or []:
                params = item.get("para") or []
                if any(str(param.get("name")).startswith("panorama.") for param in params):
                    params += missing(params, [
                        ("panorama_cus_preview_params_1", '{"distortion":1,"fov":60,"hDegree":0,"rotationZ":0,"vDegree":0}', 4),
                        ("panorama_cus_preview_actived_pos_1", -1, 1)])
    return document


def read_draft(identifier: str | Path | None) -> DraftInfo:
    if identifier is None:
        active = active_draft_ids()
        if len(active) == 1:
            identifier = active[0]
        else:
            raise CliError(EXIT_INPUT, "draft_required", "Specify a draft name, id, project directory, or .proj file")

    raw_identifier = str(identifier)
    project_file: Path | None = None
    draft_id: int | None = None
    draft_name: str | None = None
    draft_root: Path | None = None

    as_path = Path(raw_identifier).expanduser()
    if as_path.exists():
        resolved = as_path.resolve()
        package = nova.package_of(resolved)
        if package:
            project_file, draft_root = package, nova.draft_folder(package)
            draft_name = draft_root.name
        elif resolved.is_file() and resolved.suffix.lower() == ".proj":
            project_file = resolved
            draft_root = resolved.parent
            draft_name = resolved.name
        elif resolved.is_dir():
            files = _proj_files(resolved)
            if files:
                project_file = files[0]
                draft_root = resolved
                draft_name = resolved.name
        if draft_root and draft_root.parent == app_paths()["projects"]:
            try:
                draft_id = int(draft_root.name)
            except ValueError:
                pass

    drafts = discover_drafts()
    if project_file is None:
        matches = [d for d in drafts if raw_identifier.casefold() in {
            str(d["id"]).casefold(),
            str(d.get("name") or "").casefold(),
        }]
        if not matches:
            matches = [d for d in drafts if raw_identifier.casefold() in str(d.get("name") or "").casefold()]
        if len(matches) != 1:
            choices = ", ".join(f'{d["name"]} (#{d["id"]})' for d in matches or drafts) or "none"
            raise CliError(EXIT_INPUT, "draft_not_found", f"Cannot uniquely resolve draft {raw_identifier!r}; available: {choices}")
        item = matches[0]
        draft_id = int(item["id"])
        draft_name = item.get("name") or f"draft-{draft_id}"
        draft_root = Path(item["draft_dir"])
        project_file = Path(item["project_file"]) if item.get("project_file") else None

    if project_file is None or not project_file.exists():
        raise CliError(EXIT_INPUT, "draft_unreadable", f"Draft has no readable .proj file: {draft_root}")
    if project_file.is_dir():
        return _read_nova_draft(project_file, draft_id, draft_name)
    try:
        raw_bytes = project_file.read_bytes()
        document = json.loads(raw_bytes.decode("utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CliError(EXIT_INPUT, "draft_corrupt", f"Draft project JSON is unreadable: {exc}")

    range_data = document.get("rangeCompose") or {}
    fragments: list[str] = []
    timeline_ticks = 0
    for tractor in (document.get("video") or {}).get("tractor") or []:
        for frag in tractor.get("fragments") or []:
            if frag.get("path"):
                fragments.append(str(frag["path"]))
            try:
                timeline_ticks += int(frag.get("length") or 0)
            except (TypeError, ValueError):
                pass
    if draft_id is None:
        # A project outside Studio's registry can still be inspected in unit tests.
        draft_id = -1
    canonical_source = _settled({key: value for key, value in document.items() if key != "rangeCompose"})
    source_fingerprint = hashlib.sha256(
        json.dumps(canonical_source, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return DraftInfo(
        draft_id=draft_id,
        name=draft_name or project_file.stem,
        root=str(draft_root),
        project_path=str(project_file),
        fingerprint=source_fingerprint,
        range_enabled=bool(range_data.get("enable")),
        range_in=int(range_data.get("rangeIn") or 0),
        range_out=int(range_data.get("rangeOut") or 0),
        fragments=fragments,
        project_raw_sha256=hashlib.sha256(raw_bytes).hexdigest(),
        timeline_ticks=timeline_ticks,
    )


def _read_nova_draft(package: Path, draft_id: int | None, name: str | None) -> DraftInfo:
    """A Studio 1.2 draft.

    Studio 1.2 forgets the marked region when the draft is closed, so there is
    never one to read: a draft stands for its whole timeline, and an export
    marks the range it was asked for.
    """
    project = nova.read(package)
    ticks = max((clip.start + clip.length for clip in project.clips), default=0)
    return DraftInfo(
        draft_id=-1 if draft_id is None else draft_id,
        name=name or nova.draft_folder(package).name,
        root=str(nova.draft_folder(package)),
        project_path=str(package),
        fingerprint=hashlib.sha256(nova.canonical(project).encode("utf-8")).hexdigest(),
        range_enabled=ticks > 0,
        range_in=0,
        range_out=ticks,
        fragments=[clip.path for clip in project.clips],
        project_raw_sha256=hashlib.sha256(project.raw).hexdigest(),
        timeline_ticks=ticks,
    )


def read_setting_export_folder() -> str | None:
    return read_setting("key_export_folder")


def read_setting(key: str) -> str | None:
    """A value of Studio's settings file."""
    path = app_paths()["settings"]
    try:
        text = path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return None
    match = re.search(rf"^{re.escape(key)}=(.*)$", text, flags=re.M)
    return match.group(1).strip() if match else None


EXPORT_FOLDERS = ("key_export_folder", "key_export_pano_folder")


def export_folder(key: str) -> str | None:
    """Where Studio writes its next export, for videos or panoramas."""
    value = read_setting(key)
    return value[1:-1] if value and len(value) > 1 and value[0] == value[-1] == '"' else value


def preset_export_folder(folder: Path) -> bool:
    """Have Studio start with this export folder; False if that has to be chosen in its dialog.

    Only for a Studio that is not running: it reads the folder when it starts, and
    takes the desktop instead if the folder is not there. These two entries are
    the ones its dialog writes; everything else in the file stays as it is.
    """
    path, value = app_paths()["settings"], str(folder)
    if any(character in value for character in '"\\\r\n'):  # Qt would read these as escapes
        return False
    if any(character in value for character in ",;="):
        value = f'"{value}"'
    folder.mkdir(parents=True, exist_ok=True)
    try:
        text = path.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    changed = text
    for key in EXPORT_FOLDERS:
        changed, found = re.subn(rf"^{key}=[^\r\n]*", lambda _: f"{key}={value}", changed, flags=re.M)
        if found != 1:
            return False  # not chosen yet, or another format than the known one
    if changed != text:
        temp = path.with_name(f"{path.name}.dji-studio-cli")
        temp.write_bytes(changed.encode("utf-8"))
        os.chmod(temp, path.stat().st_mode & 0o777)
        os.replace(temp, path)
    return True


def normalize_win_path(value: str | os.PathLike) -> str:
    """A path as compared with the ones Studio records."""
    if not IS_WINDOWS:
        return same_name_key(Path(value))
    return str(Path(value)).replace("\\", "/").rstrip("/").casefold()


def compose_rows_for_output(output_path: str | os.PathLike) -> list[dict]:
    target = normalize_win_path(output_path)
    rows = query_database(
        "SELECT id,draftPath,outPath,firstSourcePath,state,createTime,synthesisTime,draftId,resolutionType,"
        f"composeSize,fileMD5,composeRange,exportId{'' if IS_WINDOWS else ',rangeStartUs,rangeEndUs'} FROM composeList ORDER BY id"
    )
    return [row for row in rows if normalize_win_path(row.get("outPath") or "") == target]


def compose_rows_after(compose_id: int) -> list[dict]:
    return query_database("SELECT id,outPath,state FROM composeList WHERE id>? ORDER BY id", (compose_id,))


def max_compose_id() -> int:
    rows = query_database("SELECT COALESCE(MAX(id),0) AS max_id FROM composeList")
    return int(rows[0]["max_id"]) if rows else 0


def compose_task(row: dict) -> NativeTask:
    return NativeTask(
        native_id=int(row["id"]),
        state=int(row["state"]),
        output_path=str(row.get("outPath") or ""),
        export_id=row.get("exportId"),
        md5=row.get("fileMD5"),
        synthesis_time=row.get("synthesisTime"),
        compose_size_mb=row.get("composeSize"),
        details=row,
    )


def environment_summary() -> dict:
    if not IS_WINDOWS:
        return desktop.environment_summary()
    import winreg
    info: dict[str, object] = {}
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows NT\CurrentVersion") as key:
            info["os"] = {
                "product": _reg_value(key, "ProductName"),
                "display_version": _reg_value(key, "DisplayVersion"),
                "build": _reg_value(key, "CurrentBuild"),
                "ubr": _reg_value(key, "UBR"),
                "architecture": os.environ.get("PROCESSOR_ARCHITECTURE"),
            }
    except OSError:
        info["os"] = {"architecture": os.environ.get("PROCESSOR_ARCHITECTURE")}
    gpu_file = local_app_dir() / "media_db" / "gpu_info.txt" if os.environ.get("LOCALAPPDATA") else None
    gpus = []
    if gpu_file and gpu_file.exists():
        for line in gpu_file.read_text(encoding="utf-8", errors="replace").splitlines():
            parts = dict(item.split(":", 1) for item in line.split(";") if ":" in item)
            if parts.get("Name"):
                gpus.append({"name": parts.get("Name"), "driver": parts.get("DriverVersion"), "vendor": parts.get("AdapterCompatibility")})
    info["gpus"] = gpus
    return info
