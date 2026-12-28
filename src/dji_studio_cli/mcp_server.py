"""Dependency-free MCP stdio server for the verified DJI Studio CLI.

The server implements the MCP JSON-RPC surface over UTF-8 newline-delimited
stdio and delegates every operation to ``python -m dji_studio_cli ... --json``.
It never constructs a command through a shell and exposes only the fixed tool
schemas declared in this module.
"""

from __future__ import annotations

import copy
import io
import json
import math
import os
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO

from . import DEFAULT_PRESET, PRESETS, __version__


JSONRPC_VERSION = "2.0"
SERVER_NAME = "dji-studio-cli"
SUPPORTED_PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
DEFAULT_PROTOCOL_VERSION = SUPPORTED_PROTOCOL_VERSIONS[0]

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603

LONG_RUNNING_TOOLS = frozenset({"create-draft", "export", "batch", "apply", "preview"})
# The server forbids the CLI's GUI mode (real mouse/keyboard/clipboard) for
# every call unless it was started with this variable set to 1.
ALLOW_GUI_ENV = "DJI_MCP_ALLOW_GUI"
FORBID_GUI_ENV = "DJI_CLI_FORBID_GUI"

_NONEMPTY_STRING = {
    "type": "string",
    "minLength": 1,
}

_MATERIALS = {
    "type": "array",
    "items": _NONEMPTY_STRING,
    "minItems": 1,
    "description": "Original video paths, appended or verified in the given order.",
}

_PRESET = {
    "type": "string",
    "enum": list(PRESETS),
    "default": DEFAULT_PRESET,
    "description": "Verified Studio export preset.",
}


_HEADLESS = {
    "type": "boolean",
    "default": True,
    "description": (
        "Run DJI Studio on a private hidden desktop driven by window messages, without using the user's mouse, keyboard, foreground or clipboard (default). Studio must not be open on the user's desktop. false is refused unless the server runs with DJI_MCP_ALLOW_GUI=1."
        if sys.platform != "darwin" else
        "Run DJI Studio on a private virtual display, without using the user's keyboard, foreground or clipboard; the pointer is borrowed for about a tenth of a second per click in Studio's dialogs, only while the mouse rests (default). The screen must be unlocked and Studio must not be open. false is refused unless the server runs with DJI_MCP_ALLOW_GUI=1."),
}

_SPEC = {
    "type": "string",
    "minLength": 1,
    "description": "Absolute path of the workflow spec (UTF-8 JSON).",
}


def _timeout_schema(default: float) -> dict[str, Any]:
    return {
        "type": "number",
        "exclusiveMinimum": 0,
        "default": default,
        "description": "Timeout in seconds. Must be a finite positive number.",
    }


@dataclass(frozen=True)
class ToolDefinition:
    name: str
    description: str
    input_schema: dict[str, Any]
    annotations: dict[str, Any]


