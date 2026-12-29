from __future__ import annotations

import contextlib
import ctypes
import os
import time
from ctypes import wintypes
from dataclasses import dataclass
from typing import Callable

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

user32.EnumWindows.argtypes = [ctypes.c_void_p, wintypes.LPARAM]
user32.EnumWindows.restype = wintypes.BOOL
user32.IsWindowVisible.argtypes = [wintypes.HWND]
user32.IsWindowVisible.restype = wintypes.BOOL
user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetForegroundWindow.restype = wintypes.HWND
user32.SetForegroundWindow.argtypes = [wintypes.HWND]
user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
user32.BringWindowToTop.argtypes = [wintypes.HWND]
user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
user32.OpenClipboard.argtypes = [wintypes.HWND]
user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
user32.SetClipboardData.restype = wintypes.HANDLE
user32.OpenInputDesktop.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
user32.OpenInputDesktop.restype = wintypes.HANDLE
user32.CloseDesktop.argtypes = [wintypes.HANDLE]
user32.OpenDesktopW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
user32.OpenDesktopW.restype = wintypes.HANDLE
user32.GetProcessWindowStation.restype = wintypes.HANDLE
user32.EnumDesktopsW.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.LPARAM]
user32.EnumDesktopWindows.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.LPARAM]
user32.GetThreadDesktop.argtypes = [wintypes.DWORD]
user32.GetThreadDesktop.restype = wintypes.HANDLE
user32.GetUserObjectInformationW.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
user32.GetDC.argtypes = [wintypes.HWND]
user32.GetDC.restype = wintypes.HDC
user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
gdi32.GetPixel.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
gdi32.GetPixel.restype = wintypes.COLORREF

kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
kernel32.GlobalLock.restype = ctypes.c_void_p
kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
kernel32.GetCurrentThreadId.restype = wintypes.DWORD
kernel32.SetThreadExecutionState.argtypes = [wintypes.DWORD]
kernel32.SetThreadExecutionState.restype = wintypes.DWORD
kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
kernel32.CreateMutexW.restype = wintypes.HANDLE
kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
kernel32.WaitForSingleObject.restype = wintypes.DWORD
kernel32.ReleaseMutex.argtypes = [wintypes.HANDLE]

MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_WHEEL = 0x0800
KEYEVENTF_KEYUP = 0x0002

VK = {
    "ctrl": 0x11, "alt": 0x12, "shift": 0x10, "f4": 0x73,
    "enter": 0x0D, "esc": 0x1B, "tab": 0x09, "space": 0x20,
    "backspace": 0x08, "delete": 0x2E, "home": 0x24, "end": 0x23,
    "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28,
    "pageup": 0x21, "pagedown": 0x22,
}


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


def enable_dpi_awareness() -> None:
    try:
        user32.SetProcessDPIAware()
    except Exception:
        pass


