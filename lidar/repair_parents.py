"""
After a changeset (9 December): summits whose prominence parent is no longer higher and more prominent than they
are, as the integrity check reads them (point.height; prominence = height - key col height, an island high point's
its height), hang on the first summit up the old parent's chain that is both: the user's rule for parents, the one
joint_changesets.py applies to what it can see. Repeated until nothing moves; a summit with none up its chain is
listed and left as it is.

    uv run python manage.py shell < lidar/repair_parents.py
"""
from mountains.models import Summit

qs = Summit.objects.select_related('point', 'key_col__point')
by_pk = {s.pk: s for s in qs}


def height(s):
    return s.point.height if s.point is not None else None


def prom(s):
    h = height(s)
    if h is None:
        return None
    if s.island_high_point:
        return h
    if s.key_col is not None and s.key_col.point is not None and s.key_col.point.height is not None:
        return h - s.key_col.point.height
    return None


def above(q, h, p):
    hq, pq = height(q), prom(q)
    return hq is not None and pq is not None and hq > h and pq > p


moved, stuck = [], []
for _ in range(20):
    changed = False
    for s in by_pk.values():
        q = by_pk.get(s.prominence_parent_id)
        h, p = height(s), prom(s)
        if q is None or h is None or p is None or above(q, h, p):
            continue
        r, seen = q, {s.pk}
        while r is not None and r.pk not in seen and not above(r, h, p):
            seen.add(r.pk)
            r = by_pk.get(r.prominence_parent_id)
        if r is None or r.pk in seen:
            if s.pk not in {x[0] for x in stuck}:
                stuck.append((s.pk, s.point.name, q.point.name))
            continue
        s.prominence_parent = r
        s.full_clean()
        s.save(update_fields=['prominence_parent'])
        moved.append((s.point.name or f'#{s.pk}', q.point.name or f'#{q.pk}', r.point.name or f'#{r.pk}'))
        changed = True
    if not changed:
        break

print(f'{len(moved)} summits moved up their parent chain, {len(stuck)} with none above them up it (left as they are)')
for m in moved:
    print(f'  {m[0]}: {m[1]} -> {m[2]}')
for s in stuck:
    print(f'  ! {s[1] or "#" + str(s[0])}: under {s[2]}, nothing higher and more prominent up its chain')
