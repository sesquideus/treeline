"""
Names (and heights) for the database's unnamed key cols from the named saddles of an OpenStreetMap
extract (`osm_peaks.py` output, kind 'saddle'), as a changeset for `apply_lidar_changeset`.

    COUNTRY=ua PEAKS=osm-peaks.json OUT=col-names.json [RADIUS=250] [AGREE=20] [KIND=summit] \
        uv run python manage.py shell < lidar/osm_col_names.py
    COUNTRY=all PEAKS=... OUT=... NAME_ONLY=1 uv run python manage.py shell < lidar/osm_col_names.py

COUNTRY=all: every unnamed key col in the database, each named in the language of its own country (`Language.country_code`,
or the `name:xx` the plain name repeats). NAME_ONLY=1 (2026-12-15, after every run left its new cols unnamed: 1298 of
413551 key cols had a name): the name alone, the height stays the terrain's (inside the lidar the lidar decides). A saddle
with a height names the col only if the two agree within MATCH_DH metres (30); one without, only within NO_ELE_RADIUS (100);
the rest go to OUT's -review.json.

KIND=summit does the same for the database's unnamed summits (the FABDEM world import left many); with COUNTRY=all NAME_ONLY=1
(2026-12-22, the graph rebuild's new tops had no names) every summit is paired with the OSM peaks within RADIUS, nearest
first, one to one, named summits included (they keep theirs, and the peak on them names no other)
from the named OSM peaks, RADIUS 150 by default; a name another point already holds is not taken
but listed (it may be a duplicate summit).

- A key col of COUNTRY takes the nearest named OSM saddle within RADIUS metres; a saddle names one
  col at most (the nearest). Named cols are left alone.
- Its name: the saddle's `name:xx` in the country's language, else `name`, as the col's name and a local PointName in the country's language,
  its `name:xx` tags as PointNames, all sourced to OpenStreetMap.
- Its height, by the altitude rule: where the saddle gives one within AGREE metres of the col's, the
  col takes it (source OpenStreetMap, altitude_review O); beyond AGREE it keeps its own and is marked
  W with a note giving both. A col a person marked R is never touched (`apply_lidar_changeset`).
"""
import json
import math
import os

from mountains.models import Col, NamedPoint, Summit

