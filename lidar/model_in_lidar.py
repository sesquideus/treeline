"""
Summits from a terrain model (GEDTM30, FABDEM, Copernicus: 30 m cells) that stand inside lidar coverage, where the
lidar decides (2026-12-15: a model copy of Dylewska Góra 620 m from the lidar one, with its own key col and the Valdai
as parent; Sarnia Góra beside Góra Milejewska, with no parent). The matcher (joint_db.py) gives a lidar top to one
summit and files the other as a duplicate, which nothing acted on; a model summit with no top went to review.

For every model summit whose point the lidar covers (joint.sources_at, the lidar sources only):
- twin: a summit from the lidar or a list within TWIN_M, at most MODEL_BELOW lower and 150 m higher (the model cuts
  sharp tops down and shifts them by cells): merged into it (the twin keeps its position and height; a name the twin
  lacks comes along);
  Two different names are two peaks (Wetterhorn beside Mittelhorn): the review list;
- otherwise the lidar terrain at its point (no_top.one, the same flood): `slope` (no top within 30 m) or a `minor`
  top under TRIVIAL m is no top: unnamed, removed, or with prominence children merged into its own parent (they hang
  on it then); named -> the review list, as are `minor` tops of TRIVIAL m or more, `run_top_near` and `unresolved`.
Writes OUT/changeset-model-in-lidar.json (merges, remove_summits) and OUT/review.json.

    RUN_DIR=<central run> OUT=DIR TREELINE_DATA=... uv run --group lidar python manage.py shell < lidar/model_in_lidar.py
"""
import collections, json, math, multiprocessing, os, sys

import numpy as np

sys.path.insert(0, os.path.join(os.getcwd(), 'lidar'))
import joint  # noqa: E402
import no_top  # noqa: E402
from mountains.models import Summit  # noqa: E402

OUT = os.environ['OUT']
os.makedirs(OUT, exist_ok=True)
TWIN_M = float(os.environ.get('TWIN_M', 1000))
MODEL_BELOW = float(os.environ.get('MODEL_BELOW', 15))
JOBS = int(os.environ.get('JOBS', 8))
MODEL = ('GEDTM30', 'FABDEM', 'Copernicus')
TRIVIAL = float(os.environ.get('TRIVIAL', 10))      # m: a lidar top less prominent than this is no top
LIDAR_SOURCES = [s for s in no_top.RUN_SOURCES.split(',') if s != 'FABDEM']


def ref(s):
    # by position: ids differ between databases
    return dict(at=[s.point.location.y, s.point.location.x], name=s.point.name)


def P(s):
    if s.island_high_point:
        return s.point.height
    return s.point.height - s.key_col.point.height if s.key_col_id else None


qs = Summit.objects.select_related('point__source', 'key_col__point', 'prominence_parent__point').prefetch_related('point__countries')
model = [s for s in qs.filter(point__source__name__regex=r'^(' + '|'.join(MODEL) + ')')
         if -11 < s.point.location.x < 25 and 41 < s.point.location.y < 56]
print(len(model), 'model summits in the box of the lidar countries')

# which stand on lidar
from pyproj import Transformer  # noqa: E402
to = Transformer.from_crs('EPSG:4326', joint.CRS, always_xy=True)
xs, ys = to.transform([s.point.location.x for s in model], [s.point.location.y for s in model])
joint.SOURCES.clear()
joint.SOURCES.update(LIDAR_SOURCES)
code = joint.sources_at(np.array(xs), np.array(ys), jobs=JOBS)
inside = [s for s, c in zip(model, code) if c != 0]
print(len(inside), 'on lidar data')

# twins: the nearest summit not from a model, within TWIN_M, at a height the model can be off by
from django.contrib.gis.measure import D  # noqa: E402


def dist(a, b):
    k = math.cos(math.radians(a.y))
    return math.hypot((a.y - b.y) * 111200, (a.x - b.x) * 111200 * k)


