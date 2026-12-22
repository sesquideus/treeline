"""
graph_db.py's rules on a few made-up tops:  uv run python -m unittest lidar/test_graph_db.py
"""
import os
import sys
import unittest

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import graph_db as G  # noqa: E402

D = 0.001       # about 111 m of latitude


def top(lat, lon, h, prom, region='lidar', col=None, parent=None, border=False, proven=True):
    t = dict(top=[lat, lon], h=h, prom=prom, region=region, border=border, parent_proven=proven)
    if col is not None:
        t.update(col=list(col), col_h=h - prom, col_region=region)
    if parent is not None:
        t['parent'] = list(parent)
    return t


def nhp_of(n, metres=None):
    m = np.full(n, 5000.0) if metres is None else np.asarray(metres, float)
    return dict(nhp_lat=np.full(n, 49.5), nhp_lon=np.full(n, 19.5), metres=m, status=np.zeros(n, np.int8))


class Thresholds(unittest.TestCase):
    def test_p10_in_the_lidar_gap_included_p100_elsewhere(self):
        tops = [top(49.0, 19.0, 2000, 3000, col=None),                                  # island high point
                top(49.1, 19.0, 500, 15, 'lidar', col=(49.1 + D, 19.0), parent=(49.0, 19.0)),
                top(49.2, 19.0, 500, 15, 'gap', col=(49.2 + D, 19.0), parent=(49.0, 19.0)),
                top(49.3, 19.0, 500, 99, 'model', col=(49.3 + D, 19.0), parent=(49.0, 19.0)),
                top(49.4, 19.0, 500, 100, 'model', col=(49.4 + D, 19.0), parent=(49.0, 19.0)),
                top(49.5, 19.0, 500, 9.9, 'lidar', col=(49.5 + D, 19.0), parent=(49.0, 19.0))]
        run = G.Run(tops)
        r = G.select(run, nhp_of(run.n))
        self.assertEqual(r['written'].tolist(), [True, True, True, False, True, False])
        self.assertEqual(G.counts(run, r)['islands'], 1)

    def test_outside_the_box_and_in_a_keep_box_not_written(self):
        tops = [top(49.0, 19.0, 2000, 3000), top(65.0, -15.0, 2000, 2000), top(60.0, -170.0, 1000, 1000)]
        run = G.Run(tops)
        r = G.select(run, nhp_of(3), keep=[(63, 67, -25, -13)])
        self.assertEqual(r['written'].tolist(), [True, False, False])


class Needles(unittest.TestCase):
    def test_a_needle_is_no_summit_and_never_a_parent(self):
        tops = [top(49.0, 19.0, 2000, 3000),
                top(49.1, 19.0, 1500, 800, col=(49.1 + 0.00005, 19.0), parent=(49.0, 19.0)),   # col 5.5 m away
                top(49.2, 19.0, 1000, 50, col=(49.2 + D, 19.0), parent=(49.1, 19.0))]
        run = G.Run(tops)
        r = G.select(run, nhp_of(3))
        self.assertTrue(r['needle'][1])
        self.assertEqual(r['written'].tolist(), [True, False, True])
        self.assertEqual(r['parent'][2], 0)             # past the needle, to the first written
        self.assertEqual(r['flag'][2], G.PROVEN)

    def test_the_rule_is_joint_changesets_own(self):
        self.assertEqual(G.NEEDLE, 10)
        self.assertTrue(any('Sokolia' in t[2] for t in G.TOWERS))

    def test_a_listed_tower_is_a_summit(self):
        la, lo, _ = G.TOWERS[0]
        run = G.Run([top(la, lo, 2000, 50, col=(la + 0.00003, lo), parent=None)])
        self.assertFalse(G.select(run, nhp_of(1))['needle'][0])


class Artifacts(unittest.TestCase):
    def test_nhp_under_three_tenths_of_the_prominence(self):
        tops = [top(49.0, 19.0, 2000, 3000),
                top(49.1, 19.0, 1500, 80, col=(49.1 + D, 19.0), parent=(49.0, 19.0)),
                top(49.2, 19.0, 1500, 200, col=(49.2 + D, 19.0), parent=(49.0, 19.0)),
                top(49.3, 19.0, 1000, 50, col=(49.3 + D, 19.0), parent=(49.1, 19.0)),
                top(49.4, 19.0, 1500, 200, col=(49.4 + D, 19.0), parent=(49.0, 19.0))]
        nhp = nhp_of(5, [np.nan, 23.0, 61.0, 1000.0, 59.0])
        nhp['status'][0] = 1                                           # none higher: no NHP, not an artifact
        run = G.Run(tops)
        r = G.select(run, nhp)
        self.assertEqual(r['artifact'].tolist(), [False, True, False, False, True])
        self.assertEqual(r['written'].tolist(), [True, True, True, True, True])   # listed, written: real points
        self.assertEqual(r['parent'][3], 1)
        self.assertFalse(r['nhp_ok'][0])

    def test_a_needle_is_not_listed_as_an_artifact(self):
        run = G.Run([top(49.0, 19.0, 2000, 3000),
                     top(49.1, 19.0, 1500, 200, col=(49.1 + 0.00002, 19.0), parent=(49.0, 19.0))])
        r = G.select(run, nhp_of(2, [np.nan, 1.0]))
        self.assertFalse(r['artifact'][1])