def list_visible_windows() -> list[tuple[int, int, str, str, WindowRect]]:
    enable_dpi_awareness()
    found: list[tuple[int, int, str, str, WindowRect]] = []
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    @callback_type
    def callback(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        title_buf = ctypes.create_unicode_buffer(512)
        class_buf = ctypes.create_unicode_buffer(256)
        user32.GetWindowTextW(hwnd, title_buf, len(title_buf))
        user32.GetClassNameW(hwnd, class_buf, len(class_buf))
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        rect = wintypes.RECT()
        if user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            found.append((int(hwnd), int(pid.value), title_buf.value, class_buf.value,
                          WindowRect(rect.left, rect.top, rect.right, rect.bottom)))
        return True

    user32.EnumWindows(callback, 0)
    return found


def find_dji_window() -> tuple[int, WindowRect] | None:
    # Newer builds give the embedded video surface the same title and Qt
    # class as the editor. Keep foreground process priority, then prefer its
    # largest Studio window regardless of the video surface's z-order.
    candidates = [(hwnd, pid, rect) for hwnd, pid, title, cls, rect in list_visible_windows()
                  if cls.startswith("Qt") and "DJI Studio" in title and rect.width > 500]
    if not candidates:
        return None
    owner = candidates[0][1]
    return max(((hwnd, rect) for hwnd, pid, rect in candidates if pid == owner),
               key=lambda item: item[1].width * item[1].height)


def studio_overlay(hwnd: int, rect: WindowRect) -> int | None:
    """Current Studio draws export settings in a separate full-window Qt surface."""
    owner = window_pid(hwnd)
    return next((h for h, pid, title, cls, bounds in list_visible_windows()
                 if owner and pid == owner and title == "AppOverlay"
                 and cls.startswith("Qt") and bounds == rect), None)


def defer_studio_update(owner: int) -> None:
    """Only dismiss this Studio process's verified 'Remind me later' prompt."""
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(owner, ctypes.byref(pid))
    for hwnd, process, title, cls, _ in list_visible_windows():
        if process != pid.value or title != "软件更新" or cls != "#32770":
            continue
        button = user32.GetDlgItem(hwnd, 101)
        if button and user32.IsWindowVisible(button):
            label = ctypes.create_unicode_buffer(64)
            user32.SendMessageW(button, 13, len(label), label)
            if label.value == "稍后提醒我":
                user32.PostMessageW(button, 0x00F5, 0, 0)
                time.sleep(0.6)


def native_dialog(owner: int) -> dict | None:
    """An unexpected standard dialog (message box) of this Studio process, with its text."""
    pid = window_pid(owner)
    for hwnd, process, title, cls, _ in list_visible_windows():
        # The file pickers are driven by the caller; the update prompt has its own handler.
        if process != pid or cls != "#32770" or title in {"软件更新", "打开", "Open", "选择文件夹", "Select Folder"}:
            continue
        texts: list[str] = []

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def collect(child, _):
            buf = ctypes.create_unicode_buffer(512)
            user32.GetWindowTextW(child, buf, len(buf))
            if buf.value:
                texts.append(buf.value)
            return True

        user32.EnumChildWindows(hwnd, collect, 0)
        return {"title": title, "text": " | ".join(texts)[:500]}
    return None


def import_dialog(owner: int, *, folder=False) -> tuple[int, WindowRect] | None:
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(owner, ctypes.byref(pid))
    for hwnd, process, title, cls, rect in list_visible_windows():
        if (process == pid.value and cls == "#32770"
                and title in ({"选择文件夹", "Select Folder"} if folder else {"打开", "Open"}) and rect.width >= 1200 and rect.height >= 700):
            return hwnd, rect
    return None


def submit_import_dialog(hwnd: int, value: str, *, folder=False) -> bool:
    """Use the Windows common dialog file-name edit and IDOK controls."""
    controls = {}
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    @callback_type
    def collect(child, _):
        name = ctypes.create_unicode_buffer(64)
        user32.GetClassNameW(child, name, len(name))
        if user32.IsWindowVisible(child):
            controls[(name.value, user32.GetDlgCtrlID(child))] = child
        return True

    user32.EnumChildWindows(hwnd, collect, 0)
    edit = controls.get(("Edit", 1152 if folder else 1148))
    button = controls.get(("Button", 1))
    if not edit or not button:
        return False
    user32.SendMessageW(edit, 0x000C, 0, ctypes.c_wchar_p(value))  # WM_SETTEXT
    check = ctypes.create_unicode_buffer(len(value) + 2)
    user32.SendMessageW(edit, 0x000D, len(check), check)  # WM_GETTEXT
    if check.value != value:
        return False
    return bool(user32.PostMessageW(button, 0x00F5, 0, 0))  # BM_CLICK


def process_active(pid: int) -> bool:
    """Treat access denied as potentially live to avoid a competing publisher."""
    handle = kernel32.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
    if not handle:
        return ctypes.get_last_error() != 87  # ERROR_INVALID_PARAMETER for exited PID
    try:
        return kernel32.WaitForSingleObject(wintypes.HANDLE(handle), 0) != 0
    finally:
        kernel32.CloseHandle(handle)


def process_path(pid: int) -> str | None:
    process = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not process:
        return None
    try:
        size = wintypes.DWORD(32768)
        buf = ctypes.create_unicode_buffer(size.value)
        if kernel32.QueryFullProcessImageNameW(process, 0, buf, ctypes.byref(size)):
            return buf.value
        return None
    finally:
        kernel32.CloseHandle(process)


def studio_windows_by_desktop() -> dict[str, list[int]]:
    """Main DJI Studio windows on every desktop of this window station.

    Studio keeps a windowless background helper running from the same
    executable, so a process list cannot tell whether a usable instance
    exists; its main window can. Returns {desktop name: [pid, ...]}.
    """
    found: dict[str, list[int]] = {}
    names: list[str] = []
    name_cb = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.LPWSTR, wintypes.LPARAM)

    @name_cb
    def collect_name(name, _):
        names.append(name)
        return True

    station = user32.GetProcessWindowStation()
    user32.EnumDesktopsW(station, collect_name, 0)
    window_cb = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    for name in names:
        desktop = user32.OpenDesktopW(name, 0, False, 0x0041)  # DESKTOP_READOBJECTS | DESKTOP_ENUMERATE
        if not desktop:
            continue
        pids: list[int] = []

        @window_cb
        def collect_window(hwnd, _):
            title = ctypes.create_unicode_buffer(256)
            cls = ctypes.create_unicode_buffer(256)
            user32.GetWindowTextW(hwnd, title, 256)
            user32.GetClassNameW(hwnd, cls, 256)
            rect = wintypes.RECT()
            user32.GetWindowRect(hwnd, ctypes.byref(rect))
            if (user32.IsWindowVisible(hwnd) and cls.value.startswith("Qt") and "DJI Studio" in title.value
                    and rect.right - rect.left > 500):
                pids.append(window_pid(hwnd))
            return True

        try:
            user32.EnumDesktopWindows(desktop, collect_window, 0)
        finally:
            user32.CloseDesktop(desktop)
        if pids:
            found[name] = pids
    return found


