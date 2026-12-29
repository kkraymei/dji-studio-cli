from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass
class DraftInfo:
    draft_id: int
    name: str
    root: str
    project_path: str
    fingerprint: str
    range_enabled: bool
    range_in: int
    range_out: int
    fragments: list[str]
    studio_version: str | None = None
    project_raw_sha256: str | None = None
    timeline_ticks: int = 0

    @property
    def range_ticks(self) -> int:
        return self.range_out - self.range_in if self.range_enabled and self.range_out > self.range_in else 0

    @property
    def duration_seconds(self) -> float:
        return self.range_ticks / 30000.0

    @property
    def timeline_seconds(self) -> float:
        return self.timeline_ticks / 30000.0


@dataclass
class JobSpec:
    job_id: str
    input: str
    output: str
    backend: str
    studio_version: str
    preset: str
    source_fingerprint: str
    expected_duration: float
    staging_path: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class NativeTask:
    native_id: int
    state: int
    output_path: str
    export_id: str | None = None
    md5: str | None = None
    synthesis_time: str | None = None
    compose_size_mb: float | None = None
    details: dict[str, Any] = field(default_factory=dict)


@dataclass
class JobResult:
    job_id: str | None
    status: str
    input: str | None
    output: str | None
    backend: str
    studio_version: str | None
    elapsed_ms: int
    error: dict | None = None
    verification: dict | None = None

    @classmethod
    def from_payload(cls, payload: dict) -> JobResult:
        """The result an ``export`` child or an ffmpeg stage reported as JSON."""
        return cls(payload.get("job_id"), payload.get("status", "failed"), payload.get("input"),
                   payload.get("output"), payload.get("backend", "dji-studio-gui"), payload.get("studio_version"),
                   payload.get("elapsed_ms", 0), payload.get("error"), payload.get("verification"))

    def public(self) -> dict:
        result = asdict(self)
        if result["verification"] is None:
            result.pop("verification")
        return result


def last_json_object(text: str | None) -> dict | None:
    """The last JSON object among the lines a child process printed."""
    for line in reversed((text or "").splitlines()):
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict):
            return payload
    return None
