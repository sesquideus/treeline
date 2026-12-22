"""
The database from the one graph, step two: the summits and cols inside the graph's box replaced by the tops
`lidar/graph_db.py` chose (OUT/graph-db.npz and graph-db.json), in one transaction.

    uv run python manage.py apply_graph_db OUT/graph-db.npz --review OUT --dry-run
    uv run python manage.py apply_graph_db OUT/graph-db.npz --review OUT

Not a changeset for `apply_lidar_changeset`: that one changes a database point by point, each checked by name
and position and skipped where a summit already stands within 30 m. Emptying a box and writing a million and a
half summits is no such change: every old summit there would be "already there", and per-point queries would
take days. So this writes in bulk, once, after a dump; the dry run is a real one, rolled back.

What it does, in order:
1. Old summits and cols in the box (less the keep boxes): every summit, every col but those a summit outside
   the box keeps as its key col; also the key cols of the summits deleted, wherever they lie.
2. Names: each old named summit (and named col) carries its name, its PointName rows and its range memberships
   to the nearest new summit (col) within 150 m whose height is within 30 m (EGM2008), one to one, nearer pairs
   first. The rest are listed (REVIEW/unmatched-names.json): their names are lost with them.
3. Rivers: a col a river hangs off (confluence_river, river_a, river_b) moves those to the nearest new col within
   300 m and 30 m; where none, the old col stays as a plain col (no summit). A river's `source_summit` and
   `watershed_high_point` follow their summit to the new one it matched (any old summit, named or not, by the
   same rule); an unmatched watershed high point stays as a plain point.
4. Summits outside the box whose prominence or isolation parent was in it: the new summit that old one matched,
   where it is still higher (and more prominent); else none, counted.
5. The new points, cols and summits; parents ("proven" only; "cannot tell" gets a note and no parent), NHP,
   NHN (isolation parent, where graph_db found one written).

There is no field for a parent's flag: "proven" is a parent with the graph as its source, "cannot tell" no
parent and a note saying so, "none" no parent (an island high point where it has no key col).
After it: refresh_map_zooms, refresh_rankings, slope and horizon parents, the line parents, OSM col names and the
OSM/Wikidata name passes over the new summits.
"""
import collections
import json
import os
import sys
import time

import numpy as np
from django.conf import settings
from django.contrib.gis.geos import Point
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction
from django.db.models import Q

from core.models import Country, VerticalDatum
from mountains.models import Col, NamedPoint, Note, PointName, River, Source, Summit, SummitRange
from mountains.signals import bump_when_committed
from users.models import User

sys.path.insert(0, os.path.join(settings.BASE_DIR, 'lidar'))
import graph_db as G  # noqa: E402

CHUNK = 20000
# The user's own notes are carried to the new point their name moves to; the pipelines' notes (how an old run found a
# point) go with the old points (the user, 2026-12-22). Own: written before the pipelines began (November 2026), or
# alone (no other note within its minute; pipelines write in batches) and in none of the pipelines' openings.
PIPELINES_BEGAN = '2026-11-01'
PIPELINE_NOTE = (r'^(Found in |Isolation|GEDTM|Copernicus|Re-measured on |FABDEM|Prominence parent|Split off from|'
                 r'Key col from|Its |Beyond the lidar|Less precise|MOI |Suspected artifact)')


class DryRun(Exception):
    pass


def chunks(seq, n=CHUNK):
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def new_prom_of(z, has_col):
    return np.where(has_col, z['h'] - np.nan_to_num(z['col_h']), z['h'])


