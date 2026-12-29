"""Finding, reading and driving DJI Studio's window on macOS.

The counterpart of :mod:`windows`, with the same names for what the rest of the
program uses. Only system frameworks are called, through ctypes.

All coordinates are screen points with the origin at the top left of the main
display, as CGEvent, CGWindowList and the accessibility API use them.

Input goes one of two ways. Normally it is real mouse and keyboard input, and
Studio must be in front. In silent mode (:func:`message_mode`) Studio's window
is on a private display nobody sees, and events are posted to its process only:
the user's keyboard and foreground are never involved, and the pointer only for
the moments :func:`_pointer_over` describes. The display and the posting use private
macOS interfaces, verified on macOS 27.3.
"""
from __future__ import annotations

import contextlib
import ctypes
import fcntl
import os
import struct
import subprocess
import threading
import time
import zlib
from ctypes import c_bool, c_char_p, c_double, c_int, c_int32, c_int64, c_long, c_uint32, c_uint64, c_void_p
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

BUNDLE_ID = "com.light.studio"
EXECUTABLE = "DJIStudio"

_FRAMEWORKS = "/System/Library/Frameworks/"


def _missing(name: str):
    """Stands in for something this macOS does not have: only what needs it fails, and says why."""
    def unavailable(*_arguments):
        from .errors import CliError, EXIT_UNSUPPORTED
        raise CliError(EXIT_UNSUPPORTED, "macos_interface_missing",
                       f"This version of macOS has no {name}, which driving DJI Studio needs. FFmpeg stages still work.")
    return unavailable


def _load(name: str, folder: str = _FRAMEWORKS) -> ctypes.CDLL | None:
    try:
        return ctypes.CDLL(f"{folder}{name}.framework/{name}")
    except OSError:
        return None


_cf = _load("CoreFoundation")
_cg = _load("CoreGraphics")
_ax = _load("ApplicationServices")
_iokit = _load("IOKit")
_libproc = ctypes.CDLL("/usr/lib/libproc.dylib")


class _Point(ctypes.Structure):
    _fields_ = [("x", c_double), ("y", c_double)]


class _Size(ctypes.Structure):
    _fields_ = [("width", c_double), ("height", c_double)]


class _Rect(ctypes.Structure):
    _fields_ = [("origin", _Point), ("size", _Size)]


def _declare(library: ctypes.CDLL | None, name: str, result, *arguments):
    function = getattr(library, name, None)
    if function is None:  # private, or withdrawn by Apple: must not stop the commands that never use it
        return _missing(name)
    function.restype, function.argtypes = result, list(arguments)
    return function


# --- Core Foundation ------------------------------------------------------------

_CFRelease = _declare(_cf, "CFRelease", None, c_void_p)
_CFRetain = _declare(_cf, "CFRetain", c_void_p, c_void_p)
_CFGetTypeID = _declare(_cf, "CFGetTypeID", c_long, c_void_p)
_CFStringCreateWithCString = _declare(_cf, "CFStringCreateWithCString", c_void_p, c_void_p, c_char_p, c_uint32)
_CFStringGetLength = _declare(_cf, "CFStringGetLength", c_long, c_void_p)
_CFStringGetCString = _declare(_cf, "CFStringGetCString", c_bool, c_void_p, c_char_p, c_long, c_uint32)
_CFArrayGetCount = _declare(_cf, "CFArrayGetCount", c_long, c_void_p)
_CFArrayGetValueAtIndex = _declare(_cf, "CFArrayGetValueAtIndex", c_void_p, c_void_p, c_long)
_CFDictionaryGetCount = _declare(_cf, "CFDictionaryGetCount", c_long, c_void_p)
_CFDictionaryGetKeysAndValues = _declare(_cf, "CFDictionaryGetKeysAndValues", None, c_void_p, c_void_p, c_void_p)
_CFDictionaryCreate = _declare(_cf, "CFDictionaryCreate", c_void_p, c_void_p, c_void_p, c_void_p, c_long, c_void_p, c_void_p)
_CFNumberGetValue = _declare(_cf, "CFNumberGetValue", c_bool, c_void_p, c_int, c_void_p)
_CFNumberIsFloatType = _declare(_cf, "CFNumberIsFloatType", c_bool, c_void_p)
_CFBooleanGetValue = _declare(_cf, "CFBooleanGetValue", c_bool, c_void_p)
_TYPE = {name: _declare(_cf, f"CF{name}GetTypeID", c_long)() for name in
         ("String", "Array", "Dictionary", "Number", "Boolean")}
_UTF8 = 0x08000100


def _cfstring(text: str) -> int:
    """A new CFString; the caller releases it."""
    return _CFStringCreateWithCString(None, text.encode("utf-8"), _UTF8)


def _python(value: int | None):
    """A Core Foundation value as a Python one; anything else stays a pointer."""
    if not value:
        return None
    kind = _CFGetTypeID(value)
    if kind == _TYPE["String"]:
        size = _CFStringGetLength(value) * 4 + 1
        buffer = ctypes.create_string_buffer(size)
        return buffer.value.decode("utf-8", "replace") if _CFStringGetCString(value, buffer, size, _UTF8) else ""
    if kind == _TYPE["Number"]:
        number = c_double() if _CFNumberIsFloatType(value) else c_int64()
        _CFNumberGetValue(value, 13 if isinstance(number, c_double) else 4, ctypes.byref(number))
        return number.value
    if kind == _TYPE["Boolean"]:
        return _CFBooleanGetValue(value)
    if kind == _TYPE["Array"]:
        return [_python(_CFArrayGetValueAtIndex(value, i)) for i in range(_CFArrayGetCount(value))]
    if kind == _TYPE["Dictionary"]:
        count = _CFDictionaryGetCount(value)
        keys, values = (c_void_p * count)(), (c_void_p * count)()
        _CFDictionaryGetKeysAndValues(value, keys, values)
        return {_python(k): _python(v) for k, v in zip(keys, values)}
    return value


def _take(value: int | None):
    """Convert a value this process owns, then release it."""
    try:
        return _python(value)
    finally:
        if value:
            _CFRelease(value)


# --- Processes and windows --------------------------------------------------------

_proc_pidpath = _declare(_libproc, "proc_pidpath", c_int, c_int, c_void_p, c_uint32)
_proc_listallpids = _declare(_libproc, "proc_listallpids", c_int, c_void_p, c_int)
_CGWindowListCopyWindowInfo = _declare(_cg, "CGWindowListCopyWindowInfo", c_void_p, c_uint32, c_uint32)


@dataclass(frozen=True)
class WindowRect:
    left: int
    top: int
    right: int
    bottom: int

    @property
    def width(self) -> int:
        return self.right - self.left

    @property
    def height(self) -> int:
        return self.bottom - self.top

    def point(self, rx: float, ry: float) -> tuple[int, int]:
        return round(self.left + self.width * rx), round(self.top + self.height * ry)


