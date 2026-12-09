"""
Names that fit the database (NamedPoint.name and PointName.name: 64 characters), 9 December. OpenStreetMap joins
several values with ';' (a peak and the weather station on it) and two languages with ' - ' or ' / ' (South
Tyrol, the French-Italian border); every language also comes separately, so where the joined name is too long
the main name keeps its first value, then its first language, and the per-language names lose nothing.
"""
import re

LIMIT = 64


def fit(name):
    if not name or len(name) <= LIMIT:
        return name
    name = name.split(';')[0].strip()
    if len(name) > LIMIT:
        name = re.split(r' - | / ', name)[0].strip()
    return name if len(name) <= LIMIT else None


def fit_summit(s):
    """A changeset summit's name fitted, its per-language names one value each (in place); a duplicate dropped."""
    if s.get('name'):
        s['name'] = fit(s['name'])
    if s.get('names'):
        seen, out = set(), []
        for n in s['names']:
            # one value each ('a;b' is two things: the peak and what stands on it); a joined name too long to fit
            # is dropped, not cut, as its first language would be filed under the wrong one
            v = n['name'].split(';')[0].strip()
            if len(v) > LIMIT:
                continue
            if (n['lang'], v) not in seen:
                seen.add((n['lang'], v))
                out.append({**n, 'name': v})
        s['names'] = out
    return s
