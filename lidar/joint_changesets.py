"""
A `joint.py` run's tops against the database: changesets for what only improves, and a review list
for what needs a person. `catchments_db.py` for a joint run over several countries.

    RUN=RUN.json OUT=DIR COUNTRIES=sk [NEW=cz,at] [SKIP=sk] [BORDER_ONLY=sk] [P_MIN=30] [BIG=5] [NEAR_NAMED=300] \
        uv run python manage.py shell < lidar/joint_changesets.py

The database's summits in COUNTRIES are checked; new summits of P >= P_MIN are added where the run's
top stands on the data of a country in NEW (default: COUNTRIES). Writes, to apply in this order,
DIR/changeset-points.json (heights, positions), DIR/changeset-summits.json (new summits),
DIR/changeset-relinks.json (key cols, parents) and DIR/changeset-merges.json; and DIR/review.json. Run it again after applying until it finds nothing.

Heights: the run's are EGM2008. A point takes its country's datum, the defaults the user chose:
Bpv in Slovakia and Czechia and on their borders (converted through the national grids, never a
ballpark), PL-EVRF2007 on the Polish data, EGM2008 elsewhere (Austria, Germany: the number as
measured, its datum said). A point's countries are OpenStreetMap's (`borders.py`: within 100 m of a
line, both); its source is the agency whose data it stands on (per state in Germany).

Beyond the lidar the run stands on the 1″ model (GEDTM30, not burned): a database summit there is
left as it is (an earlier, burned 1″ run measured it), no summit is added there, and a key col
there is written with the model as its source, noted as less precise.

Never degrade (as in `catchments_db.py`, plus):
- A summit is matched to a top at its height (EGM2008, within 1.5 m; 3 m where its datum is
  unknown) within 30 m, else within 600 m (it is moved onto it: list coordinates can be that far off), else to the nearest top within
  30 m. A height off by more than BIG is for review, and its key col and parent stay: the point may
  be on the wrong top; unless it is a model-era height (OSM, Wikidata, a 1″ model) within 100 m of the
  top (by any amount; BIG_MODEL caps it if set): then it is moved onto the top, the old height in a note. Two database summits on one top are for review, both left as they are.
- Key cols and parents change only on settled tops (ground inside the data) and where they came
  from the lidar, Freemap measurements, a guess, Wikipedia or nowhere; where they came from a
  computed list (Peaklist, FABDEM), also when the prominence moves by no more than LIST_DP.
  A parent changes only where the run proves it (`parent_proven`: no data beyond can change it);
  otherwise the database's stays.
- Points measured on DMR 5.0's own grid keep their heights (the joint grid is resampled), unless a
  relink moves them; a key col within FLAT of the run's height is the same saddle.
- BORDER_ONLY=sk: what the data beyond the border changes, nothing else. A Slovak summit is
  relinked only where its key col or parent, the database's or the run's, lies outside Slovakia;
  points are re-measured only as those relinks move them. Slovakia was measured on DMR 5.0's own
  grid already; the rest of the differences (resampling, mostly centimetres) is listed, not applied.
- New summits: settled, P >= P_MIN, no needles (key col within 10 m), none within 300 m of a named
  database summit, none within 1.5 km of a database summit at its height (within 3 m: the same peak,
  misplaced); never as a parent either; OSM names where an extract is at hand (Slovakia), else unnamed.
"""
import collections
import json
import math
import os
import re

from django.contrib.gis.geos import Point
from django.contrib.gis.measure import D as Dm
from pyproj import Transformer
from pyproj.exceptions import ProjError

from mountains.models import Col, NamedPoint, Summit
import sys
sys.path.insert(0, os.path.join(os.getcwd(), 'lidar'))   # run from the repo root, through manage.py shell
from data import path  # noqa: E402

D = os.environ['OUT']
os.makedirs(D, exist_ok=True)
COUNTRIES = os.environ['COUNTRIES'].split(',')
NEW = os.environ.get('NEW', os.environ['COUNTRIES']).split(',')
SAME, FAR, FAR_LEVEL = 30, 300, 600
TWIN = 1500                 # m: a new top this near a database summit of its height is that summit, misplaced
P_MIN = float(os.environ.get('P_MIN', 30))
# Lower in the mountains and where OSM names the top (the user, 2026-11-29): P_LOW from LOW_ABOVE m (EGM2008) up, and
# a top an OpenStreetMap peak with a name stands on (within 60 m) at any height; P_MIN elsewhere (lowland mounds).
P_LOW = float(os.environ.get('P_LOW', P_MIN))
LOW_ABOVE = float(os.environ.get('LOW_ABOVE', 800))
NEEDLE = 10
BIG = float(os.environ.get('BIG', 5))
# tops of the lidar that are no ground (spikes, a bridge deck, noise over water), found by hand or by the
# footprint check: never added as summits. [{at: [lat, lon], m, why}]
NOT_SUMMITS = json.load(open(os.environ.get('NOT_SUMMITS', path('products', 'not-summits.json')))) \
    if os.path.exists(os.environ.get('NOT_SUMMITS', path('products', 'not-summits.json'))) else []
# Tops a listed spike would block that are ground after all (the user, 2026-12-09: "Needles out, slot tops and ordinary
# rocky tops in"): every run top beside an unfilled spike but a needle (within 2 m of its top at most 3 m², the ground
# 20 m lower 10 m out every way), measured on the 1 m lidar. The hand-listed entries still block.
ADMIT = {tuple(t) for t in json.load(open(os.environ['ADMIT']))} if os.environ.get('ADMIT') else set()


# The list on a 0.01° grid (about 1 km; every radius is at most 60 m): a top is checked against the entries of its own
# cell and the eight around it, not all of them (53705 entries against 1.6M tops was weeks of distances, 2026-12-15).
_NOT_GRID = collections.defaultdict(list)
for _n in NOT_SUMMITS:
    _NOT_GRID[(round(_n['at'][0], 2), round(_n['at'][1], 2))].append(_n)


def no_ground(top):
    if tuple(top) in ADMIT:
        return False
    la, lo = round(top[0], 2), round(top[1], 2)
    return any(dist(tuple(top), tuple(n['at'])) <= n['m']
               for dy in (-0.01, 0, 0.01) for dx in (-0.01, 0, 0.01)
               for n in _NOT_GRID.get((round(la + dy, 2), round(lo + dx, 2)), ()))
# A height from the 1″ model era (an OpenStreetMap or Wikidata `ele` burned in, or the model's own) on a point
# within 30 m of a lidar top is that top's height badly measured, not another top: moved onto it up to BIG_MODEL
# apart (a spoil heap's OSM height can be years old). Over 20 m apart it is marked W, as the review rule says.
MODEL_ERA = {'OpenStreetMap', 'Wikidata', 'GEDTM30 v1.2 (OpenGeoHub, CC BY 4.0)', 'FABDEM V1-2', 'Copernicus GLO-30'}
NEAR_MODEL = float(os.environ.get('NEAR_MODEL', 100))   # m: a model-era point this near a lidar top is that top (1″ cells, OSM offsets)
# MODEL_TRUTH=1: the run is the 1″ model, and it is authoritative over a region the database holds only from an
# earlier model (South America from Copernicus GLO-30, a surface model, redone on GEDTM30 on 2026-12-11): its tops are
# treated as a lidar run's (measured, new summits added), and the earlier model's prominences give way to it.
MODEL_TRUTH = bool(os.environ.get('MODEL_TRUTH'))
BIG_MODEL = float(os.environ.get('BIG_MODEL', 1e9))   # no cap: inside the lidar, the model decides nothing
LIST_DP = float(os.environ.get('LIST_DP', 30))
PROTECTED = {'Państwowy zasób geodezyjny i kartograficzny', 'Výskum a ochrana Malej Fatry 2017'}
JOINT = os.environ.get('JOINT', 'Joint lidar 1 m (DMR 5.0, DMR 5G, NMT, ALS-DGM, DGM1)')
MODEL_DATASET = 'GEDTM30 v1.2 (OpenGeoHub, CC BY 4.0)'
AUTO = {'DMR 5.0', 'manual measurement from Freemap Slovakia', 'guess', None, 'Wikipedia',
        'DMR 5.0 and NMT EVRF2007 (joint)', 'Joint lidar 1 m (DMR 5.0, DMR 5G, ALS-DGM)', JOINT,
        # computed from a terrain model by an earlier run: the joint 1 m run measures them better
        'DMR 5G (ČÚZK)', 'ALS-DGM (BEV)', 'NMT EVRF2007 (PL)', 'NMT KRON86 (older) (PL)', MODEL_DATASET}
