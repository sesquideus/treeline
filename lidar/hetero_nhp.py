"""
The nearest higher point (NHP) of every top of a `hetero.py` run, on the graph's own terrain: the lidar
(`terrain.LidarTerrain`, heights on EGM2008) and GEDTM30 (`terrain.ModelTerrain`) wherever the lidar does not
cover a model cell whole (`hetero` coverage, the run's own): the lidar decides inside its coverage. The lidar as the
graph's reader had it: one survey per cell (`Chooser`), spikes filtered (`despiked`), on each survey's own grid.

    cd lidar && uv run --project .. --group lidar python hetero_nhp.py RUN.json OUT_DIR --jobs 12

The search (`isolation.search`) is bounded by the nearest higher top of the run itself: any top higher than this
one is higher ground, so the NHP lies no farther (the user, 2026-12-19). A top's own height is the terrain's
highest cell within a few metres of it (the run's height rounded to the centimetre, a source a centimetre
higher), and higher is higher by `isolation.EPS`.

OUT_DIR/chunks/*.npz hold the results as they come (a cut-off run resumes); OUT_DIR/nhp.npz all of them in the
run's order: top_lat, top_lon (where the distance is measured from: a lidar top's highest cell in its own survey),
top_h (the top's own height in the lidar: well above the run's, the run's top is no top in the lidar: a ledge),
nhp_lat, nhp_lon, metres (NaN where none), source ('model' or the lidar source's key), status
(0 ok, 1 none higher in the data, 2 beyond the data: the edge of the model box is nearer than what was found).
"""
import argparse
import json
import math
import os
import sys
import time

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import hetero  # noqa: E402
import isolation  # noqa: E402
import joint  # noqa: E402
import terrain as tm  # noqa: E402

OK, NONE, BEYOND = 0, 1, 2
isolation.contour_samples.__defaults__ = (16,)     # n: points per square edge (64 in isolation.py)
MODEL_BOX = (-18, -35, 180, 82)        # lon0, lat0, lon1, lat1: the run's model box, cut at 180°
LIDAR_BOX = (2.9, 42.8, 24.7, 55.3)
RADIUS_LIDAR = 3.0                     # m: a top's own height, the highest cell this near
RADIUS_MODEL = 1.0                     # a model top is on its cell's centre; 20 m reaches the next cell east
R_EARTH = 6371008.8


class Bounded(dict):
    """ A dict that forgets its oldest entries beyond `size`. """

    def __init__(self, size):
        super().__init__()
        self.size = size

    def __setitem__(self, k, v):
        super().__setitem__(k, v)
        while len(self) > self.size:
            del self[next(iter(self))]


