"""
Slope and horizon parents by branch and bound, in place of comparing every summit with every
other one.

- Slope parent of s: the summit q maximising (h_q − h_s) / d(s, q), if q is higher.
- Horizon parent of s: the summit q of the greatest elevation angle seen from s over an Earth of
  radius R / (1 − k) (k: refraction), if that angle is positive. Only a higher q can give one.

The summits go into a vantage-point tree on their positions on the unit sphere, with the great-
circle angle as the metric (a true metric, so the triangle inequality bounds every subtree, with no
special case at the poles or the antimeridian). The tree is implicit: the summits' order is the
tree. A range [lo, hi) of it holds a vantage point at lo, the summits nearer to it than the median
in [lo + 1, mid) and the farther ones in [mid, hi); per vantage point the tree keeps where its
range splits, the ring of angles each half lies in, and each half's highest altitude. For a query
at angle a from the vantage point, a half lies no nearer than max(lo − a, a − hi, 0); nothing in
it can do better than its highest altitude at that distance, since both scores grow with the
target's height and fall with its distance. So a search per summit opens the nearer half first and
drops every half that cannot beat the best found so far. The search is compiled (numba); measured
on 263089 summits it takes ~3 µs a summit, against ~4 µs for a compiled k-d tree and ~110 µs for
the k-d tree this replaced, which was pure Python.

The answer is the same as the exhaustive search's: distances are first estimated on a sphere with
a known bound on the error, every candidate that the error could make the winner is kept, and
those few are decided by the exact geodesic (Karney's, through pyproj, all at once), as before.
"""
import math
from collections.abc import Iterable

import numpy as np
from numba import njit
from pyproj import Geod

from core.functions.progress import Progress

EARTH = 6371008.8             # m, mean radius: the sphere distances are estimated on
# The geodesic on WGS84 and the great circle on EARTH differ by under 0.6 % at any distance;
# 0.7 % keeps every bound safe.
SLACK = 0.007
B_LOW = 6356752.3 * (1 - SLACK)  # m: a sphere no geodesic is shorter than, for the subtree bounds
LEAF = 8
GEOD = Geod(ellps='WGS84')
SLOPE, ANGLE = 0, 1           # the score, for the compiled search


def slope(hs, hq, d):
    return math.inf if d <= 0 else (hq - hs) / d


def angle(refraction):
    r = 6371000 / (1 - refraction)

    def score(hs, hq, d):
        if d <= 0:
            return math.inf
        beta = d / r
        if beta >= math.pi:
            beta = math.pi - 1e-12
        return math.atan(((r + hq) * math.cos(beta) - (r + hs)) / ((r + hq) * math.sin(beta)))
    score.radius = r
    return score


@njit(cache=True)
def _score(kind, r, hs, hq, d):
    if d <= 0:
        return np.inf
    if kind == SLOPE:
        return (hq - hs) / d
    beta = d / r
    if beta >= math.pi:
        beta = math.pi - 1e-12
    return math.atan(((r + hq) * math.cos(beta) - (r + hs)) / ((r + hq) * math.sin(beta)))


@njit(cache=True)
def _ang(X, i, j):
    """ The great-circle angle between unit vectors X[i] and X[j], by the chord (stable when small). """
    dx, dy, dz = X[i, 0] - X[j, 0], X[i, 1] - X[j, 1], X[i, 2] - X[j, 2]
    return 2 * math.asin(min(1.0, math.sqrt(dx * dx + dy * dy + dz * dz) / 2))


