"""
The database from the one graph (`hetero.py`), step one: which tops of a finished run become summits, with
which key col, prominence parent, nearest higher point (NHP) and isolation parent (NHN), and what goes to
review instead. Step two, `manage.py apply_graph_db`, empties the box's summits and cols and writes these.

    cd lidar && uv run --project .. --group lidar python graph_db.py RUN.json OUT_DIR --nhp NHP.npz \
        [--nhn NHN.npz] [--needles needles.npy] [--keep S,N,W,E ...] [--jobs 12]

Rules (the user, 2026-12-19/20; see the memory notes rebuild-from-graph and one-graph-design):
- Kept: P >= 100 everywhere, P >= 10 where the top is the lidar's (region 'lidar'). A 'gap' top stands in the
  lidar region on the model's height (a lake, a hole in the survey): model quality, so P100 like the model's.
- Needles (`joint_changesets.NEEDLE`, `TOWERS`, read from that file, not copied): a top whose key col lies
  within 10 m is no summit and never a parent; the listed no-ground tops (`not-summits.json`) likewise.
- Settled only: a `border` top (its ground reaches the edge of the data: its key col may still change) is not
  written; listed.
- Suspected artifacts: a top whose NHP is nearer than 0.3 x its prominence is listed (review-artifacts) and
  written all the same: the user reviewed them, real points (2026-12-22).
- Inside the box only: the run's model box cut at 180 degrees (`hetero_nhp.MODEL_BOX`), less the --keep boxes
  (landmasses the box cuts, which stay as they are until their own graph).
- Prominence parent: the run's, or up its chain to the first top written. Proven where every step of that chain
  is (`parent_proven`) and stays inside the box; otherwise "cannot tell" (no parent written); "none" where the
  run has no parent at all (an island's or a landmass's high point).
- NHP: the run order's `nhp.npz` (status 0). NHN: `nhn.npz` (status 0) where its top is written; else none,
  counted. Without --nhn, no isolation parents (said in the report).

OUT_DIR/graph-db.npz: the written summits, in run order (`run`: index into the run), each with its key col;
OUT_DIR/graph-db.json: the parameters and counts; OUT_DIR/review-artifacts.{json,csv,html} and
OUT_DIR/review-border.json.

Names are not this step's: `apply_graph_db` carries the old summits' names over; the OSM and Wikidata passes
(`osm_col_names.py`, the Wikidata labels) run after it on the summits it wrote.
"""
import argparse
import ast
import collections
import csv
import html
import json
import math
import os
import sys

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
LIDAR, GAP, MODEL = 0, 1, 2
REGIONS = {'lidar': LIDAR, 'gap': GAP, 'model': MODEL}
PROVEN, CANNOT_TELL, NONE = 0, 1, 2
FLAGS = {PROVEN: 'proven', CANNOT_TELL: 'cannot tell', NONE: 'none'}
THR_LIDAR, THR_MODEL = 10.0, 100.0   # P10 in the lidar region, gap tops included (the user, 2026-12-22); P100 elsewhere
ISLAND_MARGIN = 100.0  # m: a landmass the box cuts keeps its high point if it stands this far above all its ground beyond
ARTIFACT = 0.3                  # NHP nearer than this x prominence: suspected artifact (the user, 2026-12-20)
NAME_M, NAME_DH = 150.0, 30.0   # an old named point carries its name to the nearest new one this near, this level
RIVER_M, RIVER_DH = 300.0, 30.0  # a river's col moves to the nearest new col this near, this level
SOURCE = 'One graph 2026-12-16 run7 (lidar 1 m + GEDTM30 v1.2)'
MODEL_DATASET = 'GEDTM30 v1.2 (OpenGeoHub, CC BY 4.0)'
JOINT = 'Joint lidar 1 m (DMR 5.0, DMR 5G, NMT, ALS-DGM, DGM1)'
# Italy's lidar heights as given (joint_changesets.IT_DATUM; a call there, not a literal, so copied)
IT_DATUM = dict(code='IT-Genova1942', name='Italian orthometric heights (Genova 1942)', crs='EPSG:4258+5214',
                kind='orthometric', notes='Tide gauge of Genoa, 1942; ITALGEO2005 (Trentino) and the provincial '
                'geoid (South Tyrol) realise it. No free PROJ grid converts it: heights in it are compared as given.')


def constants(file, *names):
    """ Module-level literal assignments of `file`, read without running it (joint_changesets.py is a
    script: importing it would run it). """
    out = {}
    for node in ast.parse(open(file).read()).body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name) \
                and node.targets[0].id in names:
            out[node.targets[0].id] = ast.literal_eval(node.value)
    missing = set(names) - set(out)
    if missing:
        raise RuntimeError(f'{file}: no literal {", ".join(sorted(missing))}')
    return out


_jc = constants(os.path.join(HERE, 'joint_changesets.py'), 'NEEDLE', 'TOWERS')
NEEDLE, TOWERS = _jc['NEEDLE'], _jc['TOWERS']
MODEL_BOX = constants(os.path.join(HERE, 'hetero_nhp.py'), 'MODEL_BOX')['MODEL_BOX']   # lon0, lat0, lon1, lat1


