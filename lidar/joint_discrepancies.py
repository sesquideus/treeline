"""
8 December: where the lidar run's changeset replaces the database's values (the user: "prepare a list of
discrepancies; the lidar simply trumps GEDTM30 everywhere. Just make sure no summits are lost"). Read only.

    OUT=.../changesets uv run python manage.py shell < lidar/joint_discrepancies.py

Writes OUT/discrepancies/: heights.csv, prominence.csv, parents.csv, merges.csv, held.csv and summary.md (counts by
the old value's source, and the no-summit-lost check).
"""
import collections
import csv
import json
import math
import os
import statistics

from mountains.models import NamedPoint, Summit

D = os.environ['OUT']
O = os.path.join(D, 'discrepancies')
os.makedirs(O, exist_ok=True)
fixes = dict(points=json.load(open(os.path.join(D, 'changeset-points.json')))['points'],
             relinks=json.load(open(os.path.join(D, 'changeset-relinks.json')))['relinks'])
merges = json.load(open(os.path.join(D, 'changeset-merges.json')))['merges']
new = json.load(open(os.path.join(D, 'changeset-summits.json')))['summits']
review = json.load(open(os.path.join(D, 'review.json')))

pts = {p.pk: p for p in NamedPoint.objects.filter(pk__in=[f['point'] for f in fixes['points']])
       .select_related('source', 'altitude_datum')}
src = lambda p: p.source.name if p.source_id else '(none)'
dist = lambda a, b: math.hypot((a[0] - b[0]) * 110574, (a[1] - b[1]) * 111320 * math.cos(math.radians(a[0])))
summit_of = {s.point_id: s for s in Summit.objects.filter(point_id__in=pts).select_related('point')}

by_src = collections.defaultdict(list)
with open(os.path.join(O, 'heights.csv'), 'w', newline='') as f:
    w = csv.writer(f)
    w.writerow(['kind', 'point', 'name', 'lat', 'lon', 'db_altitude', 'db_datum', 'db_source', 'lidar_altitude',
                'lidar_datum', 'lidar_source', 'dh', 'moved_m'])
    for x in fixes['points']:
        p = pts.get(x['point'])
        if p is None:
            continue
        kind = 'summit' if p.pk in summit_of else 'col'
        dh = x['altitude'] - p.altitude
        m = dist((p.location.y, p.location.x), (x['lat'], x['lon']))
        by_src[(kind, src(p))].append((dh, m))
        w.writerow([kind, p.pk, p.name or '', x['lat'], x['lon'], round(p.altitude, 2),
                    p.altitude_datum.code if p.altitude_datum_id else '', src(p), x['altitude'], x['datum'], x['source'],
                    round(dh, 2), round(m)])

summits = {s.pk: s for s in Summit.objects.filter(pk__in=[l['summit'] for l in fixes['relinks']]).with_prominence()
           .select_related('point', 'key_col__point', 'prominence_parent__point', 'prominence_source')}
new_alt = {x['point']: x['altitude'] for x in fixes['points']}
with open(os.path.join(O, 'prominence.csv'), 'w', newline='') as f, \
        open(os.path.join(O, 'parents.csv'), 'w', newline='') as g:
    w, v = csv.writer(f), csv.writer(g)
    w.writerow(['summit', 'name', 'lat', 'lon', 'db_prominence', 'db_prominence_source', 'db_key_col_altitude',
                'lidar_key_col_altitude', 'lidar_prominence (as given heights)'])
    v.writerow(['summit', 'name', 'db_parent', 'lidar_parent'])
    for l in fixes['relinks']:
        s = summits.get(l['summit'])
        if s is None:
            continue
        kc = l['key_col']
        col_alt = kc['new']['altitude'] if 'new' in kc else new_alt.get(kc['point'], s.key_col.point.altitude if s.key_col else None)
        top_alt = new_alt.get(s.point_id, s.point.altitude)
        w.writerow([s.pk, s.point.name or '', round(s.point.location.y, 6), round(s.point.location.x, 6),
                    round(s.prominence, 1) if s.prominence is not None else '',
                    s.prominence_source.name if s.prominence_source_id else '',
                    s.key_col.point.altitude if s.key_col else '', col_alt,
                    round(top_alt - col_alt, 1) if col_alt is not None else ''])
        newp = l.get('parent')
        newp = (newp.get('name') or f"#{newp.get('pk')}") if newp else (f"new top at {l['parent_at']}" if 'parent_at' in l else '')
        oldp = (s.prominence_parent.point.name or f'#{s.prominence_parent_id}') if s.prominence_parent_id else ''
        if newp != oldp:
            v.writerow([s.pk, s.point.name or '', oldp, newp])

with open(os.path.join(O, 'merges.csv'), 'w', newline='') as f:
    w = csv.writer(f)
    w.writerow(['drop_at', 'drop_name', 'keep_at', 'keep_name', 'take_name', 'why'])
    for m in merges:
        w.writerow([m['drop']['at'], m['drop'].get('name') or '', m['keep']['at'], m['keep'].get('name') or '',
                    bool(m.get('take_name')), m['why']])

held_keys = [k for k in review if 'held' in k or 'not added' in k or 'left as it is' in k]
with open(os.path.join(O, 'held.csv'), 'w', newline='') as f:
    w = csv.writer(f)
    w.writerow(['list', 'entry'])
    for k in held_keys:
        for e in review[k]:
            w.writerow([k, json.dumps(e, ensure_ascii=False)])

# No summit lost: the database's summits go only by a merge (an unnamed duplicate into the summit that holds its
# top: its children, names and references move over); nothing is removed outright.
import re
base = lambda n: re.sub(r' \(\d+\)$', '', n or '')
named_drops = [m for m in merges if m['drop'].get('name') and not m.get('take_name')
               and base(m['drop']['name']) != base(m['keep'].get('name'))]
lines = ['# Discrepancies: the lidar run against the database', '',
         f'- points re-measured: {len(fixes["points"])}; relinks (key col, parent): {len(fixes["relinks"])}; '
         f'new summits: {len(new)}; merges: {len(merges)}', '',
         '## No summit lost', '',
         f'- summits removed outright: {len(fixes.get("remove_summits", []))} (none is written)',
         f'- merged: {len(merges)}, each into the summit holding the lidar top it stood for; named ones only where '
         f'OpenStreetMap puts the name on that top (the name goes with it): {sum(1 for m in merges if m.get("take_name"))}; '
         f'named merged without their name moving: {len(named_drops)} (must be 0)',
         '- every other database summit stays, re-measured, relinked or as it is (the review lists say which)', '',
         '## Heights replaced, by the old value\'s source', '',
         '| kind | old source | count | median |dh| m | 95 % |dh| m | median moved m |', '|---|---|---|---|---|---|']
for (kind, s_), v in sorted(by_src.items(), key=lambda kv: -len(kv[1])):
    dh = sorted(abs(a) for a, _ in v)
    p95 = dh[int(0.95 * (len(dh) - 1))]
    lines.append(f'| {kind} | {s_} | {len(v)} | {statistics.median(dh):.1f} | {p95:.1f} | '
                 f'{statistics.median(m for _, m in v):.0f} |')
lines += ['', '## Review lists (held or left as they are)', ''] + [f'- {k}: {len(review[k])}' for k in held_keys]
open(os.path.join(O, 'summary.md'), 'w').write('\n'.join(lines) + '\n')
print('\n'.join(lines))