merges, rows, review = [], [], collections.defaultdict(list)
taken = set()
for s in inside:
    best = None
    for t in qs.filter(point__location__dwithin=(s.point.location, D(m=TWIN_M))).exclude(pk=s.pk) \
            .exclude(point__source__name__regex=r'^(' + '|'.join(MODEL) + ')'):
        dh = t.point.height - s.point.height
        if not -MODEL_BELOW <= dh <= 150:
            continue
        ps, pt = P(s), P(t)
        like = abs(math.log(((pt or 0) + 20) / ((ps or 0) + 20))) / math.log(2)
        cost = dist(s.point.location, t.point.location) / 600 + max(0, -dh) / 5 + max(0, dh) / 150 + like
        if best is None or cost < best[0]:
            best = (cost, t)
    if best is not None and s.point.name and best[1].point.name and s.point.name.split(' (')[0] != best[1].point.name.split(' (')[0]:
        # two names: two peaks (Wetterhorn beside Mittelhorn), not one twice
        t = best[1]
        review['twin named otherwise'].append(dict(pk=s.pk, name=s.point.name, h=round(s.point.height, 1), p=P(s) and round(P(s), 1),
                                                   at=[s.point.location.y, s.point.location.x], twin=t.point.name,
                                                   twin_h=round(t.point.height, 1), m=round(dist(s.point.location, t.point.location))))
        continue
    if best is not None:
        t = best[1]
        m = dict(keep=ref(t), drop=ref(s),
                 why=f'a model copy {round(dist(s.point.location, t.point.location))} m from the lidar summit')
        if s.point.name and not t.point.name:
            m['take_name'] = True
        merges.append(m)
        continue
    rows.append(dict(summit=dict(pk=s.pk, name=s.point.name, at=[s.point.location.y, s.point.location.x],
                                 countries=list(s.point.countries.values_list('code', flat=True))),
                     alt=s.point.height, prom=P(s), nearest=None))
print(len(merges), 'with a lidar twin;', len(rows), 'without: reading the lidar')

joint.SOURCES.clear()
joint.SOURCES.update(no_top.RUN_SOURCES.split(','))
no_top.RUN_TOPS.extend(json.load(open(os.path.join(os.environ['RUN_DIR'], 'P30.json')))['summits'])
with multiprocessing.get_context('fork').Pool(JOBS) as pool:
    found = list(pool.imap(no_top.one, rows))

by = {s.pk: s for s in inside}
removes = []
for x in found:
    s = by[x['pk']]
    children = s.prominence_children.count()
    what = dict(pk=s.pk, name=s.point.name, h=round(s.point.height, 1), p=P(s) and round(P(s), 1), at=x['at'],
                kind=x['kind'], children=children, lidar_top_h=x.get('top_h'), lidar_prom=x.get('prom'), why=x.get('why'))
    none = x['kind'] == 'slope' or x['kind'] == 'minor' and (x.get('prom') or 0) < TRIVIAL
    if none and not s.point.name and not children:
        removes.append(dict(at=x['at'], why='a model top the lidar has no top at'))
    elif none and not s.point.name and s.prominence_parent_id:
        # its children hang on its parent instead (the next consistency pass and parent derivation refine them)
        q = s.prominence_parent
        merges.append(dict(keep=ref(q), drop=ref(s),
                           why='a model top the lidar has no top at: its children onto its parent'))
    else:
        review[f"{x['kind']}{', named' if s.point.name else ''}{', with children' if children else ''}"].append(what)

# a merge into a summit that is itself merged goes on to where that one goes; the model's key col goes with the copy
key = lambda r: tuple(r['at'])
target = {key(m['drop']): m['keep'] for m in merges}
for m in merges:
    seen = set()
    while key(m['keep']) in target and key(m['keep']) not in seen:
        seen.add(key(m['keep']))
        m['keep'] = target[key(m['keep'])]
    m['drop_key_col'] = True
json.dump(dict(sources=dict(lidar='GEDTM30 v1.2 (OpenGeoHub, CC BY 4.0)', names='OpenStreetMap'),
               merges=merges, remove_summits=removes),
          open(os.path.join(OUT, 'changeset-model-in-lidar.json'), 'w'), ensure_ascii=False, indent=1)
json.dump(review, open(os.path.join(OUT, 'review.json'), 'w'), ensure_ascii=False, indent=1)
print(len(merges), 'merges,', len(removes), 'removals; review:', {k: len(v) for k, v in review.items()})