COUNTRY = os.environ['COUNTRY'].lower()
ALL = COUNTRY == 'all'
NAME_ONLY = bool(os.environ.get('NAME_ONLY'))
NAME_MAX = NamedPoint._meta.get_field('name').max_length    # 64
MATCH_DH = float(os.environ.get('MATCH_DH', 30))
NO_ELE_RADIUS = float(os.environ.get('NO_ELE_RADIUS', 100))
PEAKS = os.environ['PEAKS']
OUT = os.environ['OUT']
KIND = os.environ.get('KIND', 'col')
RADIUS = float(os.environ.get('RADIUS', 250 if KIND == 'col' else 150))
AGREE = float(os.environ.get('AGREE', 20))
LANG = {'ua': 'uk'}.get(COUNTRY, COUNTRY)
from core.models import Language  # noqa: E402
# each country's main language for its names (Language.country_code lists regional ones too, Friulian before Italian)
COUNTRY_LANG = dict(
    ad='ca', ae='ar', af='ps', al='sq', am='hy', ao='pt', ar='es', at='de', au='en', az='az', ba='bs', bd='bn', be='nl',
    bf='fr', bg='bg', bi='fr', bo='es', br='pt', bt='dz', bw='en', by='be', bz='en', ca='en', cd='fr', cf='fr', cg='fr',
    ch='de', ci='fr', cl='es', cm='fr', cn='zh', co='es', cr='es', cu='es', cv='pt', cy='el', cz='cs', de='de', dj='fr',
    dk='da', dm='en', do='es', dz='ar', ec='es', ee='et', eg='ar', er='ti', es='es', et='am', fi='fi', fj='en', fk='en',
    fm='en', fo='fo', fr='fr', ga='fr', gb='en', gd='en', ge='ka', gg='en', gh='en', gi='en', gl='kl', gn='fr', gq='es',
    gr='el', gs='en', gt='es', gy='en', hk='zh', hn='es', hr='hr', ht='fr', hu='hu', id='id', ie='en', il='he', im='en',
    in_='hi', iq='ar', ir='fa', is_='is', it='it', je='en', jm='en', jo='ar', jp='ja', ke='sw', kg='ky', kh='km', km='fr',
    kn='en', kp='ko', kr='ko', kz='kk', la='lo', lb='ar', lc='en', li='de', lk='si', lr='en', ls='en', lt='lt', lu='lb',
    lv='lv', ly='ar', ma='ar', mc='fr', md='ro', me='sr', mg='mg', mk='mk', ml='fr', mm='my', mn='mn', mp='en', ms='en',
    mt='mt', mu='en', mw='en', mx='es', my='ms', mz='pt', na='en', nc='fr', ne='fr', ng='en', ni='es', nl='nl', no='no',
    np='ne', nz='en', om='ar', pa='es', pe='es', pf='fr', pg='en', ph='tl', pk='ur', pl='pl', pr='es', pt='pt', py='es',
    ro='ro', rs='sr', ru='ru', rw='rw', sa='ar', sb='en', sc='en', sd='ar', se='sv', sh='en', si='sl', sk='sk', sl='en',
    sm='it', so='so', sr='nl', ss='en', st='pt', sv='es', sy='ar', td='fr', tf='fr', tg='fr', th='th', tj='tg', tl='pt',
    tm='tk', tn='ar', to='en', tr='tr', tt='en', tw='zh', tz='sw', ua='uk', ug='en', us='en', uy='es', uz='uz', vc='en',
    ve='es', vn='vi', vu='bi', ws='sm', xk='sq', ye='ar', za='en', zm='en', zw='en')
COUNTRY_LANG['in'], COUNTRY_LANG['is'] = COUNTRY_LANG.pop('in_'), COUNTRY_LANG.pop('is_')
KNOWN_LANG = set(Language.objects.values_list('iso639_1', flat=True))


# the word a pass's name is built on, where the countries of a col speak several (Switzerland; the Alpine borders):
# "Col de la Croix" on the Swiss side is French, not Switzerland's first language
PASS_WORDS = dict(
    fr=('col ', 'pas ', 'brèche', 'breche', 'fenêtre', 'fenetre', 'portette', 'collet', 'baisse', 'pas de', 'porte '),
    it=('passo', 'forcella', 'forcola', 'bocchetta', 'colle ', 'colletto', 'sella ', 'valico', 'giogo', 'forca ', 'forc.'),
    de=('joch', 'sattel', 'scharte', 'lücke', 'luecke', 'törl', 'toerl', 'furgg', 'furka', 'höhe', 'pass', 'eck', 'kreuz'),
    rm=('fuorcla', 'pass da', 'cuolm'),
    sl=('sedlo', 'preval', 'škrbina', 'vrata'), es=('collado', 'puerto', 'paso ', 'portillo', 'abra '),
    ca=('coll ', 'collada', 'port de'), pl=('przełęcz',), sk=('sedlo', 'priehyb'), cs=('sedlo',))
MULTI = dict(ch=('de', 'fr', 'it', 'rm'), it=('it', 'de', 'fr', 'sl'), be=('nl', 'fr', 'de'), es=('es', 'ca'),
             ad=('ca', 'es', 'fr'))


# OSM names that are no names: a generic word alone, "unnamed", or the European watershed's label on 49 saddles
GENERIC = {'sattel', 'paso', 'passo', 'sella', 'col', 'collado', 'el collado', 'törl', 'sedlo', 'przełęcz', 'pass', 'joch',
           'scharte', 'forcella', 'puerto', 'б/н', 'б/н.', 'безымянный', 'перевал', 'unnamed', 'no name', 'sin nombre', 's/n',
           # peaks (KIND=summit, 2026-12-22): survey labels and "peak" alone
           '삼각점', '三角点', '三等三角点', '二等三角点', '一等三角点', 'p.', 'p', 'i', 'trig', 'trig point', 'tp', 'vrh', 'vrch',
           'kóta', 'kota', 'peak', 'summit', 'gipfel', 'sommet', 'cima', 'вершина', 'высота', 'отм.'}


