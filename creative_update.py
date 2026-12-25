#!/usr/bin/env python3
"""Transactional updater shared by Adobe CLI, IEDT and DJI Studio CLI.

Standard library only. Application entry points may call
maybe_auto_update(project, version); the command line interface is documented
in UPDATE.md.
"""
from __future__ import annotations

import argparse
import base64
import binascii
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import shutil
import ssl
import stat
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
import zlib
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, BinaryIO

SCHEMA_VERSION = 1
CONFIG_BASENAME = "creative_update.json"
STATE_DIRNAME = ".creative-update"
CACHE_TTL_SECONDS = 24 * 60 * 60
NETWORK_TIMEOUT_SECONDS = 20.0
MAX_MANIFEST_BYTES = 1024 * 1024
MAX_PACKAGE_BYTES = 512 * 1024 * 1024
MAX_ARCHIVE_FILES = 20_000
MAX_EXTRACTED_BYTES = 1024 * 1024 * 1024
MAX_SINGLE_FILE_BYTES = 512 * 1024 * 1024
MAX_COMPRESSION_RATIO = 200
RATIO_CHECK_MIN_BYTES = 1024 * 1024
MAX_PATH_LENGTH = 240
MAX_PATH_DEPTH = 32
LOCK_TIMEOUT_SECONDS = 8.0
EXIT_OK, EXIT_ERROR, EXIT_USAGE, EXIT_TRUST, EXIT_PROTECTED, EXIT_CONFLICT = range(6)


class UpdateError(Exception):
    def __init__(self, exit_code: int, error: str, message: str):
        super().__init__(message)
        self.exit_code, self.error, self.message = exit_code, error, message


def _err(code: str, message: str, kind: str = "operation") -> UpdateError:
    exits = {"usage": EXIT_USAGE, "trust": EXIT_TRUST, "protected": EXIT_PROTECTED,
             "conflict": EXIT_CONFLICT}
    return UpdateError(exits.get(kind, EXIT_ERROR), code, message)


@dataclass(frozen=True)
class TrustPolicy:
    mode: str
    public_keys: tuple[bytes, ...] = ()
    manifest_sha256: str | None = None


@dataclass(frozen=True)
class Policy:
    project: str
    manifest: str
    trust: TrustPolicy


@dataclass(frozen=True)
class VerifiedManifest:
    payload: Mapping[str, Any]
    raw: bytes
    sha256: str


@dataclass(frozen=True)
class Selection:
    version: str
    package_url: str
    package_sha256: str
    package_size: int | None


@dataclass(frozen=True)
class ExtractedPackage:
    files: tuple[str, ...]
    dirs: tuple[str, ...]


# ---------------------------------------------------------------------------
# Versions, strict JSON, and pure-Python Ed25519.

_VERSION_RE = re.compile(
    r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
    r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
    r"(?:\+([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?$")


def _version_info(version: str) -> tuple[tuple[int, int, int], bool, tuple[tuple[int, Any], ...]]:
    if not isinstance(version, str):
        raise ValueError("version must be a string")
    m = _VERSION_RE.fullmatch(version)
    if not m:
        raise ValueError(f"invalid semantic version: {version!r}")
    base = (int(m.group(1)), int(m.group(2)), int(m.group(3)))
    pre = m.group(4)
    if pre is None:
        return base, True, ()
    ids: list[tuple[int, Any]] = []
    for item in pre.split("."):
        if item.isdigit():
            if len(item) > 1 and item.startswith("0"):
                raise ValueError(f"numeric prerelease identifier has a leading zero: {version!r}")
            ids.append((0, int(item)))
        else:
            ids.append((1, item))
    return base, False, tuple(ids)


def _validate_version(version: str) -> str:
    try:
        _version_info(version)
    except (TypeError, ValueError) as exc:
        raise _err("invalid-version", str(exc), "usage") from exc
    return version


def compare_versions(left: str, right: str) -> int:
    lb, ls, lp = _version_info(left)
    rb, rs, rp = _version_info(right)
    if lb != rb:
        return -1 if lb < rb else 1
    if ls != rs:
        return 1 if ls else -1
    for a, b in zip(lp, rp):
        if a == b:
            continue
        return (-1 if a < b else 1) if a[0] == b[0] else (-1 if a[0] < b[0] else 1)
    return (len(lp) > len(rp)) - (len(lp) < len(rp))


def canonical_json_bytes(value: Any) -> bytes:
    """Bytes signed by a manifest: sorted keys, no whitespace, UTF-8, finite numbers."""
    try:
        text = json.dumps(value, ensure_ascii=False, sort_keys=True,
                          separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"value cannot be canonicalized as JSON: {exc}") from exc
    return text.encode("utf-8")


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError(f"duplicate JSON object key: {key!r}")
        out[key] = value
    return out


def _reject_nonfinite(token: str) -> None:
    raise ValueError(f"non-finite JSON number: {token}")


def parse_json_bytes(raw: bytes, label: str) -> Any:
    try:
        text = raw.decode("utf-8", "strict")
        return json.loads(text, object_pairs_hook=_no_duplicate_keys, parse_constant=_reject_nonfinite)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise _err("invalid-json", f"{label} is not valid JSON: {exc}", "trust") from exc


def _b64decode(value: Any, length: int, label: str) -> bytes:
    if not isinstance(value, str) or not value or any(c.isspace() for c in value):
        raise ValueError(f"{label} must be non-empty base64 without whitespace")
    try:
        decoded = base64.b64decode(value.encode("ascii"), validate=True)
    except (UnicodeEncodeError, binascii.Error, ValueError) as exc:
        raise ValueError(f"{label} is not valid base64") from exc
    if len(decoded) != length or base64.b64encode(decoded).decode("ascii") != value:
        raise ValueError(f"{label} must be canonical padded base64 for {length} bytes")
    return decoded


_ED_P = 2**255 - 19
_ED_L = 2**252 + 27742317777372353535851937790883648493
_ED_D = (-121665 * pow(121666, _ED_P - 2, _ED_P)) % _ED_P
_ED_I = pow(2, (_ED_P - 1) // 4, _ED_P)
_ED_ID = (0, 1, 1, 0)


def _ed_xrecover(y: int) -> int | None:
    p = _ED_P
    xx = (y * y - 1) * pow(_ED_D * y * y + 1, p - 2, p) % p
    x = pow(xx, (p + 3) // 8, p)
    if (x * x - xx) % p:
        x = x * _ED_I % p
    if (x * x - xx) % p:
        return None
    return p - x if x & 1 else x


def _ed_make_base() -> tuple[int, int, int, int]:
    y = 4 * pow(5, _ED_P - 2, _ED_P) % _ED_P
    x = _ed_xrecover(y)
    assert x is not None
    return x, y, 1, x * y % _ED_P


_ED_B = _ed_make_base()


def _ed_add(P: tuple[int, int, int, int], Q: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
    p = _ED_P
    x1, y1, z1, t1 = P
    x2, y2, z2, t2 = Q
    a = (y1 - x1) * (y2 - x2) % p
    b = (y1 + x1) * (y2 + x2) % p
    c = 2 * t1 * t2 * _ED_D % p
    d = 2 * z1 * z2 % p
    e, f, g, h = (b - a) % p, (d - c) % p, (d + c) % p, (b + a) % p
    return e * f % p, g * h % p, f * g % p, e * h % p


def _ed_mul(P: tuple[int, int, int, int], n: int) -> tuple[int, int, int, int]:
    R, A = _ED_ID, P
    while n:
        if n & 1:
            R = _ed_add(R, A)
        A = _ed_add(A, A)
        n >>= 1
    return R


def _ed_encode(P: tuple[int, int, int, int]) -> bytes:
    x, y, z, _ = P
    zi = pow(z, _ED_P - 2, _ED_P)
    return ((y * zi % _ED_P) | ((x * zi % _ED_P & 1) << 255)).to_bytes(32, "little")


def _ed_decode(b: bytes) -> tuple[int, int, int, int] | None:
    if len(b) != 32:
        return None
    p = _ED_P
    n = int.from_bytes(b, "little")
    sign, y = n >> 255, n & ((1 << 255) - 1)
    if y >= p:
        return None
    x = _ed_xrecover(y)
    if x is None:
        return None
    if x & 1 != sign:
        x = p - x
    if (-x * x + y * y - 1 - _ED_D * x * x * y * y) % p:
        return None
    return x, y, 1, x * y % p


def _ed_expand(seed: bytes) -> tuple[int, bytes]:
    h = hashlib.sha512(seed).digest()
    a = bytearray(h[:32])
    a[0] &= 248
    a[31] &= 63
    a[31] |= 64
    return int.from_bytes(a, "little"), h[32:]


def generate_signing_key() -> dict[str, str]:
    """Create a raw Ed25519 key pair in canonical base64. Keep private_key offline."""
    seed = secrets.token_bytes(32)
    scalar, _ = _ed_expand(seed)
    return {"private_key": base64.b64encode(seed).decode("ascii"),
            "public_key": base64.b64encode(_ed_encode(_ed_mul(_ED_B, scalar))).decode("ascii")}


def ed25519_public_key(private_key: str) -> str:
    scalar, _ = _ed_expand(_b64decode(private_key, 32, "private_key"))
    return base64.b64encode(_ed_encode(_ed_mul(_ED_B, scalar))).decode("ascii")


def ed25519_sign(message: bytes, private_key: str) -> str:
    seed = _b64decode(private_key, 32, "private_key")
    a, prefix = _ed_expand(seed)
    pub = _ed_encode(_ed_mul(_ED_B, a))
    r = int.from_bytes(hashlib.sha512(prefix + bytes(message)).digest(), "little") % _ED_L
    R = _ed_encode(_ed_mul(_ED_B, r))
    k = int.from_bytes(hashlib.sha512(R + pub + bytes(message)).digest(), "little") % _ED_L
    return base64.b64encode(R + ((r + k * a) % _ED_L).to_bytes(32, "little")).decode("ascii")


def ed25519_verify(message: bytes, signature_b64: str, public_key_b64: str) -> bool:
    try:
        sig = _b64decode(signature_b64, 64, "signature")
        pub_raw = _b64decode(public_key_b64, 32, "public key")
    except ValueError:
        return False
    A, R = _ed_decode(pub_raw), _ed_decode(sig[:32])
    if A is None or R is None or _ed_encode(_ed_mul(A, 8)) == _ed_encode(_ED_ID):
        return False
    s = int.from_bytes(sig[32:], "little")
    if s >= _ED_L:
        return False
    k = int.from_bytes(hashlib.sha512(sig[:32] + pub_raw + bytes(message)).digest(), "little") % _ED_L
    return hmac.compare_digest(_ed_encode(_ed_mul(_ED_B, s)), _ed_encode(_ed_add(R, _ed_mul(A, k))))


def sign_manifest(payload: Mapping[str, Any], private_key: str, key_id: str | None = None) -> dict[str, Any]:
    """Create the signed envelope accepted by this updater."""
    if not isinstance(payload, Mapping):
        raise ValueError("payload must be a mapping")
    sig: dict[str, Any] = {"algorithm": "Ed25519",
                           "signature": ed25519_sign(canonical_json_bytes(payload), private_key)}
    if key_id is not None:
        if not isinstance(key_id, str) or not key_id:
            raise ValueError("key_id must be a non-empty string")
        sig["keyId"] = key_id
    return {"schema": SCHEMA_VERSION, "payload": dict(payload), "signatures": [sig]}


# ---------------------------------------------------------------------------
# Policy, trust anchors and signed/pinned manifests.

_PROJECT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_WIN_RESERVED = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)),
                 *(f"lpt{i}" for i in range(1, 10))}