if MODEL_TRUTH:
    AUTO |= {'Copernicus GLO-30', 'FABDEM V1-2'}
auto = lambda name: name in AUTO or bool(name and re.match(r'DGM1 .* \(DE\)$', name))
LISTS = {'Peaklist', 'FABDEM V1-2'}
NATIVE = {'DMR 5.0'}        # measured on the native grid: the joint grid (resampled to EPSG:3035) re-measures it worse
FLAT = 0.1                  # m: a col this close in height to the run's is the same saddle, wherever along it
BORDER_ONLY = os.environ.get('BORDER_ONLY')      # 'sk': only what data beyond Slovakia changes
#: the run's source label: the country whose data it is (the 1″ model's: from the borders)
COUNTRY = {'DMR 5.0 (SK)': 'sk', 'DMR 5G (CZ)': 'cz', 'ALS-DGM (AT)': 'at', 'NMT EVRF2007 (PL)': 'pl',
           'NMT KRON86 (PL)': 'pl', 'DGM1 (DE)': 'de', 'GEDTM30': None, 'FABDEM': None}
MODEL = {'GEDTM30', 'FABDEM'}
DATASET = {'DMR 5.0 (SK)': 'DMR 5.0', 'DMR 5G (CZ)': 'DMR 5G (ČÚZK)', 'ALS-DGM (AT)': 'ALS-DGM (BEV)',
           'NMT EVRF2007 (PL)': 'NMT EVRF2007 (PL)', 'NMT KRON86 (PL)': 'NMT KRON86 (older) (PL)',
           'GEDTM30': MODEL_DATASET}
LANG = {'sk': 'sk', 'cz': 'cs', 'at': 'de', 'pl': 'pl', 'de': 'de', 'fr': 'fr', 'it': 'it', 'si': 'sl', 'ch': 'de'}
LANG.update({c: 'es' for c in ('ar', 'cl', 'bo', 'pe', 'ec', 'co', 've', 'py', 'uy', 'pa', 'cr')})
LANG.update(br='pt', gy='en', sr='nl', fk='en')
# The Alpine sources (`joint.INDEXED`): each labelled as `joint.NAMES` has it, its points named after it.
import joint as _joint  # noqa: E402
for _k, _c in _joint.CODES.items():
    COUNTRY[_joint.NAMES[_c]] = _joint._sources.BY_KEY[_k]['country'].lower()
    DATASET[_joint.NAMES[_c]] = _joint.NAMES[_c]
AUTO |= {_joint.NAMES[_c] for _c in _joint.CODES.values()}
# Italy's lidar is in Italian orthometric heights (Genova 1942; ITALGEO2005 and South Tyrol's geoid realise it),
# which no free grid carries to EGM2008: its points keep their heights in it, as given (the user, 2026-11-29), and
# the database compares them unconverted (NamedPoint.height = altitude where the datum does not convert).
IT_DATUM = dict(code='IT-Genova1942', name='Italian orthometric heights (Genova 1942)', crs='EPSG:4258+5214',
                kind='orthometric', notes='Tide gauge of Genoa, 1942; ITALGEO2005 (Trentino) and the provincial '
                'geoid (South Tyrol) realise it. No free PROJ grid converts it: heights in it are compared as given.')
AS_GIVEN = {_joint.NAMES[_joint.CODES[k]] for k in _joint.INDEXED if not _joint.HEIGHTS[k]}

run = json.load(open(os.environ['RUN']))
# named peaks from OpenStreetMap (`osm_peaks.py`): Slovakia's, and those beside it in $TREELINE_DATA/osm
# named peaks from OpenStreetMap (`osm_peaks.py`): the planet's by default, cut to the run's box
PEAKS = os.environ.get('PEAKS', path('products', 'osm-planet-261116', 'peaks.json'))
_lat = [t['top'][0] for t in run['summits']] or [0]
_lon = [t['top'][1] for t in run['summits']] or [0]
_box = (min(_lat) - 0.1, max(_lat) + 0.1, min(_lon) - 0.1, max(_lon) + 0.1)
peaks = [p for f in PEAKS.split(',') if os.path.exists(f) for p in json.load(open(f)) if p['kind'] != 'saddle'
         and _box[0] <= p['lat'] <= _box[1] and _box[2] <= p['lon'] <= _box[3]]
to_bpv = Transformer.from_crs('EPSG:4326+3855', 'EPSG:4258+8357', always_xy=True, allow_ballpark=False)
to_evrf = Transformer.from_crs('EPSG:4326+3855', 'EPSG:4258+9651', always_xy=True, allow_ballpark=False)

# countries by OpenStreetMap's borders (a point within 100 m of a line is in both)
import borders as _borders  # noqa: E402
BORDERS = _borders.Borders()


def countries_at(lat, lon, data_country):
    """ The point's countries: the outlines that hold it, else the country whose data it stands on. """
    inside = BORDERS.countries(lat, lon)[0]
    return sorted(inside) if inside else ([data_country] if data_country else [])


def height(lat, lon, h, countries, source):
    """
    (altitude, datum) of an EGM2008 height `h`, as the user chose (CLAUDE.md, the datums): Bpv in
    Slovakia and Czechia and on their borders, PL-EVRF2007 on the Polish data, else EGM2008.
    (None, None) where the national grid does not reach.
    """
    if source in AS_GIVEN:          # Italy's: the flood took them as given, and so they stay
        return round(h, 2), IT_DATUM['code']
    try:
        if {'sk', 'cz'} & set(countries):
            return round(to_bpv.transform(lon, lat, h, errcheck=True)[2], 2), 'Bpv'
        if COUNTRY.get(source) == 'pl':
            return round(to_evrf.transform(lon, lat, h, errcheck=True)[2], 2), 'PL-EVRF2007'
    except ProjError:               # outside the national grids (data reaching beyond the border): as measured, EGM2008
        pass
    return round(h, 2), 'EGM2008'


_de = None


