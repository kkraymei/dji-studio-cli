from __future__ import annotations

import subprocess
import time
from collections import Counter
from pathlib import Path

from . import PANORAMA_8K, PANORAMA_PRESETS, studio
from .draft_verify import verify_draft
from .errors import CliError, EXIT_EXPORT, EXIT_INPUT, EXIT_TIMEOUT, EXIT_UNSUPPORTED
from .models import DraftInfo, JobSpec, NativeTask
from .host import IS_MAC, IS_WINDOWS
if IS_WINDOWS:
    from .windows import (
        WindowRect, activate_window, click, drag_slow, find_dji_window, paste_text,
        pixel_rgb, press, repeat_key, wait_until, window_process_path, import_dialog, list_visible_windows, submit_import_dialog,
        defer_studio_update, native_dialog, wheel, move, set_input_target, input_desktop_available,
        message_mode, studio_windows_by_desktop, current_desktop_name, window_pixels, window_pid, studio_overlay, overlay_click,
    )
else:
    # macbackend replaces everything that touches the window; what it inherits needs only these.
    from .macos import WindowRect, find_dji_window, message_mode, studio_windows_by_desktop, wait_until

# Coordinates were recorded on the verified 3840x2160 desktop. They are
# expressed relative to the Studio window so moving the window does not break
# automation. Check the desktop and worker before using this layout.
BASE = WindowRect(213, 60, 3626, 1980)


def _relative(x: int, y: int) -> tuple[float, float]:
    return (x - BASE.left) / BASE.width, (y - BASE.top) / BASE.height


def _gui_budget(deadline: float):
    def remaining(limit: float) -> float:
        left = deadline - time.monotonic()
        if left <= 0:
            raise CliError(EXIT_TIMEOUT, "draft_timeout", "Studio draft operation timed out")
        return min(limit, left)

    def pause(seconds: float) -> None:
        time.sleep(remaining(seconds))
        remaining(1)

    return remaining, pause


def _library_card(index: int, count: int) -> tuple[int, int, int]:
    """Two-column library. Locate a row from the nearer edge of the viewport."""
    col, row = index % 2, index // 2
    last_row = (count - 1) // 2
    if row < 3:
        return 738 + col * 342, 500 + row * 256, 1 if last_row >= 3 else 0
    if last_row - row < 3:
        return 738 + col * 342, 1115 - (last_row - row) * 256, -1
    raise CliError(EXIT_UNSUPPORTED, "library_scroll_position", "Cannot locate this middle row in the verified library layout")