_HEX64 = re.compile(r"[0-9a-fA-F]{64}")


def normalize_project(project: str) -> str:
    if not isinstance(project, str) or not _PROJECT_RE.fullmatch(project):
        raise _err("invalid-project", "PROJECT must start alphanumeric and contain only letters, digits, '.', '_' or '-' (max 64)", "usage")
    normalized = project.lower()
    if normalized.split(".", 1)[0] in _WIN_RESERVED:
        raise _err("invalid-project", f"reserved project name: {project!r}", "usage")
    return normalized


def auto_env_name(project: str) -> str:
    return "CREATIVE_UPDATE_" + normalize_project(project).upper()


_ENV_OFF = frozenset({"0", "false", "no", "off"})
_ENV_ON = frozenset({"1", "true", "yes", "on", "enable", "enabled"})


def _environment_setting(project: str, environ: Mapping[str, str]) -> tuple[str, str | None]:
    """Classify CREATIVE_UPDATE_PROJECT as unset/off/on/source.

    OFF values disable automatic mode. ON values enable automatic mode and
    select the root policy. Every other nonempty value enables automatic mode
    and is an explicit source override. Normal commands use the same mapping;
    unset, blank, OFF and ON select the root policy for them.
    """

    raw = environ.get(auto_env_name(project))
    if not isinstance(raw, str):
        return "unset", None
    value = raw.strip()
    if not value:
        return "unset", None
    keyword = value.casefold()
    if keyword in _ENV_OFF:
        return "off", None
    if keyword in _ENV_ON:
        return "on", None
    return "source", value


def _resolve_locator(value: Any, base_dir: Path, label: str = "manifest") -> str:
    if not isinstance(value, str) or not value or any(ord(c) < 32 for c in value):
        raise _err("invalid-configuration", f"{label} must be a nonempty string without control characters", "usage")
    is_drive = bool(re.match(r"^[A-Za-z]:[\\/]", value))
    is_unc = value.startswith("\\\\")
    parsed = None if is_drive or is_unc else urllib.parse.urlsplit(value)
    scheme = parsed.scheme.lower() if parsed is not None else ""
    if scheme in {"http", "ftp", "ws", "wss", "data"}:
        raise _err("insecure-transport", f"{label} uses {scheme!r}; HTTPS or a local path is required", "trust")
    if scheme == "https":
        if not parsed.netloc or not parsed.hostname or parsed.username is not None or parsed.password is not None:
            raise _err("invalid-configuration", f"{label} is not an HTTPS URL without credentials", "usage")
        return urllib.parse.urlunsplit(("https", parsed.netloc, parsed.path or "/", parsed.query, ""))
    if scheme == "file":
        if parsed.netloc not in {"", "localhost"} or parsed.username is not None or parsed.password is not None:
            raise _err("invalid-configuration", f"{label} file URL must be local", "usage")
        raw = urllib.request.url2pathname(urllib.parse.unquote(parsed.path))
        if not raw:
            raise _err("invalid-configuration", f"{label} file URL has no path", "usage")
        path = Path(raw)
        if not path.is_absolute():
            path = base_dir / path
        return str(path.expanduser().resolve(strict=False))
    if scheme:
        raise _err("insecure-transport", f"{label} uses unsupported URI scheme {scheme!r}", "trust")
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = base_dir / path
    return str(path.resolve(strict=False))


def _parse_trust(raw: Any) -> TrustPolicy:
    if not isinstance(raw, Mapping):
        raise _err("invalid-configuration", "trust must be an object", "usage")
    mode = raw.get("mode")
    if mode == "signature":
        values = raw.get("ed25519PublicKeys")
        if not isinstance(values, list) or not 1 <= len(values) <= 16:
            raise _err("invalid-configuration", "signature trust needs 1 to 16 ed25519PublicKeys", "usage")
        keys: list[bytes] = []
        for i, value in enumerate(values):
            try:
                key = _b64decode(value, 32, f"ed25519PublicKeys[{i}]")
            except ValueError as exc:
                raise _err("invalid-configuration", str(exc), "usage") from exc
            point = _ed_decode(key)
            if point is None or _ed_encode(_ed_mul(point, 8)) == _ed_encode(_ED_ID):
                raise _err("invalid-configuration", f"ed25519PublicKeys[{i}] is not a usable Ed25519 point", "usage")
            if key not in keys:
                keys.append(key)
        return TrustPolicy("signature", tuple(keys))
    if mode == "manifest-sha256":
        pinned = raw.get("sha256")
        if not isinstance(pinned, str) or not _HEX64.fullmatch(pinned):
            raise _err("invalid-configuration", "manifest-sha256 trust needs a 64-digit hex sha256", "usage")
        return TrustPolicy("manifest-sha256", manifest_sha256=pinned.lower())
    raise _err("invalid-configuration", "trust.mode must be 'signature' or 'manifest-sha256'", "usage")


def _select_policy(obj: Any, project: str, base_dir: Path, label: str) -> Policy:
    if not isinstance(obj, Mapping) or isinstance(obj.get("schema"), bool) or obj.get("schema") != SCHEMA_VERSION:
        raise _err("invalid-configuration", f"{label} must be an object with schema {SCHEMA_VERSION}", "usage")
    selected: Any = obj
    if "projects" in obj:
        projects = obj["projects"]
        if not isinstance(projects, Mapping):
            raise _err("invalid-configuration", f"{label}.projects must be an object", "usage")
        matches = [v for k, v in projects.items() if isinstance(k, str) and k.lower() == project]
        if len(matches) != 1:
            raise _err("configuration-missing", f"{label} has no unique policy for project {project!r}", "usage")
        selected = matches[0]
    if not isinstance(selected, Mapping) or "manifest" not in selected or "trust" not in selected:
        raise _err("invalid-configuration", f"policy for {project!r} needs manifest and trust", "usage")
    declared = selected.get("project")
    if declared is not None and (not isinstance(declared, str) or normalize_project(declared) != project):
        raise _err("invalid-configuration", f"policy project does not match {project!r}", "usage")
    locator = _resolve_locator(selected["manifest"], base_dir)
    return Policy(project, locator, _parse_trust(selected["trust"]))


def _read_local(path: Path, limit: int, label: str) -> bytes:
    try:
        with path.open("rb") as f:
            data = f.read(limit + 1)
    except FileNotFoundError as exc:
        raise _err("not-found", f"{label} does not exist: {path}") from exc
    except OSError as exc:
        raise _err("read-failed", f"cannot read {label} {path}: {exc}") from exc
    if len(data) > limit:
        raise _err("size-limit", f"{label} exceeds {limit} bytes", "trust")
    return data


def resolve_policy(root: Path, project: str, environ: Mapping[str, str]) -> Policy:
    """Load root creative_update.json, optionally overridden by the project env var."""
    project = normalize_project(project)
    env_name = auto_env_name(project)

    def root_policy() -> Policy:
        raw = _read_local(root / CONFIG_BASENAME, MAX_MANIFEST_BYTES, "update configuration")
        return _select_policy(parse_json_bytes(raw, "update configuration"), project, root, CONFIG_BASENAME)

    setting, value = _environment_setting(project, environ)
    if setting != "source":
        return root_policy()
    assert value is not None
    if value.startswith("{"):
        return _select_policy(parse_json_bytes(value.encode("utf-8"), f"{env_name} inline policy"), project, root, env_name)

    candidate: Path | None = None
    is_drive = bool(re.match(r"^[A-Za-z]:[\\/]", value))
    is_unc = value.startswith("\\\\")
    parsed = urllib.parse.urlsplit(value) if not is_drive and not is_unc else urllib.parse.SplitResult("", "", "", "", "")
    if parsed.scheme.lower() == "file":
        candidate = Path(_resolve_locator(value, root, env_name))
    elif not parsed.scheme:
        path = Path(value).expanduser()
        candidate = (path if path.is_absolute() else root / path).resolve(strict=False)
    if candidate is not None and candidate.is_file():
        raw_file = _read_local(candidate, MAX_MANIFEST_BYTES, f"{env_name} file")
        try:
            obj = parse_json_bytes(raw_file, f"{env_name} file")
        except UpdateError:
            obj = None
        if isinstance(obj, Mapping) and ("projects" in obj or ("manifest" in obj and "trust" in obj)):
            return _select_policy(obj, project, candidate.parent, candidate.name)
        inherited = root_policy()
        return replace(inherited, manifest=str(candidate))
    inherited = root_policy()
    return replace(inherited, manifest=_resolve_locator(value, root, env_name))


