"""
The summit page's "slope to" and "horizon to" tables (`SummitRanking`), rebuilt from the data.

Which summits a summit's tables list depends on every summit there is, and ranking them live
measured all of them, twice, on every page view: a second or more each, which a crawler going
through every summit made into hours of database time. They are worked out here, for all
summits at once, by the branch and bound of `core.functions.parents` (~2 min at 240 000
summits), and stored.

Only explicitly: `manage.py refresh_rankings`, after an import or a batch of them, after edits,
and after `migrate` on a deploy, as for the map's zooms (`mountains.map_zooms`). Until then a
page lists the summits as last ranked, with their numbers measured as they stand; a summit
added since has no row, and its page ranks it live, the slow way.
"""
import io

from django.db import connection, transaction

from core.functions.parents import horizon_rankings, slope_rankings
from core.functions.progress import StageProgress
from mountains.models import Summit, SummitRanking

LOCK = 0x7452_524B          # pg advisory lock id: two rebuilds never run at once

#: How many summits each table ranks: the parent and the RANKED_MORE folded below it.
DEPTH = 26

TABLE = SummitRanking._meta.db_table


def rankings(progress: StageProgress | None = None) -> dict[int, tuple[list[int], list[int]]]:
    """{summit pk: ([pk by slope], [pk by horizon angle])} for every summit with a position."""
    say: StageProgress = progress or (lambda stage, done, total: None)
    rows = [(pk, loc.y, loc.x, alt) for pk, loc, alt in
            Summit.objects.filter(point__location__isnull=False)
            .values_list('pk', 'point__location', 'point__altitude')]
    slope = slope_rankings(rows, DEPTH, progress=lambda done, total: say('slope', done, total))
    horizon = horizon_rankings(rows, DEPTH, refraction=0.0,
                               progress=lambda done, total: say('horizon', done, total))
    return {pk: ([q for q, _ in slope.get(pk, ())], [q for q, _ in horizon.get(pk, ())])
            for pk, *_ in rows}


#: Rows per COPY: what the storing reports progress by.
BATCH = 20000


def refresh_rankings(progress: StageProgress | None = None) -> int:
    """
    Rebuild the whole table, in one transaction: a reader sees the old one until it commits.
    `progress(stage, done, total)`, if given, is told how the rankings ('slope', 'horizon') and
    the storing ('store') go.
    """
    say: StageProgress = progress or (lambda stage, done, total: None)
    computed = rankings(progress)
    rows = [(pk, slope, horizon) for pk, (slope, horizon) in computed.items()]
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute('SELECT pg_advisory_xact_lock(%s)', [LOCK])
        cursor.execute(f'DELETE FROM {TABLE}')
        say('store', 0, len(rows))
        for at in range(0, len(rows), BATCH):
            # COPY rather than INSERT: twelve million pks are spelled out as SQL far slower.
            text = ''.join(f'{pk}\t{{{",".join(map(str, slope))}}}\t{{{",".join(map(str, horizon))}}}\n'
                           for pk, slope, horizon in rows[at:at + BATCH])
            cursor.cursor.copy_expert(f'COPY {TABLE} (summit_id, slope, horizon) FROM STDIN',
                                      io.StringIO(text))
            say('store', min(at + BATCH, len(rows)), len(rows))
    return len(rows)
