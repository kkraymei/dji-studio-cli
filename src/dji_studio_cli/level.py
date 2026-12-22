"""Where "level" and "straight ahead" are in a handheld 360 panorama, over time.

DJI Studio's equirectangular export of handheld footage is not level (up to
about 10 degrees off, changing as the camera moves) and turns with the camera.
This module measures both from the picture alone, so a view can be given in
scene directions instead. Nothing is written.

1. **Track.** Each frame is aligned to a reference frame on the sphere (three
   rotation angles, robust photometric least squares, coarse to fine). A full
   panorama keeps its reference in view whatever the camera does, so one
   reference serves until the scene itself changes and drift stays small.
2. **Vertical.** Edges of upright things (posts, walls, fences) lie on great
   circles through the zenith, so their gradients are all perpendicular to it.
   Edges of several seconds are turned into the scene's frame with the track
   and vote for one common direction.

Conventions match :mod:`effects`: x right, y down, z ahead (panorama centre).
A correction is the rotation from the levelled scene to the panorama.
"""
from __future__ import annotations

import math
import subprocess
import time
from pathlib import Path

from . import analysis, ffstage
from .errors import CliError, EXIT_TIMEOUT, EXIT_VALIDATION

LEVEL_KEYS = {"horizon", "heading", "ranges"}
WIDTH, HEIGHT = 1920, 960     # analysis size
TRACK_HZ = 20                 # orientation samples per second, to the nearest whole frame step
FAST_DEG = 1.5                # turning more than this between samples: every frame is aligned
EDGE_HZ = 2                   # of those, how many also give edges
KNOT_S, WINDOW_S = 2.0, 4.0   # spacing and Gaussian sigma of the vertical estimates
HOLDER_DEG = 130              # the person holding the camera is behind this azimuth
MIN_TRACK = 0.5               # correlation below which a frame no longer matches its reference
NUMPY_HINT = "reframe.level and analyze --level need numpy: run '.venv\\Scripts\\python.exe -m pip install numpy'"
MAX_UNCERTAIN = 3.0           # degrees; a vertical less certain than this is not used
MIN_AGREEING = 0.17           # share of edges on the vertical: 0.23 and up in real footage, 0.13 at most in noise


def normalize(where: str, value) -> dict | None:
    """Validate ``reframe.level``; ``True`` means both corrections, everywhere."""
    if value is None or value is False:
        return None
    if value is True:
        value = {}
    ffstage.check_keys(where, value, LEVEL_KEYS)
    result = {}
    for key in ("horizon", "heading"):
        result[key] = value.get(key, True)
        if not isinstance(result[key], bool):
            raise ffstage.spec_error(f"{where}.{key} must be true or false")
    if not (result["horizon"] or result["heading"]):
        raise ffstage.spec_error(f"{where} corrects nothing: set horizon, heading or both")
    ranges = value.get("ranges")
    if ranges is not None:
        if not isinstance(ranges, list) or not ranges:
            raise ffstage.spec_error(f"{where}.ranges must list [start, end] pairs in seconds")
        checked, last = [], 0.0
        for i, pair in enumerate(ranges, 1):
            if not isinstance(pair, list) or len(pair) != 2:
                raise ffstage.spec_error(f"{where}.ranges[{i}] must be [start, end] in seconds")
            start, end = (ffstage.number(f"{where}.ranges[{i}]", v, 0, 86400) for v in pair)
            if start is None or end is None or start < last or end <= start:
                raise ffstage.spec_error(f"{where}.ranges must be increasing and must not overlap")
            checked.append([start, end])
            last = end
        ranges = checked
    result["ranges"] = ranges
    return result


def numpy_available() -> bool:
    try:
        import numpy  # noqa: F401
    except ImportError:
        return False
    return True


def _numpy():
    try:
        import numpy
    except ImportError as exc:
        raise CliError(EXIT_VALIDATION, "numpy_missing", NUMPY_HINT) from exc
    return numpy


