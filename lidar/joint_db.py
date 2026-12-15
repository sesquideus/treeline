"""
A `joint.py` run against the database, read only: where the two disagree, for a person to look at.

    RUN=RUN.json OUT=DIR [COUNTRIES=sk,cz,at] [P_NEW=30] uv run python manage.py shell < lidar/joint_db.py

Every database summit in COUNTRIES (and within the run's data) is matched to the run's top it stands for, one top to one
summit, the best pairs first (`candidates`): by distance, height (EGM2008) and prominence together, each as far as the
point's source can be off. A list's coordinates can be hundreds of metres off, and the nearest top then a bump beside the
summit or the lower of twin tops; a model's summit is a few cells off and cut down, and the bump at its height is the
wrong top. A summit below the run's threshold (a P10 summit in a P30 run) is matched only to a top on its own cell, and counted
as `below_threshold` without one: it is neither missing nor a duplicate. Then, for each pair:
- height: the database's altitude in EGM2008 against the lidar's top (a summit with no EGM2008
  altitude is compared as stored, and says so);
- prominence and key col: only where the run settles the top (its ground stays inside the data);
- parent: only where the run proves it (`parent_proven`: no data beyond can change it).
And the other way: settled tops of P >= P_NEW with no database summit within 300 m; where a database summit within
1.5 km carries a like prominence (within a factor of 2) while standing on a lesser top, the top is listed as
`borrowed` with that summit instead (the summit is in the database, under a neighbour's name and position), and the
summit's entries in the other lists say `borrowed`.

Writes DIR/compare.json: `stats`, and one list per kind of difference, the largest first.
"""
import collections
import json
import math
import os
import statistics

from mountains.models import Summit

RUN = os.environ['RUN']
D = os.environ['OUT']
os.makedirs(D, exist_ok=True)
COUNTRIES = os.environ.get('COUNTRIES', 'sk,cz,at').split(',')
P_NEW = float(os.environ.get('P_NEW', 30))
SAME, FAR, SAME_H = 30, 600, 3
# m a model's summit may stand above the run's top: 15 for a bare-earth model against lidar; a surface model's
# (Copernicus GLO-30) stands on the forest canopy, tens of metres above a bare-earth run (GEDTM30): 45 there
MODEL_BELOW = float(os.environ.get('MODEL_BELOW', 15))
COUNTRY_OF = {'DMR 5.0 (SK)': 'sk', 'DMR 5G (CZ)': 'cz', 'ALS-DGM (AT)': 'at', 'NMT EVRF2007 (PL)': 'pl',
              'NMT KRON86 (PL)': 'pl', 'FABDEM': 'fabdem', 'GEDTM30': 'fabdem'}   # 'fabdem': the 1″ model


def dist(a, b):
    k = math.cos(math.radians((a[0] + b[0]) / 2))
    return math.hypot((a[1] - b[1]) * 111320 * k, (a[0] - b[0]) * 110574)


class Near:
    """Points on a 0.01° grid, for the nearest within a limit (at most about 700 m)."""

    def __init__(self, items, key):
        self.key, self.grid = key, collections.defaultdict(list)
        for x in items:
            at = key(x)
            self.grid[(round(at[0], 2), round(at[1], 2))].append(x)

    def all(self, at, limit):
        c = [x for dy in (-0.01, 0, 0.01) for dx in (-0.01, 0, 0.01)
             for x in self.grid.get((round(at[0] + dy, 2), round(at[1] + dx, 2)), [])]
        return sorted((x for x in c if dist(at, self.key(x)) <= limit), key=lambda x: dist(at, self.key(x)))

    def __call__(self, at, limit):
        c = self.all(at, limit)
        return c[0] if c else None


run = json.load(open(RUN))
tops = run['summits']
THRESHOLD = min(t['prom'] for t in tops)        # the run's threshold, as its smallest top shows it
for t in tops:
    t['country'] = COUNTRY_OF.get(t['source'], t['source'])
top_near = Near(tops, lambda t: tuple(t['top']))
by_pos = {tuple(t['top']): t for t in tops}

summits = list(Summit.objects.filter(point__countries__code__in=COUNTRIES).distinct().with_prominence()
               .select_related('point__source', 'key_col__point', 'prominence_parent__point')
               .prefetch_related('point__countries'))
# BOX=S,N,W,E: only the summits inside it (French Guiana's are 'fr', and so are France's)
BOX = [float(v) for v in os.environ['BOX'].split(',')] if os.environ.get('BOX') else None
if BOX:
    summits = [s for s in summits if BOX[0] <= s.point.location.y <= BOX[1] and BOX[2] <= s.point.location.x <= BOX[3]]
