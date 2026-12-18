"""
Slovakia, Czechia, Poland, Austria, Germany and the Alps (Switzerland, France, Slovenia, Italy) as one terrain for the catchment engine: each country's lidar
on one grid (ETRS89-LAEA, EPSG:3035), in one height system (EGM2008), the 1″ model (GEDTM30; FABDEM
with TREELINE_MODEL=fabdem) wherever none of them has data (beyond the four, and Polish sheets not yet
downloaded). The model keeps the key `FABDEM` in --sources.

    cd lidar && uv run --project .. --group lidar python joint.py S,N,W,E OUT.json [--res 1] [--threshold 30]
        [--jobs 12] [--tile 5000] [--line-cutoff 100] [--sources SK,CZ,PLE,PL,AT,DE,FABDEM] [--grid DIR]
        [--mask OUTLINE.geojson]

`--grid DIR` reads the terrain `joint_grid.py` built once (with its sources) instead of deriving
it from the sources in every tile: faster, and every cell has one value whichever tile reads it.

Every run's tiles sit in one frame over Europe, and every tile and merged block is kept in
`--store` (default $TREELINE_DATA/store/joint) under a hash of what decides it: the files
it reads, the code, the threshold. A run with more data — another country, a bigger box —
floods only the tiles the new files reach and merges only the blocks above them; the rest is
read back. A run cut off resumes the same way. `catchments.py store-gc` deletes blocks no
recorded run uses.

Each top says whether the data settles it: `border` true if its ground reached the edge of the
data before its key col (beyond the edge a higher col may turn up), and `parent_proven` if its
parent cannot change either, whatever data is added (`catchments.walk_settled`).

`--mask` floods only the tiles of the box that touch an outline (the countries and a band around them,
say): the others are no data, and a top whose ground reaches them is `border`, as at the box's edge.

`--sources` reads only those (all by default). Without FABDEM, everything the others lack is no
data, and a top whose ground reaches it stays open (`border`), as at the window's edge.

Sources, the first with data wins a cell:
  Slovakia  DMR 5.0, 1 m, ETRS89 / UTM 34N, ellipsoidal heights (ETRS89-h); spikes filtered
  Czechia   DMR 5G, triangulated to 1 m by `dmr5g_raster.py`, ETRS89 / TM33N, Bpv
  Poland    GUGiK NMT in PL-EVRF2007-NH, the surveys of 2018 on, 1 m 1:5000 sheets (EPSG:2180)
            from `NMT_PL_EVRF/download.py` (int cm in intcm/PL/EVRF); where none, the older coverage in PL-KRON86-NH,
            1 m in 10 km tiles (EPSG:2180)
  Austria   BEV ALS-DGM, 1 m, 50 km tiles in EPSG:3035 (edition 2025-09-15, CC BY 4.0), EVRF2000
            Austria heights (EPSG:9274); from `ALS_AT/download.sh`
  Germany   the states' DGM1, 1 m tiles in UTM 32N/33N, DHHN2016 (EPSG:7837), int cm in intcm/DE/<state>,
            found through their tile indexes (`tileindex.py`); Thuringia not yet downloaded
  Alps      found through their tile indexes like Germany's, finest first (`sources.priority`):
            Switzerland swissALTI3D 0.5 m (LN02, EPSG:5728), France LiDAR HD MNT 0.5 m (NGF-IGN69, EPSG:5720),
            Slovenia LSS DMR1 1 m (SVS2000, EPSG:5779), Italy's regions and MASE (0.5–5 m) in Italian
            orthometric heights, which no free grid converts: taken as given (EGM2008 within decimetres)
  GEDTM30   1″ (about 30 m), EGM2008, bilinear: what a top resting on it reports is flagged

The lidar is resampled by its nearest cell, so a summit keeps its height. Each country's heights are
carried to EGM2008 through its PROJ geoid grid (the ones CLAUDE.md lists), the correction sampled
every 500 m and interpolated in between: it changes by millimetres over a kilometre. The output is
as `catchments.py raster` writes it, positions in lon/lat, heights EGM2008, each top saying which
source its top cell came from.
"""
import argparse
import json
import math
import os
import sys
import time

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from data import path  # noqa: E402
import sources as _sources  # noqa: E402
from catchments import (ARC, MODEL, NO_DATA, SEA, THRESHOLD, despike, heights, model_name, model_tile,  # noqa: E402
                        run_store, walk, walk_line, walk_settled)

CRS = 'EPSG:3035'
SK = path('intcm', 'SK', 'dmr5_etrs89.tif', env='TREELINE_DMR5')     # compact.py copies: int cm
CZ = path('intcm', 'CZ', env='TREELINE_DMR5G')
PL = path('intcm', 'PL', 'KRON86', 'tiles', env='TREELINE_NMT_PL')
PLE = path('intcm', 'PL', 'EVRF', env='TREELINE_NMT_PL_EVRF')
AT = path('intcm', 'AT', env='TREELINE_ALS_AT')
#: the Alpine sources, found through their tile indexes (`tileindex.py`) under their `sources.py` keys, each
#: with its code in the output; the reader takes them after Germany, finest first (`sources.priority`)
CODES = {'CH': 8, 'FR': 9, 'SI': 10, 'IT-MASE05': 11, 'IT-TN': 12, 'IT-FVG': 13, 'IT-MASE': 14, 'IT-VDA': 15,
         'IT-BZ': 16, 'IT-LOM': 17, 'NL': 18, 'LU': 19}
INDEXED = tuple(sorted(CODES, key=_sources.priority))
#: each source's height system, as PROJ knows it (heights relative to these become EGM2008); None: no free
#: grid converts it (Italy's orthometric heights), and the flood takes its heights as given (the user, 2026-11-29)
HEIGHTS = {'SK': 'EPSG:4937', 'CZ': 'EPSG:4258+8357', 'PL': 'EPSG:4258+9650',   # PL: Baltic 1986 (KRON86)
           'PLE': 'EPSG:4258+9651',                                               # PLE: EVRF2007-PL
           'AT': 'EPSG:4258+9274',                                                # AT: EVRF2000 Austria
           'DE': 'EPSG:4258+7837',                                                # DE: DHHN2016
           **{k: _sources.BY_KEY[k]['heights'] for k in INDEXED}}                 # CH LN02, FR IGN69, SI SVS2000
#: code 4 is the 1″ model beyond the lidar (its key stays 'FABDEM' in --sources and ORDER, whichever model it is)
MODEL_LABEL = 'GEDTM30' if MODEL == 'gedtm30' else 'FABDEM'
NAMES = {0: 'no data', 1: 'DMR 5.0 (SK)', 2: 'DMR 5G (CZ)', 3: 'NMT KRON86 (PL)', 4: MODEL_LABEL, 5: 'NMT EVRF2007 (PL)',
         6: 'ALS-DGM (AT)', 7: 'DGM1 (DE)',
         **{c: f'{_sources.BY_KEY[k]["label"]} ({_sources.BY_KEY[k]["country"]})' for k, c in CODES.items()}}