def process_active(pid: int) -> bool:
    """Treat access denied as potentially live to avoid a competing publisher."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


def process_path(pid: int) -> str | None:
    buffer = ctypes.create_string_buffer(4096)
    length = _proc_pidpath(pid, buffer, len(buffer))
    return os.fsdecode(buffer.raw[:length]) if length > 0 else None


def _pids_of(executable: str) -> list[int]:
    count = _proc_listallpids(None, 0)
    pids = (c_int * (count + 64))()
    count = _proc_listallpids(pids, ctypes.sizeof(pids))
    return [pid for pid in pids[:count] if pid > 0 and Path(process_path(pid) or "").name == executable]


def studio_pids() -> list[int]:
    """Every running DJI Studio, with or without a window."""
    return _pids_of(EXECUTABLE)


def _windows_on_screen() -> list[dict]:
    """Windows that can be seen or clicked, front to back."""
    return [window for window in _take(_CGWindowListCopyWindowInfo(0x01 | 0x10, 0)) or []
            if window.get("kCGWindowAlpha", 1) > 0]


def _rect_of(window: dict) -> WindowRect:
    bounds = window["kCGWindowBounds"]
    left, top = round(bounds["X"]), round(bounds["Y"])
    return WindowRect(left, top, left + round(bounds["Width"]), top + round(bounds["Height"]))


# --- Accessibility ------------------------------------------------------------------

_AXUIElementCreateApplication = _declare(_ax, "AXUIElementCreateApplication", c_void_p, c_int)
_AXUIElementSetMessagingTimeout = _declare(_ax, "AXUIElementSetMessagingTimeout", c_int32, c_void_p, ctypes.c_float)
_AXUIElementCopyAttributeValue = _declare(_ax, "AXUIElementCopyAttributeValue", c_int32, c_void_p, c_void_p,
                                          ctypes.POINTER(c_void_p))
_AXUIElementSetAttributeValue = _declare(_ax, "AXUIElementSetAttributeValue", c_int32, c_void_p, c_void_p, c_void_p)
_AXUIElementCopyActionNames = _declare(_ax, "AXUIElementCopyActionNames", c_int32, c_void_p, ctypes.POINTER(c_void_p))
_AXUIElementPerformAction = _declare(_ax, "AXUIElementPerformAction", c_int32, c_void_p, c_void_p)
_AXValueGetValue = _declare(_ax, "AXValueGetValue", c_bool, c_void_p, c_uint32, c_void_p)
_AXValueCreate = _declare(_ax, "AXValueCreate", c_void_p, c_uint32, c_void_p)
_AXUIElementGetWindow = _declare(_ax, "_AXUIElementGetWindow", c_int32, c_void_p, ctypes.POINTER(c_uint32))
_AXUIElementCreateSystemWide = _declare(_ax, "AXUIElementCreateSystemWide", c_void_p)
_AXUIElementCopyElementAtPosition = _declare(_ax, "AXUIElementCopyElementAtPosition", c_int32, c_void_p, ctypes.c_float,
                                             ctypes.c_float, ctypes.POINTER(c_void_p))
_AXUIElementGetPid = _declare(_ax, "AXUIElementGetPid", c_int32, c_void_p, ctypes.POINTER(c_int))
_AXIsProcessTrusted = _declare(_ax, "AXIsProcessTrusted", c_bool)
_CGPreflightScreenCaptureAccess = _declare(_cg, "CGPreflightScreenCaptureAccess", c_bool)
_AXIsProcessTrustedWithOptions = _declare(_ax, "AXIsProcessTrustedWithOptions", c_bool, c_void_p)
_CGRequestScreenCaptureAccess = _declare(_cg, "CGRequestScreenCaptureAccess", c_bool)


class Element:
    """One accessibility element (a control or window) of another program."""

    def __init__(self, reference: int):
        self._reference = reference  # owned: released with this object

    def __del__(self):
        _CFRelease(self._reference)

    @classmethod
    def application(cls, pid: int) -> "Element":
        reference = _AXUIElementCreateApplication(pid)
        _AXUIElementSetMessagingTimeout(reference, 5.0)
        return cls(reference)

    def _copy(self, attribute: str) -> int | None:
        name, value = _cfstring(attribute), c_void_p()
        try:
            return value.value if _AXUIElementCopyAttributeValue(self._reference, name, ctypes.byref(value)) == 0 else None
        finally:
            _CFRelease(name)

    def get(self, attribute: str):
        return _take(self._copy(attribute))

    @property
    def refused(self) -> bool:
        """Whether the program does not let this process look at it."""
        name, value = _cfstring("AXRole"), c_void_p()
        try:
            code = _AXUIElementCopyAttributeValue(self._reference, name, ctypes.byref(value))
        finally:
            _CFRelease(name)
        if value.value:
            _CFRelease(value.value)
        return code == -25211  # kAXErrorAPIDisabled

    def element(self, attribute: str) -> "Element | None":
        reference = self._copy(attribute)
        return Element(reference) if reference else None

    @property
    def role(self) -> str:
        return self.get("AXRole") or ""

    @property
    def title(self) -> str:
        return self.get("AXTitle") or ""

    @property
    def children(self) -> list["Element"]:
        array = self._copy("AXChildren")
        if not array:
            return []
        try:
            return [Element(_CFRetain(_CFArrayGetValueAtIndex(array, i))) for i in range(_CFArrayGetCount(array))]
        finally:
            _CFRelease(array)

    @property
    def rect(self) -> WindowRect | None:
        position, size, point, extent = self._copy("AXPosition"), self._copy("AXSize"), _Point(), _Size()
        try:
            if not (position and size and _AXValueGetValue(position, 1, ctypes.byref(point))
                    and _AXValueGetValue(size, 2, ctypes.byref(extent))):
                return None
        finally:
            for value in (position, size):
                if value:
                    _CFRelease(value)
        left, top = round(point.x), round(point.y)
        return WindowRect(left, top, left + round(extent.width), top + round(extent.height))

    @property
    def actions(self) -> list[str]:
        value = c_void_p()
        return (_take(value.value) or []) if _AXUIElementCopyActionNames(self._reference, ctypes.byref(value)) == 0 else []

    def perform(self, action: str = "AXPress") -> bool:
        name = _cfstring(action)
        try:
            return _AXUIElementPerformAction(self._reference, name) == 0
        finally:
            _CFRelease(name)

    def set_text(self, attribute: str, text: str) -> bool:
        name, value = _cfstring(attribute), _cfstring(text)
        try:
            return _AXUIElementSetAttributeValue(self._reference, name, value) == 0
        finally:
            _CFRelease(name)
            _CFRelease(value)

    def set_flag(self, attribute: str, on: bool) -> bool:
        name = _cfstring(attribute)
        try:
            return _AXUIElementSetAttributeValue(
                self._reference, name, c_void_p.in_dll(_cf, "kCFBooleanTrue" if on else "kCFBooleanFalse")) == 0
        finally:
            _CFRelease(name)

    def set_frame(self, left: int, top: int, width: int, height: int) -> None:
        """Move and resize a window (macOS may clamp either)."""
        for attribute, kind, value in (("AXPosition", 1, _Point(left, top)), ("AXSize", 2, _Size(width, height))):
            name, boxed = _cfstring(attribute), _AXValueCreate(kind, ctypes.byref(value))
            try:
                _AXUIElementSetAttributeValue(self._reference, name, boxed)
            finally:
                _CFRelease(name)
                _CFRelease(boxed)

    @property
    def window_id(self) -> int:
        """The window server's number for a window element; 0 if it has none."""
        number = c_uint32()
        return number.value if _AXUIElementGetWindow(self._reference, ctypes.byref(number)) == 0 else 0

    @property
    def pid(self) -> int:
        """The process that answers for this element."""
        number = c_int()
        return number.value if _AXUIElementGetPid(self._reference, ctypes.byref(number)) == 0 else 0

    def walk(self, limit: int = 5000):
        """This element and everything below it, in document order (menus excluded)."""
        stack, seen = [self], 0
        while stack and seen < limit:
            item = stack.pop()
            seen += 1
            yield item
            if item.role != "AXMenuBar":
                stack.extend(reversed(item.children))


