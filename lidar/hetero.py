"""
One flood over the lidar and the 1″ model together (the design of 2026-12-16): the lidar's 1 m cells
(EPSG:3035, `joint.py`'s frame) where the lidar covers the ground, the model's (GEDTM30, `catchments.world_tile`)
everywhere else, each region run in tiles on its own grid and joined by `catchments.join` along the pairs
of cells that touch. Never a resampling, never two trees matched afterwards: one graph, flooded exactly.

The partition is by model cell (1″, centred on whole arc-seconds): a model cell is the lidar region's when
the lidar tiles with data hold it whole, a sample in from their outline (`inside`); its 1 m cells are then
in the lidar frame and the model has it JOIN, every other 1 m cell is JOIN in the lidar frame. Within the
region a 1 m cell reads the lidar wherever it has ground; where not, in a model cell every 1 m cell of which
has lidar ground (`covered`, decided once on 4 m samples) it takes the lowest lidar beside it, in any other
the model cell's height (a lake, a gap, a country the lidar does not reach): the regions meet only along
the outline (2026-12-17: JOIN round every cell the lidar did not cover whole kept billions of nodes open
through the merges). A top or col on a cell not covered is flagged `gap`: possibly the model's height.
Which model cell a 1 m cell's centre lies in comes from one function (`ModelCells`), the same in every
window, so both frames agree on every cell.

Pairs across: a 1 m cell of the lidar region and the model cell of each of its eight neighbours that is not
the lidar's. A top's threshold is its region's: the lidar's P10 (`--thr-lidar`), the model's P100 (the user,
2026-12-16: a lidar top below P100 whose true parent is also below P100 may then get a wrong parent).

    cd lidar && uv run --project .. --group lidar python hetero.py LIDAR_BOX MODEL_BOX OUT.json
"""
import argparse
import hashlib
import json
import os
import sys
import time

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import catchments  # noqa: E402
from catchments import ARC, JOIN, LIFT, NO_DATA, SEA, join, run_store, walk, walk_line, walk_settled  # noqa: E402
import joint  # noqa: E402

#: 1 m cells read round a window to see whole every model cell it touches (a 1″ cell: at most ~31 m a side)
MARGIN = 48
#: the lattice (1 m cells) at which 1 m centres are projected to lon/lat; between, bilinear (well under a mm)
STEP = 64
#: a model cell's key: its row and column on the whole world's 1″ grid (row 0 at 90° N, column 0 at 180° W)
WORLD_W = 360 * ARC


