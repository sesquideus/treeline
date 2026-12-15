"""
Prominence parents derived in the database itself, from line parents and the database's own prominences
(2026-12-15: Sněžka hung from Hoher Riffler, the 1" model's walk having passed over Parseierspitze, which the model
reads 85 m low and the lidar does not).

A summit's line parent is the first higher top its walk reaches from its key col (topology: which way the ground
rises). Its prominence parent is the first summit up the line-parent chain that is higher and more prominent, every
prominence compared as the database holds it (lidar where there is lidar). Measured, not applied:

    RUNS=lidar.json,model.json,... OUT=DIR uv run python manage.py shell < lidar/line_parents.py

RUNS: run outputs (`summits` with `top`, `h`, `line`), the most precise first; a summit takes its line parent from the
first run with a top where it stands (30 m), its line resolved to a database summit up the run's own line chain. Where
no run has it, the database's line parent stands. Writes DIR/line-parents.json (summit -> line parent, from the runs),
DIR/parents-derived.json (every summit whose derived parent differs from its parent, classed) and
DIR/changeset-parents.json: the relinks for the two safe classes (a qualifying summit passed over on the way up, or no
parent at all), to apply with `apply_lidar_changeset --batch` after every build. The third class (the parent is not up
the line chain: stale line parents, duplicate summits) is for review, never applied.
"""
import collections
import json
import math
import os

from mountains.models import Summit

RUNS = [r for r in os.environ['RUNS'].split(',') if r]
# PAIRS: the compare's pairing for each run (joint_db.py's compare/pairs.json: summit pk -> top), '' where there is none;
# a summit off its top (an OSM position kept) is found by it, not by distance
PAIRS = os.environ.get('PAIRS', '').split(',')
# CUTOFFS: each run's line cutoff (its line parents skip tops less prominent): a chain step of cutoff c decides only
# for a summit of at least c prominence (a parent more prominent than it is at least c, so never skipped)
CUTOFFS = [float(c) for c in os.environ.get('CUTOFFS', '').split(',') if c]
# FALLBACK: from this run on (0-based), a run gives a line parent only to a summit with none in the database (a wide
# model run beside the runs its summits came from: its tops are not theirs, and its chains jump)
FALLBACK = int(os.environ.get('FALLBACK', len(RUNS)))
OUT = os.environ['OUT']
os.makedirs(OUT, exist_ok=True)
SAME = 30          # m: a database summit stands on a run's top


def metres(a, b):
    k = math.cos(math.radians((a[0] + b[0]) / 2))
    return math.hypot((a[0] - b[0]) * 111200, (a[1] - b[1]) * 111200 * k)


class Grid:
    def __init__(self, items, pos, cell=0.01):
        self.cell, self.pos, self.g = cell, pos, collections.defaultdict(list)
        for x in items:
            p = pos(x)
            self.g[(math.floor(p[0] / cell), math.floor(p[1] / cell))].append(x)

    def nearest(self, at, r):
        gy, gx = math.floor(at[0] / self.cell), math.floor(at[1] / self.cell)
        best = None
        for dy in (-1, 0, 1):
            for dx in (-1, 0, 1):
                for x in self.g.get((gy + dy, gx + dx), ()):
                    d = metres(at, self.pos(x))
                    if d <= r and (best is None or d < best[0]):
                        best = (d, x)
        return best[1] if best else None


rows = list(Summit.objects.values_list('pk', 'point__location', 'point__height', 'key_col__point__height', 'island_high_point',
                                       'prominence_parent_id', 'line_parent_id', 'point__name', 'line_cutoff'))
S = {}
for pk, loc, h, ch, island, par, line, name, lc in rows:
    p = h if island else (h - ch if ch is not None else None)
    S[pk] = dict(pk=pk, at=(loc.y, loc.x), h=h, p=p, parent=par, line_db=line, name=name, line=None, via=None,
                 cut_db=lc or 0, cut=0)
print(f'{len(S)} summits; {sum(1 for s in S.values() if s["line_db"])} with a line parent in the database')
sg = Grid(S.values(), lambda s: s['at'])