# --- Input events ---------------------------------------------------------------------

_CGEventCreateMouseEvent = _declare(_cg, "CGEventCreateMouseEvent", c_void_p, c_void_p, c_uint32, _Point, c_uint32)
_CGEventCreateKeyboardEvent = _declare(_cg, "CGEventCreateKeyboardEvent", c_void_p, c_void_p, ctypes.c_uint16, c_bool)
_CGEventSetIntegerValueField = _declare(_cg, "CGEventSetIntegerValueField", None, c_void_p, c_uint32, c_int64)
_CGEventSetFlags = _declare(_cg, "CGEventSetFlags", None, c_void_p, c_uint64)
_CGEventPostToPid = _declare(_cg, "CGEventPostToPid", None, c_int, c_void_p)
_CGEventSetLocation = _declare(_cg, "CGEventSetLocation", None, c_void_p, _Point)
_CGEventSetWindowLocation = _declare(_cg, "CGEventSetWindowLocation", None, c_void_p, _Point)  # private
_CGEventPost = _declare(_cg, "CGEventPost", None, c_uint32, c_void_p)

_CGEventCreateScrollWheelEvent2 = _declare(_cg, "CGEventCreateScrollWheelEvent2", c_void_p, c_void_p, c_uint32, c_uint32,
                                           c_int32, c_int32, c_int32)
_CGWarpMouseCursorPosition = _declare(_cg, "CGWarpMouseCursorPosition", c_int32, _Point)
_CGAssociateMouseAndMouseCursorPosition = _declare(_cg, "CGAssociateMouseAndMouseCursorPosition", c_int32, c_bool)
_CGEventSourceButtonState = _declare(_cg, "CGEventSourceButtonState", c_bool, c_int32, c_uint32)
_CGEventSourceSecondsSinceLastEventType = _declare(_cg, "CGEventSourceSecondsSinceLastEventType", c_double, c_int32, c_uint32)
_CGEventCreate = _declare(_cg, "CGEventCreate", c_void_p, c_void_p)
_CGEventGetLocation = _declare(_cg, "CGEventGetLocation", _Point, c_void_p)

KEYS = {"enter": 36, "tab": 48, "space": 49, "backspace": 51, "esc": 53, "home": 115, "end": 119, "delete": 117,
        "left": 123, "right": 124, "down": 125, "up": 126, "-": 27, "g": 5, "i": 34, "m": 46, "o": 31, "w": 13}
MODIFIERS = {"shift": 0x20000, "ctrl": 0x40000, "alt": 0x80000, "cmd": 0x100000}

# These belong to the system and cover other windows without being in the way:
# the menu bar, and the Dock's transparent full-screen window.
_TRANSPARENT_OWNERS = {"WindowServer", "Dock", "WindowManager"}
_BANNERS = "NotificationCenter"  # its window covers the whole screen, but only the banner in it takes clicks
_input_target_pid = 0

INPUT_MODE_ENV = "DJI_CLI_INPUT_MODE"  # "message": silent mode
DISPLAY_ENV = "DJI_CLI_PRIVATE_DISPLAY"  # number of the private display, which the parent process keeps alive


def message_mode() -> bool:
    return os.environ.get(INPUT_MODE_ENV) == "message"


def set_input_target(window: int | None) -> None:
    """Restrict mouse and keyboard input to the program that owns the window."""
    global _input_target_pid
    _input_target_pid = window_pid(window) if window else 0


def _owner_name(window: dict) -> str:
    return Path(process_path(window["kCGWindowOwnerPID"]) or "").name or str(window.get("kCGWindowOwnerName"))


def foreground_pid() -> int:
    """The program whose window is in front."""
    front = next((window for window in _windows_on_screen()
                  if window["kCGWindowLayer"] == 0 and _owner_name(window) not in _TRANSPARENT_OWNERS), None)
    return front["kCGWindowOwnerPID"] if front else 0


def _owner_at(x: float, y: float) -> tuple[int, str]:
    """The program a click at the point would reach: its process and name."""
    system, element, pid = _AXUIElementCreateSystemWide(), c_void_p(), c_int()
    try:
        if _AXUIElementCopyElementAtPosition(system, x, y, ctypes.byref(element)) == 0 and element.value:
            _AXUIElementGetPid(element, ctypes.byref(pid))
            _CFRelease(element)
    finally:
        _CFRelease(system)
    if Path(process_path(pid.value) or "").name == _BANNERS:
        return pid.value, _BANNERS
    for window in _windows_on_screen():
        rect = _rect_of(window)
        if (rect.left <= x < rect.right and rect.top <= y < rect.bottom
                and _owner_name(window) not in _TRANSPARENT_OWNERS | {_BANNERS}):
            return window["kCGWindowOwnerPID"], _owner_name(window)
    return 0, "another program"