# OSM name:xx keys that are no language codes, or another language's: Ladin tagged as Ladino ('lad') or 'ldl'
LANG_FIX = {'lad': 'lld', 'ldl': 'lld', 'gr': 'el'}
NOT_LANG = {'alt', 'mht', 'en1', 'old', 'left', 'right', 'etymology', 'pronunciation'}


def no_name(name):
    n = name.casefold().strip()
    return n in GENERIC or 'wasserscheide' in n or 'watershed' in n


def lang_by_word(name, candidates):
    n = name.casefold() + ' '
    for lang in candidates:
        if any(n.startswith(w) or f' {w}' in n or (not w.endswith(' ') and w in n) for w in PASS_WORDS.get(lang, ())):
            return lang
    return None


def lang_of(saddle, point):
    """The language of a saddle's plain name: the name:xx it repeats, else a pass word in one of its countries'
    languages, else its col's country's (None if unknown)."""
    for k, v in (saddle.get('other_names') or {}).items():
        if v == saddle['name']:
            return k
    codes = [c.code.lower() for c in point.countries.all()]
    cands = [l for c in codes for l in MULTI.get(c, (COUNTRY_LANG.get(c),)) if l in KNOWN_LANG]
    if len(set(cands)) > 1:
        lang = lang_by_word(saddle['name'], list(dict.fromkeys(cands)))
        if lang:
            return lang
    for c in point.countries.all():
        lang = COUNTRY_LANG.get(c.code.lower())
        if lang in KNOWN_LANG:
            return lang
    return None


def ele(v):
    try:
        return float(str(v).replace(',', '.').split()[0].rstrip('m'))
    except (TypeError, ValueError, IndexError):
        return None


def metres(a, b):
    k = math.cos(math.radians((a[0] + b[0]) / 2))
    return math.hypot((a[0] - b[0]) * 111200, (a[1] - b[1]) * 111200 * k)


def summit_clash(s, h):
    """Why the summit cannot take height h without breaking an invariant, or None."""
    if s.key_col is not None and s.key_col.point.altitude >= h:
        return 'it would be no higher than its key col'
    new_p = h - s.key_col.point.altitude if s.key_col is not None else None
    par = s.prominence_parent
    if par is not None:
        if par.point.altitude <= h:
            return f'it would be as high as its parent {par.point}'
        pp = par.compute_prominence()
        if new_p is not None and pp is not None and pp <= new_p:
            return f'it would be as prominent as its parent {par.point}'
    for ch in s.prominence_children.select_related('point', 'key_col__point'):
        if ch.point.altitude >= h:
            return f'{ch.point} hanging from it would be as high'
        cp = ch.compute_prominence()
        if new_p is not None and cp is not None and cp >= new_p:
            return f'{ch.point} hanging from it would be as prominent'
    for rel in ('isolation_parent', 'slope_parent', 'horizon_parent'):
        if Summit.objects.filter(**{rel: s}, point__altitude__gte=h).exists():
            return f'a summit with it as {rel.replace("_", " ")} would be as high'
    ip = s.isolation_parent
    if ip is not None and ip.point.altitude <= h:
        return f'it would be as high as its isolation parent {ip.point}'
    return None


saddles = [p for p in json.load(open(PEAKS)) if p.get('kind') == ('saddle' if KIND == 'col' else 'peak') and p.get('name')]
grid = {}
for s in saddles:
    grid.setdefault((math.floor(s['lat'] * 50), math.floor(s['lon'] * 50)), []).append(s)

if KIND == 'col':
    cols = Col.objects.filter(key_for__isnull=False, point__name__isnull=True)
    if not ALL:
        cols = cols.filter(point__countries__code__iexact=COUNTRY)
    cols = list(cols.select_related('point', 'key_for__point').prefetch_related('point__countries'))