# --- small rotations --------------------------------------------------------------

def _exp(np, w):
    angle = float(np.linalg.norm(w))
    k = np.array([[0, -w[2], w[1]], [w[2], 0, -w[0]], [-w[1], w[0], 0]], float)
    if angle < 1e-9:
        return np.eye(3) + k
    return np.eye(3) + math.sin(angle) / angle * k + (1 - math.cos(angle)) / angle ** 2 * k @ k


def _orthonormal(np, m):
    u, _s, vt = np.linalg.svd(m)
    return u @ np.diag([1, 1, np.linalg.det(u @ vt)]) @ vt


def _tilt(np, up):
    """The rotation without heading change that takes straight up (0, -1, 0) to ``up``."""
    a = np.array([0.0, -1.0, 0.0])
    axis = np.cross(a, up)
    s, c = float(np.linalg.norm(axis)), float(a @ up)
    return np.eye(3) if s < 1e-12 else _exp(np, axis / s * math.atan2(s, c))


# --- picture on the sphere --------------------------------------------------------

def _blur(b):
    """Binomial 5x5 blur of a band; columns wrap around."""
    import numpy as np
    b = np.concatenate([b[:1], b[:1], b, b[-1:], b[-1:]])
    b = np.concatenate([b[:, -2:], b, b[:, :2]], 1)
    b = (b[:-4] + b[4:] + 4 * (b[1:-3] + b[3:-1]) + 6 * b[2:-2]) / 16
    return (b[:, :-4] + b[:, 4:] + 4 * (b[:, 1:-3] + b[:, 3:-1]) + 6 * b[:, 2:-2]) / 16


def _slopes(b):
    """Differences to the right and upwards whose ratio gives an edge's true angle.

    Matched 5-tap derivative and smoothing filters (Farid and Simoncelli).
    Plain differences flatten sharp edges and overstate their tilt by 4 percent.
    """
    import numpy as np
    b = np.concatenate([b[:1], b[:1], b, b[-1:], b[-1:]])
    b = np.concatenate([b[:, -2:], b, b[:, :2]], 1)
    p0, p1, p2, d1, d2 = 0.426375, 0.249153, 0.037659, 0.276691, 0.109604
    flat = p0 * b[2:-2] + p1 * (b[1:-3] + b[3:-1]) + p2 * (b[:-4] + b[4:])
    right = d1 * (flat[:, 3:-1] - flat[:, 1:-3]) + d2 * (flat[:, 4:] - flat[:, :-4])
    rise = d1 * (b[1:-3] - b[3:-1]) + d2 * (b[:-4] - b[4:])
    up = p0 * rise[:, 2:-2] + p1 * (rise[:, 1:-3] + rise[:, 3:-1]) + p2 * (rise[:, :-4] + rise[:, 4:])
    return right, up


class _Grid:
    """Directions and tangents of the pixels between two elevations, at one picture size."""

    def __init__(self, np, width, low, high):
        self.np, self.width, self.height = np, width, width // 2
        self.r0, self.r1 = (int(self.height * (0.5 - e / 180)) for e in (high, low))
        lon = ((np.arange(width) + 0.5) / width - 0.5) * 2 * np.pi
        lat = (0.5 - (np.arange(self.r0, self.r1) + 0.5) / self.height) * np.pi
        la, lo = np.meshgrid(lat, lon, indexing="ij")
        self.cos_lat = np.cos(la).astype(np.float32)
        self.trig = [x.ravel().astype(np.float32) for x in (np.sin(lo), np.cos(lo), np.sin(la), np.cos(la))]
        self.front = (np.abs(lo) < math.radians(HOLDER_DEG)).ravel()
        self.sector = ((lo + np.pi) / (2 * np.pi) * 36).astype(int).ravel()

    def gradient(self, band):
        """Brightness change per radian to the east and to the north."""
        np = self.np
        east, north = np.zeros_like(band), np.zeros_like(band)
        east = (np.roll(band, -1, 1) - np.roll(band, 1, 1)) / self.cos_lat
        north[1:-1] = band[:-2] - band[2:]
        scale = self.width / (4 * np.pi)
        return east.ravel() * scale, north.ravel() * scale

    def directions(self, i):
        sl, cl, sa, ca = (x[i] for x in self.trig)
        return self.np.stack([sl * ca, -sa, cl * ca], -1)

    def tangent(self, i, east, north):
        """3-D gradient vectors from their east and north parts."""
        sl, cl, sa, ca = (x[i] for x in self.trig)
        return self.np.stack([east * cl - north * sl * sa, -north * ca, -east * sl - north * cl * sa], -1)