def _guard_input(*points: tuple[float, float]) -> None:
    """Refuse input that would not reach Studio, so it can never land in another program."""
    from .errors import CliError, EXIT_UNSUPPORTED
    if not _input_target_pid:
        raise CliError(EXIT_UNSUPPORTED, "focus_lost", "No Studio window was chosen for input; nothing was sent")
    if not input_desktop_available():
        raise CliError(EXIT_UNSUPPORTED, "desktop_locked", "The screen is locked; GUI input was not sent")
    if message_mode():
        stage()  # still there
        if not _thinks_active(_input_target_pid):
            raise CliError(EXIT_UNSUPPORTED, "focus_lost", "DJI Studio's window is not ready for input; nothing was sent")
        for point in points:
            _studio_window_at(*point)
        return
    if foreground_pid() != _input_target_pid:
        raise CliError(EXIT_UNSUPPORTED, "focus_lost",
                       "DJI Studio is no longer the foreground application; input was not sent to another program")
    for point in points:
        # A notification banner goes away by itself within a few seconds.
        if not wait_until(lambda: _owner_at(*point)[0] == _input_target_pid, 8.0, 0.25):
            raise CliError(EXIT_UNSUPPORTED, "studio_covered",
                           f"A window of {_owner_at(*point)[1]} covers DJI Studio; nothing was clicked")


def _post(event: int, pid: int = 0) -> None:
    if message_mode():
        _CGEventPostToPid(pid or _input_target_pid, event)
    else:
        _CGEventPost(0, event)
    _CFRelease(event)


def _mouse(kind: int, x: float, y: float, target: tuple[int, WindowRect] | None = None) -> None:
    if message_mode():
        _mouse_to_studio(kind, x, y, target)
        return
    _post(_CGEventCreateMouseEvent(None, kind, _Point(x, y), 0))


PANEL_SERVICE = "com.apple.appkit.xpc.openAndSavePanelService"
OVERLAY = "AppOverlay"  # the window Studio draws its own dialogs in


def _studio_window_at(x: float, y: float) -> tuple[int, WindowRect, bool]:
    """Studio's own frontmost window at the point (silent mode), and whether it is the overlay."""
    from .errors import CliError, EXIT_UNSUPPORTED
    for window in _windows_on_screen():
        rect = _rect_of(window)
        if window["kCGWindowOwnerPID"] == _input_target_pid and rect.left <= x < rect.right and rect.top <= y < rect.bottom:
            return window["kCGWindowNumber"], rect, window.get("kCGWindowName") == OVERLAY
    raise CliError(EXIT_UNSUPPORTED, "studio_window_lost", "DJI Studio has no window at the position to click; nothing was sent")


def _address(event: int, x: float, y: float, target: tuple[int, WindowRect] | None = None) -> int:
    """Aim an event at a window of Studio, by default the one under the point, as the window server would."""
    window, rect = target or _studio_window_at(x, y)[:2]
    _CGEventSetLocation(event, _Point(x, y))
    _CGEventSetWindowLocation(event, _Point(x - rect.left, y - rect.top))
    for field in (51, 91, 92):  # the event's window; without 51 AppKit drops it
        _CGEventSetIntegerValueField(event, field, window)
    return event


def _mouse_to_studio(kind: int, x: float, y: float, target: tuple[int, WindowRect] | None = None) -> None:
    event = _CGEventCreateMouseEvent(None, kind, _Point(x, y), 0)
    _CGEventSetIntegerValueField(event, 1, 0 if kind == 5 else 1)  # click count
    _post(_address(event, x, y, target))


def _ignores_mouse(window: int) -> bool:
    tags = c_uint64()
    return _SLSGetWindowTags(_SLSMainConnectionID(), window, ctypes.byref(tags), 64) == 0 and bool(tags.value & 0x200)


def _pointer_at_rest() -> bool:
    """No mouse button is down and the mouse has not been used for a moment."""
    return (not any(_CGEventSourceButtonState(1, button) for button in (0, 1, 2))
            and min(_CGEventSourceSecondsSinceLastEventType(1, kind) for kind in (1, 2, 3, 4, 5, 6, 7, 22)) > 0.3)


@contextlib.contextmanager
def _pointer_over(window: int, rect: WindowRect, x: float, y: float, patience: float = 60.0):
    """Have the pointer over the overlay for one or two tenths of a second (silent mode).

    The overlay takes the mouse only while the pointer is over a dialog, and
    asks macOS where the real one is; nothing sent to it can stand in for that.
    So the pointer is put there, clicks in this block, and goes back, and only
    while the user's mouse rests. Some places only work when it comes from the
    middle of the window.
    """
    from .errors import CliError, EXIT_UNSUPPORTED
    for settle in (0.03, 0.03, 0.1, 0.2, 0.4):
        if not wait_until(_pointer_at_rest, patience, 0.05):
            raise CliError(EXIT_UNSUPPORTED, "pointer_busy", "The mouse was in use the whole time; a dialog of DJI Studio "
                           "can only be clicked while it rests for a moment")
        before = pointer()
        try:
            for place in ((x, y), rect.point(0.5, 0.6), (x, y)):
                _CGWarpMouseCursorPosition(_Point(*place))
                time.sleep(settle)  # Studio learns the new position with a delay
                opened = False
                for step in range(3):  # a movement to the same place is none
                    _mouse_to_studio(5, place[0] + step % 2, place[1])
                    opened = wait_until(lambda: not _ignores_mouse(window), 0.015, 0.001)
                    if opened:
                        break
                if opened and place == (x, y):
                    yield
                    return
        finally:
            _CGWarpMouseCursorPosition(_Point(*before))
            _CGAssociateMouseAndMouseCursorPosition(True)  # else macOS holds the mouse still for a quarter of a second
        time.sleep(0.2)
    raise CliError(EXIT_UNSUPPORTED, "dialog_ignores_input", "DJI Studio's dialog does not take clicks; nothing was clicked")


def pointer() -> tuple[float, float]:
    event = _CGEventCreate(None)
    point = _CGEventGetLocation(event)
    _CFRelease(event)
    return point.x, point.y


def place_pointer(x: float, y: float) -> None:
    """Move the pointer without clicking; needs no target."""
    _mouse(5, x, y)


def click(x: float, y: float) -> None:
    _guard_input((x, y))
    if message_mode():
        window, rect, overlay = _studio_window_at(x, y)
        if overlay:
            with _pointer_over(window, rect, x, y):
                _mouse(1, x, y)
                time.sleep(0.02)
                _mouse(2, x, y)
                time.sleep(0.015)
            return
    _mouse(5, x, y)  # moved: Studio's buttons react only after they saw the pointer enter
    time.sleep(0.15)
    _mouse(1, x, y)
    time.sleep(0.06)
    _mouse(2, x, y)
    time.sleep(0.1)


def drag_slow(x1: float, y1: float, x2: float, y2: float, steps: int = 60) -> None:
    """Hold the left button long enough for Studio's media-to-timeline drag."""
    _guard_input((x1, y1), (x2, y2))
    # Studio draws the dragged card in the overlay, above the window that has the drag.
    target = _studio_window_at(x1, y1)[:2] if message_mode() else None
    _mouse(5, x1, y1, target)
    time.sleep(0.2)
    _mouse(1, x1, y1, target)
    x, y = x1, y1
    try:
        time.sleep(0.45)
        for index in range(1, steps + 1):
            if index % 10 == 0:
                _guard_input()
            x, y = x1 + (x2 - x1) * index / steps, y1 + (y2 - y1) * index / steps
            _mouse(6, x, y, target)
            time.sleep(0.025)
        time.sleep(0.8)
        _guard_input()
    except BaseException:
        x, y = x1, y1  # dropped where it came from: nothing moves
        raise
    finally:
        _mouse(2, x, y, target)