everyone = list(Summit.objects.select_related('point'))
pos = lambda s: (s.point.location.y, s.point.location.x)
db_near = Near(everyone, pos)


def label(s):
    return dict(pk=s.pk, name=s.point.name, at=[round(v, 6) for v in pos(s)],
                countries=sorted(c.code for c in s.point.countries.all()) if hasattr(s, '_prefetched_objects_cache') else None)


def egm(p):
    return (p.altitude_egm2008, True) if p.altitude_egm2008 is not None else (p.altitude, False)


out = collections.defaultdict(list)
claimed = {}
pairs = []
stats = collections.Counter()
from scipy.spatial import cKDTree  # noqa: E402

xy = lambda at: (at[1] * 111320 * math.cos(math.radians(at[0])), at[0] * 110574)
top_tree = cKDTree([xy(t['top']) for t in tops])
is_model = lambda t: t['source'] in ('GEDTM30', 'FABDEM')


def like(a, b):
    """How far apart two prominences are, as a factor (0: the same; ln 2 ≈ 0.69: twice)."""
    return abs(math.log((a + 20) / (b + 20)))


MODEL_SRC = ('GEDTM30', 'Copernicus', 'FABDEM')
LIDAR_SRC = ('ALS-DGM', 'DMR ', 'DGM1', 'NMT ', 'swissALTI3D', 'LiDAR', 'DTM', 'AHN', 'LSS DMR1')


def kind_of(s):
    """Where a database point came from: a model (a 30 m cell, its summit cut down), a lidar, or a list."""
    n = s.point.source.name if s.point.source_id else ''
    return 'model' if n.startswith(MODEL_SRC) else 'lidar' if n.startswith(LIDAR_SRC) else 'list'


def candidates(s):
    """
    The run's tops this database summit may stand for, each with a cost (lower is better):
    - from the lidar: within 30 m, or within 600 m at its height (3 m);
    - from a model: within 1 km, at most 15 m lower than the model and at most 150 m higher (the model cuts
      sharp summits down and misplaces them by a few cells; the bump beside a top that has the model's height is
      the wrong one; MODEL_BELOW sets the 15), best the highest at a like prominence;
    - from a list: within 30 m, within 600 m at its height (3 m; 30 m where the run is on the model), or, at P >= 100
      and a like prominence (within a factor of 2), within 600 m whatever its height or within 1.5 km (2.5 km on the
      model) at its height (a list's point on the lower of twin tops).
    """
    at, (h, _), p, k = pos(s), egm(s.point), s.prominence, kind_of(s)
    out = []
    low = p is not None and p < THRESHOLD       # below the run's threshold it has no top of its own: only its cell
    for i in top_tree.query_ball_point(xy(at), SAME if low else 2500):
        t = tops[i]
        d, dh = dist(at, t['top']), t['h'] - h
        lp = like(t['prom'], p) / math.log(2) if p is not None else 0
        if k == 'lidar':
            if d <= SAME or abs(dh) <= SAME_H and d <= FAR:
                out.append((d / FAR + abs(dh) / SAME_H + lp, i))
        elif k == 'model':
            if d <= 1000 and -MODEL_BELOW <= dh <= 150:
                out.append((d / FAR + lp + max(0, -dh) / 5 + max(0, dh) / 150, i))
        else:
            tol = 30 if is_model(t) else SAME_H
            twin = p is not None and p >= 100 and lp <= 1 and (d <= FAR or abs(dh) <= tol and d <= (2500 if is_model(t) else 1500))
            if d <= SAME or abs(dh) <= tol and d <= FAR or twin:
                out.append((d / FAR + min(abs(dh) / tol, 3) + lp, i))
    return out


# one top to one summit, the best pairs first: a summit whose top went to a better pair takes its next best
cand = {s.pk: candidates(s) for s in summits}
order = sorted((c, s.pk, i) for s in summits for c, i in cand[s.pk])
taken, best_of, second = {}, {}, {}
for c, pk, i in order:
    if pk in best_of:
        continue
    if i in taken:
        second.setdefault(pk, i)          # its best top went to another summit: a duplicate, if nothing else is left
        continue
    taken[i], best_of[pk] = pk, i
by_pk = {s.pk: s for s in summits}
dupes = collections.defaultdict(list)
for pk, i in second.items():
    if pk not in best_of:
        dupes[i].append(by_pk[pk])