elif ALL:
    # every summit (1.8 M after the graph rebuild): plain rows; a named summit takes the OSM peak on it too, so that
    # peak never names an unnamed top beside it; objects only for the unnamed ones paired
    rows = Summit.objects.values_list('pk', 'point__name', 'point__location')
    near = []
    for pk, name, loc in rows.iterator(chunk_size=20000):
        if loc is None:
            continue
        gy, gx = math.floor(loc.y * 50), math.floor(loc.x * 50)
        for dy in (-1, 0, 1):
            for dx in (-1, 0, 1):
                for s in grid.get((gy + dy, gx + dx), []):
                    d = metres((loc.y, loc.x), (s['lat'], s['lon']))
                    if d <= RADIUS:
                        near.append((d, pk, name is not None, s))
    near.sort(key=lambda x: x[0])
    took_s, took_p, keep = set(), set(), []
    for d, pk, named, s in near:
        if pk in took_s or s['id'] in took_p:
            continue
        took_s.add(pk), took_p.add(s['id'])
        if not named:
            keep.append((d, pk, s))
    objs = {o.pk: o for o in Summit.objects.filter(pk__in=[k for _, k, _ in keep])
            .select_related('point').prefetch_related('point__countries')}
    cols = list(objs.values())
else:
    cols = list(Summit.objects.filter(point__countries__code__iexact=COUNTRY, point__name__isnull=True)
                .select_related('point', 'key_col__point', 'prominence_parent__point'))
pairs = []
if KIND == 'summit' and ALL:
    pairs = [(d, objs[pk], s) for d, pk, s in keep]
for c in ([] if KIND == 'summit' and ALL else cols):
    here = (c.point.location.y, c.point.location.x)
    gy, gx = math.floor(here[0] * 50), math.floor(here[1] * 50)
    for dy in (-1, 0, 1):
        for dx in (-1, 0, 1):
            for s in grid.get((gy + dy, gx + dx), []):
                d = metres(here, (s['lat'], s['lon']))
                if d <= RADIUS:
                    pairs.append((d, c, s))