def current_desktop_name() -> str:
    desktop = user32.GetThreadDesktop(kernel32.GetCurrentThreadId())
    buffer = ctypes.create_unicode_buffer(256)
    needed = wintypes.DWORD()
    user32.GetUserObjectInformationW(desktop, 2, buffer, ctypes.sizeof(buffer), ctypes.byref(needed))  # UOI_NAME
    return buffer.value


def window_process_path(hwnd: int) -> str | None:
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    process = kernel32.OpenProcess(0x1000, False, pid.value)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not process:
        return None
    try:
        size = wintypes.DWORD(32768)
        buf = ctypes.create_unicode_buffer(size.value)
        if kernel32.QueryFullProcessImageNameW(process, 0, buf, ctypes.byref(size)):
            return buf.value
        return None
    finally:
        kernel32.CloseHandle(process)


def window_pid(hwnd: int) -> int:
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return int(pid.value)


def foreground_pid() -> int:
    fg = user32.GetForegroundWindow()
    return window_pid(fg) if fg else 0


@contextlib.contextmanager
def keep_awake():
    """Stop Windows from sleeping when idle until the block ends.

    Sleep freezes Studio and ffmpeg alike. The display may still turn off, and
    the power button, the lid or a low battery still win. Windows drops the
    request by itself if this process dies.
    """
    kernel32.SetThreadExecutionState(0x80000001)  # ES_CONTINUOUS | ES_SYSTEM_REQUIRED
    try:
        yield
    finally:
        kernel32.SetThreadExecutionState(0x80000000)


LOCK_PREFIX = "Local\\dji-studio-cli-"
STUDIO_LOCK = "studio"  # held by whichever command is driving Studio


@contextlib.contextmanager
def exclusive(name: str):
    """Yield True while this process alone holds the named lock, False if another one has it.

    A named mutex needs no file and Windows frees it when its owner dies, so a
    killed run never leaves a stale lock. The owning thread may take it again.
    """
    handle = kernel32.CreateMutexW(None, False, LOCK_PREFIX + name)
    if not handle:  # an elevated process owns it
        yield False
        return
    try:
        held = kernel32.WaitForSingleObject(handle, 0) in (0, 0x80)  # WAIT_OBJECT_0, WAIT_ABANDONED
        try:
            yield held
        finally:
            if held:
                kernel32.ReleaseMutex(handle)
    finally:
        kernel32.CloseHandle(handle)


def input_desktop_available() -> bool:
    """False while the workstation is locked or showing the secure desktop."""
    desktop = user32.OpenInputDesktop(0, False, 0x0100)  # DESKTOP_SWITCHDESKTOP
    if not desktop:
        return False
    user32.CloseDesktop(desktop)
    return True


