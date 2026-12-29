"""What differs between Windows and macOS, chosen once.

``desktop`` is the module that finds, reads and drives Studio's window
(:mod:`windows` or :mod:`macos`; same function names). The rest are the few
file-system rules that the two systems do not share.
"""
from __future__ import annotations

import ctypes
import errno
import os
import sys
import unicodedata
from pathlib import Path

IS_WINDOWS = sys.platform == "win32"
IS_MAC = sys.platform == "darwin"

if IS_WINDOWS:
    from . import windows as desktop
elif IS_MAC:
    from . import macos as desktop
else:
    raise ImportError("dji-studio-cli runs on Windows and macOS only: DJI Studio exists for nothing else")


def rename_new(source: str | os.PathLike, target: str | os.PathLike) -> None:
    """Rename, raising FileExistsError instead of replacing an existing target.

    Finished files must never be overwritten. Windows' rename already refuses;
    POSIX rename replaces silently, so macOS needs its exclusive variant.
    """
    if IS_WINDOWS:
        os.rename(source, target)
        return
    libc = ctypes.CDLL(None, use_errno=True)
    libc.renamex_np.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
    if libc.renamex_np(os.fsencode(source), os.fsencode(target), 0x4) == 0:  # RENAME_EXCL
        return
    code = ctypes.get_errno()
    if code not in (errno.ENOTSUP, errno.EINVAL):
        raise OSError(code, os.strerror(code), os.fspath(source), None, os.fspath(target))
    # exFAT and network volumes cannot do that: claim the name first, which
    # fails if it is taken, then replace nothing but that empty placeholder.
    os.close(os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644))
    try:
        os.rename(source, target)
    except OSError:
        os.unlink(target)
        raise


def same_name_key(path: str | os.PathLike) -> str:
    """A path in the form in which two spellings of one file name are equal.

    Windows: as ``os.path.normcase``, which existing job ids and state files
    were hashed with. macOS volumes ignore case and Unicode composition by
    default, and Finder, Studio and a shell do not agree on either.
    """
    text = os.fspath(path)
    if IS_WINDOWS:
        return os.path.normcase(text)
    return unicodedata.normalize("NFC", text).casefold()


def is_system_file(relative: Path) -> bool:
    """Whether macOS made this file on a card or share: it has a video's name but is none.

    On exFAT and network volumes every ``DJI_0001.OSV`` that a Mac touched has a
    small ``._DJI_0001.OSV`` beside it, and deleted recordings stay in ``.Trashes``.
    Windows shows both, as ordinary files, on a card that was used with a Mac.
    """
    return relative.name.startswith("._") or not {".Trashes", ".Trash", ".Spotlight-V100", ".fseventsd",
                                                  ".TemporaryItems", ".DocumentRevisions-V100"}.isdisjoint(relative.parts)


def tool_directories() -> list[Path]:
    """Where to look for ffmpeg after PATH.

    A program started from the Dock or by an MCP client does not get the
    shell's PATH, and Homebrew does not link ffmpeg-full into its bin.
    """
    if not IS_MAC:
        return []
    return [*(Path(root) / part for root in ("/opt/homebrew", "/usr/local")
              for part in ("opt/ffmpeg-full/bin", "bin")), Path("/opt/local/bin")]  # the last is MacPorts


def vulkan_environment() -> dict[str, str] | None:
    """The environment in which ffmpeg finds the Vulkan loader; None for the usual one.

    ffmpeg opens ``libvulkan.dylib`` by name only, and macOS does not look for
    that where Homebrew on Apple silicon and MacPorts put it. The variable cannot
    come from a shell: macOS removes it whenever /bin/sh or /usr/bin/env runs.
    """
    if not IS_MAC:
        return None
    name = "DYLD_FALLBACK_LIBRARY_PATH"
    usual = os.environ.get(name) or f"{Path.home()}/lib:/usr/local/lib:/usr/lib"  # setting it replaces the default
    return {**os.environ, name: f"{usual}:/opt/homebrew/lib:/opt/local/lib"}