def metres(lat1, lon1, lat2, lon2):
    """ Equirectangular metres, as `joint_changesets.dist` (arrays or numbers). """
    k = np.cos(np.radians((np.asarray(lat1) + np.asarray(lat2)) / 2))
    return np.hypot((np.asarray(lon1) - lon2) * 111320 * k, (np.asarray(lat1) - lat2) * 110574)


def in_area(lat, lon, box=MODEL_BOX, keep=()):
    """ Inside the box (lon0, lat0, lon1, lat1) and in none of the keep boxes (S, N, W, E). """
    lat, lon = np.asarray(lat, float), np.asarray(lon, float)
    ok = (lon >= box[0]) & (lon <= box[2]) & (lat >= box[1]) & (lat <= box[3])
    for s, n, w, e in keep:
        ok &= ~((lat >= s) & (lat <= n) & (lon >= w) & (lon <= e))
    return ok


class Run:
    """ A run's tops as arrays, in its order. """

    def __init__(self, summits):
        n = len(summits)
        f = lambda: np.full(n, np.nan)
        self.lat, self.lon, self.h, self.prom = f(), f(), f(), f()
        self.col_lat, self.col_lon, self.col_h = f(), f(), f()
        self.region, self.col_region = np.zeros(n, np.int8), np.full(n, -1, np.int8)
        self.border, self.proven = np.zeros(n, bool), np.zeros(n, bool)
        self.parent = np.full(n, -1, np.int64)
        at = {}
        for i, t in enumerate(summits):
            self.lat[i], self.lon[i] = t['top']
            self.h[i], self.prom[i] = t['h'], t['prom']
            self.region[i] = REGIONS[t['region']]
            self.border[i], self.proven[i] = t['border'], t['parent_proven']
            if t.get('col') is not None:
                self.col_lat[i], self.col_lon[i] = t['col']
                self.col_h[i] = t['col_h']
                self.col_region[i] = REGIONS[t['col_region']]
            at[(t['top'][0], t['top'][1])] = i
        self.lost_parents = 0
        for i, t in enumerate(summits):
            p = t.get('parent')
            if isinstance(p, int):              # an index, should a run write one
                self.parent[i] = p
            elif p:
                j = at.get((p[0], p[1]), -1)
                self.lost_parents += j < 0
                self.parent[i] = j
        self.has_col = ~np.isnan(self.col_h)
        self.n = n

    @classmethod
    def load(cls, path):
        d = json.load(open(path))
        run = cls(d['summits'])
        run.stats = d.get('stats', {})
        return run


def needles(run):
    """ Key col within NEEDLE m of the top, but for the hand-checked towers (`joint_changesets.tower`). """
    d = metres(run.lat, run.lon, run.col_lat, run.col_lon)
    out = run.has_col & (d < NEEDLE)
    for la, lo, _ in TOWERS:
        out &= ~(metres(run.lat, run.lon, la, lo) <= 5)
    return out


def no_ground(run, listed):
    """ Tops within a listed no-ground entry's radius ({at: [lat, lon], m}). """
    out = np.zeros(run.n, bool)
    for e in listed:
        out |= metres(run.lat, run.lon, e['at'][0], e['at'][1]) <= e['m']
    return out


def thresholds(run):
    return np.where(run.region <= GAP, THR_LIDAR, THR_MODEL)


def select(run, nhp=None, nhn=None, listed=(), box=MODEL_BOX, keep=(), resolved=None, proven=None, via_model=None):
    """
    Everything the writer decides, as arrays in run order: `written`, why the rest is not, each written top's
    parent (an index into the run, -1 none) and its flag, NHP and NHN. `nhp`, `nhn`: dicts of arrays (the npz).
    `resolved`: border tops settled after all (`settle_islands`); `proven`: the parents' proof with them settled
    (`reprove`), in place of the run's.
    """
    n = run.n
    border = run.border & ~resolved if resolved is not None else run.border
    proven = run.proven if proven is None else proven
    r = dict(inbox=in_area(run.lat, run.lon, box, keep), big=run.prom >= thresholds(run),
             needle=needles(run), no_ground=no_ground(run, listed), border=border.copy())
    cand = r['big'] & r['inbox'] & ~r['needle'] & ~r['no_ground'] & ~border
    nhp_ok = np.zeros(n, bool)
    if nhp is not None:
        nhp_ok = (np.asarray(nhp['status']) == 0) & np.isfinite(nhp['metres'])
        r['nhp_lat'], r['nhp_lon'], r['nhp_m'] = (np.asarray(nhp[k], float) for k in ('nhp_lat', 'nhp_lon', 'metres'))
    r['nhp_ok'] = nhp_ok
    with np.errstate(invalid='ignore'):
        r['artifact'] = cand & nhp_ok & (np.where(nhp_ok, r.get('nhp_m', 0), np.inf) < ARTIFACT * run.prom)
    r['suspect'] = np.zeros(len(cand), bool)                              # none: the user found them real (2026-12-22)
    written = r['written'] = cand

    # prominence parents: up the run's chain to the first top written
    par, flag = np.full(n, -1, np.int64), np.full(n, NONE, np.int8)
    skipped, outside = np.zeros(n, np.int32), np.zeros(n, bool)
    for i in np.nonzero(written)[0]:
        p, ok, k, out = run.parent[i], bool(proven[i]), 0, False
        if p < 0:
            flag[i] = CANNOT_TELL if (run.has_col[i] and not ok) else NONE
            continue
        while p >= 0 and not written[p] and k < 100000:
            out |= not r['inbox'][p]
            ok &= bool(proven[p])
            p, k = run.parent[p], k + 1
        skipped[i], outside[i] = k, out
        if via_model is not None and via_model[i]:
            flag[i] = CANNOT_TELL                    # the true parent may be a P30 of the model the graph lacks
        elif p >= 0 and ok and not out:
            par[i], flag[i] = p, PROVEN
        else:
            flag[i] = CANNOT_TELL
    r.update(parent=par, flag=flag, skipped=skipped, outside=outside)

    # isolation parents: the NHN where its top is written (and the NHP, which it hangs off, is there)
    iso = np.full(n, -1, np.int64)
    r['nhn_given'] = nhn is not None
    if nhn is not None:
        k = np.asarray(nhn['nhn'], np.int64)
        good = written & nhp_ok & (np.asarray(nhn['status']) == 0) & (k >= 0)
        good[good] &= written[k[good]]
        iso[good] = k[good]
        r['nhn_ok'] = written & nhp_ok & (np.asarray(nhn['status']) == 0) & (k >= 0)
    r['iso'] = iso
    return r