def desktop_report() -> dict:
    """Primary-screen geometry and scaling that the recorded coordinates assume."""
    enable_dpi_awareness()
    width, height = int(user32.GetSystemMetrics(0)), int(user32.GetSystemMetrics(1))
    try:
        dpi = int(user32.GetDpiForSystem())
    except (AttributeError, OSError):
        dpi = 96
    return {
        "width": width, "height": height, "dpi": dpi, "scale_percent": round(dpi * 100 / 96),
        "verified": (width, height, dpi) == (3840, 2160, 240),
        "interactive": input_desktop_available(),
    }


# --- Message-driven ("headless") input ---------------------------------------
#
# With DJI_CLI_INPUT_MODE=message every click, key, text entry and pixel read is
# delivered to the target window with window messages and PrintWindow instead
# of the real cursor, keyboard and screen. This lets Studio run on a private
# desktop that the user never sees (see outputs/P9-silent-control.md):
#   * clicks are synchronous SendMessage move/down/up, because an asynchronous
#     click is cancelled by the WM_MOUSELEAVE Windows queues when the real
#     cursor is not over the window;
#   * plain keys are posted with real scan codes;
#   * modifier chords (Ctrl+M, Shift+...) temporarily attach to Studio's input
#     thread and set the shared key state, then restore it;
#   * text is typed with WM_CHAR, so the clipboard is never used;
#   * pixels come from PrintWindow(PW_RENDERFULLCONTENT) of the target window.

INPUT_MODE_ENV = "DJI_CLI_INPUT_MODE"
_message_hwnd = 0

user32.SendMessageTimeoutW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM,
                                       wintypes.UINT, wintypes.UINT, ctypes.POINTER(ctypes.c_size_t)]
user32.ScreenToClient.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
user32.IsWindow.argtypes = [wintypes.HWND]
user32.MapVirtualKeyW.argtypes = [wintypes.UINT, wintypes.UINT]
user32.MapVirtualKeyW.restype = wintypes.UINT
user32.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]
gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
gdi32.CreateCompatibleDC.restype = wintypes.HDC
gdi32.CreateCompatibleBitmap.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
gdi32.CreateCompatibleBitmap.restype = wintypes.HBITMAP
gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
gdi32.SelectObject.restype = wintypes.HGDIOBJ
gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
gdi32.DeleteDC.argtypes = [wintypes.HDC]
gdi32.GetDIBits.argtypes = [wintypes.HDC, wintypes.HBITMAP, wintypes.UINT, wintypes.UINT, ctypes.c_void_p, ctypes.c_void_p, wintypes.UINT]

_VK_EXTENDED = {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E}
_MODIFIER_STATE = {0x11: (0x11, 0xA2), 0x10: (0x10, 0xA0), 0x12: (0x12, 0xA4)}


def message_mode() -> bool:
    return os.environ.get(INPUT_MODE_ENV) == "message"


def _message_target() -> int:
    from .errors import CliError, EXIT_UNSUPPORTED
    if not _message_hwnd or not user32.IsWindow(_message_hwnd):
        raise CliError(EXIT_UNSUPPORTED, "studio_window_lost", "The headless DJI Studio window is no longer available")
    return _message_hwnd


def _client_lparam(hwnd: int, x: int, y: int) -> int:
    point = wintypes.POINT(x, y)
    user32.ScreenToClient(hwnd, ctypes.byref(point))
    return ((point.y & 0xFFFF) << 16) | (point.x & 0xFFFF)


def _send(hwnd: int, message: int, wparam: int, lparam: int, timeout_ms: int = 3000) -> None:
    # A handler that opens a native modal dialog must not block the CLI.
    result = ctypes.c_size_t()
    user32.SendMessageTimeoutW(hwnd, message, wparam, lparam, 0x0002, timeout_ms, ctypes.byref(result))


def _key_lparam(vk: int, up: bool = False) -> int:
    value = 1 | (user32.MapVirtualKeyW(vk, 0) << 16)
    if vk in _VK_EXTENDED:
        value |= 1 << 24
    if up:
        value |= 0xC0000000
    return value


