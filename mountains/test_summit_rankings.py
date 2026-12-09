"""
The slope and horizon tables on a summit's page, read from `SummitRanking` (`mountains.rankings`)
rather than ranked live: the same summits, in the same order, as ordering every summit would give.
"""
import random
from typing import Any

from django.db.models import F
from django.test import TestCase

from mountains.models import Summit, SummitRanking
from mountains.rankings import DEPTH, refresh_rankings
from mountains.test_factories import make_summit
from mountains.views.cache import data_version
from mountains.views.summit.summit import MountainDetailView, parent_first


def live(summit: Summit, metric: str) -> list[Any]:
    """The values of a table's metric, ranked live over every summit: the page's old way."""
    view = MountainDetailView()
    view.object = summit
    ranked = view.ranked_against_this().order_by(F(metric).desc(nulls_last=True))
    parent = summit.slope_parent_id if metric == 'slope' else summit.horizon_parent_id
    return [getattr(row, metric) for row in parent_first(ranked, parent)]


class RankingTableTests(TestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        rnd = random.Random(1)
        # A range and, far from it, low hills: lower summits fill many of the tables.
        cls.summits = [make_summit(f'Peak {i}', rnd.uniform(500, 2600),
                                   49.2 + rnd.gauss(0, 0.2), 20.0 + rnd.gauss(0, 0.3))
                       for i in range(50)]
        cls.summits += [make_summit(f'Hill {i}', rnd.uniform(100, 400),
                                    47.5 + rnd.gauss(0, 1.0), 19.0 + rnd.gauss(0, 1.0))
                        for i in range(20)]

    def tables(self, summit: Summit) -> tuple[list[Summit], list[Summit]]:
        context = self.client.get(summit.get_absolute_url()).context
        return context['by_slope'], context['by_horizon']

    def test_the_stored_tables_are_the_live_ones(self) -> None:
        self.assertEqual(refresh_rankings(), len(self.summits))
        self.assertEqual(SummitRanking.objects.count(), len(self.summits))
        for summit in self.summits[::7] + self.summits[-3:]:
            with self.subTest(summit=summit.point.name):
                stored = SummitRanking.objects.get(summit=summit)
                self.assertEqual(len(stored.slope), DEPTH)
                self.assertNotIn(summit.pk, stored.slope + stored.horizon)
                by_slope, by_horizon = self.tables(summit)
                self.assertEqual([r.slope for r in by_slope], live(summit, 'slope'))
                self.assertEqual([r.hhp_angle for r in by_horizon], live(summit, 'hhp_angle'))

    def test_a_summit_not_ranked_yet_is_ranked_live(self) -> None:
        refresh_rankings()
        summit = self.summits[3]
        SummitRanking.objects.filter(summit=summit).delete()
        by_slope, by_horizon = self.tables(summit)
        self.assertEqual([r.slope for r in by_slope], live(summit, 'slope'))
        self.assertEqual([r.hhp_angle for r in by_horizon], live(summit, 'hhp_angle'))

    def test_a_summit_deleted_since_is_left_out(self) -> None:
        refresh_rankings()
        summit = self.summits[0]
        gone = SummitRanking.objects.get(summit=summit).slope[0]
        Summit.objects.filter(pk=gone).delete()
        by_slope, _ = self.tables(summit)
        self.assertNotIn(gone, [row.pk for row in by_slope])
        self.assertEqual(len(by_slope), DEPTH - 1)     # no parent: the 25 after it

    def test_rebuilding_is_not_an_edit(self) -> None:
        version = data_version()
        refresh_rankings()
        self.assertEqual(data_version(), version)

    def test_a_slope_parent_heads_its_table(self) -> None:
        refresh_rankings()
        summit = self.summits[5]
        stored = SummitRanking.objects.get(summit=summit).slope
        Summit.objects.filter(pk=summit.pk).update(slope_parent=stored[3])
        summit.refresh_from_db()
        by_slope, _ = self.tables(summit)
        self.assertTrue(by_slope[0].is_parent)
        self.assertEqual(by_slope[0].pk, stored[3])
        self.assertEqual([r.slope for r in by_slope], live(summit, 'slope'))


class LineageCycleTests(TestCase):
    def test_a_cycle_in_the_parents_still_renders(self) -> None:
        a = make_summit('A', 1000.0, 49.0, 20.0)
        b = make_summit('B', 1100.0, 49.0, 20.1, slope_parent=a, horizon_parent=a)
        Summit.objects.filter(pk=a.pk).update(slope_parent=b)
        self.assertEqual(self.client.get(a.get_absolute_url()).status_code, 200)