def settle_islands(run, box=MODEL_BOX, keep=(), log=print):
    """
    The run flags a landmass's high point `border` when its ground reached the edge of the data anywhere (a void, a
    strip of no data, the box): Everest, Fuji, Ben Nevis. Settled after all if its landmass (Natural Earth's countries
    joined, across the antimeridian too) lies inside the box, or if every 1-degree GEDTM30 tile its land beyond the
    box touches stays ISLAND_MARGIN below it (the highest cell of the tile: an upper bound). Else (Australia cut at
    35 S: Kosciuszko beyond) it stays border. Returns (settled bool array, [report rows]).
    """
    from shapely.geometry import Point as SPoint, box as sbox, shape
    from shapely.ops import unary_union
    from shapely.strtree import STRtree
    sys.path.insert(0, HERE)
    from data import path
    out, rows = np.zeros(run.n, bool), []
    todo = np.nonzero(run.border & ~run.has_col & in_area(run.lat, run.lon, box, keep) & (run.prom >= thresholds(run)))[0]
    if not len(todo):
        return out, rows
    feats = json.load(open(path('naturalearth', 'ne_10m_admin_0_countries.geojson')))['features']
    land = unary_union([shape(f['geometry']).buffer(0.005) for f in feats])
    polys = list(land.geoms) if hasattr(land, 'geoms') else [land]
    tree = STRtree(polys)
    inside = sbox(box[0], box[1], box[2], box[3])
    for k in keep:                     # S, N, W, E: left as they are, so beyond this graph
        inside = inside.difference(sbox(k[2], k[0], k[3], k[1]))
    tile_max = {}

    def highest(lat0, lon0):
        if (lat0, lon0) not in tile_max:
            import rasterio
            f = os.path.join(path('intcm', 'GEDTM30', env='TREELINE_GEDTM30'),
                             f'{"N" if lat0 >= 0 else "S"}{abs(lat0):02d}{"E" if lon0 >= 0 else "W"}{abs(lon0):03d}.tif')
            if not os.path.exists(f):
                tile_max[(lat0, lon0)] = np.nan          # no tile: no land there, or unknown
            else:
                with rasterio.open(f) as src:
                    a = src.read(1, masked=True)
                    tile_max[(lat0, lon0)] = float(a.max()) * (src.scales[0] or 1) if a.count() else -np.inf
        return tile_max[(lat0, lon0)]

    for i in todo:
        pt = SPoint(run.lon[i], run.lat[i])
        near = [polys[j] for j in tree.query(pt.buffer(0.05))]
        if not near:
            rows.append(dict(index=int(i), lat=run.lat[i], lon=run.lon[i], h=run.h[i], settled=False,
                             why='no Natural Earth land within 5 km'))
            continue
        P = min(near, key=lambda g: g.distance(pt))
        parts = [P.difference(inside)]
        b = P.bounds
        if b[2] >= 179.99 or b[0] <= -179.99:              # across the antimeridian: the other side's land too
            for g in polys:
                gb = g.bounds
                if (gb[0] <= -179.99 if b[2] >= 179.99 else gb[2] >= 179.99) and gb[1] <= b[3] and gb[3] >= b[1]:
                    parts.append(g)
        beyond = unary_union([g for g in parts if not g.is_empty]) if any(not g.is_empty for g in parts) else None
        if beyond is None or beyond.area < 1e-6:
            out[i] = True
            rows.append(dict(index=int(i), lat=run.lat[i], lon=run.lon[i], h=run.h[i], settled=True,
                             why='its landmass lies inside the box'))
            continue
        top, unknown = -np.inf, 0
        x0, y0, x1, y1 = beyond.bounds
        for la in range(math.floor(y0), math.ceil(y1)):
            for lo in range(math.floor(x0), math.ceil(x1)):
                if not beyond.intersects(sbox(lo, la, lo + 1, la + 1)):
                    continue
                m = highest(la, lo)
                if np.isnan(m):
                    unknown += 1
                else:
                    top = max(top, m)
                if top > run.h[i] - ISLAND_MARGIN:
                    break
            if top > run.h[i] - ISLAND_MARGIN:
                break
        ok = top <= run.h[i] - ISLAND_MARGIN
        out[i] = ok
        rows.append(dict(index=int(i), lat=run.lat[i], lon=run.lon[i], h=run.h[i], settled=bool(ok),
                         why=f'landmass cut by the box; highest ground beyond {top:.0f} m'
                             + (f' ({unknown} tiles beyond without GEDTM30)' if unknown else '')))
    log(f'border high points: {int(out.sum())} of {len(todo)} settled')
    return out, rows