def _recent_card(index: int, rect: WindowRect) -> tuple[int, int]:
    """Absolute verified-layout point of a home-screen recent-draft card.

    RecentDraftView.qml lays drafts out in a left-to-right GridView with
    120-logical-pixel cards on a 152x198 grid; DraftListViewModel orders them
    with ``SELECT id FROM project_draft_v2 ORDER BY modifyTime DESC``. Card 0 is
    the physically verified point (1010, 850). The visible grid spans the
    window width minus 298 logical pixels; only its first two rows are fully
    on screen without scrolling.
    """
    logical_width = rect.width / 2.5  # verified 250% desktop scaling
    columns = max(1, int((logical_width - 298 - 1) // 152))
    row, col = divmod(index, columns)
    if index < 0 or row > 1:
        raise CliError(EXIT_UNSUPPORTED, "recent_draft_not_visible",
                       f"Draft is recent-project card {index + 1}; only the first {2 * columns} cards are reachable without scrolling. Open it once in Studio so it becomes the most recent draft.",
                       card_index=index, columns=columns)
    return 1010 + col * 380, 850 + row * 495  # BASE-layout coordinates (152/198 logical x 2.5)


def _draft_card_index(draft_id: int) -> int:
    """Position of a draft in Studio's own recent-draft order (modifyTime DESC)."""
    rows = studio.query_database("SELECT id FROM project_draft_v2 ORDER BY modifyTime DESC")
    ids = [int(row["id"]) for row in rows]
    if draft_id not in ids:
        raise CliError(EXIT_INPUT, "draft_not_registered", f"Draft {draft_id} is not in Studio's draft list")
    return ids.index(draft_id)


def _near(color: tuple[int, int, int], target: tuple[int, int, int], tolerance: int = 4) -> bool:
    return all(abs(a - b) <= tolerance for a, b in zip(color, target))


class _StudioWatch:
    """Notices that Studio is gone while its queue row still says "encoding".

    Nobody updates the row until Studio runs again, so waiting would only end at
    the timeout. A growing output file counts as life even without a window.
    The error counts as a timeout, so the job stays open for --resume.
    """

    def __init__(self, staging: Path, grace: float = 12.0):
        self.staging, self.grace = staging, grace
        self.alive_at = time.monotonic()
        self.checked_at = 0.0
        self.size = -1

    def check(self, row: dict | None) -> None:
        now = time.monotonic()
        if now - self.checked_at < 2.0:
            return
        self.checked_at = now
        size = self.staging.stat().st_size if self.staging.exists() else -1
        if size != self.size or find_dji_window() or studio_windows_by_desktop():
            self.alive_at, self.size = now, size
        elif now - self.alive_at > self.grace:
            raise CliError(EXIT_TIMEOUT, "studio_exited",
                           "DJI Studio stopped running before the export finished; rerun with --resume",
                           staging_path=str(self.staging), native_row=row)


class StudioGuiBackend:
    name = "dji-studio-gui"

    def _launch_worker(self) -> None:
        """Start Studio on this process's desktop unless it already runs elsewhere.

        Studio is single-instance. A worker without a window on this desktop is
        running on another desktop (normally the headless one, or the user's
        own when this is the headless child); launching again would hand the
        request to that instance instead of starting a usable window here.
        """
        worker = Path(self.install["worker"])
        here = current_desktop_name()
        elsewhere = {name: pids for name, pids in studio_windows_by_desktop().items() if name != here}
        if elsewhere:
            raise CliError(
                EXIT_UNSUPPORTED, "studio_running_elsewhere",
                "DJI Studio is already running on another desktop. Finish that job with the same mode "
                "(add or omit --headless as before, with --resume) or close that Studio first.",
                desktops=sorted(elsewhere),
            )
        flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        subprocess.Popen([str(worker)], cwd=str(worker.parent), creationflags=flags, close_fds=True)

    def _check_worker(self, hwnd: int) -> None:
        process_path = window_process_path(hwnd)
        if not process_path or Path(process_path).resolve() != Path(self.install["worker"]).resolve():
            raise CliError(EXIT_UNSUPPORTED, "unexpected_studio_process", "Cannot confirm the Studio worker for this window")

    def _activate(self, hwnd: int) -> None:
        """Make Studio the foreground app or stop before sending any input."""
        if message_mode():
            # Headless: input goes to the window by message; the user's
            # foreground and lock state are irrelevant and never touched.
            set_input_target(hwnd)
            activate_window(hwnd)
            return
        if not input_desktop_available():
            raise CliError(EXIT_UNSUPPORTED, "desktop_locked", "The interactive desktop is locked; unlock it before using the GUI backend")
        set_input_target(hwnd)
        if not activate_window(hwnd):
            raise CliError(EXIT_UNSUPPORTED, "focus_lost",
                           "Windows did not give DJI Studio the foreground; no input was sent. Click the Studio window once and retry.")

    def __init__(self, install: dict | None = None, launch_timeout: float = 90.0):
        self.install = install or studio.find_install()
        self.launch_timeout = launch_timeout
        if not self.install.get("worker") or not Path(self.install["worker"]).is_file():
            raise CliError(EXIT_UNSUPPORTED, "studio_missing", "DJI Studio worker executable was not found")

        blockers = studio.native_blockers(self.install, require_interactive=IS_MAC and not message_mode())
        if blockers:
            raise CliError(EXIT_UNSUPPORTED, blockers[0]["code"], blockers[0]["message"])

    @property
    def version(self) -> str:
        return str(self.install["version"])

    def _point(self, rect: WindowRect, absolute: int, y_absolute: int) -> tuple[int, int]:
        rx, ry = _relative(absolute, y_absolute)
        return rect.point(rx, ry)

    def _click(self, rect: WindowRect, absolute: int, y_absolute: int) -> None:
        click(*self._point(rect, absolute, y_absolute))

    @staticmethod
    def _dialog_open(rect: WindowRect) -> bool:
        # Inside the export settings surface this point is RGB(47,48,50). On the
        # normal editor the same point is either sky video or media-grid gray.
        x, y = rect.point(*_relative(2000, 300))
        editor = find_dji_window() if message_mode() else None
        overlay = studio_overlay(*editor) if editor else None
        r, g, b = window_pixels(overlay, [(x, y)])[0] if overlay else pixel_rgb(x, y)
        return abs(r - 47) <= 4 and abs(g - 48) <= 4 and abs(b - 50) <= 4

    def _cancel_open_dialog(self, rect: WindowRect) -> None:
        if not self._dialog_open(rect):
            return
        self._click(rect, 2250, 1652)
        if not wait_until(lambda: not self._dialog_open(rect), timeout=3.0, interval=0.1):
            raise CliError(EXIT_EXPORT, "dialog_stuck", "A previous export settings dialog could not be closed")

    # Studio draws its own dialogs inside the main window, so they are found by
    # what they look like: the whole window dims behind a centred panel.

    def _backdrop(self, hwnd: int) -> str:
        """"clear", "dim" (a dialog or loading mask is up) or "blank" (nothing painted yet)."""
        rect = self._refresh_rect(hwnd)
        # The window's left margin is RGB(31,32,33) on both the home screen and the editor, 13 when dimmed.
        margin = window_pixels(hwnd, [rect.point(0.01, y) for y in (0.4, 0.5, 0.6)])
        if any(sum(color) == 0 for color in margin):
            return "blank"
        return "dim" if all(sum(color) < 66 for color in margin) else "clear"

    def _dismiss_point(self, hwnd: int) -> tuple[int, int] | None:
        """Where to click to decline the dialog on screen, or None if it is not recognised.

        Only the title bar's X or the grey (negative) button is used: the
        coloured button can act, e.g. delete a draft in the recovery prompt. It
        is pressed only when a narrow message panel offers nothing else.
        """
        rect = self._refresh_rect(hwnd)
        step = 10
        xs = range(rect.left + rect.width // 5, rect.right - rect.width // 5, step)
        ys = range(rect.top + rect.height // 20, rect.bottom - rect.height // 20, step)
        points = [(x, y) for y in ys for x in xs]
        colors = dict(zip(points, window_pixels(hwnd, points)))
        panel = [point for point, color in colors.items() if _near(color, (47, 48, 50))]
        rows = Counter(y for _, y in panel)
        columns = Counter(x for x, _ in panel)
        rows = [y for y, count in rows.items() if count >= 20]
        columns = [x for x, count in columns.items() if count >= 5]
        if not rows or not columns:
            return None
        left, right, top, bottom = min(columns), max(columns), min(rows), max(rows)
        close = (right - 52, top + 48)
        cross = [(close[0] + dx, close[1] + dy) for dx in range(-16, 17, 2) for dy in range(-16, 17, 2)]
        if sum(sum(color) > 250 for color in window_pixels(hwnd, cross)) >= 10:  # thin light strokes on the panel
            return close

        def button(fill: tuple[int, int, int]) -> tuple[int, int] | None:
            hits = [(x, y) for (x, y), color in colors.items()
                    if left <= x <= right and top <= y <= bottom and _near(color, fill)]
            edge = min(hits, default=(0, 0))[0]
            hits = [(x, y) for x, y in hits if x <= edge + 220]  # leftmost button, 88 logical px wide
            if len(hits) < 20:
                return None
            return tuple((min(v) + max(v)) // 2 for v in zip(*hits))

        grey = button((104, 105, 109))
        if grey:
            return grey
        return button((242, 36, 67)) if right - left < 700 else None

    def _clear_dialogs(self, hwnd: int, timeout: float = 30.0) -> int:
        """Decline every dialog in front of Studio; stop with a clear error on an unknown one."""
        def blocked(**details) -> CliError:
            return CliError(EXIT_EXPORT, "studio_dialog_blocking",
                            "DJI Studio is showing a dialog this tool does not recognise; nothing was clicked. "
                            "Answer it once in Studio, then retry.", **details)

        for closed in range(6):
            defer_studio_update(hwnd)
            native = native_dialog(hwnd)
            if native:
                raise blocked(**native)
            if self._backdrop(hwnd) != "dim":
                return closed
            # A dialog fading in, or a loading mask, has nothing to click yet.
            point = wait_until(lambda: self._backdrop(hwnd) != "dim" or self._dismiss_point(hwnd), timeout, 0.4)
            if point is True:
                continue
            if not point:
                raise blocked()
            self._activate(hwnd)
            click(*point)
            wait_until(lambda: self._backdrop(hwnd) != "dim", 2.0, 0.2)
        raise blocked()

    def _start_clean(self, hwnd: int) -> list[int]:
        """After launching Studio: answer its startup dialogs; return the drafts it has open."""
        wait_until(lambda: self._backdrop(hwnd) != "blank", 10.0, 0.3)
        self._clear_dialogs(hwnd)
        # After a crash the old session's draft list stays on disk until the
        # recovery prompt is declined; a Studio just started has none open.
        wait_until(lambda: not studio.active_draft_ids(), 6.0, 0.3)
        return studio.active_draft_ids()

    def _mark_region(self, draft: DraftInfo, keys, accept, timeout: float) -> DraftInfo | None:
        """Press the mark-in/mark-out keys and wait until Studio saved the region.

        A dialog opening late swallows the keys, so it is declined and they are sent again.
        """
        found = find_dji_window()
        if not found:
            raise CliError(EXIT_UNSUPPORTED, "studio_window_lost", "Studio window is unavailable")
        hwnd = found[0]

        def saved() -> DraftInfo | None:
            try:
                current = studio.read_draft(draft.root)
            except CliError:
                # Studio may briefly replace its autosave file under a new UUID.
                return None
            return current if accept(current) else None

        for _ in range(3):
            self._clear_dialogs(hwnd)
            self._activate(hwnd)
            keys()
            result = wait_until(lambda: saved() or (self._backdrop(hwnd) == "dim" and "covered"), timeout, 0.45)
            if result != "covered":
                return result or None
        return None

    def ensure_draft_open(self, draft: DraftInfo, timeout: float = 45.0) -> tuple[int, WindowRect]:
        found = find_dji_window()
        launched = False
        if not found:
            self._launch_worker()
            launched = True
            found = wait_until(find_dji_window, timeout=timeout, interval=0.35)
            if not found:
                raise CliError(EXIT_UNSUPPORTED, "studio_window_timeout", "DJI Studio did not expose a window after launch")
            time.sleep(4.5 if launched else 0.4)

        hwnd, rect = found
        self._check_worker(hwnd)
        self._activate(hwnd)
        if launched:
            active = self._start_clean(hwnd)
        else:
            self._clear_dialogs(hwnd)
            active = studio.active_draft_ids()
        if active and active != [draft.draft_id]:
            # With several open tabs Studio exports whichever one is in front,
            # so only a single open tab that is the target is safe.
            raise CliError(
                EXIT_UNSUPPORTED,
                "another_draft_active",
                f"Studio currently has draft(s) {active} open. Close them in the application before running the CLI.",
                active_drafts=active,
            )
        if not active:
            rect = self._refresh_rect(hwnd)
            index = _draft_card_index(draft.draft_id)
            self._click(rect, *_recent_card(index, rect))
            opened = wait_until(lambda: studio.active_draft_ids(), timeout=min(timeout, 35.0), interval=0.35)
            if not opened:
                raise CliError(EXIT_UNSUPPORTED, "draft_open_timeout",
                               f"Could not open draft {draft.name!r} from recent-project card {index + 1}")
            if opened != [draft.draft_id]:
                raise CliError(EXIT_EXPORT, "wrong_draft_opened",
                               f"Studio opened draft(s) {opened} instead of {draft.draft_id}; nothing was exported. Close it in Studio and retry.",
                               expected=draft.draft_id, opened=opened, card_index=index)
            time.sleep(1.5)
            self._clear_dialogs(hwnd)
        rect = self._refresh_rect(hwnd)
        self._activate(hwnd)
        return hwnd, rect

    def create_draft(self, materials: list[str | Path], deadline: float) -> DraftInfo:
        """Create a registered Studio draft and append real source files in order.

        This drives the verified 1.0.0.25947 home/library/timeline controls. The
        single clip is dropped on an empty timeline. Multi-file imports use
        the card's + action in reverse order as it inserts at playhead zero.
        """
        paths = [Path(item).expanduser().resolve() for item in materials]
        if not paths:
            raise CliError(EXIT_INPUT, "materials_required", "At least one material file is required")
        for path in paths:
            if not path.is_file():
                raise CliError(EXIT_INPUT, "material_missing", f"Material not found: {path}")
            if path.suffix.lower() not in {".osv", ".mp4", ".mov", ".m4v"}:
                raise CliError(EXIT_INPUT, "material_unsupported", f"Unsupported material type: {path.suffix}")

        remaining, pause = _gui_budget(deadline)
        remaining(1)
        found = find_dji_window()
        launched = not found
        if launched:
            self._launch_worker()
            found = wait_until(find_dji_window, timeout=remaining(90), interval=0.35)
            if not found:
                raise CliError(EXIT_UNSUPPORTED, "studio_window_timeout", "DJI Studio did not expose a window after launch")
            pause(4.5)
        hwnd, rect = found
        self._check_worker(hwnd)
        self._activate(hwnd)
        if launched:
            active = self._start_clean(hwnd)
        else:
            self._clear_dialogs(hwnd)
            active = studio.active_draft_ids()
        if active:
            raise CliError(
                EXIT_UNSUPPORTED, "another_draft_active",
                f"Creating a draft requires Studio's home screen; close active draft(s) {active} first.",
            )
        self._activate(hwnd)
        existing_ids = {int(row["id"]) for row in studio.discover_drafts()}
        rect = self._refresh_rect(hwnd)
        self._click(rect, 2236, 390)  # 创建项目
        new_ids = wait_until(
            lambda: [item for item in studio.active_draft_ids() if item not in existing_ids],
            timeout=remaining(18), interval=0.25,
        )
        if not new_ids:
            raise CliError(EXIT_EXPORT, "create_draft_failed", "Studio did not create a new draft")
        draft_id = int(new_ids[-1])
        pause(3.5)

        # Import the complete selection through the native multi-file dialog.
        for _ in range(2):
            self._activate(hwnd)
            self._click(self._refresh_rect(hwnd), 644, 328)
            dialog = wait_until(lambda: import_dialog(hwnd), timeout=remaining(5))
            if dialog:
                break
        if not dialog:
            raise CliError(EXIT_EXPORT, "import_dialog_missing", "Studio did not open the file picker")
        picker, _ = dialog
        pause(1.2)
        quoted = str(paths[0]) if len(paths) == 1 else " ".join(f'"{path}"' for path in paths)
        owner_pid = window_pid(hwnd)
        if not submit_import_dialog(picker, quoted):
            raise CliError(EXIT_EXPORT, "import_controls_missing", "Could not verify the selected file names")
        if not wait_until(lambda: all(w[0] != picker for w in list_visible_windows()), remaining(8)):
            raise CliError(EXIT_EXPORT, "import_not_accepted", "Studio file picker remained open")
        # Studio reads metadata/proxies before the thumbnail cards become
        # draggable. Existing LRF proxies make this typically 8–15 seconds.
        pause(15.0 if len(paths) <= 2 else min(45, 12 + 2 * len(paths)))

        hwnd = self._editor_after_import(owner_pid, rect, remaining(30))
        added = 0
        edge = 0
        headless = message_mode()
        # GUI: + inserts at playhead zero, so clips go in reverse order.
        # Headless: hover-only + cannot be clicked by message, but Studio's
        # QML drag works, so clips are dragged in order and appended.
        order = range(len(paths)) if headless else range(len(paths) - 1, -1, -1)
        for original_index in order:
            self._activate(hwnd)
            x, y, requested_edge = _library_card(original_index, len(paths))
            rect = self._refresh_rect(hwnd)
            if requested_edge != edge:
                wheel(*self._point(rect, 820, 850), requested_edge * 12000)
                pause(1.2)
                edge = requested_edge
            self._click(rect, x, y)
            pause(0.75)
            if len(paths) == 1 or headless:
                # An empty timeline accepts a drop anywhere on the track; later
                # clips are dropped past the end of the existing ones to append.
                if added == 0:
                    target = self._point(rect, 1300, 1680)
                else:
                    target = self._timeline_append_point(hwnd)
                drag_slow(*self._point(rect, x, y), *target)
                pause(6.0)
                if added == 0:
                    # Dismiss the first-panorama-clip tutorial if this profile has
                    # not seen it yet. The exit point is harmless on an empty panel.
                    self._click(rect, 762, 1164)
                    pause(0.8)
            else:
                plus = self._point(rect, x + 122, y + 48)
                if requested_edge:
                    # Verify the hover affordance before clicking a scrolled card.
                    move(*plus)
                    pause(0.45)
                    red, green, blue = pixel_rgb(*plus)
                    if not (red > 185 and green < 100 and blue < 130):
                        raise CliError(EXIT_EXPORT, "library_card_not_visible",
                                       "Expected insert control was not visible", index=original_index)
                click(*plus)
                pause(5.0)
            added += 1

            def has_added_clips() -> DraftInfo | None:
                try:
                    current = studio.read_draft(draft_id)
                except CliError:
                    return None
                return current if len(current.fragments) >= added else None

            current = wait_until(has_added_clips, timeout=remaining(26), interval=0.5)
            if not current:
                raise CliError(EXIT_EXPORT, "timeline_add_failed", f"Studio did not add material {original_index + 1} to the timeline")
            # In a fresh library Studio can keep the entire import selected.
            # One + then inserts all clips. Let the final verifier check them.
            if len(current.fragments) == len(paths):
                break
            inserted = paths[: original_index + 1] if headless else paths[original_index:]
            expected = [studio.normalize_win_path(p) for p in inserted]
            if [studio.normalize_win_path(p) for p in current.fragments] != expected:
                raise CliError(EXIT_EXPORT, "timeline_order_mismatch", "Unexpected clips after insertion",
                               expected=expected, actual=current.fragments)

        def final_ready() -> DraftInfo | None:
            try:
                current = studio.read_draft(draft_id)
            except CliError:
                return None
            return current if len(current.fragments) == len(paths) else None

        final = wait_until(final_ready, timeout=remaining(25), interval=0.5)
        if not final:
            raise CliError(EXIT_EXPORT, "timeline_count_mismatch", "Timeline fragment count did not match the imported material count")
        verify_draft(Path(final.project_path), paths)
        remaining(1)
        return final

    def _editor_after_import(self, owner_pid: int, previous: WindowRect, timeout: float) -> int:
        # Qt can recreate the editor or briefly stop painting while it indexes media.
        def editor():
            found = find_dji_window()
            if not found or not owner_pid or window_pid(found[0]) != owner_pid:
                return None
            hwnd, rect = found
            if (rect.width, rect.height) != (previous.width, previous.height):
                return None
            self._check_worker(hwnd)
            return hwnd if self._backdrop(hwnd) != "blank" else None

        hwnd = wait_until(editor, timeout=timeout, interval=0.4)
        if not hwnd:
            raise CliError(EXIT_UNSUPPORTED, "studio_window_lost",
                           "The original Studio editor did not recover after import", pid=owner_pid)
        self._clear_dialogs(hwnd)
        return hwnd

    def _timeline_append_point(self, hwnd: int) -> tuple[int, int]:
        """Screen point just past the last clip on the main track (headless).

        A drop inside an existing clip is ignored by Studio, so the clip
        header band (BASE y=1602) is scanned in one PrintWindow capture; while
        clips reach the right edge of the visible track, the timeline is
        zoomed out with Studio's TrackShrink shortcut ("-").
        """
        lane_y, left, right = 1602, 300, 3570          # BASE layout, track area
        for _ in range(16):
            rect = self._refresh_rect(hwnd)
            xs = list(range(left, right + 1, 10))
            samples = window_pixels(hwnd, [self._point(rect, x, lane_y) for x in xs]
                                    + [self._point(rect, 1500, 1880)])     # empty area below the track
            background = samples.pop()
            filled = [x for x, rgb in zip(xs, samples)
                      if sum(abs(a - b) for a, b in zip(rgb, background)) > 60]
            if not filled:
                raise CliError(EXIT_EXPORT, "timeline_not_found", "Could not locate the clips on the timeline")
            end = max(filled)
            if end < right - 120:
                return self._point(rect, min(end + 60, right - 40), 1680)
            press("-")
            time.sleep(0.6)
        raise CliError(EXIT_EXPORT, "timeline_zoom_limit", "The timeline end stayed outside the visible track")

    def mark_full_range(self, draft: DraftInfo, deadline: float) -> DraftInfo:
        """Select the complete registered timeline through Studio's native I mark."""
        remaining, pause = _gui_budget(deadline)
        current = studio.read_draft(draft.root)
        if current.range_enabled and current.range_in == 0 and current.range_out == current.timeline_ticks and current.range_out > current.range_in:
            return current
        if current.timeline_ticks <= 0:
            raise CliError(EXIT_INPUT, "timeline_empty", "Draft timeline has no clips")

        def keys() -> None:
            # Home is exact; clicking the 00:00 ruler can quantize two frames to
            # the right. A fresh native draft has a disabled range at frame zero.
            press("home")
            pause(0.8)
            press("i")
            pause(0.6)

        # A shortened range must never be reported as a full export.
        updated = self._mark_region(
            draft, keys, lambda now: now.range_enabled and now.range_in == 0
            and now.range_out == now.timeline_ticks and now.range_out > now.range_in, remaining(24))
        if not updated:
            latest = studio.read_draft(draft.root)
            raise CliError(
                EXIT_EXPORT, "range_not_applied", "Studio did not mark the complete timeline",
                expected={"rangeIn": 0, "rangeOut": latest.timeline_ticks},
                actual={"enable": latest.range_enabled, "rangeIn": latest.range_in, "rangeOut": latest.range_out},
            )
        return updated

    @staticmethod
    def _refresh_rect(hwnd: int) -> WindowRect:
        found = find_dji_window()
        if not found or found[0] != hwnd:
            raise CliError(EXIT_UNSUPPORTED, "studio_window_lost", "DJI Studio window disappeared")
        return found[1]

    def _drive_range(self, draft: DraftInfo, start_tick: int, end_tick: int) -> DraftInfo:
        if start_tick < 0 or end_tick <= start_tick or start_tick % 1000 or end_tick % 1000:
            raise CliError(EXIT_INPUT, "invalid_range", "Range must use non-negative whole timeline frames at 30 fps")
        start_frame, end_frame = start_tick // 1000, end_tick // 1000
        # I / O are Studio's native mark-in and mark-out shortcuts. The project
        # timeline advances one frame per Right key at its 30 fps project rate.
        def keys() -> None:
            press("home")
            time.sleep(0.25)
            repeat_key("right", start_frame)
            press("i")
            time.sleep(0.18)
            press("o")
            time.sleep(0.18)
            repeat_key("right", end_frame - start_frame)
            press("o")
            time.sleep(0.35)

        updated = self._mark_region(
            draft, keys, lambda now: now.range_enabled and now.range_in == start_tick and now.range_out == end_tick, 22.0)
        if not updated:
            current = studio.read_draft(draft.root)
            raise CliError(
                EXIT_EXPORT,
                "range_not_applied",
                "Studio did not persist the requested marked region",
                expected={"rangeIn": start_tick, "rangeOut": end_tick},
                actual={"enable": current.range_enabled, "rangeIn": current.range_in, "rangeOut": current.range_out},
            )
        return updated

    def _set_output_folder(self, rect: WindowRect, folder: Path, preset: str) -> None:
        desired = studio.normalize_win_path(folder)
        if studio.normalize_win_path(studio.read_setting_export_folder() or "") == desired:
            return
        owner = find_dji_window()
        if not owner:
            raise CliError(EXIT_EXPORT, "studio_window_lost", "Studio not visible")
        overlay = studio_overlay(*owner)
        y = 806 if preset in PANORAMA_PRESETS else 698
        if overlay:
            overlay_click(overlay, *self._point(rect, 2540, y))
        else:
            self._click(rect, 2550, y)
        dialog = wait_until(lambda: import_dialog(owner[0], folder=True), 6)
        if not dialog:
            windows = [(title[:45], cls, bounds.width, bounds.height)
                       for _, pid, title, cls, bounds in list_visible_windows()
                       if pid == window_pid(owner[0]) and bounds.width > 300]
            raise CliError(EXIT_EXPORT, "folder_picker_missing", "Studio did not open its folder picker", windows=windows)
        picker, _ = dialog
        activate_window(picker)
        time.sleep(0.8)
        if not submit_import_dialog(picker, str(folder), folder=True):
            raise CliError(EXIT_EXPORT, "folder_unconfirmed", "Cannot verify the export folder field")
        if not wait_until(lambda: all(w[0] != picker for w in list_visible_windows()), 8):
            raise CliError(EXIT_EXPORT, "folder_not_accepted", "Studio has not accepted the export directory")
        time.sleep(0.8)

    def export(self, spec: JobSpec, deadline: float, target_range: tuple[int, int] | None = None) -> NativeTask:
        if not spec.staging_path:
            raise CliError(EXIT_UNSUPPORTED, "staging_required", "Native export needs a unique staging path")
        draft = studio.read_draft(spec.input)
        if spec.metadata.get("raw_request") and draft.fingerprint != spec.source_fingerprint:
            raise CliError(EXIT_INPUT, "draft_changed", "The original source draft has changed")
        if draft.draft_id < 1:
            raise CliError(EXIT_INPUT, "draft_not_registered", f"Draft {spec.input!r} is not registered with this Studio installation")
        hwnd, rect = self.ensure_draft_open(draft, timeout=max(5.0, min(self.launch_timeout, deadline - time.monotonic())))

        if target_range is not None:
            if not draft.range_enabled and target_range == (0, draft.timeline_ticks):
                draft = self.mark_full_range(draft, deadline)
            elif not (draft.range_enabled and draft.range_in == target_range[0] and draft.range_out == target_range[1]):
                draft = self._drive_range(draft, *target_range)
        elif not draft.range_enabled or draft.range_ticks <= 0:
            raise CliError(EXIT_INPUT, "marked_region_required", "The draft has no marked region. Pass --range START:END or mark a region in Studio.")
        expected_duration = (target_range[1] - target_range[0]) / 30000.0 if target_range else draft.duration_seconds
        if abs(expected_duration - spec.expected_duration) > 1e-6:
            raise CliError(EXIT_INPUT, "range_changed", "Draft range changed while preparing the export")

        staging = Path(spec.staging_path)
        staging.parent.mkdir(parents=True, exist_ok=True)
        before_id = studio.max_compose_id()
        self._activate(hwnd)
        rect = self._refresh_rect(hwnd)
        self._cancel_open_dialog(rect)
        self._clear_dialogs(hwnd)
        def settings_surface():
            overlay = studio_overlay(hwnd, rect)
            return (overlay or hwnd) if self._dialog_open(rect) else None

        self._click(rect, 3170, 100)  # 导出
        surface = wait_until(settings_surface, timeout=5.0, interval=0.15)
        if not surface:
            if studio_overlay(hwnd, rect):
                raise CliError(EXIT_EXPORT, "export_layout_unknown", "Unrecognised Studio overlay; nothing submitted")
            # Focus loss is the common cause after another desktop app changed
            # foreground state. Re-activate and retry the single idempotent click.
            self._clear_dialogs(hwnd)
            self._activate(hwnd)
            self._click(rect, 3170, 100)
            surface = wait_until(settings_surface, timeout=5.0, interval=0.15)
            if not surface:
                raise CliError(EXIT_EXPORT, "export_dialog_not_open", "DJI Studio did not open its export settings dialog")
        time.sleep(0.35)

        if spec.preset in PANORAMA_PRESETS:
            # Native panoramic video mode inserts a 媒体类型 row and changes
            # the layout of the resolution menu.
            self._click(rect, 2262, 472)
            time.sleep(0.8)
            # Select explicitly because Studio remembers the last resolution.
            self._click(rect, 2560, 1170)
            time.sleep(0.45)
            self._click(rect, 2100, 1430 if spec.preset == PANORAMA_8K else 1350)
            time.sleep(0.5)
        else:
            self._click(rect, 2010, 472)
            time.sleep(0.45)

        self._activate(hwnd)
        self._set_output_folder(rect, staging.parent, spec.preset)
        self._activate(hwnd)
        if not self._dialog_open(rect):
            raise CliError(EXIT_EXPORT, "export_dialog_lost", "Export dialog lost before submission")
        name_y = 694 if spec.preset in PANORAMA_PRESETS else 590
        if surface != hwnd:
            overlay_click(surface, *self._point(rect, 2150, name_y))
        else:
            self._click(rect, 2150, name_y)
        time.sleep(0.16)
        paste_text(staging.stem, settle=0.2)
        time.sleep(0.25)
        if surface != hwnd:
            overlay_click(surface, *self._point(rect, 2490, 1652))
        else:
            self._click(rect, 2490, 1652)  # 导出 dialog submit

        row: dict | None = None
        observed_states: list[int] = []
        watch = _StudioWatch(staging)
        submitted = time.monotonic()
        while time.monotonic() < deadline:
            rows = studio.compose_rows_for_output(staging)
            row = next((item for item in reversed(rows) if int(item["id"]) > before_id), None)
            if row is None:
                watch.check(None)
                if time.monotonic() - submitted > 15.0 and self._backdrop(hwnd) == "dim":
                    # For example a low-disk warning: Studio has not queued anything.
                    raise CliError(EXIT_EXPORT, "export_not_submitted",
                                   "DJI Studio did not queue the export; a dialog is still open in front of it")
                time.sleep(0.22)
                continue
            state = int(row["state"])
            if not observed_states or observed_states[-1] != state:
                observed_states.append(state)
            if state == 2:
                return NativeTask(**{**studio.compose_task(row).__dict__, "details": {**row, "observed_states": observed_states}})
            if state not in (0, 1):
                raise CliError(EXIT_EXPORT, "native_export_failed", f"Studio reported export state {state}", native_state=state, row=row)
            watch.check(row)
            time.sleep(0.2)

        raise CliError(
            EXIT_TIMEOUT,
            "native_export_timeout",
            "DJI Studio did not reach a successful terminal state before the timeout",
            staging_path=str(staging),
            native_row=row,
            observed_states=observed_states,
        )

    def wait_existing(self, spec: JobSpec, deadline: float, orphan_grace: float = 8.0) -> NativeTask | None:
        """Reconcile an interrupted/timed-out CLI invocation with Studio's queue.

        The native queue row is authoritative. This never submits a second task;
        if no row or staging artifact appears within the short grace period, the
        caller may decide that the original click never started a task.
        """
        staging = Path(spec.staging_path or "")
        started = time.monotonic()
        observed: list[int] = []
        original = spec.metadata.get("native_row") or {}
        rows: list[dict] = []
        watch = _StudioWatch(staging)
        idle_since = None
        while time.monotonic() < deadline:
            rows = studio.compose_rows_for_output(staging)
            if original.get("id") is not None:
                rows = [row for row in rows if row["id"] == original["id"]
                        and (not original.get("exportId") or row.get("exportId") == original["exportId"])]
            if rows:
                row = rows[-1]
                state = int(row["state"])
                if not observed or observed[-1] != state:
                    observed.append(state)
                if state == 2:
                    task = studio.compose_task(row)
                    task.details = {**row, "observed_states": observed, "reconciled": True}
                    return task
                if state not in (0, 1):
                    raise CliError(EXIT_EXPORT, "native_export_failed", f"Original Studio task reported state {state}", native_state=state, row=row)
                watch.check(row)
                # A restarted Studio puts an interrupted task back to "waiting"
                # and leaves it there until the next export is submitted.
                if state == 0 and not studio.query_database("SELECT id FROM composeList WHERE state=1"):
                    idle_since = idle_since or time.monotonic()
                    if time.monotonic() - idle_since > 30.0:
                        raise CliError(EXIT_TIMEOUT, "native_queue_idle",
                                       "Studio's export queue is not running; the task will not finish by itself",
                                       staging_path=str(staging), native_row=row)
                else:
                    idle_since = None
            elif original.get("id") is None and not staging.exists() and time.monotonic() - started > orphan_grace:
                return None
            time.sleep(0.25)
        raise CliError(
            EXIT_TIMEOUT, "native_export_timeout", "The original Studio task is still not terminal",
            staging_path=str(staging), observed_states=observed, native_row=rows[-1] if rows else None,
        )
