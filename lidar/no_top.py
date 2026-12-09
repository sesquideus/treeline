"""8 December: the database summits with no top in the P30 run (compare/compare.json 'no_top'), each read from the
joint lidar (joint.reader, the run's sources) in a window 2R wide, and sorted:
- minor: its point within TOP_R of a local top (the highest cell within TOP_R is not on that circle's rim): the top's
  own key col by a priority flood (highest cell first) until higher ground; prominence = top - col (under the run's
  threshold, or the run would list it); its parent: the first of the run's tops higher than it the flood reaches. The run is authoritative here (the user, on Krepiec).
- slope: the highest cell within TOP_R is on its rim: the point stands on a slope, not a top (misplaced).
- run_top_near: the run has a top within NEAR_TOP (its height changed past the matcher's tolerance).
- unresolved: the flood reached the window's edge or missing data first.
Read only. RUN_DIR holds the run (P30.json, compare/compare.json, the mask MASK) and gets no_top.json.

    cd lidar && RUN_DIR=... uv run --project .. --group lidar python no_top.py [JOBS]
"""
import heapq, json, math, multiprocessing, os, sys

import numpy as np

HERE = os.environ['RUN_DIR']
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import joint  # noqa: E402

R = 1500            # m: half the window
TOP_R = 30          # m
MAX_CELLS = 4_000_000
NEAR_TOP = 150      # m: a run top this close is the same top
RUN_TOPS = []       # the run's tops (main loads them before the workers fork)
RUN_SOURCES = 'SK,CZ,PLE,PL,AT,DE,IT-MASE05,CH,FR,IT-TN,NL,LU,SI,IT-FVG,IT-MASE,IT-VDA,IT-BZ,IT-LOM,FABDEM'