def model_walks(run_path, run):
    """
    Tops under P100 in the lidar region (lidar and gap) whose parent the walk finds across the model: its key col in
    the model, or a top on the way (the parent included) or such a top's key col there. The model holds P100 only,
    so the true parent may be a P30 there the graph does not have: their parents are "cannot tell" (the user,
    2026-12-22). A P100's parent is more prominent still, so a P100 the model has: proven where the walk proves it.
    """
    rec = np.load(os.path.splitext(run_path)[0] + '.npz')
    tops, col, hz, cz, far = rec['top'], rec['col'], rec['hz'], rec['cz'], rec['far']
    prom = np.where(col >= 0, hz - cz, hz)
    model = run.region == MODEL
    model_col = run.col_region == MODEL
    out = np.zeros(run.n, bool)
    for s in np.nonzero((run.region <= GAP) & (run.prom < THR_MODEL))[0]:
        hit, p = bool(model_col[s]), far[s]
        for _ in range(run.n + 1):
            if hit or p < 0:
                break
            i = np.searchsorted(tops, p)
            if i >= run.n or tops[i] != p:
                break
            hit = bool(model[i] or (model_col[i] and prom[i] <= prom[s]))
            if prom[i] > prom[s]:
                break
            p = far[i]
        out[s] = hit
    return out


def reprove(run_path, run, resolved):
    """ The run's parent proof (`catchments.walk_settled`) again, with the settled border tops no longer border:
    only for the tops it did not prove and that are neither border nor weak themselves. """
    rec = np.load(os.path.splitext(run_path)[0] + '.npz')
    tops, col, hz, cz, far, weak = rec['top'], rec['col'], rec['hz'], rec['cz'], rec['far'], rec['weak']
    if len(tops) != run.n:
        raise SystemExit(f'{run_path}: npz has {len(tops)} tops, the json {run.n}')
    border = rec['border'] & ~resolved
    prom = np.where(col >= 0, hz - cz, hz)
    proven = run.proven.copy()
    for s in np.nonzero(~proven & ~border & ~weak)[0]:
        ok, p = True, far[s]
        for _ in range(run.n + 1):
            if p < 0:
                break
            i = np.searchsorted(tops, p)
            if i >= run.n or tops[i] != p or border[i] or (prom[i] <= prom[s] and weak[i]):
                ok = False
                break
            if prom[i] > prom[s]:
                break
            p = far[i]
        proven[s] = ok
    return proven


def counts(run, r):
    """ The report's numbers for a selection. """
    w = r['written']
    reg = {name: int((w & (run.region == code)).sum()) for name, code in REGIONS.items()}
    p100 = w & (run.prom >= THR_MODEL)
    c = dict(
        tops=int(run.n), in_box=int(r['inbox'].sum()),
        under_threshold=int((r['inbox'] & ~r['big']).sum()),
        needles=int((r['inbox'] & r['big'] & r['needle']).sum()),
        no_ground=int((r['inbox'] & r['big'] & r['no_ground'] & ~r['needle']).sum()),
        border=int((r['inbox'] & r['big'] & r['border'] & ~r['needle'] & ~r['no_ground']).sum()),
        suspects_written=int((r['written'] & r['suspect']).sum()),
        suspected_artifacts=int(r['artifact'].sum()),
        written=int(w.sum()), written_by_region=reg,
        written_p100=int(p100.sum()), written_p10_lidar=int((w & ~p100).sum()),
        islands=int((w & ~run.has_col).sum()),
        lidar_tops_on_model_cols=int((w & (run.region == LIDAR) & (run.col_region >= GAP)).sum()),
        parents={FLAGS[f]: int((w & (r['flag'] == f)).sum()) for f in FLAGS},
        parents_walked_past_unwritten=int((w & (r['parent'] >= 0) & (r['skipped'] > 0)).sum()),
        cannot_tell_outside_box=int((w & r['outside']).sum()),
        nhp_set=int((w & r['nhp_ok']).sum()), nhp_missing=int((w & ~r['nhp_ok']).sum()),
        nhn_given=r['nhn_given'],
    )
    if r['nhn_given']:
        c.update(nhn_set=int((r['iso'] >= 0).sum()),
                 nhn_top_not_written=int((r['nhn_ok'] & (r['iso'] < 0)).sum()),
                 nhn_missing=int((w & ~r['nhn_ok']).sum()))
    sh = collections.Counter((round(a, 7), round(b, 7)) for a, b in zip(run.col_lat[w & run.has_col], run.col_lon[w & run.has_col]))
    c['key_cols_shared'] = int(sum(v for v in sh.values() if v > 1))
    return c


