"""Run a CLI command against DJI Studio on a private, never-displayed desktop.

``dji-studio <command> --headless`` re-launches the same command as a child
process on the desktop ``WinSta0\\djicli-headless``. Processes inherit their
desktop, so the Studio the child starts lives there too and nothing appears on
the user's screen, taskbar or Alt+Tab. Window messages cannot cross desktops,
which is why the driver itself must run on that desktop. The child sets
``DJI_CLI_INPUT_MODE=message`` so all GUI input is sent as window messages (see
windows.py) and the user's mouse, keyboard, foreground and clipboard are never
used. The parent streams the child's stdout/stderr and returns its exit code.

A Studio that is still encoding after a timeout keeps the desktop alive, so a
later ``--headless --resume`` reconnects to the same instance.
"""
from __future__ import annotations

import codecs
import ctypes
import json
import os
import subprocess
import sys
import tempfile
import time
from ctypes import wintypes
from pathlib import Path

from .errors import CliError, EXIT_UNSUPPORTED
from .windows import INPUT_MODE_ENV, find_dji_window, save_window_bmp

DESKTOP_NAME = "djicli-headless"
CHILD_ENV = "DJI_CLI_HEADLESS_CHILD"

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_user32.OpenDesktopW.restype = wintypes.HANDLE
_user32.OpenDesktopW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
_user32.CreateDesktopW.restype = wintypes.HANDLE
_user32.CreateDesktopW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p]
_user32.CloseDesktop.argtypes = [wintypes.HANDLE]
_GENERIC_ALL = 0x10000000


class _StartupInfo(ctypes.Structure):
    _fields_ = [("cb", wintypes.DWORD), ("lpReserved", wintypes.LPWSTR), ("lpDesktop", wintypes.LPWSTR),
                ("lpTitle", wintypes.LPWSTR), ("dwX", wintypes.DWORD), ("dwY", wintypes.DWORD),
                ("dwXSize", wintypes.DWORD), ("dwYSize", wintypes.DWORD), ("dwXCountChars", wintypes.DWORD),
                ("dwYCountChars", wintypes.DWORD), ("dwFillAttribute", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                ("wShowWindow", wintypes.WORD), ("cbReserved2", wintypes.WORD), ("lpReserved2", ctypes.c_void_p),
                ("hStdInput", wintypes.HANDLE), ("hStdOutput", wintypes.HANDLE), ("hStdError", wintypes.HANDLE)]


class _ProcessInfo(ctypes.Structure):
    _fields_ = [("hProcess", wintypes.HANDLE), ("hThread", wintypes.HANDLE),
                ("dwProcessId", wintypes.DWORD), ("dwThreadId", wintypes.DWORD)]


_kernel32.CreateProcessW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, ctypes.c_void_p, ctypes.c_void_p, wintypes.BOOL,
                                     wintypes.DWORD, ctypes.c_void_p, wintypes.LPCWSTR,
                                     ctypes.POINTER(_StartupInfo), ctypes.POINTER(_ProcessInfo)]
_kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
_kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
_kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
_kernel32.CloseHandle.argtypes = [wintypes.HANDLE]


def is_child() -> bool:
    return os.environ.get(CHILD_ENV) == "1"


def _ensure_desktop() -> int:
    handle = _user32.OpenDesktopW(DESKTOP_NAME, 0, False, _GENERIC_ALL)
    if not handle:
        handle = _user32.CreateDesktopW(DESKTOP_NAME, None, None, 0, _GENERIC_ALL, None)
    if not handle:
        raise CliError(EXIT_UNSUPPORTED, "headless_desktop_failed",
                       f"Could not create the private desktop {DESKTOP_NAME!r} (error {ctypes.get_last_error()})")
    return int(handle)


def _environment_block(env: dict[str, str]) -> ctypes.Array:
    text = "".join(f"{key}={value}\0" for key, value in sorted(env.items(), key=lambda item: item[0].upper())) + "\0"
    return ctypes.create_unicode_buffer(text, len(text))


def _forward(source, sink, position: int, decoder, final: bool = False) -> int:
    """Copy the child's new output to ``sink``.

    The child already writes UTF-8 with Windows line ends, so its bytes go to
    the sink's byte buffer untouched: writing them as text would turn each
    ``\\r\\n`` into ``\\r\\r\\n``. A sink without a buffer gets text from the
    incremental ``decoder``, so a read that ends inside a multi-byte character
    (Chinese paths) waits for the rest instead of becoming U+FFFD.
    """
    source.seek(position)
    data = source.read()
    buffer = getattr(sink, "buffer", None)
    if buffer is not None:
        if data:
            sink.flush()
            buffer.write(data)
            buffer.flush()
        return position + len(data)
    text = decoder.decode(data, final=final)
    if text:
        sink.write(text)
        sink.flush()
    return position + len(data)