def _post_key(hwnd: int, vk: int) -> None:
    user32.PostMessageW(hwnd, 0x0100, vk, _key_lparam(vk))
    time.sleep(0.02)
    user32.PostMessageW(hwnd, 0x0101, vk, _key_lparam(vk, True))
    time.sleep(0.03)


def _message_chord(hwnd: int, modifiers: list[int], vk: int) -> None:
    thread = user32.GetWindowThreadProcessId(hwnd, None)
    own = kernel32.GetCurrentThreadId()
    user32.AttachThreadInput(own, thread, True)
    state = (ctypes.c_ubyte * 256)()
    user32.GetKeyboardState(state)
    saved = bytes(state)
    try:
        for modifier in modifiers:
            for code in _MODIFIER_STATE.get(modifier, (modifier,)):
                state[code] = 0x80
        user32.SetKeyboardState(state)
        for modifier in modifiers:
            user32.PostMessageW(hwnd, 0x0100, modifier, _key_lparam(modifier))
        time.sleep(0.05)
        _post_key(hwnd, vk)
        for modifier in reversed(modifiers):
            user32.PostMessageW(hwnd, 0x0101, modifier, _key_lparam(modifier, True))
        time.sleep(0.6)  # let Studio read the shared state before it is restored
    finally:
        user32.SetKeyboardState((ctypes.c_ubyte * 256).from_buffer_copy(saved))
        user32.AttachThreadInput(own, thread, False)


def window_pixel(hwnd: int, x: int, y: int) -> tuple[int, int, int]:
    """Pixel at screen point (x, y) as rendered by hwnd, even if hidden or covered."""
    point = wintypes.POINT(x, y)
    user32.ScreenToClient(hwnd, ctypes.byref(point))
    rect = wintypes.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(rect))
    width, height = rect.right - rect.left, rect.bottom - rect.top
    screen_dc = user32.GetDC(hwnd)
    memory_dc = gdi32.CreateCompatibleDC(screen_dc)
    bitmap = gdi32.CreateCompatibleBitmap(screen_dc, width, height)
    try:
        gdi32.SelectObject(memory_dc, bitmap)
        user32.PrintWindow(hwnd, memory_dc, 2)  # PW_RENDERFULLCONTENT
        value = gdi32.GetPixel(memory_dc, point.x, point.y)
    finally:
        gdi32.DeleteObject(bitmap)
        gdi32.DeleteDC(memory_dc)
        user32.ReleaseDC(hwnd, screen_dc)
    if value == 0xFFFFFFFF:
        return (0, 0, 0)
    return value & 0xFF, (value >> 8) & 0xFF, (value >> 16) & 0xFF


def window_pixels(hwnd: int, points: list[tuple[int, int]]) -> list[tuple[int, int, int]]:
    """Several screen-point pixels of hwnd from a single PrintWindow capture."""
    rect = wintypes.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(rect))
    width, height = rect.right - rect.left, rect.bottom - rect.top
    screen_dc = user32.GetDC(hwnd)
    memory_dc = gdi32.CreateCompatibleDC(screen_dc)
    bitmap = gdi32.CreateCompatibleBitmap(screen_dc, width, height)
    result = []
    try:
        gdi32.SelectObject(memory_dc, bitmap)
        user32.PrintWindow(hwnd, memory_dc, 2)
        for x, y in points:
            point = wintypes.POINT(x, y)
            user32.ScreenToClient(hwnd, ctypes.byref(point))
            value = gdi32.GetPixel(memory_dc, point.x, point.y)
            result.append((0, 0, 0) if value == 0xFFFFFFFF else (value & 0xFF, (value >> 8) & 0xFF, (value >> 16) & 0xFF))
    finally:
        gdi32.DeleteObject(bitmap)
        gdi32.DeleteDC(memory_dc)
        user32.ReleaseDC(hwnd, screen_dc)
    return result