# ---------------------------------------------------------------------------------------- matching old to new

class Grid:
    """ Points on a 0.01 degree grid, for those within a few hundred metres. """

    def __init__(self, lat, lon):
        self.lat, self.lon = np.asarray(lat, float), np.asarray(lon, float)
        self.cells = collections.defaultdict(list)
        for i, (a, b) in enumerate(zip(np.round(self.lat, 2), np.round(self.lon, 2))):
            self.cells[(a, b)].append(i)

    def near(self, lat, lon):
        a, b = round(lat, 2), round(lon, 2)
        return [i for dy in (-0.01, 0, 0.01) for dx in (-0.01, 0, 0.01)
                for i in self.cells.get((round(a + dy, 2), round(b + dx, 2)), ())]


def match(old, lat, lon, h, max_m, max_dh, grid=None, taken=None):
    """
    Old points to new ones, one to one: each old (key, lat, lon, height) to the nearest new point within `max_m`
    whose height is within `max_dh`; nearer pairs first. Returns ({key: index}, [unmatched (key, nearest index or
    None, metres, dh)]). `taken`: indices no old point may have.
    """
    grid = grid or Grid(lat, lon)
    h = np.asarray(h, float)
    pairs, best = [], {}
    for key, la, lo, hh in old:
        c = grid.near(la, lo)
        if not c:
            best[key] = (None, None, None)
            continue
        c = np.asarray(c)
        d = metres(la, lo, grid.lat[c], grid.lon[c])
        dh = h[c] - hh if hh is not None else np.zeros(len(c))
        j = int(np.argmin(d))
        best[key] = (int(c[j]), float(d[j]), float(dh[j]))
        for i, di, dhi in zip(c, d, dh):
            if di <= max_m and abs(dhi) <= max_dh:
                pairs.append((float(di), abs(float(dhi)), key, int(i)))
    pairs.sort(key=lambda x: (x[0], x[1]))
    out, used = {}, set(taken or ())
    for _, _, key, i in pairs:
        if key in out or i in used:
            continue
        out[key] = i
        used.add(i)
    unmatched = [(k, *best[k]) for k, *_ in old if k not in out]
    return out, unmatched


# ---------------------------------------------------------------------------------------- heights, places, sources

def place(lat, lon, h, region, jobs=1, countries=True, sources=True, log=print):
    """
    Countries (OSM outlines, `borders.py`), source (the survey under a lidar top: `joint.sources_at`; GEDTM30
    for gap and model) and altitude with its datum, as `joint_changesets.height` sets them: Bpv in Slovakia and
    Czechia and on their borders, PL-EVRF2007 on the Polish surveys, Italy's surveys as given, else EGM2008.
    Returns (countries ['sk,pl', ...], source names, altitude, datum codes, EGM2008 height or NaN).
    """
    n = len(lat)
    sys.path.insert(0, HERE)
    cs = [''] * n
    if countries:
        cs = countries_of(lat, lon, jobs)
    src = np.array([MODEL_DATASET] * n, dtype=object)
    datum = np.array(['EGM2008'] * n, dtype=object)
    lid = np.nonzero(region == LIDAR)[0]
    label = np.array([JOINT] * len(lid), dtype=object)
    as_given = set()
    if sources and len(lid):
        import joint
        from pyproj import Transformer
        joint.SOURCES = set(joint.ALL_SOURCES) - {'FABDEM'}
        x, y = Transformer.from_crs('EPSG:4326', joint.CRS, always_xy=True).transform(lon[lid], lat[lid])
        code = joint.sources_at(x, y, jobs=jobs)
        label = np.array([joint.NAMES.get(int(c), 'no data') for c in code], dtype=object)
        as_given = {joint.NAMES[joint.CODES[k]] for k in joint.INDEXED if not joint.HEIGHTS[k]}
        log(f'  sources: {dict(collections.Counter(label.tolist()))}')
    elif len(lid):
        log('  sources not read (--no-sources): lidar tops in Italy taken as Italian surveys (as given)')
    src[lid] = [dataset(s, lat[i], lon[i]) for s, i in zip(label, lid)]
    alt = np.round(np.asarray(h, float), 2)
    egm = np.asarray(h, float).copy()
    it = np.zeros(n, bool)
    if sources:
        it[lid] = [s in as_given for s in label]
    else:
        it[lid] = ['it' in cs[i].split(',') for i in lid]
    datum[it], egm[it] = IT_DATUM['code'], np.nan
    from pyproj import Transformer
    for want, to, crs in (
            (np.array(['sk' in c.split(',') or 'cz' in c.split(',') for c in cs]) & ~it, 'Bpv', 'EPSG:4258+8357'),
            (np.isin(src, ['NMT EVRF2007 (PL)', 'NMT KRON86 (older) (PL)']) & ~it, 'PL-EVRF2007', 'EPSG:4258+9651')):
        k = np.nonzero(want & (datum == 'EGM2008'))[0]
        if not len(k):
            continue
        t = Transformer.from_crs('EPSG:4326+3855', crs, always_xy=True, allow_ballpark=False)
        z = np.asarray(t.transform(lon[k], lat[k], np.asarray(h, float)[k], errcheck=False)[2], float)
        good = np.isfinite(z) & (np.abs(z) < 1e5)
        alt[k[good]], datum[k[good]] = np.round(z[good], 2), to
        log(f'  {to}: {int(good.sum())} converted, {int((~good).sum())} outside its grid (EGM2008 kept)')
    return cs, src, alt, datum, egm


