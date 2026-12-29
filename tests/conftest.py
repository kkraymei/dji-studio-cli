"""Isolate tests from the caller's environment.

A shell or an MCP client often runs with DJI_CLI_FORBID_GUI=1 (or the headless
child marker) set; tests that need those set them themselves.
"""
import os
from pathlib import Path

import pytest

from dji_studio_cli import cli, ffstage, headless, media, mcp_server, updater
from dji_studio_cli.host import IS_MAC, IS_WINDOWS, desktop

windows_only = pytest.mark.skipif(not IS_WINDOWS, reason="drives Windows' own window functions")

# Tests call ffmpeg by name; the program itself also finds Homebrew's unlinked ffmpeg-full.
if (_ffmpeg := media.find_tool("ffmpeg")):
    os.environ["PATH"] = os.pathsep.join([str(Path(_ffmpeg).parent), os.environ.get("PATH", "")])


@pytest.fixture(params=["gpu", "cpu"])
def engine(request, monkeypatch):
    """Render the reframe view on the GPU and on the CPU."""
    if request.param == "cpu":
        monkeypatch.setattr(ffstage, "vulkan_device", lambda: None)
    elif ffstage.vulkan_device() is None:
        pytest.skip("needs a GPU with Vulkan")
    return request.param


@pytest.fixture(autouse=True)
def _clean_cli_environment(monkeypatch, tmp_path_factory):
    for name in (cli.FORBID_GUI_ENV, mcp_server.ALLOW_GUI_ENV, headless.CHILD_ENV, cli.STUDIO_HELD_ENV, updater.AUTO_CHECK_ENV):
        monkeypatch.delenv(name, raising=False)
    # Not the real locks: a render or another test run may be holding those.
    monkeypatch.setattr(desktop, "LOCK_PREFIX", f"{desktop.LOCK_PREFIX}test-{os.getpid()}-")
    if IS_MAC:  # there they are files, which do not belong in the user's Library
        locks = tmp_path_factory.getbasetemp() / "state" / "locks"
        monkeypatch.setattr(desktop, "_lock_directory", lambda: locks)
    # Plans ask whether Studio can be driven here: not a matter of this machine's screen and permissions.
    monkeypatch.setattr(desktop, "desktop_report", lambda: {"verified": True, "interactive": True})