for i, path in enumerate(RUNS):
    tops = json.load(open(path))['summits']
    by = {tuple(t['top']): t for t in tops}
    tg = Grid(tops, lambda t: t['top'])
    pairs = json.load(open(PAIRS[i])) if i < len(PAIRS) and PAIRS[i] else {}
    pk_top = {int(k): tuple(v) for k, v in pairs.items() if int(k) in S}
    top_pk = {v: k for k, v in pk_top.items()}

    def summit_at(q):
        k = top_pk.get(tuple(q))
        return S[k] if k is not None else sg.nearest(tuple(q), SAME)

    name = os.path.basename(os.path.dirname(path)) + '/' + os.path.basename(path)
    got = unresolved = 0
    for s in S.values():
        if s['via'] is not None or (i >= FALLBACK and s['line_db']):
            continue
        t = by.get(pk_top[s['pk']]) if s['pk'] in pk_top else tg.nearest(s['at'], SAME)
        if t is None or (s['pk'] not in pk_top and abs(t['h'] - s['h']) > 30):
            continue
        # up the run's own line chain to the first top that is a database summit (and is not this one)
        q, seen, hit = t.get('line'), 0, None
        while q and seen < 500:
            seen += 1
            d = summit_at(q)
            if d is not None and d['pk'] != s['pk'] and d['h'] > s['h'] - 1:
                hit = d
                break
            nq = by.get(tuple(q))
            q = nq.get('line') if nq else None
        s['via'] = name
        s['cut'] = CUTOFFS[i] if i < len(CUTOFFS) else 0
        if hit is not None:
            s['line'] = hit['pk']
            got += 1
        else:
            unresolved += 1
    print(f'{name}: {got} line parents, {unresolved} with a top but no line parent in the database')

line = {pk: (s['line'] if s['via'] else s['line_db']) for pk, s in S.items()}
cut = {pk: (s['cut'] if s['via'] else s['cut_db']) for pk, s in S.items()}
json.dump({str(k): v for k, v in line.items() if v}, open(os.path.join(OUT, 'line-parents.json'), 'w'))
print(f'{sum(1 for v in line.values() if v)} summits with a line parent (runs + database)')


def derived(pk):
    s = S[pk]
    if s['p'] is None:
        return None, 'no prominence'
    q, seen, at = line.get(pk), set(), pk
    while q is not None and q not in seen:
        if cut.get(at, 0) > s['p']:
            return None, 'a line step skips tops as prominent as it (line cutoff)'
        seen.add(q)
        at = q
        a = S.get(q)
        if a is None:
            return None, 'chain leaves the database'
        if a['h'] > s['h'] and a['p'] is not None and a['p'] > s['p']:
            return q, None
        q = line.get(q)
    return None, 'cycle' if q is not None else 'chain ends'


def chain(pk):
    out, q, seen = [], line.get(pk), set()
    while q is not None and q not in seen and len(out) < 1000:
        seen.add(q)
        out.append(q)
        q = line.get(q)
    return out


stats, diffs = collections.Counter(), []
for pk, s in S.items():
    if s['p'] is None or s['parent'] is None and s['p'] == s['h']:
        stats['island or no prominence'] += 1
        continue
    d, why = derived(pk)
    if d is None:
        stats[f'not derived: {why}'] += 1
        continue
    if d == s['parent']:
        stats['same'] += 1
        continue
    c = chain(pk)
    cls = ('passed over: the derived one comes first up the chain' if s['parent'] in c else
           'no parent now' if s['parent'] is None else 'the parent is not up the line chain')
    stats[cls] += 1
    par = S.get(s['parent'])
    diffs.append(dict(summit=pk, name=s['name'], h=round(s['h'], 1), p=round(s['p'], 1), at=s['at'], via=s['via'],
                      parent=s['parent'], parent_name=par and par['name'], parent_p=par and par['p'] and round(par['p'], 1),
                      derived=d, derived_name=S[d]['name'], derived_h=round(S[d]['h'], 1), derived_p=round(S[d]['p'], 1),
                      kind=cls))
json.dump(diffs, open(os.path.join(OUT, 'parents-derived.json'), 'w'), ensure_ascii=False, indent=0)
for k, v in stats.most_common():
    print(f'  {k}: {v}')


# the changeset: the passed-over and the parentless, each keeping its key col
safe = [d for d in diffs if d['kind'].startswith(('passed over', 'no parent now'))]
objs = {o.pk: o for o in Summit.objects.filter(pk__in=[d['summit'] for d in safe] + [d['derived'] for d in safe])
        .select_related('point', 'key_col__point')}
rel = []
for d in safe:
    o, par = objs[d['summit']], objs[d['derived']]
    if o.key_col is None:
        continue
    kc = o.key_col.point
    rel.append(dict(summit=o.pk, summit_name=o.point.name, summit_was=[o.point.location.y, o.point.location.x],
                    key_col=dict(point=kc.pk, name=kc.name, was=[kc.location.y, kc.location.x]),
                    parent=dict(pk=par.pk, name=par.point.name, was=[par.point.location.y, par.point.location.x])))
rel.sort(key=lambda r: -objs[r['summit']].point.height)
json.dump(dict(sources=dict(lidar='GEDTM30 v1.2 (OpenGeoHub, CC BY 4.0)', names='OpenStreetMap'), relinks=rel),
          open(os.path.join(OUT, 'changeset-parents.json'), 'w'), ensure_ascii=False, indent=1)
print(f'{len(rel)} relinks -> {os.path.join(OUT, "changeset-parents.json")}')
