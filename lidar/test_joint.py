"""
`joint.py`'s reader bookkeeping: which sources it takes in what order, how it finds indexed files, the heights
it takes as given, and what keys a stored tile (a new source or grid must not re-key the tiles it does not reach).

    uv run --group lidar python -m unittest lidar/test_joint.py
"""
import os
import sys
import unittest

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import joint  # noqa: E402


class OrderTests(unittest.TestCase):
    def test_every_source_read_once_with_its_own_code_and_name(self):
        codes = [c for c, _, _ in joint.ORDER]
        keys = [k for _, k, _ in joint.ORDER]
        self.assertEqual(len(codes), len(set(codes)))
        self.assertEqual(sorted(keys), sorted(joint.ALL_SOURCES))
        for c in codes:
            self.assertIn(c, joint.NAMES)
        self.assertEqual(len(set(joint.NAMES.values())), len(joint.NAMES))

    def test_the_model_comes_last_and_the_alps_after_germany_finest_first(self):
        keys = [k for _, k, _ in joint.ORDER]
        self.assertEqual(keys[-1], 'FABDEM')
        alps = keys[keys.index('DE') + 1:-1]
        self.assertEqual(tuple(alps), joint.INDEXED)
        res = [joint._sources.BY_KEY[k]['res'] for k in alps]
        self.assertEqual(res, sorted(res))

    def test_italy_and_luxembourg_are_taken_as_given_the_others_convert(self):
        # no free grid converts Italy's orthometric heights or Luxembourg's NG95 (PROJ has only a ballpark)
        for k in joint.INDEXED:
            self.assertEqual(joint.HEIGHTS[k] is None, k.startswith('IT-') or k == 'LU', k)


class HomeTests(unittest.TestCase):
    def test_every_lidar_source_has_a_country_with_an_outline(self):
        for _, k, _ in joint.ORDER:
            if k == 'FABDEM':
                self.assertNotIn(k, joint.HOME)
                continue
            self.assertIn(k, joint.HOME)
            for c in joint.HOME[k]:
                self.assertTrue(os.path.exists(joint.home_file(c)), c)

    def test_a_window_is_filled_by_its_own_country_first(self):
        # two sources over one window: the one ORDER puts first wins only beyond the other's country
        from rasterio.transform import from_origin
        import shapely
        joint._HOMES['xa'] = shapely.box(0, 0, 10, 10)
        joint._HOMES['xb'] = shapely.box(10, 0, 20, 10)
        try:
            joint.HOME.update(A=('xa',), B=('xb',))
            tr = from_origin(0, 10, 1, 1)
            a, b = joint.at_home({}, 'A', (0, 0, 20, 10), tr, 10, 20), joint.at_home({}, 'B', (0, 0, 20, 10), tr, 10, 20)
            self.assertTrue(a[:, :10].all() and not a[:, 10:].any())
            self.assertTrue(b[:, 10:].all() and not b[:, :10].any())
            self.assertIsNone(joint.at_home({}, 'FABDEM', (0, 0, 20, 10), tr, 10, 20))
        finally:
            for k in ('A', 'B'):
                joint.HOME.pop(k)
            for k in ('xa', 'xb'):
                joint._HOMES.pop(k)


class CellsTests(unittest.TestCase):
    def test_files_meeting_the_window_each_once_in_order(self):
        a, b, c = (0, 0, 15000, 5000, 'a'), (12000, 0, 13000, 1000, 'b'), (30000, 0, 31000, 1000, 'c')
        cells = {(0, 0): [a], (1, 0): [a, b], (3, 0): [c]}
        self.assertEqual(joint.in_cells(cells, (11000, 0, 14000, 900)), ['a', 'b'])
        self.assertEqual(joint.in_cells(cells, (13500, 0, 14000, 900)), ['a'])
        self.assertEqual(joint.in_cells(cells, (20000, 0, 25000, 900)), [])


class AsGivenTests(unittest.TestCase):
    def test_no_correction_where_no_grid_converts(self):
        from pyproj import Transformer
        st = dict(to_ll=Transformer.from_crs(joint.CRS, 'EPSG:4326', always_xy=True), egm={'IT-X': joint.AsGiven()})
        corr = joint.correction(st, 'IT-X', 4200000.0, 2600000.0, 1.0, 40, 30)
        self.assertEqual(corr.shape, (40, 30))
        self.assertTrue(np.all(corr == 0))


class GridEdgeTests(unittest.TestCase):
    """ A height grid ending inside the window: its cells keep their correction whatever the window. """

    class Edge:
        # a grid of +1.5 m west of x = EDGE (in the frame's metres, here passed through as lon), none east of it
        EDGE = 4200700.0

        def transform(self, x, y, z):
            x = np.asarray(x, np.float64)
            return x, y, np.where(x < self.EDGE, 1.5, np.inf)

    def st(self):
        class Same:
            def transform(self, x, y):
                return x, y
        return dict(to_ll=Same(), egm={'X': self.Edge()})

    def test_cells_inside_the_grid_keep_their_value_in_any_window(self):
        st = self.st()
        for w in (800, 1200, 1600, 2600):
            corr = joint.correction(st, 'X', 4200000.0, 2600000.0, 1.0, 50, w)
            inside = (np.arange(w) + 0.5) < self.Edge.EDGE - 4200000.0
            self.assertTrue(np.allclose(corr[:, inside], 1.5), w)
            far = (np.arange(w) + 0.5) > self.Edge.EDGE - 4200000.0 + 25
            self.assertTrue(np.isnan(corr[:, far]).all(), w)

    def test_no_grid_anywhere_is_nan(self):
        st = self.st()
        corr = joint.correction(st, 'X', 4300000.0, 2600000.0, 1.0, 20, 30)
        self.assertTrue(np.isnan(corr).all())


class StoreKeyTests(unittest.TestCase):
    def test_a_source_is_keyed_by_its_own_grids_only(self):
        at, si = joint.height_system('AT'), joint.height_system('SI')
        self.assertTrue(at.startswith('EPSG:4258+9274'))
        self.assertNotIn('si_gurs', at)
        self.assertEqual(joint.height_system('IT-VDA'), 'as given')
        self.assertTrue(si.startswith('EPSG:4765+5779'))

    def test_the_salt_lists_no_sources_nor_grids(self):
        s = joint.salt(1.0)
        self.assertTrue(s.startswith('v2 '))
        self.assertNotIn('.tif', s)
        self.assertEqual(s, joint.salt(1.0))


if __name__ == '__main__':
    unittest.main()