TOOLS: tuple[ToolDefinition, ...] = (
    ToolDefinition(
        name="doctor",
        description="Inspect DJI Studio installation, backend, media tools, and registered drafts.",
        input_schema={
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
        annotations={
            "title": "DJI Studio doctor",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    ),
    ToolDefinition(
        name="verify-draft",
        description="Verify a saved .proj against ordered source files without opening Studio.",
        input_schema={
            "type": "object",
            "properties": {
                "project": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Path to the saved .proj file.",
                },
                "materials": {
                    **_MATERIALS,
                    "description": "Original source paths in expected timeline order.",
                },
            },
            "required": ["project", "materials"],
            "additionalProperties": False,
        },
        annotations={
            "title": "Verify draft",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    ),
    ToolDefinition(
        name="create-draft",
        description="Create a DJI Studio draft from original video files and append them in order.",
        input_schema={
            "type": "object",
            "properties": {
                "materials": {
                    **_MATERIALS,
                    "description": "Original video paths to append in this exact order.",
                },
                "timeout": _timeout_schema(240.0),
                "headless": _HEADLESS,
            },
            "required": ["materials"],
            "additionalProperties": False,
        },
        annotations={
            "title": "Create draft",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": False,
        },
    ),
    ToolDefinition(
        name="export",
        description="Export a registered draft, project, or original video through DJI Studio to a new MP4.",
        input_schema={
            "type": "object",
            "properties": {
                "input": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Registered draft name/id, project directory, .proj path, or original video path.",
                },
                "output": {
                    "type": "string",
                    "minLength": 1,
                    "description": "New .mp4 output path. Existing files are never overwritten.",
                },
                "preset": _PRESET,
                "range": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Optional START:END range in project seconds on the 30 fps frame grid, for example 0:3.",
                },
                "timeout": _timeout_schema(900.0),
                "resume": {
                    "type": "boolean",
                    "default": False,
                    "description": "Reconcile or verify an existing job for this exact target.",
                },
                "headless": _HEADLESS,
            },
            "required": ["input", "output"],
            "additionalProperties": False,
        },
        annotations={
            "title": "Export video",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": False,
        },
    ),
    ToolDefinition(
        name="batch",
        description="Serially export a prepared-draft JSON manifest or a directory of raw material files.",
        input_schema={
            "type": "object",
            "properties": {
                "source": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Prepared-draft JSON manifest or raw material directory.",
                },
                "output_dir": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Directory for exported MP4 files and job ledgers.",
                },
                "preset": _PRESET,
                "range": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Optional START:END override for manifest jobs.",
                },
                "timeout": _timeout_schema(900.0),
                "resume": {
                    "type": "boolean",
                    "default": False,
                    "description": "Verify completed jobs and reconcile interrupted jobs before continuing.",
                },
                "headless": _HEADLESS,
            },
            "required": ["source", "output_dir"],
            "additionalProperties": False,
        },
        annotations={
            "title": "Batch export",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": False,
        },
    ),
)

