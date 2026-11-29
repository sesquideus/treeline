"""
Key cols and parents of database summits from a wider 1″ run (`catchments.py world`), where a
narrower run could not see far enough: a run cut at its box edge sends a top whose way to higher
ground leaves the box across whatever saddle it can still reach inside (eastern Ukraine's tops,
cut at 41° E, all came down to a col by Brest instead of through Russia).

    RUN=p30.json OUT=DIR COUNTRIES=ua [SOURCE='GEDTM30 v1.2 (OpenGeoHub, CC BY 4.0)'] \\
        uv run python manage.py shell < lidar/world_relink.py

Checked: the database's summits in COUNTRIES, not on lidar data (their own runs measured them), not
reviewed (R), not island high points. Each is matched to the run's top within 30 m (a burned top
stands where its summit does), else within 600 m at its height (3 m). Only settled tops (not
`border`) change anything.
- Key col: the run's, where it is another saddle than the database's (over FAR_COL m away, or
  over FAR_DH m apart in height); a col within 30 m of the run's is reused, else a new one.
- Parent: from the run's parent up the run's chain, the first top that is a database summit higher
  than this one and of more prominence (as it will be after this changeset), as the parent rule
  says; the database's stays where it already is that summit.
- Line parent: the same along the run's line chain, higher only; only where there is none or the
  key col changes (a line parent found at another cutoff is not wrong).
Summits a finer run measured (`EXCLUDE_RUN`, a joint run: a top of it within 30 m) are left to it.
Cols left free that this source made are removed. Writes DIR/changeset.json and DIR/review.json.
"""
import json
import math
import os
import sys

from mountains.models import Summit

sys.path.insert(0, os.path.join(os.getcwd(), 'lidar'))   # run from the repo root, through manage.py shell
import borders as _borders  # noqa: E402

OUT = os.environ['OUT']
os.makedirs(OUT, exist_ok=True)
COUNTRIES = set(os.environ['COUNTRIES'].split(','))
SOURCE = os.environ.get('SOURCE', 'GEDTM30 v1.2 (OpenGeoHub, CC BY 4.0)')
CUTOFF = float(os.environ.get('LINE_CUTOFF', 100))
FAR_COL, FAR_DH = 2000.0, 15.0
SAME, NEAR, LEVEL = 30.0, 600.0, 3.0
LIDAR = ('DMR', 'NMT', 'ALS-DGM', 'DGM1', 'Joint lidar', 'DTM ')
BORDERS = _borders.Borders()


def metres(a, b):
    k = math.cos(math.radians((a[0] + b[0]) / 2))
    return math.hypot((a[0] - b[0]) * 110574, (a[1] - b[1]) * 111320 * k)


def cell(p):
    return (int(p[0] * 100), int(p[1] * 100))


run = json.load(open(os.environ['RUN']))['summits']
tops = {tuple(t['top']): t for t in run}
grid = {}
for t in run:
    grid.setdefault(cell(t['top']), []).append(t)


def tops_near(p, r):
    c = cell(p)
    for dy in (-1, 0, 1):
        for dx in (-1, 0, 1):
            for t in grid.get((c[0] + dy, c[1] + dx), ()):
                d = metres(p, t['top'])
                if d <= r:
                    yield d, t


# every database summit, by position, for parents and line parents wherever they stand
allq = (Summit.objects.with_prominence()
        .select_related('point__source', 'key_col__point__source', 'prominence_parent__point')
        .prefetch_related('point__countries'))
db = {}
dbgrid = {}
for s in allq:
    p = (s.point.location.y, s.point.location.x)
    db[s.pk] = s
    dbgrid.setdefault(cell(p), []).append(s)


def db_at(p, r=SAME):
    best = None
    c = cell(p)
    for dy in (-1, 0, 1):
        for dx in (-1, 0, 1):
            for s in dbgrid.get((c[0] + dy, c[1] + dx), ()):
                d = metres(p, (s.point.location.y, s.point.location.x))
                if d <= r and (best is None or d < best[0]):
                    best = (d, s)
    return best and best[1]


def at(s):
    return [s.point.location.y, s.point.location.x]


def ours(s):
    src = s.point.source.name if s.point.source else ''
    return (COUNTRIES & {c.code for c in s.point.countries.all()} and not s.island_high_point
            and s.point.altitude_review != 'R' and not src.startswith(LIDAR))


# a finer run's tops: the summits it measured are its own
finer = {}
if os.environ.get('EXCLUDE_RUN'):
    for t in json.load(open(os.environ['EXCLUDE_RUN']))['summits']:
        finer.setdefault(cell(t['top']), []).append(t['top'])