def save_window_bmp(hwnd: int, path) -> bool:
    """Write what hwnd renders (even on a hidden desktop) to a 32-bit BMP file."""
    import struct
    rect = wintypes.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(rect))
    width, height = rect.right - rect.left, rect.bottom - rect.top
    if width <= 0 or height <= 0:
        return False
    screen_dc = user32.GetDC(hwnd)
    memory_dc = gdi32.CreateCompatibleDC(screen_dc)
    bitmap = gdi32.CreateCompatibleBitmap(screen_dc, width, height)
    try:
        gdi32.SelectObject(memory_dc, bitmap)
        if not user32.PrintWindow(hwnd, memory_dc, 2):
            return False
        header = struct.pack("<IiiHHIIiiII", 40, width, -height, 1, 32, 0, width * height * 4, 0, 0, 0, 0)
        pixels = ctypes.create_string_buffer(width * height * 4)
        info = ctypes.create_string_buffer(header + b"\0" * 16)
        gdi32.GetDIBits(memory_dc, bitmap, 0, height, pixels, info, 0)
    finally:
        gdi32.DeleteObject(bitmap)
        gdi32.DeleteDC(memory_dc)
        user32.ReleaseDC(hwnd, screen_dc)
    with open(path, "wb") as handle:
        handle.write(struct.pack("<2sIHHI", b"BM", 54 + len(pixels.raw), 0, 0, 54))
        handle.write(header)
        handle.write(pixels.raw)
    return True


def activate_window(hwnd: int, attempts: int = 3) -> bool:
    """Bring hwnd forward; report whether its process really owns the foreground."""
    if message_mode():
        # Never touch the user's foreground: only tell Qt it has focus.
        user32.PostMessageW(hwnd, 0x0007, 0, 0)  # WM_SETFOCUS
        time.sleep(0.2)
        return bool(user32.IsWindow(hwnd))
    target = window_pid(hwnd)
    for _ in range(max(1, attempts)):
        fg = user32.GetForegroundWindow()
        fg_pid = wintypes.DWORD()
        fg_tid = user32.GetWindowThreadProcessId(fg, ctypes.byref(fg_pid))
        own_tid = kernel32.GetCurrentThreadId()
        user32.AttachThreadInput(own_tid, fg_tid, True)
        user32.ShowWindow(hwnd, 9)
        user32.BringWindowToTop(hwnd)
        user32.SetForegroundWindow(hwnd)
        user32.AttachThreadInput(own_tid, fg_tid, False)
        time.sleep(0.18)
        if target and foreground_pid() == target:
            return True
    return False


_input_target_pid = 0


def set_input_target(hwnd: int | None) -> None:
    """Restrict synthetic mouse/keyboard input to the process that owns hwnd.

    Each click, key, paste, drag and wheel first checks that this process owns
    the foreground window, so a focus change can never deliver Studio's input
    (for example Ctrl+V or a shortcut) to an unrelated application.
    """
    global _input_target_pid, _message_hwnd
    _input_target_pid = window_pid(hwnd) if hwnd else 0
    _message_hwnd = int(hwnd or 0)


def _guard_input() -> None:
    if message_mode():
        if _message_hwnd:
            _message_target()
        return
    if not _input_target_pid:
        return
    from .errors import CliError, EXIT_UNSUPPORTED
    if not input_desktop_available():
        raise CliError(EXIT_UNSUPPORTED, "desktop_locked", "The interactive desktop is locked; GUI input was not sent")
    if foreground_pid() != _input_target_pid:
        raise CliError(EXIT_UNSUPPORTED, "focus_lost",
                       "DJI Studio is no longer the foreground application; input was not sent to another program")


def close_window(hwnd: int) -> bool:
    """Ask a window to close like its title-bar X, without needing keyboard focus."""
    return bool(user32.PostMessageW(hwnd, 0x0112, 0xF060, 0))  # WM_SYSCOMMAND, SC_CLOSE


def pixel_rgb(x: int, y: int) -> tuple[int, int, int]:
    """Read one physical screen pixel without adding an image-library dependency."""
    if message_mode():
        return window_pixel(_message_target(), x, y)
    hdc = user32.GetDC(None)
    if not hdc:
        return (0, 0, 0)
    try:
        value = gdi32.GetPixel(hdc, x, y)
        return value & 0xFF, (value >> 8) & 0xFF, (value >> 16) & 0xFF
    finally:
        user32.ReleaseDC(None, hdc)


def move(x: int, y: int) -> None:
    _guard_input()
    if message_mode():
        hwnd = _message_target()
        _send(hwnd, 0x0200, 0, _client_lparam(hwnd, x, y))  # WM_MOUSEMOVE
        time.sleep(0.05)
        return
    user32.SetCursorPos(x, y)
    time.sleep(0.05)