AT_TILE = 50000
ALL_SOURCES = ('SK', 'CZ', 'PLE', 'PL', 'AT', 'DE') + INDEXED + ('FABDEM',)
SOURCES = set(ALL_SOURCES)      # what the reader uses (set by main before the workers fork)
#: the ocean as SEA (final: ground reaching it is settled) rather than no data; `hetero.py` sets it
SEA_AS_SEA = False
#: islands of data smaller than this (cells) are dropped: slivers at the edge of a source's data,
#: which without FABDEM around them would each be a top of its own. A window is read this many
#: cells wider all round to judge them, so every window decides each island alike.
ISLAND = 200
#: each lidar source's own country (OSM outlines, $TREELINE_DATA/borders): inside it that source comes before
#: every other, whatever ORDER says, so that a neighbour's sheets reaching over the border (Poland's KRON86 into
#: Lusatia: an older survey, the pit where the lake now is) never stand in for the country's own lidar. ORDER still
#: decides between two sources of one country and wherever no source is at home (the user, 2026-12-02).
HOME = {'SK': ('sk',), 'CZ': ('cz',), 'PLE': ('pl',), 'PL': ('pl',), 'AT': ('at',), 'DE': ('de',),
        **{k: {'CH': ('ch', 'li'), 'IT': ('it', 'sm', 'va')}.get(_sources.BY_KEY[k]['country'],
                                                              (_sources.BY_KEY[k]['country'].lower(),))
           for k in INDEXED}}


_HOMES = {}


def home_outlines(codes):
    """ The OSM outlines of these countries in the target CRS, read once per process. """
    cache = _HOMES
    for code in codes:
        if code not in cache:
            import shapely
            from shapely.geometry import shape
            from shapely.ops import transform
            from pyproj import Transformer
            import borders
            with open(os.path.join(borders.DIR, f'{code}.geojson')) as f:
                g = json.load(f)
            geoms = [shape(ft['geometry']) for ft in g.get('features', [g])] if g.get('type') == 'FeatureCollection' \
                else [shape(g.get('geometry', g))]
            tr = Transformer.from_crs('EPSG:4326', CRS, always_xy=True)
            geom = transform(tr.transform, shapely.union_all(geoms))
            shapely.prepare(geom)
            cache[code] = geom
    return [cache[c] for c in codes]


def home_file(code):
    import borders
    return os.path.join(borders.DIR, f'{code}.geojson')


def at_home(st, source, bounds, tr, h, w):
    """ Which cells of the window lie in `source`'s own country (None for the model). """
    if source not in HOME:
        return None
    import shapely
    from rasterio.features import rasterize
    shapes = [g for g in (shapely.clip_by_rect(o, *bounds) for o in home_outlines(HOME[source]))
              if not g.is_empty]
    if not shapes:
        return np.zeros((h, w), bool)
    return rasterize(shapes, out_shape=(h, w), transform=tr, fill=0, default_value=1, dtype=np.uint8).astype(bool)
#: Copernicus GLO-30's water-body masks (1″, 1° tiles; class 1 the ocean), copied to the SSD: where the sea is.
#: Heights are taken at face value, the ground below sea level included (the polders); a cell of the ocean
#: there is the sea if the lidar has it below TIDE (tidal flats, and beaches its 30 m cells take in), and
#: always where the model fills in.
WBM = path('wbm', env='TREELINE_WBM')
TIDE = 5.0


def model_root():
    """ The folder of the 1″ model's tiles the reader opens beyond the lidar. """
    if MODEL == 'gedtm30':
        from gedtm30 import DIR
        return DIR
    from catchments import FABDEM
    return FABDEM


def at_name(e, n):
    """ The Austrian tile whose south-west corner is (e, n), in metres of EPSG:3035. """
    return f'ALS_DTM_CRS3035RES{AT_TILE}mN{n}E{e}.tif'