def match(s):
    return tops[best_of[s.pk]] if s.pk in best_of else None


for s in summits:
    t = match(s)
    how = 'at' if t is not None and dist(pos(s), t['top']) <= SAME else 'moved'
    if t is None and s.prominence is not None and s.prominence < THRESHOLD:
        stats['below_threshold'] += 1       # the run lists no top under its threshold (a P10 summit in a P30 run)
        continue
    if t is None and s.pk in second:
        stats['duplicate'] += 1             # listed under two_summits_one_top
        continue
    if t is None:
        near = top_near(pos(s), 150)
        h, ok = egm(s.point)
        if not any(top_near.grid.get((round(pos(s)[0] + dy, 2), round(pos(s)[1] + dx, 2)))
                   for dy in (-0.02, -0.01, 0, 0.01, 0.02) for dx in (-0.02, -0.01, 0, 0.01, 0.02)):
            stats['outside_the_data'] += 1         # no top of the run within about 1.5 km
            continue
        # a point far off its mountain: the most prominent top within 2.5 km at its height, for a person to confirm
        far = [tops[i] for i in top_tree.query_ball_point(xy(pos(s)), 2500)
               if abs(tops[i]['h'] - h) <= (30 if is_model(tops[i]) else SAME_H)]
        far = max(far, key=lambda t: t['prom'], default=None)
        out['no_top'].append(dict(summit=label(s), alt=h, egm2008=ok, prom=s.prominence, nearest=None if near is None else dict(
            at=near['top'], m=round(dist(pos(s), near['top'])), h=near['h'], prom=near['prom'], border=near['border']),
            at_its_height=None if far is None else dict(at=far['top'], m=round(dist(pos(s), far['top'])), h=far['h'],
                                                        prom=far['prom'], source=far['source'])))
        continue
    claimed.setdefault(tuple(t['top']), []).append(s)
    pairs.append((s, t, how))

dh_all = []
for s, t, how in pairs:
    d = dist(pos(s), t['top'])
    h, ok = egm(s.point)
    dh = round(t['h'] - h, 2)
    dh_all.append(dh)
    stats['matched'] += 1
    stats['settled'] += not t['border']
    stats['parent_proven'] += t['parent_proven']
    base = dict(summit=label(s), lidar=dict(at=t['top'], h=t['h'], prom=t['prom'], border=t['border'],
                                             source=t['source']), m=round(d, 1))
    if how == 'moved':
        out['off_its_top'].append(dict(base, alt=h))
    if abs(dh) > 1:
        out['height'].append(dict(base, alt=h, egm2008=ok, dh=dh, source=s.point.source.name if s.point.source_id else None))
    if t['border']:
        if s.prominence is not None and s.prominence >= 100:
            out['unsettled_p100'].append(dict(base, prom=s.prominence))
        continue
    p = s.prominence
    if p is not None and abs(t['prom'] - p) > 2:
        out['prominence'].append(dict(base, prom=round(p, 2), dp=round(t['prom'] - p, 2),
                                      prom_source=s.prominence_source.name if getattr(s, 'prominence_source_id', None) else None))
    if s.key_col and 'col' in t:
        cd = dist((s.key_col.point.location.y, s.key_col.point.location.x), t['col'])
        if cd > 50:
            out['key_col'].append(dict(base, col=dict(pk=s.key_col.pk, name=s.key_col.point.name,
                                                     at=[s.key_col.point.location.y, s.key_col.point.location.x],
                                                     alt=egm(s.key_col.point)[0]),
                                       lidar_col=dict(at=t['col'], h=t['col_h']), m_col=round(cd)))
    elif bool(s.key_col) != ('col' in t):
        out['key_col'].append(dict(base, col=None if not s.key_col else dict(pk=s.key_col.pk),
                                   lidar_col=t.get('col'), note='one has no key col (an island high point)'))
    if t['parent_proven']:
        want = None
        if 'parent' in t:                   # the database summit matched to that top, else one standing on it
            q = claimed.get(tuple(t['parent']), [None])[0] or db_near(tuple(t['parent']), SAME)
            want = q.pk if q else 'not in the database'
        have = s.prominence_parent_id
        if want != have and not (want is None and have is None):
            pt = by_pos.get(tuple(t['parent'])) if 'parent' in t else None
            out['parent'].append(dict(base, prom=s.prominence,
                                      parent=dict(pk=have, name=s.prominence_parent.point.name if have else None),
                                      lidar_parent_name=q.point.name if 'parent' in t and q else None,
                                      lidar_parent=None if pt is None else dict(
                                          at=pt['top'], h=pt['h'], prom=pt['prom'],
                                          db=None if want == 'not in the database' else want)))
