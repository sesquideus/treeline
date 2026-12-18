"""
The walk of a few summits in a `hetero.py` output: each top nearest a given point, its key col, and the
tops its walk to the parent passes, each with its region (lidar/model), settledness and proof.

    python3 lidar/hetero_chain.py OUT.json [NAME=LAT,LON ...]
"""
import json
import math
import sys

KNOWN = {'Dylewska Góra': (53.5505, 19.9399), 'Kamennik (Valdai)': (57.1500, 33.1167),
         'Dzyarzhynskaya': (53.8711, 27.1450), 'Wieżyca': (54.2236, 18.1233), 'Kamula': (54.1858, 21.965)}


def main():
    out = json.load(open(sys.argv[1]))
    pts = dict(KNOWN)
    for a in sys.argv[2:]:
        n, ll = a.split('=')
        pts[n] = tuple(float(v) for v in ll.split(','))
    S = out['summits']
    by = {tuple(s['top']): s for s in S}
    print(out['stats'])

    def dist(a, b):
        return math.hypot((a[0] - b[0]) * 111.2, (a[1] - b[1]) * 111.2 * math.cos(math.radians(a[0])))

    def show(s, lead):
        col = f"col {s['col']} {s['col_h']} m ({s['col_region']})" if 'col' in s else 'no col (island)'
        flags = ('border ' if s['border'] else 'settled ') + ('proven' if s['parent_proven'] else 'NOT proven')
        print(f"{lead}{s['top']} {s['h']} m, P {s['prom']} m ({s['region']}), {col}; {flags}")

    for name, p in pts.items():
        near = sorted(S, key=lambda s: dist(s['top'], p))[:1]
        if not near or dist(near[0]['top'], p) > 3:
            print(f'{name}: no top within 3 km')
            continue
        s = near[0]
        print(f"\n{name} ({dist(s['top'], p):.2f} km off):")
        show(s, '  ')
        seen = set()
        while 'parent' in s and tuple(s['parent']) not in seen:
            seen.add(tuple(s['parent']))
            s = by[tuple(s['parent'])]
            show(s, '  -> ')


if __name__ == '__main__':
    main()