pairs.sort(key=lambda x: x[0])
used_col, used_saddle = set(), set()
col_names, points, notes, taken, review = [], [], 0, [], []
for d, c, s in pairs:
    if c.pk in used_col or s['id'] in used_saddle:
        continue
    used_col.add(c.pk), used_saddle.add(s['id'])
    p = c.point
    label = str(c.key_for.point) if KIND == 'col' else str(p)
    if NAME_ONLY:
        h = ele(s.get('ele'))
        why = (f'heights {h:g} and {p.altitude:.1f} m differ by more than {MATCH_DH:g} m' if h is not None and abs(h - p.altitude) > MATCH_DH
               else f'no OSM height, {d:.0f} m away' if h is None and d > NO_ELE_RADIUS else None)
        lang = lang_of(s, p)
        if why is None and no_name(s['name']):
            why = 'a generic word or a label, not a name'
        if why is None and lang is None:
            why = 'the language of its name is unknown'
        if why:
            review.append(dict(col=p.pk, at=[p.location.y, p.location.x], alt=p.altitude, summit=label,
                               saddle=s['name'], saddle_at=[s['lat'], s['lon']], ele=s.get('ele'), m=round(d), why=why))
            continue
        other = {LANG_FIX.get(k, k): v for k, v in (s.get('other_names') or {}).items() if k not in NOT_LANG}
        name = s['name']
        if len(name) > NAME_MAX:          # "A - B - C" in three languages: the one in the col's language, if it fits
            name = other.get(LANG_FIX.get(lang, lang)) or ''
            if not name or len(name) > NAME_MAX:
                review.append(dict(col=p.pk, at=[p.location.y, p.location.x], alt=p.altitude, summit=label,
                                   saddle=s['name'], saddle_at=[s['lat'], s['lon']], ele=s.get('ele'), m=round(d),
                                   why=f'name longer than {NAME_MAX} characters'))
                continue
        col_names.append(dict(point=p.pk, was=[p.location.y, p.location.x], summit=label, name=name,
                              lang=lang, names=[dict(lang=k, name=v) for k, v in sorted(other.items()) if v and v != name and len(v) <= NAME_MAX],
                              source='OpenStreetMap'))
        continue
    summit = c.key_for if KIND == 'col' else c   # the summit whose prominence the height moves
    # the name in the country's language where OSM has it (Crimea's `name` is Russian, the Romanian
    # border's reads "Stogu / Стіг"), else `name`; the other `name:xx` tags as names of their own
    other = s.get('other_names') or {}
    primary = other.get(LANG) or s['name']
    names = [dict(lang=k, name=v) for k, v in sorted(other.items()) if v and v != primary and k != LANG]
    if KIND == 'summit':
        holder = NamedPoint.objects.filter(name=primary).first()
        if holder is not None:
            taken.append(dict(point=p.pk, was=[p.location.y, p.location.x], altitude=p.altitude, name=primary,
                              holder=holder.pk, holder_at=[holder.location.y, holder.location.x],
                              holder_altitude=holder.altitude))
            continue
    col_names.append(dict(point=p.pk, was=[p.location.y, p.location.x], summit=str(summit.point if summit else ''),
                          name=primary, lang=LANG, names=names, source='OpenStreetMap'))
    h = ele(s.get('ele'))
    if h is None:
        continue
    fix = dict(point=p.pk, name=None, was=[p.location.y, p.location.x])
    # the summit's prominence with the OSM height: it must stay below its parent's and above its
    # children's, or the prominence tree breaks (a parent must be more prominent than its children)
    clash = None
    if KIND == 'summit':
        clash = summit_clash(c, h)
    elif summit is not None:
        new_p = summit.point.altitude - h
        parent = summit.prominence_parent
        if parent is not None and parent.compute_prominence() is not None and parent.compute_prominence() <= new_p:
            clash = f'{summit.point} would be as prominent as its parent {parent.point}'
        lesser = [c for c in summit.prominence_children.select_related('point', 'key_col__point')
                  if c.compute_prominence() is not None and c.compute_prominence() >= new_p]
        if lesser:
            clash = f'{summit.point} (P{new_p:.0f}) would be less prominent than {len(lesser)} summit(s) hanging from it'
    if abs(h - p.altitude) <= AGREE and clash:
        fix.update(altitude_review='W', notes=[f'OpenStreetMap gives {s["name"]} {h:g} m, the model {p.altitude:.1f} m: '
                                               f'{abs(h - p.altitude):.1f} m apart. The OSM height is not taken: {clash}.'])
        notes += 1
    elif abs(h - p.altitude) <= AGREE:
        fix.update(altitude=round(h, 2), datum=None, source='OpenStreetMap', altitude_review='O')
    else:
        fix.update(altitude_review='W', notes=[f'OpenStreetMap gives {s["name"]} {h:g} m, the model {p.altitude:.1f} m: '
                                               f'{abs(h - p.altitude):.1f} m apart. Kept the model\'s height.'])
        notes += 1
    points.append(fix)
if review:
    json.dump(review, open(OUT.replace('.json', '-review.json'), 'w'), ensure_ascii=False, indent=1)
if taken:
    json.dump(taken, open(OUT.replace('.json', '-taken.json'), 'w'), ensure_ascii=False, indent=1)
json.dump(dict(sources=dict(lidar='GEDTM30 v1.2 (OpenGeoHub, CC BY 4.0)', names='OpenStreetMap'),
               points=points, col_names=col_names), open(OUT, 'w'), ensure_ascii=False, indent=1)
print(f'{len(cols)} unnamed key cols in {COUNTRY}, {len(saddles)} named OSM saddles: {len(col_names)} named, '
      f'{sum(1 for f in points if f.get("altitude") is not None)} heights from OSM (O), {notes} warnings (W), {len(taken)} names already taken, {len(review)} to review -> {OUT}')