class Parents(unittest.TestCase):
    def chain(self, proven_mid=True, region_mid='model'):
        return [top(49.0, 19.0, 2000, 3000),
                top(49.1, 19.0, 1500, 60, region_mid, col=(49.1 + D, 19.0), parent=(49.0, 19.0), proven=proven_mid),
                top(49.2, 19.0, 1000, 20, col=(49.2 + D, 19.0), parent=(49.1, 19.0))]

    def test_walks_past_an_unwritten_top(self):
        run = G.Run(self.chain())
        r = G.select(run, nhp_of(3))
        self.assertFalse(r['written'][1])                              # a model top under P100
        self.assertEqual((r['parent'][2], r['flag'][2], r['skipped'][2]), (0, G.PROVEN, 1))
        self.assertEqual(G.counts(run, r)['parents_walked_past_unwritten'], 1)

    def test_not_proven_anywhere_on_the_way_is_cannot_tell(self):
        r = G.select(G.Run(self.chain(proven_mid=False)), nhp_of(3))
        self.assertEqual((r['parent'][2], r['flag'][2]), (-1, G.CANNOT_TELL))
        run = G.Run([top(49.0, 19.0, 2000, 3000), top(49.1, 19.0, 1500, 60, col=(49.1 + D, 19.0),
                                                      parent=(49.0, 19.0), proven=False)])
        r = G.select(run, nhp_of(2))
        self.assertEqual((r['parent'][1], r['flag'][1]), (-1, G.CANNOT_TELL))

    def test_through_a_top_outside_the_box_is_cannot_tell(self):
        tops = [top(65.0, -14.0, 2000, 3000),
                top(65.1, -14.5, 1500, 600, col=(65.1, -14.5 + D), parent=(65.0, -14.0)),
                top(49.0, 19.0, 1000, 500, col=(49.0 + D, 19.0), parent=(65.1, -14.5))]
        r = G.select(G.Run(tops), nhp_of(3), keep=[(63, 67, -25, -13)])
        self.assertEqual((r['parent'][2], r['flag'][2]), (-1, G.CANNOT_TELL))

    def test_island_high_point_has_none(self):
        r = G.select(G.Run([top(49.0, 19.0, 2000, 3000)]), nhp_of(1))
        self.assertEqual(r['flag'][0], G.NONE)

    def test_border_top_not_written(self):
        run = G.Run([top(49.0, 19.0, 2000, 3000),
                     top(49.1, 19.0, 1500, 600, col=(49.1 + D, 19.0), parent=(49.0, 19.0), border=True)])
        r = G.select(run, nhp_of(2))
        self.assertEqual(r['written'].tolist(), [True, False])
        self.assertEqual(G.counts(run, r)['border'], 1)


class Isolation(unittest.TestCase):
    def test_nhn_only_where_its_top_is_written(self):
        tops = [top(49.0, 19.0, 2000, 3000),
                top(49.1, 19.0, 1500, 60, 'model', col=(49.1 + D, 19.0), parent=(49.0, 19.0)),
                top(49.2, 19.0, 1000, 20, col=(49.2 + D, 19.0), parent=(49.0, 19.0)),
                top(49.3, 19.0, 900, 20, col=(49.3 + D, 19.0), parent=(49.0, 19.0))]
        nhp = nhp_of(4)
        nhp['status'][0] = 1
        nhn = dict(nhn=np.array([-1, 0, 1, 0]), status=np.array([1, 0, 0, 0], np.int8))
        run = G.Run(tops)
        r = G.select(run, nhp, nhn)
        self.assertEqual(r['iso'].tolist(), [-1, -1, -1, 0])
        c = G.counts(run, r)
        self.assertEqual((c['nhn_set'], c['nhn_top_not_written'], c['nhn_missing']), (1, 1, 1))

    def test_without_nhn(self):
        r = G.select(G.Run([top(49.0, 19.0, 2000, 3000)]), nhp_of(1))
        self.assertFalse(r['nhn_given'])
        self.assertEqual(r['iso'].tolist(), [-1])