def dataset(source, lat, lon):
    """ The database's source name for a point on `source`: per German state, by the tile under it. """
    global _de
    if source != 'DGM1 (DE)':
        return DATASET[source]
    if _de is None:
        import joint
        import sources as _sources
        _de = (joint.de_tiles(), {_sources.folder(x): x for x in _sources.SOURCES if x['key'].startswith('DE-')},
               Transformer.from_crs('EPSG:4326', 'EPSG:3035', always_xy=True))
    cells, by_dir, to3035 = _de
    x, y = to3035.transform(lon, lat)
    for x0, y0, x1, y1, f in cells.get((int(x // 10000), int(y // 10000)), ()):
        if x0 <= x <= x1 and y0 <= y <= y1:
            for d, src_ in by_dir.items():
                if f.startswith(d + os.sep):
                    return f'{src_["label"]} (DE)'
    return 'DGM1 (DE)'


def dist(a, b):
    k = math.cos(math.radians((a[0] + b[0]) / 2))
    return math.hypot((a[1] - b[1]) * 111320 * k, (a[0] - b[0]) * 110574)


class Near:
    """Points on a 0.01° grid, for those within a limit (at most about 700 m)."""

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


tops = run['summits']
# a run without the model (--sources without FABDEM) has cells of no data: a top or key col on one stands at the
# edge of the data (always a border top), and nothing is measured there
nodata = [t for t in tops if 'no data' in (t['source'], t.get('col_source'))]
if nodata:
    print(f'  {len(nodata)} tops left out: their top or key col on no data (the edge of the data)')
    tops = [t for t in tops if 'no data' not in (t['source'], t.get('col_source'))]
# Beyond the band, the global model (the user, 2026-12-08: "correct on the boundaries as far as the global model
# allows"): a lidar top whose ground reaches the edge of the run's data (border) takes its key col and parent from a
# 1" GEDTM30 run over a wider box (WORLD=: catchments.py world), where that run settles it: the model's top within
# 300 m at a like prominence (a factor 2). Its parent is the run's top standing there, else the database's summit
# there; the col is the model's, noted as less precise.
WORLD = os.environ.get('WORLD')
world_parent_db = {}        # run top -> the database summit the model's parent is, where the run has no top there
if WORLD:
    wall = json.load(open(WORLD))['summits']
    wby = {tuple(w['top']): w for w in wall}
    wtops = [w for w in wall if not w['border'] and 'col' in w]
    w_near = Near(wtops, lambda w: w['top'])
    by_pos0 = {tuple(t['top']): t for t in tops}
    run_near = Near(tops, lambda t: t['top'])
    from mountains.models import Summit as _S
    _db = list(_S.objects.select_related('point'))
    _db_near = Near(_db, lambda s: (s.point.location.y, s.point.location.x))
    settled_by_model = 0
    for t in tops:
        if not t['border'] or t['source'] in MODEL:
            continue
        w = next((w for w in w_near.all(tuple(t['top']), 300)
                  if abs(math.log((w['prom'] + 20) / (t['prom'] + 20))) <= math.log(2)), None)
        if w is None or w['col_h'] >= t['h']:
            continue
        # Its parent: up the model's line chain (which way the ground rises), the first top higher and more prominent,
        # each judged by the run's (lidar) height and prominence where the run has it, the model's only where not. The
        # model's own parent judged by the model's prominences: it reads sharp summits low and passes them over
        # (2026-12-15: Sněžka under Hoher Riffler, Parseierspitze 85 m low on the model).
        par, p_new, q, steps = None, t['h'] - w['col_h'], w.get('line'), 0
        while q and steps < 1000:
            steps += 1
            wq = wby.get(tuple(q))
            if wq is None:
                break
            r = next((r for r in run_near.all(tuple(q), 300) if abs(r['h'] - wq['h']) < 150), None)
            qh, qp = (r['h'], r['prom']) if r is not None else (wq['h'], wq['prom'])
            if qh > t['h'] and qp is not None and qp > p_new:
                if r is not None:
                    par = r['top']
                else:
                    d = next((d for d in _db_near.all(tuple(q), 300)), None)
                    if d is not None:
                        world_parent_db[tuple(t['top'])] = d
                break
            q = wq.get('line')
        t.update(col=w['col'], col_h=w['col_h'], col_source='GEDTM30', border=False, parent_proven=True,
                 model_settled=True, prom=round(t['h'] - w['col_h'], 2))
        if par is not None:
            t['parent'] = par
        else:
            t.pop('parent', None)
        settled_by_model += 1
    print(f'  {settled_by_model} border tops settled by the 1" model (WORLD)')
unconverted = 0
for t in tops:
    t['model'] = t['source'] in MODEL and not MODEL_TRUTH
    t['countries'] = countries_at(*t['top'], COUNTRY[t['source']])
    t['country'] = COUNTRY[t['source']] or (t['countries'][0] if t['countries'] else None)
    t['dataset'] = dataset(t['source'], *t['top'])
    t['alt'], t['datum'] = height(*t['top'], t['h'], t['countries'], t['source'])
    if 'col' in t:
        t['col_countries'] = countries_at(*t['col'], COUNTRY[t['col_source']])
        t['col_country'] = COUNTRY[t['col_source']] or (t['col_countries'][0] if t['col_countries'] else None)
        t['col_dataset'] = dataset(t['col_source'], *t['col'])
        t['col_alt'], t['col_datum'] = height(*t['col'], t['col_h'], t['col_countries'], t['col_source'])
        t['p'] = round(t['h'] - t['col_h'], 2)
    else:
        t['p'] = round(t['h'], 2)
    if t['alt'] is None or t.get('col_datum', 'x') is None:
        t['border'] = True                  # not to be written: outside its datum's grid
        unconverted += 1
by_pos = {tuple(t['top']): t for t in tops}
top_near = Near(tops, lambda t: t['top'])
peak_near = Near(peaks, lambda p: (p['lat'], p['lon']))
# Tops with their key col within NEEDLE that are real all the same: rock towers the user checked by hand (2026-12-09).
# No rule: a top beside a named tower is as often a sliver of cliff at its foot, the tower itself stripped from the
# ground model, and lower than the peak by tens of metres. [lat, lon, name]; a top within 5 m counts.
TOWERS = [
    (45.2478101, 6.7681966, 'Monolithe de Sardières'),
    (49.2459719, 19.021781, 'Veľká Sokolia veža'),
]


def tower(t):
    return any(dist(tuple(t['top']), (la, lo)) <= 5 for la, lo, _ in TOWERS)

summits = list(Summit.objects.with_prominence().select_related(
    'point__source', 'point__altitude_datum', 'key_col__point__source', 'key_col__point__altitude_datum',
    'prominence_parent__point', 'prominence_source').prefetch_related('point__countries'))
pos = lambda s: (s.point.location.y, s.point.location.x)
db_near = Near(summits, pos)
named_db = Near([s for s in summits if s.point.name], pos)
FAR_NAMED = float(os.environ.get('NEAR_NAMED', 300))
src = lambda p: p.source.name if p.source_id else None
egm = lambda p: p.altitude_egm2008 if p.altitude_egm2008 is not None else p.altitude

review = collections.defaultdict(list)
points, relinks, new = [], [], {}
islands, promoted = [], set()      # summits made their island's high point
swaps = []      # relinks whose 1 m col another summit holds: decided once every relink is known
link_colh = {}              # relinked summit pk -> its key col's EGM2008 height after the change


def label(s):
    return f'{s.point.name or "unnamed"} #{s.pk}'


def osm_peak(at):
    """ The OSM peak within 60 m whose name no database summit within 1 km bears already. """
    p = peak_near(at, 60)
    if not (p and p.get('name')):
        return None
    base = re.sub(r'\s*\(.*\)$', '', p['name'])
    if Summit.objects.filter(point__location__dwithin=(Point(at[1], at[0], srid=4326), Dm(m=1000)),
                             point__name__iregex=r'^' + re.escape(base) + r'( \(.*\))?$').exists():
        return None
    return p


def osm_name(at):
    p = osm_peak(at)
    return p['name'] if p else None


def osm_names(p, lang):
    """ Every name OSM gives the peak: `name` in the country's language, and each `name:xx`. """
    out = [dict(lang=lang, name=p['name'], local=True)]
    for lg, n in sorted((p.get('other_names') or {}).items()):
        if n and not any(x['lang'] == lg and x['name'] == n for x in out):
            out.append(dict(lang=lg, name=n, local=lg == lang))
    return out


fixed_h = {}                # point pk -> its EGM2008 height once the fixes are applied


def fix(point, lat, lon, alt, datum, src_name, h):
    fixed_h[point.pk] = h
    return dict(point=point.pk, name=point.name, lat=lat, lon=lon, altitude=alt, datum=datum, source=src_name)


def ensure(t, why):
    k = tuple(t['top'])
    if k in new:
        return new[k]['key']
    op = osm_peak(k)
    name = op['name'] if op else None
    c = t['country']
    entry = dict(key=f'joint:{k[0]},{k[1]}', lat=k[0], lon=k[1], name=name,
                 names=osm_names(op, LANG.get(c, 'en')) if op else [],
                 altitude=t['alt'], datum=t['datum'], source=t['dataset'], countries=t['countries'], prominence=t['p'],
                 parent=None, notes=[f'Found in the joint 1 m terrain ({t["dataset"]}; catchment flood), {why}.'])
    if 'col' in t:
        entry['col'] = dict(lat=t['col'][0], lon=t['col'][1], name=None, names=[], altitude=t['col_alt'],
                            datum=t['col_datum'], source=t['col_dataset'], countries=t['col_countries'],
                            notes=[] if t['col_source'] not in MODEL or MODEL_TRUTH else
                            [f'Beyond the lidar: on {MODEL_DATASET} (about 30 m), less precise.'])
    else:
        entry['island'] = True
    new[k] = entry
    entry['parent'] = parent_ref(t)
    if entry['parent'] is None and not t['border'] and 'col' in t:
        entry['parent'] = parent_ref(t, proven=False)
        if entry['parent'] is not None:
            entry['notes'].append('Its prominence parent is the one the 1 m data shows, not yet proven: the way to it '
                                  'crosses a top at the edge of the data.')
            review['parent not proven (the walk crosses the edge of the data): given, as no parent is worse'].append(
                dict(at=list(k), p=t['p'], parent=entry['parent']))
    return entry['key']


def twin(t):
    """ A database summit within TWIN at `t`'s height, matched to no top of its own. """
    from django.db.models import Q
    here = Point(t['top'][1], t['top'][0], srid=4326)
    c = Summit.objects.filter(point__location__dwithin=(here, Dm(m=TWIN))).filter(
        Q(point__altitude_egm2008__range=(t['h'] - 3, t['h'] + 3)) |
        Q(point__altitude_egm2008__isnull=True, point__altitude__range=(t['h'] - 3, t['h'] + 3))).select_related('point')
    return next((s for s in c if s.pk not in matched), None)


def parent_ref(t, proven=True, child=None):
    """
    The run's parent of `t`: an existing summit, or a new one; None if there is none to give. Only a
    proven one (`parent_proven`: no data beyond can change it) by default; `proven=False` also the
    parent the data shows where its walk crosses a top at the edge of the data, for a settled top
    the database has no parent for: a summit with a key col and no parent is admissible only at the
    border (the user, 2026-11-26), and those are listed for review.
    """
    if tuple(t['top']) in world_parent_db and 'parent' not in t:
        d = world_parent_db[tuple(t['top'])]
        return dict(pk=d.pk, name=d.point.name)
    if 'parent' not in t or (proven and not t['parent_proven']):
        return None
    k = tuple(t['parent'])
    pt = by_pos[k]
    # A summit matched to another top of the run is that top's, not this one's, wherever it stands now (a misplaced
    # one can stand on its own parent's top: it was given itself as its parent, 2026-12-09).
    free = lambda x: x is not None and (PAIRS is None or x.pk not in matched)
    s = claimed[k][0] if len(claimed.get(k, [])) == 1 else next((x for x in db_near.all(k, SAME) if free(x)), None)
    if s is not None and child is not None and s.pk == child:
        return parent_ref(pt, proven, child)        # the child itself (it claims that top too): the next one up
    if s:
        return dict(pk=s.pk, name=s.point.name)
    # the database's summit for that top where it stands off it: a named one near, or one of its height
    # (the same peak, misplaced; matched to no top of its own)
    s = twin(pt) or named_db(k, FAR_NAMED)
    s = s if free(s) and (child is None or s.pk != child) else None
    if s is not None and egm(s.point) > t['h']:         # higher than the child, as a parent must be
        return dict(pk=s.pk, name=s.point.name)
    no_ground_ = no_ground(pt['top'])
    if not (pt['model'] or s is not None or no_ground_ or ('col' in pt and dist(pt['top'], pt['col']) < NEEDLE and not tower(pt))):
        return dict(new=ensure(pt, 'the parent of a summit there'))
    # No new summit beyond the lidar, nor where the database may hold it: the next one up the run's chain,
    # higher and more prominent still, rather than none (a summit lacks a parent only at the border).
    up = parent_ref(pt, proven, child)
    if up is not None:
        review['parent: the next one up (the run\'s own could not be placed)'].append(
            dict(at=t['top'], p=t['p'], skipped=pt['top'], parent=up.get('name') or up.get('new')))
    return up


if BORDER_ONLY:
    from django.contrib.gis.geos import GEOSGeometry
    home = GEOSGeometry(open(os.path.expanduser(f'~/.cache/treeline/lidar/osm/{ {"sk": "slovakia"}[BORDER_ONLY] }.wkt')).read(), srid=4326)
    inside = home.prepared


def crosses(s, t, kc, pr):
    out = lambda lat, lon: not inside.contains(Point(lon, lat, srid=4326))
    at = [t['col']] + ([t['parent']] if 'parent' in t and pr and pr.get('pk') != s.prominence_parent_id else [])
    at += [(kc.location.y, kc.location.x)] if kc else []
    at += [pos(s.prominence_parent)] if s.prominence_parent_id else []
    return any(out(*a) for a in at)


SKIP = set(filter(None, os.environ.get('SKIP', '').split(',')))     # countries another changeset checks
checked = [s for s in summits if any(c.code in COUNTRIES for c in s.point.countries.all())
           and not any(c.code in SKIP for c in s.point.countries.all())]
# BOX=S,N,W,E: only the summits inside it (French Guiana's are 'fr', and so are France's)
BOX = [float(v) for v in os.environ['BOX'].split(',')] if os.environ.get('BOX') else None
if BOX:
    checked = [s for s in checked if BOX[0] <= s.point.location.y <= BOX[1] and BOX[2] <= s.point.location.x <= BOX[3]]
# The override (the user, 2026-12-08: "All seem to be artifacts of the old run. Override."): on lidar ground the run's
# heights, positions, key cols and parents win over the old (GEDTM30-era) ones, also over lists' and models'
# prominences; the R flag and the PROTECTED surveys still stand, and hand-entered prominences go to review.
PAIRS = os.environ.get('PAIRS')
OVERRIDE = bool(os.environ.get('OVERRIDE'))
NO_TOP = os.environ.get('NO_TOP')
OVERRIDABLE = LISTS | {'Copernicus GLO-30'}
STANDS_FOR = 2500           # m: the lidar top a misplaced old point stands for, at a like prominence (a factor 2)
merges, minors = [], []


def like(a, b):
    return abs(math.log((a + 20) / (b + 20))) <= math.log(2)


def base_name(n):
    return re.sub(r' \(\d+\)$', '', n) if n else n


def no_top_plan(checked, pmap):
    """
    The database summits with no run top (no_top.py, NO_TOP): pairs added to `pmap` (a run top nearby; a free top a
    misplaced point stands for), `minors` (a real top under the threshold: its measured key col and parent) and
    `merges` (an old point whose lidar top another summit holds: unnamed, merged into it; named, as OpenStreetMap
    places the name). The rest is for review. A real summit is never lost: when in doubt, kept.
    """
    if not NO_TOP:
        return
    by = {s.pk: s for s in checked}
    held = {k: pk for pk, k in pmap.items()}
    lidar_top = lambda t: not t['model'] and not t['border']
    for x in json.load(open(NO_TOP)):
        s = by.get(x['pk'])
        if s is None or not x.get('in'):
            continue
        if x['kind'] == 'run_top_near' and tuple(x['top']) in by_pos and tuple(x['top']) not in held:
            pmap[s.pk] = held_k = tuple(x['top'])
            held[held_k] = s.pk
            review['override: onto the run top within 150 m (its height changed)'].append(dict(summit=label(s), m=x['top_m']))
            continue
        if x['kind'] == 'minor' and abs(x['db_h'] - x['top_h']) <= 5:
            minors.append((s, x))
            continue
        if x['kind'] not in ('minor', 'slope'):
            review['override: no top, unresolved (left as it is)'].append(dict(summit=label(s), why=x.get('why')))
            continue
        # misplaced: the lidar top it stands for, free first
        p = s.prominence
        cands = sorted((dist(x['at'], t['top']), t) for t in top_near.all(tuple(x['at']), STANDS_FOR)
                       if lidar_top(t) and p and like(t['p'], p))
        free = [(d, t) for d, t in cands if tuple(t['top']) not in held]
        if free:
            d, t = free[0]
            pmap[s.pk] = k = tuple(t['top'])
            held[k] = s.pk
            review['override: misplaced, onto the free lidar top it stands for'].append(
                dict(summit=label(s), m=round(d), alt=s.point.altitude, lidar=t['alt'], p_db=round(p, 1), p_lidar=t['p']))
            continue
        if not cands:
            review['override: no lidar top of its prominence (left as it is)'].append(
                dict(summit=label(s), alt=s.point.altitude, p=round(p or 0, 1), source=src(s.point)))
            continue
        d, t = cands[0]
        holder = by.get(held[tuple(t['top'])])
        if holder is None or holder.pk == s.pk:
            review['override: misplaced, its top held outside the countries checked'].append(dict(summit=label(s)))
            continue
        what = dict(summit=label(s), alt=s.point.altitude, p=round(p or 0, 1), holder=label(holder), m=round(d))
        if not s.point.name:
            merges.append(dict(drop=s, keep=holder, why=f'an old point {round(d)} m off the lidar top {holder} holds'))
            review['override: unnamed duplicate merged into the summit holding its top'].append(what)
            continue
        osm = [q for q in peak_near.all(tuple(x['at']), 3000) if base_name(q.get('name')) == base_name(s.point.name)]
        if not osm:
            review['override: named duplicate, its name not in OpenStreetMap near it (left as it is)'].append(what)
            continue
        q = osm[0]
        if dist((q['lat'], q['lon']), t['top']) <= 100:
            if holder.point.name and base_name(holder.point.name) != base_name(s.point.name):
                review['override: named duplicate, OpenStreetMap puts its name on a top named otherwise (left)'].append(
                    dict(what, osm=[q['lat'], q['lon']]))
            else:
                merges.append(dict(drop=s, keep=holder, take_name=True,
                                   why=f'its name stands on the lidar top {holder} holds (OpenStreetMap)'))
                review['override: named duplicate merged, the name onto the lidar top (OpenStreetMap)'].append(what)
        else:
            review['override: named duplicate, OpenStreetMap puts the name on a top of its own (to measure)'].append(
                dict(what, osm=[q['lat'], q['lon']]))


claimed = collections.defaultdict(list)
pairs = []
if PAIRS:
    # joint_db.py's matching (one top to one summit, by distance, height and prominence as far as each source can be
    # off), plus the no-top step's (no_top.py): a run top nearby, or a free top a misplaced point stands for
    pmap = {int(k): tuple(v) for k, v in json.load(open(PAIRS)).items()}
    no_top = no_top_plan(checked, pmap)
    for s in sorted(checked, key=lambda s: -egm(s.point)):
        k = pmap.get(s.pk)
        if k is not None and k in by_pos:
            claimed[k].append(s)
            pairs.append((s, by_pos[k]))
# matching: a top at its height within 30 m, else within 300 m (moved), else the nearest within 30 m
for s in ([] if PAIRS else sorted(checked, key=lambda s: -egm(s.point))):
    h = egm(s.point)
    tol = 1.5 if s.point.altitude_egm2008 is not None else 3
    near = top_near.all(pos(s), FAR_LEVEL)
    level = [t for t in near if abs(t['h'] - h) <= tol]
    t = next((t for t in level if dist(pos(s), t['top']) <= SAME), None) or \
        next((t for t in level if tuple(t['top']) not in claimed), None) or \
        next((t for t in near if dist(pos(s), t['top']) <= SAME), None) or \
        (next((t for t in near if dist(pos(s), t['top']) <= NEAR_MODEL), None) if src(s.point) in MODEL_ERA else None)
    if t is None:
        far = near[0] if near else None
        review['no lidar top of P10 near it'].append(dict(
            summit=label(s), alt=s.point.altitude, prom=round(s.prominence or 0, 1), source=src(s.point),
            nearest=None if far is None else dict(at=far['top'], m=round(dist(pos(s), far['top'])), h=far['h'], p=far['p'])))
        continue
    claimed[tuple(t['top'])].append(s)
    pairs.append((s, t))
matched = {s.pk for s, _ in pairs}
twice = {k for k, ss in claimed.items() if len(ss) > 1}
for k in twice:
    review['several database summits on one lidar top (left as they are)'].append(
        dict(top=list(k), h=by_pos[k]['h'], p=by_pos[k]['p'], summits=[label(s) for s in claimed[k]]))

for s, t in pairs:
    if tuple(t['top']) in twice:
        continue
    if t['model']:          # beyond the lidar: the database's (a burned 1″ run's) stays
        review['on the 1″ model, beyond the lidar (left as it is)'].append(dict(summit=label(s), alt=s.point.altitude))
        continue
    d = dist(pos(s), t['top'])
    dh = t['h'] - egm(s.point)
    p = s.point
    if d > SAME:
        review['moved onto its top, more than 30 m (applied)'].append(dict(
            summit=label(s), m=round(d), alt=p.altitude, lidar=t['alt']))
    era = (OVERRIDE or src(p) in MODEL_ERA and d <= NEAR_MODEL) and abs(dh) <= BIG_MODEL and p.altitude_review != 'R'
    if abs(dh) > BIG and era:
        review['model-era height moved onto its lidar top (applied)'].append(dict(
            summit=label(s), alt=p.altitude, lidar=t['alt'], m=round(d, 1), source=src(p)))
    if abs(dh) > BIG and not era:
        review['height off by more than 5 m (left as it is)'].append(dict(
            summit=label(s), alt=p.altitude, lidar=t['alt'], m=round(d, 1), source=src(p),
            p_db=round(s.prominence or 0, 1), p_lidar=t['p']))
        continue
    if t['alt'] is not None and not BORDER_ONLY and src(p) not in PROTECTED and (src(p) not in NATIVE or d > SAME) and (d > SAME or abs(t['alt'] - p.altitude) >= 0.05 or
                                    (p.altitude_datum.code if p.altitude_datum_id else None) != t['datum']):
        f = fix(p, t['top'][0], t['top'][1], t['alt'], t['datum'], t['dataset'], t['h'])
        if era and abs(dh) > BIG:
            f['notes'] = [f'Re-measured on the lidar ({t["dataset"]}): {t["alt"]:.1f} m; it had {p.altitude:.1f} m from '
                          f'{src(p)} ({dh:+.1f} m against the lidar, EGM2008).']
            if abs(dh) > 20:
                f['altitude_review'] = 'W'
        points.append(f)
    if not t['border'] and 'col' not in t and not s.island_high_point:
        # the run's top of an island (no col: the sea): the database's high point of that island is another summit,
        # relinked under this one; this one is made the island's (2026-12-15: Navarino, Paget, Beaver Hill)
        psrc = s.prominence_source.name if s.prominence_source_id else None
        if auto(psrc) or (OVERRIDE and psrc in OVERRIDABLE):
            mv = next((f for f in reversed(points) if f.get('point') == p.pk), None)
            islands.append(dict(summit_at=[mv['lat'], mv['lon']] if mv and 'lat' in mv else list(pos(s)),
                                name=p.name))
            promoted.add(s.pk)
        else:
            review['island top in the run, key col set by hand (left as it is)'].append(dict(summit=label(s), source=psrc))
    if t['border'] or 'col' not in t:
        continue
    kc = s.key_col.point if s.key_col else None
    col_d = dist((kc.location.y, kc.location.x), t['col']) if kc else None
    pr = parent_ref(t, child=s.pk)
    if pr is None and s.prominence_parent_id:
        pr = dict(pk=s.prominence_parent_id, name=s.prominence_parent.point.name)
    elif pr is None:            # no parent in the database, none proven: the one the data shows
        pr = parent_ref(t, proven=False, child=s.pk)
        if pr is not None:
            review['parent not proven (the walk crosses the edge of the data): given, as no parent is worse'].append(
                dict(summit=label(s), parent=pr.get('name') or pr.get('new')))
    same_parent = (pr is None and not s.prominence_parent_id) or (
        pr is not None and pr.get('pk') == s.prominence_parent_id)
    col_dh = abs(egm(kc) - t['col_h']) if kc else 0
    same_col = col_d is not None and (col_d <= SAME or (col_dh <= FLAT and col_d <= FAR))
    kc_datum = kc.altitude_datum.code if kc and kc.altitude_datum_id else None
    col_update = kc is not None and src(kc) not in PROTECTED | NATIVE and (
        abs(kc.altitude - t['col_alt']) >= 0.05 or kc_datum != t['col_datum'])
    if col_update and col_dh > BIG and same_col and src(kc) not in MODEL_ERA and not OVERRIDE:   # a model's col: the lidar's wins
        review['key col height off by more than 5 m'].append(dict(
            summit=label(s), col=kc.name, col_db=kc.altitude, col_lidar=t['col_alt'], col_m=round(col_d),
            col_source=src(kc)))
        continue
    col_fix = lambda: fix(kc, t['col'][0], t['col'][1], t['col_alt'], t['col_datum'], t['col_dataset'], t['col_h'])
    if same_col and same_parent:
        if col_update and not BORDER_ONLY:
            points.append(col_fix())
        continue
    psrc = s.prominence_source.name if s.prominence_source_id else None
    what = dict(summit=label(s), p_db=round(s.prominence or 0, 1), p_lidar=t['p'],
                col_m=None if col_d is None else round(col_d), col_db=kc.altitude if kc else None, col_lidar=t['col_alt'],
                parent_db=s.prominence_parent and label(s.prominence_parent),
                parent_lidar=pr and (pr.get('name') or pr.get('new')), prominence_source=psrc)
    if BORDER_ONLY and not crosses(s, t, kc, pr):
        review['inland: differs from the database, not from data beyond the border (not applied)'].append(what)
        continue
    if not (auto(psrc) or (OVERRIDE and psrc in OVERRIDABLE) or (psrc in LISTS and abs(t['p'] - (s.prominence or 0)) <= LIST_DP)):
        review['key col or parent set by hand, or far from a list\'s'].append(what)
        continue
    taken = Col.objects.filter(point__location__dwithin=(Point(t['col'][1], t['col'][0], srid=4326), Dm(m=SAME)),
                               key_for__isnull=False).exclude(key_for=s).select_related('point__source', 'key_for__point').first()
    if taken:
        # held until every relink is known: free after all if that summit is relinked to another col (a swap)
        swaps.append(dict(s=s, t=t, pr=pr, what=what, col=taken))
        continue
    named_col = bool(kc and kc.name and not kc.name.startswith('unnamed'))
    move_old = kc is not None and src(kc) not in PROTECTED and (col_d <= 100 or (col_d <= 300 and not named_col))
    if same_col or move_old:
        key_col = dict(point=kc.pk, name=kc.name)
        if col_update or not same_col:
            points.append(col_fix())
    else:
        if named_col:
            review['named key col replaced, left in place'].append(dict(what, col=kc.name))
        key_col = dict(new=dict(lat=t['col'][0], lon=t['col'][1], altitude=t['col_alt'], datum=t['col_datum'],
                                source=t['col_dataset'], name=None, names=[], countries=t['col_countries']))
    link = dict(summit=s.pk, summit_name=s.point.name, key_col=key_col)
    link_colh[s.pk] = t['col_h']
    if pr is None:
        link['parent'] = None
    elif 'pk' in pr:
        link['parent'] = pr
    else:
        k = next(k for k, e in new.items() if e['key'] == pr['new'])
        link['parent_at'] = dict(lat=k[0], lon=k[1])
    relinks.append(link)

# The swaps (2026-12-09: Lagginhorn and Weissmies): a summit's 1 m key col is another's in the database, and that
# other one is relinked to a col of its own. The apply lets go of every col of a batch before it hands them out,
# so both go in together. A col still kept by its summit stays a review case.
moved_off = {l['summit']: l['key_col'].get('point') for l in relinks}
for w in swaps:
    s, t, pr, col = w['s'], w['t'], w['pr'], w['col']
    holder = col.key_for.pk
    if holder in promoted:          # made its island's high point: the sea is its key col, this one is free
        pass
    elif holder not in moved_off or moved_off[holder] == col.point_id:
        review['the 1 m key col is another summit\'s'].append(dict(w['what'], other=label(col.key_for)))
        continue
    if src(col.point) not in PROTECTED | NATIVE and col.point_id not in fixed_h:
        points.append(fix(col.point, t['col'][0], t['col'][1], t['col_alt'], t['col_datum'], t['col_dataset'], t['col_h']))
    link = dict(summit=s.pk, summit_name=s.point.name, key_col=dict(point=col.point_id, name=col.point.name))
    link_colh[s.pk] = t['col_h']
    if pr is None:
        link['parent'] = None
    elif 'pk' in pr:
        link['parent'] = pr
    else:
        k = next(k for k, e in new.items() if e['key'] == pr['new'])
        link['parent_at'] = dict(lat=k[0], lon=k[1])
    relinks.append(link)
    review['swap: the key col of a summit relinked elsewhere (applied)'].append(dict(w['what'], other=label(col.key_for)))

# The minor tops (no_top.py): a database summit on a real top under the run's threshold keeps its place and takes
# its measured key col and parent (Krepiec: its prominence had been its neighbour's).
for s, x in minors:
    psrc = s.prominence_source.name if s.prominence_source_id else None
    if not (auto(psrc) or (OVERRIDE and psrc in OVERRIDABLE)):
        review['override: minor top, prominence set by hand (left as it is)'].append(dict(summit=label(s), source=psrc))
        continue
    if not x.get('parent') or tuple(x['parent']) not in by_pos:
        review['override: minor top, no parent within 1.5 km (left as it is)'].append(dict(summit=label(s), p=x['prom']))
        continue
    pt = by_pos[tuple(x['parent'])]
    if pt['model']:
        continue
    lat, lon = x['top']
    cs = countries_at(lat, lon, COUNTRY.get(pt['source']))
    alt, datum = height(lat, lon, x['top_h'], cs, pt['source'])
    clat, clon = x['col']
    ccs = countries_at(clat, clon, COUNTRY.get(pt['source']))
    calt, cdatum = height(clat, clon, x['col_h'], ccs, pt['source'])
    if alt is None or calt is None:
        continue
    p = s.point
    if src(p) not in PROTECTED and src(p) not in NATIVE and p.altitude_review != 'R' and (
            x['top_m'] > 1 or abs(alt - p.altitude) >= 0.05):
        points.append(fix(p, lat, lon, alt, datum, dataset(pt['source'], lat, lon), x['top_h']))
    pr = parent_ref(dict(parent=x['parent'], parent_proven=True, h=x['top_h'], top=x['top'], p=x['prom']), child=s.pk)
    if pr is None:
        review['override: minor top, its parent could not be placed (left as it is)'].append(dict(summit=label(s)))
        continue
    link = dict(summit=s.pk, summit_name=p.name, key_col=dict(new=dict(
        lat=clat, lon=clon, altitude=calt, datum=cdatum, source=dataset(pt['source'], clat, clon), name=None, names=[],
        countries=ccs)))
    link_colh[s.pk] = x['col_h']
    if 'pk' in pr:
        link['parent'] = pr
    else:
        k = next(k for k, e in new.items() if e['key'] == pr['new'])
        link['parent_at'] = dict(lat=k[0], lon=k[1])
    relinks.append(link)
    review['override: minor top, its measured key col and parent'].append(dict(
        summit=label(s), p_db=round(s.prominence or 0, 1), p_lidar=x['prom'], parent=pr.get('name') or pr.get('new')))


def p_min(t):
    if t['p'] >= P_MIN or t['p'] < P_LOW:
        return P_MIN if t['p'] < P_LOW else P_LOW
    if t['h'] >= LOW_ABOVE:
        return P_LOW
    p = peak_near(tuple(t['top']), 60)
    return P_LOW if p and p.get('name') else P_MIN


for t in sorted(tops, key=lambda t: -t['p']):
    if no_ground(t['top']):
        review['a top listed as no ground (not added)'].append(dict(top=t['top'], h=t['h'], p=t['p']))
        continue
    if t['p'] < p_min(t) or t['border'] or t['model'] or t['country'] not in NEW or \
            ('col' in t and dist(t['top'], t['col']) < NEEDLE and not tower(t)):
        continue
    if tuple(t['top']) in claimed or db_near(tuple(t['top']), SAME) is not None:
        continue
    named = named_db(tuple(t['top']), FAR_NAMED) if FAR_NAMED > 0 else None
    if PAIRS and named is not None and named.pk in matched:
        named = None        # that summit holds a top of its own (one top to one summit): this is another peak, added
    tw = twin(t)
    if tw:
        review['new top beside a database summit of its height (held: the same peak?)'].append(dict(
            at=t['top'], h=t['h'], p=t['p'], summit=label(tw), m=round(dist(t['top'], pos(tw)))))
        continue
    if named:
        review['new top near a named database summit (held)'].append(dict(
            at=t['top'], alt=t['alt'], p=t['p'], osm=osm_name(tuple(t['top'])), near=label(named),
            m=round(dist(t['top'], pos(named)))))
        continue
    ensure(t, f'P {t["p"]:.1f} m')


# Consistency: the state both changesets leave behind, checked whole. A relink or a new height can put
# a summit's parent below it (lower, or less prominent) while the summit itself is not relinked: it
# then hangs on the first one up its parent's chain that is higher and more prominent (the user's
# rule for parents). A line parent no longer above it is let go of; an isolation parent no longer above
# it is listed for the NHN climb (`isolation_run.py --reclimb --only @reclimb.txt`).
by_pk = {s.pk: s for s in summits}
new_key = {e['key']: k for k, e in new.items()}
link_of = {l['summit']: l for l in relinks}


def H(n):
    if n[0] == 'new':
        return by_pos[new_key[n[1]]]['h']
    s = by_pk[n[1]]
    return fixed_h.get(s.point_id, egm(s.point))


def P(n):
    if n[0] == 'new':
        return by_pos[new_key[n[1]]]['p']
    s = by_pk[n[1]]
    if s.pk in promoted:
        return H(n)
    if s.pk in link_colh:
        return H(n) - link_colh[s.pk]
    if s.key_col_id is None:
        return H(n) if s.island_high_point else None
    kc = s.key_col.point
    return H(n) - fixed_h.get(kc.pk, egm(kc))


def ref(par):
    return None if not par else ('new', par['new']) if 'new' in par else ('db', par['pk'])


def parent_of(n):
    if n[0] == 'new':
        return ref(new[new_key[n[1]]]['parent'])
    if n[1] in promoted:
        return None
    l = link_of.get(n[1])
    if l is None or ('parent' not in l and 'parent_at' not in l):      # a link that keeps the parent
        s = by_pk[n[1]]
        return ('db', s.prominence_parent_id) if s.prominence_parent_id else None
    if 'parent_at' in l:
        return ('new', new[(l['parent_at']['lat'], l['parent_at']['lon'])]['key'])
    return ref(l.get('parent'))


def name_of(n):
    return by_pk[n[1]].point.name if n[0] == 'db' else n[1]


def above(r, h, p):
    return H(r) > h and P(r) is not None and P(r) > p


def own_link(s):
    l = link_of.get(s.pk)
    if l is None:
        kc = s.key_col.point
        l = dict(summit=s.pk, summit_name=s.point.name, key_col=dict(point=kc.pk, name=kc.name))
        relinks.append(l)
        link_of[s.pk] = l
        link_colh[s.pk] = fixed_h.get(kc.pk, egm(kc))
    return l


held, moved_up, dropped_line, reclimb = set(), 0, 0, set()
for _ in range(20):
    changed = False
    nodes = [('db', s.pk) for s in summits] + [('new', e['key']) for e in new.values()]
    for n in nodes:
        q = parent_of(n)
        if q is None or (q[0] == 'db' and q[1] not in by_pk):
            continue
        h, p = H(n), P(n)
        if p is None or above(q, h, p):
            continue
        r, seen = q, set()
        while r is not None and r not in seen and not above(r, h, p):
            seen.add(r)
            r = parent_of(r)
        if r in seen:
            r = None
        if n[0] == 'db':
            s = by_pk[n[1]]
            psrc = s.prominence_source.name if s.prominence_source_id else None
            mine = s.pk in link_of or auto(psrc) or psrc in LISTS
        else:
            mine = True
        if r is None or not mine or (n[0] == 'db' and s.key_col_id is None and s.pk not in link_colh):
            if n not in held:
                held.add(n)
                review['a parent no longer above it, none found up its chain (left as it is)'].append(
                    dict(summit=label(s) if n[0] == 'db' else n[1], parent=name_of(q), h=round(h, 2), p=round(p, 2)))
            continue
        if n[0] == 'new':
            new[new_key[n[1]]]['parent'] = dict(pk=r[1], name=name_of(r)) if r[0] == 'db' else dict(new=r[1])
        else:
            l = own_link(s)
            l.pop('parent', None)
            l.pop('parent_at', None)
            if r[0] == 'db':
                l['parent'] = dict(pk=r[1], name=name_of(r))
            else:
                k = new_key[r[1]]
                l['parent_at'] = dict(lat=k[0], lon=k[1])
        review['parent moved up: its own parent fell below it'].append(
            dict(summit=label(s) if n[0] == 'db' else n[1], was=name_of(q), parent=name_of(r)))
        moved_up += 1
        changed = True
    if not changed:
        break
for s in summits:
    n = ('db', s.pk)
    if s.line_parent_id and s.line_parent_id in by_pk and H(('db', s.line_parent_id)) <= H(n):
        if s.key_col_id is not None or s.pk in link_colh:
            own_link(s)['line_parent'] = None
            dropped_line += 1
    if s.isolation_parent_id and s.isolation_parent_id in by_pk and H(('db', s.isolation_parent_id)) <= H(n):
        reclimb.add(s.pk)
open(os.path.join(D, 'reclimb.txt'), 'w').write(','.join(map(str, sorted(reclimb))))
print(f'  consistency: {moved_up} parents moved up, {len(held)} held, {dropped_line} line parents let go of, '
      f'{len(reclimb)} isolations to climb again (reclimb.txt)')

# Every reference by number carries where the object will stand when it is applied (`was`).
summit_point = {s.pk: s.point_id for s in summits}
refs = set(p['point'] for p in points)
refs |= {summit_point[l['summit']] for l in relinks}
refs |= {l['key_col']['point'] for l in relinks if 'point' in l['key_col']}
refs |= {summit_point[l['parent']['pk']] for l in relinks if l.get('parent')}
refs |= {summit_point[e['parent']['pk']] for e in new.values() if e['parent'] and 'pk' in e['parent']}
where = {p.pk: [round(p.location.y, 7), round(p.location.x, 7)] for p in NamedPoint.objects.filter(pk__in=refs)}
moved_to = {p['point']: [p['lat'], p['lon']] for p in points}
final = lambda pk: moved_to.get(pk, where[pk])
for p in points:
    p['was'] = where[p['point']]

# The duplicates (no_top.py): applied after the fixes, by position (ids differ between databases).
cur = {q.pk: [round(q.location.y, 7), round(q.location.x, 7)]
       for q in NamedPoint.objects.filter(pk__in=[m['drop'].point_id for m in merges] + [m['keep'].point_id for m in merges])}
merge_ops = []
for m in merges:
    op = dict(drop=dict(at=cur[m['drop'].point_id], name=m['drop'].point.name),
              keep=dict(at=moved_to.get(m['keep'].point_id, cur[m['keep'].point_id]), name=m['keep'].point.name),
              why=m['why'])
    if m.get('take_name') and not m['keep'].point.name:
        op['take_name'] = True
    merge_ops.append(op)
for l in relinks:
    l['summit_was'] = final(summit_point[l['summit']])
    if 'point' in l['key_col']:
        l['key_col']['was'] = final(l['key_col']['point'])
    if l.get('parent'):
        l['parent']['was'] = final(summit_point[l['parent']['pk']])
for e in new.values():
    if e['parent'] and 'pk' in e['parent']:
        e['parent']['was'] = final(summit_point[e['parent']['pk']])     # the points go in first (2026-12-09)

# A new summit exactly as high as its parent (a tie at the centimetre): the database wants the parent
# higher, and a summit left without one is worse than a tie broken the wrong way. 1 cm lower, said so.
# The parent's height as it will stand: re-measured by this changeset (the points go in first), else as it is.
# 2026-12-09: compared with the old height, a summit under a parent the lidar raised was pushed down to it.
remeasured = {x['point']: x['altitude'] for x in points}
alt_of = {s.pk: remeasured.get(s.point_id, s.point.altitude) for s in summits}
key_of = {x['key']: x for x in new.values()}
ties = 0
for e in sorted(new.values(), key=lambda e: -e['altitude']):     # parents first: a lowered one counts
    par = e['parent']
    if not par:
        continue
    pa = key_of[par['new']]['altitude'] if 'new' in par else alt_of[par['pk']]
    if e['altitude'] >= pa + 0.005:
        # above its parent, not a tie: that parent is wrong for it, and lowering the summit would be worse
        review['new summit above its parent (parent left out)'].append(dict(
            at=[e['lat'], e['lon']], h=e['altitude'], parent=par.get('name') or par.get('new') or par.get('pk'), parent_h=pa))
        e['parent'] = None
    elif e['altitude'] >= pa:
        e['notes'].append(f'As high as its parent to the centimetre ({e["altitude"]:.2f} m): put 1 cm lower to break the tie.')
        e['altitude'] = round(pa - 0.01, 2)
        ties += 1
print(f'  {ties} ties with the parent broken (1 cm lower)')

ordered = sorted(new.values(), key=lambda e: -e['prominence'])
meta = dict(sources=dict(lidar=JOINT, names='OpenStreetMap'))
if any(t['source'] in AS_GIVEN or t.get('col_source') in AS_GIVEN for t in tops):
    meta['reference'] = dict(datums=[IT_DATUM])
from name_fit import fit_summit  # noqa: E402
ordered = [fit_summit(x) for x in ordered]

# Languages the names come in that the database lacks (the user, 2026-12-09: "New languages should be added"),
# in the reference, created on apply. OpenStreetMap's codes: ISO 639-1, else 639-3. Flagged by where they are spoken.
LANGUAGES = {
    'fur': ('Furlan', 'Friulian', 'it'), 'lld': ('Ladin', 'Ladin', 'it'), 'gsw': ('Schwiizertüütsch', 'Swiss German', 'ch'),
    'mhn': ('Bersntolerisch', 'Mòcheno', 'it'), 'pfl': ('Pälzisch', 'Palatine German', 'de'),
    'wae': ('Walser', 'Walser German', 'ch'), 'pms': ('Piemontèis', 'Piedmontese', 'it'), 'lmo': ('Lombard', 'Lombard', 'it'),
    'lij': ('Ligure', 'Ligurian', 'it'), 'vec': ('Vèneto', 'Venetian', 'it'), 'frp': ('Arpetan', 'Franco-Provençal', 'fr'),
    'oc': ('Occitan', 'Occitan', 'fr'), 'co': ('Corsu', 'Corsican', 'fr'), 'br': ('Brezhoneg', 'Breton', 'fr'),
    'eu': ('Euskara', 'Basque', 'es'), 'ca': ('Català', 'Catalan', 'es'), 'bar': ('Boarisch', 'Bavarian', 'at'),
    'als': ('Alemannisch', 'Alemannic', 'ch'), 'hsb': ('Hornjoserbšćina', 'Upper Sorbian', 'de'),
    'dsb': ('Dolnoserbšćina', 'Lower Sorbian', 'de'), 'fy': ('Frysk', 'West Frisian', 'nl'), 'li': ('Limburgs', 'Limburgish', 'nl'),
    'lb': ('Lëtzebuergesch', 'Luxembourgish', 'lu'), 'csb': ('Kaszëbsczi', 'Kashubian', 'pl'), 'szl': ('Ślōnski', 'Silesian', 'pl'),
}
from core.models import Language  # noqa: E402
have = set(Language.objects.values_list('iso639_1', flat=True))
used = {n['lang'] for x in ordered for n in x.get('names', [])} - have
missing = sorted(c for c in used if c not in LANGUAGES)
if missing:
    print(f'  ! languages with no entry in LANGUAGES (their names are left out on apply): {missing}')
langs = [dict(iso639_1=c, name=LANGUAGES[c][0], english_name=LANGUAGES[c][1], country_code=LANGUAGES[c][2], priority=100)
         for c in sorted(used) if c in LANGUAGES]
if langs:
    meta.setdefault('reference', {})['languages'] = langs
    print(f'  {len(langs)} languages the database lacks, in the reference: {[l["iso639_1"] for l in langs]}')
json.dump(dict(meta, summits=ordered), open(os.path.join(D, 'changeset-summits.json'), 'w'), indent=1, ensure_ascii=False)
# Four files, applied in this order (2026-12-09): the points (the parents' new heights), the new summits (under
# them), the relinks (to new summits among others, by position), the merges.
json.dump(dict(meta, points=points), open(os.path.join(D, 'changeset-points.json'), 'w'), indent=1, ensure_ascii=False)
# Highest first: a summit hung under another is checked against that one's chain as it already stands changed,
# so a swap (Lagginhorn over Weissmies) is no cycle on the way (2026-12-09).
relinks.sort(key=lambda l: -H(('db', l['summit'])))
for l in relinks:
    if (l.get('parent') or {}).get('pk') == l['summit']:
        # a path still names the summit as its own parent: its parent is left as it is (no worse than before), listed
        review['relink naming the summit its own parent (parent left as it is)'].append(dict(summit=l['summit_name'] or l['summit']))
        print(f"  ! {l['summit_name'] or l['summit']} (#{l['summit']}) given itself as its parent: parent left as it is")
        l.pop('parent')
json.dump(dict(meta, islands=islands, relinks=relinks), open(os.path.join(D, 'changeset-relinks.json'), 'w'), indent=1, ensure_ascii=False)
print(f'  {len(islands)} summits made their island\'s high point')
json.dump(dict(meta, merges=merge_ops), open(os.path.join(D, 'changeset-merges.json'), 'w'), indent=1, ensure_ascii=False)
json.dump(review, open(os.path.join(D, 'review.json'), 'w'), indent=1, ensure_ascii=False)
print(f'{len(checked)} summits in {",".join(COUNTRIES)}; {len(points)} points re-measured; {len(relinks)} relinks; '
      f'{len(new)} new summits ({collections.Counter(e["countries"][0] for e in new.values())})')
print(f'  {unconverted} tops outside their datum grid, not written')
for k, v in review.items():
    print(f'  review: {k}: {len(v)}')
