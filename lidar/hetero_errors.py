"""
How far the model is off: the model-only run's tops (`hetero.py --model-only`) inside the lidar against the
joined run's lidar tops (`hetero.py`), matched one to one by position. Per match the differences of the top's
height, its key col's height and its prominence (model − lidar); their spread, overall and by prominence, is the
error bar a decision made on model cells carries.

    python3 lidar/hetero_errors.py MODEL_ONLY.json HETERO.json OUT.json [--radius 250]
"""
import argparse
import json
import math

import numpy as np


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('model_only')
    ap.add_argument('hetero')
    ap.add_argument('out')
    ap.add_argument('--radius', type=float, default=250.0, help='metres a model top may lie from the lidar top')
    a = ap.parse_args()
    mo = json.load(open(a.model_only))['summits']
    he = [s for s in json.load(open(a.hetero))['summits'] if s['region'] == 'lidar' and s['prom'] >= 100]
    if not he:
        raise SystemExit('no lidar tops of P100')
    hll = np.array([s['top'] for s in he])
    cell = a.radius / 111200.0
    grid = {}
    for i, (la, lo) in enumerate(hll):
        grid.setdefault((int(la // cell), int(lo // cell)), []).append(i)
    used = set()
    pairs = []
    for m in sorted(mo, key=lambda s: -s['prom']):
        la, lo = m['top']
        best, bd = None, a.radius
        for dy in (-1, 0, 1):
            for dx in (-2, -1, 0, 1, 2):
                for i in grid.get((int(la // cell) + dy, int(lo // cell) + dx), ()):
                    if i in used:
                        continue
                    d = math.hypot((hll[i][0] - la) * 111200, (hll[i][1] - lo) * 111200 * math.cos(math.radians(la)))
                    if d < bd:
                        best, bd = i, d
        if best is not None:
            used.add(best)
            pairs.append((m, he[best], bd))
    rows = []
    for m, l, d in pairs:
        rows.append(dict(top=l['top'], lidar_h=l['h'], model_h=m['h'], lidar_prom=l['prom'], model_prom=m['prom'],
                         lidar_col_h=l.get('col_h'), model_col_h=m.get('col_h'), dist=round(d, 1),
                         same_col=bool(l.get('col') and m.get('col') and
                                       math.hypot((l['col'][0] - m['col'][0]) * 111.2,
                                                  (l['col'][1] - m['col'][1]) * 111.2) < 1.0)))

    def stats(vals):
        v = np.array([x for x in vals if x is not None and np.isfinite(x)])
        if not len(v):
            return None
        q = np.percentile(v, [5, 50, 95])
        return dict(n=int(len(v)), mean=round(float(v.mean()), 2), p05=round(float(q[0]), 2),
                    median=round(float(q[1]), 2), p95=round(float(q[2]), 2),
                    abs95=round(float(np.percentile(np.abs(v), 95)), 2))

    out = dict(lidar_p100=len(he), model_tops=len(mo), matched=len(rows),
               dh=stats([r['model_h'] - r['lidar_h'] for r in rows]),
               dcol=stats([r['model_col_h'] - r['lidar_col_h'] for r in rows
                           if r['model_col_h'] is not None and r['lidar_col_h'] is not None and r['same_col']]),
               dprom=stats([r['model_prom'] - r['lidar_prom'] for r in rows]),
               by_prom={})
    for lo_, hi_ in ((100, 200), (200, 500), (500, 1500), (1500, 1e9)):
        sub = [r for r in rows if lo_ <= r['lidar_prom'] < hi_]
        out['by_prom'][f'{lo_}-{int(hi_) if hi_ < 1e9 else "up"}'] = dict(
            dh=stats([r['model_h'] - r['lidar_h'] for r in sub]),
            dprom=stats([r['model_prom'] - r['lidar_prom'] for r in sub]))
    out['unmatched_lidar_p100'] = [he[i]['top'] for i in range(len(he)) if i not in used][:200]
    json.dump(dict(stats=out, pairs=rows), open(a.out, 'w'))
    print(json.dumps(out | {'unmatched_lidar_p100': len(he) - len(used)}, indent=1))


if __name__ == '__main__':
    main()