def measured_finer(p):
    c = cell(p)
    return any(metres(p, q) <= SAME for dy in (-1, 0, 1) for dx in (-1, 0, 1)
               for q in finer.get((c[0] + dy, c[1] + dx), ()))


# match
match, review = {}, []
skipped_finer = 0
for s in db.values():
    if not ours(s):
        continue
    p = at(s)
    if finer and measured_finer(p):
        skipped_finer += 1
        continue
    near = sorted(tops_near(p, SAME), key=lambda x: x[0])
    if not near:
        near = sorted(((d, t) for d, t in tops_near(p, NEAR) if abs(t['h'] - s.point.height) <= LEVEL),
                      key=lambda x: x[0])
    if not near:
        review.append(dict(pk=s.pk, name=s.point.name, at=p, why='no top of the run here'))
        continue
    match[s.pk] = near[0][1]

# the key col each will have, and so its prominence after the changeset
final_col, final_p, relink_col = {}, {}, {}
for s in db.values():
    final_p[s.pk] = s.prominence
for pk, t in match.items():
    s = db[pk]
    if t['border'] or not t.get('col'):
        continue
    kc = s.key_col.point if s.key_col else None
    other = kc is None or (metres((kc.location.y, kc.location.x), t['col']) > FAR_COL
                           or abs(kc.height - t['col_h']) > FAR_DH)
    if other:
        relink_col[pk] = t
        final_p[pk] = s.point.height - t['col_h']


def resolve(t, s, key, need_p):
    """ The first database summit up the run's `key` chain from top `t` that can be `s`'s parent. """
    seen = set()
    nxt = t.get(key)
    while nxt and tuple(nxt) not in seen:
        seen.add(tuple(nxt))
        cand = db_at(nxt)
        if cand is not None and cand.pk != s.pk and cand.point.height > s.point.height and \
                (not need_p or (final_p.get(cand.pk) or 0) > (final_p[s.pk] or 0) or cand.island_high_point):
            return cand
        up = tops.get(tuple(nxt))
        nxt = up and up.get(key)
    return None


relinks, removes, lines = [], [], []
counts = dict(finer=skipped_finer, matched=len(match), border=0, cols=0, parents=0, lines=0, no_parent=0)
for pk, t in match.items():
    s = db[pk]
    if t['border']:
        counts['border'] += 1
        continue
    parent = resolve(t, s, 'parent', True)
    if parent is None:
        counts['no_parent'] += 1
        review.append(dict(pk=pk, name=s.point.name, at=at(s), why='no database summit up the run\'s parent chain'))
    new_col = pk in relink_col
    if new_col or (parent is not None and parent.pk != s.prominence_parent_id):
        link = dict(summit=pk, summit_name=s.point.name, summit_was=at(s))
        if new_col:
            c = t['col']
            link['key_col'] = {'new': dict(lat=c[0], lon=c[1], name=None, names=[], altitude=round(t['col_h'], 2),
                                           datum='EGM2008', countries=sorted(BORDERS.countries(c[0], c[1])[0]),
                                           source=SOURCE)}
            kc = s.key_col and s.key_col.point
            if kc is not None and kc.source and kc.source.name == SOURCE:
                removes.append({'lat': kc.location.y, 'lon': kc.location.x})
            counts['cols'] += 1
        else:
            kc = s.key_col.point
            link['key_col'] = {'at': {'lat': kc.location.y, 'lon': kc.location.x}}
        if parent is not None:
            link['parent'] = dict(pk=parent.pk, name=parent.point.name, was=at(parent))
            counts['parents'] += parent.pk != s.prominence_parent_id
        relinks.append(link)
    # A line parent depends on its cutoff: one worked out at another cutoff is not wrong, only set
    # where there is none, or where the key col it was found across has changed.
    if s.line_parent_id is not None and not new_col:
        continue
    line = resolve(t, s, 'line', False)
    if line is not None and line.pk != s.line_parent_id:
        lines.append(dict(summit_at=at(s), parent_at=at(line), cutoff=CUTOFF, source=SOURCE))
        counts['lines'] += 1

json.dump(dict(sources=dict(lidar=SOURCE, names='OpenStreetMap'), relinks=relinks, line_parents=lines,
               remove_cols=removes), open(os.path.join(OUT, 'changeset.json'), 'w'), ensure_ascii=False, indent=1)
json.dump(review, open(os.path.join(OUT, 'review.json'), 'w'), ensure_ascii=False, indent=1)
print(counts, len(relinks), 'relinks,', len(review), 'for review')