def refuse(argv: list[str], error: CliError) -> int:
    if "--json" in argv:
        payload = {"job_id": None, "status": "failed", "input": None, "output": None,
                   "backend": "dji-studio-headless", "studio_version": None, "elapsed_ms": 0,
                   "error": error.as_error()}
        print(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), flush=True)
        if argv and argv[0] in {"batch", "apply"}:
            print(json.dumps({"type": "summary", "total": 1, "succeeded": 0, "skipped": 0, "failed": 1,
                              "partial": False, "exit_code": error.exit_code, "elapsed_ms": 0}), flush=True)
    else:
        print(f"error [{error.error_code}]: {error.message}", file=sys.stderr)
    return error.exit_code


def run_headless(argv: list[str]) -> int:
    """Re-run ``argv`` on the private desktop and relay its output and exit code."""
    if find_dji_window():
        return refuse(argv, CliError(
            EXIT_UNSUPPORTED, "studio_visible",
            "DJI Studio is open on your desktop. Studio is single-instance; close it before using --headless."))
    desktop = _ensure_desktop()
    try:
        source_root = str(Path(__file__).resolve().parents[1])
        env = dict(os.environ)
        env[CHILD_ENV] = "1"
        env[INPUT_MODE_ENV] = "message"
        env["PYTHONPATH"] = source_root + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        env.setdefault("PYTHONUTF8", "1")
        env["PYTHONIOENCODING"] = "utf-8"
        command = subprocess.list2cmdline([sys.executable, "-m", "dji_studio_cli", *argv])
        with tempfile.TemporaryDirectory(prefix="dji-headless-") as scratch:
            out_path, err_path = Path(scratch) / "stdout", Path(scratch) / "stderr"
            with open(out_path, "wb") as out_file, open(err_path, "wb") as err_file:
                import msvcrt
                out_handle = msvcrt.get_osfhandle(out_file.fileno())
                err_handle = msvcrt.get_osfhandle(err_file.fileno())
                os.set_handle_inheritable(out_handle, True)
                os.set_handle_inheritable(err_handle, True)
                startup = _StartupInfo()
                startup.cb = ctypes.sizeof(_StartupInfo)
                startup.lpDesktop = f"WinSta0\\{DESKTOP_NAME}"
                startup.dwFlags = 0x00000100  # STARTF_USESTDHANDLES
                startup.hStdInput = None
                startup.hStdOutput = out_handle
                startup.hStdError = err_handle
                info = _ProcessInfo()
                block = _environment_block(env)
                created = _kernel32.CreateProcessW(
                    None, ctypes.create_unicode_buffer(command), None, None, True,
                    0x08000400,  # CREATE_NO_WINDOW | CREATE_UNICODE_ENVIRONMENT
                    ctypes.cast(block, ctypes.c_void_p), os.getcwd(), ctypes.byref(startup), ctypes.byref(info))
                if not created:
                    return refuse(argv, CliError(EXIT_UNSUPPORTED, "headless_spawn_failed",
                                                 f"Could not start the headless worker (error {ctypes.get_last_error()})"))
            out_pos = err_pos = 0
            out_dec = codecs.getincrementaldecoder("utf-8")(errors="replace")
            err_dec = codecs.getincrementaldecoder("utf-8")(errors="replace")
            try:
                with open(out_path, "rb") as out_read, open(err_path, "rb") as err_read:
                    while _kernel32.WaitForSingleObject(info.hProcess, 200) == 0x102:  # WAIT_TIMEOUT
                        out_pos = _forward(out_read, sys.stdout, out_pos, out_dec)
                        err_pos = _forward(err_read, sys.stderr, err_pos, err_dec)
                    out_pos = _forward(out_read, sys.stdout, out_pos, out_dec, final=True)
                    _forward(err_read, sys.stderr, err_pos, err_dec, final=True)
            except KeyboardInterrupt:
                # Stop the driver only; Studio's queue keeps encoding and the
                # job can be reconciled with --headless --resume.
                _kernel32.TerminateProcess(info.hProcess, 130)
                raise
            code = wintypes.DWORD()
            _kernel32.GetExitCodeProcess(info.hProcess, ctypes.byref(code))
            _kernel32.CloseHandle(info.hThread)
            _kernel32.CloseHandle(info.hProcess)
            return int(code.value)
    finally:
        # The desktop object lives on while Studio (if still running) uses it.
        _user32.CloseDesktop(desktop)


def save_failure_screenshot(command: str) -> str | None:
    """Save the hidden Studio window as a BMP and report its path on stderr."""
    found = find_dji_window()
    if not found:
        return None
    folder = Path(tempfile.gettempdir()) / "dji-studio-cli" / "headless"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{time.strftime('%Y%m%d-%H%M%S')}-{command}.bmp"
    try:
        if save_window_bmp(found[0], path):
            print(f"headless: Studio screenshot saved to {path}", file=sys.stderr, flush=True)
            return str(path)
    except OSError:
        pass
    return None