class MaskedModel(tm.ModelTerrain):
    """ GEDTM30 without the cells the lidar covers whole. """

    def __init__(self, box, covered, **kw):
        super().__init__(box, **kw)
        self.covered = covered
        self._summ = Bounded(1500)      # the tiles' 12" maxima opened, 360 kB each


    SUPER = 8           # degrees a side of the boxes above the tiles

    def holes(self):
        return []       # the edge is the box's; GEDTM30's empty tiles (sea) are no hole

    def mask_summaries(self, jobs=1):
        """ The 12" maxima of the tiles the lidar covers in part, over the cells it does not cover: so a search
        never opens a leaf the lidar covers whole (reading a 52 MB tile to mask it all away). """
        keys = [(89 - dr, dc - 180) for dr, dc in self.covered.deg]
        global _MASK
        _MASK = self
        import multiprocessing
        with multiprocessing.get_context('fork').Pool(jobs) as pool:
            self._masked = dict(zip(keys, pool.map(_masked_summary, keys, chunksize=1)))

    def summary(self, lat, lon):
        m = getattr(self, '_masked', {})
        if (lat, lon) in m:
            return m[(lat, lon)]
        return super().summary(lat, lon)

    def roots(self):
        """ Boxes of SUPER degrees, each with its tiles' highest 12" maximum (the summaries, read once). """
        if getattr(self, '_sroots', None) is None:
            sup = {}
            for b, _, node in super().roots():
                _, la, lo = node
                s_ = self.summary(la, lo)
                if s_ is None or not np.isfinite(s_).any():
                    continue
                zmax = float(s_.max())
                self._summ.pop((la, lo), None)          # 360 kB each: not kept for the whole box
                k = (la // self.SUPER, lo // self.SUPER)
                sup.setdefault(k, []).append((b, zmax, node))
            self._sroots = [((min(b[0] for b, _, _ in v), min(b[1] for b, _, _ in v), max(b[2] for b, _, _ in v),
                              max(b[3] for b, _, _ in v)), max(z for _, z, _ in v), ('S', k)) for k, v in sup.items()]
            self._super = sup
        return self._sroots

    def children(self, node):
        if node[0] == 'S':
            return self._super[node[1]]
        return super().children(node)

    def window(self, gr0, gc0, h, w):
        z = super().window(gr0, gc0, h, w)
        rr, cc = np.mgrid[gr0:gr0 + h, gc0:gc0 + w]
        key = rr.astype(np.int64) * hetero.WORLD_W + (cc % hetero.WORLD_W)
        z[self.covered.at(key)] = np.nan
        return z


_MASK = None


def _masked_summary(k):
    la, lo = k
    T = _MASK
    p = T.tile_path(la, lo)
    if not os.path.exists(p):
        return None
    z = T.catchments.read_model(p)
    z[T.covered.deg[(89 - la, lo + 180)]] = np.nan
    n = tm.ARC // T.LEAF
    with np.errstate(all='ignore'):
        m = np.fmax.reduce(np.fmax.reduce(z.reshape(n, T.LEAF, n, T.LEAF), axis=3), axis=1)
    return np.where(np.isfinite(m), m, -np.inf).astype(np.float32)


class Chooser:
    """
    Which survey the graph's reader (`joint.reader`) takes where several overlap: the one at home (its country's
    OSM outline, `joint.HOME`) before any other, then `joint.ORDER`; within one name of the reader (Germany's
    states, all `DE` there), the order of `sources.py`. A search over every survey at once would take the higher
    of two (Sněžka in the Polish sheets, Mont Blanc in Aosta's) and find a summit's own top in the other survey
    as its nearest higher ground.
    """

    NAMES = {'PL-EVRF': 'PLE', 'PL-KRON86': 'PL'}

    def __init__(self, L):
        from pyproj import Transformer
        import shapely
        self.L = L
        order = [o[1] for o in joint.ORDER]
        self.rank, self.homes = [], []
        for si, s_ in enumerate(L.src):
            k = s_['key']
            name = self.NAMES.get(k, 'DE' if k.startswith('DE-') else k)
            self.rank.append((order.index(name) if name in order else len(order), si))
            codes = joint.HOME.get(name, ())
            g = [o for o in joint.home_outlines(codes)] if codes else []
            u = shapely.union_all(g) if g else None
            if u is not None:
                shapely.prepare(u)
            self.homes.append(u)
        self.fwd = Transformer.from_crs('EPSG:4326', joint.CRS, always_xy=True)

    def _home(self, si, x, y):
        import shapely
        g = self.homes[si]
        return np.zeros(x.shape, np.bool_) if g is None else shapely.contains_xy(g, x, y)

    def drop(self, si, lon, lat):
        """ Of survey `si`'s cells at (lon, lat), those another survey that the reader takes first has data at. """
        lon, lat = np.asarray(lon, np.float64), np.asarray(lat, np.float64)
        out = np.zeros(lon.shape, np.bool_)
        b = (lon.min(), lat.min(), lon.max(), lat.max())
        others = []
        for sj, s_ in enumerate(self.L.src):
            if sj == si:
                continue
            ll = s_['ll']
            m = (ll[:, 0] <= b[2]) & (ll[:, 2] >= b[0]) & (ll[:, 1] <= b[3]) & (ll[:, 3] >= b[1])
            if m.any():
                others.append((sj, np.flatnonzero(m)))
        if not others:
            return out
        x, y = self.fwd.transform(lon, lat)
        x, y = np.asarray(x), np.asarray(y)
        hi = self._home(si, x, y)
        for sj, rows in others:
            hj = self._home(sj, x, y)
            first = (hj & ~hi) | ((hj == hi) & (self.rank[sj] < self.rank[si]))
            first &= ~out
            if first.any():
                out[first] |= self.present(sj, rows, lon[first], lat[first])
        return out

    def present(self, sj, rows, lon, lat):
        """ Whether survey `sj` has data at each point (its nearest pixel). """
        L = self.L
        s_ = L.src[sj]
        out = np.zeros(lon.shape, np.bool_)
        for fid in np.unique(s_['fid'][rows]):
            f = L.files[(s_['key'], int(fid))]
            x, y = tm.from_lonlat(f['epsg']).transform(lon, lat)
            a, _, x0, _, e, y0 = f['transform']
            c = np.floor((np.asarray(x) - x0) / a).astype(np.int64)
            r = np.floor((np.asarray(y) - y0) / e).astype(np.int64)
            ok = (r >= 0) & (r < f['height']) & (c >= 0) & (c < f['width']) & ~out
            if not ok.any():
                continue
            from rasterio.windows import Window
            r0, r1, c0, c1 = int(r[ok].min()), int(r[ok].max()) + 1, int(c[ok].min()), int(c[ok].max()) + 1
            ds = L.dataset(sj, int(fid))
            v = ds.read(1, window=Window(c0, r0, c1 - c0, r1 - r0), boundless=True, fill_value=ds.nodata)
            vv = v[r[ok] - r0, c[ok] - c0]
            nd = ds.nodata
            has = np.isfinite(vv) if nd is None else (vv != nd)
            if np.issubdtype(vv.dtype, np.floating):
                has &= np.isfinite(vv) & (vv > -1000)
            out[np.flatnonzero(ok)[has]] = True
        return out


DROP = 5.0           # m: a summit's own ground reaches this far below its top (at most half its prominence)
SPAN = (60.0, 400.0)  # m: the window round a top, widened while its ground reaches the edge


def own_top(L, ch, lon, lat, radius, h=None, prom=None, drop=DROP, span=SPAN):
    """
    The survey's own top of a graph top: the highest cell of the summit's own ground in the survey the reader takes
    there, (height, lon, lat, source) or None. Its own ground: the cells joined to the top above `drop` m below it
    (at most half the prominence). The graph's 1 m frame is the survey resampled: of a summit's bumps it can keep
    another one highest (Donon: 1008.79 m where the graph's top is, 1008.9 m in the 0.5 m survey 17 m away, 1008.7
    in the frame); in a graph of P >= 10, higher ground joined to the top less than 10 m down is the top itself.
    """
    first = _own_top(L, ch, lon, lat, radius)
    if first is None:
        return None
    if h is None:
        return first
    dz = min(drop, 0.5 * prom) if prom else drop
    si = next(i for i, s_ in enumerate(L.src) if s_['key'] == first[3])
    w = span[0]
    while True:
        g = _summit_ground(L, ch, si, first[1], first[2], w, min(h, first[0]) - dz)
        if g is None:
            return first
        best, edge = g
        if not edge or w >= span[1]:
            return best if best[0] >= first[0] else first
        w *= 2


def _summit_ground(L, ch, si, lon, lat, w, level):
    """ Survey `si` round (lon, lat), `w` m every way, mosaicked over its tiles on their common grid: the highest
    cell joined to (lon, lat) above `level`, and whether that ground reaches the window's edge. """
    from scipy.ndimage import label
    s_ = L.src[si]
    ref = None
    for _, ri in [x for x in L.rows_at(lon, lat, pad=0.0002) if x[0] == si]:
        fid = int(s_['fid'][ri])
        f = L.files[(s_['key'], fid)]
        x, y = tm.from_lonlat(f['epsg']).transform(lon, lat)
        a, _, x0, _, e, y0 = f['transform']
        c, r = (x - x0) / a, (y - y0) / e
        if 0 <= r < f['height'] and 0 <= c < f['width']:
            ref = (fid, f, r, c)
            break
    if ref is None:
        return None
    fid0, f0, r0, c0 = ref
    a0, _, x00, _, e0, y00 = f0['transform']
    k = int(math.ceil(w / s_['res']))
    pr0, pc0, n = int(r0) - k, int(c0) - k, 2 * k + 1
    z = np.full((n, n), np.nan)
    p0 = None
    pad = w / 111000 / max(math.cos(math.radians(lat)), 0.2)
    seen = set()
    for _, ri in [x for x in L.rows_at(lon, lat, pad=pad) if x[0] == si]:
        fid = int(s_['fid'][ri])
        if fid in seen:
            continue
        seen.add(fid)
        f = L.files[(s_['key'], fid)]
        a, _, x0, _, e, y0 = f['transform']
        if f['epsg'] != f0['epsg'] or abs(a - a0) > 1e-9 or abs(e - e0) > 1e-9:
            continue
        dc, dr = (x00 - x0) / a, (y00 - y0) / e
        if abs(dc - round(dc)) > 0.01 or abs(dr - round(dr)) > 0.01:
            continue                            # not on the common grid
        p = L.read_patch(si, fid, pr0 + round(dr), pc0 + round(dc), n, n)
        if fid == fid0:
            p0 = p
        m = np.isnan(z) & np.isfinite(p.z)
        z[m] = p.z[m]
    if p0 is None:
        return None
    rr, cc = np.mgrid[0:n, 0:n]
    plon, plat = p0.lonlat(rr.ravel(), cc.ravel())
    plon, plat = plon.reshape(n, n), plat.reshape(n, n)
    z[ch.drop(si, plon, plat)] = np.nan
    z = despiked(z)
    lab, _ = label(np.nan_to_num(z, nan=-1e9) > level, structure=np.ones((3, 3)))
    i0 = (int(r0) - pr0, int(c0) - pc0)
    if lab[i0] == 0:
        return None
    own = lab == lab[i0]
    zz = np.where(own, z, -np.inf)
    i = np.unravel_index(np.argmax(zz), zz.shape)
    edge = own[0].any() or own[-1].any() or own[:, 0].any() or own[:, -1].any()
    return (float(zz[i]), float(plon[i]), float(plat[i]), s_['key']), edge


def _own_top(L, ch, lon, lat, radius):
    """ `LidarTerrain.top` over the surveys the reader takes: the highest cell within `radius` m, (height, lon,
    lat, source) or None. """
    best = None
    seen = set()
    for si, ri in L.rows_at(lon, lat, pad=0.001):
        s_ = L.src[si]
        fid = int(s_['fid'][ri])
        if (si, fid) in seen:
            continue
        seen.add((si, fid))
        f = L.files[(s_['key'], fid)]
        x, y = tm.from_lonlat(f['epsg']).transform(lon, lat)
        a, _, x0, _, e, y0 = f['transform']
        c, r = (x - x0) / a, (y - y0) / e
        k = int(math.ceil(radius / s_['res'])) + 1
        if not (-k <= r < f['height'] + k and -k <= c < f['width'] + k):
            continue                            # the next tile's cells count too (a top on a tile's edge)
        k += 1                                  # a cell more round, for the spike filter
        p = L.read_patch(si, fid, int(r) - k, int(c) - k, 2 * k + 1, 2 * k + 1)
        rr, cc = np.mgrid[0:2 * k + 1, 0:2 * k + 1]
        plon, plat = p.lonlat(rr.ravel(), cc.ravel())
        plon, plat = plon.reshape(rr.shape), plat.reshape(rr.shape)
        zz = p.z.copy()
        zz[ch.drop(si, plon, plat)] = np.nan
        zz = despiked(zz)
        d = tm.distances(lon, lat, plon.ravel(), plat.ravel()).reshape(rr.shape)
        z = np.where((d <= radius) & np.isfinite(zz), zz, -np.inf)
        if not np.isfinite(z.max()):
            continue
        i = np.unravel_index(np.argmax(z), z.shape)
        if best is None or z[i] > best[0]:
            best = (float(z[i]), float(plon[i]), float(plat[i]), s_['key'])
    return best


class Union:
    """ Two terrains searched as one; the lidar's cells only from the survey the reader takes (`Chooser`). """

    def __init__(self, *parts, chooser=None):
        self.parts = parts
        self.chooser = chooser
        self.diag = max(p.diag for p in parts)

    def roots(self):
        return [(b, z, (i, n)) for i, p in enumerate(self.parts) for b, z, n in p.roots()]

    def children(self, node):
        i, n = node
        return [(b, z, (i, c)) for b, z, c in self.parts[i].children(n)]

    def is_leaf(self, node):
        return self.parts[node[0]].is_leaf(node[1])

    def patch(self, node):
        p = self.parts[node[0]].patch(node[1])
        if node[0] == 0:
            p.lonlat = affine(p.lonlat, *p.z.shape)
            if self.chooser is not None:
                rr, cc = np.mgrid[0:p.z.shape[0], 0:p.z.shape[1]]
                lo, la = p.lonlat(rr, cc)
                p.z[self.chooser.drop(node[1][1], lo, la)] = np.nan
            p.z = despiked(p.z)
        return p


def despiked(z):
    """ The reader's spike filter (`catchments.despike`) on a lidar patch: a cell more than SPIKE above its second-
    highest neighbour is lowered to it, as the graph had it. The patch's own border, without all its neighbours,
    stays as it is: the search takes higher cells only inside it. """
    from catchments import despike, NO_DATA
    a = np.where(np.isfinite(z), z, NO_DATA).astype(np.float32)
    out, _ = despike(a)
    out = out.astype(np.float64)
    out[~np.isfinite(z)] = np.nan
    return out


def affine(lonlat, h, w):
    """ A patch's pixel → lon/lat as the affine map through three of its corners: a lidar patch is ~70 m, flat
    to well under a millimetre, and the exact map costs a PROJ call for every contour point. """
    r = np.array([0.0, 0.0, h - 1.0])
    c = np.array([0.0, w - 1.0, 0.0])
    lo, la = (np.asarray(v, np.float64) for v in lonlat(r, c))

    def f(rr, cc):
        rr, cc = np.asarray(rr, np.float64), np.asarray(cc, np.float64)
        u, v = cc / max(w - 1.0, 1.0), rr / max(h - 1.0, 1.0)
        return lo[0] + u * (lo[1] - lo[0]) + v * (lo[2] - lo[0]), la[0] + u * (la[1] - la[0]) + v * (la[2] - la[0])
    return f


def unit(lat, lon):
    la, lo = np.radians(lat), np.radians(lon)
    return np.column_stack([np.cos(la) * np.cos(lo), np.cos(la) * np.sin(lo), np.sin(la)])


def nearest_higher_tops(lat, lon, h, log):
    """ Metres to each top's nearest top higher than it (inf for the highest). """
    from scipy.spatial import cKDTree
    xyz = unit(lat, lon)
    tree = cKDTree(xyz)
    out = np.full(len(h), np.inf)
    todo = np.arange(len(h))
    for k in (32, 512, 8192):
        if not len(todo):
            break
        k = min(k, len(h))
        for s in range(0, len(todo), 200000):
            idx = todo[s:s + 200000]
            d, j = tree.query(xyz[idx], k=k)
            higher = h[j] > h[idx][:, None]
            first = np.argmax(higher, axis=1)
            has = higher[np.arange(len(idx)), first]
            chord = d[np.arange(len(idx)), first]
            out[idx[has]] = 2 * R_EARTH * np.arcsin(np.minimum(chord[has] / 2, 1.0))
        todo = todo[~np.isfinite(out[todo])]
        log(f'nearest higher top: {len(todo)} left after k = {k}')
    # the rest: every higher top, brute force (few: the highest round about)
    for i in todo:
        m = h > h[i]
        if m.any():
            chord = np.linalg.norm(xyz[m] - xyz[i], axis=1).min()
            out[i] = 2 * R_EARTH * math.asin(min(chord / 2, 1.0))
    return out


G = {}


def job(args):
    name, idx = args
    T, L, M = G['terrain'], G['lidar'], G['model']
    lat, lon, h, model, bound = G['lat'], G['lon'], G['h'], G['model_top'], G['bound']
    n = len(idx)
    out = dict(idx=idx, nhp_lat=np.full(n, np.nan), nhp_lon=np.full(n, np.nan), metres=np.full(n, np.nan),
               top_h=np.full(n, np.nan), top_lat=np.full(n, np.nan), top_lon=np.full(n, np.nan),
               source=np.zeros(n, 'U12'), status=np.zeros(n, np.int8))
    for k, i in enumerate(idx):
        la, lo = float(lat[i]), float(lon[i])
        own = (M.top(lo, la, RADIUS_MODEL) if model[i] else own_top(L, G['chooser'], lo, la, RADIUS_LIDAR, h=float(h[i]), prom=float(G['prom'][i])))
        t = max(float(h[i]), own[0] if own else -math.inf) + isolation.EPS
        if own and not model[i]:
            # measured from the survey's own highest cell: the graph's top is a cell of the 1 m frame, resampled
            # from it by nearest neighbour, up to 0.7 m off
            lo, la = own[1], own[2]
        out['top_lat'][k], out['top_lon'][k] = la, lo
        out['top_h'][k] = t - isolation.EPS
        lim = bound[i] * 1.006 + 5.0 if math.isfinite(bound[i]) else math.inf
        r = isolation.search(T, lo, la, t, limit=lim)
        if r is None and math.isfinite(lim):
            r = isolation.search(T, lo, la, t)      # the bound missed by a centimetre between two sources
        edge = M.edge_distance(lo, la)
        if r is None:
            # the highest top of the run has none; any other has one, beyond what the data holds
            out['status'][k] = NONE if not math.isfinite(bound[i]) else BEYOND
            continue
        out['nhp_lat'][k], out['nhp_lon'][k], out['metres'][k] = r['lat'], r['lon'], r['metres']
        out['source'][k] = r['source'] if r['source'] != M.name else 'model'
        if edge < r['metres']:
            out['status'][k] = BEYOND
    tmp = name + f'.{os.getpid()}.tmp.npz'
    np.savez(tmp, **out)
    os.replace(tmp, name)
    return n


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('run', help='hetero.py output (RUN.json, RUN.npz beside it)')
    ap.add_argument('out')
    ap.add_argument('--jobs', type=int, default=12)
    ap.add_argument('--chunk', type=int, default=2000)
    ap.add_argument('--store', default='/mnt/data/treeline/store/hetero-2026-12-16')
    ap.add_argument('--tile', type=int, default=5000)
    ap.add_argument('--limit', type=int, help='only this many tops (a trial)')
    ap.add_argument('--only', help='.npy of top indices: only these (a redo into a fresh folder)')
    ap.add_argument('--slice', help='START:COUNT of the tops in search order (a trial)')
    a = ap.parse_args()
    log = lambda m: print(f'{time.strftime("%H:%M:%S", time.gmtime())} {m}', flush=True)
    os.makedirs(os.path.join(a.out, 'chunks'), exist_ok=True)

    run = json.load(open(a.run))['summits']
    lat = np.array([s['top'][0] for s in run])
    lon = np.array([s['top'][1] for s in run])
    h = np.array([s['h'] for s in run])
    model_top = np.array([s['region'] != 'lidar' for s in run])   # a gap top stands on the model's height
    prom = np.array([s['prom'] for s in run])
    del run
    log(f'{len(h)} tops')
    bound = nearest_higher_tops(lat, lon, h, log)

    # the run's coverage: which model cells the lidar covers whole
    joint.SOURCES.clear()
    joint.SOURCES.update(s for s in joint.ALL_SOURCES if s != 'FABDEM')
    s, n, w, e = LIDAR_BOX[1], LIDAR_BOX[3], LIDAR_BOX[0], LIDAR_BOX[2]
    bx0, by0, bH, bW = joint.grid(s, n, w, e, 1.0)
    x0, y0 = joint.FRAME_X0, joint.FRAME_Y0
    H = W = joint.frame(1.0, a.tile)
    r0, c0 = round(y0 - by0), round(bx0 - x0)
    sel = {(i, j) for i in range(r0 // a.tile, (r0 + bH - 1) // a.tile + 1)
           for j in range(c0 // a.tile, (c0 + bW - 1) // a.tile + 1)}
    names = hetero.covered_tiles(joint.reader(x0, y0, float(hetero.SAMPLE)), hetero.ModelCells(x0, y0, float(hetero.SAMPLE)),
                                 sel, a.tile, H, W, os.path.join(a.store, 'coverage'), joint.fingerprinter(x0, y0, 1.0),
                                 a.jobs, log)
    covered = hetero.load_covered(names)
    log(f'{len(covered)} model cells the lidar covers')

    L = tm.LidarTerrain(box=LIDAR_BOX, log=lambda m: None)
    M = MaskedModel(MODEL_BOX, covered, tiles=12)
    M.mask_summaries(a.jobs)
    log(f'{len(M._masked)} model tiles masked where the lidar covers them')
    M.roots(), L.roots()            # built once, before the workers fork
    log('terrain ready')
    ch = Chooser(L)
    G.update(chooser=ch, terrain=Union(L, M, chooser=ch), lidar=L, model=M, lat=lat, lon=lon, h=h, model_top=model_top, bound=bound, prom=prom)

    # chunks of neighbours (a quarter degree, then longitude), so each worker's caches serve them
    order = np.lexsort((lon, np.floor(lon * 4), np.floor(lat * 4)))
    if a.limit:
        order = order[np.linspace(0, len(order) - 1, a.limit).astype(int)]
    if a.only:
        keep = set(np.load(a.only).tolist())
        order = np.array([i for i in order if i in keep], dtype=order.dtype)
    if a.slice:
        st_, n_ = (int(v) for v in a.slice.split(':'))
        order = order[st_:st_ + n_]
    chunks = [(os.path.join(a.out, 'chunks', f'{k:05d}.npz'), order[s:s + a.chunk])
              for k, s in enumerate(range(0, len(order), a.chunk))]
    todo = [c for c in chunks if not os.path.exists(c[0])]
    log(f'{len(chunks)} chunks, {len(todo)} to do')
    from tqdm import tqdm
    import multiprocessing
    t0 = time.time()
    with multiprocessing.get_context('fork').Pool(a.jobs) as pool, \
            tqdm(total=sum(len(c[1]) for c in todo), unit='top', file=sys.stdout, mininterval=10) as bar:
        for m in pool.imap_unordered(job, todo, chunksize=1):
            bar.update(m)
    log(f'searched in {time.time() - t0:.0f} s')

    N = len(h)
    res = dict(nhp_lat=np.full(N, np.nan), nhp_lon=np.full(N, np.nan), metres=np.full(N, np.nan),
               top_h=np.full(N, np.nan), top_lat=np.full(N, np.nan), top_lon=np.full(N, np.nan),
               source=np.zeros(N, 'U12'), status=np.full(N, -1, np.int8))
    for name, _ in chunks:
        d = np.load(name)
        for k in res:
            res[k][d['idx']] = d[k]
    res['bound'] = bound
    np.savez_compressed(os.path.join(a.out, 'nhp.npz'), **res)
    done = res['status'] >= 0
    st = {k: int((res['status'] == v).sum()) for k, v in (('ok', OK), ('none', NONE), ('beyond', BEYOND))}
    m = res['metres'][done & (res['status'] == OK)]
    summary = dict(tops=N, searched=int(done.sum()), **st,
                   from_model=int((res['source'] == 'model').sum()),
                   metres=dict(median=round(float(np.median(m)), 1), p90=round(float(np.percentile(m, 90)), 1),
                               max=round(float(m.max()), 1)) if len(m) else None,
                   within_bound=int((res['metres'][done] <= bound[done] * 1.006 + 5.0).sum()))
    json.dump(summary, open(os.path.join(a.out, 'summary.json'), 'w'), indent=1)
    log(json.dumps(summary))


if __name__ == '__main__':
    main()