def wheel(x: float, y: float, lines: int) -> None:
    """Scroll up (positive) or down at the point."""
    _guard_input((x, y))
    if message_mode():
        window, rect, overlay = _studio_window_at(x, y)
        if overlay:
            with _pointer_over(window, rect, x, y):
                for _ in range(0, abs(lines), 3):  # quicker than line by line: the pointer is waiting
                    _post(_address(_CGEventCreateScrollWheelEvent2(None, 1, 1, 3 if lines > 0 else -3, 0, 0), x, y))
                    time.sleep(0.004)
                time.sleep(0.015)
            return
    _mouse(5, x, y)
    time.sleep(0.15)
    for _ in range(abs(lines)):
        if message_mode():  # in points: a posted line would count for much more than one from a mouse
            _post(_address(_CGEventCreateScrollWheelEvent2(None, 0, 1, 10 if lines > 0 else -10, 0, 0), x, y))
        else:
            _post(_CGEventCreateScrollWheelEvent2(None, 1, 1, 1 if lines > 0 else -1, 0, 0))
        time.sleep(0.02)


def panel_service(panel: Element) -> int:
    """The system process behind one of Studio's file panels, which handles the panel's keys (silent mode)."""
    return next((item.pid for item in panel.walk() if item.pid != _input_target_pid
                 and Path(process_path(item.pid) or "").name == PANEL_SERVICE), 0)


def press(combo: str, count: int = 1, interval: float = 0.02, pid: int = 0) -> None:
    """A key with optional modifiers, such as ``cmd+shift+g``, ``count`` times.

    ``pid`` names a :func:`panel_service` to send it to instead of Studio in silent mode.
    """
    *modifiers, key = combo.split("+") if combo != "+" else ["+"]
    code, flags = KEYS[key], sum(MODIFIERS[name] for name in modifiers)
    for index in range(count):
        if index % 15 == 0:
            _guard_input()
        for down in (True, False):
            event = _CGEventCreateKeyboardEvent(None, code, down)
            _CGEventSetFlags(event, flags)
            _post(event, pid)
            time.sleep(interval)


# --- Studio's window --------------------------------------------------------------------

def permissions() -> dict[str, bool]:
    """What macOS lets the program that started this one do."""
    return {"accessibility": _AXIsProcessTrusted(), "screen_recording": _CGPreflightScreenCaptureAccess()}


def accessibility_limited() -> bool:
    """Whether Accessibility is allowed for chosen programs only.

    macOS 27 can allow it for DJI Studio alone and then calls this process
    trusted. That is enough for --headless. It does not cover what belongs to
    macOS, such as file panels; the Dock, also Apple's, tells the difference.
    """
    return any(Element.application(pid).refused for pid in _pids_of("Dock")[:1])


LIMITED = ("Accessibility is allowed for chosen programs such as DJI Studio only. That is enough for --headless, but not for "
           "using your own mouse and keyboard or a file panel of macOS. ")
PERMISSION_PANES = {"accessibility": ("Accessibility", "Privacy_Accessibility"),
                    "screen_recording": ("Screen & System Audio Recording", "Privacy_ScreenCapture")}


def responsible_app() -> str | None:
    """The app macOS asks about when this process wants a permission: Terminal, an editor, an MCP client."""
    try:
        find = ctypes.CDLL(None).responsibility_get_pid_responsible_for_pid  # private
    except AttributeError:
        return None
    find.restype, find.argtypes = c_int, [c_int]
    path = process_path(find(os.getpid()))
    if not path:
        return None
    return next((str(parent) for parent in Path(path).parents if parent.suffix == ".app"), path)


def permission_advice(missing: list[str]) -> str:
    """What to allow, for which app and where."""
    app = responsible_app()
    who = f"{Path(app).stem} ({app})" if app else "the app that starts dji-studio (Terminal, your editor or MCP client)"
    where = "; ".join(f'{PERMISSION_PANES[name][0]}: open "x-apple.systempreferences:com.apple.preference.security?'
                      f'{PERMISSION_PANES[name][1]}"' for name in missing)
    return (f"Allow {who} in System Settings > Privacy & Security, then quit and reopen that app. {where}. "
            "'dji-studio doctor --request-permissions' makes macOS ask and adds the app to the list.")


def _ask_accessibility(prompt: bool) -> bool:
    key = c_void_p.in_dll(_ax, "kAXTrustedCheckOptionPrompt")
    keys = (c_void_p * 1)(key.value)
    values = (c_void_p * 1)(c_void_p.in_dll(_cf, "kCFBooleanTrue" if prompt else "kCFBooleanFalse").value)
    options = _CFDictionaryCreate(None, keys, values, 1, None, None)  # both are constants: nothing to retain
    try:
        return _AXIsProcessTrustedWithOptions(options)
    finally:
        _CFRelease(options)


def request_permissions() -> dict[str, bool]:
    """Have macOS ask the user for whatever is missing; only the user can grant it."""
    granted = permissions()
    if not granted["accessibility"]:
        _ask_accessibility(True)
    if not granted["screen_recording"]:
        _CGRequestScreenCaptureAccess()
    return permissions()


def studio_elements() -> list[Element]:
    """Studio's windows, front to back; none without the accessibility permission."""
    return [child for pid in studio_pids()[:1] for child in Element.application(pid).children if child.role == "AXWindow"]


def main_window() -> Element | None:
    """The home screen or editor. Dialogs drawn by Studio are in a second window, ``AppOverlay``."""
    for window in studio_elements():
        rect = window.rect
        # While Studio is hidden, as silent mode leaves it, no window counts as a standard one.
        standard = window.get("AXSubrole") == "AXStandardWindow" or (
            message_mode() and window.get("AXIdentifier") != "SUUpdateAlert")
        if standard and window.title != OVERLAY and rect and rect.width > 500 and not window.get("AXModal"):
            return window
    return None


def find_dji_window() -> tuple[int, WindowRect] | None:
    window = main_window()
    return (window.window_id, window.rect) if window else None


def studio_windows_by_desktop() -> dict[str, list[int]]:
    """There is one desktop on macOS; the name is only for the caller's messages."""
    pids = studio_pids()
    return {"macOS": pids} if pids else {}


def window_pid(window: int) -> int:
    found = _take(_CGWindowListCopyWindowInfo(0x08, window)) or []  # that window only
    return next((item["kCGWindowOwnerPID"] for item in found if item["kCGWindowNumber"] == window), 0)


