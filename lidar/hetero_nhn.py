"""
The nearest higher neighbour (NHN, the isolation parent) of every top of a `hetero.py` run: from its nearest
higher point (`hetero_nhp.py`) uphill to the first top of the run that a climb reaches by TreeLine's definition
(`nhn.Climb`): steepest ascent to a top, and on across every top whose own key col dips less than the cutoff
below it (P10 in the lidar, P100 in the model, the run's thresholds), never across a valley to a top merely near.

    cd lidar && uv run --project .. --group lidar python hetero_nhn.py RUN.json NHP_DIR OUT_DIR --jobs 12

The climb walks the graph's own surface: in the lidar the run's reader (`hetero.lidar_reader`: the 1 m frame,
the lidar's holes filled as the flood had them), in the model GEDTM30's 1″ grid without the cells the lidar
covers. A top it ends on is the run's top on that cell (or within a cell or two in the lidar, where a window
reads its edge a little differently from the flood's tiles); a top it crosses that is not one of the run's is
climbed past. Ground of the other region, or unknown, stops a climb: its NHN cannot be told here.

OUT_DIR/nhn.npz, in the run's order: nhn (index of the top, -1 none), status (0 ok, 1 no NHP, 2 no data,
3 window, 4 too big, 5 steps), frame (0 lidar, 1 model), crossed (tops of the cutoff climbed past).
"""
import argparse
import json
import math
import os
import sys
import time

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import catchments  # noqa: E402
import hetero  # noqa: E402
import hetero_nhp  # noqa: E402
import joint  # noqa: E402
import nhn  # noqa: E402

OK, NO_NHP, NO_DATA, WINDOW, TOO_BIG, STEPS = range(6)
STATUS = {'ok': OK, 'no data': NO_DATA, 'window': WINDOW, 'too big': TOO_BIG, 'steps': STEPS}
CUTOFF_LIDAR, CUTOFF_MODEL = 10.0, 100.0


class LidarFrame:
    """ The run's 1 m frame (EPSG:3035) as the flood read it: unknown and the other region's cells NaN, the sea
    lowest of all. """

    def __init__(self, read, x0, y0):
        from pyproj import Transformer
        self.read, self.x0, self.y0 = read, x0, y0
        self.fwd = Transformer.from_crs('EPSG:4326', joint.CRS, always_xy=True)
        self.back = Transformer.from_crs(joint.CRS, 'EPSG:4326', always_xy=True)

    def cell_of(self, lon, lat):
        x, y = self.fwd.transform(lon, lat)
        return int(math.floor(self.y0 - y)), int(math.floor(x - self.x0))

    def lonlat(self, gy, gx):
        return self.back.transform(self.x0 + np.asarray(gx, np.float64) + 0.5, self.y0 - np.asarray(gy, np.float64) - 0.5)

    def window(self, gy0, gx0, h, w):
        z = np.asarray(self.read(gy0, gy0 + h, gx0, gx0 + w), np.float32).copy()
        sea = z == catchments.SEA
        z[(z <= catchments.NO_DATA) & ~sea] = np.nan
        z[sea] = -10000.0
        return z

    def burned(self, gy, gx):
        return None


G = {}