class _Tracker:
    """Rotation of each frame relative to a reference frame."""

    def __init__(self, np):
        self.np = np
        self.grids = [_Grid(np, width, -40, 50) for width in (480, 960)]
        self.points = [3000, 9000]

    def pyramid(self, frame):
        np = self.np
        f = frame.astype(np.float32)
        half = (f[::2, ::2] + f[1::2, ::2] + f[::2, 1::2] + f[1::2, 1::2]) / 4
        half = _blur(half)
        quarter = (half[::2, ::2] + half[1::2, ::2] + half[::2, 1::2] + half[1::2, 1::2]) / 4
        return [_blur(quarter), half]

    def reference(self, pyramid):
        """Evenly spread high-gradient pixels with their direction, value and Jacobian."""
        np, levels = self.np, []
        for grid, wanted, picture in zip(self.grids, self.points, pyramid):
            band = picture[grid.r0:grid.r1]
            east, north = grid.gradient(band)
            strength = np.hypot(east, north) * grid.front
            chosen = []
            for sector in range(36):  # the strongest pixels of every 10 degrees of azimuth
                i = np.flatnonzero((grid.sector == sector) & (strength > 0))
                n = wanted // 26
                chosen.append(i if len(i) <= n else i[np.argpartition(strength[i], -n)[-n:]])
            i = np.concatenate(chosen)
            d = grid.directions(i)
            jacobian = np.cross(d, grid.tangent(i, east[i], north[i])).astype(np.float64)
            levels.append((d.astype(np.float64), band.ravel()[i], jacobian))
        return levels

    def turns(self, before, now, count=3):
        """Likely heading changes between two frames, all round: for a camera swung too fast to follow."""
        np, rows = self.np, slice(80, 160)  # the 480 px wide pictures, 30 degrees either side of level
        a, b = (np.clip(p[0][rows] - np.roll(p[0][rows], 1, 1), -20, 20) for p in (before, now))
        match = np.fft.irfft((np.conj(np.fft.rfft(a, axis=1)) * np.fft.rfft(b, axis=1)).sum(0), n=a.shape[1])
        found = []
        for _ in range(count):
            shift = int(match.argmax())
            found.append(_exp(np, np.array([0.0, 2 * math.pi * shift / len(match), 0.0])))
            match[(np.arange(-4, 5) + shift) % len(match)] = -np.inf
        return found

    def _sample(self, picture, d):
        np = self.np
        h, w = picture.shape
        lon = np.arctan2(d[:, 0], d[:, 2])
        x = (lon / (2 * np.pi) + 0.5) * w - 0.5
        y = (0.5 - np.arcsin(np.clip(-d[:, 1], -1, 1)) / np.pi) * h - 0.5
        x0, y0 = np.floor(x).astype(int), np.clip(np.floor(y).astype(int), 0, h - 2)
        u, v = x - x0, y - y0
        x0 %= w
        x1 = (x0 + 1) % w
        value = ((picture[y0, x0] * (1 - u) + picture[y0, x1] * u) * (1 - v)
                 + (picture[y0 + 1, x0] * (1 - u) + picture[y0 + 1, x1] * u) * v)
        return value, np.abs(lon) < math.radians(HOLDER_DEG)

    def align(self, reference, pyramid, start):
        """(rotation reference -> frame, correlation of the matching pixels)."""
        np, r, score = self.np, start, 0.0
        for (d, value, jacobian), picture, steps in zip(reference, pyramid, (8, 5)):
            for _ in range(steps):
                now, seen = self._sample(picture, d @ r.T)
                error = now - value
                error = error - np.median(error[seen]) if seen.any() else error
                spread = 1.4826 * np.median(np.abs(error[seen])) + 1e-3 if seen.any() else 1.0
                k = np.where(seen, np.clip(1 - (error / (4.7 * spread)) ** 2, 0, None) ** 2, 0)
                normal = (jacobian * k[:, None]).T @ jacobian
                step = -np.linalg.solve(normal + np.eye(3) * (1e-6 * np.trace(normal) + 1e-9), jacobian.T @ (k * error))
                r = r @ _exp(np, step)
                if np.linalg.norm(step) < 2e-5:
                    break
        now, seen = self._sample(picture, d @ r.T)
        if seen.sum() > 100:
            a, b = now[seen] - now[seen].mean(), value[seen] - value[seen].mean()
            score = float((a * b).sum() / math.sqrt(float((a * a).sum() * (b * b).sum()) + 1e-9))
        return _orthonormal(np, r), score