def _build(X: np.ndarray, h: np.ndarray,
           seed: int = 0) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """ The implicit tree: (order, split, ring, h_in, h_out), all indexed by a range's first position. """
    n = len(X)
    rng = np.random.default_rng(seed)
    order = np.arange(n)
    split = np.zeros(n, np.int64)
    ring = np.zeros((n, 4))                      # inner lo, hi, outer lo, hi: angles from the vantage point
    h_in = np.full(n, -np.inf)
    h_out = np.full(n, -np.inf)
    arc = lambda a, b: 2 * np.arcsin(np.minimum(1.0, np.linalg.norm(a - b, axis=-1) / 2))
    stack = [(0, n)]
    while stack:
        lo, hi = stack.pop()
        if hi - lo <= LEAF:
            continue
        idx = order[lo:hi]
        # the vantage point: of a few candidates, the one whose distances spread most (an even split)
        best, v = -1.0, idx[0]
        for c in rng.choice(idx, size=min(5, len(idx)), replace=False):
            d = np.sort(arc(X[rng.choice(idx, size=min(40, len(idx)), replace=False)], X[c]))
            spread = d[len(d) * 3 // 4] - d[len(d) // 4]
            if spread > best:
                best, v = spread, c
        rest = idx[idx != v]
        d = arc(X[rest], X[v])
        o = np.argsort(d, kind='stable')
        rest, d = rest[o], d[o]
        order[lo], order[lo + 1:hi] = v, rest
        mid = lo + 1 + (hi - lo - 1) // 2
        a = mid - lo - 1
        split[lo] = mid
        ring[lo] = (d[0], d[a - 1], d[a], d[-1]) if a > 0 else (0.0, 0.0, d[0], d[-1])
        h_in[lo] = h[rest[:a]].max() if a > 0 else -np.inf
        h_out[lo] = h[rest[a:]].max()
        stack += [(lo + 1, mid), (mid, hi)]
    return order, split, ring, h_in, h_out


@njit(cache=True)
def _consider(X, h, i, j, kind, r, buf, n, floor):
    """ Item j as a candidate for i: (count, floor) after keeping it if it may win. """
    if j == i or h[j] <= h[i]:
        return n, floor
    d = EARTH * _ang(X, i, j)
    up = _score(kind, r, h[i], h[j], d * (1 - SLACK))
    if up <= floor:
        return n, floor
    low = _score(kind, r, h[i], h[j], d * (1 + SLACK))
    if n == len(buf):
        return -1, floor                     # the caller grows the buffer and asks again
    buf[n, 0] = up
    buf[n, 1] = j
    return n + 1, max(floor, low)


@njit(cache=True)
def _candidates(X, h, order, split, ring, h_in, h_out, i, kind, r, buf):
    """ The candidates for summit i: (count, floor) with buf[:count] = (upper bound, index); -1 if buf is too small. """
    total = len(X)
    stack = np.empty((128, 2), np.int64)
    stack[0, 0], stack[0, 1] = 0, total
    sp, n, floor = 1, 0, -np.inf
    hs = h[i]
    while sp:
        sp -= 1
        lo, hi = stack[sp, 0], stack[sp, 1]
        if hi - lo <= LEAF:
            for t in range(lo, hi):
                n, floor = _consider(X, h, i, order[t], kind, r, buf, n, floor)
                if n < 0:
                    return -1, floor
            continue
        v = order[lo]
        a = _ang(X, i, v)
        n, floor = _consider(X, h, i, v, kind, r, buf, n, floor)
        if n < 0:
            return -1, floor
        mid = split[lo]
        least_in = max(ring[lo, 0] - a, a - ring[lo, 1], 0.0) * B_LOW
        least_out = max(ring[lo, 2] - a, a - ring[lo, 3], 0.0) * B_LOW
        go_in = mid > lo + 1 and h_in[lo] > hs and _score(kind, r, hs, h_in[lo], least_in) > floor
        go_out = hi > mid and h_out[lo] > hs and _score(kind, r, hs, h_out[lo], least_out) > floor
        if sp + 2 > len(stack):
            bigger = np.empty((2 * len(stack), 2), np.int64)
            bigger[:sp] = stack[:sp]
            stack = bigger
        # the nearer half last, so that it is opened first
        if go_in and go_out:
            if least_in < least_out:
                stack[sp, 0], stack[sp, 1] = mid, hi
                stack[sp + 1, 0], stack[sp + 1, 1] = lo + 1, mid
            else:
                stack[sp, 0], stack[sp, 1] = lo + 1, mid
                stack[sp + 1, 0], stack[sp + 1, 1] = mid, hi
            sp += 2
        elif go_in:
            stack[sp, 0], stack[sp, 1] = lo + 1, mid
            sp += 1
        elif go_out:
            stack[sp, 0], stack[sp, 1] = mid, hi
            sp += 1
    return n, floor


@njit(cache=True)
def _search(X, h, order, split, ring, h_in, h_out, queries, kind, r, cap):
    """ For each query, its candidates still able to win: (starts, indices), CSR; cap: the first buffer size. """
    starts = np.empty(len(queries) + 1, np.int64)
    out = np.empty(max(16, 2 * len(queries)), np.int64)
    m = 0
    buf = np.empty((cap, 2))
    for q in range(len(queries)):
        starts[q] = m
        while True:
            n, floor = _candidates(X, h, order, split, ring, h_in, h_out, queries[q], kind, r, buf)
            if n >= 0:
                break
            buf = np.empty((2 * len(buf), 2))
        for c in range(n):
            if buf[c, 0] < floor:
                continue
            if m == len(out):
                bigger = np.empty(2 * len(out), np.int64)
                bigger[:m] = out[:m]
                out = bigger
            out[m] = np.int64(buf[c, 1])
            m += 1
    starts[len(queries)] = m
    return starts, out[:m]


def slope_parents(summits, keys=None, progress=None):
    """{key: (parent key or None, slope)} for `keys` (default: all) among `summits`."""
    return _parents(summits, keys, slope, SLOPE, 0.0, positive=False, progress=progress)


def horizon_parents(summits, keys=None, refraction=0.0, progress=None):
    """{key: (parent key or None, angle)}; a parent only where the angle is positive."""
    score = angle(refraction)
    return _parents(summits, keys, score, ANGLE, score.radius, positive=True, progress=progress)


def _parents(summits, keys, score, kind, r, positive, progress=None):
    """
    `summits`: [(key, lat, lon, altitude)], altitude None left out. `progress(done, total)`, if
    given, is called as the answers are decided (every 1000 summits) and at the end.
    """
    items = [(k, lat, lon, h) for k, lat, lon, h in summits if h is not None]
    out = {}
    if not items:
        return out
    lat = np.radians(np.array([it[1] for it in items], float))
    lon = np.radians(np.array([it[2] for it in items], float))
    X = np.stack([np.cos(lat) * np.cos(lon), np.cos(lat) * np.sin(lon), np.sin(lat)], axis=1)
    h = np.array([it[3] for it in items], float)
    wanted = None if keys is None else set(keys)
    queries = np.array([n for n, it in enumerate(items) if wanted is None or it[0] in wanted], np.int64)
    starts, cands = _search(X, h, *_build(X, h), queries, kind, r, 64)
    total = len(queries)
    # What the estimate could not tell apart is decided by the exact geodesic (Karney's, as before,
    # here in C through pyproj and for all candidates at once).
    owner = np.repeat(queries, np.diff(starts))
    deg = np.array([(it[1], it[2]) for it in items], float)
    _, _, d = GEOD.inv(deg[owner, 1], deg[owner, 0], deg[cands, 1], deg[cands, 0])
    hs, hq = h[owner], h[cands]
    with np.errstate(divide='ignore', invalid='ignore'):
        if kind == SLOPE:
            s = np.where(d > 0, (hq - hs) / d, np.inf)
        else:
            beta = np.minimum(d / r, math.pi - 1e-12)
            s = np.where(d > 0, np.arctan(((r + hq) * np.cos(beta) - (r + hs)) / ((r + hq) * np.sin(beta))), np.inf)
    for q, i in enumerate(queries):
        a, b = starts[q], starts[q + 1]
        if a == b:
            out[items[i][0]] = (None, None)
        else:
            k = a + int(np.argmax(s[a:b]))          # the first of equal bests, as the loop before took it
            best, best_score = items[cands[k]][0], float(s[k])
            out[items[i][0]] = (None, None) if positive and best_score <= 0 else (best, best_score)
        if progress and (q + 1) % 1000 == 0:
            progress(q + 1, total)
    if progress:
        progress(total, total)
    return out


# ---------------------------------------------------------------- the best k, lower summits too
#
# What the summit page's "slope to" and "horizon to" tables list: the k best summits by each
# score from a summit, whatever their height — below it, a slope is negative and an angle under
# the horizon. The same tree and the same two stages, with two differences. The floor is the k-th
# best lower bound kept rather than the best, so a candidate is dropped only when k others beat it.
# And a lower target breaks the rule the parent search prunes by, that a score falls with distance:
# a lower summit's slope rises towards zero with it, and its angle rises up to the dip of the
# horizon (where the line of sight grazes the Earth) before it falls. So a bound takes the most the
# score reaches over the distances possible rather than its value at the nearest.


@njit(cache=True)
def _most(kind: int, r: float, hs: float, hq: float, near: float, far: float) -> float:
    """ The most a target no higher than hq can score at a distance in [near, far] (far: inf for unknown). """
    if hq >= hs:
        return _score(kind, r, hs, hq, near)
    if kind == SLOPE:
        return 0.0 if far == np.inf else _score(kind, r, hs, hq, far)
    peak = math.acos((r + hq) / (r + hs)) * r          # where the angle to a lower target is highest
    if near >= peak:
        return _score(kind, r, hs, hq, near)
    if far <= peak:
        return _score(kind, r, hs, hq, far)
    return _score(kind, r, hs, hq, peak)


@njit(cache=True)
def _keep(lows: np.ndarray, k: int, low: float) -> float:
    """ Record a candidate's lower bound among the k best; returns the floor: the k-th best of them. """
    at = 0
    for t in range(1, k):
        if lows[t] < lows[at]:
            at = t
    if low > lows[at]:
        lows[at] = low
        at = 0
        for t in range(1, k):
            if lows[t] < lows[at]:
                at = t
    return lows[at]


@njit(cache=True)
def _top_candidates(X: np.ndarray, h: np.ndarray, order: np.ndarray, split: np.ndarray, ring: np.ndarray,
                    h_in: np.ndarray, h_out: np.ndarray, i: int, kind: int, r: float, buf: np.ndarray,
                    lows: np.ndarray) -> tuple[int, float]:
    """ As `_candidates`, for the best len(lows) of every other summit: (count, floor), -1 if buf is too small. """
    k = len(lows)
    lows[:] = -np.inf
    stack = np.empty((128, 2), np.int64)
    stack[0, 0], stack[0, 1] = 0, len(X)
    sp, n, floor = 1, 0, -np.inf
    hs = h[i]
    while sp:
        sp -= 1
        lo, hi = stack[sp, 0], stack[sp, 1]
        leaf = hi - lo <= LEAF
        for t in range(lo, hi if leaf else lo + 1):
            j = order[t]
            a = _ang(X, i, j)
            if j == i or a == 0.0:                  # no score from where it stands (the page's null)
                continue
            d = EARTH * a
            up = _most(kind, r, hs, h[j], d * (1 - SLACK), d * (1 + SLACK))
            if up < floor:
                continue
            if n == len(buf):
                return -1, floor
            low = min(_score(kind, r, hs, h[j], d * (1 - SLACK)), _score(kind, r, hs, h[j], d * (1 + SLACK)))
            buf[n, 0] = up
            buf[n, 1] = j
            n += 1
            floor = _keep(lows, k, low)
        if leaf:
            continue
        v = order[lo]
        a = _ang(X, i, v)
        mid = split[lo]
        least_in = max(ring[lo, 0] - a, a - ring[lo, 1], 0.0) * B_LOW
        least_out = max(ring[lo, 2] - a, a - ring[lo, 3], 0.0) * B_LOW
        go_in = mid > lo + 1 and _most(kind, r, hs, h_in[lo], least_in, np.inf) >= floor
        go_out = hi > mid and _most(kind, r, hs, h_out[lo], least_out, np.inf) >= floor
        if sp + 2 > len(stack):
            bigger = np.empty((2 * len(stack), 2), np.int64)
            bigger[:sp] = stack[:sp]
            stack = bigger
        if go_in and go_out:
            if least_in < least_out:
                stack[sp, 0], stack[sp, 1] = mid, hi
                stack[sp + 1, 0], stack[sp + 1, 1] = lo + 1, mid
            else:
                stack[sp, 0], stack[sp, 1] = lo + 1, mid
                stack[sp + 1, 0], stack[sp + 1, 1] = mid, hi
            sp += 2
        elif go_in:
            stack[sp, 0], stack[sp, 1] = lo + 1, mid
            sp += 1
        elif go_out:
            stack[sp, 0], stack[sp, 1] = mid, hi
            sp += 1
    return n, floor


@njit(cache=True)
def _top_search(X: np.ndarray, h: np.ndarray, order: np.ndarray, split: np.ndarray, ring: np.ndarray,
                h_in: np.ndarray, h_out: np.ndarray, queries: np.ndarray, kind: int, r: float, k: int,
                cap: int) -> tuple[np.ndarray, np.ndarray]:
    """ As `_search`, for the best k: every candidate still able to be among them, CSR. """
    starts = np.empty(len(queries) + 1, np.int64)
    out = np.empty(max(16, 4 * k * len(queries)), np.int64)
    m = 0
    buf = np.empty((cap, 2))
    lows = np.empty(k)
    for q in range(len(queries)):
        starts[q] = m
        while True:
            n, floor = _top_candidates(X, h, order, split, ring, h_in, h_out, queries[q], kind, r, buf, lows)
            if n >= 0:
                break
            buf = np.empty((2 * len(buf), 2))
        for c in range(n):
            if buf[c, 0] < floor:
                continue
            if m == len(out):
                bigger = np.empty(2 * len(out), np.int64)
                bigger[:m] = out[:m]
                out = bigger
            out[m] = np.int64(buf[c, 1])
            m += 1
    starts[len(queries)] = m
    return starts, out[:m]


#: A summit for the rankings: (key, latitude, longitude, altitude or None).
type Located[K] = tuple[K, float, float, float | None]
#: Each summit's best: [(other key, score)], best first.
type Ranked[K] = dict[K, list[tuple[K, float]]]


def slope_rankings[K](summits: Iterable[Located[K]], k: int, keys: Iterable[K] | None = None,
                      progress: Progress | None = None) -> Ranked[K]:
    """{key: [(other key, slope)]}: the best k slopes from each summit of `keys` (default: all), best first."""
    return _rankings(summits, k, keys, SLOPE, 0.0, progress)


def horizon_rankings[K](summits: Iterable[Located[K]], k: int, keys: Iterable[K] | None = None,
                        refraction: float = 0.0, progress: Progress | None = None) -> Ranked[K]:
    """{key: [(other key, angle)]}: the k summits seen highest from each, best first."""
    return _rankings(summits, k, keys, ANGLE, angle(refraction).radius, progress)


def _rankings[K](summits: Iterable[Located[K]], k: int, keys: Iterable[K] | None, kind: int, r: float,
                 progress: Progress | None = None, chunk: int = 5000) -> Ranked[K]:
    """
    `summits`: [(key, lat, lon, altitude)], altitude None left out, as a summit standing on
    another's spot is for it: neither has a score from there. In chunks of queries, so that the
    candidates' exact geodesics are never all held at once.
    """
    items = [(key, lat, lon, h) for key, lat, lon, h in summits if h is not None]
    if not items:
        return {}
    lat = np.radians(np.array([it[1] for it in items], float))
    lon = np.radians(np.array([it[2] for it in items], float))
    X = np.stack([np.cos(lat) * np.cos(lon), np.cos(lat) * np.sin(lon), np.sin(lat)], axis=1)
    h = np.array([it[3] for it in items], float)
    deg = np.array([(it[1], it[2]) for it in items], float)
    wanted = None if keys is None else set(keys)
    queries = np.array([n for n, it in enumerate(items) if wanted is None or it[0] in wanted], np.int64)
    tree = _build(X, h)
    out: Ranked[K] = {}
    for at in range(0, len(queries), chunk):
        part = queries[at:at + chunk]
        starts, cands = _top_search(X, h, *tree, part, kind, r, k, 256)
        owner = np.repeat(part, np.diff(starts))
        _, _, d = GEOD.inv(deg[owner, 1], deg[owner, 0], deg[cands, 1], deg[cands, 0])
        hs, hq = h[owner], h[cands]
        with np.errstate(divide='ignore', invalid='ignore'):
            if kind == SLOPE:
                s = (hq - hs) / d
            else:
                beta = np.minimum(d / r, math.pi - 1e-12)
                s = np.arctan(((r + hq) * np.cos(beta) - (r + hs)) / ((r + hq) * np.sin(beta)))
        s = np.where(d > 0, s, -np.inf)
        for q, i in enumerate(part):
            a, b = starts[q], starts[q + 1]
            best = a + np.argsort(-s[a:b], kind='stable')[:k]
            out[items[i][0]] = [(items[cands[c]][0], float(s[c])) for c in best if s[c] > -np.inf]
        if progress:
            progress(min(at + chunk, len(queries)), len(queries))
    return out