class ModelCells:
    """ Which model cell each 1 m cell of the frame (x0, y0, res) lies in, as a world key (`WORLD_W`).
    Projected at a lattice anchored to the frame, so a cell gets the same answer in every window. """

    def __init__(self, x0, y0, res):
        self.x0, self.y0, self.res = x0, y0, res
        self._to = None

    def lonlat(self, r, c):
        """ Lon/lat of the lattice nodes (r, c), multiples of STEP. """
        if self._to is None:
            from pyproj import Transformer
            self._to = Transformer.from_crs(joint.CRS, 'EPSG:4326', always_xy=True)
        return self._to.transform(self.x0 + (c + 0.5) * self.res, self.y0 - (r + 0.5) * self.res)

    def keys(self, a, b, c, e):
        """ The world keys of the window's cells (rows a..b, columns c..e). """
        la, lb = a // STEP * STEP, -(-b // STEP) * STEP + STEP
        lc, le = c // STEP * STEP, -(-e // STEP) * STEP + STEP
        R, C = np.meshgrid(np.arange(la, lb + 1, STEP), np.arange(lc, le + 1, STEP), indexing='ij')
        lon, lat = self.lonlat(R.astype(np.float64), C.astype(np.float64))
        lon, lat = np.asarray(lon), np.asarray(lat)
        rr = np.arange(a, b)
        cc = np.arange(c, e)
        i, fy = np.divmod(rr - la, STEP)
        j, fx = np.divmod(cc - lc, STEP)
        fy, fx = (fy / STEP)[:, None], (fx / STEP)[None, :]
        i, j = i[:, None], j[None, :]

        def bil(v):
            return ((v[i, j] * (1 - fx) + v[i, j + 1] * fx) * (1 - fy)
                    + (v[i + 1, j] * (1 - fx) + v[i + 1, j + 1] * fx) * fy)

        R = np.floor((90.0 - bil(lat)) * ARC + 0.5).astype(np.int64)
        C = np.floor((bil(lon) + 180.0) * ARC + 0.5).astype(np.int64) % WORLD_W
        return R * WORLD_W + C

    def keys_of(self, gids, W):
        """ The same for scattered cells (gids of a frame W wide), one lattice square each. """
        out = np.empty(len(gids), np.int64)
        r, c = np.divmod(np.asarray(gids, np.int64), W)
        sq = (r // STEP) * (W // STEP + 1) + c // STEP
        order = np.argsort(sq, kind='stable')
        cut = np.flatnonzero(np.diff(sq[order])) + 1
        for grp in np.split(order, cut):
            if not len(grp):
                continue
            r0, c0 = r[grp[0]] // STEP * STEP, c[grp[0]] // STEP * STEP
            k = self.keys(r0, r0 + STEP, c0, c0 + STEP)
            out[grp] = k[r[grp] - r0, c[grp] - c0]
        return out


class Covered:
    """ The model cells the lidar covers, as bitmaps a degree each (3600 × 3600 world rows and columns). """

    def __init__(self, deg=None):
        self.deg = deg or {}

    @classmethod
    def from_tiles(cls, parts):
        """ From `coverage` parts: (R0, C0, mask) each. """
        deg = {}
        for R0, C0, m in parts:
            rr, cc = np.nonzero(m)
            if not len(rr):
                continue
            R, C = rr + R0, (cc + C0) % WORLD_W
            for (dr, dc) in set(zip((R // ARC).tolist(), (C // ARC).tolist())):
                sel = (R // ARC == dr) & (C // ARC == dc)
                d = deg.setdefault((dr, dc), np.zeros((ARC, ARC), np.bool_))
                d[R[sel] - dr * ARC, C[sel] - dc * ARC] = True
        return cls(deg)

    def __len__(self):
        return int(sum(int(d.sum()) for d in self.deg.values()))

    def at(self, keys):
        """ Whether each world key is covered. """
        keys = np.asarray(keys, np.int64)
        out = np.zeros(keys.shape, np.bool_)
        if not self.deg or not keys.size:
            return out
        R, C = keys // WORLD_W, keys % WORLD_W
        dr, dc = R // ARC, C // ARC
        r0, r1, c0, c1 = int(dr.min()), int(dr.max()), int(dc.min()), int(dc.max())
        near = [(i, j) for i, j in self.deg if r0 <= i <= r1 and c0 <= j <= c1]
        if len(near) == 1 and r0 == r1 and c0 == c1:        # the usual window: within one degree
            i, j = near[0]
            return self.deg[(i, j)][R - i * ARC, C - j * ARC]
        for i, j in near:
            m = (dr == i) & (dc == j)
            if m.any():
                out[m] = self.deg[(i, j)][R[m] - i * ARC, C[m] - j * ARC]
        return out

    def window(self, R0, R1, C0, C1):
        """ The covered mask of world rows R0..R1, columns C0..C1 (columns may run past 360°). """
        out = np.zeros((R1 - R0, C1 - C0), np.bool_)
        for (i, j), d in self.deg.items():
            for wrap in (0, WORLD_W):
                r0, r1 = max(R0, i * ARC), min(R1, (i + 1) * ARC)
                c0, c1 = max(C0, j * ARC + wrap), min(C1, (j + 1) * ARC + wrap)
                if r0 < r1 and c0 < c1:
                    out[r0 - R0:r1 - R0, c0 - C0:c1 - C0] = d[r0 - i * ARC:r1 - i * ARC,
                                                               c0 - j * ARC - wrap:c1 - j * ARC - wrap]
        return out


#: the coverage is decided on samples this many 1 m cells apart (`coverage`)
SAMPLE = 4


def coverage(read, cells, sel, tile, H, W, k):
    """
    Which model cells tile `k` decides: those whose first sample (lowest row, then column) lies in the tile,
    each covered when every sample in it has lidar ground or lidar sea in this one reading and lies in a
    selected tile. Each model cell is decided once, by one tile, whatever another window would read at the
    edge of the data. Returns (R0, C0, mask): the covered cells over a box of world rows and columns.

    `read` and `cells` are on the grid of samples, SAMPLE m cells (`tile`, H, W in 1 m cells, multiples of
    SAMPLE). A gap in the 1 m data the samples miss is narrower than SAMPLE: `fill_holes` closes it.
    """
    t = tile // SAMPLE
    H, W = -(-H // SAMPLE), -(-W // SAMPLE)
    mg = -(-MARGIN // SAMPLE)
    b = (k[0] * t, min((k[0] + 1) * t, H), k[1] * t, min((k[1] + 1) * t, W))
    A, B, Cc, E = max(b[0] - mg, 0), min(b[1] + mg, H), max(b[2] - mg, 0), min(b[3] + mg, W)
    z = np.asarray(read(A, B, Cc, E), np.float32)
    good = (z > NO_DATA) | (z == SEA)
    tile = t
    ti = np.arange(A, B) // tile
    tj = np.arange(Cc, E) // tile
    insel = np.ones(z.shape, np.bool_)
    for i in np.unique(ti):
        for j in np.unique(tj):
            if (int(i), int(j)) not in sel:
                insel[np.ix_(ti == i, tj == j)] = False
    # a sample beside a tile not selected counts as out: a 1 m cell of a model cell may lie up to a sample
    # beyond the samples it was decided on, and in a tile not flooded it would be a hole
    p_ = np.pad(insel, 1, constant_values=True)
    h_, w_ = insel.shape
    for dy in (-1, 0, 1):
        for dx in (-1, 0, 1):
            insel &= p_[1 + dy:1 + dy + h_, 1 + dx:1 + dx + w_]
    good &= insel
    key = cells.keys(A, B, Cc, E).ravel()
    flat, first, inv = np.unique(key, return_index=True, return_inverse=True)
    bad = np.zeros(len(flat), np.bool_)
    np.logical_or.at(bad, inv, ~good.ravel())
    fr, fc = np.divmod(first, E - Cc)
    mine = (fr + A >= b[0]) & (fr + A < b[1]) & (fc + Cc >= b[2]) & (fc + Cc < b[3])
    cov = flat[mine & ~bad]
    if not len(cov):
        return 0, 0, np.zeros((0, 0), np.bool_)
    R, C = cov // WORLD_W, cov % WORLD_W
    R0, C0 = int(R.min()), int(C.min())
    if C.max() - C0 > WORLD_W // 2:         # across 180°: columns past it
        C = np.where(C < WORLD_W // 2, C + WORLD_W, C)
        C0 = int(C.min())
    m = np.zeros((int(R.max()) - R0 + 1, int(C.max()) - C0 + 1), np.bool_)
    m[R - R0, C - C0] = True
    return R0, C0, m


def inside(cells, sel, tile, H, W, k):
    """
    Which model cells tile `k` puts in the lidar region: those whose first sample lies in the tile and every
    sample of which lies at least a sample inside the selected tiles (`coverage`'s rule without the data),
    as (R0, C0, mask). The lidar region is these cells whole: its 1 m cells read the lidar where it has
    ground and the model cell's height where not (`lidar_reader`), so the regions meet only at the outline
    of the selected tiles, never round each lake and gap inside it (2026-12-17: JOIN round every uncovered
    cell kept billions of nodes open through the merges).
    """
    t = tile // SAMPLE
    H, W = -(-H // SAMPLE), -(-W // SAMPLE)
    mg = -(-MARGIN // SAMPLE)
    b = (k[0] * t, min((k[0] + 1) * t, H), k[1] * t, min((k[1] + 1) * t, W))
    A, B, Cc, E = max(b[0] - mg, 0), min(b[1] + mg, H), max(b[2] - mg, 0), min(b[3] + mg, W)
    ti = np.arange(A, B) // t
    tj = np.arange(Cc, E) // t
    insel = np.ones((B - A, E - Cc), np.bool_)
    for i in np.unique(ti):
        for j in np.unique(tj):
            if (int(i), int(j)) not in sel:
                insel[np.ix_(ti == i, tj == j)] = False
    p_ = np.pad(insel, 1, constant_values=True)
    h_, w_ = insel.shape
    good = insel.copy()
    for dy in (-1, 0, 1):
        for dx in (-1, 0, 1):
            good &= p_[1 + dy:1 + dy + h_, 1 + dx:1 + dx + w_]
    key = cells.keys(A, B, Cc, E).ravel()
    flat, first, inv = np.unique(key, return_index=True, return_inverse=True)
    bad = np.zeros(len(flat), np.bool_)
    np.logical_or.at(bad, inv, ~good.ravel())
    fr, fc = np.divmod(first, E - Cc)
    mine = (fr + A >= b[0]) & (fr + A < b[1]) & (fc + Cc >= b[2]) & (fc + Cc < b[3])
    ins = flat[mine & ~bad]
    if not len(ins):
        return 0, 0, np.zeros((0, 0), np.bool_)
    R, C = ins // WORLD_W, ins % WORLD_W
    R0, C0 = int(R.min()), int(C.min())
    if C.max() - C0 > WORLD_W // 2:
        C = np.where(C < WORLD_W // 2, C + WORLD_W, C)
        C0 = int(C.min())
    m = np.zeros((int(R.max()) - R0 + 1, int(C.max()) - C0 + 1), np.bool_)
    m[R - R0, C - C0] = True
    return R0, C0, m


def _inside_job(args):
    return (args, *inside(*_INS, args))


def inside_cells(cells, sel, tile, H, W, jobs=1, log=None):
    """ `inside` over every selected tile, as a `Covered`. Geometry only: cheap, not kept. """
    global _INS
    _INS = (cells, sel, tile, H, W)
    parts = []
    todo = sorted(sel)
    bar = None
    if log:
        from tqdm import tqdm
        bar = tqdm(total=len(todo), unit='tile', desc='inside', file=sys.stdout, dynamic_ncols=True, mininterval=5)
    if jobs > 1 and len(todo) > 1:
        import multiprocessing
        with multiprocessing.get_context('fork').Pool(jobs) as pool:
            for k, R0, C0, m in pool.imap_unordered(_inside_job, todo, chunksize=8):
                parts.append((R0, C0, m))
                if bar is not None:
                    bar.update(1)
    else:
        for k in todo:
            parts.append(inside(cells, sel, tile, H, W, k))
            if bar is not None:
                bar.update(1)
    if bar is not None:
        bar.close()
    return Covered.from_tiles(parts)


def coverage_name(folder, fingerprint, sel, tile, H, W, k):
    b = (k[0] * tile, min((k[0] + 1) * tile, H), k[1] * tile, min((k[1] + 1) * tile, W))
    fp = fingerprint(b[0] - MARGIN, b[1] + MARGIN, b[2] - MARGIN, b[3] + MARGIN)
    if fp is None:
        return None
    mask = ''.join('1' if (k[0] + dy, k[1] + dx) in sel else '0' for dy, dx in catchments.NEIGHBOURS)
    h = hashlib.sha256(f'{fp}|{mask}|{tile}|{H}|{W}|{k}|{_code()}'.encode()).hexdigest()[:32]
    return os.path.join(folder, h[:2], f'{h}.npz')


def covered_tiles(read, cells, sel, tile, H, W, folder, fingerprint, jobs=1, log=None):
    """ Every selected tile's coverage (`coverage`), each kept in `folder` under its fingerprint:
    {tile: file}, the tiles with no data left out. """
    names = {}
    for k in sorted(sel):
        f = coverage_name(folder, fingerprint, sel, tile, H, W, k)
        if f is not None:
            names[k] = f
    todo = [(k, f) for k, f in names.items() if not os.path.exists(f)]
    if log:
        log(f'coverage: {len(names)} tiles with data, {len(todo)} to read')
    global _COV
    _COV = (read, cells, sel, tile, H, W)
    bar = None
    if log:
        from tqdm import tqdm
        bar = tqdm(total=len(todo), unit='tile', desc='coverage', file=sys.stdout, dynamic_ncols=True, mininterval=5)
    if jobs > 1 and len(todo) > 1:
        import multiprocessing
        with multiprocessing.get_context('fork').Pool(jobs) as pool:
            for _ in pool.imap_unordered(_cov_job, todo, chunksize=1):
                if bar is not None:
                    bar.update(1)
    else:
        for t in todo:
            _cov_job(t)
            if bar is not None:
                bar.update(1)
    if bar is not None:
        bar.close()
    return names


def load_covered(names):
    parts = []
    for f in names.values():
        d = np.load(f)
        parts.append((int(d['R0']), int(d['C0']), np.unpackbits(d['bits'], count=int(np.prod(d['shape'])))
                      .reshape(tuple(d['shape'])).astype(np.bool_)))
    return Covered.from_tiles(parts)


def _cov_job(args):
    k, f = args
    read, cells, sel, tile, H, W = _COV
    R0, C0, m = coverage(read, cells, sel, tile, H, W, k)
    os.makedirs(os.path.dirname(f), exist_ok=True)
    tmp = f'{f}.{os.getpid()}.tmp.npz'
    np.savez_compressed(tmp, R0=R0, C0=C0, shape=np.array(m.shape), bits=np.packbits(m.ravel()))
    os.replace(tmp, f)


def _code():
    import inspect
    return hashlib.sha256((inspect.getsource(ModelCells) + inspect.getsource(coverage)
                           + repr((MARGIN, STEP, ARC, SAMPLE))).encode()).hexdigest()[:16]


def lidar_reader(read, cells, covered, ins, model):
    """ `read` (`joint.reader`, the model left out, the sea SEA) in the lidar region (`ins`, `inside_cells`),
    JOIN beyond it. In a model cell the lidar covers (`covered`) a cell this window reads no ground at takes
    the lowest lidar beside it (`fill_holes`); in one it does not, the model cell's height (`model`, a world
    reader from 90° N, 180° W, heights as given), the lidar's ground kept wherever it has some. """

    def out(a, b, c, e):
        z = np.asarray(read(a, b, c, e), np.float32).copy()
        key = cells.keys(a, b, c, e)
        cov = covered.at(key)
        fill_holes(z, cov)
        gap = ins.at(key) & ~cov & (z <= NO_DATA) & (z != SEA)
        if gap.any():
            k = key[gap]
            R, C = k // WORLD_W, k % WORLD_W
            r0, c0 = int(R.min()), int(C.min())
            if C.max() - c0 > WORLD_W // 2:
                raise NotImplementedError('a lidar window across 180°')
            m = model(r0, int(R.max()) + 1, c0, int(C.max()) + 1)
            v = m[R - r0, C - c0]
            z[gap] = np.where(v > NO_DATA, v - LIFT, v)
        rest = cov & (z <= NO_DATA) & (z != SEA)
        if rest.any():
            fill_rest(z, key, rest, read, cells, covered, a, b, c, e)
        z[~ins.at(key)] = JOIN
        return z
    return out


def fill_rest(z, key, rest, read, cells, covered, a, b, c, e):
    """
    The holes `fill_holes` left in covered model cells (2026-12-18: the 4 m reading that decided the coverage
    reaches a few cells further into a data edge than the 1 m one, and the one cell left unknown flagged
    border every top whose ground held it, Sněžka's among them): each takes the lowest lidar ground of its
    own model cell, read whole (MARGIN round the window), so never a top and the same in every window.
    Anything still unknown takes the lowest neighbour, as `fill_holes`. In place.
    """
    A, C = max(a - MARGIN, 0), max(c - MARGIN, 0)
    zz = np.asarray(read(A, b + MARGIN, C, e + MARGIN), np.float32)
    kk = cells.keys(A, b + MARGIN, C, e + MARGIN)
    g = (zz > NO_DATA) & covered.at(kk)
    if g.any():
        k, v = kk[g], zz[g]
        o = np.argsort(k, kind='stable')
        k, v = k[o], v[o]
        start = np.flatnonzero(np.r_[True, k[1:] != k[:-1]])
        uk, low = k[start], np.minimum.reduceat(v, start)
        want = key[rest]
        i = np.searchsorted(uk, want)
        i = np.minimum(i, len(uk) - 1)
        hit = uk[i] == want
        vals = z[rest]
        vals[hit] = low[i[hit]]
        z[rest] = vals
    left = rest & (z <= NO_DATA) & (z != SEA)
    if left.any():
        fill_holes(z, left, rounds=64)


def fill_holes(z, cov, rounds=3):
    """
    The cells of covered model cells this window reads no ground at, though the reading that decided the
    coverage did (GDAL reads the edge of a source's data a little differently per window), take the lowest
    lidar ground beside them: never a top of their own. What is still a hole after `rounds` stays no data.
    In place; returns how many cells were filled.
    """
    n = 0
    for _ in range(rounds):
        hole = cov & (z <= NO_DATA) & (z != SEA)
        if not hole.any():
            break
        g = np.where(z > NO_DATA, z, np.inf)
        p = np.pad(g, 1, constant_values=np.inf)
        h, w = z.shape
        low = np.min([p[1 + dy:1 + dy + h, 1 + dx:1 + dx + w] for dy in (-1, 0, 1) for dx in (-1, 0, 1)
                      if dy or dx], axis=0)
        f = hole & np.isfinite(low)
        z[f] = low[f]
        n += int(f.sum())
    return n


def model_reader(north, west, covered):
    """ The model's windows (`catchments.world_reader`), heights as given (the lift taken off), and JOIN at
    every model cell of the lidar region (`covered`: here `inside_cells`). """
    base = catchments.world_reader(north, west)
    R0, C0 = (90 - north) * ARC, (west + 180) * ARC

    def read(a, b, c, e):
        z = base(a, b, c, e).copy()
        ground = z > NO_DATA
        z[ground] -= LIFT
        z[covered.window(R0 + a, R0 + b, C0 + c, C0 + e)] = JOIN
        return z
    return read


def model_fingerprinter(north, west, covered):
    """ What decides a model window: the degree tiles it reads (their files' sizes and times) and the
    covered cells in it. """
    R0, C0 = (90 - north) * ARC, (west + 180) * ARC

    def fp(a, b, c, e):
        parts = []
        for ty in range(max(a, 0) // ARC, (b - 1) // ARC + 1):
            for tx in range(max(c, 0) // ARC, (e - 1) // ARC + 1):
                lat, lon = north - ty - 1, (west + tx + 180) % 360 - 180
                for f in (catchments.model_tile(lat, lon), catchments._glo_name(lat, lon, 'WBM'),
                          catchments._glo90_name(lat, lon, 'DEM')):
                    parts.append(joint._stat(f))
        m = covered.window(R0 + max(a, 0), R0 + b, C0 + max(c, 0), C0 + e)
        parts.append(hashlib.sha256(np.packbits(m).tobytes()).hexdigest() if m.any() else 'none')
        return '\n'.join(parts)
    return fp


def cross_pairs(block, cells, W, covered, north, west, Hm, Wm, off):
    """
    The pairs (lidar gid, model gid + `off`) across: each 1 m cell of the lidar region beside the other
    region (the lidar root block's join edge) with the model cell of each neighbour not the lidar's
    (`covered`: the lidar region, `inside_cells`).
    """
    none = np.empty(0, np.int64)
    if block is None:
        return none, none
    edge = block.get('join', {}).get('edge', none)
    if not len(edge):
        return none, none
    r, c = np.divmod(edge, W)
    a, q = [], []
    for dy in (-1, 0, 1):
        for dx in (-1, 0, 1):
            if dy or dx:
                a.append(edge)
                q.append((r + dy) * W + (c + dx))
    a, q = np.concatenate(a), np.concatenate(q)
    k = cells.keys_of(q, W)
    mine = covered.at(k)
    R0, C0 = (90 - north) * ARC, (west + 180) * ARC
    mr, mc = k // WORLD_W - R0, (k % WORLD_W - C0) % WORLD_W
    ok = ~mine & (mr >= 0) & (mr < Hm) & (mc >= 0) & (mc < Wm)
    b = off + mr[ok] * Wm + mc[ok]
    if not ok.any():
        return none, none
    a = a[ok]
    o = np.lexsort((b, a))
    a, b = a[o], b[o]
    first = np.ones(len(a), np.bool_)
    first[1:] = (a[1:] != a[:-1]) | (b[1:] != b[:-1])
    return a[first], b[first]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('lidar_box', help='S,N,W,E (degrees): the lidar flooded within it')
    ap.add_argument('model_box', help='S,N,W,E (whole degrees): the model around it')
    ap.add_argument('out')
    ap.add_argument('--thr-lidar', type=float, default=10.0)
    ap.add_argument('--thr-model', type=float, default=100.0)
    ap.add_argument('--tile', type=int, default=5000)
    ap.add_argument('--model-tile', type=int, default=5000)
    ap.add_argument('--jobs', type=int, default=10)
    ap.add_argument('--store', default=joint.STORE)
    ap.add_argument('--burn', help="OSM summits to burn into the model, as `catchments.py world --burn`")
    ap.add_argument('--line-cutoff', type=float, default=100.0)
    ap.add_argument('--coverage-only', action='store_true', help='only decide which model cells the lidar covers')
    ap.add_argument('--model-only', action='store_true', help='the model alone, the lidar left out (a baseline)')
    ap.add_argument('--refill', help='JSON [[i, j], …]: lidar tiles to flood again for `fill_rest`')
    ap.add_argument('--refill2', help='JSON [[i, j], …]: lidar tiles to flood again for `joint.correction`\'s fix '
                                      '(a source\'s ground at the edge of its height grid, 2026-12-18)')
    a = ap.parse_args()
    log = lambda m: print(m, flush=True)
    t0 = time.time()
    joint.SOURCES.clear()
    joint.SOURCES.update(s for s in joint.ALL_SOURCES if s != 'FABDEM')
    joint.SEA_AS_SEA = True
    if a.burn:
        catchments._BURN = catchments.load_burns(a.burn)

    # the lidar: joint.py's frame and the box's tiles
    s, n, w, e = (float(v) for v in a.lidar_box.split(','))
    bx0, by0, bH, bW = joint.grid(s, n, w, e, 1.0)
    x0, y0 = joint.FRAME_X0, joint.FRAME_Y0
    H = W = joint.frame(1.0, a.tile)
    r0, c0 = round(y0 - by0), round(bx0 - x0)
    sel = {(i, j) for i in range(r0 // a.tile, (r0 + bH - 1) // a.tile + 1)
           for j in range(c0 // a.tile, (c0 + bW - 1) // a.tile + 1)}
    cells = ModelCells(x0, y0, 1.0)
    base = joint.reader(x0, y0, 1.0)
    fpl = joint.fingerprinter(x0, y0, 1.0)
    if a.model_only:
        sel = set()
    if a.tile % SAMPLE:
        ap.error(f'--tile must be a multiple of {SAMPLE}')
    names = covered_tiles(joint.reader(x0, y0, float(SAMPLE)), ModelCells(x0, y0, float(SAMPLE)), sel, a.tile, H, W,
                          os.path.join(a.store, 'coverage'), fpl, a.jobs, log)
    covered = load_covered(names)
    log(f'{len(covered)} model cells the lidar covers, in {len(covered.deg)} degrees ({time.time() - t0:.0f} s)')
    if a.coverage_only:
        return
    sel = set(names)            # the tiles with lidar data: the lidar region lies within them
    ins = inside_cells(ModelCells(x0, y0, float(SAMPLE)), sel, a.tile, H, W, a.jobs, log)
    log(f'{len(ins)} model cells in the lidar region, {len(ins) - len(covered)} of them read from the model '
        f'where the lidar has no ground ({time.time() - t0:.0f} s)')

    # The reader's code as of the run of 2026-12-17 (products/hetero-2026-12-16/run5.sh), frozen: `fill_rest`
    # changes only tiles with holes left in covered cells, and those (`--refill`, found from the stored tiles'
    # contact with holes) are salted instead, so the rest keep their stored floods. Change this whenever the
    # reader changes for every tile.
    fill_code = '9a83bfbd9a7b7588'
    refill = set()
    if a.refill:
        refill = {tuple(k) for k in json.load(open(a.refill))}
    refill2 = set()
    if a.refill2:
        refill2 = {tuple(k) for k in json.load(open(a.refill2))}

    def fp_lidar(aa, bb, cc, ee):
        # a window's own files, and the coverage of the tiles round it (which decides its JOIN cells)
        f = fpl(aa, bb, cc, ee) or 'no lidar'
        k = ((aa + bb) // 2 // a.tile, (cc + ee) // 2 // a.tile)
        if k in refill:
            f += '|refill1'
        if k in refill2:
            f += '|refill2'
        ks = {(i, j) for i in range(max(aa - MARGIN, 0) // a.tile, (bb + MARGIN - 1) // a.tile + 1)
              for j in range(max(cc - MARGIN, 0) // a.tile, (ee + MARGIN - 1) // a.tile + 1)}
        return f + '|hetero2 ' + _code() + ' ' + fill_code + ' ' + gap_model + ' ' + ' '.join(os.path.basename(names[k]) for k in sorted(ks) if k in names)

    # joint's reader code (`joint.salt`) as of run6 (2026-12-18), frozen like `fill_code`: `joint.correction`'s fix
    # changes only the tiles at the edge of a source's height grid, and those (`--refill2`) are salted instead.
    # Use `joint.salt(1.0)` again whenever the reader changes for every tile.
    salt = 'v2 2b14475a549a3add 1.0' + ' hetero'
    gap_model = f'{catchments.MODEL} {LIFT} burn={a.burn}'
    lid = dict(rec=catchments._gather([], [])[0], block=None, W=W, H=H)
    if not a.model_only:
        lid, lstats = run_store(lidar_reader(base, cells, covered, ins, catchments.world_reader(90, -180)), fp_lidar, a.store, H, W, a.tile,
                                a.thr_lidar, tiles=sel, salt=salt, log=log, jobs=a.jobs, keep=True,
                                name=f'hetero-lidar-{os.path.splitext(os.path.basename(a.out))[0]}')
    log(f'lidar: {len(lid["rec"]["top"])} tops settled in it ({time.time() - t0:.0f} s)')

    # the model around it
    ms, mn, mw, me = (int(v) for v in a.model_box.split(','))
    Hm, Wm = (mn - ms) * ARC, (me - mw) * ARC
    mod, mstats = run_store(model_reader(mn, mw, ins), model_fingerprinter(mn, mw, ins), a.store, Hm, Wm,
                            a.model_tile, a.thr_model, salt=f'hetero-model {catchments.MODEL} {LIFT}', log=log,
                            jobs=a.jobs, keep=True, name=f'hetero-model-{os.path.splitext(os.path.basename(a.out))[0]}')
    log(f'model: {len(mod["rec"]["top"])} tops settled in it ({time.time() - t0:.0f} s)')

    off = H * W
    pa, pb = cross_pairs(lid['block'], cells, W, ins, mn, mw, Hm, Wm, off)
    log(f'{len(pa)} pairs across')
    rec, jstats = join([(lid, 0), (mod, off)], (pa, pb))
    par, ta, tb = walk(rec['top'], rec['col'], rec['hz'], rec['cz'], rec['far'])
    proven = walk_settled(rec['top'], rec['col'], rec['hz'], rec['cz'], rec['far'], rec['border'], rec['weak'])
    line = walk_line(rec['top'], rec['col'], rec['hz'], rec['cz'], rec['far'], a.line_cutoff)
    log(f'{time.time() - t0:.0f} s: {len(rec["top"])} tops, {int((~rec["border"]).sum())} settled, '
        f'{int(proven.sum())} with their parent proven; {len(ta)} ties')

    from pyproj import Transformer
    back = Transformer.from_crs(joint.CRS, 'EPSG:4326', always_xy=True)

    def ll(g):
        g = int(g)
        if g >= off:
            r, c = divmod(g - off, Wm)
            return [round(mn - r / ARC, 7), round((mw + c / ARC + 180) % 360 - 180, 7)]
        r, c = divmod(g, W)
        lo, la = back.transform(x0 + c + 0.5, y0 - r - 0.5)
        return [round(la, 7), round(lo, 7)]

    # a lidar-frame top or col in a model cell the lidar does not cover whole may stand on the model's height
    def gaps(g):
        g = np.asarray(g, np.int64)
        out = np.zeros(len(g), np.bool_)
        m = (g >= 0) & (g < off)
        if m.any():
            out[m] = ~covered.at(cells.keys_of(g[m], W))
        return out
    top_gap, col_gap = gaps(rec['top']), gaps(rec['col'])
    region = lambda g, gap: 'model' if g >= off else ('gap' if gap else 'lidar')
    prom = np.where(rec['col'] >= 0, rec['hz'] - rec['cz'], rec['hz'])
    res = []
    for i in range(len(rec['top'])):
        x = dict(top=ll(rec['top'][i]), h=round(float(rec['hz'][i]), 2), prom=round(float(prom[i]), 2),
                 region=region(rec['top'][i], top_gap[i]), border=bool(rec['border'][i]), parent_proven=bool(proven[i]))
        if rec['col'][i] >= 0:
            x.update(col=ll(rec['col'][i]), col_h=round(float(rec['cz'][i]), 2), col_region=region(rec['col'][i], col_gap[i]))
        if par[i] >= 0:
            x['parent'] = ll(par[i])
        if line[i] >= 0:
            x['line'] = ll(line[i])
        res.append(x)
    np.savez_compressed(os.path.splitext(a.out)[0] + '.npz', **{k: v for k, v in rec.items()},
                        top_gap=top_gap, col_gap=col_gap, off=off, W=W, Wm=Wm, north=mn, west=mw, x0=x0, y0=y0)
    st = dict(lidar_box=a.lidar_box, model_box=a.model_box, thr_lidar=a.thr_lidar, thr_model=a.thr_model,
              covered=len(covered), inside=len(ins), pairs=int(len(pa)), tops=len(res), settled=int((~rec['border']).sum()),
              parent_proven=int(proven.sum()), ties=len(ta), seconds=round(time.time() - t0),
              source=f'lidar ({", ".join(sorted(joint.SOURCES))}) wherever it has ground, '
                     f'{catchments.model_name()} in its gaps and beyond; heights EGM2008')
    with open(a.out, 'w') as f:
        json.dump(dict(stats=st, summits=res), f)
    log(f'-> {a.out}')


if __name__ == '__main__':
    main()