class _Verticals:
    """Near-vertical edges of a frame, and the zenith they agree on."""

    def __init__(self, np):
        self.np = np
        self.grid = _Grid(np, WIDTH, -30, 45)
        a, b = np.meshgrid(*[np.radians(np.arange(-30, 31, 2.0))] * 2)
        directions = np.stack([np.sin(b), -np.ones_like(a), np.sin(a)], -1).reshape(-1, 3)
        self.candidates = directions / np.linalg.norm(directions, axis=1)[:, None]

    def edges(self, frame, limit=4000):
        """Unit gradients (N x 3), weights and third (0-2) of edges within 27 degrees of vertical."""
        np, grid = self.np, self.grid
        band = _blur(frame[grid.r0:grid.r1].astype(np.float32))
        east, north = _slopes(band)
        east, north = (east / grid.cos_lat).ravel(), north.ravel()
        # Direction of the edge through each neighbourhood (structure tensor):
        # steadier than one pixel's gradient, and texture has no such direction.
        shape = band.shape
        along = _blur((east * east - north * north).reshape(shape)).ravel()
        across = _blur((2 * east * north).reshape(shape)).ravel()
        energy = _blur((east * east + north * north).reshape(shape)).ravel()
        size = np.sqrt(energy)
        i = np.flatnonzero(grid.front & (size > 3) & (along > 0.6 * energy)
                           & (along * along + across * across > 0.81 * energy * energy))
        if len(i) < 50:
            return np.zeros((0, 3)), np.zeros(0), np.zeros(0, int)
        angle = 0.5 * np.arctan2(across, along)
        east, north = np.cos(angle), np.sin(angle)
        weight = np.minimum(size[i], 20)
        total = np.bincount(grid.sector[i], weight, 36)  # no single object may dominate
        weight = weight * np.minimum(1, np.median(total[total > 0]) / np.maximum(total, 1e-6))[grid.sector[i]]
        step = max(1, len(i) // limit)
        i, weight = i[::step], weight[::step] * step
        return grid.tangent(i, east[i], north[i]).astype(np.float64), weight, grid.sector[i] // 3 % 3

    def _agree(self, gradients, weight):
        np = self.np
        step = max(1, len(weight) // 12000)
        g, w = gradients[::step].astype(np.float32), weight[::step].astype(np.float32)
        off = (g @ self.candidates.T.astype(np.float32)) / np.float32(math.sin(math.radians(2)))
        up = self.candidates[int((w @ np.exp(-0.5 * off * off)).argmax())]
        for sigma in (3, 2, 1.5, 1.5, 1, 1, 1, 1):
            k = weight * np.exp(-0.5 * ((gradients @ up) / math.sin(math.radians(sigma))) ** 2)
            up = np.linalg.eigh((gradients * k[:, None]).T @ gradients)[1][:, 0]
            up = -up if up[1] > 0 else up
        return up

    def solve(self, gradients, weight, third):
        """(unit up vector, its uncertainty in degrees).

        Solved again without each of three interleaved thirds of the horizon:
        the largest difference between those answers is reported. A third is
        not solved alone, since one with few uprights may prefer the slope of
        a roof or a fence although the whole scene is clear. Where hardly more
        edges agree on the answer than chance would have, there is no vertical.
        """
        np = self.np
        if min((third == n).sum() for n in range(3)) < 100:
            return None, 90.0
        up = self._agree(gradients, weight)
        off = (gradients @ up) / math.sin(math.radians(2))
        if float((weight * np.exp(-0.5 * off * off)).sum() / weight.sum()) < MIN_AGREEING:
            return up, 90.0
        without = [self._agree(gradients[third != n], weight[third != n]) for n in range(3)]
        nearest = min(float(without[a] @ without[b]) for a, b in ((0, 1), (0, 2), (1, 2)))
        return up, math.degrees(math.acos(max(-1.0, min(1.0, nearest))))


# --- measurement ------------------------------------------------------------------

def _frames(np, path: Path, timeout: float):
    command = [ffstage.ffmpeg_path("levelling"), "-hide_banner", "-nostdin", "-nostats", "-v", "error",
               *ffstage.hwaccel_args(str(path)), "-i", str(path), "-map", "0:v:0",
               "-vf", f"scale={WIDTH}:{HEIGHT}:flags=area,format=gray",
               "-fps_mode", "passthrough", "-f", "rawvideo", "-"]
    deadline = time.monotonic() + timeout
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as process:
        try:
            while True:
                data = process.stdout.read(WIDTH * HEIGHT)
                if len(data) < WIDTH * HEIGHT:
                    break
                if time.monotonic() > deadline:
                    raise CliError(EXIT_TIMEOUT, "level_timeout", f"levelling exceeded {timeout:g} seconds")
                yield np.frombuffer(data, np.uint8).reshape(HEIGHT, WIDTH)
        except BaseException:
            process.kill()
            raise
    if process.returncode != 0:
        raise CliError(EXIT_VALIDATION, "level_failed", f"ffmpeg could not decode {path.name} for levelling")


def _between(np, a, b, u: float):
    return _orthonormal(np, a * (1 - u) + b * u)


def _degrees(np, a, b) -> float:
    return math.degrees(math.acos(max(-1.0, min(1.0, (float(np.trace(a.T @ b)) - 1) / 2))))


def measure(path: Path, timeout: float = 1800.0) -> dict:
    """Track the panorama; returns per-frame rotations, up vectors and quality.

    ``rotation[n]`` takes scene directions (those of the first frame of its
    section) to panorama directions in frame ``n``. A picture that matches
    nothing before it, such as the next clip of a spliced draft, starts a new
    section with its own straight ahead.
    """
    np = _numpy()
    rate = analysis.describe(path)["fps"] or 30.0
    every = max(1, round(rate / TRACK_HZ))
    edge_every = every * max(1, round(rate / every / EDGE_HZ))
    tracker, verticals = _Tracker(np), _Verticals(np)
    rotations, scores, sections, edges = [], [], [0], []
    reference = base = previous = None  # a reference picture and the rotation it was seen at
    step = np.eye(3)                    # how the camera turned between the last two samples

    def follow(pyramid, last):
        """(rotation, score, reference still good, same scene) of a sampled frame."""
        relative, score = tracker.align(reference, pyramid, last @ base.T)
        if score < 0.95:
            relative, score = max((relative, score), tracker.align(reference, pyramid, step @ last @ base.T),
                                  key=lambda x: x[1])
        if score >= 0.8:
            return relative @ base, score, True, True
        turns = tracker.turns(previous, pyramid)
        relative, score = max([(relative, score), *(tracker.align(reference, pyramid, turn @ last @ base.T)
                                                    for turn in turns)], key=lambda x: x[1])
        if score >= 0.8:
            return relative @ base, score, True, True
        # The view of the scene has changed: match the sample just before instead.
        before = tracker.reference(previous)
        nearby, near_score = max((tracker.align(before, pyramid, start) for start in [np.eye(3), *turns]),
                                 key=lambda x: x[1])
        if near_score > score:
            relative, score = nearby @ last @ base.T, near_score
        return relative @ base, score, False, score >= MIN_TRACK

    def fill(waiting, last, now, pyramid, same_scene, score):
        """Rotations of the frames between two samples."""
        count = len(waiting)
        if same_scene and _degrees(np, last, now) <= FAST_DEG:
            rotations.extend(_between(np, last, now, (i + 1) / (count + 1)) for i in range(count))
            scores.extend([score] * count)
            return
        sides = [(tracker.reference(previous), last), (tracker.reference(pyramid), now)]
        for i, frame in enumerate(waiting):
            picture = tracker.pyramid(frame)
            guesses = [last, now] + ([_between(np, last, now, (i + 1) / (count + 1))] if same_scene else [])
            found = []
            for side, (points, seen_at) in enumerate(sides):
                starts = guesses if same_scene else [seen_at]
                relative, fits = max((tracker.align(points, picture, g @ seen_at.T) for g in starts), key=lambda x: x[1])
                found.append((relative @ seen_at, fits, side))
            rotation, fits, side = max(found, key=lambda x: x[1])
            if not same_scene and side == 1 and sections[-1] <= len(rotations) - i - 1:
                sections.append(len(rotations))  # the new scene starts here
            rotations.append(rotation)
            scores.append(fits)

    waiting, sample = [], None
    for n, frame in enumerate(_frames(np, path, timeout)):
        if n % every:
            waiting.append(frame)
            continue
        pyramid = tracker.pyramid(frame)
        if reference is None:
            rotation, score, keep = np.eye(3), 1.0, False
        else:
            rotation, score, keep, same_scene = follow(pyramid, sample)
            if not same_scene:
                rotation = np.eye(3)
            rotation = _orthonormal(np, rotation)
            known = len(sections)
            fill(waiting, sample, rotation, pyramid, same_scene, score)
            if not same_scene and len(sections) == known:
                sections.append(n)
            step = rotation @ sample.T if same_scene else np.eye(3)
        if not keep:
            reference, base = tracker.reference(pyramid), rotation
        waiting, sample, previous = [], rotation, pyramid
        rotations.append(rotation)
        scores.append(score)
        if n % edge_every == 0:
            gradients, weight, third = verticals.edges(frame)
            edges.append((n, gradients @ rotation, weight, third))  # in the scene's frame
    if not rotations:
        raise CliError(EXIT_VALIDATION, "level_failed", f"{path.name} has no decodable frame")
    for frame in waiting:  # after the last sample
        relative, score = tracker.align(reference, tracker.pyramid(frame), rotations[-1] @ base.T)
        rotations.append(_orthonormal(np, relative @ base))
        scores.append(score)
    total = len(rotations)
    ups, uncertainty = np.zeros((total, 3)), np.full(total, 90.0)
    for start, end in zip(sections, sections[1:] + [total]):
        inside = [e for e in edges if start <= e[0] < end]
        knots = np.linspace(start, end - 1, max(1, round((end - start) / rate / KNOT_S)) + 1)
        found = []
        for knot in knots:
            near = [(g, w * math.exp(-0.5 * ((n - knot) / rate / WINDOW_S) ** 2), h) for n, g, w, h in inside
                    if abs(n - knot) < 3 * WINDOW_S * rate]
            up, uncertain = verticals.solve(*(np.concatenate(x) for x in zip(*near))) if near else (None, 90.0)
            if up is not None:
                found.append((knot, up, uncertain))
        if not found:
            ups[start:end] = (0, -1, 0)
            continue
        at = np.arange(start, end)
        for axis in range(3):
            ups[start:end, axis] = np.interp(at, [f[0] for f in found], [f[1][axis] for f in found])
        ups[start:end] /= np.linalg.norm(ups[start:end], axis=1)[:, None]
        uncertainty[start:end] = np.interp(at, [f[0] for f in found], [f[2] for f in found])
    return {"rate": rate, "rotation": np.array(rotations), "up": ups, "uncertainty": uncertainty,
            "score": np.array(scores), "sections": sections}


def corrections(track: dict, horizon: bool, heading: bool):
    """Per frame, the rotation from the levelled scene to the panorama (N x 3 x 3)."""
    np = _numpy()
    result, sections = [], track["sections"] + [len(track["rotation"])]
    for start, end in zip(sections, sections[1:]):
        for i in range(start, end):
            rotation = track["rotation"][i]
            up = rotation @ track["up"][i] if horizon else np.array([0.0, -1.0, 0.0])
            tilt = _tilt(np, up)
            turn = 0.0
            if heading:
                # Straight ahead is the panorama centre of the section's first frame.
                ahead = tilt.T @ rotation @ np.array([0.0, 0.0, 1.0])
                turn = math.atan2(ahead[0], ahead[2])
            result.append(tilt @ _exp(np, np.array([0.0, turn, 0.0])))
    return np.array(result)


def correction_at(track: dict, matrices, t: float) -> list[list[float]]:
    """The correction at ``t`` seconds, between frames but never across a scene change."""
    np = _numpy()
    x = min(max(t * track["rate"], 0.0), len(matrices) - 1)
    i = int(x + 1e-6)
    j = min(i + 1, len(matrices) - 1)
    if j in track["sections"]:
        j = i
    return _orthonormal(np, matrices[i] * (1 - (x - i)) + matrices[j] * (x - i)).tolist()


def hold(ranges, t: float, half_frame: float = 0.0) -> float:
    """``t``, or outside ``ranges`` the nearest moment the view may rest at.

    The view holds the end of the range before it (the start of the first
    range before that) and jumps at the start of the next one.
    """
    if not ranges:
        return t
    rest = ranges[0][0]
    for start, end in ranges:
        if t < start - half_frame:
            break
        rest = min(max(t, start), end)
    return rest


def summary(track: dict, ranges=None) -> dict:
    """What an AI or a person needs to decide whether and where to level a clip."""
    np = _numpy()
    rate, total = track["rate"], len(track["rotation"])
    used = np.zeros(total, bool)
    for start, end in ranges or [(0, total / rate)]:
        used[min(int(start * rate), total - 1):int(math.ceil(end * rate)) + 1] = True
    up = np.einsum("nij,nj->ni", track["rotation"], track["up"])
    tilt = np.degrees(np.arccos(np.clip(-up[:, 1], -1, 1)))
    ahead = track["rotation"][:, :, 2]
    turn = np.degrees(np.unwrap(np.arctan2(ahead[:, 0], ahead[:, 2])))
    uncertain = float(track["uncertainty"][used].max())
    return {"tilt_deg_max": round(float(tilt[used].max()), 1), "tilt_deg_median": round(float(np.median(tilt[used])), 1),
            "heading_deg_range": round(float(np.ptp(turn[used])), 1),
            "tracking_min": round(float(track["score"][used].min()), 2),
            "vertical_uncertainty_deg": round(uncertain, 1), "horizon_reliable": uncertain <= MAX_UNCERTAIN,
            "section_starts": [round(n / rate, 2) for n in track["sections"]],
            "samples": [{"t": round(i / rate, 2), "tilt_deg": round(float(tilt[i]), 1),
                         "heading_deg": round(float(turn[i]), 1)} for i in range(0, total, max(1, round(rate / 2)))]}
