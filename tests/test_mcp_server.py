from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import threading
import time
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

import pytest

from dji_studio_cli import DEFAULT_PRESET, PANORAMA_PRESET, __version__
from dji_studio_cli import mcp_server


ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"


def _rpc(request_id: int, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    message: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        message["params"] = params
    return message


def _call(request_id: int, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    params: dict[str, Any] = {"name": name}
    if arguments is not None:
        params["arguments"] = arguments
    return _rpc(request_id, "tools/call", params)


def _make_project(tmp_path: Path) -> tuple[Path, list[Path]]:
    materials = [tmp_path / "素材" / "甲.OSV", tmp_path / "素材" / "乙.OSV"]
    for index, material in enumerate(materials):
        material.parent.mkdir(parents=True, exist_ok=True)
        material.write_bytes((f"source-{index}-".encode() * 19))

    fragments: list[dict[str, Any]] = []
    framein = 0
    for index, (material, length) in enumerate(zip(materials, [60_000, 30_000], strict=True)):
        tf_info = {
            "checksum": f"{index + 1:032x}",
            "duration": length + 700,
            "fileSize": material.stat().st_size,
            "path": material.as_posix(),
        }
        fragments.append(
            {
                "agencySourceExists": True,
                "blankin": 0,
                "blankout": 0,
                "framein": framein,
                "in": 0,
                "length": length,
                "mediaSourceExists": True,
                "out": length - 1,
                "path": material.as_posix(),
                "speed": 1,
                "tfInfo": json.dumps(tf_info, ensure_ascii=False),
            }
        )
        framein += length

    document = {
        "rangeCompose": {"enable": True, "rangeIn": 0, "rangeOut": framein},
        "video": {"tractor": [{"fragments": fragments}]},
    }
    project = tmp_path / "project" / "local-test.proj"
    project.parent.mkdir(parents=True, exist_ok=True)
    project.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
    return project, materials


def _mcp_environment() -> dict[str, str]:
    environment = os.environ.copy()
    existing = environment.get("PYTHONPATH")
    environment["PYTHONPATH"] = f"{SRC}{os.pathsep}{existing}" if existing else str(SRC)
    environment["PYTHONUTF8"] = "1"
    return environment


def _run_in_process(lines: list[dict[str, Any] | str], runner: Any) -> list[dict[str, Any]]:
    input_lines = [line if isinstance(line, str) else json.dumps(line, ensure_ascii=False) for line in lines]
    stdin = io.BytesIO(("\n".join(input_lines) + "\n").encode("utf-8"))
    stdout = io.BytesIO()
    assert mcp_server.serve(stdin=stdin, stdout=stdout, runner=runner) == 0
    return [json.loads(line) for line in stdout.getvalue().decode("utf-8").splitlines() if line]


def _by_id(responses: list[dict[str, Any]]) -> dict[Any, dict[str, Any]]:
    return {response["id"]: response for response in responses if response.get("id") is not None}


class RecordingRunner:
    def __init__(self, handler: Callable[[list[str]], Any]):
        self.handler = handler
        self.calls: list[list[str]] = []
        self._lock = threading.Lock()

    def run(self, cli_args: list[str]) -> Any:
        with self._lock:
            self.calls.append(list(cli_args))
        return self.handler(cli_args)


class SignalBuffer:
    """Byte buffer that lets a test observe responses while workers are running."""

    def __init__(self):
        self._data = bytearray()
        self._condition = threading.Condition()

    def write(self, data: bytes) -> int:
        with self._condition:
            self._data.extend(data)
            self._condition.notify_all()
        return len(data)

    def flush(self) -> None:
        return None

    def messages(self) -> list[dict[str, Any]]:
        with self._condition:
            raw = bytes(self._data)
        return [json.loads(line) for line in raw.decode("utf-8").splitlines() if line]

    def wait_for_id(self, request_id: Any, timeout: float) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        with self._condition:
            while True:
                raw = bytes(self._data)
                for line in raw.decode("utf-8").splitlines():
                    try:
                        item = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(item, dict) and item.get("id") == request_id:
                        return item
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise AssertionError(f"Timed out waiting for JSON-RPC response id={request_id!r}")
                self._condition.wait(remaining)


def test_real_stdio_lifecycle_tools_and_draft_verification(tmp_path: Path):
    project, materials = _make_project(tmp_path)
    lines: list[dict[str, Any] | str] = [
        _rpc(
            1,
            "initialize",
            {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "pytest", "version": "1.0"},
            },
        ),
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        _rpc(2, "ping"),
        _rpc(3, "tools/list"),
        _call(4, "verify-draft", {"project": str(project), "materials": [str(item) for item in materials]}),
        _call(5, "verify-draft", {"project": str(project), "materials": [str(item) for item in reversed(materials)]}),
        _call(6, "not-a-tool", {}),
        _call(7, "export", {"input": "7"}),
        _call(8, "doctor", {"unexpected": True}),
        "{not-json",
    ]
    payload = "\n".join(item if isinstance(item, str) else json.dumps(item, ensure_ascii=False) for item in lines) + "\n"

    completed = subprocess.Popen(
        [sys.executable, "-m", "dji_studio_cli.mcp_server"],
        cwd=str(ROOT),
        env=_mcp_environment(),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="strict",
        shell=False,
    )
    stdout, stderr = completed.communicate(payload, timeout=30)

    assert completed.returncode == 0
    assert stderr == ""
    raw_lines = [line for line in stdout.splitlines() if line]
    assert len(raw_lines) == 9
    responses = [json.loads(line) for line in raw_lines]
    assert all(item["jsonrpc"] == "2.0" for item in responses)

    by_id = _by_id(responses)
    assert set(by_id) == set(range(1, 9))
    initialized = by_id[1]["result"]
    assert initialized["protocolVersion"] == "2025-03-26"
    assert initialized["capabilities"]["tools"]["listChanged"] is False
    assert initialized["serverInfo"] == {"name": "dji-studio-cli", "version": __version__}

    assert by_id[2]["result"] == {}
    catalog = by_id[3]["result"]["tools"]
    assert [tool["name"] for tool in catalog] == ["doctor", "verify-draft", "create-draft", "export", "batch", "plan", "analyze", "apply", "outputs", "describe", "preview"]

    verified_rpc = by_id[4]["result"]
    assert verified_rpc["isError"] is False
    verified = verified_rpc["structuredContent"]
    assert verified["type"] == "draft_verification"
    assert verified["status"] == "success"
    assert verified["ok"] is True
    assert verified["clip_count"] == 2
    assert json.loads(verified_rpc["content"][0]["text"]) == verified

    rejected_rpc = by_id[5]["result"]
    assert rejected_rpc["isError"] is True
    assert rejected_rpc["structuredContent"]["status"] == "failed"
    assert rejected_rpc["structuredContent"]["error"]["code"] == "timeline_order_mismatch"

    assert by_id[6]["error"]["code"] == mcp_server.INVALID_PARAMS
    assert "Unknown tool" in by_id[6]["error"]["message"]
    assert by_id[7]["error"]["code"] == mcp_server.INVALID_PARAMS
    assert by_id[8]["error"]["code"] == mcp_server.INVALID_PARAMS

    parse_errors = [item for item in responses if item.get("id") is None]
    assert len(parse_errors) == 1
    assert parse_errors[0]["error"]["code"] == mcp_server.PARSE_ERROR


def test_tool_catalog_is_strict_and_has_no_generic_argument_passthrough():
    tools = mcp_server.list_tools()
    assert [tool["name"] for tool in tools] == ["doctor", "verify-draft", "create-draft", "export", "batch", "plan", "analyze", "apply", "outputs", "describe", "preview"]

    expected_properties = {
        "doctor": set(),
        "describe": set(),
        "preview": {"spec", "loudness"},
        "verify-draft": {"project", "materials"},
        "create-draft": {"materials", "timeout", "headless"},
        "export": {"input", "output", "preset", "range", "timeout", "resume", "headless"},
        "batch": {"source", "output_dir", "preset", "range", "timeout", "resume", "headless"},
        "plan": {"spec"},
        "analyze": {"input", "noise_db", "min_silence", "pad", "min_keep", "scenes", "scene_threshold", "level"},
        "apply": {"spec", "approve", "headless"},
        "outputs": {"spec"},
    }
    for tool in tools:
        schema = tool["inputSchema"]
        assert schema["type"] == "object"
        assert schema["additionalProperties"] is False
        assert set(schema["properties"]) == expected_properties[tool["name"]]
        assert "args" not in schema["properties"]
        assert "command" not in schema["properties"]

    by_name = {tool["name"]: tool["inputSchema"] for tool in tools}
    assert by_name["export"]["required"] == ["input", "output"]
    assert by_name["export"]["properties"]["preset"]["enum"] == [
        DEFAULT_PRESET,
        "panorama",
        "panorama-8k",
        "standard-h264" if os.name == "nt" else "standard-hevc-8bit",
    ]
    assert by_name["batch"]["required"] == ["source", "output_dir"]
    assert by_name["verify-draft"]["properties"]["materials"]["minItems"] == 1
    assert mcp_server.list_tools()[0]["inputSchema"] is not tools[0]["inputSchema"]


def test_cli_argv_mapping_uses_whitelisted_options_and_positional_delimiter():
    assert mcp_server.build_cli_args("doctor", {}) == ["doctor", "--json"]
    assert mcp_server.build_cli_args(
        "verify-draft", {"project": "p.proj", "materials": ["a.OSV", "b.OSV"]}
    ) == ["verify-draft", "--json", "--", "p.proj", "a.OSV", "b.OSV"]
    assert mcp_server.build_cli_args(
        "create-draft", {"materials": ["--timeout=-1", "b.OSV"], "timeout": 12.5}
    ) == ["create-draft", "--timeout=12.5", "--json", "--headless", "--", "--timeout=-1", "b.OSV"]

    export_args = mcp_server.build_cli_args(
        "export",
        {
            "input": "--resume",
            "output": "--json",
            "preset": PANORAMA_PRESET,
            "range": "0:3",
            "timeout": 30,
            "resume": True,
        },
    )
    assert export_args == [
        "export",
        "--output=--json",
        "--preset=panorama",
        "--timeout=30",
        "--json",
        "--range=0:3",
        "--resume",
        "--headless",
        "--",
        "--resume",
    ]

    batch_args = mcp_server.build_cli_args(
        "batch",
        {"source": "--preset=bogus", "output_dir": "out", "preset": DEFAULT_PRESET},
    )
    assert batch_args[-2:] == ["--", "--preset=bogus"]
    assert batch_args.count("--preset=" + DEFAULT_PRESET) == 1


def test_cli_runner_executes_the_existing_module_without_a_shell(monkeypatch):
    captured: dict[str, Any] = {}

    def fake_subprocess_run(command: list[str], **kwargs: Any):
        captured["command"] = command
        captured["kwargs"] = kwargs
        return subprocess.CompletedProcess(command, 0, '{"status":"ok"}', "")

    monkeypatch.setattr(mcp_server.subprocess, "run", fake_subprocess_run)
    source_root = Path("C:/Example/DJI Studio CLI/src" if os.name == "nt" else "/opt/DJIstudio Cli/src")
    runner = mcp_server.CliRunner(python="C:/Python/python.exe", src_root=source_root)
    result = runner.run(["doctor", "--json"])

    assert result.returncode == 0
    assert captured["command"] == ["C:/Python/python.exe", "-m", "dji_studio_cli", "doctor", "--json"]
    kwargs = captured["kwargs"]
    assert kwargs["shell"] is False
    assert kwargs["stdin"] is subprocess.DEVNULL
    assert kwargs["capture_output"] is True
    assert kwargs["check"] is False
    assert kwargs["env"]["PYTHONPATH"].split(os.pathsep)[0] == str(source_root)


@pytest.mark.parametrize(
    ("message", "expected_id", "expects_issues"),
    [
        (_call(11, "doctor", {"extra": True}), 11, True),
        (_call(12, "export", {"input": "7"}), 12, True),
        (_call(13, "export", {"input": "7", "output": "x.mp4", "timeout": "5"}), 13, True),
        (_call(14, "export", {"input": "7", "output": "x.mp4", "timeout": True}), 14, True),
        (_call(15, "export", {"input": "7", "output": "x.mp4", "timeout": 0}), 15, True),
        (_call(16, "export", {"input": "7", "output": "x.mp4", "preset": "unknown"}), 16, True),
        (_call(17, "export", {"input": "7", "output": "x.mp4", "resume": "yes"}), 17, True),
        (_call(18, "create-draft", {"materials": []}), 18, True),
        (_call(19, "verify-draft", {"project": "p.proj", "materials": [1]}), 19, True),
        (_call(20, "verify-draft", {"project": "bad\u0000path", "materials": ["a.OSV"]}), 20, True),
        (_call(21, "export", {"input": "7", "output": "x.mp4", "command": "calc"}), 21, True),
        (_rpc(22, "tools/call", {"name": "doctor", "arguments": {}, "extra": 1}), 22, False),
        (_rpc(23, "tools/call", {"name": "doctor", "arguments": []}), 23, False),
    ],
)
def test_schema_errors_are_jsonrpc_invalid_params_without_starting_cli(
    message: dict[str, Any], expected_id: int, expects_issues: bool
):
    def forbid_run(_cli_args: list[str]):
        raise AssertionError("Invalid tool arguments must not start the CLI")

    runner = RecordingRunner(forbid_run)
    responses = _run_in_process([message], runner)

    assert runner.calls == []
    assert len(responses) == 1
    assert responses[0]["id"] == expected_id
    assert responses[0]["error"]["code"] == mcp_server.INVALID_PARAMS
    if expects_issues:
        assert "issues" in responses[0]["error"]["data"]
    else:
        assert "data" not in responses[0]["error"]


def test_nonfinite_timeout_is_rejected_at_the_schema_layer():
    schema = mcp_server.TOOL_BY_NAME["export"].input_schema["properties"]["timeout"]
    for value in (float("nan"), float("inf"), float("-inf")):
        issues = mcp_server.validate_schema(value, schema, "arguments.timeout")
        assert issues and "finite number" in issues[0]


def test_cli_json_payloads_are_reused_for_success_failure_and_batch():
    doctor_payload = {"cli_version": __version__, "status": "ready"}
    verify_payload = {
        "type": "draft_verification",
        "status": "failed",
        "error": {"code": "timeline_order_mismatch", "message": "wrong order"},
    }
    export_payload = {
        "job_id": "job-1",
        "status": "success",
        "input": "7",
        "output": "out.mp4",
        "backend": "dji-studio-gui",
        "studio_version": "1.0.0.25947",
        "elapsed_ms": 10,
    }
    batch_events = [
        {"job_id": "job-1", "status": "success", "output": "a.mp4"},
        {"job_id": "job-2", "status": "failed", "error": {"code": "native_export_failed"}},
        {
            "type": "summary",
            "total": 2,
            "succeeded": 1,
            "skipped": 0,
            "failed": 1,
            "partial": True,
            "exit_code": 7,
            "elapsed_ms": 20,
        },
    ]

    def handle(cli_args: list[str]):
        command = cli_args[0]
        if command == "doctor":
            return mcp_server.ProcessResult(0, json.dumps(doctor_payload))
        if command == "verify-draft":
            return mcp_server.ProcessResult(6, json.dumps(verify_payload))
        if command == "export":
            return mcp_server.ProcessResult(0, json.dumps(export_payload))
        if command == "batch":
            return mcp_server.ProcessResult(7, "\n".join(json.dumps(item) for item in batch_events) + "\n")
        raise AssertionError(command)

    runner = RecordingRunner(handle)
    messages = [
        _call(1, "doctor"),
        _call(2, "verify-draft", {"project": "x.proj", "materials": ["a.OSV"]}),
        _call(3, "export", {"input": "7", "output": "out.mp4"}),
        _call(4, "batch", {"source": "jobs.json", "output_dir": "out", "resume": True}),
    ]
    responses = _by_id(_run_in_process(messages, runner))

    assert Counter(call[0] for call in runner.calls) == Counter(
        {"doctor": 1, "verify-draft": 1, "export": 1, "batch": 1}
    )
    assert responses[1]["result"]["isError"] is False
    assert responses[1]["result"]["structuredContent"] == doctor_payload
    assert json.loads(responses[1]["result"]["content"][0]["text"]) == doctor_payload

    assert responses[2]["result"]["isError"] is True
    assert responses[2]["result"]["structuredContent"] == verify_payload
    assert json.loads(responses[2]["result"]["content"][0]["text"]) == verify_payload

    assert responses[3]["result"]["isError"] is False
    assert responses[3]["result"]["structuredContent"] == export_payload

    wrapped = responses[4]["result"]["structuredContent"]
    assert wrapped == {
        "type": "batch_result",
        "results": batch_events[:-1],
        "summary": batch_events[-1],
    }
    assert responses[4]["result"]["isError"] is True
    assert json.loads(responses[4]["result"]["content"][0]["text"]) == wrapped


def test_invalid_cli_output_and_spawn_failure_return_tool_errors():
    def invalid(_cli_args: list[str]):
        return mcp_server.ProcessResult(4, "not-json\n", "encoder did not answer")

    invalid_responses = _by_id(
        _run_in_process([_call(1, "export", {"input": "7", "output": "out.mp4"})], RecordingRunner(invalid))
    )
    invalid_result = invalid_responses[1]["result"]
    assert invalid_result["isError"] is True
    assert invalid_result["structuredContent"]["type"] == "mcp_cli_error"
    assert invalid_result["structuredContent"]["error"]["code"] == "cli_output_invalid"
    assert invalid_result["structuredContent"]["exit_code"] == 4
    assert "encoder did not answer" in invalid_result["structuredContent"]["error"]["message"]

    def cannot_spawn(_cli_args: list[str]):
        raise OSError("python disappeared")

    spawn_responses = _by_id(
        _run_in_process([_call(2, "doctor")], RecordingRunner(cannot_spawn))
    )
    spawn_result = spawn_responses[2]["result"]
    assert spawn_result["isError"] is True
    assert spawn_result["structuredContent"]["error"]["code"] == "cli_spawn_failed"


def test_long_tools_run_serially_while_ping_stays_responsive():
    first_started = threading.Event()
    release_first = threading.Event()
    second_started = threading.Event()
    release_second = threading.Event()
    order: list[str] = []
    errors: list[str] = []
    state = {"active": 0, "max_active": 0}
    state_lock = threading.Lock()

    def handle(cli_args: list[str]):
        command = cli_args[0]
        with state_lock:
            state["active"] += 1
            state["max_active"] = max(state["max_active"], state["active"])
            order.append(command)
        try:
            if command == "export":
                first_started.set()
                if not release_first.wait(5):
                    errors.append("first export was not released")
                payload = {"job_id": "export-1", "status": "success"}
                return mcp_server.ProcessResult(0, json.dumps(payload))
            if command == "batch":
                second_started.set()
                if not release_second.wait(5):
                    errors.append("second batch was not released")
                summary = {"type": "summary", "total": 1, "succeeded": 1, "failed": 0, "exit_code": 0}
                return mcp_server.ProcessResult(0, json.dumps(summary) + "\n")
            raise AssertionError(command)
        finally:
            with state_lock:
                state["active"] -= 1

    runner = RecordingRunner(handle)
    output = SignalBuffer()
    server = mcp_server.MCPServer(runner=runner, output=output)
    try:
        server.receive(_dump_call(1, "export", {"input": "7", "output": "one.mp4"}))
        assert first_started.wait(2), "first long tool never started"

        server.receive(_dump_call(2, "batch", {"source": "jobs.json", "output_dir": "out"}))
        server.receive(json.dumps(_rpc(3, "ping")).encode("utf-8") + b"\n")

        ping_response = output.wait_for_id(3, timeout=2)
        assert ping_response["result"] == {}
        assert not second_started.is_set(), "second long tool started before the first finished"
        assert order == ["export"]

        release_first.set()
        assert second_started.wait(2), "queued batch never started"
        assert state["max_active"] == 1
        assert order == ["export", "batch"]
        release_second.set()

        assert output.wait_for_id(1, timeout=2)["result"]["isError"] is False
        assert output.wait_for_id(2, timeout=2)["result"]["isError"] is False
    finally:
        release_first.set()
        release_second.set()
        server.close()

    assert errors == []
    assert state["max_active"] == 1
    assert order == ["export", "batch"]
    assert runner.calls[0][0] == "export"
    assert runner.calls[1][0] == "batch"


def _dump_call(request_id: int, name: str, arguments: dict[str, Any]) -> bytes:
    return json.dumps(_call(request_id, name, arguments), ensure_ascii=False).encode("utf-8") + b"\n"