TOOLS = TOOLS + (
    ToolDefinition(
        name="plan",
        description=(
            "Read-only. Resolve a workflow spec and report what apply would render: per-clip action "
            "(create, rerender, skip, blocked), its stages (dji: Studio export; audio: ffmpeg filters, "
            "loudness), the rough-cut timeline with its cut list, every parameter change and the plan_hash. Show the plan to the "
            "user and get their explicit approval of that plan_hash before calling apply. Change parameters by "
            "editing the spec, then plan again. Set spec backend to ffmpeg to prohibit all native stages; "
            "native requires the DJI stage and auto never substitutes an engine."
        ),
        input_schema={
            "type": "object",
            "properties": {"spec": _SPEC},
            "required": ["spec"],
            "additionalProperties": False,
        },
        annotations={
            "title": "Plan workflow",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    ),
    ToolDefinition(
        name="analyze",
        description=(
            "Read-only. Analyse one video file for a rough cut: duration, frame rate, silent intervals and the "
            "non-silent intervals left after removing them (not speech recognition), optionally scene cuts and how far a handheld 360 panorama is "
            "tilted and turned. Use the result to write timeline "
            "items (clip, in, out) or a remove_silence rule into the spec, then call plan."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "input": {"type": "string", "minLength": 1, "description": "Absolute path of the video file."},
                "noise_db": {"type": "number", "minimum": -90, "maximum": -10, "default": -35,
                             "description": "Silence threshold in dBFS."},
                "min_silence": {"type": "number", "minimum": 0.1, "maximum": 30, "default": 0.5,
                                "description": "Shortest silence in seconds."},
                "pad": {"type": "number", "minimum": 0, "maximum": 2, "default": 0.15,
                        "description": "Seconds kept around non-silent intervals."},
                "min_keep": {"type": "number", "minimum": 0, "maximum": 10, "default": 0.3,
                             "description": "Drop non-silent intervals shorter than this (the timeline's min_keep_s)."},
                "scenes": {"type": "boolean", "default": False,
                           "description": "Also detect scene cuts (decodes the whole video; slower)."},
                "scene_threshold": {"type": "number", "minimum": 0, "maximum": 100, "default": 10,
                                    "description": "Scene-cut sensitivity (scdet threshold); only with scenes."},
                "level": {"type": "boolean", "default": False,
                          "description": "For a 2:1 panorama: measure tilt and heading over time (takes up to twice the "
                                         "clip's length). If it is tilted or turns, set effects.reframe.level in the spec."},
            },
            "required": ["input"],
            "additionalProperties": False,
        },
        annotations={
            "title": "Analyse media for a rough cut",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    ),
    ToolDefinition(
        name="apply",
        description=(
            "Render a workflow spec. Only call it with a plan_hash the user explicitly approved in this "
            "conversation; it refuses if the plan changed since. Outputs are never overwritten (changed clips go "
            "to name.vN.mp4); a Studio export whose parameters did not change is reused. After a timeout, call "
            "it again with the same approval to resume."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "spec": _SPEC,
                "approve": {
                    "type": "string",
                    "minLength": 12,
                    "description": "The plan_hash the user approved (full, or at least its first 12 characters).",
                },
                "headless": _HEADLESS,
            },
            "required": ["spec", "approve"],
            "additionalProperties": False,
        },
        annotations={
            "title": "Apply approved workflow plan",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": False,
        },
    ),
    ToolDefinition(
        name="outputs",
        description=(
            "Read-only. List the files a workflow spec currently describes, as rendered by apply with the current "
            "parameters: outputs[] (clip videos and the rough-cut video), xml[] (the rough-cut FCP XML), per-clip "
            "paths and anything still missing. Hand outputs[] to another tool, e.g. Adobe CLI 'pr import --files -'."
        ),
        input_schema={
            "type": "object",
            "properties": {"spec": _SPEC},
            "required": ["spec"],
            "additionalProperties": False,
        },
        annotations={
            "title": "List workflow outputs",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    ),
)

TOOLS += (
    ToolDefinition(
        name="describe", description="Read-only backend contract, without Studio or draft access.",
        input_schema={"type": "object", "properties": {}, "additionalProperties": False},
        annotations={"title": "Describe backends", "readOnlyHint": True, "destructiveHint": False,
                     "idempotentHint": True, "openWorldHint": False},
    ),
    ToolDefinition(
        name="preview", description=("Read-only FFmpeg-only rough cut. Pending inputs are provisional. "
            "Optional loudness measurements distinguish full clips from selected intervals and current rendered cut."),
        input_schema={"type": "object", "properties": {"spec": _SPEC,
                      "loudness": {"type": "boolean", "default": False}},
                      "required": ["spec"], "additionalProperties": False},
        annotations={"title": "Preview rough cut", "readOnlyHint": True, "destructiveHint": False,
                     "idempotentHint": True, "openWorldHint": False},
    ),
)
TOOL_BY_NAME: dict[str, ToolDefinition] = {tool.name: tool for tool in TOOLS}


class RpcError(Exception):
    """A JSON-RPC protocol error."""

    def __init__(self, code: int, message: str, data: Any = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


@dataclass(frozen=True)
class ProcessResult:
    """The subset of subprocess.CompletedProcess used by the server."""

    returncode: int
    stdout: str
    stderr: str = ""


class CliRunner:
    """Invoke the existing CLI module as a shell-free subprocess."""

    def __init__(self, python: str | None = None, src_root: Path | None = None):
        self.python = python or sys.executable
        self.src_root = src_root or Path(__file__).resolve().parents[1]

    def build_command(self, cli_args: list[str]) -> list[str]:
        if not isinstance(cli_args, list) or not all(isinstance(item, str) for item in cli_args):
            raise TypeError("CLI arguments must be a list of strings")
        return [self.python, "-m", "dji_studio_cli", *cli_args]

    def run(self, cli_args: list[str]) -> subprocess.CompletedProcess[str]:
        command = self.build_command(cli_args)
        environment = os.environ.copy()
        existing_pythonpath = environment.get("PYTHONPATH")
        environment["PYTHONPATH"] = (
            f"{self.src_root}{os.pathsep}{existing_pythonpath}"
            if existing_pythonpath
            else str(self.src_root)
        )
        environment.setdefault("PYTHONUTF8", "1")
        environment.setdefault("PYTHONIOENCODING", "utf-8")
        if environment.get(ALLOW_GUI_ENV) != "1":
            environment[FORBID_GUI_ENV] = "1"
        return subprocess.run(
            command,
            shell=False,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=environment,
            check=False,
        )


def _validate_string(value: str, path: str) -> list[str]:
    issues: list[str] = []
    if "\x00" in value:
        issues.append(f"{path}: NUL characters are not allowed")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        issues.append(f"{path}: string must be valid Unicode")
    return issues


def validate_schema(value: Any, schema: dict[str, Any], path: str = "arguments") -> list[str]:
    """Validate the JSON Schema subset used by the tool definitions.

    Keeping validation in this module preserves the zero-dependency constraint
    and guarantees that tools/list and tools/call enforce the same schema.
    """

    issues: list[str] = []
    expected_type = schema.get("type")

    if expected_type == "object":
        if not isinstance(value, dict):
            return [f"{path}: expected object"]
        properties = schema.get("properties", {})
        for required in schema.get("required", []):
            if required not in value:
                issues.append(f"{path}.{required}: required property is missing")
        for key, item in value.items():
            if not isinstance(key, str):
                issues.append(f"{path}: object keys must be strings")
                continue
            if key not in properties:
                if schema.get("additionalProperties") is False:
                    issues.append(f"{path}.{key}: unknown property")
                continue
            issues.extend(validate_schema(item, properties[key], f"{path}.{key}"))
        return issues

    if expected_type == "array":
        if not isinstance(value, list):
            return [f"{path}: expected array"]
        minimum_items = schema.get("minItems")
        if minimum_items is not None and len(value) < minimum_items:
            issues.append(f"{path}: expected at least {minimum_items} item(s)")
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            for index, item in enumerate(value):
                issues.extend(validate_schema(item, item_schema, f"{path}[{index}]"))
        return issues

    if expected_type == "string":
        if not isinstance(value, str):
            return [f"{path}: expected string"]
        minimum_length = schema.get("minLength")
        if minimum_length is not None and len(value) < minimum_length:
            issues.append(f"{path}: expected at least {minimum_length} character(s)")
        issues.extend(_validate_string(value, path))
    elif expected_type == "boolean":
        if not isinstance(value, bool):
            return [f"{path}: expected boolean"]
    elif expected_type == "integer":
        if isinstance(value, bool) or not isinstance(value, int):
            return [f"{path}: expected integer"]
    elif expected_type == "number":
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            return [f"{path}: expected finite number"]
    elif expected_type == "null":
        if value is not None:
            return [f"{path}: expected null"]

    enum = schema.get("enum")
    if enum is not None and value not in enum:
        issues.append(f"{path}: must be one of {', '.join(repr(item) for item in enum)}")

    if expected_type in {"integer", "number"}:
        exclusive_minimum = schema.get("exclusiveMinimum")
        if exclusive_minimum is not None and value <= exclusive_minimum:
            issues.append(f"{path}: must be greater than {exclusive_minimum}")
        minimum = schema.get("minimum")
        if minimum is not None and value < minimum:
            issues.append(f"{path}: must be at least {minimum}")
        exclusive_maximum = schema.get("exclusiveMaximum")
        if exclusive_maximum is not None and value >= exclusive_maximum:
            issues.append(f"{path}: must be less than {exclusive_maximum}")
        maximum = schema.get("maximum")
        if maximum is not None and value > maximum:
            issues.append(f"{path}: must be at most {maximum}")
    return issues


def _format_number(value: int | float) -> str:
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    return repr(float(value))


def build_cli_args(tool_name: str, arguments: dict[str, Any]) -> list[str]:
    """Map one validated tool call to a fixed CLI argv.

    User strings only occupy known option values (``--name=value``) or appear
    after ``--`` as positionals. They cannot become additional CLI options.
    """

    if tool_name not in TOOL_BY_NAME:
        raise RpcError(INVALID_PARAMS, f"Unknown tool: {tool_name}")
    if not isinstance(arguments, dict):
        raise RpcError(INVALID_PARAMS, "Tool arguments must be an object")

    if tool_name in {"doctor", "describe"}:
        return [tool_name, "--json"]

    if tool_name == "preview":
        return ["preview", "--json", *(["--loudness"] if arguments.get("loudness") else []), "--", arguments["spec"]]

    if tool_name == "verify-draft":
        return [
            "verify-draft",
            "--json",
            "--",
            arguments["project"],
            *arguments["materials"],
        ]

    if tool_name == "create-draft":
        timeout = arguments.get("timeout", 240.0)
        return [
            "create-draft",
            f"--timeout={_format_number(timeout)}",
            "--json",
            *(["--headless"] if arguments.get("headless", True) else []),
            "--",
            *arguments["materials"],
        ]

    if tool_name == "export":
        preset = arguments.get("preset", DEFAULT_PRESET)
        timeout = arguments.get("timeout", 900.0)
        result = [
            "export",
            f"--output={arguments['output']}",
            f"--preset={preset}",
            f"--timeout={_format_number(timeout)}",
            "--json",
        ]
        if "range" in arguments:
            result.append(f"--range={arguments['range']}")
        if arguments.get("resume", False):
            result.append("--resume")
        if arguments.get("headless", True):
            result.append("--headless")
        result.extend(["--", arguments["input"]])
        return result

    if tool_name == "batch":
        preset = arguments.get("preset", DEFAULT_PRESET)
        timeout = arguments.get("timeout", 900.0)
        result = [
            "batch",
            f"--output-dir={arguments['output_dir']}",
            f"--preset={preset}",
            f"--timeout={_format_number(timeout)}",
            "--json",
        ]
        if "range" in arguments:
            result.append(f"--range={arguments['range']}")
        if arguments.get("resume", False):
            result.append("--resume")
        if arguments.get("headless", True):
            result.append("--headless")
        result.extend(["--", arguments["source"]])
        return result

    if tool_name == "plan":
        return ["plan", "--json", "--", arguments["spec"]]

    if tool_name == "outputs":
        return ["outputs", "--json", "--", arguments["spec"]]

    if tool_name == "analyze":
        result = ["analyze", "--json"]
        for key, flag in (("noise_db", "--noise-db"), ("min_silence", "--min-silence"), ("pad", "--pad"),
                          ("min_keep", "--min-keep"), ("scene_threshold", "--scene-threshold")):
            if key in arguments:
                result.append(f"{flag}={_format_number(arguments[key])}")
        if arguments.get("scenes", False):
            result.append("--scenes")
        if arguments.get("level", False):
            result.append("--level")
        result.extend(["--", arguments["input"]])
        return result

    if tool_name == "apply":
        result = ["apply", f"--approve={arguments['approve']}", "--json"]
        if arguments.get("headless", True):
            result.append("--headless")
        result.extend(["--", arguments["spec"]])
        return result

    raise RpcError(INVALID_PARAMS, f"Unknown tool: {tool_name}")


def list_tools() -> list[dict[str, Any]]:
    """Return fresh MCP tool descriptors for tools/list."""

    return [
        {
            "name": tool.name,
            "description": tool.description,
            "inputSchema": copy.deepcopy(tool.input_schema),
            "annotations": copy.deepcopy(tool.annotations),
        }
        for tool in TOOLS
    ]


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"Non-standard JSON constant is not allowed: {value}")


def _loads_strict(text: str) -> Any:
    return json.loads(text, parse_constant=_reject_json_constant)


def _dump_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _clip_diagnostic(text: str, limit: int = 4000) -> str:
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return text[-limit:]


class CliOutputError(ValueError):
    """The CLI process did not emit the documented JSON contract."""


def _parse_cli_output(tool_name: str, stdout: str) -> dict[str, Any]:
    events: list[dict[str, Any]] = []
    for line in (stdout or "").splitlines():
        if not line.strip():
            continue
        try:
            item = _loads_strict(line)
        except (ValueError, json.JSONDecodeError) as exc:
            raise CliOutputError(f"CLI emitted invalid JSON: {exc}") from exc
        if not isinstance(item, dict):
            raise CliOutputError("CLI JSON output must consist of objects")
        events.append(item)

    if tool_name in {"batch", "apply"}:
        if not events:
            raise CliOutputError(f"CLI {tool_name} returned no JSON events")
        if events[-1].get("type") != "summary":
            raise CliOutputError(f"CLI {tool_name} output did not end with a type=summary event")
        return {
            "type": f"{tool_name}_result",
            "results": events[:-1],
            "summary": events[-1],
        }

    if len(events) != 1:
        raise CliOutputError(f"CLI {tool_name} must emit exactly one JSON object; received {len(events)}")
    return events[0]


def _tool_result(payload: dict[str, Any], *, is_error: bool) -> dict[str, Any]:
    return {
        "content": [{"type": "text", "text": _dump_json(payload)}],
        "structuredContent": payload,
        "isError": bool(is_error),
    }


def execute_tool(
    tool_name: str,
    arguments: dict[str, Any],
    runner: CliRunner | Any,
) -> tuple[dict[str, Any], bool]:
    """Run one already validated tool through the CLI JSON interface."""

    cli_args = build_cli_args(tool_name, arguments)
    try:
        completed = runner.run(cli_args)
    except OSError as exc:
        payload = {
            "type": "mcp_cli_error",
            "status": "failed",
            "error": {
                "code": "cli_spawn_failed",
                "message": f"Cannot start the DJI Studio CLI: {exc}",
            },
        }
        return payload, True

    returncode = int(getattr(completed, "returncode", 1))
    stdout = getattr(completed, "stdout", "") or ""
    stderr = getattr(completed, "stderr", "") or ""
    try:
        payload = _parse_cli_output(tool_name, stdout)
    except CliOutputError as exc:
        message = str(exc)
        diagnostic = _clip_diagnostic(stderr)
        if diagnostic:
            message = f"{message}. stderr: {diagnostic}"
        payload = {
            "type": "mcp_cli_error",
            "status": "failed",
            "error": {"code": "cli_output_invalid", "message": message},
            "exit_code": returncode,
        }
        return payload, True

    return payload, returncode != 0


def _rpc_result(request_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": JSONRPC_VERSION, "id": request_id, "result": result}


def _rpc_error(request_id: Any, code: int, message: str, data: Any = None) -> dict[str, Any]:
    error: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return {"jsonrpc": JSONRPC_VERSION, "id": request_id, "error": error}


def _valid_request_id(value: Any) -> bool:
    if value is None or isinstance(value, str):
        return True
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


class MCPServer:
    """Protocol state and request dispatcher with serialized long tools."""

    def __init__(
        self,
        runner: CliRunner | Any | None = None,
        output: BinaryIO | io.TextIOBase | None = None,
    ):
        self.runner = runner or CliRunner()
        self.output = output
        self._write_lock = threading.Lock()
        self._fast_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="mcp-fast")
        self._long_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="mcp-long")

    def write(self, message: Any) -> None:
        if self.output is None:
            return
        text = _dump_json(message) + "\n"
        with self._write_lock:
            try:
                if isinstance(self.output, io.TextIOBase):
                    self.output.write(text)
                else:
                    self.output.write(text.encode("utf-8"))
                self.output.flush()
            except (OSError, ValueError):
                return

    def receive(self, raw_line: bytes | str) -> None:
        if isinstance(raw_line, str):
            raw = raw_line.encode("utf-8")
        else:
            raw = raw_line
        if not raw.strip():
            return
        try:
            payload = _loads_strict(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, json.JSONDecodeError) as exc:
            self.write(_rpc_error(None, PARSE_ERROR, f"Parse error: {exc}"))
            return

        if isinstance(payload, list):
            if not payload:
                self.write(_rpc_error(None, INVALID_REQUEST, "Invalid Request: empty batch"))
                return
            responses: list[dict[str, Any]] = []
            for item in payload:
                response = self._handle_message(item, asynchronous=False)
                if response is not None:
                    responses.append(response)
            if responses:
                self.write(responses)
            return

        if not isinstance(payload, dict):
            self.write(_rpc_error(None, INVALID_REQUEST, "Invalid Request: message must be an object"))
            return
        response = self._handle_message(payload, asynchronous=True)
        if response is not None:
            self.write(response)

    def _handle_message(self, message: Any, *, asynchronous: bool) -> dict[str, Any] | None:
        if not isinstance(message, dict):
            return _rpc_error(None, INVALID_REQUEST, "Invalid Request: message must be an object")

        request_id = message.get("id")
        id_present = "id" in message
        has_valid_id = not id_present or _valid_request_id(request_id)
        response_id = request_id if id_present and has_valid_id else None

        if message.get("jsonrpc") != JSONRPC_VERSION or not isinstance(message.get("method"), str):
            return _rpc_error(response_id, INVALID_REQUEST, "Invalid Request")
        if not has_valid_id:
            return _rpc_error(None, INVALID_REQUEST, "Invalid Request: id must be a string, number, or null")

        # Valid JSON-RPC notifications never receive a response.
        if not id_present:
            return None

        params = message.get("params", {})
        if params is None:
            params = {}
        if not isinstance(params, dict):
            return _rpc_error(response_id, INVALID_PARAMS, "Invalid params: expected an object")

        method = message["method"]
        try:
            if method == "initialize":
                return _rpc_result(response_id, self._initialize(params))
            if method == "ping":
                return _rpc_result(response_id, {})
            if method == "tools/list":
                return _rpc_result(response_id, {"tools": list_tools()})
            if method == "tools/call":
                tool_name, arguments = self._validate_call(params)
                if asynchronous:
                    self._submit_tool_call(response_id, tool_name, arguments)
                    return None
                return self._tool_call_response(response_id, tool_name, arguments)
            raise RpcError(METHOD_NOT_FOUND, f"Method not found: {method}")
        except RpcError as exc:
            return _rpc_error(response_id, exc.code, exc.message, exc.data)
        except Exception as exc:  # Keep one bad request from terminating the stdio loop.
            return _rpc_error(response_id, INTERNAL_ERROR, f"Internal error: {type(exc).__name__}: {exc}")

    def _initialize(self, params: dict[str, Any]) -> dict[str, Any]:
        for field in ("capabilities", "clientInfo"):
            if field in params and not isinstance(params[field], dict):
                raise RpcError(INVALID_PARAMS, f"Invalid params: {field} must be an object")
        requested = params.get("protocolVersion")
        if requested is not None and not isinstance(requested, str):
            raise RpcError(INVALID_PARAMS, "Invalid params: protocolVersion must be a string")
        negotiated = requested if requested in SUPPORTED_PROTOCOL_VERSIONS else DEFAULT_PROTOCOL_VERSION
        return {
            "protocolVersion": negotiated,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": SERVER_NAME, "version": __version__},
            "instructions": (
                "Use the DJI Studio tools for local, GUI-backed draft verification, draft creation, "
                "single export, and serial batches. Returned JSON mirrors the dji-studio CLI contract."
            ),
        }

    def _validate_call(self, params: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        allowed_params = {"name", "arguments", "_meta"}
        unknown_params = sorted(set(params) - allowed_params)
        if unknown_params:
            raise RpcError(INVALID_PARAMS, f"Invalid params: unknown field(s): {', '.join(unknown_params)}")
        if "_meta" in params and not isinstance(params["_meta"], dict):
            raise RpcError(INVALID_PARAMS, "Invalid params: _meta must be an object")
        name = params.get("name")
        if not isinstance(name, str) or not name:
            raise RpcError(INVALID_PARAMS, "Invalid params: name must be a non-empty string")
        if name not in TOOL_BY_NAME:
            raise RpcError(INVALID_PARAMS, f"Unknown tool: {name}")
        arguments = params.get("arguments", {})
        if not isinstance(arguments, dict):
            raise RpcError(INVALID_PARAMS, "Invalid params: arguments must be an object")
        issues = validate_schema(arguments, TOOL_BY_NAME[name].input_schema)
        if issues:
            raise RpcError(INVALID_PARAMS, f"Invalid params: {issues[0]}", {"issues": issues})
        return name, arguments

    def _submit_tool_call(self, request_id: Any, tool_name: str, arguments: dict[str, Any]) -> None:
        pool = self._long_pool if tool_name in LONG_RUNNING_TOOLS else self._fast_pool

        def work() -> None:
            try:
                response = self._tool_call_response(request_id, tool_name, arguments)
            except Exception as exc:  # Preserve the stdio protocol if a worker fails.
                response = _rpc_error(
                    request_id,
                    INTERNAL_ERROR,
                    f"Internal error: {type(exc).__name__}: {exc}",
                )
            self.write(response)

        pool.submit(work)

    def _tool_call_response(self, request_id: Any, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        payload, is_error = execute_tool(tool_name, arguments, self.runner)
        return _rpc_result(request_id, _tool_result(payload, is_error=is_error))

    def close(self) -> None:
        self._fast_pool.shutdown(wait=True)
        self._long_pool.shutdown(wait=True)


def serve(
    stdin: BinaryIO | io.TextIOBase | None = None,
    stdout: BinaryIO | io.TextIOBase | None = None,
    runner: CliRunner | Any | None = None,
) -> int:
    """Serve MCP JSON-RPC over newline-delimited stdio until EOF."""

    source = stdin if stdin is not None else getattr(sys.stdin, "buffer", sys.stdin)
    destination = stdout if stdout is not None else getattr(sys.stdout, "buffer", sys.stdout)
    server = MCPServer(runner=runner, output=destination)
    try:
        for line in source:
            server.receive(line)
    except KeyboardInterrupt:
        pass
    finally:
        server.close()
    return 0


def main() -> int:
    return serve()


if __name__ == "__main__":
    raise SystemExit(main())