def evrf_sheets():
    """ The EVRF2007 sheets downloaded so far: [(easting0, northing0, easting1, northing1, path)],
    bucketed by 10 km cell for lookup. """
    idx = os.path.join(PLE, 'index.json')
    cells = {}
    if not os.path.exists(idx):
        return cells
    for name, s in json.load(open(idx)).items():
        path = os.path.join(PLE, 'sheets', name + '.tif')
        if not os.path.exists(path):
            continue
        e0, n0, e1, n1 = s['bounds']
        # where sheets overlap (those named in the PL-2000 system lie over the EPSG:2180 ones), the
        # newest survey wins, and in the same year the EPSG:2180 sheet: the reader takes the first
        rank = (-s['year'], name[0].isdigit())
        for ek in range(int(e0 // 10000), int(e1 // 10000) + 1):
            for nk in range(int(n0 // 10000), int(n1 // 10000) + 1):
                cells.setdefault((ek, nk), []).append((rank, (e0, n0, e1, n1, path)))
    return {k: [x for _, x in sorted(v)] for k, v in cells.items()}


def de_tiles():
    """ Germany's state DGM1s (every `DE-*` source with a tile index, `tileindex.py`): each file's
    extent in EPSG:3035 from its index rows, bucketed by 10 km cell: {(xk, yk): [(x0, y0, x1, y1, path)]}. """
    return index_cells([s['key'] for s in _sources.SOURCES if s['key'].startswith('DE-')])


def indexed_tiles():
    """ The Alpine sources' files, as `de_tiles` gives Germany's: {key: {(xk, yk): [(x0, y0, x1, y1, path)]}}. """
    return {k: index_cells([k]) for k in INDEXED}


def index_cells(keys):
    """ The files of the sources `keys` with data, by their tile indexes (sources without one have none):
    each file's extent in EPSG:3035 from its index rows, bucketed by 10 km cell. """
    import sqlite3
    import tileindex
    cells = {}
    for key in keys:
        s = _sources.BY_KEY[key]
        if not os.path.exists(tileindex.db_path(s['key'])):
            continue
        root = _sources.folder(s)
        con = sqlite3.connect(tileindex.db_path(s['key']))
        q = ('SELECT f.path, MIN(t.x0), MIN(t.y0), MAX(t.x1), MAX(t.y1) FROM files f JOIN rows r ON r.file_id = f.id '
             'JOIN rows_3035 t ON t.id = r.id WHERE r.n_valid > 0 GROUP BY f.id ORDER BY f.path')
        for p, x0, y0, x1, y1 in con.execute(q):
            f = (x0, y0, x1, y1, os.path.join(root, p))
            for xk in range(int(x0 // 10000), int(x1 // 10000) + 1):
                for yk in range(int(y0 // 10000), int(y1 // 10000) + 1):
                    cells.setdefault((xk, yk), []).append(f)
        con.close()
    return cells


_STATE = {}


def _sk_bounds():
    """ The Slovak raster's extent in EPSG:3035. """
    import rasterio
    from rasterio.warp import transform_bounds
    with rasterio.open(SK) as d:
        return transform_bounds(d.crs, CRS, *d.bounds, densify_pts=101)


def _state():
    """ Per process: the open files and transformers (forked workers open their own). """
    pid = os.getpid()
    if pid not in _STATE:
        import rasterio
        from pyproj import Transformer
        _STATE.clear()
        _STATE[pid] = dict(
            sk=rasterio.open(SK),
            sk_bounds=_sk_bounds(),
            to_ll=Transformer.from_crs(CRS, 'EPSG:4326', always_xy=True),
            to_cz=Transformer.from_crs(CRS, 'EPSG:3045', always_xy=True),
            to_pl=Transformer.from_crs(CRS, 'EPSG:2180', always_xy=True),
            egm={k: Transformer.from_crs(v, 'EPSG:4326+3855', always_xy=True, allow_ballpark=False) if v else AsGiven()
                 for k, v in HEIGHTS.items()},
            evrf=evrf_sheets(), de=de_tiles(), idx=indexed_tiles())
    return _STATE[pid]


class AsGiven:
    """ In place of a transformer for heights no free grid carries to EGM2008: they stay as they are
    (`correction` 0), as the database takes an altitude whose datum does not convert. """

    def transform(self, x, y, z):
        return x, y, np.asarray(z, dtype=np.float64)


def height_system(source):
    """ What carries `source`'s heights to EGM2008, as the store keys a tile by: the CRS, and the PROJ
    grids its transformation uses with their sizes (a grid added for another country changes nothing). """
    if source == 'FABDEM':
        return f'{MODEL} EGM2008'
    crs = HEIGHTS.get(source)
    if not crs:
        return 'as given'
    from pyproj import Transformer
    from pyproj.datadir import get_data_dir, get_user_data_dir
    t = Transformer.from_crs(crs, 'EPSG:4326+3855', always_xy=True, allow_ballpark=False)
    names = sorted({g.short_name for o in (t.operations or [t]) for g in getattr(o, 'grids', [])})
    out = [crs]
    for g in names:
        f = next((os.path.join(d, g) for d in (get_user_data_dir(), get_data_dir())
                  if os.path.exists(os.path.join(d, g))), None)
        out.append(f'{g} {os.path.getsize(f) if f else "-"}')
    return ' '.join(out)


def correction(st, source, x0, y0, res, h, w, step=500.0):
    """
    EGM2008 minus `source`'s height, over a window of the target grid (corner x0, y0 top-left,
    `res` m cells, h × w): sampled every `step` m and interpolated. NaN where PROJ has no grid.

    Where the grid ends inside the window (a country's lidar reaching over its border, beyond its geoid
    grid), one sample without a value must not blank the source's ground for `step` metres round it, as
    it did until 2026-12-18 (Czech ground at the Austrian border, gone or not by the window's size):
    there the window is sampled every `fine` m and each cell interpolated from its samples with a value,
    so a cell gets none only when it lies more than `fine` m beyond the grid.
    """
    fine = 25.0
    t = st['egm'][source]

    def sample(step):
        ny, nx = max(2, int(math.ceil(h * res / step)) + 1), max(2, int(math.ceil(w * res / step)) + 1)
        ys = y0 - np.linspace(0, h * res, ny)
        xs = x0 + np.linspace(0, w * res, nx)
        gx, gy = np.meshgrid(xs, ys)
        lon, lat = st['to_ll'].transform(gx, gy)
        _, _, hz = t.transform(lon.ravel(), lat.ravel(), np.zeros(lon.size))
        hz = np.asarray(hz, dtype=np.float64).reshape(ny, nx)
        hz[~np.isfinite(hz) | (np.abs(hz) > 200)] = np.nan
        return hz

    hz = sample(step)
    if np.isnan(hz).any() and step > fine and not np.isnan(hz).all():
        hz = sample(fine)
    ny, nx = hz.shape
    # bilinear onto the cell centres, from the corners with a value
    fy = (np.arange(h) + 0.5) / h * (ny - 1)
    fx = (np.arange(w) + 0.5) / w * (nx - 1)
    iy, ix = np.minimum(fy.astype(int), ny - 2), np.minimum(fx.astype(int), nx - 2)
    wy, wx = (fy - iy)[:, None].astype(np.float32), (fx - ix)[None, :].astype(np.float32)
    if not np.isnan(hz).any():
        a, b = hz[iy][:, ix], hz[iy][:, ix + 1]
        c, d = hz[iy + 1][:, ix], hz[iy + 1][:, ix + 1]
        return ((a * (1 - wx) + b * wx) * (1 - wy) + (c * (1 - wx) + d * wx) * wy).astype(np.float32)
    ok = np.isfinite(hz)
    v = np.where(ok, hz, 0.0).astype(np.float32)
    k = ok.astype(np.float32)
    num = np.zeros((h, w), np.float32)
    den = np.zeros((h, w), np.float32)
    for dy, dx, wt in ((0, 0, (1 - wy) * (1 - wx)), (0, 1, (1 - wy) * wx), (1, 0, wy * (1 - wx)), (1, 1, wy * wx)):
        num += v[iy + dy][:, ix + dx] * wt
        den += k[iy + dy][:, ix + dx] * wt
    with np.errstate(invalid='ignore', divide='ignore'):
        out = num / den
    # a corner with a value but no weight (the cell on a sample's line) still counts
    any_ = np.zeros((h, w), np.bool_)
    for dy in (0, 1):
        for dx in (0, 1):
            any_ |= ok[iy + dy][:, ix + dx]
    bad = den <= 0
    if (bad & any_).any():
        near = np.where(ok[iy][:, ix], v[iy][:, ix], np.where(ok[iy][:, ix + 1], v[iy][:, ix + 1],
                        np.where(ok[iy + 1][:, ix], v[iy + 1][:, ix], v[iy + 1][:, ix + 1])))
        out[bad & any_] = near[bad & any_]
    out[~any_] = np.nan
    return out


def _warp(src_ds, dst, dst_transform, resampling, nodata=None):
    """ `src_ds` resampled onto the window `dst` (shape) of the target grid, in metres; NaN where it
    has nothing. `nodata` is the float originals' no-data value where their file does not declare
    it; an integer copy (`compact.py`) declares its own and carries its unit as the GDAL scale. """
    tmp = np.full(dst.shape, np.nan, np.float32)
    _warp_into(src_ds, tmp, dst_transform, resampling, nodata)
    return tmp


def _warp_into(src_ds, part, dst_transform, resampling, nodata=None):
    """ `src_ds` resampled into the cells of `part` (a window of the target grid, `dst_transform`)
    that are still NaN, in place. Only the part of the window the file covers is warped (its extent
    in the target CRS, two cells wider): a window over 1 km tiles opens dozens of files, and warping
    each onto the whole window cost more than the flood. """
    import rasterio
    from rasterio.transform import Affine
    from rasterio.warp import reproject, transform_bounds
    scaled = np.issubdtype(np.dtype(src_ds.dtypes[0]), np.integer)
    if scaled:
        nodata = src_ds.nodata
    h, w = part.shape
    res, x0, y0 = dst_transform.a, dst_transform.c, dst_transform.f
    l, b, r, t = transform_bounds(src_ds.crs, CRS, *src_ds.bounds, densify_pts=21)
    c0, c1 = max(0, int(math.floor((l - x0) / res)) - 2), min(w, int(math.ceil((r - x0) / res)) + 2)
    r0, r1 = max(0, int(math.floor((y0 - t) / res)) - 2), min(h, int(math.ceil((y0 - b) / res)) + 2)
    if c0 >= c1 or r0 >= r1:
        return
    sub = np.full((r1 - r0, c1 - c0), np.nan, np.float32)
    reproject(source=rasterio.band(src_ds, 1), destination=sub, src_transform=src_ds.transform,
              src_crs=src_ds.crs, src_nodata=nodata if nodata is not None else src_ds.nodata,
              dst_transform=Affine(res, 0, x0 + c0 * res, 0, -res, y0 - r0 * res), dst_crs=CRS,
              dst_nodata=np.nan, resampling=resampling)
    if scaled:
        sub = sub * np.float32(src_ds.scales[0]) + np.float32(src_ds.offsets[0])
    view = part[r0:r1, c0:c1]
    hole = np.isnan(view)
    view[hole] = sub[hole]


def wbm_tile(lat, lon):
    return os.path.join(WBM, f'Copernicus_DSM_COG_10_{"N" if lat >= 0 else "S"}{abs(lat):02d}_00_'
                             f'{"E" if lon >= 0 else "W"}{abs(lon):03d}_00_WBM.tif')


def degrees(st, bounds):
    """ The 1° tiles (lat, lon of the south-west corner) a window (x0, y0, x1, y1 in EPSG:3035) meets. """
    x0, y0, x1, y1 = bounds
    xs = [x0, (x0 + x1) / 2, x1] * 3
    ys = [y0] * 3 + [(y0 + y1) / 2] * 3 + [y1] * 3
    lon, lat = st['to_ll'].transform(xs, ys)
    return [(la, lo) for la in range(math.floor(min(lat) - 0.01), math.floor(max(lat) + 0.01) + 1)
            for lo in range(math.floor(min(lon) - 0.01), math.floor(max(lon) + 0.01) + 1)]


def ocean(st, bounds, tr, h, w):
    """ Where Copernicus's water-body mask has the ocean (class 1) on the window (`tr`, h × w), nearest cell;
    a degree with no tile is open ocean. """
    import rasterio
    from rasterio.transform import from_origin
    from rasterio.warp import Resampling, reproject
    out = np.full((h, w), 255, np.uint8)
    for la, lo in degrees(st, bounds):
        f = wbm_tile(la, lo)
        if os.path.exists(f):
            with rasterio.open(f) as d:
                src, src_tr = d.read(1), d.transform
        else:
            src, src_tr = np.ones((360, 360), np.uint8), from_origin(lo, la + 1, 1 / 360, 1 / 360)
        reproject(src, out, src_transform=src_tr, src_crs='EPSG:4326', dst_transform=tr, dst_crs=CRS,
                  resampling=Resampling.nearest, src_nodata=255, dst_nodata=255, init_dest_nodata=False)
    return out == 1


def drop_islands(z, size=None):
    """ Set to NaN, in place, every island of data (8-connected) of fewer than `size` cells that
    does not touch the window's edge. """
    from scipy import ndimage
    size = ISLAND if size is None else size
    lab, n = ndimage.label(np.isfinite(z), structure=np.ones((3, 3), bool))
    if not n:
        return 0
    count = np.bincount(lab.ravel(), minlength=n + 1)
    edge = np.unique(np.concatenate([lab[0], lab[-1], lab[:, 0], lab[:, -1]]))
    small = count < size
    small[0] = False
    small[edge] = False
    z[small[lab]] = np.nan
    return int(small.sum())


#: the reader's order: the first source with data wins a cell (code, name, resampling)
ORDER = ((1, 'SK', 'nearest'), (2, 'CZ', 'nearest'), (5, 'PLE', 'nearest'), (3, 'PL', 'nearest'),
         (6, 'AT', 'nearest'), (7, 'DE', 'nearest')) + tuple((CODES[k], k, 'nearest') for k in INDEXED) + \
        ((4, 'FABDEM', 'bilinear'),)


def files(st, source, bounds):
    """
    The files of `source` the reader opens for a window of the target grid with `bounds`
    (x0, y0, x1, y1 in EPSG:3035), each with the no-data value to assume where the file declares
    none: [(path, nodata)]. A window none of them touches gets nothing from that source, which
    is what lets `joint_grid.py extend` keep a block as it was.
    """
    xs, ys = [bounds[0], bounds[2], bounds[0], bounds[2]], [bounds[1], bounds[1], bounds[3], bounds[3]]
    out = []
    if source == 'SK':
        b = st['sk_bounds']
        if b[0] < bounds[2] and bounds[0] < b[2] and b[1] < bounds[3] and bounds[1] < b[3]:
            out.append((SK, None))
    elif source == 'CZ' and os.path.isdir(CZ):
        # 2 km tiles named by their south-west corner in km (EPSG:3045)
        ex, ny = st['to_cz'].transform(xs, ys)
        for ek in range(int(min(ex) // 2000) * 2, int(max(ex) // 2000) * 2 + 2, 2):
            for nk in range(int(min(ny) // 2000) * 2, int(max(ny) // 2000) * 2 + 2, 2):
                f = os.path.join(CZ, f'{ek:03d}_{nk:04d}.tif')
                if os.path.exists(f):
                    out.append((f, None))
    elif source == 'PLE' and st['evrf']:
        # the surveys of 2018 on (EVRF2007): 1:5000 sheets, found by their bounds (EPSG:2180)
        ex, ny = st['to_pl'].transform(xs, ys)
        we0, we1, wn0, wn1 = min(ex), max(ex), min(ny), max(ny)
        seen = set()
        for ek in range(int(we0 // 10000), int(we1 // 10000) + 1):
            for nk in range(int(wn0 // 10000), int(wn1 // 10000) + 1):
                for e0, n0, e1, n1, f in st['evrf'].get((ek, nk), ()):
                    if f in seen or e1 < we0 or e0 > we1 or n1 < wn0 or n0 > wn1:
                        continue
                    seen.add(f)
                    out.append((f, -9999))
    elif source == 'PL' and os.path.isdir(PL):
        # the older coverage (KRON86): 10 km tiles, n{northing km}_e{easting km}, zeros beyond Poland
        ex, ny = st['to_pl'].transform(xs, ys)
        for ek in range(int(min(ex) // 10000) * 10, int(max(ex) // 10000) * 10 + 10, 10):
            for nk in range(int(min(ny) // 10000) * 10, int(max(ny) // 10000) * 10 + 10, 10):
                f = os.path.join(PL, f'n{nk:04d}_e{ek:04d}.tif')
                if os.path.exists(f):
                    out.append((f, 0))
    elif source == 'AT' and os.path.isdir(AT):
        # 50 km tiles in the target CRS, named by their south-west corner, no data beyond Austria
        for ek in range(int(bounds[0] // AT_TILE) * AT_TILE, int(bounds[2] // AT_TILE) * AT_TILE + 1, AT_TILE):
            for nk in range(int(bounds[1] // AT_TILE) * AT_TILE, int(bounds[3] // AT_TILE) * AT_TILE + 1, AT_TILE):
                f = os.path.join(AT, at_name(ek, nk))
                if os.path.exists(f):
                    out.append((f, None))
    elif source == 'DE' and st['de']:
        # the German states' tiles (1 or 2 km, UTM 32N or 33N), found by their extent in EPSG:3035
        out += [(f, None) for f in in_cells(st['de'], bounds)]
    elif source in INDEXED and st['idx'].get(source):
        # the Alpine sources (CH, FR, SI 1 km tiles; Italy's regions, a mosaic to 0.01° tiles), likewise
        out += [(f, None) for f in in_cells(st['idx'][source], bounds)]
    elif source == 'FABDEM':
        # the 1″ model's 1° tiles (GEDTM30 in int cm, or FABDEM in 10° zips); a degree of sea has none
        # (the reader skips what fails to open)
        lon, lat = st['to_ll'].transform(xs, ys)
        for la in range(math.floor(min(lat)), math.floor(max(lat)) + 1):
            for lo in range(math.floor(min(lon)), math.floor(max(lon)) + 1):
                out.append((model_tile(la, lo), None if MODEL == 'gedtm30' else -9999))
    return out


def in_cells(cells, bounds):
    """ The files of `cells` (as `index_cells` buckets them) whose extent meets `bounds` (EPSG:3035), each once,
    in the order they are listed. """
    seen, out = set(), []
    for xk in range(int(bounds[0] // 10000), int(bounds[2] // 10000) + 1):
        for yk in range(int(bounds[1] // 10000), int(bounds[3] // 10000) + 1):
            for x0, y0, x1, y1, f in cells.get((xk, yk), ()):
                if f in seen or x1 < bounds[0] or x0 > bounds[2] or y1 < bounds[1] or y0 > bounds[3]:
                    continue
                seen.add(f)
                out.append(f)
    return out


#: PL (KRON86) over PLE (EVRF2007) where PL is more than ROCK_UP m higher, in a patch of at most ROCK_AREA m² whose top
#: stands above all the terrain within ROCK_R m: rocks on a summit, which the newer survey classed off the ground
#: (Szczeliniec Wielki 912.2 in PLE, 921.6 in PL; Ostróg 628.1 / 639.3; the user, 2026-12-05). PLE drops whole rock
#: formations: Szczeliniec's labyrinth 1.3 and 2.9 ha up to 30 m, Ostróg 0.4 ha up to 13 m, Zielona Góra's 0.05 ha 20 m.
#: A heap built since the old survey is higher in PLE, a building lower than what is around it: those stay as PLE has
#: them. A hilltop quarried away since would pass: the tops PL gives inside PLE's coverage are the run's KRON86 tops.
ROCK_UP, ROCK_AREA, ROCK_R = 1.0, 50000.0, 30.0


def ple_highest(part, fs, tr, resampling):
    """ Where PLE's sheets overlap, the highest of them, in place (the reader takes the newest first): a newer sheet
    misses a top an older one has (Kanasówka 507.4 against 510.9, Wroczeń 495.2 against 497.9). """
    import rasterio
    if len(fs) < 2:
        return
    for f, nodata in fs:
        with rasterio.open(f) as d:
            one = np.full(part.shape, np.nan, np.float32)
            _warp_into(d, one, tr, resampling, nodata=nodata)
        one[~np.isfinite(one) | (one <= -100) | (one > 1e4)] = np.nan
        np.fmax(part, one, out=part)


def pl_rocks(z, src, kept, res):
    """ The rocks of PL over PLE (ROCK_UP, ROCK_AREA, ROCK_R), in place, both in EGM2008. """
    from scipy import ndimage
    ple, pl = kept.get('PLE'), kept.get('PL')
    if ple is None or pl is None:
        return
    up = (src == 5) & np.isfinite(pl) & (pl > z + ROCK_UP)
    if not up.any():
        return
    lab, n = ndimage.label(up, structure=np.ones((3, 3), bool))
    idx = np.arange(1, n + 1)
    area = ndimage.sum(up, lab, idx) * res * res
    top = ndimage.maximum(pl, lab, idx)
    k = 2 * int(round(ROCK_R / res)) + 1
    around = ndimage.maximum_filter(np.where(np.isfinite(z), z, -1e9), size=k)
    ok = np.zeros(n + 1, bool)
    ok[1:] = (area <= ROCK_AREA) & (top >= ndimage.maximum(around, lab, idx))
    take = ok[lab] & up
    z[take] = pl[take]
    src[take] = 3


def reader(x0, y0, res):
    """ `read(a, b, c, e)` for the grid with top-left corner (x0, y0) and `res` m cells. """

    def read(a, b, c, e, with_src=False):
        import rasterio
        from rasterio.enums import Resampling
        from rasterio.transform import Affine
        st = _state()
        # a cell wider all round for the spike filter, and ISLAND more to judge the islands of data
        m = 1 + ISLAND
        a1, b1, c1, e1 = a - m, b + m, c - m, e + m
        h, w = b1 - a1, e1 - c1
        wx0, wy0 = x0 + c1 * res, y0 - a1 * res
        tr = Affine(res, 0, wx0, 0, -res, wy0)
        z = np.full((h, w), np.nan, np.float32)
        src = np.zeros((h, w), np.uint8)
        bounds = (wx0, wy0 - h * res, wx0 + w * res, wy0)

        def fill(part, code, where=None):
            new = np.isnan(z) & np.isfinite(part)
            if where is not None:
                new &= where
            z[new] = part[new]
            src[new] = code

        # every source the window reaches, in ORDER; the lidar in its own country first (HOME), then ORDER
        read_ = [(code, source, resampling, fs) for code, source, resampling in ORDER
                 if source in SOURCES for fs in [files(st, source, bounds)] if fs]
        lidar = [r for r in read_ if r[1] != 'FABDEM']
        homes = len(lidar) > 1
        later = []
        kept = {}  # per tile: polish
        for code, source, resampling, fs in read_:
            if source == 'FABDEM' and not np.isnan(z).any():
                continue
            part = np.full((h, w), np.nan, np.float32)
            for f, nodata in fs:
                try:
                    if f == SK:                 # the one big raster, kept open per process
                        _warp_into(st['sk'], part, tr, getattr(Resampling, resampling), nodata=nodata)
                    else:
                        with rasterio.open(f) as d:
                            _warp_into(d, part, tr, getattr(Resampling, resampling), nodata=nodata)
                except Exception:
                    if source == 'FABDEM':      # a degree with no tile: the sea
                        continue
                    raise
            if source == 'PLE': ple_highest(part, fs, tr, getattr(Resampling, resampling))  # per tile: polish
            part[~np.isfinite(part) | (part <= -100) | (part > 1e4)] = np.nan
            if source != 'FABDEM':
                part = part + correction(st, source, wx0, wy0, res, h, w)
            if source in ('PLE', 'PL'): kept[source] = part  # per tile: polish
            if homes and source != 'FABDEM':
                fill(part, code, at_home(st, source, bounds, tr, h, w))
                later.append((part, code))
            else:
                for p, c in later:              # the lidar beyond its country, before the model
                    fill(p, c)
                later = []
                fill(part, code)
        for p, c in later:
            fill(p, c)
        pl_rocks(z, src, kept, res)  # per tile: polish
        # the sea: the ocean's cells the lidar has low (tidal flats), and the model's
        low = np.isfinite(z) & ((z <= TIDE) | (src == 4))
        sea = None
        if low.any():
            sea = low & ocean(st, bounds, tr, h, w)
            z[sea] = np.nan
            src[sea] = 0
        drop_islands(z)
        z = z[ISLAND:-ISLAND, ISLAND:-ISLAND]
        z[np.isnan(z)] = NO_DATA
        z, n = despike(z)
        z = np.ascontiguousarray(z[1:-1, 1:-1])
        if SEA_AS_SEA and sea is not None:      # for `hetero.py`: the sea final, not unknown
            s_ = sea[m:-m, m:-m]
            z[s_ & (z <= NO_DATA)] = SEA
        if not with_src:
            return z
        # which source each cell came from, 0 where the islands or the spike filter left none
        s = np.ascontiguousarray(src[m:-m, m:-m])
        s[z <= NO_DATA] = 0
        return z, s
    return read


def sources_at(xs, ys, jobs=1):
    """
    Which source each point of the target grid (xs, ys: cell centres) takes its height from, as
    the reader decides it: the first of Slovakia, Czechia, Poland, Austria, Germany with data there, else FABDEM (0: no data,
    when FABDEM is not read). Only the sources in SOURCES count.
    Each file a point may lie in is opened once, for all its points; the tile indexes are read once, and the
    points go to `jobs` workers by 10 km cell (opening files is mostly waiting on the disks).
    """
    xs, ys = np.asarray(xs, float), np.asarray(ys, float)
    cells = dict(PLE=evrf_sheets() if 'PLE' in SOURCES else {}, DE=de_tiles() if 'DE' in SOURCES else {},
                 **{k: index_cells([k]) for k in INDEXED if k in SOURCES})
    if jobs <= 1 or len(xs) < 2000:
        return _sources_at(xs, ys, cells)
    import multiprocessing
    global _SA
    _SA = (xs, ys, cells)
    order = np.lexsort((ys // 10000, xs // 10000))
    chunks = np.array_split(order, jobs * 16)
    out = np.empty(len(xs), np.uint8)
    with multiprocessing.get_context('fork').Pool(jobs) as pool:
        for idx, part in zip(chunks, pool.imap(_sources_at_job, chunks)):
            out[idx] = part
    _SA = None
    return out


_SA = None


def _sources_at_job(idx):
    xs, ys, cells = _SA
    return _sources_at(xs[idx], ys[idx], cells)


def _sources_at(xs, ys, cells):
    """ `sources_at` for these points, with the files of each source by 10 km cell (`cells`): as the reader,
    each lidar first in its own country (HOME), then in ORDER. """
    import rasterio
    import shapely
    from pyproj import Transformer
    out = np.full(len(xs), 4, np.uint8)
    todo = np.ones(len(xs), bool)
    if 'FABDEM' not in SOURCES:
        out[:] = 0
    crs_to = {}

    def ok(v):
        v = np.asarray(v, float)
        return np.isfinite(v) & (v > -100) & (v < 1e4)

    def hit(idx, v, code):
        h = idx[ok(v)]
        out[h] = code
        todo[h] = False

    def batch(byfile, code, nodata=None):
        """ Sample each file at the points still without a source that may lie in it. """
        for f, idx in byfile.items():
            idx = np.asarray(idx)
            idx = idx[todo[idx]]
            if not len(idx):
                continue
            with rasterio.open(f) as d:
                key = d.crs.to_string()
                if key not in crs_to:
                    crs_to[key] = Transformer.from_crs(CRS, d.crs, always_xy=True)
                px, py = crs_to[key].transform(xs[idx], ys[idx])
                hit(idx, heights(d, np.array([t[0] for t in d.sample(zip(px, py), masked=False)]), nodata), code)

    def one(source, sel):
        """ Source `source` at the points of `sel` still without one. """
        pts = np.flatnonzero(todo & sel)
        if not len(pts):
            return
        if source == 'SK':
            with rasterio.open(SK) as d:
                px, py = Transformer.from_crs(CRS, d.crs, always_xy=True).transform(xs[pts], ys[pts])
                hit(pts, heights(d, np.array([t[0] for t in d.sample(zip(px, py), masked=False)])), 1)
        elif source == 'PLE':
            px, py = Transformer.from_crs(CRS, 'EPSG:2180', always_xy=True).transform(xs[pts], ys[pts])
            byfile = {}
            for i, x, y in zip(pts, px, py):
                for e0, n0, e1, n1, f in cells['PLE'].get((int(x // 10000), int(y // 10000)), ()):
                    if e0 <= x <= e1 and n0 <= y <= n1:
                        byfile.setdefault(f, []).append(i)
            batch(byfile, 5, -9999)
        elif source in ('CZ', 'PL', 'AT'):
            code, folder, crs, size, name = {
                'CZ': (2, CZ, 'EPSG:3045', 2000, lambda e, n: f'{e:03d}_{n:04d}.tif'),
                'PL': (3, PL, 'EPSG:2180', 10000, lambda e, n: f'n{n:04d}_e{e:04d}.tif'),
                'AT': (6, AT, CRS, AT_TILE, lambda e, n: at_name(e * 1000, n * 1000))}[source]
            if not os.path.isdir(folder):
                return
            px, py = Transformer.from_crs(CRS, crs, always_xy=True).transform(xs[pts], ys[pts])
            step = size // 1000
            keys = {}
            for i, x, y in zip(pts, px, py):
                keys.setdefault((int(x // size) * step, int(y // size) * step), []).append((i, x, y))
            for (ek, nk), ps in keys.items():
                f = os.path.join(folder, name(ek, nk))
                if not os.path.exists(f):
                    continue
                with rasterio.open(f) as d:
                    v = heights(d, np.array([t[0] for t in d.sample([(x, y) for _, x, y in ps], masked=False)]),
                                0 if code == 3 else None)
                hit(np.array([i for i, _, _ in ps]), v, code)
        else:
            code = 7 if source == 'DE' else CODES[source]
            byfile = {}
            for i in pts:
                for x0, y0, x1, y1, f in cells[source].get((int(xs[i] // 10000), int(ys[i] // 10000)), ()):
                    if x0 <= xs[i] <= x1 and y0 <= ys[i] <= y1:
                        byfile.setdefault(f, []).append(i)
            batch(byfile, code)

    lidar = [s for _, s, _ in ORDER if s in SOURCES and s != 'FABDEM']
    for source in lidar:                            # each in its own country
        if todo.any():
            inside = np.zeros(len(xs), bool)
            for g in home_outlines(HOME[source]):
                inside |= shapely.contains_xy(g, xs, ys)
            one(source, inside)
    everywhere = np.ones(len(xs), bool)
    for source in lidar:                            # then wherever none is at home
        if todo.any():
            one(source, everywhere)
    return out


#: the one frame every run's tiles sit in (EPSG:3035, top-left corner and side in metres): a tile
#: is the same tile in every run, whatever its box, so that kept blocks serve the next one
FRAME_X0, FRAME_Y0, FRAME_SIDE = 0.0, 10_240_000.0, 10_240_000.0
STORE = path('store', 'joint', env='TREELINE_STORE')


def frame(res, tile):
    """ Cells a side of the frame: `tile` doubled until it covers FRAME_SIDE. """
    side = tile
    while side * res < FRAME_SIDE:
        side *= 2
    return side


def _stat(path):
    """ What says a file changed: its size and modification time (a zip's for a path inside one). """
    if path.startswith('/vsizip/'):
        path = path[len('/vsizip/'):].split('.zip/')[0] + '.zip'
    try:
        st = os.stat(path)
    except OSError:
        return f'{path} -'
    return f'{path} {st.st_size} {st.st_mtime_ns}'


def fingerprinter(x0, y0, res):
    """ `fingerprint(a, b, c, e)` for `catchments.run_store`: the files the reader opens for
    that window (with the margin it reads around it), each with its size and time; None if none. """
    m = 1 + ISLAND
    st = {}

    def fingerprint(a, b, c, e):
        if not st:                  # what `files` needs, without opening a raster in this process
            from pyproj import Transformer
            st.update(sk_bounds=_sk_bounds(), evrf=evrf_sheets(), de=de_tiles(), idx=indexed_tiles(),
                      to_ll=Transformer.from_crs(CRS, 'EPSG:4326', always_xy=True),
                      to_cz=Transformer.from_crs(CRS, 'EPSG:3045', always_xy=True),
                      to_pl=Transformer.from_crs(CRS, 'EPSG:2180', always_xy=True),
                      systems={s: height_system(s) for _, s, _ in ORDER})
        bounds = (x0 + (c - m) * res, y0 - (b + m) * res, x0 + (e + m) * res, y0 - (a - m) * res)
        parts, read_ = [], []
        # in the reader's order, each source the window reads: how (resampling, height system), then its files
        for code, source, resampling in ORDER:
            if source in SOURCES:
                fs = files(st, source, bounds)
                if fs:
                    read_.append(source)
                    parts.append(f'{source} {code} {resampling} {st["systems"][source]}')
                    parts += [f'{source} {_stat(f)}' for f, _ in fs]
        if not parts:
            return None
        lidar = [s for s in read_ if s != 'FABDEM']
        if len(lidar) > 1:          # the reader's HOME rule decides this window: its code and outlines key it
            import inspect
            import hashlib
            parts.append('home ' + hashlib.sha256((inspect.getsource(at_home) + inspect.getsource(home_outlines)
                                                   + repr(HOME)).encode()).hexdigest()[:16])
            parts += [f'home {_stat(home_file(c))}' for s in lidar for c in HOME[s]]
        if 'PLE' in read_:          # Poland's sheets and rocks (ple_highest, pl_rocks) decide this window
            import inspect
            import hashlib
            parts.append('polish ' + hashlib.sha256((inspect.getsource(ple_highest) + inspect.getsource(pl_rocks)
                                                     + repr((ROCK_UP, ROCK_AREA, ROCK_R))).encode()).hexdigest()[:16])
        parts += [f'sea {_stat(wbm_tile(la, lo))}' for la, lo in degrees(st, bounds)]
        return '\n'.join(parts)
    return fingerprint


def grid_fingerprinter(root, x0, y0):
    """ The same over a grid `joint_grid.py` built: the blocks the window reads. A block `extend`
    kept is a hard link to the old one, with its size and time. """
    import joint_grid

    def fingerprint(a, b, c, e):
        X0, X1, Ytop, Ybot = int(x0) + c, int(x0) + e, int(y0) - a, int(y0) - b
        parts = []
        for i in range(X0 // joint_grid.BLOCK, (X1 - 1) // joint_grid.BLOCK + 1):
            for j in range(Ybot // joint_grid.BLOCK, (Ytop - 1) // joint_grid.BLOCK + 1):
                f = joint_grid.name(root, 'z', i, j)
                if os.path.exists(f):
                    parts.append(_stat(f))
        return '\n'.join(parts) if parts else None
    return fingerprint


def code_fingerprint():
    """ What decides every tile's cells besides its sources: how a window is read, warped, corrected,
    cleaned, and the GDAL and PROJ that do it. Which sources a tile reads, in what order, with which
    height system and grids, is in its own fingerprint (`fingerprinter`), so that adding a source, or a
    PROJ grid for another country, changes only the tiles it reaches. """
    import hashlib
    import inspect
    import pyproj
    import rasterio
    import catchments
    parts = [inspect.getsource(f) for f in (reader, _warp, _warp_into, correction, drop_islands, AsGiven, ocean,
                                            degrees, catchments.despike, catchments.heights)]
    # the reader's lines marked "per tile" are keyed by the tiles they act on (fingerprinter), not every tile
    parts[0] = ''.join(ln for ln in parts[0].splitlines(keepends=True) if '# per tile' not in ln)
    parts += [repr(v) for v in (ISLAND, CRS, catchments.SPIKE, catchments.MODEL, NO_DATA, TIDE, rasterio.__gdal_version__,
                                pyproj.proj_version_str)]
    return hashlib.sha256('\n'.join(parts).encode()).hexdigest()[:16]


def salt(res, grid_dir=None):
    """ What else decides a tile: the reader's code (`code_fingerprint`) and the resolution. Before
    2026-11-30 it also hashed the source list and every PROJ grid on the machine, so a new country
    re-flooded everything: blocks stored before then are not found by this one. """
    import inspect
    import joint_grid
    if grid_dir:
        return f'grid {res!r} ' + inspect.getsource(joint_grid.window)
    return f'v2 {code_fingerprint()} {res!r}'


def grid(s, n, w, e, res):
    """ The target grid covering the lon/lat box: top-left corner, rows, columns. """
    from pyproj import Transformer
    t = Transformer.from_crs('EPSG:4326', CRS, always_xy=True)
    lons = np.concatenate([np.linspace(w, e, 200), np.full(200, e), np.linspace(e, w, 200), np.full(200, w)])
    lats = np.concatenate([np.full(200, s), np.linspace(s, n, 200), np.full(200, n), np.linspace(n, s, 200)])
    xs, ys = t.transform(lons, lats)
    x0, x1 = math.floor(min(xs) / 1000) * 1000, math.ceil(max(xs) / 1000) * 1000
    y0, y1 = math.floor(min(ys) / 1000) * 1000, math.ceil(max(ys) / 1000) * 1000
    return x0, y1, int((y1 - y0) / res), int((x1 - x0) / res)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('bbox', help='S,N,W,E in degrees')
    ap.add_argument('out')
    ap.add_argument('--res', type=float, default=1.0)
    ap.add_argument('--threshold', type=float, default=30.0)
    ap.add_argument('--jobs', type=int, default=12)
    ap.add_argument('--tile', type=int, default=5000)
    ap.add_argument('--line-cutoff', type=float, default=100.0)
    ap.add_argument('--sources', default=','.join(ALL_SOURCES), help='which to read, comma-separated')
    ap.add_argument('--mask', help='GeoJSON outline (lon/lat): flood only the tiles of the box that touch it')
    ap.add_argument('--grid', help='read the terrain built by joint_grid.py in this folder (its sources)')
    ap.add_argument('--store', default=STORE, help=f'where the blocks are kept (default {STORE})')
    a = ap.parse_args()
    SOURCES.clear()
    SOURCES.update(v.strip() for v in a.sources.split(','))
    if SOURCES - set(ALL_SOURCES):
        ap.error(f'unknown sources: {SOURCES - set(ALL_SOURCES)}')
    s, n, w, e = (float(v) for v in a.bbox.split(','))
    bx0, by0, bH, bW = grid(s, n, w, e, a.res)
    if a.grid:
        import joint_grid
        meta = joint_grid.describe(a.grid)
        if a.res != meta['res']:
            ap.error(f'the grid is at {meta["res"]} m')
        if bx0 < meta['x0'] or by0 > meta['y0'] or bx0 + bW > meta['x0'] + meta['W'] or by0 - bH < meta['y0'] - meta['H']:
            ap.error(f'the box reaches beyond the grid built for {meta["bbox"]}')
        SOURCES.clear()
        SOURCES.update(meta['sources'])
        print(f'reading the grid in {a.grid}: {",".join(meta["sources"])}', flush=True)
    # the frame, and the tiles of it the box touches
    x0, y0 = FRAME_X0, FRAME_Y0
    H = W = frame(a.res, a.tile)
    r0, c0 = round((y0 - by0) / a.res), round((bx0 - x0) / a.res)
    tiles = [(i, j) for i in range(r0 // a.tile, (r0 + bH - 1) // a.tile + 1)
             for j in range(c0 // a.tile, (c0 + bW - 1) // a.tile + 1)]
    if a.mask:
        # only the tiles that touch the outline: the rest are no data, as beyond the box
        import shapely
        from shapely.geometry import box as sbox, shape
        from pyproj import Transformer
        g = json.load(open(a.mask))
        geom = shapely.union_all([shape(f['geometry']) for f in g['features']] if 'features' in g else [shape(g)])
        to = Transformer.from_crs('EPSG:4326', CRS, always_xy=True)
        geom = shapely.transform(geom, lambda c: np.column_stack(to.transform(c[:, 0], c[:, 1])))
        shapely.prepare(geom)
        side = a.tile * a.res
        n = len(tiles)
        tiles = [(i, j) for i, j in tiles
                 if geom.intersects(sbox(x0 + j * side, y0 - (i + 1) * side, x0 + (j + 1) * side, y0 - i * side))]
        print(f'{len(tiles)} of the box\'s {n} tiles touch {a.mask}', flush=True)
    print(f'{len(tiles)} tiles of {a.tile} × {a.tile} cells of {a.res:g} m in {CRS}, {a.jobs} workers, '
          f'blocks kept in {a.store}', flush=True)
    t0 = time.time()
    read = joint_grid.grid_reader(a.grid, int(x0), int(y0)) if a.grid else reader(x0, y0, a.res)
    fingerprint = grid_fingerprinter(a.grid, x0, y0) if a.grid else fingerprinter(x0, y0, a.res)
    import hashlib
    name = f'{os.path.splitext(os.path.basename(a.out))[0]}-{hashlib.sha256(os.path.abspath(a.out).encode()).hexdigest()[:8]}'
    rec, stats = run_store(read, fingerprint, a.store, H, W, a.tile, a.threshold, tiles=tiles,
                           salt=salt(a.res, a.grid), log=lambda m: print(m, flush=True), jobs=a.jobs, name=name)
    par, ta, tb = walk(rec['top'], rec['col'], rec['hz'], rec['cz'], rec['far'])
    proven = walk_settled(rec['top'], rec['col'], rec['hz'], rec['cz'], rec['far'], rec['border'], rec['weak'])
    line = walk_line(rec['top'], rec['col'], rec['hz'], rec['cz'], rec['far'], a.line_cutoff)
    print(f'{time.time() - t0:.0f} s: {len(rec["top"])} tops of P >= {a.threshold:g}, '
          f'{int((~rec["border"]).sum())} settled, {int(proven.sum())} with their parent proven; {len(ta)} ties',
          flush=True)
    np.savez_compressed(os.path.splitext(a.out)[0] + '.npz', **{k: v for k, v in rec.items() if isinstance(v, np.ndarray)},
                        x0=x0, y0=y0, res=a.res, H=H, W=W, threshold=a.threshold)
    from pyproj import Transformer
    back = Transformer.from_crs(CRS, 'EPSG:4326', always_xy=True)

    def ll(g):
        r, c = divmod(int(g), W)
        lo, la = back.transform(x0 + (c + 0.5) * a.res, y0 - (r + 0.5) * a.res)
        return [round(la, 7), round(lo, 7)]

    # which source each top and col stands on
    cells = np.concatenate([rec['top'], rec['col'][rec['col'] >= 0]])
    rr, cc = np.divmod(cells, W)
    xs, ys = x0 + (cc + 0.5) * a.res, y0 - (rr + 0.5) * a.res
    codes = joint_grid.sources_at(a.grid, xs, ys) if a.grid else sources_at(xs, ys, a.jobs)
    src_code = dict(zip(cells.tolist(), codes.tolist()))
    src_of = lambda g: NAMES[src_code[int(g)]]
    prom = np.where(rec['col'] >= 0, rec['hz'] - rec['cz'], rec['hz'])
    res = []
    for i in range(len(rec['top'])):
        x = dict(top=ll(rec['top'][i]), h=round(float(rec['hz'][i]), 2), prom=round(float(prom[i]), 2),
                 border=bool(rec['border'][i]), parent_proven=bool(proven[i]), source=src_of(rec['top'][i]))
        if rec['col'][i] >= 0:
            x.update(col=ll(rec['col'][i]), col_h=round(float(rec['cz'][i]), 2), col_source=src_of(rec['col'][i]))
        if par[i] >= 0:
            x['parent'] = ll(par[i])
        if line[i] >= 0:
            x['line'] = ll(line[i])
        res.append(x)
    st = {k: v for k, v in stats.items() if k != 'tiles'}
    st.update(tops=sum(t['tops'] for t in stats['tiles'] if t), ties=[[ll(p), ll(q)] for p, q in zip(ta, tb)],
              settled=int((~rec['border']).sum()), parent_proven=int(proven.sum()), store=a.store, box=a.bbox,
              line_cutoff=a.line_cutoff, crs=CRS, res=a.res,
              sources=sorted(SOURCES), grid=a.grid,
              source=', '.join(NAMES[c] for c, k, _ in ORDER if k in SOURCES and c != 4) +
                     (f', {model_name()} beyond them' if 'FABDEM' in SOURCES else '') +
                     '; heights EGM2008' + (', Italy\'s as given' if SOURCES & {k for k in INDEXED if not HEIGHTS[k]} else ''))
    with open(a.out, 'w') as f:
        json.dump(dict(stats=st, summits=res), f)
    if a.grid:
        joint_grid.close()
    print(f'-> {a.out}', flush=True)


if __name__ == '__main__':
    main()