class Matching(unittest.TestCase):
    def test_nearest_within_150_m_and_30_m_one_to_one(self):
        lat, lon, h = np.array([49.0, 49.0, 49.01]), np.array([19.0, 19.001, 19.0]), np.array([1000.0, 1000.0, 800.0])
        old = [('a', 49.0005, 19.0, 1010.0),          # 56 m from 0
               ('b', 49.0, 19.0002, 1000.0),          # 15 m from 0: nearer, takes it; a then 1 (82 m)
               ('c', 49.01, 19.0, 700.0),             # 100 m too low
               ('d', 49.02, 19.0, 800.0)]             # 1.1 km away
        m, um = G.match(old, lat, lon, h, G.NAME_M, G.NAME_DH)
        self.assertEqual(m, {'b': 0, 'a': 1})
        self.assertEqual([u[0] for u in um], ['c', 'd'])
        self.assertEqual(um[0][1], 2)                 # its nearest named in the list, for the review

    def test_river_col_tolerance(self):
        lat, lon, h = np.array([49.0]), np.array([19.0]), np.array([800.0])
        m, um = G.match([('near', 49.0025, 19.0, 790.0), ('far', 49.0, 19.005, 800.0)],
                        lat, lon, h, G.RIVER_M, G.RIVER_DH)
        self.assertEqual(m, {'near': 0})              # 276 m: within 300 m
        self.assertEqual([u[0] for u in um], ['far'])  # 365 m: kept as a plain col

    def test_taken_points_are_not_given_again(self):
        m, um = G.match([('x', 49.0, 19.0, 1000.0)], np.array([49.0]), np.array([19.0]), np.array([1000.0]),
                        150, 30, taken={0})
        self.assertEqual(m, {})


class Freemap(unittest.TestCase):
    def test_format(self):
        self.assertEqual(G.freemap(49.1234567, 19.7654321), 'https://www.freemap.sk/?map=17/49.12346/19.76543')


if __name__ == '__main__':
    unittest.main()


class SettledIslands(unittest.TestCase):
    """ A border high point is settled where its landmass lies inside the box, or stands ISLAND_MARGIN above all
    of its land beyond; the parents it kept unproven are proven again (catchments.walk_settled's rule). """

    def test_reprove_through_a_settled_top(self):
        import tempfile, os, json
        tops = [top(49.0, 19.0, 2000, 3000, border=True),
                top(49.1, 19.0, 1500, 600, col=(49.1 + D, 19.0), parent=(49.0, 19.0), proven=False)]
        run = G.Run(tops)
        d = tempfile.mkdtemp()
        # the walk's records: top gids sorted, the child's way on (far) is the high point's gid
        np.savez(os.path.join(d, 'run.npz'), top=np.array([10, 20]), col=np.array([-1, 5]),
                 hz=np.array([2000.0, 1500.0]), cz=np.array([np.nan, 900.0]), far=np.array([-1, 10]),
                 border=np.array([True, False]), weak=np.array([False, False]))
        settled = np.array([True, False])
        self.assertEqual(G.reprove(os.path.join(d, 'run.json'), run, settled).tolist(), [True, True])
        self.assertEqual(G.reprove(os.path.join(d, 'run.json'), run, np.array([False, False])).tolist(), [True, False])
        r = G.select(run, nhp_of(2), resolved=settled, proven=np.array([False, True]))
        self.assertEqual(r['written'].tolist(), [True, True])
        self.assertEqual((r['parent'][1], r['flag'][1]), (0, G.PROVEN))


class ViaTheModel(unittest.TestCase):
    """ A top under P100 in the lidar region whose walk crosses the model: parent cannot tell (its true parent may
    be a P30 the model's P100 graph lacks); a P100 keeps its proven parent there. """

    def records(self, d, far_mid):
        import os
        np.savez(os.path.join(d, 'run.npz'), top=np.array([10, 20, 30]), col=np.array([-1, 5, 6]),
                 hz=np.array([2000.0, 1500.0, 1000.0]), cz=np.array([np.nan, 1300.0, 960.0]),
                 far=np.array([-1, 10, far_mid]), border=np.zeros(3, bool), weak=np.zeros(3, bool))
        return os.path.join(d, 'run.json')

    def test_walk_across_the_model(self):
        import tempfile
        tops = [top(49.0, 19.0, 2000, 3000, 'model'),
                top(49.1, 19.0, 1500, 200, 'lidar', col=(49.1 + D, 19.0), parent=(49.0, 19.0)),
                top(49.2, 19.0, 1000, 40, 'lidar', col=(49.2 + D, 19.0), parent=(49.0, 19.0))]
        run = G.Run(tops)
        d = tempfile.mkdtemp()
        vm = G.model_walks(self.records(d, 10), run)              # the P40 walks straight to the model top
        self.assertEqual(vm.tolist(), [False, False, True])
        r = G.select(run, nhp_of(3), via_model=vm)
        self.assertEqual((r['parent'][1], r['flag'][1]), (0, G.PROVEN))          # the P200: proven
        self.assertEqual((r['parent'][2], r['flag'][2]), (-1, G.CANNOT_TELL))    # the P40: cannot tell
        vm = G.model_walks(self.records(d, 20), run)              # via the lidar P200 first: still in the lidar
        self.assertEqual(vm.tolist(), [False, False, False])