def window_process_path(window: int) -> str | None:
    return process_path(window_pid(window))


def _application(pid: int) -> int:
    """The NSRunningApplication for a process (autoreleased; short-lived use only)."""
    return _send(_objc.objc_getClass(b"NSRunningApplication"), "runningApplicationWithProcessIdentifier:", c_void_p,
                 (c_int, pid))


_objc = ctypes.CDLL("/usr/lib/libobjc.dylib")
_objc.objc_getClass.restype = _objc.sel_registerName.restype = c_void_p
_load("AppKit")


def _send(receiver: int, selector: str, result, *arguments):
    types, values = [kind for kind, _ in arguments], [value for _, value in arguments]
    function = ctypes.CFUNCTYPE(result, c_void_p, c_void_p, *types)(("objc_msgSend", _objc))
    return function(receiver, _objc.sel_registerName(selector.encode()), *values)


def close_window(window: int) -> bool:
    """Quit the program that owns the window, as its Quit menu item does."""
    application = _application(window_pid(window))
    return bool(application) and _send(application, "terminate", c_bool)


def quit_studio(timeout: float) -> bool:
    """Quit Studio, whether or not it shows a window (a hidden one has none to find)."""
    for pid in studio_pids():
        application = _application(pid)
        if application:
            _send(application, "terminate", c_bool)
    return bool(wait_until(lambda: not studio_pids(), timeout, 0.2))


def bring_forward(pid: int) -> None:
    """Give a program back the foreground."""
    application = _application(pid)
    if application:
        _send(application, "activateWithOptions:", c_bool, (ctypes.c_ulong, 0))


def activate_window(window: int, attempts: int = 10) -> bool:
    """Bring Studio forward; report whether it really is in front, at full size.

    macOS may ignore a request while the user works elsewhere, and Stage
    Manager first animates the window from its side strip, so this checks.
    """
    if message_mode():
        return _activate_silently(window)
    pid = window_pid(window)
    for attempt in range(attempts):
        if attempt % 2:
            subprocess.run(["/usr/bin/open", "-b", BUNDLE_ID], capture_output=True, timeout=10)
        else:
            Element.application(pid).set_flag("AXFrontmost", True)
        if wait_until(lambda: _in_front(pid, window), 0.8, 0.1):
            time.sleep(0.3)
            if _in_front(pid, window):
                return True
    return False


def _thinks_active(pid: int) -> bool:
    return bool(Element.application(pid).get("AXFrontmost"))


def _activate_silently(window: int) -> bool:
    """Make Studio itself take its window as the active one, which keys need.

    Two private window server records, sent to Studio alone: its application
    became active, its window became the key one. The program in front stays in
    front and keeps the keyboard.
    """
    pid, serial = window_pid(window), (c_uint32 * 2)()
    if not pid or _GetProcessForPID(pid, serial) != 0:
        return False

    def record(kind: int, **fields: int) -> None:
        data = (ctypes.c_uint8 * 0xF8)()
        data[0x04], data[0x08] = 0xF8, kind
        for name, value in fields.items():
            data[int(name[1:], 16)] = value
        struct.pack_into("<I", data, 0x3C, window)
        if kind != 0x0D:
            data[0x20:0x30] = [0xFF] * 16
        _SLPSPostEventRecordTo(serial, data)
    for _ in range(5):
        record(0x0D, x8a=1)
        time.sleep(0.05)
        record(1, x3a=0x10)
        record(2, x3a=0x10)
        if wait_until(lambda: _thinks_active(pid), 1.0, 0.1):
            return True
    return False


def _in_front(pid: int, window: int) -> bool:
    if foreground_pid() != pid:
        return False
    found = next((item for item in _windows_on_screen() if item["kCGWindowNumber"] == window), None)
    main = find_dji_window()
    return bool(found and main and _rect_of(found) == main[1])


# --- Silent mode ----------------------------------------------------------------------------

_skylight = _load("SkyLight", "/System/Library/PrivateFrameworks/")
_SLPSPostEventRecordTo = _declare(_skylight, "SLPSPostEventRecordTo", c_int32, c_void_p, c_void_p)
_SLPSGetFrontProcess = _declare(_skylight, "_SLPSGetFrontProcess", c_int32, c_void_p)
_SLSMainConnectionID = _declare(_skylight, "SLSMainConnectionID", c_int)
_SLSGetWindowTags = _declare(_skylight, "SLSGetWindowTags", c_int32, c_int, c_uint32, c_void_p, c_int)
_GetProcessForPID = _declare(_ax, "GetProcessForPID", c_int32, c_int, c_void_p)
_CGGetOnlineDisplayList = _declare(_cg, "CGGetOnlineDisplayList", c_int32, c_uint32, c_void_p, ctypes.POINTER(c_uint32))
_CGBeginDisplayConfiguration = _declare(_cg, "CGBeginDisplayConfiguration", c_int32, ctypes.POINTER(c_void_p))
_CGConfigureDisplayOrigin = _declare(_cg, "CGConfigureDisplayOrigin", c_int32, c_void_p, c_uint32, c_int32, c_int32)
_CGCompleteDisplayConfiguration = _declare(_cg, "CGCompleteDisplayConfiguration", c_int32, c_void_p, c_uint32)
PRIVATE_DISPLAY = (1440, 900)


def _displays() -> dict[int, WindowRect]:
    numbers, count = (c_uint32 * 32)(), c_uint32()
    _CGGetOnlineDisplayList(32, numbers, ctypes.byref(count))
    return {number: _display_rect(number) for number in numbers[:count.value]}


def _display_rect(number: int) -> WindowRect:
    bounds = _CGDisplayBounds(number)
    left, top = round(bounds.origin.x), round(bounds.origin.y)
    return WindowRect(left, top, left + round(bounds.size.width), top + round(bounds.size.height))


def stage() -> WindowRect:
    """The part of the desktop Studio's window belongs on: the main or the private display."""
    if not message_mode():
        return _display_rect(_CGMainDisplayID())
    rect = _displays().get(int(os.environ.get(DISPLAY_ENV) or 0))
    if not rect:
        from .errors import CliError, EXIT_UNSUPPORTED
        raise CliError(EXIT_UNSUPPORTED, "private_display_lost", "The private display for DJI Studio is gone; nothing was sent")
    return rect


