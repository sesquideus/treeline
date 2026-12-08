"""
Spikes in the int-cm lidar: what an agency's ground model kept of a cable, a wire, a mast or a stray point.

A cable car's line in Trentino stood in the 3 December P30 run as 166 tops of P100 or more within 1.5 km: single cells
and tents a cell or two wide, 100-330 m above meadows at 1350 m. `catchments.despike` lowers a cell metres above all but
one of its neighbours; a tent at 0.5 m, read nearest to 1 m, has two such neighbours and stays.

A spike here is a patch standing more than CORE m above the terrain's opening at R_OPEN m (the surface left after
taking away what is narrower than 2 m: a tent, never a rock fin), on ground gentler than MAX_SLOPE degrees
around it (measured 2-5 m out, on the opening; gentler than LOW_SLOPE for one under TALL m). Fins, gendarmes and towers of real rock stand on steeper ground:
Brenta's measured 49-82 degrees, the spikes 7-17. A spike over a cliff (a cable car above a wall) is therefore missed; the
run's needles (a key col within 10 m) say where. The patch is every cell more than EDGE m above the opening
connected to that core, one cell more; filled from around (GDAL's inverse-distance fill, to the cm).

    uv run --group lidar python lidar/spikes.py scan IT-TN OUT.jsonl [--jobs 8]      # read only
    uv run --group lidar python lidar/spikes.py fix OUT.jsonl ORIGINALS [--write] [--tall M --low-slope DEG --keep K.jsonl]

The 4 December scans of the Alps showed real summits as patches too: Üssers Barrhorn's top 28 m above its opening on
36 degrees, Theobaldsklippe's 42 m on 38. Tops beside known summits stood at most 43 m above, the cable spikes 160-940 m.
So the fill was run with `--tall 60 --low-slope 20 --keep NEAR_DB.jsonl` (spikes within 40 m of a database summit):
the steep ones lower than 60 m are left for review.

`fix` writes each patch's mask (1: filled) to `filled/` beside the tiles (or-ed into one already there), appends to
the source's `filled.json` and copies each tile, before its first change, to ORIGINALS/<path under the data's root>.
"""
import argparse
import datetime
import json
import math
import os
import shutil
import sys

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

R_OPEN = 1.0        # m: the opening's radius
CORE = 5.0          # m above the opening
EDGE = 1.0          # m above the opening: the rest of the patch
MAX_SLOPE = 40.0    # degrees: the ground around a spike
TALL = 25.0         # m above the opening: a spike lower than this needs gentler ground,
LOW_SLOPE = 30.0    # degrees (a boulder on a rock slope is not one)
RING = (2.0, 5.0)   # m: where that ground is measured
PAD = 10.0          # m read beyond each tile
WIN = 4096          # cells: a large file is read in windows this size
ND = np.iinfo(np.int32).min


def cell_m(s):
    """A dataset's cell size in metres (the mean of its sides: Italy's mosaics are in degrees)."""
    rx, ry = abs(s.res[0]), abs(s.res[1])
    if s.crs is not None and s.crs.is_geographic:
        lat = math.radians((s.bounds.top + s.bounds.bottom) / 2)
        return (rx * 111320 * math.cos(lat) + ry * 110574) / 2
    return (rx + ry) / 2


def disk(r):
    y, x = np.ogrid[-r:r + 1, -r:r + 1]
    return x * x + y * y <= r * r


def opening(z, nd, r):
    """The grey opening (erosion, then dilation) by a disk of r cells, no data ignored."""
    from scipy import ndimage
    big, fp = 1e12, disk(r)
    e = ndimage.minimum_filter(np.where(nd, big, z), footprint=fp, mode='nearest')
    e = np.where(e >= big / 2, -big, e)
    d = ndimage.maximum_filter(e, footprint=fp, mode='nearest')
    return np.where(nd, np.nan, d)