DATASET = {'DMR 5.0 (SK)': 'DMR 5.0', 'DMR 5G (CZ)': 'DMR 5G (ČÚZK)', 'ALS-DGM (AT)': 'ALS-DGM (BEV)',
           'NMT EVRF2007 (PL)': 'NMT EVRF2007 (PL)', 'NMT KRON86 (PL)': 'NMT KRON86 (older) (PL)',
           'GEDTM30': MODEL_DATASET, 'no data': JOINT}
_de = None


def dataset(label, lat, lon):
    """ The database's source name for a lidar top on `label`: per German state, by the tile under it
    (as `joint_changesets.dataset`). """
    global _de
    if label != 'DGM1 (DE)':
        return DATASET.get(label, label)
    if _de is None:
        import joint
        import sources as _sources
        from pyproj import Transformer
        _de = (joint.de_tiles(), {_sources.folder(x): x for x in _sources.SOURCES if x['key'].startswith('DE-')},
               Transformer.from_crs('EPSG:4326', 'EPSG:3035', always_xy=True))
    cells, by_dir, to3035 = _de
    x, y = to3035.transform(lon, lat)
    for x0, y0, x1, y1, f in cells.get((int(x // 10000), int(y // 10000)), ()):
        if x0 <= x <= x1 and y0 <= y <= y1:
            for d, s in by_dir.items():
                if f.startswith(d + os.sep):
                    return f'{s["label"]} (DE)'
    return 'DGM1 (DE)'


_B = None


def _countries_job(idx):
    lat, lon, b = _B
    return [','.join(sorted(b.countries(float(lat[i]), float(lon[i]))[0])) for i in idx]


def countries_of(lat, lon, jobs=1):
    """ OSM's countries at each point (`borders.Borders`: within 100 m of a line both; pinned points as set); '' where none. """
    global _B
    import borders
    _B = (np.asarray(lat), np.asarray(lon), borders.Borders())
    idx = np.array_split(np.arange(len(lat)), max(1, jobs * 64))
    if jobs <= 1:
        out = [x for part in idx for x in _countries_job(part)]
    else:
        import multiprocessing
        with multiprocessing.get_context('fork').Pool(jobs) as pool:
            out = [x for part in pool.map(_countries_job, idx, chunksize=1) for x in part]
    _B = None
    return out


# ---------------------------------------------------------------------------------------- review files

def freemap(lat, lon, zoom=17):
    """ As `report.fm` (a script there, not importable), in the format the user gave. """
    return f'https://www.freemap.sk/?map={zoom}/{lat:.5f}/{lon:.5f}'


def write_review(path, rows, title, columns):
    """ rows: dicts with lat, lon and `columns`; written as JSON, CSV and HTML with Freemap links. """
    for x in rows:
        x['freemap'] = freemap(x['lat'], x['lon'])
    with open(path + '.json', 'w') as f:
        json.dump(rows, f, indent=0)
    cols = ['lat', 'lon'] + columns + ['freemap']
    with open(path + '.csv', 'w', newline='') as f:
        w = csv.DictWriter(f, cols, extrasaction='ignore')
        w.writeheader()
        w.writerows(rows)
    with open(path + '.html', 'w') as f:
        f.write(f'<!DOCTYPE html><meta charset="utf-8"><title>{html.escape(title)}</title>'
                f'<style>body{{font:14px sans-serif}}td,th{{padding:2px 8px;text-align:right}}</style>'
                f'<h1>{html.escape(title)}</h1><p>{len(rows)} rows</p><table><tr>'
                + ''.join(f'<th>{html.escape(c)}</th>' for c in cols[:-1]) + '<th>map</th></tr>\n')
        for x in rows:
            f.write('<tr>' + ''.join(f'<td>{html.escape(str(x.get(c, "")))}</td>' for c in cols[:-1])
                    + f'<td><a href="{html.escape(x["freemap"])}">Freemap</a></td></tr>\n')
        f.write('</table>\n')


# ---------------------------------------------------------------------------------------- main

def place_reusing(args, w, prev, pre, jobs, sources, relook=(), shared=()):
    """ `place` for the rows `w` (run indices), taking what an earlier graph-db.npz of the same run has (`prev`:
    rows by run index, same top or key col, so the same place) and looking up only the rest. """
    lat, lon, h, region = args
    n = len(w)
    cs = np.zeros(n, 'U64'); src = np.zeros(n, 'U80'); alt = np.zeros(n); datum = np.zeros(n, 'U24')
    egm = np.full(n, np.nan)
    new = np.ones(n, bool)
    if prev is not None:
        at = {int(r): k for k, r in enumerate(prev['run'])}
        k_new = np.array([at.get(int(r), -1) for r in w])
        same = k_new >= 0
        ks = k_new[same]
        same[same] = (np.nan_to_num(prev[pre + 'lat'][ks]) == lat[same]) & (np.nan_to_num(prev[pre + 'lon'][ks]) == lon[same])
        same &= np.array([bool(c) for c in np.where(k_new >= 0, prev[pre + 'countries'][np.maximum(k_new, 0)], '')])
        for s_, n_, w_, e_ in relook:
            same &= ~((lat >= s_) & (lat <= n_) & (lon >= w_) & (lon <= e_))
        if shared:
            two = np.array([',' in c for c in np.where(k_new >= 0, prev[pre + 'countries'][np.maximum(k_new, 0)], '')])
            for s_, n_, w_, e_ in shared:
                same &= ~(two & (lat >= s_) & (lat <= n_) & (lon >= w_) & (lon <= e_))
        ko = k_new[same]
        cs[same], src[same] = prev[pre + 'countries'][ko], prev[pre + 'source'][ko]
        alt[same], datum[same], egm[same] = prev[pre + 'alt'][ko], prev[pre + 'datum'][ko], prev[pre + 'egm'][ko]
        new = ~same
        print(f'  {int(same.sum())} reused, {int(new.sum())} to look up')
    if new.any():
        c2, s2, a2, d2, e2 = place(lat[new], lon[new], h[new], region[new], jobs, sources=sources)
        cs[new], src[new], alt[new], datum[new], egm[new] = c2, s2, a2, d2, e2
    return list(cs), src, alt, datum, egm


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    ap.add_argument('run')
    ap.add_argument('out')
    ap.add_argument('--nhp', required=True)
    ap.add_argument('--nhn', help='nhn.npz; without it no isolation parents are written (reported)')
    ap.add_argument('--needles', help="needles.npy: indices checked against the rule's own (reported, not used)")
    ap.add_argument('--not-summits', default=None, help='the no-ground list (default $TREELINE_DATA/products/not-summits.json)')
    ap.add_argument('--keep', nargs='*', default=['63,67,-25,-13'],
                    help='S,N,W,E boxes left as they are (landmasses the box cuts); default Iceland')
    ap.add_argument('--jobs', type=int, default=1)
    ap.add_argument('--no-places', action='store_true', help='skip countries, sources and datums (a dry look)')
    ap.add_argument('--no-sources', action='store_true', help='skip the survey lookup (sources_at) only')
    ap.add_argument('--reuse', help='an earlier graph-db.npz of the same run: its places (countries, sources, datums) '
                    'are taken for the tops and key cols it has, only the rest looked up')
    ap.add_argument('--relook', nargs='*', default=[], help='S,N,W,E boxes whose tops are looked up again with --reuse '
                    '(outlines added since); tops without a country always are')
    ap.add_argument('--relook-shared', nargs='*', default=[], help='S,N,W,E boxes whose tops in two or more countries '
                    'are looked up again with --reuse (the band along a border narrowed)')
    a = ap.parse_args(argv)
    os.makedirs(a.out, exist_ok=True)
    sys.path.insert(0, HERE)
    from data import path
    keep = [tuple(float(v) for v in k.split(',')) for k in a.keep]
    run = Run.load(a.run)
    print(f'{run.n} tops; {run.lost_parents} parents not found among them')
    nhp = dict(np.load(a.nhp))
    nhn = dict(np.load(a.nhn)) if a.nhn and os.path.exists(a.nhn) else None
    for name, z in (('nhp', nhp), ('nhn', nhn)):
        if z is not None and len(next(iter(z.values()))) != run.n:
            raise SystemExit(f'{name}: {len(next(iter(z.values())))} entries, the run has {run.n}')
    ns = a.not_summits or path('products', 'not-summits.json')
    listed = json.load(open(ns)) if os.path.exists(ns) else []
    resolved, island_rows = settle_islands(run, MODEL_BOX, keep)
    proven = reprove(a.run, run, resolved) if resolved.any() else None
    if proven is not None:
        print(f'parents proven again with them settled: {int((proven & ~run.proven).sum())} more')
    via_model = model_walks(a.run, run)
    r = select(run, nhp, nhn, listed, MODEL_BOX, keep, resolved=resolved, proven=proven, via_model=via_model)
    c = counts(run, r)
    c['parents_cannot_tell_via_the_model'] = int((r['written'] & via_model & (r['flag'] == CANNOT_TELL)).sum())
    c['border_high_points_settled'] = int(resolved.sum())
    if proven is not None:
        c['parents_proven_by_settling'] = int((proven & ~run.proven).sum())
    json.dump([{k: (round(float(v), 6) if isinstance(v, (float, np.floating)) else v) for k, v in x.items()}
               for x in island_rows], open(os.path.join(a.out, 'review-border-islands.json'), 'w'), indent=0)
    if a.needles:
        given = np.zeros(run.n, bool)
        given[np.load(a.needles)] = True
        c['needles_file'] = dict(entries=int(given.sum()), rule=int(r['needle'].sum()),
                                 both=int((given & r['needle']).sum()), file_only=int((given & ~r['needle']).sum()),
                                 rule_only=int((~given & r['needle']).sum()))
    w = np.nonzero(r['written'])[0]
    pos = np.full(run.n, -1, np.int64)
    pos[w] = np.arange(len(w))
    out = dict(run=w, lat=run.lat[w], lon=run.lon[w], h=run.h[w], prom=run.prom[w], region=run.region[w],
               col_lat=run.col_lat[w], col_lon=run.col_lon[w], col_h=run.col_h[w], col_region=run.col_region[w],
               parent=np.where(r['parent'][w] >= 0, pos[np.maximum(r['parent'][w], 0)], -1), flag=r['flag'][w],
               nhp_lat=np.where(r['nhp_ok'][w], r.get('nhp_lat', np.full(run.n, np.nan))[w], np.nan),
               nhp_lon=np.where(r['nhp_ok'][w], r.get('nhp_lon', np.full(run.n, np.nan))[w], np.nan),
               iso=np.where(r['iso'][w] >= 0, pos[np.maximum(r['iso'][w], 0)], -1), suspect=r['suspect'][w])
    if not a.no_places:
        hc = np.where(np.isnan(out['col_h']), 0.0, out['col_h'])
        top_args = (out['lat'], out['lon'], out['h'], out['region'])
        col_args = (np.nan_to_num(out['col_lat']), np.nan_to_num(out['col_lon']), hc, np.maximum(out['col_region'], 0))
        prev = dict(np.load(a.reuse)) if a.reuse else None
        if prev is not None and 'countries' not in prev:
            raise SystemExit(f'{a.reuse}: written with --no-places')
        print('places of the tops')
        relook = [tuple(float(v) for v in b.split(',')) for b in a.relook]
        shared = [tuple(float(v) for v in b.split(',')) for b in a.relook_shared]
        cs, src, alt, datum, egm = place_reusing(top_args, w, prev, '', a.jobs, not a.no_sources, relook, shared)
        print('places of the key cols')
        ccs, csrc, calt, cdatum, cegm = place_reusing(col_args, w, prev, 'col_', a.jobs, not a.no_sources, relook, shared)
        out.update(countries=np.array(cs, 'U64'), source=np.array(src.tolist(), 'U80'), alt=alt,
                   datum=np.array(datum.tolist(), 'U24'), egm=egm, col_countries=np.array(ccs, 'U64'),
                   col_source=np.array(csrc.tolist(), 'U80'), col_alt=calt, col_datum=np.array(cdatum.tolist(), 'U24'),
                   col_egm=cegm)
        c['no_country'] = int(sum(1 for x in cs if not x))
        c['datums'] = dict(collections.Counter(datum.tolist()))
    np.savez_compressed(os.path.join(a.out, 'graph-db.npz'), **out)
    meta = dict(run=os.path.abspath(a.run), nhp=os.path.abspath(a.nhp), nhn=a.nhn and os.path.abspath(a.nhn),
                box=MODEL_BOX, keep=keep, thresholds=dict(lidar=THR_LIDAR, gap=THR_LIDAR, model=THR_MODEL),
                needle=NEEDLE, artifact=ARTIFACT, source=SOURCE, datums=[IT_DATUM], places=not a.no_places,
                counts=c)
    json.dump(meta, open(os.path.join(a.out, 'graph-db.json'), 'w'), indent=1)
    art = np.nonzero(r['artifact'])[0]
    write_review(os.path.join(a.out, 'review-artifacts'), [dict(
        index=int(i), lat=float(run.lat[i]), lon=float(run.lon[i]), h=float(run.h[i]), prom=float(run.prom[i]),
        region=['lidar', 'gap', 'model'][run.region[i]], nhp_m=round(float(r['nhp_m'][i]), 1),
        ratio=round(float(r['nhp_m'][i] / run.prom[i]), 3)) for i in art[np.argsort(-run.prom[art])]],
        'Suspected artifacts: NHP under 0.3 x prominence (written: reviewed, real points)',
        ['index', 'h', 'prom', 'region', 'nhp_m', 'ratio'])
    bd = np.nonzero(r['inbox'] & r['big'] & r['border'] & ~r['needle'])[0]
    json.dump([dict(index=int(i), lat=float(run.lat[i]), lon=float(run.lon[i]), h=float(run.h[i]),
                    prom=float(run.prom[i]), freemap=freemap(run.lat[i], run.lon[i])) for i in bd],
              open(os.path.join(a.out, 'review-border.json'), 'w'), indent=0)
    print(json.dumps(c, indent=1))
    print(f'-> {a.out}/graph-db.npz')


if __name__ == '__main__':
    main()