@contextlib.contextmanager
def private_display():
    """Yield the number of a new display that exists only in memory, or None if macOS gives none.

    It lasts until the block or the process ends. It touches the other displays
    only at a corner, so the pointer does not wander onto it.
    """
    new = lambda name: _send(_send(_objc.objc_getClass(name), "alloc", c_void_p), "init", c_void_p)
    width, height = PRIVATE_DISPLAY
    before = _displays()
    if not all(_objc.objc_getClass(name) for name in (b"CGVirtualDisplay", b"CGVirtualDisplayDescriptor",
                                                      b"CGVirtualDisplaySettings", b"CGVirtualDisplayMode")):
        yield None
        return
    descriptor, settings = new(b"CGVirtualDisplayDescriptor"), new(b"CGVirtualDisplaySettings")
    queue = _declare(ctypes.CDLL(None), "dispatch_get_global_queue", c_void_p, c_long, ctypes.c_ulong)(0, 0)
    _send(descriptor, "setQueue:", None, (c_void_p, queue))
    _send(descriptor, "setName:", None, (c_void_p, _cfstring("dji-studio")))
    _send(descriptor, "setSizeInMillimeters:", None, (_Size, _Size(380, 238)))
    for name, value in (("MaxPixelsWide", width), ("MaxPixelsHigh", height), ("ProductID", 0x1234), ("VendorID", 0x3456),
                        ("SerialNum", 1)):
        _send(descriptor, f"set{name}:", None, (c_uint32, value))
    mode = _send(_send(_objc.objc_getClass(b"CGVirtualDisplayMode"), "alloc", c_void_p), "initWithWidth:height:refreshRate:",
                 c_void_p, (c_uint32, width), (c_uint32, height), (c_double, 60.0))
    _send(settings, "setHiDPI:", None, (c_uint32, 0))
    _send(settings, "setModes:", None,
          (c_void_p, _send(_objc.objc_getClass(b"NSArray"), "arrayWithObject:", c_void_p, (c_void_p, mode))))
    display = _send(_send(_objc.objc_getClass(b"CGVirtualDisplay"), "alloc", c_void_p), "initWithDescriptor:", c_void_p,
                    (c_void_p, descriptor))
    try:
        number = _send(display, "displayID", c_uint32) if display and _send(display, "applySettings:", c_bool,
                                                                           (c_void_p, settings)) else 0
        if number and wait_until(lambda: _displays().get(number), 5.0, 0.1):
            corner = max(before.values(), key=lambda rect: (rect.right, rect.bottom))
            configuration = c_void_p()
            if _CGBeginDisplayConfiguration(ctypes.byref(configuration)) == 0:
                _CGConfigureDisplayOrigin(configuration, number, corner.right, corner.bottom - 1)
                _CGCompleteDisplayConfiguration(configuration, 0)  # for as long as this process lives
            time.sleep(0.5)
            yield number
        else:
            yield None
    finally:
        if display:
            _send(display, "release", None)


def front_pid() -> int:
    """DJI Studio's process if it has the keyboard and the menu bar, else 0; where its windows are does not matter."""
    front, other = (c_uint32 * 2)(), (c_uint32 * 2)()
    _SLPSGetFrontProcess(front)
    return next((pid for pid in studio_pids() if _GetProcessForPID(pid, other) == 0 and tuple(other) == tuple(front)), 0)


def _silent_mark() -> Path:
    return _lock_directory().parent / "silent-studio"


def _started(pid: int) -> str:
    # ps writes the date in the caller's language: a Chinese terminal and an MCP client
    # without LANG would not recognise the same Studio.
    return subprocess.run(["/bin/ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True, timeout=5,
                          env={**os.environ, "LC_ALL": "C"}).stdout.strip()


def remember_silent_studio() -> None:
    """Note that the running Studio was started in silent mode, so a later command may take it over and close it."""
    for pid in studio_pids()[:1]:
        _silent_mark().parent.mkdir(parents=True, exist_ok=True)
        _silent_mark().write_text(f"{pid} {_started(pid)}")


def silent_studio(pid: int) -> bool:
    """Whether this Studio was started in silent mode and the user has not turned to it since."""
    try:
        return _silent_mark().read_text() == f"{pid} {_started(pid)}" and front_pid() != pid
    except OSError:
        return False


def show_studio(shown: bool) -> None:
    """Hide or show Studio's windows without bringing it to the front."""
    for pid in studio_pids()[:1]:
        Element.application(pid).set_flag("AXHidden", not shown)


def studio_shown() -> bool:
    """Whether any screen shows a window of Studio."""
    pids = studio_pids()
    return any(window["kCGWindowOwnerPID"] in pids for window in _windows_on_screen())


def hide_studio(settle: float = 0.0) -> None:
    """Hide Studio and wait until no window of it is on any screen, for at least ``settle`` seconds."""
    ends = time.monotonic() + max(settle, 3.0)
    quiet = time.monotonic() + settle
    while time.monotonic() < ends and studio_pids():
        if studio_shown():
            show_studio(False)
        elif time.monotonic() >= quiet:
            return
        time.sleep(0.05)


def system_prompt() -> str | None:
    """What macOS itself is asking about Studio, such as access to a folder.

    Questions about other programs are none of our business; if one is in the
    way, clicking reports that instead (``studio_covered``).
    """
    for window in _windows_on_screen():
        owner = _owner_name(window)
        if owner not in {"UserNotificationCenter", "SecurityAgent", "CoreServicesUIAgent"} or window["kCGWindowLayer"] < 0:
            continue
        texts = [str(item.get("AXValue")) for child in Element.application(window["kCGWindowOwnerPID"]).children
                 for item in child.walk(80) if item.role == "AXStaticText"]
        text = " ".join(texts)
        if owner == "SecurityAgent" or "DJI Studio" in text:
            return text or owner
    return None


# --- Pictures of a window ---------------------------------------------------------------------

_CGWindowListCreateImage = _declare(_cg, "CGWindowListCreateImage", c_void_p, _Rect, c_uint32, c_uint32, c_uint32)
_CGImageGetWidth = _declare(_cg, "CGImageGetWidth", ctypes.c_size_t, c_void_p)
_CGImageGetHeight = _declare(_cg, "CGImageGetHeight", ctypes.c_size_t, c_void_p)
_CGColorSpaceCreateWithName = _declare(_cg, "CGColorSpaceCreateWithName", c_void_p, c_void_p)
_CGBitmapContextCreate = _declare(_cg, "CGBitmapContextCreate", c_void_p, c_void_p, ctypes.c_size_t, ctypes.c_size_t,
                                  ctypes.c_size_t, ctypes.c_size_t, c_void_p, c_uint32)
_CGContextDrawImage = _declare(_cg, "CGContextDrawImage", None, c_void_p, _Rect, c_void_p)


@dataclass(frozen=True)
class Picture:
    """What a window shows, one pixel per point, in sRGB."""
    width: int
    height: int
    data: bytes  # RGBX rows

    def pixel(self, x: int, y: int) -> tuple[int, int, int]:
        offset = (y * self.width + x) * 4
        red, green, blue = self.data[offset:offset + 3]
        return red, green, blue

    def save_png(self, path: Path) -> None:
        colours = bytearray(self.width * self.height * 3)
        for channel in range(3):
            colours[channel::3] = self.data[channel:self.width * self.height * 4:4]
        stride = self.width * 3
        rows = b"".join(b"\0" + colours[at:at + stride] for at in range(0, len(colours), stride))

        def chunk(kind: bytes, body: bytes) -> bytes:
            return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))
        path.write_bytes(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", self.width, self.height, 8, 2, 0, 0, 0))
                         + chunk(b"IDAT", zlib.compress(rows, 6)) + chunk(b"IEND", b""))