def _policy_fingerprint(policy: Policy) -> str:
    if policy.trust.mode == "signature":
        trust: Mapping[str, Any] = {"mode": "signature", "keys": sorted(
            base64.b64encode(k).decode("ascii") for k in policy.trust.public_keys)}
    else:
        trust = {"mode": "manifest-sha256", "sha256": policy.trust.manifest_sha256}
    return hashlib.sha256(canonical_json_bytes({"project": policy.project, "manifest": policy.manifest, "trust": trust})).hexdigest()


def verify_manifest(raw: bytes, policy: Policy, project: str) -> VerifiedManifest:
    """Authenticate bytes only with the trust anchor from local policy."""
    project = normalize_project(project)
    if len(raw) > MAX_MANIFEST_BYTES:
        raise _err("size-limit", "manifest exceeds the size limit", "trust")
    digest = hashlib.sha256(raw).hexdigest()
    if policy.trust.mode == "manifest-sha256":
        if not hmac.compare_digest(digest, policy.trust.manifest_sha256 or ""):
            raise _err("manifest-hash-mismatch", "manifest SHA-256 does not match the external pin", "trust")
        payload = parse_json_bytes(raw, "manifest")
    elif policy.trust.mode == "signature":
        envelope = parse_json_bytes(raw, "signed manifest")
        if not isinstance(envelope, Mapping) or isinstance(envelope.get("schema"), bool) or envelope.get("schema") != SCHEMA_VERSION:
            raise _err("manifest-format", f"signed manifest must have schema {SCHEMA_VERSION}", "trust")
        payload, signatures = envelope.get("payload"), envelope.get("signatures")
        if not isinstance(payload, Mapping) or not isinstance(signatures, list) or not 1 <= len(signatures) <= 16:
            raise _err("manifest-format", "signed manifest needs payload and 1 to 16 signatures", "trust")
        try:
            message = canonical_json_bytes(payload)
        except ValueError as exc:
            raise _err("manifest-format", str(exc), "trust") from exc
        valid = False
        for item in signatures:
            if not isinstance(item, Mapping) or item.get("algorithm") != "Ed25519" or not isinstance(item.get("signature"), str):
                continue
            for key in policy.trust.public_keys:
                if ed25519_verify(message, item["signature"], base64.b64encode(key).decode("ascii")):
                    valid = True
                    break
            if valid:
                break
        if not valid:
            raise _err("signature-invalid", "manifest has no valid signature from a trusted Ed25519 key", "trust")
    else:
        raise _err("trust-policy", "unknown trust policy", "trust")

    if not isinstance(payload, Mapping) or isinstance(payload.get("schema"), bool) or payload.get("schema") != SCHEMA_VERSION:
        raise _err("manifest-format", f"manifest payload must have schema {SCHEMA_VERSION}", "trust")
    declared = payload.get("project")
    if not isinstance(declared, str) or normalize_project(declared) != project:
        raise _err("project-mismatch", f"manifest is for another project; expected {project!r}", "trust")
    releases = payload.get("releases")
    if not isinstance(releases, Mapping) or not releases:
        raise _err("manifest-format", "manifest releases must be a nonempty object", "trust")
    for version, release in releases.items():
        try:
            _version_info(version)
        except (TypeError, ValueError) as exc:
            raise _err("manifest-format", f"invalid release version {version!r}", "trust") from exc
        if not isinstance(release, Mapping) or not isinstance(release.get("package"), Mapping):
            raise _err("manifest-format", f"release {version} needs a package object", "trust")
        pkg = release["package"]
        if not isinstance(pkg.get("url"), str) or not pkg["url"].strip():
            raise _err("manifest-format", f"release {version} package.url is missing", "trust")
        if not isinstance(pkg.get("sha256"), str) or not _HEX64.fullmatch(pkg["sha256"]):
            raise _err("manifest-format", f"release {version} package.sha256 must be 64 hex digits", "trust")
        size = pkg.get("size")
        if size is not None and (isinstance(size, bool) or not isinstance(size, int) or not 0 <= size <= MAX_PACKAGE_BYTES):
            raise _err("manifest-format", f"release {version} package.size is invalid", "trust")
    return VerifiedManifest(payload, raw, digest)


def latest_release(manifest: VerifiedManifest) -> Selection | None:
    """Select the greatest stable semantic version; prereleases need a signed feed."""
    releases: Mapping[str, Any] = manifest.payload["releases"]
    stable = [v for v in releases if _version_info(v)[1]]
    if not stable:
        return None
    best = stable[0]
    for candidate in stable[1:]:
        if compare_versions(candidate, best) > 0:
            best = candidate
    pkg = releases[best]["package"]
    return Selection(best, pkg["url"].strip(), pkg["sha256"].lower(), pkg.get("size"))


# ---------------------------------------------------------------------------
# HTTPS and local package transfer. TLS verification stays enabled.


class _HttpsOnlyRedirect(urllib.request.HTTPRedirectHandler):
    max_redirections = 5
    max_reductions = 5

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        target = urllib.parse.urljoin(req.full_url, newurl)
        parsed = urllib.parse.urlsplit(target)
        if parsed.scheme.lower() != "https" or not parsed.hostname or parsed.username is not None or parsed.password is not None:
            raise _err("insecure-redirect", "HTTPS request was redirected outside HTTPS", "trust")
        return super().redirect_request(req, fp, code, msg, headers, target)


def _open_https(url: str, timeout: float = NETWORK_TIMEOUT_SECONDS) -> Any:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme.lower() != "https" or not parsed.hostname or parsed.username is not None or parsed.password is not None:
        raise _err("insecure-transport", "only HTTPS URLs without credentials may be fetched", "trust")
    context = ssl.create_default_context()
    opener = urllib.request.build_opener(_HttpsOnlyRedirect(), urllib.request.HTTPSHandler(context=context))
    req = urllib.request.Request(url, headers={"User-Agent": "creative-update/1", "Accept-Encoding": "identity"})
    try:
        return opener.open(req, timeout=timeout)
    except UpdateError:
        raise
    except (urllib.error.HTTPError, urllib.error.URLError, ssl.SSLError, TimeoutError, OSError) as exc:
        raise _err("network-error", f"HTTPS request failed for {parsed.netloc}: {exc}") from exc


def _is_https(locator: str) -> bool:
    return urllib.parse.urlsplit(locator).scheme.lower() == "https"


def load_manifest_bytes(policy: Policy) -> bytes:
    locator = policy.manifest
    if not _is_https(locator):
        return _read_local(Path(locator), MAX_MANIFEST_BYTES, "manifest")
    response = _open_https(locator)
    try:
        length = response.headers.get("Content-Length") if response.headers is not None else None
        if length is not None:
            try:
                if int(length) > MAX_MANIFEST_BYTES:
                    raise _err("size-limit", "manifest Content-Length exceeds the limit", "trust")
            except ValueError:
                pass
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = response.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_MANIFEST_BYTES:
                raise _err("size-limit", "manifest exceeds the size limit", "trust")
            chunks.append(chunk)
        return b"".join(chunks)
    except UpdateError:
        raise
    except (OSError, TimeoutError, ssl.SSLError) as exc:
        raise _err("network-error", f"failed while reading manifest: {exc}") from exc
    finally:
        response.close()


def _resolve_package(manifest_locator: str, package_url: str) -> tuple[str, str]:
    if any(ord(c) < 33 for c in package_url):
        raise _err("invalid-package-location", "package URL contains whitespace or control characters", "trust")
    if _is_https(manifest_locator):
        resolved = urllib.parse.urljoin(manifest_locator, package_url)
        parsed = urllib.parse.urlsplit(resolved)
        if parsed.scheme.lower() != "https" or not parsed.hostname or parsed.username is not None or parsed.password is not None:
            raise _err("insecure-transport", "package from an HTTPS manifest must also use HTTPS", "trust")
        return "https", urllib.parse.urlunsplit(("https", parsed.netloc, parsed.path or "/", parsed.query, ""))
    manifest_path = Path(manifest_locator)
    parsed = urllib.parse.urlsplit(package_url)
    scheme = parsed.scheme.lower()
    if scheme == "https":
        if not parsed.hostname or parsed.username is not None or parsed.password is not None:
            raise _err("invalid-package-location", "package HTTPS URL is invalid", "trust")
        return "https", urllib.parse.urlunsplit(("https", parsed.netloc, parsed.path or "/", parsed.query, ""))
    if scheme in {"http", "ftp", "ws", "wss", "data"}:
        raise _err("insecure-transport", f"package uses unsupported scheme {scheme!r}", "trust")
    if scheme == "file":
        if parsed.netloc not in {"", "localhost"}:
            raise _err("invalid-package-location", "package file URL must be local", "trust")
        path = Path(urllib.request.url2pathname(urllib.parse.unquote(parsed.path)))
        if not path.is_absolute():
            path = manifest_path.parent / path
        return "file", str(path.resolve(strict=False))
    if scheme and not re.match(r"^[A-Za-z]:", package_url):
        raise _err("invalid-package-location", f"package uses unsupported URI scheme {scheme!r}", "trust")
    path = Path(package_url)
    if not path.is_absolute():
        path = manifest_path.parent / path
    return "file", str(path.resolve(strict=False))