def overlay_click(hwnd: int, x: int, y: int) -> None:
    """Use synchronous events so Qt does not cancel the click on WM_MOUSELEAVE."""
    if not message_mode():
        click(x, y)
        return
    from .errors import CliError, EXIT_UNSUPPORTED
    editor = find_dji_window()
    if not editor or studio_overlay(*editor) != hwnd:
        raise CliError(EXIT_UNSUPPORTED, "studio_window_lost", "Export overlay no longer belongs to this editor")
    main, rect = editor
    if current_desktop_name().casefold() != "djicli-headless":
        raise CliError(EXIT_UNSUPPORTED, "overlay_not_ready", "Expected a private Studio desktop")
    # On a private desktop Qt tests hover against the origin. Prime the
    # transparent overlay from the editor at its inert heading, then restore
    # the exact geometry before sending the real click. Never move the cursor.
    # Retry only the inert heading, never replay an actual export click.
    for _ in range(4):
        if user32.GetWindowLongW(hwnd, -20) & 0x20:
            try:
                user32.SetWindowPos(main, 0, -1720, -960, 0, 0, 0x15)
                time.sleep(0.7)
                shifted = find_dji_window()
                if not shifted or shifted[0] != main or studio_overlay(*shifted) != hwnd:
                    raise CliError(EXIT_UNSUPPORTED, "studio_window_lost", "Studio overlay changed during positioning")
                q = shifted[1]
                set_input_target(main)
                move(*q.point(1700 / 3413, 850 / 1920))
                time.sleep(0.2)
                click(*q.point(1700 / 3413, 300 / 1920))
                time.sleep(0.3)
            finally:
                user32.SetWindowPos(main, 0, rect.left, rect.top, 0, 0, 0x15)
            time.sleep(0.7)
        if find_dji_window() != editor or studio_overlay(*editor) != hwnd:
            raise CliError(EXIT_UNSUPPORTED, "studio_window_lost", "Studio overlay changed before click")
        set_input_target(hwnd)
        move(*rect.point(1700 / 3413, 850 / 1920))
        time.sleep(0.2)
        if not (user32.GetWindowLongW(hwnd, -20) & 0x20):
            break
    else:
        raise CliError(EXIT_UNSUPPORTED, "overlay_not_ready", "Studio has not enabled its export controls")
    click(x, y)


