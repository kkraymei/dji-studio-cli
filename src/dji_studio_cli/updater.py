"""Bridge the CLI to the shared updater at the installation root.

The updater and its release notes are distributed separately as
creative_update.py and UPDATE.md. This module only resolves, invokes,
and relays that script. It does not implement installation or rollback.
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path

PROJECT_ID = "dji"
AUTO_CHECK_ENV = f"CREATIVE_UPDATE_{PROJECT_ID.upper()}"
UPDATE_SCRIPT_NAME = "creative_update.py"
UPDATE_GUIDE_NAME = "UPDATE.md"
UPDATE_MODES = frozenset({"check", "rollback", "auto"})
AUTO_CHECK_TIMEOUT_S = 30.0

_FALSEY_ENV = frozenset({"", "0", "false", "no", "off"})


class UpdateUnavailable(RuntimeError):
    """The separately distributed updater is absent from the install root."""


def _absolute(path: str | os.PathLike[str]) -> Path:
    try:
        return Path(path).expanduser().resolve()
    except OSError:
        return Path(os.path.abspath(os.fspath(path)))


def installation_roots() -> tuple[Path, ...]:
    """Return the plausible installation roots in priority order.

    A source checkout keeps the package below src while a wheel installs it
    below site-packages. Frozen builds keep the helper beside the exe.
    """

    candidates: list[Path] = []
    if getattr(sys, "frozen", False):
        executable = _absolute(sys.executable)
        candidates.append(executable if executable.is_dir() else executable.parent)
        if sys.argv and sys.argv[0]:
            entry = _absolute(sys.argv[0])
            candidates.append(entry if entry.is_dir() else entry.parent)
    else:
        if sys.argv and sys.argv[0] not in {"-c", "-m"}:
            candidates.append(_absolute(sys.argv[0]).parent)

        package_file = _absolute(__file__)
        parents = package_file.parents
        if len(parents) > 2 and parents[1].name == "src":
            candidates.append(parents[2])
        elif len(parents) > 1:
            # Also supports a wheel unpacked into a target directory.
            candidates.append(parents[1])

    candidates.extend((_absolute(sys.prefix), _absolute(sys.exec_prefix)))

    unique: list[Path] = []
    seen: set[str] = set()
    for candidate in candidates:
        key = os.path.normcase(str(candidate))
        if key not in seen:
            seen.add(key)
            unique.append(candidate)
    return tuple(unique)


def find_update_script(root: str | os.PathLike[str] | None = None) -> Path | None:
    """Find creative_update.py at an explicit root or the install root."""

    roots = (Path(root),) if root is not None else installation_roots()
    for candidate_root in roots:
        script = candidate_root / UPDATE_SCRIPT_NAME
        try:
            if script.is_file():
                return script
        except OSError:
            continue
    return None


def is_interactive() -> bool:
    """Whether the user terminal has interactive input and a stderr reminder stream."""

    def attached(stream: object) -> bool:
        probe = getattr(stream, "isatty", None)
        if not callable(probe):
            return False
        try:
            return bool(probe())
        except (OSError, ValueError):
            return False

    return attached(sys.stdin) and attached(sys.stderr)


def auto_check_enabled(environ: Mapping[str, str] | None = None) -> bool:
    """Whether the project's environment switch enables automatic checks."""

    value = (os.environ if environ is None else environ).get(AUTO_CHECK_ENV)
    return value is not None and value.strip().lower() not in _FALSEY_ENV


def python_command() -> str:
    """Return the interpreter used to run the shared Python updater."""

    override = os.environ.get("DJI_STUDIO_PYTHON")
    if override:
        return override
    if not getattr(sys, "frozen", False):
        return sys.executable or "python"
    # A frozen CLI is not a Python interpreter. Distributors can provide a
    # real interpreter through the same variable honored by the launchers.
    return "python"


def update_invocation(
    version: str,
    *,
    mode: str | None = None,
    json_output: bool = False,
    yes: bool = False,
    script: Path | None = None,
) -> tuple[list[str], Path]:
    """Build the updater command and its working directory."""

    if mode is not None and mode not in UPDATE_MODES:
        raise ValueError(f"Unknown update mode: {mode!r}")
    resolved = script if script is not None else find_update_script()
    if resolved is None:
        roots = ", ".join(str(root) for root in installation_roots())
        raise UpdateUnavailable(
            f"{UPDATE_SCRIPT_NAME} was not found in the installation root ({roots}); "
            f"install the shared updater and {UPDATE_GUIDE_NAME} there"
        )
    resolved = Path(resolved).resolve()
    command = [python_command(), str(resolved), PROJECT_ID, version]
    if mode is not None:
        command.append(f"--{mode}")
    if json_output:
        command.append("--json")
    if yes:
        command.append("--yes")
    return command, resolved.parent


def run_update(
    version: str,
    *,
    mode: str | None = None,
    json_output: bool = False,
    yes: bool = False,
    script: Path | None = None,
    timeout: float | None = None,
) -> int:
    """Run the shared updater and return its exit code.

    Explicit access checks, upgrades, and rollbacks inherit the user's streams.
    --auto never writes to stdout and never waits for interactive input;
    only stderr is passed through for reminders.
    """

    command, cwd = update_invocation(
        version, mode=mode, json_output=json_output, yes=yes, script=script
    )
    options: dict[str, object] = {}
    if timeout is not None:
        options["timeout"] = timeout
    if mode == "auto":
        options["stdin"] = subprocess.DEVNULL
        options["stdout"] = subprocess.DEVNULL
    result = subprocess.run(command, cwd=str(cwd), check=False, **options)
    return int(result.returncode)


def maybe_auto_check(
    command_name: str | None,
    version: str,
    environ: Mapping[str, str] | None = None,
) -> None:
    """Run a quiet, non-fatal automatic check when the user opted in.

    It triggers only for ordinary interactive commands, only when
    CREATIVE_UPDATE_DJI is enabled, and never changes the command's output
    or exit status. Missing or failing helpers are intentionally ignored here;
    explicit update reports them.
    """

    if command_name == "update":
        return
    if not auto_check_enabled(environ) or not is_interactive():
        return
    try:
        run_update(version, mode="auto", timeout=AUTO_CHECK_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError, UpdateUnavailable):
        return
