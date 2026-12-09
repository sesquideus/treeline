"""
How sharp a run's tops are on the 1 m joint lidar (9 December), to tell ground from needles: for each top, the drop
to the highest ground on rings 5, 10, 25 and 50 m out (gN; at most 0 where higher ground lies there) and to the
ring's median (mN), and the ground within 2 m and 5 m of the top (a2, a5, m²).

A needle (a cable, a mast, a bird: no ground) is a2 <= 3 with g10 >= 20: a top of a few m² and the ground 20 m lower
10 m out every way. Higher ground within 50 m (some gN <= 0) is a slot top, a cliff edge cut off by a slot; else a
rocky top. The user (2026-12-09): "Needles out, slot tops and ordinary rocky tops in" (joint_changesets.py ADMIT).

    cd lidar && uv run --project .. --group lidar python sharpness.py IN.json OUT.json   # IN: [{top: [lat, lon], ...}]
"""
import json
import sys

import numpy as np
from pyproj import Transformer

import joint

R = 60
to = Transformer.from_crs('EPSG:4326', joint.CRS, always_xy=True)


def needle(s):
    return s['a2'] <= 3 and s['g10'] >= 20


def measure(x):
    la, lo = x['top']
    X, Y = to.transform(lo, la)
    z = joint.reader(round(X) - R, round(Y) + R, 1.0)(0, 2 * R + 1, 0, 2 * R + 1)
    z = (z[0] if isinstance(z, tuple) else z).astype(np.float64)
    z[z <= -999] = np.nan
    yy, xx = np.mgrid[-R:R + 1, -R:R + 1]
    c = np.where(np.hypot(yy, xx) <= 5, z, -np.inf)
    i = np.unravel_index(np.nanargmax(c), c.shape)
    z0 = z[i]
    d = np.hypot(yy + R - i[0], xx + R - i[1])
    out = dict(z0=float(z0))
    for r in (5, 10, 25, 50):
        ring = z[(d >= r - 0.5) & (d < r + 0.5)]
        ring = ring[np.isfinite(ring)]
        out[f'g{r}'] = float(z0 - ring.max())
        out[f'm{r}'] = float(z0 - np.median(ring))
    out['a2'] = int(np.nansum(z >= z0 - 2))
    out['a5'] = int(np.nansum(z >= z0 - 5))
    return {**x, 'sharp': out}


if __name__ == '__main__':
    rows = json.load(open(sys.argv[1]))
    json.dump([measure(x) for x in rows], open(sys.argv[2], 'w'), ensure_ascii=False)