def detect(z, nd, res):
    """
    The spikes of a window (z in metres, nd: no data, cells of res m): the mask to fill and one record per spike
    (rows, cols, cells, the most above the opening, the top's height, the ground's slope around).
    """
    from scipy import ndimage
    o = opening(z, nd, max(1, round(R_OPEN / res)))
    ex = np.where(nd, 0, z - o)
    lab, n = ndimage.label(ex > EDGE, structure=np.ones((3, 3)))
    mask = np.zeros(z.shape, bool)
    recs = []
    if not n:
        return mask, recs
    mx = ndimage.maximum(ex, lab, np.arange(1, n + 1))
    gy, gx = np.gradient(np.nan_to_num(o, nan=np.nanmean(o) if np.isfinite(o).any() else 0), res)
    slope = np.degrees(np.arctan(np.hypot(gx, gy)))
    r_in, r_out = max(1, round(RING[0] / res)), max(2, round(RING[1] / res))
    objs = ndimage.find_objects(lab)
    for i in np.nonzero(mx > CORE)[0]:
        sl = objs[i]
        a, b = max(sl[0].start - r_out - 1, 0), min(sl[0].stop + r_out + 1, z.shape[0])
        c, e = max(sl[1].start - r_out - 1, 0), min(sl[1].stop + r_out + 1, z.shape[1])
        m = lab[a:b, c:e] == i + 1
        ring = ndimage.binary_dilation(m, iterations=r_out) & ~ndimage.binary_dilation(m, iterations=r_in) & ~nd[a:b, c:e]
        if ring.sum() < 4:
            continue
        s = float(np.median(slope[a:b, c:e][ring]))
        if s >= MAX_SLOPE or (mx[i] < TALL and s >= LOW_SLOPE):
            continue
        grown = ndimage.binary_dilation(m, structure=np.ones((3, 3))) & ~nd[a:b, c:e]
        mask[a:b, c:e] |= grown
        rr, cc = np.nonzero(m)
        recs.append(dict(rows=[int(a + rr.min()), int(a + rr.max())], cols=[int(c + cc.min()), int(c + cc.max())],
                         cells=int(grown.sum()), above=round(float(mx[i]), 2),
                         top=round(float(np.nanmax(np.where(m, z[a:b, c:e], np.nan))), 2), slope=round(s, 1)))
    return mask, recs


# ------------------------------------------------------------------ reading

