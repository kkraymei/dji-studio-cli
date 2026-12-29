"""Driving DJI Studio 1.2.45 on macOS.

Same job as :class:`backend.StudioGuiBackend`, whose queue waiting and recovery
this inherits, but Studio is driven differently:

* The window is set to 1280x720 points, so positions hold on any screen and
  scaling. All positions here are points relative to the window's corner.
* What the accessibility tree names (material cards, the export panel, file
  panels) is found there. Studio's own buttons report success for AXPress but
  ignore it, so they are clicked with the real mouse.
* Studio only paints while its window is on screen, so ``--headless`` puts it
  on a private display (macos.py, silent mode). Without it, input is refused
  unless Studio is in front.
* The marked region is not saved in the draft. It is marked for every export
  and checked in Studio's queue row, which records the exported range.
"""
from __future__ import annotations

import contextlib
import subprocess
import time
from collections import Counter
from pathlib import Path

from . import HEVC8_PRESET, PANORAMA_8K, PANORAMA_PRESETS, macos, studio
from .backend import StudioGuiBackend, _gui_budget, _near, _StudioWatch
from .draft_verify import verify_draft
from .errors import CliError, EXIT_EXPORT, EXIT_INPUT, EXIT_TIMEOUT, EXIT_UNSUPPORTED
from .headless import save_failure_screenshot
from .host import same_name_key
from .macos import Element, WindowRect, wait_until
from .models import DraftInfo, JobSpec, NativeTask

GREY, LIGHT = (104, 105, 109), (237, 236, 236)
CREATE_PROJECT = (749, 133)
IMPORT = (170, 108)
TIMELINE = (330, 612)  # the main track, right of its start
TRACK_START, EMPTY_TIMELINE = 84, (700, 685)
LIBRARY = (130, 130, 430, 465)  # visible part of the material cards
FIRST_CARD, CARD_STEP = (318, 330), (152, 198)
CARDS_BOTTOM = 640  # lowest middle of a card that is wholly in view


# The export dialog: rows and list entries as Studio 1.2.45 shows them, top to bottom.
ROW, ENTRY = 44, 32
RESOLUTIONS = {"panorama": ["4K", "6K", "8K"], "video": ["720P", "1080P", "2.7K", "4K"]}
BITRATES = ["lower", "recommended", "higher", "custom"]
RANGES = ["marked region", "whole timeline"]
MARKED = 1  # composeRange of a queue row for the marked region
RANGE_ROW = -149  # points from the resolution row
LAST_VISIBLE = 4  # of the frame rates, whose last entry is 60 fps
# The same choices as Studio's settings file records them.
RECORDED = {"4K": "8", "6K": "12", "8K": "14", "60 fps": "5", "higher": "2", "marked region": "1"}


