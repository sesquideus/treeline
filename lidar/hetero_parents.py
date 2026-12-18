"""
Each top's parent from a `hetero.py` run, decided only where the data decides it: the walk (across the key col,
on across each lesser top's, to the first more prominent one) must be settled (`walk_settled`), and every step
it takes on a comparison of prominences that rests on model cells (the top, its col, or the other's, in the
model region) must clear the model's error (`hetero_errors.py`: the 95th percentile of |Δ prominence|, both
prominences' errors added). Otherwise the parent is undetermined: "border" (data beyond the edge may change
it) or "model" (within the model's error), with the tops the walk could have stopped at as candidates.

    python3 lidar/hetero_parents.py HETERO.npz ERRORS.json OUT.json
"""
import argparse
import json
import os
import sys

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from catchments import walk, walk_settled  # noqa: E402


def decide(top, col, hz, cz, far, border, weak, model, err):
    """
    (parent gid or -1, state, candidates) per top. `model`: per top, whether its prominence rests on model
    cells. `err`: one prominence's error (m). States: 'proven', 'border', 'model', 'none' (no col: an island).
    """
    n = len(top)
    prom = np.where(col >= 0, hz - cz, hz)
    par, _, _ = walk(top, col, hz, cz, far)
    proven = walk_settled(top, col, hz, cz, far, border, weak)
    idx = {int(g): i for i, g in enumerate(top)}
    state = np.empty(n, object)
    cands = [[] for _ in range(n)]
    for s in range(n):
        if col[s] < 0:
            state[s] = 'none'
            continue
        if not proven[s]:
            state[s] = 'border'
            continue
        # every top the walk meets: passed (less prominent) or the parent (more prominent); a close call
        # either way, with model cells in it, leaves the parent open
        e_s = err if model[s] else 0.0
        p = int(far[s])
        close = False
        for _ in range(n + 1):
            if p < 0 or p not in idx:
                break
            i = idx[p]
            margin = e_s + (err if model[i] else 0.0)
            if margin > 0 and abs(prom[i] - prom[s]) <= margin:
                close = True
                cands[s].append(int(top[i]))
            if prom[i] > prom[s] and not (margin > 0 and prom[i] - prom[s] <= margin):
                break
            p = int(far[i])
        state[s] = 'model' if close else 'proven'
        if not close:
            cands[s] = []
    return par, state, cands


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('npz')
    ap.add_argument('errors')
    ap.add_argument('out')
    a = ap.parse_args()
    d = np.load(a.npz)
    err = float(json.load(open(a.errors))['stats']['dprom']['abs95'])
    off, W, Wm = int(d['off']), int(d['W']), int(d['Wm'])
    top, col = d['top'], d['col']
    model = (top >= off) | (col >= off)
    if 'top_gap' in d:          # in the lidar frame but on the model's height (a gap in the lidar)
        model |= d['top_gap'] | d['col_gap']
    par, state, cands = decide(top, col, d['hz'], d['cz'], d['far'], d['border'], d['weak'], model, err)
    from pyproj import Transformer
    back = Transformer.from_crs('EPSG:3035', 'EPSG:4326', always_xy=True)
    north, west, x0, y0 = float(d['north']), float(d['west']), float(d['x0']), float(d['y0'])

    def ll(g):
        g = int(g)
        if g >= off:
            r, c = divmod(g - off, Wm)
            return [round(north - r / 3600, 7), round((west + c / 3600 + 180) % 360 - 180, 7)]
        r, c = divmod(g, W)
        lo, la = back.transform(x0 + c + 0.5, y0 - r - 0.5)
        return [round(la, 7), round(lo, 7)]

    rows = []
    for i in range(len(top)):
        x = dict(top=ll(top[i]), state=state[i], model=bool(model[i]))
        if state[i] == 'proven' and par[i] >= 0:
            x['parent'] = ll(par[i])
        if cands[i]:
            x['candidates'] = [ll(g) for g in cands[i]]
        rows.append(x)
    counts = {k: int(sum(1 for s in state if s == k)) for k in ('proven', 'border', 'model', 'none')}
    json.dump(dict(stats=dict(error=err, **counts), tops=rows), open(a.out, 'w'))
    print(dict(error=err, **counts))


if __name__ == '__main__':
    main()