def native_cells(key):
    """A source's files by 10 km cell, as `joint.index_cells` gives them, in the CRS its files are found by: the tile
    indexes (EPSG:3035; 'DE' for every state), Poland's EVRF2007 sheets and KRON86 tiles (EPSG:2180, from the sheet index
    and the names), Czechia's 2 km tiles (EPSG:3045, from the names). Distances are metres in each."""
    import glob
    import joint
    import sources as _sources
    if key == 'PLE':
        return joint.evrf_sheets()
    named = {'PL': (joint.PL, r'n(\d+)_e(\d+)\.tif$', 10000, lambda m: (int(m[2]) * 1000, int(m[1]) * 1000)),
             'CZ': (joint.CZ, r'(\d+)_(\d+)\.tif$', 2000, lambda m: (int(m[1]) * 1000, int(m[2]) * 1000))}
    if key in named:
        import re
        folder, pat, size, corner = named[key]
        cells = {}
        for f in sorted(glob.glob(os.path.join(folder, '*.tif'))):
            m = re.search(pat, os.path.basename(f))
            if not m:
                continue
            x0, y0 = corner(m)
            for xk in range(int(x0 // 10000), int((x0 + size) // 10000) + 1):
                for yk in range(int(y0 // 10000), int((y0 + size) // 10000) + 1):
                    cells.setdefault((xk, yk), []).append((x0, y0, x0 + size, y0 + size, f))
        return cells
    keys = [s['key'] for s in _sources.SOURCES if s['key'].startswith('DE-')] if key == 'DE' else [key]
    return joint.index_cells(keys)


def units(key, near=None):
    """The pieces to scan: (path, window or None for the whole tile, the path's neighbours for padding); near:
    (lat, lon, km), only the files within that."""
    import joint
    import rasterio
    cells = native_cells(key)
    files = {}
    for fs in cells.values():
        for x0, y0, x1, y1, p in fs:
            files[p] = (x0, y0, x1, y1)
    if near:
        from pyproj import Transformer
        crs = {'PLE': 'EPSG:2180', 'PL': 'EPSG:2180', 'CZ': 'EPSG:3045'}.get(key, 'EPSG:3035')    # as native_cells
        x, y = Transformer.from_crs('EPSG:4326', crs, always_xy=True).transform(near[1], near[0])
        k = near[2] * 1000
        files = {p: v for p, v in files.items() if v[0] < x + k and v[2] > x - k and v[1] < y + k and v[3] > y - k}
    out = []
    for p, (x0, y0, x1, y1) in sorted(files.items()):
        big = is_big(p)       # a tile is a few MB; only a whole-region file is opened to be windowed
        if big:
            with rasterio.open(p) as s:
                H, W = s.height, s.width
            for r in range(0, H, WIN):
                for c in range(0, W, WIN):
                    out.append((p, (r, c, min(WIN, H - r), min(WIN, W - c)), None))
        else:
            nb = [q for q in joint.in_cells(cells, (x0 - 50, y0 - 50, x1 + 50, y1 + 50)) if q != p]
            out.append((p, None, nb))
    return out


def read(unit):
    """A unit's heights in metres, PAD m wider where neighbours or the file have them: (z, nd, res, (r0, c0) of the
    unit's own cells in z, its own shape, the file's transform and CRS)."""
    import rasterio
    from rasterio.windows import Window
    p, win, nb = unit
    with rasterio.open(p) as s:
        res = cell_m(s)
        pad = max(1, math.ceil(PAD / res))
        rx, ry = abs(s.res[0]), abs(s.res[1])
        sc = (s.scales or (1,))[0]
        if win is not None:
            r, c, h, w = win
            r0, c0 = min(r, pad), min(c, pad)
            wn = Window(c - c0, r - r0, min(w + c0 + pad, s.width - (c - c0)), min(h + r0 + pad, s.height - (r - r0)))
            raw = s.read(1, window=wn)
            return raw, sc, res, (r0, c0), (h, w), s, (r, c)
        b, crs, nodata = s.bounds, s.crs, s.nodata
        own = s.read(1)
    if nb:
        from rasterio.merge import merge
        same = []
        for q in nb:
            with rasterio.open(q) as t:
                if t.crs == crs and abs(t.res[0] - rx) < 1e-12 and abs(t.res[1] - ry) < 1e-12:
                    same.append(q)
        z, _ = merge([p] + same, bounds=(b.left - pad * rx, b.bottom - pad * ry, b.right + pad * rx, b.top + pad * ry),
                     res=(rx, ry),
                     nodata=nodata, resampling=rasterio.enums.Resampling.nearest)
        raw = z[0]
        r0 = c0 = pad
    else:
        raw, r0, c0 = own, 0, 0
    return raw, sc, res, (r0, c0), own.shape, None, (0, 0)


def scan_one(unit):
    import rasterio
    try:
        raw, sc, res, (r0, c0), (h, w), _, (wr, wc) = read(unit)
        with rasterio.open(unit[0]) as s:
            nodata = s.nodata
            tr, crs = s.transform, s.crs
        nd = (raw == nodata) | (raw <= ND + 1)
        z = raw.astype(np.float64) * sc
        mask, recs = detect(z, nd, res)
        out = []
        from pyproj import Transformer
        to = Transformer.from_crs(crs, 'EPSG:4326', always_xy=True)
        for d in recs:
            rr = [v - r0 for v in d['rows']]
            cc = [v - c0 for v in d['cols']]
            if rr[1] < 0 or cc[1] < 0 or rr[0] >= h or cc[0] >= w:
                continue            # wholly in the padding: its own tile has it
            # a spike across a tile's edge is listed by each tile it reaches: `fix` fills each one's part
            d['rows'] = [max(rr[0], 0) + wr, min(rr[1], h - 1) + wr]
            d['cols'] = [max(cc[0], 0) + wc, min(cc[1], w - 1) + wc]
            x, y = rasterio.transform.xy(tr, (d['rows'][0] + d['rows'][1]) / 2, (d['cols'][0] + d['cols'][1]) / 2)
            lon, lat = to.transform(x, y)
            out.append(dict(f=unit[0], lat=round(lat, 6), lon=round(lon, 6), **d))
        return out
    except Exception as e:      # noqa: BLE001
        return [dict(f=unit[0], err=repr(e))]


def scan(key, out, jobs, near=None):
    import multiprocessing
    from tqdm import tqdm
    us = units(key, near)
    print(f'{key}: {len(us)} pieces', flush=True)
    n = 0
    with multiprocessing.get_context('fork').Pool(jobs) as pool, open(out, 'w') as o:
        for rs in tqdm(pool.imap_unordered(scan_one, us, chunksize=4), total=len(us), mininterval=30):
            for r in rs:
                o.write(json.dumps(r) + '\n')
                n += 'err' not in r
    print(f'{n} spikes -> {out}', flush=True)


# ------------------------------------------------------------------ fixing

def interpolate(z, kill, nodata):
    from rasterio.fill import fillnodata
    good = ~kill & (z != nodata)
    out = fillnodata(np.where(kill, 0, z).astype(np.float64), mask=good.astype(np.uint8),
                     max_search_distance=200, smoothing_iterations=0)
    out = np.where(kill, np.rint(out), z).astype(z.dtype)
    out[~kill & (z == nodata)] = nodata
    return out


BIG = 200e6     # bytes: a file larger is patched in place, window by window (Slovakia's one file, Austria's 50 km tiles)
BIG_CELLS = 1e8     # cells: so is one this large however well it compresses (8 December: Austria's mostly empty 50 km
                    # tiles, 2.5e9 cells in 14-190 MB, were read whole, 60 GB, and the scan ran away)


def is_big(p):
    import rasterio
    if os.path.getsize(p) > BIG:
        return True
    with rasterio.open(p) as s:
        return s.width * s.height > BIG_CELLS


def _mask_dir(tiles_dir):
    """Where a source's masks go: beside its tiles/ or sheets/ (which the indexes read), else in a filled/ inside."""
    if os.path.basename(tiles_dir) in ('tiles', 'sheets'):
        return os.path.join(os.path.dirname(tiles_dir), 'filled')
    return os.path.join(tiles_dir, 'filled')


def _patch(z, rs, kept, nodata, res, off=(0, 0)):
    """Re-detect around each listed patch of `z` (rows, cols of the file; z starts at `off`) until none is left, a patch
    touching a kept spike left whole: (the cells filled, the filled heights)."""
    from scipy import ndimage
    kill = np.zeros(z.shape, bool)
    out = z
    for _ in range(3):
        new = np.zeros(z.shape, bool)
        for r in rs:
            a, b = max(r['rows'][0] - off[0] - 50, 0), min(r['rows'][1] - off[0] + 51, z.shape[0])
            c, e = max(r['cols'][0] - off[1] - 50, 0), min(r['cols'][1] - off[1] + 51, z.shape[1])
            if a >= b or c >= e:
                continue
            zz = out[a:b, c:e]
            m, _ = detect(zz.astype(np.float64) * 0.01, zz == nodata, res)
            new[a:b, c:e] |= m
        if kept:
            guard = np.zeros(z.shape, bool)
            for k in kept:
                guard[max(k['rows'][0] - off[0] - 3, 0):max(k['rows'][1] - off[0] + 4, 0),
                      max(k['cols'][0] - off[1] - 3, 0):max(k['cols'][1] - off[1] + 4, 0)] = True
            lab, _ = ndimage.label(new)
            new[np.isin(lab, np.unique(lab[guard & new]))] = False
        if not (new & ~kill).any():
            break
        kill |= new
        out = interpolate(z, kill, nodata)
    return kill, out


def _windows(rs, shape, m=120):
    """The listed spikes' surroundings (m cells around each) merged where they meet: [(r0, r1, c0, c1)]."""
    ws = sorted([max(r['rows'][0] - m, 0), min(r['rows'][1] + m + 1, shape[0]),
                 max(r['cols'][0] - m, 0), min(r['cols'][1] + m + 1, shape[1])] for r in rs)
    changed = True
    while changed:
        changed, out = False, []
        for w in ws:
            for o in out:
                if w[0] < o[1] and o[0] < w[1] and w[2] < o[3] and o[2] < w[3]:
                    o[:] = [min(o[0], w[0]), max(o[1], w[1]), min(o[2], w[2]), max(o[3], w[3])]
                    changed = True
                    break
            else:
                out.append(list(w))
        ws = out
    return [tuple(w) for w in ws]


def _fix_big(f, rs, kept, originals, write, log):
    """`fix` for one large file, in place: each listed spike's surroundings read, patched and written back (GDAL appends
    the rewritten blocks), after the whole file is copied to ORIGINALS. The mask is a sparse file of the same grid."""
    import rasterio
    from rasterio.windows import Window
    real = os.path.realpath(f)
    rel = os.path.relpath(real, os.path.commonpath([real, os.path.realpath(originals)]))
    with rasterio.open(f) as s:
        prof, scales, nodata, res, shape = s.profile, s.scales, s.nodata, cell_m(s), s.shape
        assert scales[0] == 0.01 and s.dtypes[0] == 'int32', f
    ws = _windows(rs, shape)
    bak = os.path.join(originals, rel)
    mdir = _mask_dir(os.path.dirname(real))
    mp = os.path.join(mdir, os.path.basename(real))
    if write:
        os.makedirs(os.path.dirname(bak), exist_ok=True)
        if not os.path.exists(bak):
            shutil.copy2(real, bak)
        with rasterio.open(bak) as s:
            assert s.shape == shape
        os.makedirs(mdir, exist_ok=True)
        if not os.path.exists(mp):
            mprof = dict(prof, dtype='uint8', nodata=None, compress='deflate', tiled=True, blockxsize=512,
                         blockysize=512, sparse_ok=True, BIGTIFF='YES', driver='GTiff')
            with rasterio.open(mp, 'w', **mprof):
                pass
    total, box = 0, None
    with rasterio.open(f, 'r+' if write else 'r') as s, (rasterio.open(mp, 'r+') if write else open(os.devnull)) as mk:
        for r0, r1, c0, c1 in ws:
            win = Window(c0, r0, c1 - c0, r1 - r0)
            z = s.read(1, window=win)
            mine = [r for r in rs if r0 <= r['rows'][0] and r['rows'][1] < r1 and c0 <= r['cols'][0] and r['cols'][1] < c1]
            kill, out = _patch(z, mine, kept, nodata, res, (r0, c0))
            # the window's rim is never filled: the listed spikes lie 120 cells inside, their re-detection 50 around
            if r0 > 0:
                kill[:20, :] = False
            if r1 < shape[0]:
                kill[-20:, :] = False
            if c0 > 0:
                kill[:, :20] = False
            if c1 < shape[1]:
                kill[:, -20:] = False
            if not kill.any():
                continue
            out = np.where(kill, out, z)
            assert ((out != z) <= kill).all() and (out[kill] != nodata).all()
            total += int(kill.sum())
            rr, cc = np.nonzero(kill)
            b = (int(rr.min()) + r0, int(rr.max()) + r0, int(cc.min()) + c0, int(cc.max()) + c0)
            box = b if box is None else (min(box[0], b[0]), max(box[1], b[1]), min(box[2], b[2]), max(box[3], b[3]))
            if write:
                s.write(out, 1, window=win)
                mk.write((mk.read(1, window=win).astype(bool) | kill).astype(np.uint8), 1, window=win)
    if write and total:
        with rasterio.open(f) as s:
            assert s.scales == scales
            for r0, r1, c0, c1 in ws[:20]:          # read back a sample of what was written
                bk = rasterio.open(bak).read(1, window=Window(c0, r0, c1 - c0, r1 - r0))
                now = s.read(1, window=Window(c0, r0, c1 - c0, r1 - r0))
                m = rasterio.open(mp).read(1, window=Window(c0, r0, c1 - c0, r1 - r0)).astype(bool)
                assert ((now != bk) <= m).all()
        log.setdefault(os.path.dirname(mdir), []).append(dict(
            tile=os.path.basename(real), cells=total, spikes=len(rs), rows=[box[0], box[1]], cols=[box[2], box[3]],
            why='spikes: a cable, wire, mast or stray point kept as ground', how='GDAL fillnodata, in place by window',
            date=datetime.date.today().isoformat(), original=bak, mask=os.path.relpath(mp, os.path.dirname(mdir))))
    print(f'{rel}: {len(rs)} spikes in {len(ws)} windows, {total} cells', flush=True)
    return total


def fix(scan_file, originals, write, tall=None, low_slope=None, keep=None):
    """Re-detect each listed file's spikes whole (with its neighbours around) and fill them.

    tall, low_slope: stricter TALL and LOW_SLOPE for the fill (the scan's listing and the re-detection both):
    a spike lower than `tall` m is filled only on ground gentler than `low_slope`. keep: a scan file of spikes
    never to fill (near a known summit); a patch touching one is left whole."""
    import rasterio
    import joint  # noqa: F401  (the same reader as scan)
    global TALL, LOW_SLOPE
    TALL = max(TALL, tall or 0)
    LOW_SLOPE = min(LOW_SLOPE, low_slope or 90)
    kept = {}
    for line in open(keep) if keep else ():
        r = json.loads(line)
        kept.setdefault(r['f'], []).append(r)
    by = {}
    for line in open(scan_file):
        r = json.loads(line)
        if 'err' in r or r['slope'] >= MAX_SLOPE or (r['above'] < TALL and r['slope'] >= LOW_SLOPE):
            continue
        if any(k['rows'] == r['rows'] and k['cols'] == r['cols'] for k in kept.get(r['f'], ())):
            continue
        by.setdefault(r['f'], []).append(r)
    log = {}
    total = 0
    since = datetime.date.fromtimestamp(os.path.getmtime(scan_file)).isoformat()
    done = {}                           # a fill cut off and run again skips the files it did since this scan (their record)

    def did(f):
        real = os.path.realpath(f)
        d = os.path.dirname(_mask_dir(os.path.dirname(real)))
        if d not in done:
            p = os.path.join(d, 'filled.json')
            done[d] = {r['tile'] for r in json.load(open(p)) if r['date'] >= since} if os.path.exists(p) else set()
        return os.path.basename(real) in done[d]
    for f, rs in sorted(by.items()):
        if write and did(f):
            print(f'{f}: filled since the scan, skipped', flush=True)
            continue
        if is_big(f):
            n = _fix_big(f, rs, kept.get(f, ()), originals, write, log)
            total += n
            _write_log(log)
            continue
        with rasterio.open(f) as s:
            z = s.read(1)
            prof, scales, nodata = s.profile, s.scales, s.nodata
            res = cell_m(s)
            assert scales[0] == 0.01 and z.dtype == np.int32, f
        kill, out = _patch(z, rs, kept.get(f, ()), nodata, res)
        if not kill.any():
            continue
        total += int(kill.sum())
        real = os.path.realpath(f)
        rel = os.path.relpath(real, os.path.commonpath([real, os.path.realpath(originals)]))
        print(f'{rel}: {len(rs)} spikes, {int(kill.sum())} cells', flush=True)
        if not write:
            continue
        bak = os.path.join(originals, rel)
        os.makedirs(os.path.dirname(bak), exist_ok=True)
        if not os.path.exists(bak):
            shutil.copy2(real, bak)
        with rasterio.open(bak) as s:
            assert s.read(1).shape == z.shape
        assert ((out != z) <= kill).all() and (out[kill] != nodata).all()
        tiles_dir = os.path.dirname(real)
        mdir = _mask_dir(tiles_dir)
        os.makedirs(mdir, exist_ok=True)
        mp = os.path.join(mdir, os.path.basename(real))
        old = None
        if os.path.exists(mp):
            with rasterio.open(mp) as s:
                old = s.read(1).astype(bool)
        mprof = dict(prof, dtype='uint8', nodata=None, compress='deflate')
        with rasterio.open(mp + '.tmp', 'w', **{**mprof, 'driver': 'GTiff'}) as d:
            d.write((kill | (old if old is not None else False)).astype(np.uint8), 1)
        os.replace(mp + '.tmp', mp)
        tmp = real + '.spikes.tmp'
        with rasterio.open(tmp, 'w', **prof) as d:
            d.scales = scales               # before the data: after it, GDAL drops it on a compound CRS
            d.write(out, 1)
        with rasterio.open(tmp) as d:
            assert (d.read(1) == out).all() and d.scales == scales
        os.replace(tmp, real)
        rr, cc = np.nonzero(kill)
        log.setdefault(os.path.dirname(mdir), []).append(dict(
            tile=os.path.basename(real), cells=int(kill.sum()), spikes=len(rs), rows=[int(rr.min()), int(rr.max())],
            cols=[int(cc.min()), int(cc.max())], why='spikes: a cable, wire, mast or stray point kept as ground',
            how='GDAL fillnodata', date=datetime.date.today().isoformat(), original=bak,
            mask=os.path.relpath(mp, os.path.dirname(mdir))))
        _write_log(log)
    print(f'{len(by)} files, {total} cells' + ('' if write else ' (dry run)'), flush=True)
    _write_log(log)
    for d in log:
        print('->', os.path.join(d, 'filled.json'), flush=True)


def _write_log(log):
    """Append the records of `log` ({source dir: [record]}) to each source's filled.json, once each, and empty it:
    called after every file, so that a fill cut off leaves no tile changed without its record."""
    for d, recs in log.items():
        if not recs:
            continue
        p = os.path.join(d, 'filled.json')
        old = json.load(open(p)) if os.path.exists(p) else []
        done = {(r['tile'], r['date'], r['why']) for r in old}
        tmp = p + '.tmp'
        json.dump(old + [r for r in recs if (r['tile'], r['date'], r['why']) not in done], open(tmp, 'w'), indent=1)
        os.replace(tmp, p)
        recs.clear()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest='cmd', required=True)
    s = sub.add_parser('scan')
    s.add_argument('key')
    s.add_argument('out')
    s.add_argument('--jobs', type=int, default=8)
    s.add_argument('--near', help='lat,lon,km: only the files within that (a test)')
    f = sub.add_parser('fix')
    f.add_argument('scan')
    f.add_argument('originals')
    f.add_argument('--write', action='store_true')
    f.add_argument('--tall', type=float, help=f'm: a stricter TALL (default {TALL})')
    f.add_argument('--low-slope', type=float, help=f'degrees: a stricter LOW_SLOPE (default {LOW_SLOPE})')
    f.add_argument('--keep', help='a scan file of spikes never to fill')
    a = ap.parse_args()
    if a.cmd == 'scan':
        scan(a.key, a.out, a.jobs, tuple(map(float, a.near.split(','))) if a.near else None)
    else:
        fix(a.scan, a.originals, a.write, a.tall, a.low_slope, a.keep)


if __name__ == '__main__':
    main()