def _center(rect: WindowRect) -> tuple[int, int]:
    return (rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2


class MacStudioBackend(StudioGuiBackend):
    """See the module text. ``name`` stays the same: the ledger and the queue logic key on it."""

    export_folder: Path | None = None  # where the coming export goes; known before Studio is started

    # --- window ---------------------------------------------------------------------------

    def _launch_worker(self) -> None:
        if self.export_folder and not macos.studio_pids():
            studio.preset_export_folder(self.export_folder)  # else _set_folder chooses it in the dialog
        # Silent: not brought to the front, and hidden until its window is on the private display.
        # The variable stops Qt from bringing the whole program forward whenever Studio raises its window.
        silent = ["-g", "-j", "--env", "QT_MAC_SET_RAISE_PROCESS=0"] if macos.message_mode() else []
        subprocess.run(["/usr/bin/open", *silent, self.install["install_dir"]], capture_output=True, timeout=30)
        if silent:
            wait_until(macos.studio_pids, 15.0, 0.1)
            macos.remember_silent_studio()

    def _activate(self, hwnd: int) -> None:
        if not macos.input_desktop_available():
            raise CliError(EXIT_UNSUPPORTED, "desktop_locked", "The screen is locked; unlock it before using DJI Studio")
        macos.set_input_target(hwnd)
        if not macos.activate_window(hwnd):
            raise CliError(EXIT_UNSUPPORTED, "focus_lost",
                           "macOS did not bring DJI Studio to the front; no input was sent. Click its window once and retry.")

    @contextlib.contextmanager
    def _foreground(self):
        """Borrow the foreground and the pointer; give both back afterwards. Silent mode takes neither."""
        if macos.message_mode():
            yield
            return
        before, pointer = macos.foreground_pid(), macos.pointer()
        try:
            yield
        except CliError as exc:
            if exc.exit_code in (EXIT_EXPORT, EXIT_UNSUPPORTED):
                save_failure_screenshot("studio")  # now, while it still shows the problem
            raise
        finally:
            window = macos.find_dji_window()
            if window and macos.foreground_pid() == macos.window_pid(window[0]):
                macos.place_pointer(*pointer)
                if before and before != macos.window_pid(window[0]):
                    macos.bring_forward(before)

    def _at(self, x: float, y: float) -> tuple[int, int]:
        """The screen point of a position in the window."""
        return self._rect.left + x, self._rect.top + y

    def _send(self, action) -> None:
        """Run an input action that may be repeated from its start; take the foreground back if it was lost.

        Losing it stops the action before any key or click goes elsewhere.
        """
        for last in (False, False, True):
            try:
                action()
                return
            except CliError as exc:
                if last or exc.error_code != "focus_lost":
                    raise
            self._activate(macos.find_dji_window()[0] if macos.find_dji_window() else 0)

    def _click(self, x: float, y: float) -> None:
        self._send(lambda: macos.click(x, y))

    def _press(self, combo: str, pid: int = 0) -> None:
        self._send(lambda: macos.press(combo, pid=pid))

    def _click_at(self, x: float, y: float) -> None:
        self._click(*self._at(x, y))

    def _click_element(self, element: Element) -> None:
        self._click(*_center(element.rect))

    def _open_studio(self, timeout: float) -> tuple[int, bool]:
        """Studio's window in front, at the verified size, with nothing in front of its content."""
        granted = macos.permissions()
        if not all(granted.values()):
            missing = " and ".join(name.replace("_", " ") for name, allowed in granted.items() if not allowed)
            raise CliError(EXIT_UNSUPPORTED, "permission_missing",
                           f"macOS does not let this program use {missing}. "
                           + macos.permission_advice([name for name, allowed in granted.items() if not allowed]),
                           permissions=granted)
        if not macos.message_mode() and macos.accessibility_limited():
            raise CliError(EXIT_UNSUPPORTED, "permission_limited", macos.LIMITED + macos.permission_advice(["accessibility"]))
        launched = not macos.studio_pids()
        if macos.message_mode():
            if launched:
                self._launch_worker()
            self._show_on_stage(timeout)
        elif launched or not macos.find_dji_window():
            self._launch_worker()
        found = wait_until(macos.find_dji_window, timeout, 0.35)
        if not found:
            raise CliError(EXIT_UNSUPPORTED, "studio_window_timeout", "DJI Studio did not expose a window after launch")
        hwnd = found[0]
        path = macos.window_process_path(hwnd)
        if path and Path(path).resolve() != Path(self.install["worker"]).resolve():
            raise CliError(EXIT_UNSUPPORTED, "unexpected_studio_process", f"Running Studio is {path}; expected {self.install['worker']}")
        if launched:
            time.sleep(4.0)
        self._activate(hwnd)
        self._fit(hwnd)
        self._clear_dialogs(hwnd)
        if launched:
            # The list of open drafts on disk is the last session's until the new
            # one has written it (after a crash: until its prompt is declined).
            wait_until(lambda: not studio.active_draft_ids(), 8.0, 0.3)
            self._clear_dialogs(hwnd)
        return hwnd, launched

    @staticmethod
    def _show_on_stage(timeout: float) -> None:
        """Silent mode: put Studio's hidden window on the private display, and only then show it."""
        def moved() -> bool:
            for window in macos.studio_elements():
                rect = window.rect
                if rect and rect.width > 500:
                    if stage.left <= rect.left and stage.top <= rect.top:
                        return True
                    window.set_frame(stage.left + (stage.width - macos.WINDOW_SIZE[0]) // 2, stage.top + macos.MENU_BAR,
                                     *macos.WINDOW_SIZE)
            return False
        stage = macos.stage()
        # A Studio that is still starting ignores the request to show itself.
        if (not wait_until(moved, timeout, 0.2)
                or not wait_until(lambda: macos.show_studio(True) or macos.studio_shown(), 15.0, 0.3)):
            raise CliError(EXIT_UNSUPPORTED, "studio_window_timeout", "DJI Studio did not show a window on the private display")

    def _fit(self, hwnd: int) -> None:
        width, height = macos.WINDOW_SIZE

        def fitted() -> WindowRect | None:
            window = macos.main_window()
            rect = window.rect if window and window.window_id == hwnd else None
            return rect if rect and (rect.width, rect.height) == (width, height) and inside(rect) else None

        def inside(rect: WindowRect) -> bool:
            return (stage.left <= rect.left and stage.top <= rect.top and rect.right <= stage.right
                    and rect.bottom <= stage.bottom)
        stage = macos.stage()
        rect = fitted()
        if not rect:
            window = macos.main_window()
            if window:
                window.set_frame(stage.left + (stage.width - width) // 2, stage.top + macos.MENU_BAR, width, height)
            rect = wait_until(fitted, 4.0, 0.2)
            time.sleep(0.5)  # the content follows the new size
        if not rect:
            raise CliError(EXIT_UNSUPPORTED, "window_size", f"DJI Studio's window could not be set to {width}x{height} points; "
                           "leave full screen and use a display at least that large")
        self._rect = rect

    # --- dialogs --------------------------------------------------------------------------

    @staticmethod
    def _overlay() -> Element | None:
        """The window Studio draws its own dialogs in, while there is one."""
        return next((window for window in macos.studio_elements() if window.title == macos.OVERLAY), None)

    @staticmethod
    def _file_panel() -> Element | None:
        """An open file or folder panel of the system."""
        for window in macos.studio_elements():
            for element in [window, *window.children]:
                if element.get("AXIdentifier") == "open-panel":
                    return element
        return None

    def _clear_dialogs(self, hwnd: int, timeout: float = 8.0) -> int:
        """Decline every dialog in front of Studio; stop with a clear error on an unknown one."""
        for closed in range(8):
            self._refuse_system_prompt()
            panel = self._file_panel()
            if panel:
                self._press_in(panel, "CancelButton")
                wait_until(lambda: not self._file_panel(), 3.0)
                continue
            other = next((window for window in macos.studio_elements()
                          if window.title != macos.OVERLAY and window.window_id != hwnd), None)
            if other:
                # Sparkle's update window: closing it is "later". Never its buttons.
                button = other.element("AXCloseButton") if other.get("AXIdentifier") == "SUUpdateAlert" else None
                if not button:
                    texts = [str(item.get("AXValue")) for item in other.walk(60) if item.role == "AXStaticText"]
                    raise self._blocked(title=other.title, text=" | ".join(texts)[:500])
                button.perform()
                time.sleep(0.8)
                continue
            if not self._overlay():
                return closed
            # A dialog fading in, or a loading mask, has nothing to click yet.
            point = wait_until(lambda: not self._overlay() or self._dismiss_point(hwnd), timeout, 0.4)
            if point is True:
                continue
            if not point:
                raise self._blocked()
            self._click(*point)
            wait_until(lambda: not self._overlay(), 2.0, 0.2)
        raise self._blocked()

    @staticmethod
    def _refuse_system_prompt() -> None:
        text = macos.system_prompt()
        if text:
            raise CliError(EXIT_UNSUPPORTED, "system_prompt",
                           f"macOS is asking something about DJI Studio. Answer it yourself, then retry. It says: {text[:300]}")

    @staticmethod
    def _blocked(**details) -> CliError:
        return CliError(EXIT_EXPORT, "studio_dialog_blocking",
                        "DJI Studio is showing a dialog this tool does not recognise; nothing was clicked. "
                        "Answer it once in Studio, then retry.", **details)

    def _dismiss_point(self, hwnd: int) -> tuple[int, int] | None:
        """Where to click to decline Studio's own dialog, or None if it is not recognised.

        Only the title bar's round close button or the grey (negative) button:
        the coloured one can act, e.g. delete a draft in the recovery prompt.
        """
        overlay = self._overlay()
        if not overlay:
            return None
        controls = overlay.children
        queue = [item for item in controls if item.role == "AXGroup" and len(item.children) == 2
                 and all(child.role == "AXRadioButton" for child in item.children)]
        if queue and not any(item.role == "AXButton" for item in controls):
            return self._at(640, 57)  # the export queue's popover: any click beside it closes it
        for item in controls:
            rect = item.rect
            if item.role == "AXButton" and rect and (rect.width, rect.height) == (12, 12):
                return _center(rect)
        picture = self._picture(overlay.window_id)
        if not picture:
            return None
        for fill in (GREY, LIGHT):  # dark dialogs; the white balloons of the tutorials
            point = self._button(picture, fill)
            if point:
                return self._at(*point)
        return None

    @staticmethod
    def _picture(window: int):
        """A picture of a window at its full size; None while macOS animates or shrinks it."""
        picture = macos.picture(window)
        return picture if picture and (picture.width, picture.height) == macos.WINDOW_SIZE else None

    @staticmethod
    def _button(picture, fill: tuple[int, int, int]) -> tuple[int, int] | None:
        """Middle of the one 88x28 button of this colour; None for any other shape."""
        hits = [(x, y) for y in range(40, picture.height - 20, 4) for x in range(0, picture.width, 4)
                if _near(picture.pixel(x, y), fill, 3)]
        rows = Counter(y for _, y in hits)
        full = [y for y, count in rows.items() if count >= 12]
        if not full:
            return None
        left = min(x for x, y in hits if y == min(full))
        block = [(x, y) for x, y in hits if left - 4 <= x < left + 96 and min(full) - 6 <= y < min(full) + 32]
        width = max(x for x, _ in block) - min(x for x, _ in block)
        height = max(y for _, y in block) - min(y for _, y in block)
        if not (68 <= width <= 92 and 16 <= height <= 30 and len(hits) <= len(block) + 6):
            return None
        return tuple((min(values) + max(values)) // 2 for values in zip(*block))

    @staticmethod
    def _press_in(panel: Element, identifier: str) -> bool:
        button = next((item for item in panel.walk() if item.get("AXIdentifier") == identifier), None)
        return bool(button and button.get("AXEnabled") and button.perform())

    def _choose_in_panel(self, path: Path, what: str) -> None:
        """Pick a file or folder in the system's open panel by its full path."""
        def failed(step: str) -> CliError:
            self._refuse_system_prompt()
            if macos.accessibility_limited():
                return CliError(EXIT_UNSUPPORTED, "permission_limited", f"The file panel {step}: {path}. "
                                + macos.LIMITED + macos.permission_advice(["accessibility"]))
            return CliError(EXIT_EXPORT, f"{what}_picker_failed", f"The file panel {step}: {path}")

        panel = wait_until(self._file_panel, 6.0, 0.2)
        if not panel:
            raise failed("did not open")
        time.sleep(0.6)
        service = 0
        if macos.message_mode():
            service = wait_until(lambda: macos.panel_service(panel), 4.0, 0.3)
            if not service:
                raise failed("has no process to send keys to")
        field = None
        for _ in range(3):
            self._press("cmd+shift+g", service)
            field = wait_until(lambda: next((item for item in panel.walk() if item.get("AXIdentifier") == "PathTextField"), None), 2.5, 0.25)
            if field:
                break
        if not field:
            raise failed("did not accept a path")
        field.set_text("AXValue", str(path))
        time.sleep(0.5)
        if studio.normalize_win_path(field.get("AXValue") or "") != studio.normalize_win_path(path):
            raise failed("changed the path")
        self._press("enter", service)
        if not wait_until(lambda: not any(item.get("AXIdentifier") == "GoToWindow" for item in panel.children + [
                child for item in panel.children for child in item.children]), 4.0, 0.2):
            raise failed("does not know the path")
        time.sleep(0.8)
        if not wait_until(lambda: self._press_in(panel, "OKButton"), 4.0, 0.3):
            raise failed("cannot open this item")
        if not wait_until(lambda: not self._file_panel(), 8.0, 0.2):
            raise failed("stayed open")

    # --- drafts -----------------------------------------------------------------------------

    def ensure_draft_open(self, draft: DraftInfo, timeout: float = 45.0) -> tuple[int, WindowRect]:
        hwnd, _launched = self._open_studio(timeout)
        active = studio.active_draft_ids()
        if active and active != [draft.draft_id]:
            raise CliError(EXIT_UNSUPPORTED, "another_draft_active",
                           f"Studio currently has draft(s) {active} open. Close them in the application before running the CLI.",
                           active_drafts=active)
        if not active:
            order = studio.drafts_by_recency()
            if draft.draft_id not in order:
                raise CliError(EXIT_INPUT, "draft_not_registered", f"Draft {draft.draft_id} is not in Studio's draft list")
            index = order.index(draft.draft_id)
            opened = self._leave_home(self._reveal_card(hwnd, index), studio.active_draft_ids, min(timeout, 35.0))
            if not opened:
                raise CliError(EXIT_UNSUPPORTED, "draft_open_timeout",
                               f"Could not open draft {draft.name!r} from recent-project card {index + 1}")
            if opened != [draft.draft_id]:
                raise CliError(EXIT_EXPORT, "wrong_draft_opened",
                               f"Studio opened draft(s) {opened} instead of {draft.draft_id}; nothing was exported. Close it in Studio and retry.",
                               expected=draft.draft_id, opened=opened, card_index=index)
            time.sleep(2.5)
            self._clear_dialogs(hwnd)
        self._activate(hwnd)
        return hwnd, self._rect

    def _leave_home(self, position: tuple[int, int], opened, timeout: float):
        """Click something on the home screen until ``opened()`` reports a draft.

        A window that has only just appeared can swallow the first click. It is
        repeated only while the home screen is still there.
        """
        ends = time.monotonic() + timeout
        while time.monotonic() < ends:
            if not self._in_editor():
                self._click_at(*position)
            found = wait_until(opened, min(5.0, max(0.1, ends - time.monotonic())), 0.25)
            if found:
                return found
        return opened()

    @staticmethod
    def _in_editor() -> bool:
        window = macos.main_window()
        return bool(window) and any(item.get("AXDescription") == "filmexport_exportentrance" for item in window.children)

    @staticmethod
    def _recent_card_at(index: int) -> tuple[int, int]:
        """Position of a card on the unscrolled home screen; from the third row on it is out of sight."""
        columns = (macos.WINDOW_SIZE[0] - 298 - 1) // CARD_STEP[0]
        row, column = divmod(index, columns)
        return FIRST_CARD[0] + column * CARD_STEP[0], FIRST_CARD[1] + row * CARD_STEP[1]

    def _reveal_card(self, hwnd: int, index: int) -> tuple[int, int]:
        """Scroll the home screen until a card can be clicked; its position then.

        How far a wheel step goes is measured in the picture. A mistake cannot
        export another draft: the opened one is compared with the wanted one.
        """
        x, y = self._recent_card_at(index)
        picture = self._picture(hwnd)
        for _ in range(400):
            if y <= CARDS_BOTTOM:
                return x, y
            before = picture
            self._send(lambda: macos.wheel(*self._at(FIRST_CARD[0], 500), -2))
            time.sleep(0.35)
            moved, last = 0, None
            for _ in range(10):  # until it stands still
                picture = self._picture(hwnd)
                moved = self._scrolled(before, picture) if before and picture else 0
                if moved and moved == last:
                    break
                last = moved
                time.sleep(0.12)
            if not moved:
                break
            y -= moved
        raise CliError(EXIT_UNSUPPORTED, "recent_draft_not_visible",
                       f"Draft is recent-project card {index + 1}, which could not be scrolled into view. "
                       "Open it once in Studio so it becomes the most recent draft.", card_index=index)

    @staticmethod
    def _scrolled(before, after) -> int:
        """How many points the cards moved up between two pictures (less than one row)."""
        shifts, rows = range(0, CARD_STEP[1] - 30), range(300, 480)

        def green(picture, y: int) -> bytes:
            start = y * picture.width * 4 + 1
            return picture.data[start + 262 * 4:start + 1230 * 4:23 * 4]
        old = [green(before, y) for y in range(rows.start, rows.stop + shifts.stop)]
        new = [green(after, y) for y in rows]
        best, least = 0, None
        for shift in shifts:
            total = 0
            for a, b in zip(old[shift:], new):
                if a != b:
                    total += sum(map(abs, map(int.__sub__, a, b)))
                if least is not None and total >= least:
                    break  # no better than a smaller shift
            else:
                best, least = shift, total
        return best

    def create_draft(self, materials: list[str | Path], deadline: float) -> DraftInfo:
        paths = [Path(item).expanduser().resolve() for item in materials]
        if not paths:
            raise CliError(EXIT_INPUT, "materials_required", "At least one material file is required")
        for path in paths:
            if not path.is_file():
                raise CliError(EXIT_INPUT, "material_missing", f"Material not found: {path}")
            if path.suffix.lower() not in {".osv", ".mp4", ".mov", ".m4v"}:
                raise CliError(EXIT_INPUT, "material_unsupported", f"Unsupported material type: {path.suffix}")
        with self._foreground():
            return self._create_draft(paths, deadline)

    def _create_draft(self, paths: list[Path], deadline: float) -> DraftInfo:
        remaining, pause = _gui_budget(deadline)
        hwnd, _launched = self._open_studio(remaining(90))
        active = studio.active_draft_ids()
        if active:
            raise CliError(EXIT_UNSUPPORTED, "another_draft_active",
                           f"Creating a draft requires Studio's home screen; close active draft(s) {active} first.")
        existing = {int(row["id"]) for row in studio.discover_drafts()}
        new = self._leave_home(CREATE_PROJECT, lambda: [item for item in studio.active_draft_ids() if item not in existing],
                               remaining(24))
        if not new:
            raise CliError(EXIT_EXPORT, "create_draft_failed", "Studio did not create a new draft")
        draft_id = int(new[-1])
        pause(2.5)
        self._clear_dialogs(hwnd)  # the first-use tutorial

        self._activate(hwnd)
        self._hand_over(paths)
        for index, path in enumerate(paths):
            card = self._import(hwnd, path, remaining)
            self._append(hwnd, card, first=index == 0, alone=len(set(paths)) == 1)
            pause(2.5)
            self._clear_dialogs(hwnd)  # e.g. the tutorial for a first panorama

        def saved() -> DraftInfo | None:
            with contextlib.suppress(CliError):
                current = studio.read_draft(draft_id)
                return current if len(current.fragments) >= len(paths) else None
            return None

        # Studio saves the first change at once and later ones when it sees fit;
        # closing the project makes it save, and leaves the home screen.
        final = wait_until(saved, remaining(5), 0.5)
        if not final:
            self._press("cmd+w")
            if not wait_until(lambda: not studio.active_draft_ids(), remaining(40), 0.3):
                raise CliError(EXIT_EXPORT, "draft_not_saved", "Studio did not close the new draft to save it")
            final = wait_until(saved, remaining(5), 0.5) or studio.read_draft(draft_id)
        verify_draft(Path(final.project_path), paths)
        remaining(1)
        return final

    def _cards(self, name: str) -> list[Element]:
        window = macos.main_window()
        return [item for item in (window.children if window else [])
                if item.role == "AXButton" and item.get("AXDescription") == "filemanage_videoitem"
                and same_name_key(item.title) == same_name_key(name)]

    def _import(self, hwnd: int, path: Path, remaining) -> Element:
        """Bring one file into the draft's library and return its card."""
        self._activate(hwnd)
        cards = self._cards(path.name)
        if cards:  # used before, or handed over; if it is another one of that name, verify_draft notices
            time.sleep(1.5)  # the thumbnail and metadata, without which it cannot be dragged
            return self._cards(path.name)[0]
        card = self._imported(path, remaining(15))
        if not card:
            self._click_at(*IMPORT)
            self._choose_in_panel(path, "import")
            card = self._imported(path, remaining(40))
        if not card:
            raise CliError(EXIT_EXPORT, "import_not_accepted", f"Studio did not import {path.name}")
        time.sleep(1.5)  # the thumbnail and metadata, without which it cannot be dragged
        return self._cards(path.name)[0]

    def _hand_over(self, paths: list[Path]) -> None:
        """Give Studio the files as Finder's "Open With" does.

        That needs no file panel, which belongs to macOS and stays closed to a
        program that may only control Studio. All at once, into the still empty
        draft: later Studio asks whether to start another one. -g leaves the
        user's program in front.
        """
        subprocess.run(["/usr/bin/open", "-g", "-a", self.install["install_dir"], *map(str, dict.fromkeys(paths))],
                       capture_output=True, timeout=30)

    def _imported(self, path: Path, limit: float) -> Element | None:
        """The file's card once Studio shows it; None if it does not in time."""
        ends = time.monotonic() + limit
        while time.monotonic() < ends:
            cards = wait_until(lambda: self._cards(path.name), 1.0, 0.25)
            if cards:
                return cards[0]
            self._refuse_system_prompt()
        return None

    def _append(self, hwnd: int, card: Element, first: bool, alone: bool = True) -> None:
        """Drag a card behind the last clip of the main track; ``alone``: it is the only one in the library."""
        self._activate(hwnd)
        left, top, right, bottom = LIBRARY
        for _ in range(40):
            x, y = _center(card.rect)
            x, y = x - self._rect.left, y - self._rect.top
            if top + 20 < y < bottom - 20:
                break
            lines = 2 if y < top + 20 else -2
            self._send(lambda: macos.wheel(*self._at((left + right) / 2, (top + bottom) / 2), lines))
            time.sleep(0.15)
        else:
            raise CliError(EXIT_EXPORT, "library_card_not_visible", f"The library does not scroll to {card.title}")
        if not alone:
            # Files that came in together are all selected, and would all be dragged.
            self._click_at(x, y - 12)
            time.sleep(0.8)  # else the drag begins as a double click
        target = TIMELINE if first else self._after_last_clip()
        self._send(lambda: macos.drag_slow(*self._at(x, y - 12), *self._at(*target)))

    def _playhead(self) -> int | None:
        """Position of the timeline's playhead in the window."""
        window = macos.main_window()
        head = next((item for item in (window.children if window else [])
                     if item.get("AXDescription") == "videoedit_timeindicator"), None)
        return (head.rect.left + head.rect.right) // 2 - self._rect.left if head and head.rect else None

    def _after_last_clip(self) -> tuple[int, int]:
        """Just past the end of the main track."""
        return self._timeline_end() + 40, TIMELINE[1]

    def _timeline_end(self) -> int:
        """Position of the end of the timeline; the End key takes the playhead there.

        It starts from Home each time: a playhead that did not move is then not
        mistaken for one that arrived.
        """
        for _ in range(20):
            hidden = False
            self._press("home")
            if wait_until(lambda: abs((self._playhead() or 0) - TRACK_START) <= 2, 1.5, 0.15):
                self._press("end")
                x = wait_until(lambda: (self._playhead() or 0) > TRACK_START + 4 and self._playhead(), 1.5, 0.15)
                hidden = not x and self._playhead() is None  # it went there, but past the visible part
            else:
                x = None
            if not x and not hidden:
                # The keyboard still belongs to another part of the window: hand it to the timeline.
                self._click_at(*EMPTY_TIMELINE)
                time.sleep(0.3)
            elif x and x < 1180:
                time.sleep(0.3)
                return self._playhead() or x
            else:
                self._press("-")  # zoom the timeline out
                time.sleep(0.4)
        raise CliError(EXIT_EXPORT, "timeline_zoom_limit", "The timeline end stayed outside the visible track")

    # --- marked region ------------------------------------------------------------------------

    def mark_full_range(self, draft: DraftInfo, deadline: float) -> DraftInfo:
        """Nothing to do yet: :meth:`export` marks the region, as Studio does not save it."""
        current = studio.read_draft(draft.root)
        if current.timeline_ticks <= 0:
            raise CliError(EXIT_INPUT, "timeline_empty", "Draft timeline has no clips")
        return current

    def _drive_range(self, draft: DraftInfo, start_tick: int, end_tick: int) -> DraftInfo:
        """Check a requested range; :meth:`export` marks it."""
        if start_tick < 0 or end_tick <= start_tick or start_tick % 1000 or end_tick % 1000:
            raise CliError(EXIT_INPUT, "invalid_range", "Range must use non-negative whole timeline frames at 30 fps")
        if end_tick > draft.timeline_ticks:
            raise CliError(EXIT_INPUT, "invalid_range",
                           f"The range ends after the draft's timeline of {draft.timeline_seconds:.3f} s")
        draft.range_in, draft.range_out, draft.range_enabled = start_tick, end_tick, True
        return draft

    def _mark(self, start_tick: int, end_tick: int, timeline_ticks: int) -> None:
        """Mark the region with Studio's I and O keys.

        A draft that is still loading swallows keys, so the playhead is looked
        at before each mark. That is good to a pixel; the queue row tells the
        exact frames afterwards.
        """
        for _ in range(3):
            end = self._timeline_end()

            def arrived(tick: int) -> bool:
                wanted = TRACK_START + (end - TRACK_START) * tick / timeline_ticks
                return bool(wait_until(lambda: abs((self._playhead() or 0) - wanted) <= 2, 3.0, 0.15))

            def forward(frames: int) -> None:
                macos.press("shift+right", frames // 10)
                macos.press("right", frames % 10)
            macos.press("home")
            if not arrived(0):
                continue
            forward(start_tick // 1000)
            if not arrived(start_tick):
                continue
            time.sleep(0.3)
            macos.press("i")
            time.sleep(0.4)
            if end_tick == timeline_ticks:
                macos.press("end")
            else:
                forward((end_tick - start_tick) // 1000)
            if not arrived(end_tick):
                continue
            time.sleep(0.3)
            macos.press("o")
            time.sleep(0.6)
            return
        raise CliError(EXIT_EXPORT, "range_not_applied", "Studio's playhead did not follow the keys; nothing was exported")

    # --- export ---------------------------------------------------------------------------------

    def export(self, spec: JobSpec, deadline: float, target_range: tuple[int, int] | None = None) -> NativeTask:
        if not spec.staging_path:
            raise CliError(EXIT_UNSUPPORTED, "staging_required", "Native export needs a unique staging path")
        draft = studio.read_draft(spec.input)
        if spec.metadata.get("raw_request") and draft.fingerprint != spec.source_fingerprint:
            raise CliError(EXIT_INPUT, "draft_changed", "The original source draft has changed")
        if draft.draft_id < 1:
            raise CliError(EXIT_INPUT, "draft_not_registered", f"Draft {spec.input!r} is not registered with this Studio installation")
        wanted = target_range or (0, draft.timeline_ticks)
        self._drive_range(draft, *wanted)
        if abs((wanted[1] - wanted[0]) / 30000.0 - spec.expected_duration) > 1e-6:
            raise CliError(EXIT_INPUT, "range_changed", "Draft range changed while preparing the export")
        staging = Path(spec.staging_path)
        staging.parent.mkdir(parents=True, exist_ok=True)
        self.export_folder = staging.parent
        self._restart_for_folder()
        before = studio.max_compose_id()
        with self._foreground():
            hwnd, _rect = self.ensure_draft_open(draft, max(5.0, min(self.launch_timeout, deadline - time.monotonic())))
            self._send(lambda: self._mark(*wanted, draft.timeline_ticks))
            self._fill_export_panel(hwnd, spec.preset, staging)
            self._click_element(self._export_buttons()[-1])
            row = wait_until(lambda: self._row(staging, before), 15.0, 0.25)
            if not row:
                stray = studio.compose_rows_after(before)
                if stray:
                    raise CliError(EXIT_EXPORT, "export_wrong_target", "Studio queued the export under another path", native_rows=stray)
                raise CliError(EXIT_EXPORT, "export_not_submitted",
                               "DJI Studio did not queue the export; a dialog is still open in front of it")
            if macos.message_mode() and not wait_until(lambda: not self._unrecorded(spec.preset), 5.0, 0.2):
                raise CliError(EXIT_EXPORT, "export_option_failed", "Studio is exporting with other options than requested",
                               native_row=row)
        return self._await(spec, staging, before, wanted, deadline)

    @staticmethod
    def _row(staging: Path, before: int) -> dict | None:
        return next((row for row in reversed(studio.compose_rows_for_output(staging)) if int(row["id"]) > before), None)

    def _panel(self) -> list[Element]:
        overlay = self._overlay()
        return overlay.children if overlay else []

    def _export_buttons(self) -> list[Element]:
        """Cancel and Export: they share one description, so their order tells them apart."""
        buttons = [item for item in self._panel() if item.get("AXDescription") == "filmexport_exportconfirm" and item.rect]
        return sorted(buttons, key=lambda item: item.rect.left) if len(buttons) == 2 else []

    def _fill_export_panel(self, hwnd: int, preset: str, staging: Path) -> None:
        for _ in range(2):
            # The shortcut, not the button: that sits where macOS shows its notifications.
            self._press("cmd+m")
            if wait_until(self._export_buttons, 5.0, 0.2):
                break
            self._clear_dialogs(hwnd)
            self._activate(hwnd)
        else:
            raise CliError(EXIT_EXPORT, "export_dialog_not_open", "DJI Studio did not open its export settings dialog")
        time.sleep(0.5)
        panorama = preset in PANORAMA_PRESETS
        self._choose_kind(panorama)
        self._choose_options(preset)
        self._set_folder(staging.parent, "key_export_pano_folder" if panorama else "key_export_folder")
        field = self._name_field()
        if not field.set_text("AXValue", staging.stem) or field.get("AXValue") != staging.stem:
            raise CliError(EXIT_EXPORT, "name_not_accepted", "Studio did not accept the file name")
        time.sleep(0.3)
        if self._name_field().get("AXValue") != staging.stem or not self._export_buttons():
            raise CliError(EXIT_EXPORT, "export_dialog_lost", "Export dialog lost before submission")

    def _name_field(self, required: bool = True) -> Element | None:
        field = next((item for item in self._panel() if item.role == "AXTextField"), None)
        if not field and required:
            raise CliError(EXIT_EXPORT, "export_dialog_lost", "Export dialog lost before submission")
        return field

    def _choose_kind(self, panorama: bool) -> None:
        """The "video" / "panorama video" radio buttons, the only two that carry a title at the top."""
        def kinds() -> list[Element]:
            row = self._name_field().rect.top
            return sorted((item for item in self._panel() if item.role == "AXCheckBox" and item.rect and item.rect.bottom <= row),
                          key=lambda item: item.rect.left)
        found = kinds()
        if len(found) != 2:
            raise CliError(EXIT_EXPORT, "export_layout_unknown", "The export dialog does not look as verified; nothing was exported")
        if not self._on(found[panorama]):
            self._click_element(found[panorama])
            if not wait_until(lambda: self._on(kinds()[panorama]), 3.0, 0.2):
                raise CliError(EXIT_INPUT, "panorama_unavailable" if panorama else "video_unavailable",
                               "Studio does not offer this kind of export for the draft"
                               + ("; every clip must be a panorama" if panorama else ""))
            time.sleep(0.6)

    def _choose_options(self, preset: str) -> None:
        """Resolution, 60 fps and the higher bitrate, always: Studio remembers whatever was used last.

        In silent mode each click borrows the pointer for a moment, so there
        choices the settings file already has are left alone; :meth:`export`
        reads the file again after the submission.
        """
        kind = "panorama" if preset in PANORAMA_PRESETS else "video"
        rows = RESOLUTIONS[kind]
        choices = {
            "compose_range": (RANGE_ROW, RANGES.index("marked region"), len(RANGES)),
            "resolution": (0, rows.index("8K" if preset == PANORAMA_8K else "6K" if kind == "panorama" else "4K"), len(rows)),
            "frameRate": (ROW, -1, LAST_VISIBLE + 1),
            "bitrate": (2 * ROW, BITRATES.index("higher"), len(BITRATES)),
        }
        silent = macos.message_mode()
        missing = self._unrecorded(preset)
        for name, choice in choices.items():
            if not silent or name in missing:
                self._choose(*choice)
        # The watermark, which only videos have, is not in the file.
        if not silent or "color_depth_checked" in missing or kind == "video":
            self._set_switches(preset)

    @staticmethod
    def _unrecorded(preset: str) -> set[str]:
        """The choices of the preset that Studio's settings file does not have."""
        panorama = preset in PANORAMA_PRESETS
        size = "8K" if preset == PANORAMA_8K else "6K" if panorama else "4K"
        wanted = {"resolution": RECORDED[size], "frameRate": RECORDED["60 fps"], "bitrate": RECORDED["higher"],
                  "compose_range": RECORDED["marked region"], "color_depth_checked": str(preset != HEVC8_PRESET).lower()}
        prefix = "key_export_pano_" if panorama else "key_export_"
        return {key for key, value in wanted.items() if studio.read_setting(prefix + key) != value}

    def _set_switches(self, preset: str) -> None:
        """10 or 8 bits, as the preset's file has, and no watermark; both are further down in the dialog.

        Down there are the noise reduction and 10-bit switches, without a title,
        and for videos the watermark's box, with one.
        """
        x, y = _center(self._resolution())
        scroll = lambda lines: (self._send(lambda: macos.wheel(x, y, lines)), time.sleep(0.4))
        for _ in range(3):
            scroll(-30)
            if self._name_field(required=False) is None or self._name_field().rect.top < self._rect.top + 100:
                break
        for _ in range(3):
            boxes = sorted((item for item in self._panel() if item.role == "AXCheckBox" and item.rect),
                           key=lambda item: item.rect.top)
            marks = [item for item in boxes if item.title]
            bits = [item for item in boxes if not item.title][-1:]
            wrong = [item for item in marks if self._on(item)]
            wrong += [item for item in bits if self._on(item) != (preset != HEVC8_PRESET)]
            if len(marks) != (preset not in PANORAMA_PRESETS) or len(boxes) != len(marks) + 2:
                raise CliError(EXIT_EXPORT, "export_layout_unknown", "The export dialog does not look as verified; nothing was exported")
            if not wrong:
                break
            if wrong[0] in bits and wrong[0].get("AXEnabled") is False:
                raise self._eight_bit()
            self._click_element(wrong[0])
            time.sleep(0.4)
        else:
            if wrong[0] in bits:
                raise self._eight_bit()
            raise CliError(EXIT_EXPORT, "export_option_failed", "Studio did not take an option of the export dialog; nothing was exported")
        scroll(30)
        shown = lambda: self._name_field(required=False)
        if not wait_until(lambda: shown() and shown().rect.top > self._rect.top + 130, 2.0, 0.2):
            raise CliError(EXIT_EXPORT, "export_layout_unknown", "The export dialog did not scroll back; nothing was exported")

    @staticmethod
    def _eight_bit() -> CliError:
        return CliError(EXIT_INPUT, "eight_bit_source",
                        f"Studio exports this 8-bit material in 8 bits only; use --preset {HEVC8_PRESET}. Nothing was exported")

    @staticmethod
    def _on(box: Element) -> bool:
        return str(box.get("AXValue")) in {"1", "True"}

    def _resolution(self) -> WindowRect:
        rect = next((item.rect for item in self._panel() if item.get("AXDescription") == "filmexport_exportresolutiontune"), None)
        if not rect:
            raise CliError(EXIT_EXPORT, "export_dialog_lost", "Export dialog lost before submission")
        return rect

    def _choose(self, offset: int, item: int, visible: int) -> None:
        """Pick an entry of a drop-down list, and read back that it is the ticked one.

        ``offset`` is the row's distance from the resolution, the only list the
        accessibility tree names. The lists themselves are only pictures: 32
        points per entry, a white tick before the current one. ``visible``
        entries are looked at; below them other white text begins.
        """
        def anchor() -> tuple[int, int]:
            rect = self._resolution()
            return rect.left, _center(rect)[1] + offset

        def ticked() -> list[int]:
            overlay = self._overlay()
            earlier = self._picture(overlay.window_id) if overlay else None
            time.sleep(0.1)
            picture = self._picture(overlay.window_id) if overlay else None
            if not picture or not earlier or picture.data != earlier.data:
                return []  # still fading in: what is behind the list shines through
            left, top = anchor()
            x, y = left - self._rect.left + 20, top - self._rect.top
            found = []
            for entry in range(visible):
                middle = y + 36 + ENTRY * entry
                bright = sum(min(picture.pixel(x + dx, middle + dy)) > 190 for dx in range(-7, 8) for dy in range(-7, 8))
                if bright >= 6:
                    found.append(entry)
            return found

        for _ in range(5):
            left, middle = anchor()
            self._click(left + 120, middle)
            current = wait_until(ticked, 2.0, 0.2)
            if not current:  # e.g. Studio lost the foreground and Stage Manager shrinks its windows
                self._activate(macos.find_dji_window()[0] if macos.find_dji_window() else 0)
                continue
            wanted = LAST_VISIBLE if item == -1 else item
            if current == [wanted]:
                self._click(left - 40, middle)  # beside the list: closes it, changes nothing
                time.sleep(0.3)
                return
            if item == -1:
                self._send(lambda: macos.wheel(left + 100, middle + 36 + ENTRY * 2, -20))
                time.sleep(0.3)
            self._click(left + 60, middle + 36 + ENTRY * wanted)
            time.sleep(0.5)
        raise CliError(EXIT_EXPORT, "export_option_failed", "Studio did not take an option of the export dialog; nothing was exported")

    def _restart_for_folder(self) -> None:
        """Silent mode: close a Studio that has another export folder, so that it starts again with this one.

        That needs no file panel. It is our own Studio, its drafts are saved, and
        it is left alone while it encodes.
        """
        if (macos.message_mode() and macos.studio_pids()
                and not all(self._exports_to(self.export_folder, setting) for setting in studio.EXPORT_FOLDERS)
                and not studio.query_database("SELECT id FROM composeList WHERE state=1")):
            macos.quit_studio(15.0)

    @staticmethod
    def _exports_to(folder: Path, setting: str) -> bool:
        return studio.normalize_win_path(studio.export_folder(setting) or "") == studio.normalize_win_path(folder)

    def _set_folder(self, folder: Path, setting: str) -> None:
        """Studio remembers one folder for videos and another for panoramas."""
        current = lambda: self._exports_to(folder, setting)
        if current():
            return
        rect = self._name_field().rect
        self._click(rect.right - 29, _center(rect)[1] + 44)  # "Change", one row below the name
        self._choose_in_panel(folder, "folder")
        # For a panorama the setting is only written on submission. Whether the
        # folder was taken shows in the queue row's path (export_wrong_target).
        wait_until(current, 1.0, 0.2)

    def _await(self, spec: JobSpec, staging: Path, before: int, wanted: tuple[int, int], deadline: float) -> NativeTask:
        """Follow the submitted task to its end; it needs neither the window nor the foreground."""
        observed: list[int] = []
        row: dict | None = None
        watch = _StudioWatch(staging)
        while time.monotonic() < deadline:
            row = self._row(staging, before) or row
            state = int(row["state"]) if row else 0
            if row and (not observed or observed[-1] != state):
                observed.append(state)
                exported = tuple(round(row[key] * 3 / 100000) * 1000 for key in ("rangeStartUs", "rangeEndUs"))
                if row["composeRange"] != MARKED or exported != tuple(wanted):
                    raise CliError(EXIT_EXPORT, "range_not_applied", "Studio is exporting another range than requested",
                                   expected=list(wanted), actual=list(exported), native_row=row)
            if state == 2:
                task = studio.compose_task(row)
                task.details = {**row, "observed_states": observed}
                return task
            if state not in (0, 1):
                raise CliError(EXIT_EXPORT, "native_export_failed", f"Studio reported export state {state}", native_state=state, row=row)
            watch.check(row)
            time.sleep(0.3)
        raise CliError(EXIT_TIMEOUT, "native_export_timeout",
                       "DJI Studio did not reach a successful terminal state before the timeout",
                       staging_path=str(staging), native_row=row, observed_states=observed)