def job(args):
    name, idx = args
    lid, mod = G['lidar'], G['model']
    nhp, by_gid, W, off, mr0, mc0, Wm = G['nhp'], G['by_gid'], G['W'], G['off'], G['mr0'], G['mc0'], G['Wm']
    n = len(idx)
    out = dict(idx=idx, nhn=np.full(n, -1, np.int64), status=np.full(n, NO_NHP, np.int8),
               frame=np.zeros(n, np.int8), crossed=np.zeros(n, np.int16))
    for k, i in enumerate(idx):
        if nhp['status'][i] != hetero_nhp.OK or not np.isfinite(nhp['metres'][i]):
            continue
        model = nhp['source'][i] == 'model' and not G.get('lidar_only') and i not in G['lidar_set']
        climb = mod if model else lid
        out['frame'][k] = int(model)

        def match(lon, lat, cells, c, i=i, model=model):
            # the run's top on these cells (in the lidar, or a cell or two off)
            if model:
                for gy, gx in cells:
                    j = by_gid.get(off + (gy - mr0) * Wm + ((gx - mc0) % (360 * hetero.ARC)))
                    if j is not None and j != i:
                        return j
                return None
            for gy, gx in cells:
                for dy in (0, -1, 1, -2, 2):
                    for dx in (0, -1, 1, -2, 2):
                        j = by_gid.get((gy + dy) * W + gx + dx)
                        if j is not None and j != i:
                            return j
            return None

        hit, info = climb.run(float(nhp['nhp_lon'][i]), float(nhp['nhp_lat'][i]), match)
        out['crossed'][k] = min(len(info['tops']), 32767)
        if hit is not None:
            out['nhn'][k], out['status'][k] = hit, OK
        else:
            out['status'][k] = STATUS.get(info['status'], STEPS)
    tmp = name + f'.{os.getpid()}.tmp.npz'
    np.savez(tmp, **out)
    os.replace(tmp, name)
    return n


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('run', help='hetero.py output (RUN.json, RUN.npz beside it)')
    ap.add_argument('nhp', help='hetero_nhp.py output folder (nhp.npz, or its chunks while it runs)')
    ap.add_argument('out')
    ap.add_argument('--jobs', type=int, default=12)
    ap.add_argument('--lidar-frame', action='store_true', help='climb every top in the lidar frame (gap tops: model heights inside the lidar region)')
    ap.add_argument('--tasks', type=int, default=20, help='chunks per worker before it is replaced (its caches grow)')
    ap.add_argument('--chunk', type=int, default=1000)
    ap.add_argument('--store', default='/mnt/data/treeline/store/hetero-2026-12-16')
    ap.add_argument('--tile', type=int, default=5000)
    ap.add_argument('--only', help='.npy of top indices: only these (a redo into a fresh folder)')
    ap.add_argument('--lidar-frame-for', help='.npy of top indices climbed in the lidar frame whatever their NHP source')
    ap.add_argument('--written', help="graph_db.py's graph-db.npz: a climb ends only on a top it wrote and climbs past the "
                                      'rest (needles, border tops), as it does past tops under the cutoff')
    ap.add_argument('--limit', type=int, help='only this many tops with an NHP (a trial)')
    a = ap.parse_args()
    log = lambda m: print(f'{time.strftime("%H:%M:%S", time.gmtime())} {m}', flush=True)
    os.makedirs(os.path.join(a.out, 'chunks'), exist_ok=True)

    rn = np.load(os.path.splitext(a.run)[0] + '.npz')
    gid = rn['top']
    N = len(gid)
    W, Wm, off, north, west = int(rn['W']), int(rn['Wm']), int(rn['off']), int(rn['north']), int(rn['west'])
    by_gid = dict(zip(gid.tolist(), range(N)))
    if a.written:
        keep = np.load(a.written, allow_pickle=True)['run']
        by_gid = {int(gid[i]): int(i) for i in keep}
        log(f'{len(by_gid)} written tops to end on')
    mr0, mc0 = (90 - north) * hetero.ARC, (west + 180) * hetero.ARC     # the model frame's first global row, column
    run = json.load(open(a.run))['summits']
    lat = np.array([s['top'][0] for s in run])
    lon = np.array([s['top'][1] for s in run])
    del run

    # the NHPs: the finished file, or the chunks so far
    f = os.path.join(a.nhp, 'nhp.npz')
    keys = ('nhp_lat', 'nhp_lon', 'metres', 'source', 'status')
    if os.path.exists(f):
        d = np.load(f)
        nhp = {k: d[k] for k in keys}
    else:
        nhp = dict(nhp_lat=np.full(N, np.nan), nhp_lon=np.full(N, np.nan), metres=np.full(N, np.nan),
                   source=np.zeros(N, 'U12'), status=np.full(N, -1, np.int8))
        cd = os.path.join(a.nhp, 'chunks')
        for fn in sorted(os.listdir(cd)):
            if fn.endswith('.npz') and '.tmp' not in fn:
                d = np.load(os.path.join(cd, fn))
                for k in keys:
                    nhp[k][d['idx']] = d[k]
    have = np.nonzero((nhp['status'] == hetero_nhp.OK) & np.isfinite(nhp['metres']))[0]
    log(f'{N} tops, {len(have)} with an NHP')

    # the run's lidar reader: coverage and region as the run had them
    joint.SOURCES.clear()
    joint.SOURCES.update(s for s in joint.ALL_SOURCES if s != 'FABDEM')
    joint.SEA_AS_SEA = True
    s_, n_, w_, e_ = hetero_nhp.LIDAR_BOX[1], hetero_nhp.LIDAR_BOX[3], hetero_nhp.LIDAR_BOX[0], hetero_nhp.LIDAR_BOX[2]
    bx0, by0, bH, bW = joint.grid(s_, n_, w_, e_, 1.0)
    x0, y0 = joint.FRAME_X0, joint.FRAME_Y0
    H = joint.frame(1.0, a.tile)
    assert H == W, (H, W)
    r0, c0 = round(y0 - by0), round(bx0 - x0)
    sel = {(i, j) for i in range(r0 // a.tile, (r0 + bH - 1) // a.tile + 1)
           for j in range(c0 // a.tile, (c0 + bW - 1) // a.tile + 1)}
    names = hetero.covered_tiles(joint.reader(x0, y0, float(hetero.SAMPLE)), hetero.ModelCells(x0, y0, float(hetero.SAMPLE)),
                                 sel, a.tile, H, W, os.path.join(a.store, 'coverage'), joint.fingerprinter(x0, y0, 1.0),
                                 a.jobs, log)
    covered = hetero.load_covered(names)
    ins = hetero.inside_cells(hetero.ModelCells(x0, y0, float(hetero.SAMPLE)), set(names), a.tile, H, W, a.jobs, log)
    log(f'{len(covered)} model cells covered, {len(ins)} in the lidar region')
    read = hetero.lidar_reader(joint.reader(x0, y0, 1.0), hetero.ModelCells(x0, y0, 1.0), covered, ins,
                               catchments.world_reader(90, -180))
    M = hetero_nhp.MaskedModel(hetero_nhp.MODEL_BOX, covered, tiles=12)
    G.update(lidar=nhn.Climb(LidarFrame(read, x0, y0), cutoff=CUTOFF_LIDAR, size=256, max_size=4096),
             model=nhn.Climb(M.frame(), cutoff=CUTOFF_MODEL, size=256, max_size=4096),
             lidar_only=a.lidar_frame, lidar_set=set(np.load(a.lidar_frame_for).tolist()) if a.lidar_frame_for else set(), nhp=nhp, by_gid=by_gid, W=W, off=off, mr0=mr0, mc0=mc0, Wm=Wm)

    order = have[np.lexsort((lon[have], np.floor(lon[have] * 4), np.floor(lat[have] * 4)))]
    if a.limit:
        order = order[np.linspace(0, len(order) - 1, a.limit).astype(int)]
    if a.only:
        keep = set(np.load(a.only).tolist())
        order = np.array([i for i in order if i in keep], dtype=order.dtype)
    chunks = [(os.path.join(a.out, 'chunks', f'{k:05d}.npz'), order[s:s + a.chunk])
              for k, s in enumerate(range(0, len(order), a.chunk))]
    todo = [c for c in chunks if not os.path.exists(c[0])]
    log(f'{len(chunks)} chunks, {len(todo)} to do')
    from tqdm import tqdm
    import multiprocessing
    t0 = time.time()
    with multiprocessing.get_context('fork').Pool(a.jobs, maxtasksperchild=a.tasks) as pool, \
            tqdm(total=sum(len(c[1]) for c in todo), unit='top', file=sys.stdout, mininterval=10) as bar:
        for m in pool.imap_unordered(job, todo, chunksize=1):
            bar.update(m)
    log(f'climbed in {time.time() - t0:.0f} s')

    res = dict(nhn=np.full(N, -1, np.int64), status=np.full(N, NO_NHP, np.int8), frame=np.zeros(N, np.int8),
               crossed=np.zeros(N, np.int16))
    for name, _ in chunks:
        d = np.load(name)
        for k in res:
            res[k][d['idx']] = d[k]
    np.savez_compressed(os.path.join(a.out, 'nhn.npz'), **res)
    inv = {v: k for k, v in STATUS.items()}
    inv[NO_NHP] = 'no NHP'
    summary = {inv[v]: int((res['status'][have] == v).sum()) for v in sorted(inv)}
    summary.update(tops=N, with_nhp=int(len(have)), via_model=int(res['frame'][have].sum()))
    json.dump(summary, open(os.path.join(a.out, 'summary.json'), 'w'), indent=1)
    log(json.dumps(summary))


if __name__ == '__main__':
    main()