def one(row):
    from pyproj import Transformer
    s = row['summit']
    lat, lon = s['at']
    to = Transformer.from_crs('EPSG:4326', joint.CRS, always_xy=True)
    back = Transformer.from_crs(joint.CRS, 'EPSG:4326', always_xy=True)
    x, y = to.transform(lon, lat)
    x0, y0 = math.floor(x) - R, math.floor(y) + R
    out = dict(pk=s['pk'], name=s['name'], country=(s['countries'] or ['?'])[0], at=s['at'], db_h=row['alt'],
               db_prom=row['prom'])
    near = row.get('nearest')
    if near and near['m'] <= NEAR_TOP:
        # the run has this top, its height changed past the matcher's tolerance (Ostrog: the rocks rule, +11 m)
        return dict(out, kind='run_top_near', top=near['at'], top_h=near['h'], top_m=near['m'], prom=near['prom'])
    try:
        z = joint.reader(x0, y0, 1.0)(0, 2 * R, 0, 2 * R)
    except Exception as e:      # noqa: BLE001
        return dict(out, kind='error', err=repr(e))
    ll = lambda r, c: [round(v, 7) for v in back.transform(x0 + c + 0.5, y0 - r - 0.5)[::-1]]
    rr, cc = np.ogrid[-TOP_R:TOP_R + 1, -TOP_R:TOP_R + 1]
    disk = rr ** 2 + cc ** 2 <= TOP_R ** 2
    rim = disk & (rr ** 2 + cc ** 2 > (TOP_R - 1.5) ** 2)
    win = z[R - TOP_R:R + TOP_R + 1, R - TOP_R:R + TOP_R + 1]
    if (win[disk] <= joint.NO_DATA).all():
        return dict(out, kind='unresolved', why='no data at the point')
    w = np.where(disk, win, -np.inf)
    i, j = np.unravel_index(np.argmax(w), w.shape)
    h_top = float(w[i, j])
    out.update(top=ll(R - TOP_R + i, R - TOP_R + j), top_h=round(h_top, 2), top_m=round(math.hypot(i - TOP_R, j - TOP_R)),
               point_h=round(float(z[R, R]), 2))
    if rim[i, j]:
        return dict(out, kind='slope')
    # priority flood from the top: highest cell first, the lowest passed so far is the col when higher ground is met;
    # then on (the same flood, now over the col) to the first of the run's tops higher than it: its parent
    H, W = z.shape
    t = (R - TOP_R + i) * W + (R - TOP_R + j)
    flat = z.ravel()
    tops = {}
    for rt in RUN_TOPS:
        if abs(rt['top'][0] - lat) > 0.03 or abs(rt['top'][1] - lon) > 0.05 or rt['h'] <= h_top:
            continue
        tx, ty = to.transform(rt['top'][1], rt['top'][0])
        r0, c0 = int(y0 - ty), int(tx - x0)
        for dr in (-1, 0, 1):
            for dc in (-1, 0, 1):
                if 0 <= r0 + dr < H and 0 <= c0 + dc < W:
                    tops[(r0 + dr) * W + c0 + dc] = rt
    seen = np.zeros(H * W, bool)
    seen[t] = True
    heap = [(-h_top, t)]
    low, low_at, n, found = h_top, t, 0, None
    while heap:
        nh, k = heapq.heappop(heap)
        h = -nh
        if found is None:
            if h < low:
                low, low_at = h, k
            if h > h_top:
                found = dict(out, kind='minor', col_h=round(low, 2), col=ll(*divmod(low_at, W)),
                             prom=round(h_top - low, 2), higher=ll(*divmod(k, W)), higher_h=round(h, 2), parent=None)
        if found is not None and k in tops:
            rt = tops[k]
            return dict(found, parent=rt['top'], parent_h=rt['h'], parent_prom=rt['prom'])
        r, c = divmod(k, W)
        if r == 0 or c == 0 or r == H - 1 or c == W - 1:
            return found or dict(out, kind='unresolved', why='window edge', drop=round(h_top - low, 2))
        n += 1
        if n > MAX_CELLS:
            return found or dict(out, kind='unresolved', why='too many cells', drop=round(h_top - low, 2))
        for dr in (-1, 0, 1):
            for dc in (-1, 0, 1):
                q = k + dr * W + dc
                if not seen[q]:
                    seen[q] = True
                    v = flat[q]
                    if v <= joint.NO_DATA:
                        return found or dict(out, kind='unresolved', why='missing data', drop=round(h_top - low, 2))
                    heapq.heappush(heap, (-float(v), q))
    return found or dict(out, kind='unresolved', why='heap empty')


def main():
    joint.SOURCES.clear()
    joint.SOURCES.update(RUN_SOURCES.split(','))
    RUN_TOPS.extend(json.load(open(os.path.join(HERE, 'P30.json')))['summits'])
    rows = json.load(open(os.path.join(HERE, 'compare', 'compare.json')))['no_top']
    jobs = int(sys.argv[1]) if len(sys.argv) > 1 else 6
    res = []
    with multiprocessing.get_context('fork').Pool(jobs) as pool:
        for k, r in enumerate(pool.imap_unordered(one, rows)):
            res.append(r)
            if k % 25 == 0:
                print(k, len(rows), flush=True)
    # outside the run's area (mask-lidar20): the run says nothing there
    import shapely
    from shapely.geometry import Point, shape
    m = json.load(open(os.path.join(HERE, os.environ.get('MASK', 'mask-lidar20-full.geojson'))))
    area = shapely.union_all([shape(f['geometry']) for f in m['features']])
    for r in res:
        r['in'] = bool(area.contains(Point(r['at'][1], r['at'][0])))
    res.sort(key=lambda r: (r['kind'], r['country'], r['pk']))
    json.dump(res, open(os.path.join(HERE, 'no_top.json'), 'w'), ensure_ascii=False, indent=0)
    import collections
    print(collections.Counter(r['kind'] for r in res))


if __name__ == '__main__':
    main()