# the same top claimed by two database summits: duplicates
for i, ss in dupes.items():
    claimed.setdefault(tuple(tops[i]['top']), []).extend(ss)
for k, ss in claimed.items():
    if len(ss) > 1:
        out['two_summits_one_top'].append(dict(top=list(k), h=by_pos[k]['h'], prom=by_pos[k]['prom'],
                                               summits=[label(s) for s in ss]))
# settled tops nobody in the database stands on
missing = collections.Counter()
paired_top = {s.pk: t for s, t, _ in pairs}
borrowed = set()
db_tree = cKDTree([xy(pos(x)) for x in summits])


def db_tree_near(at, r):
    return [summits[i] for i in db_tree.query_ball_point(xy(at), r)]


for t in tops:
    if t['border'] or t['prom'] < P_NEW or tuple(t['top']) in claimed:
        continue
    if db_near(tuple(t["top"]), 300):
        continue
    # its prominence carried by a database summit nearby that stands on a lesser top (the model's run attached a
    # mountain's prominence to the nearest named peak): the summit is in the database, under a neighbour's name
    carrier = min((x for x in db_tree_near(t['top'], 1500)
                   if x.prominence is not None and like(x.prominence, t['prom']) <= math.log(2)
                   and (x.pk not in paired_top or paired_top[x.pk]['prom'] < x.prominence / 2)),
                  key=lambda x: dist(pos(x), t['top']), default=None)
    if carrier is not None:
        own = paired_top.get(carrier.pk)
        borrowed.add(carrier.pk)
        if t['prom'] >= 100:
            out['borrowed'].append(dict(at=t['top'], h=t['h'], prom=t['prom'], source=t['source'], parent_proven=t['parent_proven'],
                                        summit=label(carrier), alt=egm(carrier.point)[0], db_prom=round(carrier.prominence, 2),
                                        m=round(dist(pos(carrier), t['top'])),
                                        own_top=None if own is None else dict(at=own['top'], h=own['h'], prom=own['prom'],
                                                                              m=round(dist(pos(carrier), own['top']), 1))))
        continue
    band = '1000+' if t['prom'] >= 1000 else '300+' if t['prom'] >= 300 else '100+' if t['prom'] >= 100 else f'{P_NEW:g}+'
    missing[(t['country'], band)] += 1
    if t['prom'] >= 100:
        out['not_in_db'].append(dict(at=t['top'], h=t['h'], prom=t['prom'], country=t['country'],
                                     parent_proven=t['parent_proven']))
order = {'height': lambda x: -abs(x['dh']), 'prominence': lambda x: -abs(x['dp']), 'key_col': lambda x: -x.get('m_col', 0),
         'parent': lambda x: -(x['prom'] or 0), 'not_in_db': lambda x: -x['prom'], 'off_its_top': lambda x: -x['m'],
         'no_top': lambda x: -(x['prom'] or 0), 'unsettled_p100': lambda x: -x['prom'],
         'two_summits_one_top': lambda x: -x['prom']}
for k in ('prominence', 'key_col', 'parent', 'height', 'off_its_top'):    # the same summit's other lists: say why
    for x in out[k]:
        if x['summit']['pk'] in borrowed:
            x['borrowed'] = True
order['borrowed'] = lambda x: -x['prom']
for k, f in order.items():
    out[k].sort(key=f)
st = dict(run=RUN, countries=COUNTRIES, database=len(summits), run_tops=len(tops),
          run_settled=sum(not t['border'] for t in tops), **stats,
          height_median=statistics.median(dh_all) if dh_all else None,
          height_abs_p95=sorted(abs(x) for x in dh_all)[int(0.95 * len(dh_all))] if dh_all else None,
          counts={k: len(v) for k, v in out.items()},
          not_in_db={f'{c} P{b}': n for (c, b), n in sorted(missing.items())})
json.dump(dict(stats=st, **out), open(os.path.join(D, 'compare.json'), 'w'), indent=1, default=str)
# the pairs, for joint_changesets.py (PAIRS=): each database summit's run top, one to one
json.dump({str(pk): tops[i]['top'] for pk, i in best_of.items()}, open(os.path.join(D, 'pairs.json'), 'w'))
print(json.dumps(st, indent=1, default=str))