def picture(window: int) -> Picture | None:
    """None without the screen recording permission or when the window is gone."""
    image = _CGWindowListCreateImage(_Rect.in_dll(_cg, "CGRectNull"), 0x08, window, 0x01 | 0x10)  # no shadow, 1 px per point
    if not image:
        return None
    width, height = _CGImageGetWidth(image), _CGImageGetHeight(image)
    space = _CGColorSpaceCreateWithName(c_void_p.in_dll(_cg, "kCGColorSpaceSRGB"))
    data = ctypes.create_string_buffer(width * height * 4)
    context = _CGBitmapContextCreate(data, width, height, 8, width * 4, space, 5)  # kCGImageAlphaNoneSkipLast
    try:
        if not context:
            return None
        _CGContextDrawImage(context, _Rect(_Point(0, 0), _Size(width, height)), image)
        return Picture(width, height, data.raw)
    finally:
        for value in (context, space, image):
            if value:
                _CFRelease(value)


# --- System state -------------------------------------------------------------------

_CGSessionCopyCurrentDictionary = _declare(_cg, "CGSessionCopyCurrentDictionary", c_void_p)
_IOPMAssertionCreateWithName = _declare(_iokit, "IOPMAssertionCreateWithName", c_int32, c_void_p, c_uint32,
                                        c_void_p, ctypes.POINTER(c_uint32))
_IOPMAssertionRelease = _declare(_iokit, "IOPMAssertionRelease", c_int32, c_uint32)


@contextlib.contextmanager
def keep_awake(display: bool = False):
    """Stop macOS from sleeping when idle until the block ends.

    With ``display`` the screen stays on as well: once it is off macOS locks it,
    and Studio cannot be driven behind a locked screen. The lid, the Sleep
    command or a low battery still win. macOS drops the request by itself if
    this process dies.
    """
    kind = _cfstring("PreventUserIdleDisplaySleep" if display else "PreventUserIdleSystemSleep")
    reason, assertion = _cfstring("dji-studio is running a job"), c_uint32()
    try:
        held = _IOPMAssertionCreateWithName(kind, 255, reason, ctypes.byref(assertion)) == 0
    finally:
        _CFRelease(kind)
        _CFRelease(reason)
    try:
        yield
    finally:
        if held:
            _IOPMAssertionRelease(assertion)


LOCK_PREFIX = ""
STUDIO_LOCK = "studio"  # held by whichever command is driving Studio
_held_locks: dict[str, list] = {}  # name -> [owning thread, depth, file descriptor]
_held_guard = threading.Lock()


def _lock_directory() -> Path:
    # Not the temporary directory: macOS empties that, and a lock file replaced
    # while it is held would let a second holder in.
    return Path.home() / "Library" / "Application Support" / "dji-studio-cli" / "locks"


def _lock_file(path: Path) -> int | None:
    """Open and lock the file, or None if another process has it."""
    while True:
        descriptor = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(descriptor)
            return None
        # The last owner may have removed the file between the two calls. Its
        # lock then guards nothing: others would lock the new file.
        try:
            if os.path.samestat(os.fstat(descriptor), os.stat(path)):
                return descriptor
        except FileNotFoundError:
            pass
        os.close(descriptor)


@contextlib.contextmanager
def exclusive(name: str):
    """Yield True while this process alone holds the named lock, False if another one has it.

    The kernel frees the lock when its owner dies, so a killed run never leaves
    a stale one. The file goes with the lock, except Studio's, which is always
    the same one; there is one per workflow file otherwise, and they would pile
    up. The owning thread may take it again.
    """
    keep = name == STUDIO_LOCK
    name, me = LOCK_PREFIX + name, threading.get_ident()
    with _held_guard:
        entry = _held_locks.get(name)
        if entry is None:
            directory = _lock_directory()
            directory.mkdir(parents=True, exist_ok=True)
            descriptor = _lock_file(directory / name)
            held = descriptor is not None
            if held:
                _held_locks[name] = entry = [me, 0, descriptor]
        else:
            held = entry[0] == me
        if held:
            entry[1] += 1
    try:
        yield held
    finally:
        if held:
            with _held_guard:
                entry[1] -= 1
                if not entry[1]:
                    del _held_locks[name]
                    if not keep:
                        with contextlib.suppress(OSError):
                            os.unlink(_lock_directory() / name)  # while it is still locked, see _lock_file
                    os.close(entry[2])


def input_desktop_available() -> bool:
    """False while the screen is locked or another user's session is in front."""
    session = _take(_CGSessionCopyCurrentDictionary()) or {}
    return bool(session.get("kCGSSessionOnConsoleKey")) and not session.get("CGSSessionScreenIsLocked")


_CGMainDisplayID = _declare(_cg, "CGMainDisplayID", c_uint32)
_CGDisplayBounds = _declare(_cg, "CGDisplayBounds", _Rect, c_uint32)
WINDOW_SIZE = (1280, 720)  # points; every verified position is relative to a window of this size
MENU_BAR = 40


def desktop_report() -> dict:
    """Main screen size in points and whether Studio's window can be driven on it."""
    size, granted = _CGDisplayBounds(_CGMainDisplayID()).size, permissions()
    width, height = int(size.width), int(size.height)
    fits = width >= WINDOW_SIZE[0] and height >= WINDOW_SIZE[1] + MENU_BAR
    return {
        "width": width, "height": height, "permissions": granted,
        "accessibility_limited": granted["accessibility"] and accessibility_limited(),
        "fits": fits,  # does not matter with --headless, which brings its own display
        "verified": fits and all(granted.values()),
        "interactive": input_desktop_available(),
    }


def environment_summary() -> dict:
    import platform

    def sysctl(name: str) -> str | None:
        try:
            return subprocess.run(["/usr/sbin/sysctl", "-n", name], capture_output=True, text=True, timeout=5).stdout.strip() or None
        except (OSError, subprocess.SubprocessError):
            return None
    return {"os": {"product": "macOS", "display_version": platform.mac_ver()[0], "build": sysctl("kern.osversion"),
                   "architecture": platform.machine()},
            "gpus": [{"name": sysctl("machdep.cpu.brand_string"), "vendor": "Apple", "driver": None}]}


def wait_until(predicate: Callable[[], object], timeout: float, interval: float = 0.1):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        last = predicate()
        if last:
            return last
        time.sleep(interval)
    return predicate()