class Command(BaseCommand):
    help = "Replace the summits and cols in the graph's box with graph_db.py's tops."

    def add_arguments(self, parser):
        parser.add_argument('path', help='graph-db.npz (graph-db.json beside it)')
        parser.add_argument('--dry-run', action='store_true', help='do everything, then roll back')
        parser.add_argument('--climbed', nargs='*', default=[], help='old-climb.json files: old summit pk -> run index of the '
                            'top its point stands on (the NHN climb from the old point); matches what the 150 m / 30 m rule '
                            'leaves, and is the parent of an old summit kept for its notes')
        parser.add_argument('--review', help='folder for unmatched-names.json (default: beside the npz)')
        parser.add_argument('--author', help='username the notes are written by (default: the first superuser)')

    def handle(self, path, dry_run=False, review=None, author=None, climbed=(), **options):
        self.climbed = {int(k): v for f in climbed or () for k, v in json.load(open(f)).items()}
        self.run_path = None
        meta = json.load(open(os.path.splitext(path)[0] + '.json'))
        self.run_path = meta.get('run')
        if not meta.get('places'):
            raise CommandError('graph-db.npz was written with --no-places: no countries, sources or datums')
        z = dict(np.load(path))
        self.review = review or os.path.dirname(os.path.abspath(path))
        self.author = (User.objects.get(username=author) if author
                       else User.objects.filter(is_superuser=True).order_by('pk').first())
        if self.author is None:
            raise CommandError('no superuser to write the notes as; pass --author')
        self.box, self.keep = tuple(meta['box']), [tuple(k) for k in meta['keep']]
        self.c = collections.Counter()
        self.t0 = time.time()
        try:
            with transaction.atomic():
                self.apply(z, meta)
                if dry_run:
                    raise DryRun
        except DryRun:
            self.stdout.write(self.style.WARNING('dry run: rolled back'))
        self.report(meta)

    def step(self, what):
        """ Progress as it goes: minutes since the start, flushed (a long run shows where it is). """
        self.stdout.write(f'{(time.time() - self.t0) / 60:7.1f} min  {what}')
        self.stdout.flush()

    # ------------------------------------------------------------------ the whole of it

    def apply(self, z, meta):
        c = self.c
        for d in meta.get('datums', []):
            VerticalDatum.objects.get_or_create(code=d['code'], defaults={k: v for k, v in d.items() if k != 'code'})
        graph = self.source(meta['source'])
        n = len(z['run'])
        has_col = ~np.isnan(z['col_h'])

        self.step('1. reading the old summits and cols')
        # 1. what goes: old summits in the box, and the cols with them (a point with no location stays)
        lat = lambda x: x[3].y if x[3] is not None else np.nan
        lon = lambda x: x[3].x if x[3] is not None else np.nan
        old_s = list(Summit.objects.values_list('pk', 'point_id', 'point__name', 'point__location', 'point__height',
                                                'key_col_id'))
        inside = G.in_area([lat(x) for x in old_s], [lon(x) for x in old_s], self.box, self.keep) if old_s else []
        gone = [x for x, i in zip(old_s, inside) if i]
        stay = {x[0] for x, i in zip(old_s, inside) if not i}
        gone_pk = {x[0] for x in gone}
        old_c = list(Col.objects.values_list('pk', 'point_id', 'point__name', 'point__location', 'point__height',
                                             'confluence_river_id', 'river_a_id', 'river_b_id'))
        cin = G.in_area([lat(x) for x in old_c], [lon(x) for x in old_c], self.box, self.keep) if old_c else []
        kept_by_outside = set(Summit.objects.filter(pk__in=stay, key_col__isnull=False).values_list('key_col_id', flat=True))
        gone_key_cols = {x[5] for x in gone if x[5]}
        col_gone = [x for x, i in zip(old_c, cin) if (i or x[0] in gone_key_cols) and x[0] not in kept_by_outside]
        c['cols kept: key col of a summit outside the box'] = sum(1 for x, i in zip(old_c, cin) if i and x[0] in kept_by_outside)
        c['summits deleted'], c['cols deleted'] = len(gone), len(col_gone)

        self.step('2. matching names')
        # 2. names and identities: old summits to new ones; old named cols and river cols to new cols
        new_lat, new_lon, new_h = z['lat'], z['lon'], np.where(np.isnan(z['egm']), z['alt'], z['egm'])
        grid = G.Grid(new_lat, new_lon)

        def key(xs):
            return [(x[0], x[3].y, x[3].x, x[4]) for x in xs]
        named = [x for x in gone if x[2]]
        s_match, s_unmatched = G.match(key(named), new_lat, new_lon, new_h, G.NAME_M, G.NAME_DH, grid)
        if self.climbed:
            s_match, s_unmatched = self.by_climb(s_match, s_unmatched, named, z)
        # an old point with the user's own notes and no new point to carry them stays (the user, 2026-12-22): a summit
        # with its key col, its parent the written top its point climbs to; a col as it is
        noted = self.noted_points([x[1] for x in gone] + [x[1] for x in col_gone])
        kept_s = [x for x in gone if x[1] in noted and x[0] not in s_match]
        kept_s_pk = {x[0] for x in kept_s}
        gone = [x for x in gone if x[0] not in kept_s_pk]
        gone_pk -= kept_s_pk
        stay |= kept_s_pk
        kept_key_cols = {x[5] for x in kept_s if x[5]}
        col_gone = [x for x in col_gone if x[0] not in kept_key_cols]
        s_unmatched = [u for u in s_unmatched if u[0] not in kept_s_pk]
        c['summits deleted'], c['cols deleted'] = len(gone), len(col_gone)
        c['summits kept for their notes'] = len(kept_s)
        # unnamed ones, only for what refers to them (rivers, summits outside): nothing to carry
        refs = set(River.objects.filter(source_summit__in=gone_pk).values_list('source_summit_id', flat=True))
        # (river, its watershed high point, the old summit that point is): the point goes, SET_NULL empties it
        wshp = list(River.objects.filter(watershed_high_point__summit__in=gone_pk)
                    .values_list('pk', 'watershed_high_point_id', 'watershed_high_point__summit'))
        refs |= {x[2] for x in wshp}
        out_refs = list(Summit.objects.filter(pk__in=stay).filter(
            Q(prominence_parent__in=gone_pk) | Q(isolation_parent__in=gone_pk))
            .values_list('pk', 'prominence_parent_id', 'isolation_parent_id', 'point__height'))
        refs |= {p for x in out_refs for p in x[1:3] if p in gone_pk}
        unnamed_refs = [x for x in gone if not x[2] and x[0] in refs]
        u_match, _ = G.match(key(unnamed_refs), new_lat, new_lon, new_h, G.NAME_M, G.NAME_DH, grid,
                             taken=set(s_match.values()))
        to_new = {**s_match, **u_match}                     # old summit pk -> new index
        c['names carried (summits)'], c['names unmatched (summits)'] = len(s_match), len(s_unmatched)

        ci = np.nonzero(has_col)[0]
        cgrid = G.Grid(z['col_lat'][ci], z['col_lon'][ci])
        ch = np.where(np.isnan(z['col_egm'][ci]), z['col_alt'][ci], z['col_egm'][ci])
        river_cols = [x for x in col_gone if x[5] or x[6] or x[7]]
        r_match, r_unmatched = G.match(key(river_cols), z['col_lat'][ci], z['col_lon'][ci], ch,
                                       G.RIVER_M, G.RIVER_DH, cgrid)
        named_cols = [x for x in col_gone if x[2] and x[0] not in r_match and not (x[5] or x[6] or x[7])]
        nc_match, nc_unmatched = G.match(key(named_cols), z['col_lat'][ci], z['col_lon'][ci], ch,
                                         G.NAME_M, G.NAME_DH, cgrid, taken=set(r_match.values()))
        col_to_new = {k: int(ci[v]) for k, v in {**r_match, **nc_match}.items()}   # old col pk -> new summit index
        kept_cols = {x[0] for x in river_cols if x[0] not in r_match}
        noted_cols = {x[0] for x in col_gone if x[1] in noted and x[0] not in col_to_new and x[0] not in kept_cols}
        kept_cols |= noted_cols
        c['cols kept for their notes'] = len(noted_cols)
        c['cols deleted'] = len(col_gone) - len(kept_cols)
        c['rivers: cols re-linked'], c['rivers: cols kept as plain cols'] = len(r_match), len(kept_cols)
        c['names carried (cols)'], c['names unmatched (cols)'] = sum(1 for x in river_cols if x[2] and x[0] in r_match) + len(nc_match), \
            len(nc_unmatched) + sum(1 for x in river_cols if x[2] and x[0] not in r_match)
        self.write_unmatched(gone, s_unmatched, col_gone, nc_unmatched, z)

        self.step('2. reading what moves with the names')
        # what moves with a name: the name, its PointName rows, the summit's ranges
        by_s = {x[0]: x for x in gone}
        by_c = {x[0]: x for x in col_gone}
        carry_pt = {by_s[k][1]: ('s', i) for k, i in s_match.items()}
        carry_pt.update({by_c[k][1]: ('c', i) for k, i in col_to_new.items() if by_c[k][2]})
        names = {pt: NamedPoint.objects.filter(pk=pt).values_list('name', flat=True).first() for pt in carry_pt}
        pnames = list(PointName.objects.filter(point__in=list(carry_pt)).values(
            'point_id', 'name', 'language_id', 'local', 'historical', 'source_id'))
        ranges = list(SummitRange.objects.filter(summit__in=list(s_match)).values('summit_id', 'range_id', 'system_id', 'source_id'))   # system: bulk_create skips save(), which copies it
        rivers = {x[0]: (x[5], x[6], x[7]) for x in river_cols if x[0] in r_match}
        src_summit = list(River.objects.filter(source_summit__in=gone_pk).values_list('pk', 'source_summit_id'))
        keep_pts = {wp for _, wp, s in wshp if s not in to_new}          # watershed high points kept as points
        notes = Note.objects.filter(point__in=[x[1] for x in gone if x[1] not in keep_pts] +
                                    [x[1] for x in col_gone if x[0] not in kept_cols])
        c['notes deleted with the old points'] = notes.count()
        c['notes deleted, by someone other than the first superuser'] = notes.exclude(author=self.author).count()
        own = self.own_notes(list(notes.values_list('pk', flat=True)))
        c['own notes on the old points'] = len(own)

        self.step('3. deleting the box')
        # 3. delete: outside summits let go of parents in the box first (PROTECT), then the box
        for pk, pp, ip, _ in out_refs:
            if pp in gone_pk:
                Summit.objects.filter(pk=pk).update(prominence_parent=None, prominence_source=None)
        Summit.objects.filter(pk__in=gone_pk).update(prominence_parent=None, prominence_source=None, key_col=None)
        c['rivers: watershed high points kept as plain points'] = len(keep_pts)
        gone_cols = sorted(x[0] for x in col_gone if x[0] not in kept_cols)
        gone_pts = sorted(({x[1] for x in gone} - keep_pts) | {x[1] for x in col_gone if x[0] not in kept_cols})
        self.delete(sorted(gone_pk), gone_cols, gone_pts)

        self.step('4. writing points, cols, summits')
        # 4. write: points, cols, summits
        datums = {d.code: d.pk for d in VerticalDatum.objects.all()}
        countries = {x.code: x.pk for x in Country.objects.all()}
        sources = {}

        def source(name):
            if name not in sources:
                sources[name] = self.source(name).pk
            return sources[name]

        top_name = {i: names[pt] for pt, (k, i) in carry_pt.items() if k == 's'}
        col_name = {i: names[pt] for pt, (k, i) in carry_pt.items() if k == 'c'}
        missing_country = collections.Counter()

        def points(idx, pre, nm):
            rows = []
            for i in idx:
                d = str(z[pre + 'datum'][i])
                egm = z[pre + 'egm'][i]
                rows.append(NamedPoint(
                    name=nm.get(int(i)), location=Point(float(z[pre + 'lon'][i]), float(z[pre + 'lat'][i]), srid=4326),
                    altitude=float(z[pre + 'alt'][i]), altitude_datum_id=datums[d],
                    altitude_egm2008=None if np.isnan(egm) else round(float(egm), 2),
                    source_id=source(str(z[pre + 'source'][i])),
                    altitude_review='O' if z['region' if not pre else 'col_region'][i] == G.LIDAR else None))
            made = NamedPoint.objects.bulk_create(rows)
            through = NamedPoint.countries.through
            links = []
            for p, i in zip(made, idx):
                for code in filter(None, str(z[pre + 'countries'][i]).split(',')):
                    if code in countries:
                        links.append(through(namedpoint_id=p.pk, country_id=countries[code]))
                    else:
                        missing_country[code] += 1
            through.objects.bulk_create(links)
            return [p.pk for p in made]

        top_pt = np.zeros(n, np.int64)
        col_pk = np.zeros(n, np.int64)
        col_pt = np.zeros(n, np.int64)
        summit_pk = np.zeros(n, np.int64)
        for part in chunks(np.arange(n)):
            top_pt[part] = points(part, '', top_name)
            cp = part[has_col[part]]
            if len(cp):
                pts = points(cp, 'col_', col_name)
                col_pt[cp] = pts
                col_pk[cp] = [x.pk for x in Col.objects.bulk_create([Col(point_id=p) for p in pts])]
            made = Summit.objects.bulk_create([Summit(
                point_id=int(top_pt[i]), key_col_id=int(col_pk[i]) if has_col[i] else None,
                island_high_point=not has_col[i],
                nearest_higher_point=None if np.isnan(z['nhp_lat'][i]) else
                Point(float(z['nhp_lon'][i]), float(z['nhp_lat'][i]), srid=4326)) for i in part])
            summit_pk[part] = [s.pk for s in made]
        c['summits written'], c['cols written'] = n, int(has_col.sum())
        for code, k in missing_country.items():
            c[f'country {code} not in the database (left out)'] = k

        self.step('4. parents and isolation parents')
        # parents and isolation parents
        p, q = z['parent'].astype(np.int64), z['iso'].astype(np.int64)
        k = np.nonzero((p >= 0) | (q >= 0))[0]
        pp = np.where(p[k] >= 0, summit_pk[np.maximum(p[k], 0)], 0)
        ip = np.where(q[k] >= 0, summit_pk[np.maximum(q[k], 0)], 0)
        with connection.cursor() as cur:
            for part in chunks(np.arange(len(k)), 200000):
                cur.execute(
                    'UPDATE mountains_summit s SET prominence_parent_id = NULLIF(v.pp, 0), '
                    'prominence_source_id = CASE WHEN v.pp > 0 THEN %s END, isolation_parent_id = NULLIF(v.ip, 0), '
                    'isolation_source_id = CASE WHEN v.ip > 0 THEN %s END '
                    'FROM unnest(%s::bigint[], %s::bigint[], %s::bigint[]) AS v(id, pp, ip) WHERE s.id = v.id',
                    [graph.pk, graph.pk, summit_pk[k[part]].tolist(), pp[part].tolist(), ip[part].tolist()])
        ct = np.nonzero(z['flag'] == G.CANNOT_TELL)[0]
        Note.objects.bulk_create([Note(point_id=int(top_pt[i]), author=self.author, text=(
            'Prominence parent: cannot tell yet from the data the graph holds (its walk reaches a top whose '
            'key col may still change, or leaves the box).')) for i in ct])
        for f, name in G.FLAGS.items():
            c[f'parents {name}'] = int((z['flag'] == f).sum())
        c['nhp set'] = int((~np.isnan(z['nhp_lat'])).sum())
        c['nhn set'] = int((z['iso'] >= 0).sum())

        self.step('5. names, ranges, rivers, outside summits')
        # 5. names, ranges, rivers, outside summits
        old_pt_new = {pt: int(top_pt[i] if k == 's' else col_pt[i]) for pt, (k, i) in carry_pt.items()}
        PointName.objects.bulk_create([PointName(point_id=old_pt_new[x.pop('point_id')], **x) for x in pnames])
        SummitRange.objects.bulk_create([SummitRange(summit_id=int(summit_pk[s_match[x.pop('summit_id')]]), **x)
                                         for x in ranges])
        c['point names carried'], c['range memberships carried'] = len(pnames), len(ranges)
        # notes follow every match, named or not (a river col matched by place carries no name, but its notes)
        note_new = {**{by_s[k][1]: int(top_pt[i]) for k, i in to_new.items() if k in by_s},
                    **{by_c[k][1]: int(col_pt[i]) for k, i in col_to_new.items()}, **old_pt_new}
        self.carry_notes(own, note_new, gone, col_gone)
        self.kept_parents(kept_s, z, summit_pk, new_h, new_prom_of(z, has_col), graph)
        for old, (cr, ra, rb) in rivers.items():
            Col.objects.filter(pk=int(col_pk[col_to_new[old]])).update(confluence_river=cr, river_a=ra, river_b=rb)
        for rpk, old in src_summit:
            new = to_new.get(old)
            River.objects.filter(pk=rpk).update(source_summit=int(summit_pk[new]) if new is not None else None)
            c['rivers: source summit re-linked' if new is not None else 'rivers: source summit lost'] += 1
        for rpk, wp, old in wshp:
            if old in to_new:
                River.objects.filter(pk=rpk).update(watershed_high_point=int(top_pt[to_new[old]]))
                c['rivers: watershed high point re-linked'] += 1
        new_prom = new_prom_of(z, has_col)
        for pk, pp, ip, h in out_refs:
            child = Summit.objects.with_prominence().get(pk=pk)
            for field, old in (('prominence_parent', pp), ('isolation_parent', ip)):
                if old not in gone_pk:
                    continue
                j = to_new.get(old)
                ok = j is not None and new_h[j] > h and (
                    field == 'isolation_parent' or child.prominence is None or new_prom[j] > child.prominence)
                if ok:
                    kind = field.split('_')[0]
                    Summit.objects.filter(pk=pk).update(**{field: int(summit_pk[j]),
                                                           f'{kind}_source': getattr(child, f'{kind}_source_id') or graph.pk})
                c[f'outside summits: {field} ' + ('re-linked' if ok else 'lost')] += 1

    def noted_points(self, pts):
        """ Which of these points carry one of the user's own notes. """
        pks = list(Note.objects.filter(point__in=pts).values_list('pk', flat=True))
        return {x[1] for x in self.own_notes(pks)} if pks else set()

    def kept_parents(self, kept_s, z, summit_pk, new_h, new_prom, graph):
        """ A summit kept for its notes: its parent the written top its point climbs to (--climbed), up the run's
        parents to the first written one; higher and more prominent, or none (counted). """
        row = {int(r): i for i, r in enumerate(z['run'])}
        run_parent = None
        for pk, pt, name, loc, h, kc in kept_s:
            j = self.climbed.get(pk)
            if j is not None and j not in row:
                if run_parent is None:
                    run_parent = G.Run(json.load(open(self.run_path))['summits']).parent
                while j >= 0 and j not in row:
                    j = int(run_parent[j])
            i = row.get(j) if j is not None else None
            child = Summit.objects.with_prominence().get(pk=pk)
            if i is not None and new_h[i] > (h or 0) and (child.prominence is None or new_prom[i] > child.prominence):
                Summit.objects.filter(pk=pk).update(prominence_parent=int(summit_pk[i]), prominence_source=graph.pk)
                self.c['summits kept for their notes: parent from the climb'] += 1
            else:
                Summit.objects.filter(pk=pk).update(prominence_parent=None, prominence_source=None)
                self.c['summits kept for their notes: no parent (no climb, or not higher)'] += 1

    def own_notes(self, pks):
        """ The user's own notes among these (see PIPELINE_NOTE): (pk, point, text, author, created, updated). """
        with connection.cursor() as cur:
            cur.execute(
                'WITH t AS (SELECT n.*, count(*) OVER (PARTITION BY date_trunc(\'minute\', created)) AS k '
                'FROM mountains_note n) '
                'SELECT id, point_id, text, author_id, created, updated FROM t WHERE id = ANY(%s) AND '
                '(created < %s OR (k = 1 AND text !~ %s)) ORDER BY id', [pks, PIPELINES_BEGAN, PIPELINE_NOTE])
            return cur.fetchall()

    def carry_notes(self, own, old_pt_new, gone, col_gone):
        """ Own notes onto the new point their old point's name moved to, text, author and dates as they were; the
        rest listed (REVIEW/unmatched-notes.json). """
        moved = [(old_pt_new[pt], text, author, created, updated) for _, pt, text, author, created, updated in own
                 if pt in old_pt_new]
        with connection.cursor() as cur:
            for new, text, author, created, updated in moved:
                cur.execute('INSERT INTO mountains_note (point_id, text, author_id, created, updated) '
                            'VALUES (%s, %s, %s, %s, %s)', [new, text, author, created, updated])
        where = {x[1]: (x[2], x[3]) for x in list(gone) + list(col_gone)}
        left = [dict(point=pt, name=where.get(pt, (None, None))[0], text=text, created=str(created),
                     lat=where[pt][1].y if where.get(pt, (None, None))[1] else None,
                     lon=where[pt][1].x if where.get(pt, (None, None))[1] else None,
                     freemap=G.freemap(where[pt][1].y, where[pt][1].x) if where.get(pt, (None, None))[1] else None)
                for _, pt, text, author, created, updated in own if pt not in old_pt_new]
        os.makedirs(self.review, exist_ok=True)
        with open(os.path.join(self.review, 'unmatched-notes.json'), 'w') as f:
            json.dump(left, f, indent=0, ensure_ascii=False)
        self.c['own notes carried'], self.c['own notes left (unmatched-notes.json)'] = len(moved), len(left)

    def by_climb(self, s_match, s_unmatched, named, z):
        """ What the distance rule left: the written top the old point climbs to (--climbed), one to one, the old
        point nearest that top first. An old point whose top is taken, or not written, stays unmatched. """
        row = {int(r): i for i, r in enumerate(z['run'])}
        loc = {x[0]: (x[3].y, x[3].x) for x in named}
        used = set(s_match.values())
        cand = []
        for k, j, m, dh in s_unmatched:
            i = row.get(self.climbed.get(k)) if self.climbed.get(k) is not None else None
            if i is not None:
                la, lo = loc[k]
                cand.append((float(G.metres(la, lo, z['lat'][i:i + 1], z['lon'][i:i + 1])[0]), k, i))
        cand.sort()
        got = {}
        for d, k, i in cand:
            if k in got or i in used:
                continue
            got[k] = i
            used.add(i)
        self.c['names carried by the climb (summits)'] = len(got)
        return {**s_match, **got}, [u for u in s_unmatched if u[0] not in got]

    def delete(self, summits, cols, points):
        """ The box's summits, cols and points, in SQL: Django's delete walks every row for the signals (every
        model is watched) and the SET_NULL relations, hours at this size. Same effect: references from what
        stays are emptied (SET_NULL), dependent rows deleted (CASCADE); the cache bump once, at commit. """
        S, C, P = summits, cols, points
        with connection.cursor() as cur:
            def run(sql, ids, what):
                cur.execute(sql, [ids])
                self.step(f'   {what}: {cur.rowcount}')
            for f in ('prominence_parent', 'isolation_parent', 'slope_parent', 'horizon_parent',
                      'horizon_parent_std', 'line_parent'):
                run(f'UPDATE mountains_summit SET {f}_id = NULL WHERE {f}_id = ANY(%s)', S, f'{f} emptied')
            run('UPDATE mountains_river SET source_summit_id = NULL WHERE source_summit_id = ANY(%s)', S,
                'river source summits emptied')
            for t in ('mountains_summitranking', 'mountains_summitmapzoom', 'mountains_summitrange'):
                run(f'DELETE FROM {t} WHERE summit_id = ANY(%s)', S, t)
            run('DELETE FROM mountains_summit WHERE id = ANY(%s)', S, 'summits deleted')
            cur.execute('SELECT count(*) FROM mountains_summit WHERE key_col_id = ANY(%s)', [C])
            if cur.fetchone()[0]:
                raise CommandError('a col to delete is still a key col')
            run('DELETE FROM mountains_col WHERE id = ANY(%s)', C, 'cols deleted')
            for f in ('source', 'mouth', 'watershed_high_point'):
                run(f'UPDATE mountains_river SET {f}_id = NULL WHERE {f}_id = ANY(%s)', P, f'river {f} emptied')
            run('DELETE FROM mountains_namedpoint_countries WHERE namedpoint_id = ANY(%s)', P, 'point countries')
            run('DELETE FROM mountains_note WHERE point_id = ANY(%s)', P, 'notes')
            run('DELETE FROM mountains_pointname WHERE point_id = ANY(%s)', P, 'point names')
            run('DELETE FROM mountains_namedpoint WHERE id = ANY(%s)', P, 'points deleted')
        bump_when_committed()

    @staticmethod
    def source(name):
        """ Source.name is not unique: the first of that name, else a new one. """
        return Source.objects.filter(name=name).order_by('pk').first() or Source.objects.create(name=name)

    # ------------------------------------------------------------------ reporting

    def write_unmatched(self, gone, s_unmatched, col_gone, c_unmatched, z):
        by_s, by_c = {x[0]: x for x in gone}, {x[0]: x for x in col_gone}
        rows = []
        for what, by, um, lat, lon in (('summit', by_s, s_unmatched, z['lat'], z['lon']),
                                       ('col', by_c, c_unmatched, z['col_lat'], z['col_lon'])):
            for k, j, m, dh in um:
                x = by[k]
                rows.append(dict(what=what, pk=k, name=x[2], lat=x[3].y, lon=x[3].x, height=x[4],
                                 nearest=None if j is None else dict(m=round(m), dh=round(dh, 1)),
                                 freemap=G.freemap(x[3].y, x[3].x)))
        os.makedirs(self.review, exist_ok=True)
        with open(os.path.join(self.review, 'unmatched-names.json'), 'w') as f:
            json.dump(rows, f, indent=0, ensure_ascii=False)

    def report(self, meta):
        k = meta['counts']
        w = self.stdout.write
        w('graph_db.py (selection):')
        for name in ('tops', 'in_box', 'under_threshold', 'needles', 'no_ground', 'border', 'suspected_artifacts',
                     'written', 'written_p100', 'written_p10_lidar', 'islands', 'lidar_tops_on_model_cols',
                     'parents_walked_past_unwritten', 'cannot_tell_outside_box', 'nhp_set', 'nhp_missing',
                     'nhn_set', 'nhn_top_not_written', 'nhn_missing', 'key_cols_shared', 'no_country'):
            if name in k:
                w(f'  {name.replace("_", " ")}: {k[name]}')
        w(f'  written by region: {k["written_by_region"]}')
        w(f'  parents: {k["parents"]}')
        if not k.get('nhn_given'):
            w('  NHN: not given (no isolation parents written)')
        w('apply_graph_db:')
        for name, v in sorted(self.c.items()):
            w(f'  {name}: {v}')