def click(x: int, y: int, count: int = 1) -> None:
    if message_mode():
        hwnd = _message_target()
        lparam = _client_lparam(hwnd, x, y)
        for _ in range(count):
            _send(hwnd, 0x0200, 0, lparam)
            _send(hwnd, 0x0201, 1, lparam)  # WM_LBUTTONDOWN, MK_LBUTTON
            _send(hwnd, 0x0202, 0, lparam)  # WM_LBUTTONUP
            time.sleep(0.08)
        return
    move(x, y)
    for _ in range(count):
        user32.mouse_event(MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
        time.sleep(0.04)
        user32.mouse_event(MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
        time.sleep(0.08)


def drag_slow(x1: int, y1: int, x2: int, y2: int, steps: int = 80) -> None:
    """Hold the left button long enough for Qt's cross-widget drag-and-drop."""
    if message_mode():
        # Studio's media-to-timeline drag is QML (press, moves with MK_LBUTTON,
        # release), not OLE drag-and-drop, so messages can perform it.
        hwnd = _message_target()
        _send(hwnd, 0x0200, 0, _client_lparam(hwnd, x1, y1))
        _send(hwnd, 0x0201, 1, _client_lparam(hwnd, x1, y1))
        time.sleep(0.45)
        for index in range(1, steps + 1):
            px = round(x1 + (x2 - x1) * index / steps)
            py = round(y1 + (y2 - y1) * index / steps)
            _send(hwnd, 0x0200, 1, _client_lparam(hwnd, px, py))  # MK_LBUTTON held
            time.sleep(0.025)
        time.sleep(0.8)
        _send(hwnd, 0x0202, 0, _client_lparam(hwnd, x2, y2))
        return
    move(x1, y1)
    user32.mouse_event(MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
    time.sleep(0.45)
    for index in range(1, steps + 1):
        if index % 20 == 0 and _input_target_pid and foreground_pid() != _input_target_pid:
            user32.mouse_event(MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
            _guard_input()
        user32.SetCursorPos(
            round(x1 + (x2 - x1) * index / steps),
            round(y1 + (y2 - y1) * index / steps),
        )
        time.sleep(0.025)
    time.sleep(0.8)
    user32.mouse_event(MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)


def wheel(x: int, y: int, delta: int) -> None:
    if message_mode():
        hwnd = _message_target()
        move(x, y)
        # WM_MOUSEWHEEL carries screen coordinates; large deltas are split in notches.
        step = 120 if delta > 0 else -120
        for _ in range(max(1, abs(delta) // 120)):
            user32.PostMessageW(hwnd, 0x020A, (step & 0xFFFF) << 16, ((y & 0xFFFF) << 16) | (x & 0xFFFF))
            time.sleep(0.01)
        return
    move(x, y)
    user32.mouse_event(MOUSEEVENTF_WHEEL, 0, 0, delta, 0)


def _vk(name: str) -> int:
    low = name.lower()
    if low in VK:
        return VK[low]
    if len(name) == 1:
        code = user32.VkKeyScanW(ord(name))
        if code != -1:
            return code & 0xFF
    raise ValueError(f"unsupported key name: {name!r}")


def press(combo: str, pause: float = 0.03) -> None:
    codes = [_vk(part) for part in combo.split("+")]
    _guard_input()
    if message_mode():
        hwnd = _message_target()
        user32.PostMessageW(hwnd, 0x0007, 0, 0)  # WM_SETFOCUS: keys need Qt's focus item
        time.sleep(0.05)
        if len(codes) == 1:
            _post_key(hwnd, codes[0])
        else:
            _message_chord(hwnd, codes[:-1], codes[-1])
        return
    for code in codes:
        user32.keybd_event(code, 0, 0, 0)
        time.sleep(pause)
    for code in reversed(codes):
        user32.keybd_event(code, 0, KEYEVENTF_KEYUP, 0)
        time.sleep(pause)


def repeat_key(name: str, count: int, interval: float = 0.018) -> None:
    code = _vk(name)
    if message_mode():
        _guard_input()
        hwnd = _message_target()
        for _ in range(count):
            _post_key(hwnd, code)
        return
    for index in range(count):
        if index % 15 == 0:
            _guard_input()
        user32.keybd_event(code, 0, 0, 0)
        user32.keybd_event(code, 0, KEYEVENTF_KEYUP, 0)
        time.sleep(interval)


def set_clipboard_text(text: str) -> None:
    data = (text + "\0").encode("utf-16-le")
    for _ in range(20):
        if user32.OpenClipboard(None):
            break
        time.sleep(0.05)
    else:
        raise RuntimeError("cannot open Windows clipboard")
    try:
        user32.EmptyClipboard()
        handle = kernel32.GlobalAlloc(0x0002, len(data))
        if not handle:
            raise RuntimeError("GlobalAlloc failed for clipboard")
        pointer = kernel32.GlobalLock(handle)
        if not pointer:
            raise RuntimeError("GlobalLock failed for clipboard")
        try:
            ctypes.memmove(pointer, data, len(data))
        finally:
            kernel32.GlobalUnlock(handle)
        if not user32.SetClipboardData(13, handle):  # CF_UNICODETEXT
            raise RuntimeError("SetClipboardData failed")
    finally:
        user32.CloseClipboard()


def paste_text(text: str, settle: float = 0.18) -> None:
    _guard_input()
    if message_mode():
        # Replace the focused field's text by typing; the clipboard is untouched.
        hwnd = _message_target()
        _post_key(hwnd, VK["end"])
        for _ in range(120):
            _post_key(hwnd, VK["backspace"])
        for character in text:
            user32.PostMessageW(hwnd, 0x0102, ord(character), 1)  # WM_CHAR
            time.sleep(0.02)
        time.sleep(settle)
        return
    set_clipboard_text(text)
    time.sleep(0.08)
    press("ctrl+a")
    time.sleep(0.05)
    press("ctrl+v")
    time.sleep(settle)


def wait_until(predicate: Callable[[], object], timeout: float, interval: float = 0.1):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = predicate()
        if last:
            return last
        time.sleep(interval)
    return predicate()