def _download_package(manifest_locator: str, selection: Selection, destination: Path) -> None:
    kind, locator = _resolve_package(manifest_locator, selection.package_url)
    digest, total = hashlib.sha256(), 0
    incoming: Any = None
    outgoing: BinaryIO | None = None
    created_output = False
    completed = False
    try:
        if kind == "https":
            incoming = _open_https(locator)
        else:
            try:
                if not stat.S_ISREG(os.stat(locator).st_mode):
                    raise _err("package-read-failed", "package is not a regular file")
                incoming = open(locator, "rb")
            except OSError as exc:
                raise _err("package-read-failed", f"cannot open package: {exc}") from exc
        outgoing = destination.open("xb")
        created_output = True
        while True:
            chunk = incoming.read(1024 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_PACKAGE_BYTES or (selection.package_size is not None and total > selection.package_size):
                raise _err("size-limit", "package exceeds its declared or maximum size", "trust")
            digest.update(chunk)
            outgoing.write(chunk)
        outgoing.flush()
        os.fsync(outgoing.fileno())
        outgoing.close()
        outgoing = None
        incoming.close()
        incoming = None
        completed = True
    except UpdateError:
        raise
    except (OSError, TimeoutError, ssl.SSLError) as exc:
        raise _err("package-read-failed", f"failed while reading package: {exc}") from exc
    finally:
        if outgoing is not None:
            outgoing.close()
        if incoming is not None:
            incoming.close()
        if not completed and created_output:
            try:
                destination.unlink()
            except OSError:
                pass
    if selection.package_size is not None and total != selection.package_size:
        destination.unlink(missing_ok=True)
        raise _err("package-size-mismatch", "package size differs from the signed manifest", "trust")
    if not hmac.compare_digest(digest.hexdigest(), selection.package_sha256):
        destination.unlink(missing_ok=True)
        raise _err("package-hash-mismatch", "package SHA-256 differs from the signed manifest", "trust")


# ---------------------------------------------------------------------------
# ZIP validation and bounded extraction.

_BAD_NAME_CHARS = re.compile(r'[<>:"|?*\\]')


def _validate_archive_name(name: str) -> tuple[tuple[str, ...], bool]:
    if not isinstance(name, str) or not name or "\x00" in name or len(name) > MAX_PATH_LENGTH:
        raise _err("unsafe-package", "archive contains an empty, NUL-containing or overlong path", "trust")
    if name.startswith("/") or "\\" in name:
        raise _err("unsafe-package", f"archive path is absolute or uses backslashes: {name!r}", "trust")
    is_dir = name.endswith("/")
    body = name[:-1] if is_dir else name
    if not body or body.endswith("/"):
        raise _err("unsafe-package", f"archive path has an empty component: {name!r}", "trust")
    parts = body.split("/")
    if len(parts) > MAX_PATH_DEPTH:
        raise _err("unsafe-package", f"archive path is too deep: {name!r}", "trust")
    for part in parts:
        if part in {"", ".", ".."}:
            raise _err("unsafe-package", f"archive path contains traversal: {name!r}", "trust")
        if any(ord(c) < 32 or ord(c) == 127 for c in part):
            raise _err("unsafe-package", f"archive path contains control characters: {name!r}", "trust")
        if _BAD_NAME_CHARS.search(part) or part.endswith((" ", ".")):
            raise _err("unsafe-package", f"archive path is not portable: {name!r}", "trust")
        if part.split(".", 1)[0].lower() in _WIN_RESERVED:
            raise _err("unsafe-package", f"archive path uses a reserved device name: {name!r}", "trust")
    if any(p.lower() in {".git", ".hg", ".svn"} for p in parts):
        raise _err("unsafe-package", f"archive may not install version-control metadata: {name!r}", "trust")
    if parts[0].lower() == STATE_DIRNAME.lower():
        raise _err("unsafe-package", f"archive may not write updater state: {name!r}", "trust")
    if len(parts) == 1 and parts[0].lower() == CONFIG_BASENAME.lower():
        raise _err("unsafe-package", "archive may not replace the local trust configuration", "trust")
    return tuple(parts), is_dir


def extract_package(zip_path: Path, destination: Path) -> ExtractedPackage:
    """Validate all names and limits before writing, then extract regular files only."""
    files: list[str] = []
    dirs: set[str] = set()
    file_norm: set[str] = set()
    dir_norm: set[str] = set()
    explicit_dirs: set[str] = set()
    entries: list[tuple[zipfile.ZipInfo, tuple[str, ...], str, bool, int]] = []
    total_declared = 0
    try:
        with zipfile.ZipFile(zip_path, "r") as archive:
            infos = archive.infolist()
            if not infos or len(infos) > MAX_ARCHIVE_FILES * 2:
                raise _err("size-limit", "archive is empty or has too many entries", "trust")
            for info in infos:
                parts, name_is_dir = _validate_archive_name(info.filename)
                if info.flag_bits & 1:
                    raise _err("unsafe-package", "encrypted archive entries are refused", "trust")
                if info.compress_type not in {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}:
                    raise _err("unsafe-package", f"unsupported compression in {info.filename!r}", "trust")
                mode = (info.external_attr >> 16) & 0xFFFF
                ftype = stat.S_IFMT(mode)
                if stat.S_ISLNK(mode):
                    raise _err("unsafe-package", f"symbolic links are refused: {info.filename!r}", "trust")
                if ftype not in {0, stat.S_IFREG, stat.S_IFDIR}:
                    raise _err("unsafe-package", f"special files are refused: {info.filename!r}", "trust")
                if name_is_dir != info.is_dir() or (ftype == stat.S_IFDIR and not name_is_dir) or (ftype == stat.S_IFREG and name_is_dir):
                    raise _err("unsafe-package", f"entry type disagrees with name: {info.filename!r}", "trust")
                rel = "/".join(parts)
                norm = rel.casefold()
                if norm in file_norm or (name_is_dir and norm in explicit_dirs):
                    raise _err("unsafe-package", f"duplicate, case-colliding or conflicting path: {info.filename!r}", "trust")
                for depth in range(1, len(parts)):
                    parent = "/".join(parts[:depth])
                    if parent.casefold() in file_norm:
                        raise _err("unsafe-package", f"archive path crosses a file: {info.filename!r}", "trust")
                    dirs.add(parent)
                    dir_norm.add(parent.casefold())
                if name_is_dir:
                    dirs.add(rel)
                    dir_norm.add(norm)
                    explicit_dirs.add(norm)
                    entries.append((info, parts, rel, True, mode))
                    continue
                if norm in dir_norm:
                    raise _err("unsafe-package", f"archive path is both file and directory: {info.filename!r}", "trust")
                if not isinstance(info.file_size, int) or info.file_size < 0 or not isinstance(info.compress_size, int) or info.compress_size < 0:
                    raise _err("unsafe-package", f"invalid sizes for {info.filename!r}", "trust")
                if info.file_size > MAX_SINGLE_FILE_BYTES or len(files) >= MAX_ARCHIVE_FILES:
                    raise _err("size-limit", f"package file or count exceeds the limit: {info.filename!r}", "trust")
                total_declared += info.file_size
                if total_declared > MAX_EXTRACTED_BYTES:
                    raise _err("size-limit", "package expands beyond the total size limit", "trust")
                if info.file_size >= RATIO_CHECK_MIN_BYTES and (info.compress_size == 0 or info.file_size / info.compress_size > MAX_COMPRESSION_RATIO):
                    raise _err("size-limit", f"suspicious compression ratio in {info.filename!r}", "trust")
                files.append(rel)
                file_norm.add(norm)
                entries.append((info, parts, rel, False, mode))
            if explicit_dirs & file_norm:
                raise _err("unsafe-package", "archive contains conflicting file and directory entries", "trust")

            # No directory or file is created until every entry and limit has
            # passed validation.
            destination.mkdir(parents=True, exist_ok=False)
            extracted_total = 0
            for info, parts, rel, is_dir, mode in entries:
                target = destination.joinpath(*parts)
                if is_dir:
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                written = 0
                try:
                    with archive.open(info, "r") as source, target.open("xb") as sink:
                        while True:
                            chunk = source.read(262144)
                            if not chunk:
                                break
                            written += len(chunk)
                            extracted_total += len(chunk)
                            if written > info.file_size or written > MAX_SINGLE_FILE_BYTES or extracted_total > MAX_EXTRACTED_BYTES:
                                raise _err("size-limit", f"oversized expansion in {info.filename!r}", "trust")
                            sink.write(chunk)
                except UpdateError:
                    raise
                except (zipfile.BadZipFile, RuntimeError, NotImplementedError, zlib.error, EOFError) as exc:
                    raise _err("unsafe-package", f"cannot extract {info.filename!r}: {exc}", "trust") from exc
                except OSError as exc:
                    raise _err("extract-failed", f"cannot write extracted file {rel!r}: {exc}") from exc
                if written != info.file_size:
                    raise _err("unsafe-package", f"entry size differs from header: {info.filename!r}", "trust")
                if os.name == "posix":
                    os.chmod(target, 0o755 if mode & 0o111 else 0o644)
    except UpdateError:
        raise
    except (zipfile.BadZipFile, zipfile.LargeZipFile, RuntimeError, NotImplementedError, zlib.error, EOFError) as exc:
        raise _err("unsafe-package", f"package is not a valid safe ZIP archive: {exc}", "trust") from exc
    return ExtractedPackage(tuple(sorted(files)), tuple(sorted(dirs, key=lambda s: (s.count("/"), s))))


# ---------------------------------------------------------------------------
# Root protection, state, locks, and safe path helpers.


def _is_link(st: os.stat_result) -> bool:
    return stat.S_ISLNK(st.st_mode) or bool(
        getattr(st, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))


def _lstat(path: Path) -> os.stat_result | None:
    try:
        return os.lstat(path)
    except FileNotFoundError:
        return None


def _exists(path: Path) -> bool:
    return _lstat(path) is not None


def protected_root_reason(root: Path) -> str | None:
    """Return why an install root is unsafe, or None for a deployed tree."""
    root = root.resolve()
    if root.parent == root:
        return "a filesystem root cannot be updated in place"
    try:
        if root == Path.home().resolve():
            return "the user home directory cannot be updated in place"
    except (OSError, RuntimeError):
        pass
    for cursor in (root, *root.parents):
        if any(_exists(cursor / marker) for marker in (".git", ".hg", ".svn")):
            return f"version-control metadata found at {cursor}"
    for marker in ("pyproject.toml", "setup.py", "setup.cfg", "Cargo.toml", "go.mod",
                   "build.gradle", "build.gradle.kts", "pom.xml"):
        if (root / marker).exists():
            return f"source-project marker {marker} is present"
    for pattern in ("*.sln", "*.csproj", "*.fsproj", "*.vbproj", "*.cs", "*.fs"):
        if any(root.glob(pattern)):
            return "compiler project files or source code are present"
    return None


def _ensure_not_protected(root: Path) -> None:
    reason = protected_root_reason(root)
    if reason:
        raise _err("development-directory", f"refusing to modify {root}: {reason}; update only a deployed installation", "protected")


def _parts(rel: str) -> tuple[str, ...]:
    if not isinstance(rel, str) or not rel or rel.startswith("/") or "\\" in rel:
        raise _err("invalid-state", f"unsafe relative path in state: {rel!r}")
    parts = tuple(rel.split("/"))
    if any(p in {"", ".", ".."} or ":" in p for p in parts) or parts[0].lower() == STATE_DIRNAME.lower():
        raise _err("invalid-state", f"unsafe relative path in state: {rel!r}")
    return parts


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    try:
        with path.open("rb") as f:
            while chunk := f.read(1024 * 1024):
                h.update(chunk)
    except OSError as exc:
        raise _err("read-failed", f"cannot hash {path}: {exc}") from exc
    return h.hexdigest()


def _fsync_dir(path: Path) -> None:
    if os.name == "nt":
        return
    try:
        fd = os.open(str(path), os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def _atomic_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp")
    try:
        with tmp.open("xb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        _fsync_dir(path.parent)
    except OSError as exc:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise _err("write-failed", f"cannot write {path}: {exc}") from exc


def _atomic_json(path: Path, value: Any) -> None:
    _atomic_bytes(path, (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8"))


def _internal_json(path: Path, label: str) -> Any:
    try:
        return json.loads(path.read_bytes().decode("utf-8"))
    except FileNotFoundError as exc:
        raise _err("missing-state", f"{label} is missing: {path}") from exc
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise _err("invalid-state", f"{label} is unreadable or corrupt: {exc}") from exc


def _state_dir(root: Path, project: str) -> Path:
    return root / STATE_DIRNAME / project


def _owned_dir(path: Path) -> Path:
    st = _lstat(path)
    if st is None:
        try:
            path.mkdir(mode=0o700)
        except OSError as exc:
            raise _err("state-write-failed", f"cannot create {path}: {exc}") from exc
        st = _lstat(path)
    if st is None or _is_link(st) or not stat.S_ISDIR(st.st_mode):
        raise _err("unsafe-state", f"updater state path is not a real directory: {path}")
    return path


def _state_root(root: Path) -> Path:
    return _owned_dir(root / STATE_DIRNAME)


def _state_layout(root: Path, project: str) -> Path:
    project_dir = _owned_dir(_state_root(root) / project)
    for name in ("cache", "tmp", "backups", "trash"):
        _owned_dir(project_dir / name)
    return project_dir


def _empty_state(project: str) -> dict[str, Any]:
    return {"schema": SCHEMA_VERSION, "project": project, "active": None, "backup": None, "last_transaction": None}


def _relative_list(value: Any, label: str) -> list[str]:
    if not isinstance(value, list) or any(not isinstance(x, str) for x in value):
        raise _err("invalid-state", f"{label} must be a list of paths")
    for item in value:
        _parts(item)
    if len(set(value)) != len(value):
        raise _err("invalid-state", f"{label} contains duplicates")
    return sorted(value)


def _validate_active(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise _err("invalid-state", "state active entry is invalid")
    version = value.get("version")
    try:
        _version_info(version)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise _err("invalid-state", f"state active version is invalid: {exc}") from exc
    stamp, tx = value.get("installed_at"), value.get("transaction")
    if isinstance(stamp, bool) or not isinstance(stamp, (int, float)) or not math.isfinite(float(stamp)):
        raise _err("invalid-state", "state active installed_at is invalid")
    if tx is not None and not isinstance(tx, str):
        raise _err("invalid-state", "state active transaction is invalid")
    dirs = _relative_list(value.get("dirs"), "active dirs")
    raw_created = value.get("created_dirs")
    # State written by earlier updater builds predates ownership tracking. It
    # conservatively treats package directories as updater-created.
    created_dirs = list(dirs) if raw_created is None else _relative_list(raw_created, "active created dirs")
    if not set(created_dirs).issubset(dirs):
        raise _err("invalid-state", "active created dirs must be a subset of active dirs")
    return {"version": version, "files": _relative_list(value.get("files"), "active files"),
            "dirs": dirs, "created_dirs": created_dirs,
            "installed_at": float(stamp), "transaction": tx}


def _owned_dirs(active: Mapping[str, Any] | None) -> set[str]:
    """Directories that the updater created for this active installation."""

    return set(active["created_dirs"]) if active else set()


def _validate_state(obj: Any, project: str) -> dict[str, Any]:
    if not isinstance(obj, Mapping) or obj.get("schema") != SCHEMA_VERSION or obj.get("project") != project:
        raise _err("invalid-state", "updater state has an unsupported schema or wrong project")
    backup, last = obj.get("backup"), obj.get("last_transaction")
    if backup is not None and (not isinstance(backup, Mapping) or not isinstance(backup.get("id"), str)):
        raise _err("invalid-state", "state backup entry is invalid")
    if last is not None and not isinstance(last, str):
        raise _err("invalid-state", "state last_transaction is invalid")
    return {"schema": SCHEMA_VERSION, "project": project, "active": _validate_active(obj.get("active")),
            "backup": dict(backup) if isinstance(backup, Mapping) else None, "last_transaction": last}


def _load_state(root: Path, project: str) -> dict[str, Any]:
    path = _state_dir(root, project) / "state.json"
    return _validate_state(_internal_json(path, "updater state"), project) if path.exists() else _empty_state(project)


def _save_state(root: Path, project: str, state: Mapping[str, Any]) -> None:
    _atomic_json(_state_dir(root, project) / "state.json", dict(state))


class _Lock:
    def __init__(self, path: Path, timeout: float = LOCK_TIMEOUT_SECONDS):
        self.path, self.timeout, self.file = path, timeout, None

    def __enter__(self) -> "_Lock":
        st = _lstat(self.path)
        if st is not None and (_is_link(st) or not stat.S_ISREG(st.st_mode)):
            raise _err("unsafe-state", "updater lock path is not a regular file")
        try:
            self.file = self.path.open("a+b")
            self.file.seek(0, os.SEEK_END)
            if self.file.tell() == 0:
                self.file.write(b"\0")
                self.file.flush()
            deadline = time.monotonic() + self.timeout
            while True:
                self.file.seek(0)
                try:
                    if os.name == "nt":
                        import msvcrt
                        msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(self.file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    return self
                except OSError as exc:
                    if time.monotonic() >= deadline:
                        raise _err("update-busy", "another update process holds the lock", "conflict") from exc
                    time.sleep(0.05)
        except UpdateError:
            self.__exit__(None, None, None)
            raise
        except OSError as exc:
            self.__exit__(None, None, None)
            raise _err("lock-failed", f"cannot lock updater state: {exc}") from exc

    def __exit__(self, *args: Any) -> None:
        file, self.file = self.file, None
        if file is None:
            return
        try:
            if os.name == "nt":
                import msvcrt
                file.seek(0)
                try:
                    msvcrt.locking(file.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
            else:
                import fcntl
                fcntl.flock(file.fileno(), fcntl.LOCK_UN)
        finally:
            file.close()


def _check_path(root: Path, rel: str, expect: str) -> os.stat_result | None:
    parts = _parts(rel)
    cursor = root
    leaf: os.stat_result | None = None
    for i, part in enumerate(parts):
        cursor = cursor / part
        st = _lstat(cursor)
        leaf = st
        if st is None:
            return None
        if _is_link(st):
            raise _err("unsafe-target", f"refusing to traverse or replace a link/reparse point: {cursor}")
        if i != len(parts) - 1 and not stat.S_ISDIR(st.st_mode):
            raise _err("target-conflict", f"parent is not a directory: {cursor}")
    if leaf is not None:
        if expect == "file" and not stat.S_ISREG(leaf.st_mode):
            raise _err("target-conflict", f"expected a regular file: {root.joinpath(*parts)}")
        if expect == "dir" and not stat.S_ISDIR(leaf.st_mode):
            raise _err("target-conflict", f"expected a directory: {root.joinpath(*parts)}")
    return leaf


def _remove_empty(root: Path, rels: Iterable[str]) -> None:
    for rel in sorted(set(rels), key=lambda s: (-s.count("/"), s)):
        try:
            root.joinpath(*_parts(rel)).rmdir()
        except OSError:
            pass


def _rmtree(path: Path, boundary: Path) -> None:
    try:
        parent, base = path.parent.resolve(), boundary.resolve()
        if path.is_symlink() or (parent != base and base not in parent.parents):
            return
        shutil.rmtree(path)
    except (OSError, RuntimeError):
        pass


# ---------------------------------------------------------------------------
# Crash-safe file transactions. Existing files are renamed into a same-volume
# backup, which also handles a running Windows executable image.


def _txid() -> str:
    return f"{time.time_ns()}-{os.getpid()}-{secrets.token_hex(5)}"


def _pending_file(root: Path, project: str) -> Path:
    return _state_dir(root, project) / "pending.json"


def _clear_pending(root: Path, project: str) -> None:
    try:
        _pending_file(root, project).unlink()
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise _err("state-write-failed", f"cannot clear transaction journal: {exc}") from exc


def _move(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    os.rename(source, destination)


def _trash(root: Path, project_dir: Path, txid: str, rel: str) -> None:
    source = root.joinpath(*_parts(rel))
    if not _exists(source):
        return
    dst = _owned_dir(_owned_dir(project_dir / "trash") / txid).joinpath(*_parts(rel))
    if _exists(dst):
        dst = dst.with_name(dst.name + "." + secrets.token_hex(4))
    try:
        _move(source, dst)
    except OSError as exc:
        raise _err("locked-file", f"cannot move {source} into updater trash: {exc}") from exc


def _backup_meta(project_dir: Path, txid: str) -> Path:
    return project_dir / "backups" / txid / "metadata.json"


def _load_backup_meta(project_dir: Path, txid: str) -> dict[str, Any]:
    obj = _internal_json(_backup_meta(project_dir, txid), "backup metadata")
    if not isinstance(obj, Mapping) or obj.get("schema") != SCHEMA_VERSION or obj.get("txid") != txid or not isinstance(obj.get("backup_files"), Mapping):
        raise _err("invalid-backup", "backup metadata is invalid")
    files: dict[str, str] = {}
    for rel, digest in obj["backup_files"].items():
        _parts(rel)
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise _err("invalid-backup", "backup hash table is invalid")
        files[rel] = digest
    missing = obj.get("missing_previous", [])
    if not isinstance(missing, list) or any(not isinstance(x, str) for x in missing):
        raise _err("invalid-backup", "backup missing-file list is invalid")
    for rel in missing:
        _parts(rel)
    return {"schema": SCHEMA_VERSION, "txid": txid, "project": obj.get("project"),
            "created_at": obj.get("created_at"), "previous_active": _validate_active(obj.get("previous_active")),
            "backup_files": files, "missing_previous": sorted(missing)}


def _cleanup_orphans(project_dir: Path, state: Mapping[str, Any]) -> None:
    ref = state.get("backup")
    ref_id = ref.get("id") if isinstance(ref, Mapping) else None
    for dirname in ("backups", "trash", "tmp"):
        parent = project_dir / dirname
        if not parent.is_dir():
            continue
        for child in parent.iterdir():
            if dirname == "backups" and child.name == ref_id:
                continue
            _rmtree(child, parent)


def _recover_upgrade(root: Path, project_dir: Path, pending: Mapping[str, Any], txid: str) -> None:
    backups, new_files, new_dirs = pending.get("backup_files"), pending.get("new_files"), pending.get("new_dirs")
    if not isinstance(backups, Mapping) or not isinstance(new_files, list) or not isinstance(new_dirs, list):
        raise _err("invalid-journal", "upgrade journal is incomplete")
    for rel in [*backups, *new_files, *new_dirs]:
        _parts(rel)
    backup_root = project_dir / "backups" / txid / "files"
    # First remove newly installed files. A backed-up old file is only new if
    # its copy actually reached the backup directory.
    for rel in sorted(set(new_files)):
        parts = _parts(rel)
        target = root.joinpath(*parts)
        if not _exists(target):
            continue
        if rel in backups and not _exists(backup_root.joinpath(*parts)):
            continue
        _trash(root, project_dir, txid + "-abort", rel)
    for rel in sorted(backups):
        parts = _parts(rel)
        source, target = backup_root.joinpath(*parts), root.joinpath(*parts)
        if _exists(source):
            if _exists(target):
                _trash(root, project_dir, txid + "-abort", rel)
            try:
                _move(source, target)
            except OSError as exc:
                raise _err("recovery-failed", f"cannot restore backup {rel}: {exc}") from exc
        elif not _exists(target):
            raise _err("recovery-failed", f"backup and target are both missing for {rel}")
    _remove_empty(root, new_dirs)


def _recover_rollback(root: Path, project: str, project_dir: Path, pending: Mapping[str, Any], txid: str) -> dict[str, Any]:
    backup_id, cur, backups, new_dirs, target = (
        pending.get("backup_id"), pending.get("current_files"), pending.get("backup_files"),
        pending.get("new_dirs"), pending.get("target_state"))
    if not isinstance(backup_id, str) or not isinstance(cur, list) or not isinstance(backups, Mapping) or not isinstance(new_dirs, list) or not isinstance(target, Mapping):
        raise _err("invalid-journal", "rollback journal is incomplete")
    current_dirs = pending.get("current_owned_dirs", [])
    if not isinstance(current_dirs, list) or any(not isinstance(item, str) for item in current_dirs):
        raise _err("invalid-journal", "rollback journal directory ownership is invalid")
    for rel in [*cur, *backups, *new_dirs, *current_dirs]:
        _parts(rel)
    backup_root = project_dir / "backups" / backup_id / "files"
    for rel in sorted(new_dirs, key=lambda s: (s.count("/"), s)):
        path = root.joinpath(*_parts(rel))
        st = _lstat(path)
        if st is None:
            try:
                path.mkdir()
            except OSError as exc:
                raise _err("recovery-failed", f"cannot recreate directory {rel}: {exc}") from exc
        elif _is_link(st) or not stat.S_ISDIR(st.st_mode):
            raise _err("recovery-failed", f"cannot recreate directory {rel}: another object is present")
    # A backup source that is already gone means a previous recovery pass
    # restored that old file. Leave it in place.
    for rel in sorted(set(cur)):
        parts = _parts(rel)
        if _exists(root.joinpath(*parts)) and not (rel in backups and not _exists(backup_root.joinpath(*parts))):
            _trash(root, project_dir, txid, rel)
    for rel in sorted(backups):
        parts = _parts(rel)
        source, dest = backup_root.joinpath(*parts), root.joinpath(*parts)
        if _exists(source):
            if _exists(dest):
                _trash(root, project_dir, txid, rel)
            try:
                _move(source, dest)
            except OSError as exc:
                raise _err("recovery-failed", f"cannot restore backup {rel}: {exc}") from exc
        elif not _exists(dest):
            raise _err("recovery-failed", f"backup and restored target are both missing for {rel}")
    active = _validate_active(target.get("active"))
    # Only directories created by the updater for the outgoing version are
    # candidates. rmdir removes a directory only when it is finally empty, so
    # nonempty user directories and their contents survive untouched.
    _remove_empty(root, set(current_dirs) - _owned_dirs(active))
    new_state = {"schema": SCHEMA_VERSION, "project": project,
                 "active": active, "backup": None, "last_transaction": txid}
    _save_state(root, project, new_state)
    return new_state


def _recover_pending(root: Path, project: str, project_dir: Path, state: dict[str, Any]) -> dict[str, Any]:
    path = _pending_file(root, project)
    if not path.exists():
        return state
    pending = _internal_json(path, "transaction journal")
    if not isinstance(pending, Mapping) or pending.get("schema") != SCHEMA_VERSION or pending.get("project") != project:
        raise _err("invalid-journal", "transaction journal is invalid; refusing changes")
    txid = pending.get("txid")
    if not isinstance(txid, str) or not re.fullmatch(r"[0-9a-f-]+", txid):
        raise _err("invalid-journal", "transaction id is invalid")
    if state.get("last_transaction") == txid:
        if pending.get("operation") == "rollback":
            current_dirs = pending.get("current_owned_dirs", [])
            if isinstance(current_dirs, list) and all(isinstance(item, str) for item in current_dirs):
                target_dirs = _owned_dirs(state.get("active"))
                _remove_empty(root, set(current_dirs) - target_dirs)
        _clear_pending(root, project)
        _cleanup_orphans(project_dir, state)
        return state
    if pending.get("operation") == "upgrade":
        _recover_upgrade(root, project_dir, pending, txid)
        _clear_pending(root, project)
        _cleanup_orphans(project_dir, state)
        return state
    if pending.get("operation") == "rollback":
        state = _recover_rollback(root, project, project_dir, pending, txid)
        _clear_pending(root, project)
        _cleanup_orphans(project_dir, state)
        return state
    raise _err("invalid-journal", "unknown transaction operation")


def _preflight_upgrade(root: Path, extracted: ExtractedPackage, previous: Mapping[str, Any] | None) -> tuple[dict[str, str], list[str], list[str]]:
    new_dirs: list[str] = []
    for rel in extracted.dirs:
        if _check_path(root, rel, "dir") is None:
            new_dirs.append(rel)
    for rel in extracted.files:
        _check_path(root, rel, "file")
    old_files = set(previous["files"]) if previous else set()
    backups: dict[str, str] = {}
    missing: list[str] = []
    for rel in sorted(set(extracted.files) | old_files):
        if _check_path(root, rel, "file") is not None:
            backups[rel] = _sha256_file(root.joinpath(*_parts(rel)))
        elif rel in old_files:
            missing.append(rel)
    new_dirs.sort(key=lambda s: (s.count("/"), s))
    return backups, sorted(missing), new_dirs


def _commit_upgrade(root: Path, project: str, project_dir: Path, state: dict[str, Any],
                    extracted: ExtractedPackage, selection: Selection, now: float, txid: str) -> dict[str, Any]:
    previous = state.get("active")
    backups, missing, new_dirs = _preflight_upgrade(root, extracted, previous)
    backup_dir = _owned_dir(project_dir / "backups" / txid)
    backup_root = backup_dir / "files"
    _atomic_json(_backup_meta(project_dir, txid), {
        "schema": SCHEMA_VERSION, "txid": txid, "project": project, "created_at": now,
        "previous_active": previous, "backup_files": backups, "missing_previous": missing})
    pending = {"schema": SCHEMA_VERSION, "operation": "upgrade", "project": project, "txid": txid,
               "backup_files": backups, "new_files": list(extracted.files), "new_dirs": new_dirs}
    _atomic_json(_pending_file(root, project), pending)
    try:
        # Phase 1: old files leave their final names by rename. This succeeds
        # for a running Windows exe, which keeps executing from the backup.
        for rel in sorted(backups):
            parts = _parts(rel)
            _move(root.joinpath(*parts), backup_root.joinpath(*parts))
        for rel in new_dirs:
            target = root.joinpath(*_parts(rel))
            try:
                target.mkdir()
            except FileExistsError:
                st = _lstat(target)
                if st is None or _is_link(st) or not stat.S_ISDIR(st.st_mode):
                    raise _err("target-conflict", f"cannot create directory {rel}")
        payload_root = project_dir / "tmp" / txid / "payload"
        for rel in extracted.files:
            parts = _parts(rel)
            target = root.joinpath(*parts)
            if _exists(target):
                raise _err("target-conflict", f"target appeared during update: {rel}")
            try:
                _move(payload_root.joinpath(*parts), target)
            except OSError as exc:
                raise _err("install-failed", f"cannot install {rel}: {exc}") from exc
        previous_owned = _owned_dirs(previous)
        created_dirs = sorted((previous_owned | set(new_dirs)) & set(extracted.dirs))
        active = {"version": selection.version, "files": list(extracted.files),
                  "dirs": list(extracted.dirs), "created_dirs": created_dirs,
                  "installed_at": now, "transaction": txid}
        new_state = {"schema": SCHEMA_VERSION, "project": project, "active": active,
                     "backup": {"id": txid, "previous_active": previous}, "last_transaction": txid}
        _save_state(root, project, new_state)
    except BaseException as exc:
        try:
            committed = False
            try:
                committed = _load_state(root, project).get("last_transaction") == txid
            except UpdateError:
                pass
            if committed:
                _clear_pending(root, project)
            else:
                _recover_upgrade(root, project_dir, pending, txid)
                _clear_pending(root, project)
                _rmtree(backup_dir, project_dir / "backups")
        except BaseException as recovery_exc:
            raise _err("recovery-failed", f"update failed and recovery also failed ({recovery_exc}); journal retained") from exc
        if isinstance(exc, UpdateError):
            raise
        if isinstance(exc, OSError):
            raise _err("install-failed", f"filesystem update failed: {exc}") from exc
        raise
    _clear_pending(root, project)
    old = state.get("backup")
    if isinstance(old, Mapping) and isinstance(old.get("id"), str) and old["id"] != txid:
        _rmtree(project_dir / "backups" / old["id"], project_dir / "backups")
    _remove_empty(root, previous_owned - set(extracted.dirs))
    _cleanup_orphans(project_dir, new_state)
    return new_state


def _execute_upgrade(root: Path, project: str, policy: Policy, manifest: VerifiedManifest,
                     selection: Selection, now: float) -> dict[str, Any]:
    project_dir = _state_layout(root, project)
    with _Lock(_state_root(root) / f"{project}.lock"):
        state = _recover_pending(root, project, project_dir, _load_state(root, project))
        active = state.get("active")
        if active and compare_versions(active["version"], selection.version) >= 0:
            return {"ok": True, "action": "upgrade", "status": "up-to-date", "project": project,
                    "from": active["version"], "to": active["version"], "latest": selection.version, "changed": False}
        txid = _txid()
        transaction = _owned_dir(project_dir / "tmp" / txid)
        try:
            _download_package(policy.manifest, selection, transaction / "package.zip")
            try:
                extracted = extract_package(transaction / "package.zip", transaction / "payload")
            except OSError as exc:
                raise _err("extract-failed", f"cannot create extraction directory: {exc}") from exc
            new_state = _commit_upgrade(root, project, project_dir, state, extracted, selection, now, txid)
        finally:
            _rmtree(transaction, project_dir / "tmp")
        return {"ok": True, "action": "upgrade", "status": "updated", "project": project,
                "from": active["version"] if active else None, "to": selection.version,
                "latest": selection.version, "changed": True, "files": len(extracted.files),
                "backup": txid, "manifestSha256": manifest.sha256,
                "packageSha256": selection.package_sha256, "state": new_state}


def _rollback_pending(root: Path, project: str, project_dir: Path, state: Mapping[str, Any], now: float) -> dict[str, Any]:
    active, backup = state.get("active"), state.get("backup")
    if active is None or backup is None:
        raise _err("rollback-unavailable", "no previous installed version is available to restore", "conflict")
    backup_id = backup.get("id")
    if not isinstance(backup_id, str):
        raise _err("invalid-backup", "backup id is invalid")
    meta = _load_backup_meta(project_dir, backup_id)
    if meta.get("project") != project:
        raise _err("invalid-backup", "backup belongs to another project")
    backups: Mapping[str, str] = meta["backup_files"]
    backup_root = project_dir / "backups" / backup_id / "files"
    for rel, expected in backups.items():
        path = backup_root.joinpath(*_parts(rel))
        st = _lstat(path)
        if st is None or _is_link(st) or not stat.S_ISREG(st.st_mode):
            raise _err("invalid-backup", f"backup file is missing or unsafe: {rel}")
        if not hmac.compare_digest(_sha256_file(path), expected):
            raise _err("invalid-backup", f"backup integrity check failed: {rel}")
    for rel in active["files"]:
        _check_path(root, rel, "file")
    previous = meta.get("previous_active")
    required: set[str] = set(previous["dirs"]) if previous is not None else set()
    for rel in backups:
        parts = _parts(rel)
        for depth in range(1, len(parts)):
            required.add("/".join(parts[:depth]))
    new_dirs = []
    for rel in sorted(required, key=lambda s: (s.count("/"), s)):
        if _check_path(root, rel, "dir") is None:
            new_dirs.append(rel)
    if previous is not None:
        missing = set(meta["missing_previous"])
        after = {"version": previous["version"], "files": [f for f in previous["files"] if f not in missing],
                 "dirs": list(previous["dirs"]), "created_dirs": list(previous["created_dirs"]),
                 "installed_at": now, "transaction": None}
    else:
        after = None
    txid = _txid()
    return {"schema": SCHEMA_VERSION, "operation": "rollback", "project": project, "txid": txid,
            "backup_id": backup_id, "current_files": active["files"], "current_owned_dirs": sorted(_owned_dirs(active)),
            "backup_files": dict(backups),
            "new_dirs": new_dirs, "target_state": {"active": after}}


def perform_rollback(root: Path, project: str, now: float | None = None) -> dict[str, Any]:
    project = normalize_project(project)
    _ensure_not_protected(root)
    stamp = float(time.time() if now is None else now)
    project_dir = _state_layout(root, project)
    with _Lock(_state_root(root) / f"{project}.lock"):
        state = _recover_pending(root, project, project_dir, _load_state(root, project))
        pending = _rollback_pending(root, project, project_dir, state, stamp)
        txid = pending["txid"]
        _atomic_json(_pending_file(root, project), pending)
        try:
            new_state = _recover_pending(root, project, project_dir, state)
        except BaseException as first:
            try:
                current = _load_state(root, project)
                new_state = _recover_pending(root, project, project_dir, current)
            except BaseException as second:
                raise _err("recovery-failed", f"rollback failed and recovery did not finish ({second}); journal retained") from first
            if isinstance(first, (KeyboardInterrupt, SystemExit)):
                raise
        from_version = state["active"]["version"]
        return {"ok": True, "action": "rollback", "status": "rolled-back", "project": project,
                "from": from_version, "to": new_state["active"]["version"] if new_state.get("active") else None,
                "changed": True, "transaction": txid, "state": new_state}


# ---------------------------------------------------------------------------
# Automatic checks: cached for 24 hours, re-verified on every cache hit.


def _cache_file(root: Path, project: str) -> Path:
    return _state_dir(root, project) / "cache" / "check.json"


def _read_cache(root: Path, policy: Policy, now: float) -> VerifiedManifest | None:
    path = _cache_file(root, policy.project)
    if not path.exists():
        return None
    try:
        obj = _internal_json(path, "update cache")
        if not isinstance(obj, Mapping) or obj.get("schema") != SCHEMA_VERSION or obj.get("project") != policy.project:
            return None
        if obj.get("fingerprint") != _policy_fingerprint(policy):
            return None
        checked = obj.get("checked_at")
        if isinstance(checked, bool) or not isinstance(checked, (int, float)) or not math.isfinite(float(checked)):
            return None
        age = now - float(checked)
        if age < 0 or age >= CACHE_TTL_SECONDS:
            return None
        raw = base64.b64decode(str(obj.get("manifest_base64", "")).encode("ascii"), validate=True)
        return verify_manifest(raw, policy, policy.project)
    except (UpdateError, ValueError, TypeError, UnicodeEncodeError, binascii.Error, OSError):
        return None


def _write_cache(root: Path, policy: Policy, manifest: VerifiedManifest, now: float) -> None:
    _state_layout(root, policy.project)
    _atomic_json(_cache_file(root, policy.project), {
        "schema": SCHEMA_VERSION, "project": policy.project,
        "fingerprint": _policy_fingerprint(policy), "checked_at": now,
        "manifest_sha256": manifest.sha256,
        "manifest_base64": base64.b64encode(manifest.raw).decode("ascii")})


def _effective_version(caller: str, state: Mapping[str, Any] | None) -> str:
    active = state.get("active") if isinstance(state, Mapping) else None
    return active["version"] if active and compare_versions(active["version"], caller) > 0 else caller


def _fresh_verified(policy: Policy, root: Path) -> VerifiedManifest:
    raw = load_manifest_bytes(policy)
    return verify_manifest(raw, policy, policy.project)


def _check_result(root: Path, project: str, current: str, manifest: VerifiedManifest) -> dict[str, Any]:
    state = _load_state(root, project)
    effective = _effective_version(current, state)
    selection = latest_release(manifest)
    available = selection is not None and compare_versions(selection.version, effective) > 0
    return {"ok": True, "action": "check", "status": "update-available" if available else "up-to-date",
            "project": project, "current": effective, "latest": selection.version if selection else None,
            "available": available, "manifestSha256": manifest.sha256,
            "packageSha256": selection.package_sha256 if selection else None}


def check_for_update(root: Path, project: str, current_version: str, *, environ: Mapping[str, str] | None = None) -> dict[str, Any]:
    project = normalize_project(project)
    _validate_version(current_version)
    policy = resolve_policy(root, project, os.environ if environ is None else environ)
    return _check_result(root, project, current_version, _fresh_verified(policy, root))


def upgrade(root: Path, project: str, current_version: str, *, confirmed: bool = False,
            environ: Mapping[str, str] | None = None, now: float | None = None,
            prompt: Callable[[str], bool] | None = None) -> dict[str, Any]:
    project = normalize_project(project)
    _validate_version(current_version)
    _ensure_not_protected(root)
    env = os.environ if environ is None else environ
    stamp = float(time.time() if now is None else now)
    policy = resolve_policy(root, project, env)
    manifest = _fresh_verified(policy, root)
    state = _load_state(root, project)
    effective = _effective_version(current_version, state)
    selection = latest_release(manifest)
    if selection is None or compare_versions(selection.version, effective) <= 0:
        return {"ok": True, "action": "upgrade", "status": "up-to-date", "project": project,
                "from": effective, "to": effective, "latest": selection.version if selection else None,
                "changed": False, "manifestSha256": manifest.sha256}
    if not confirmed:
        summary = f"Upgrade {project} {effective} -> {selection.version}? [y/N] "
        if prompt is None or not prompt(summary):
            raise _err("confirmation-required", f"upgrade {project} {effective} -> {selection.version} requires --yes or interactive confirmation", "conflict")
    result = _execute_upgrade(root, project, policy, manifest, selection, stamp)
    if result.get("from") is None and result.get("status") == "updated":
        result["from"] = effective
    return result


def _interactive(stdin: Any, stderr: Any) -> bool:
    try:
        return bool(stdin.isatty() and stderr.isatty())
    except (AttributeError, ValueError, OSError):
        return False


def _stderr_interactive(stderr: Any) -> bool:
    """Automatic mode only needs the reminder stream to be a terminal.

    Launchers such as the Adobe CLI redirect the child's stdin/stdout while
    leaving stderr attached to the user's console. The launcher checks its own
    stdin/stderr and invokes --auto only for an interactive command.
    """
    try:
        return bool(stderr.isatty())
    except (AttributeError, ValueError, OSError):
        return False


def _auto_message(stderr: Any, json_mode: bool, payload: Mapping[str, Any], text: str) -> None:
    if json_mode:
        stderr.write(json.dumps(dict(payload), ensure_ascii=True, sort_keys=True) + "\n")
    else:
        stderr.write("creative-update: " + text + "\n")
    try:
        stderr.flush()
    except (AttributeError, OSError):
        pass


def maybe_auto_update(project: str, current_version: str, *, interactive: bool | None = None,
                      environ: Mapping[str, str] | None = None, root: Path | None = None,
                      stderr: Any | None = None, now: float | None = None,
                      json_mode: bool = False) -> dict[str, Any]:
    """Quiet opt-in hook for an application's interactive startup path.

    It performs no I/O unless the project env var is configured and the caller
    is interactive. stdout is never written. Failures become stderr reminders
    and do not raise into the host CLI.
    """
    env = os.environ if environ is None else environ
    error_stream = sys.stderr if stderr is None else stderr
    is_interactive = _stderr_interactive(error_stream) if interactive is None else bool(interactive)
    try:
        project = normalize_project(project)
        _validate_version(current_version)
        setting, _ = _environment_setting(project, env)
        active = setting in {"on", "source"}
    except UpdateError as exc:
        payload = {"ok": False, "action": "auto", "status": "warning", "project": str(project),
                   "error": exc.error, "message": exc.message, "changed": False}
        if is_interactive:
            _auto_message(error_stream, json_mode, payload, f"update skipped: {exc.message}")
        return payload
    if not active or not is_interactive:
        return {"ok": True, "action": "auto", "status": "disabled", "changed": False}
    install_root = (Path(__file__).resolve().parent if root is None else root).resolve()
    stamp = float(time.time() if now is None else now)
    try:
        _ensure_not_protected(install_root)
        policy = resolve_policy(install_root, project, env)
        manifest = _read_cache(install_root, policy, stamp)
        cache_hit = manifest is not None
        if manifest is None:
            raw = load_manifest_bytes(policy)
            manifest = verify_manifest(raw, policy, project)
            _write_cache(install_root, policy, manifest, stamp)
        state = _load_state(install_root, project)
        effective = _effective_version(current_version, state)
        selection = latest_release(manifest)
        if selection is None or compare_versions(selection.version, effective) <= 0:
            return {"ok": True, "action": "auto", "status": "up-to-date", "project": project,
                    "current": effective, "latest": selection.version if selection else None,
                    "cached": cache_hit, "changed": False}
        result = _execute_upgrade(install_root, project, policy, manifest, selection, stamp)
        if result.get("status") == "updated":
            message = f"{project} automatically updated {effective} -> {selection.version}"
            payload = {"ok": True, "action": "auto", "status": "updated", "project": project,
                       "from": effective, "to": selection.version, "cached": cache_hit, "changed": True}
            _auto_message(error_stream, json_mode, payload, message)
            return payload
        return {"ok": True, "action": "auto", "status": "up-to-date", "project": project,
                "current": effective, "latest": selection.version, "cached": cache_hit, "changed": False}
    except UpdateError as exc:
        payload = {"ok": False, "action": "auto", "status": "warning", "project": project,
                   "error": exc.error, "message": exc.message, "changed": False}
        _auto_message(error_stream, json_mode, payload, f"{project} update skipped: {exc.message}")
        return payload
    except Exception as exc:  # A host command must still run if update checking fails.
        payload = {"ok": False, "action": "auto", "status": "warning", "project": project,
                   "error": "unexpected-error", "message": str(exc), "changed": False}
        _auto_message(error_stream, json_mode, payload, f"{project} update skipped: {exc}")
        return payload


# ---------------------------------------------------------------------------
# Command line interface.


def _emit(stdout: Any, json_mode: bool, result: Mapping[str, Any], human: str) -> None:
    if json_mode:
        stdout.write(json.dumps(dict(result), ensure_ascii=True, sort_keys=True) + "\n")
    else:
        stdout.write(human + "\n")
    stdout.flush()


def _human_result(result: Mapping[str, Any]) -> str:
    action, status, project = result.get("action"), result.get("status"), result.get("project")
    if action == "upgrade" and status == "updated":
        return f"{project}: updated {result.get('from')} -> {result.get('to')} ({result.get('files')} files; backup {result.get('backup')})"
    if action == "upgrade":
        latest = result.get("latest")
        return f"{project}: {result.get('current', result.get('from'))} is up to date" + (f" (latest {latest})" if latest else " (no stable release)")
    if action == "check":
        if status == "update-available":
            return f"{project}: update available {result.get('current')} -> {result.get('latest')}"
        return f"{project}: up to date ({result.get('current')})"
    if action == "rollback":
        return f"{project}: rolled back {result.get('from')} -> {result.get('to') or 'uninstalled'}"
    return f"{project}: {status}"


def _prompt(error_stream: Any, stdin: Any, message: str) -> bool:
    error_stream.write(message)
    error_stream.flush()
    answer = stdin.readline()
    return answer.strip().lower() in {"y", "yes"}


def run_cli(argv: Sequence[str] | None = None, *, root: Path | None = None,
            environ: Mapping[str, str] | None = None, stdin: Any | None = None,
            stdout: Any | None = None, stderr: Any | None = None,
            now: float | None = None, interactive: bool | None = None) -> int:
    parser = argparse.ArgumentParser(prog="creative_update.py", description="Verify and transactionally update a deployed CLI installation.")
    parser.add_argument("project", metavar="PROJECT", help="project id, for example adobe, iedt or dji")
    parser.add_argument("version", metavar="VERSION", help="currently running semantic version, for example 1.0.0")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--check", action="store_true", help="verify feed and report an available update; do not install")
    modes.add_argument("--rollback", action="store_true", help="restore the previous installation from verified backup")
    modes.add_argument("--auto", action="store_true", help="interactive, env-gated, stderr-only automatic update")
    parser.add_argument("--json", action="store_true", help="emit one JSON object (auto mode writes only to stderr)")
    parser.add_argument("--yes", action="store_true", help="confirm upgrade or rollback without prompting")
    args = parser.parse_args(list(argv) if argv is not None else None)

    in_stream = sys.stdin if stdin is None else stdin
    out_stream = sys.stdout if stdout is None else stdout
    err_stream = sys.stderr if stderr is None else stderr
    env = os.environ if environ is None else environ
    install_root = (Path(__file__).resolve().parent if root is None else Path(root)).resolve()
    stamp = float(time.time() if now is None else now)
    project = ""
    try:
        if args.auto:
            # The library re-checks env and interactivity and never raises.
            maybe_auto_update(args.project, args.version, interactive=interactive, environ=env,
                              root=install_root, stderr=err_stream, now=stamp, json_mode=args.json)
            return EXIT_OK
        project = normalize_project(args.project)
        _validate_version(args.version)
        if args.check:
            result = check_for_update(install_root, project, args.version, environ=env)
            _emit(out_stream, args.json, result, _human_result(result))
            return EXIT_OK
        if args.rollback:
            is_tty = _interactive(in_stream, err_stream) if interactive is None else bool(interactive)
            if not args.yes:
                state = _validate_state(_load_state(install_root, project), project)
                active, backup = state.get("active"), state.get("backup")
                if active is None or backup is None:
                    raise _err("rollback-unavailable", "no previous installed version is available to restore", "conflict")
                if not is_tty:
                    raise _err("confirmation-required", "rollback requires --yes or interactive confirmation", "conflict")
                previous = backup.get("previous_active")
                target = previous.get("version") if isinstance(previous, Mapping) else "uninstalled state"
                if not _prompt(err_stream, in_stream, f"Roll back {project} {active['version']} -> {target}? [y/N] "):
                    raise _err("cancelled", "rollback cancelled", "conflict")
            result = perform_rollback(install_root, project, now=stamp)
            _emit(out_stream, args.json, result, _human_result(result))
            return EXIT_OK

        is_tty = _interactive(in_stream, err_stream) if interactive is None else bool(interactive)
        prompt_fn = (lambda message: _prompt(err_stream, in_stream, message)) if is_tty else None
        result = upgrade(install_root, project, args.version, confirmed=args.yes, environ=env,
                         now=stamp, prompt=prompt_fn)
        _emit(out_stream, args.json, result, _human_result(result))
        return EXIT_OK
    except UpdateError as exc:
        if args.json:
            err_stream.write(json.dumps({"ok": False, "action": "auto" if args.auto else ("check" if args.check else ("rollback" if args.rollback else "upgrade")),
                                         "project": project or args.project, "error": exc.error, "message": exc.message}, ensure_ascii=True, sort_keys=True) + "\n")
        else:
            err_stream.write(f"creative_update: {exc.error}: {exc.message}\n")
        err_stream.flush()
        return EXIT_OK if args.auto else exc.exit_code
    except KeyboardInterrupt:
        err_stream.write("creative_update: interrupted\n")
        err_stream.flush()
        return 130


def main(argv: Sequence[str] | None = None) -> int:
    return run_cli(argv)


if __name__ == "__main__":
    sys.exit(main())
