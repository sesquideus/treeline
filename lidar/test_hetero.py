"""
`hetero.py`'s pieces that must agree between the two frames.

    uv run --group lidar python -m unittest lidar/test_hetero.py
"""
import os
import sys
import unittest

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from catchments import ARC, NO_DATA, SEA  # noqa: E402
from catchments import JOIN, LIFT  # noqa: E402
from hetero import SAMPLE, WORLD_W, Covered, fill_holes, inside, lidar_reader  # noqa: E402


class CoveredTests(unittest.TestCase):
    def test_window_and_at_agree(self):
        rng = np.random.default_rng(1)
        R0, C0 = 130 * ARC - 50, WORLD_W - 40           # across a degree and across 180°
        m = rng.random((120, 90)) < 0.3
        cov = Covered.from_tiles([(R0, C0, m)])
        win = cov.window(R0 - 5, R0 + 125, C0 - 5, C0 + 95)
        R, C = np.mgrid[R0 - 5:R0 + 125, C0 - 5:C0 + 95]
        at = cov.at(R * WORLD_W + C % WORLD_W)
        np.testing.assert_array_equal(win, at)
        np.testing.assert_array_equal(win[5:125, 5:95], m)
        self.assertEqual(len(cov), int(m.sum()))


class FillTests(unittest.TestCase):
    def test_holes_take_the_lowest_neighbour(self):
        z = np.full((5, 5), 10.0, np.float32)
        z[2, 1] = 3.0
        z[2, 2] = NO_DATA
        z[0, 0] = SEA
        cov = np.ones((5, 5), np.bool_)
        n = fill_holes(z, cov)
        self.assertEqual(n, 1)
        self.assertEqual(z[2, 2], 3.0)
        self.assertEqual(z[0, 0], SEA, 'the sea is no hole')

    def test_outside_coverage_untouched(self):
        z = np.full((3, 3), 5.0, np.float32)
        z[1, 1] = NO_DATA
        n = fill_holes(z, np.zeros((3, 3), np.bool_))
        self.assertEqual(n, 0)
        self.assertEqual(z[1, 1], NO_DATA)


class FakeCells:
    """ Model cells `f` frame cells a side, from world row R0, column C0. """

    def __init__(self, f, R0=1000, C0=2000):
        self.f, self.R0, self.C0 = f, R0, C0

    def keys(self, a, b, c, e):
        r, cc = np.mgrid[a:b, c:e]
        return (self.R0 + r // self.f) * WORLD_W + self.C0 + cc // self.f


class InsideTests(unittest.TestCase):
    def test_each_cell_once_and_whole(self):
        f = 3                                  # samples per model cell
        tile, H, W = 40 * SAMPLE, 160 * SAMPLE, 160 * SAMPLE
        sel = {(0, 0), (0, 1), (1, 0), (1, 1), (2, 1)}
        cells = FakeCells(f)
        seen = []
        for k in sel:
            R0, C0, m = inside(cells, sel, tile, H, W, k)
            r, c = np.nonzero(m)
            seen += list(zip((r + R0).tolist(), (c + C0).tolist()))
        self.assertEqual(len(seen), len(set(seen)), 'a model cell decided twice')
        t = tile // SAMPLE
        insel = np.zeros((160, 160), np.bool_)
        for i, j in sel:
            insel[i * t:(i + 1) * t, j * t:(j + 1) * t] = True
        er = insel.copy()
        p = np.pad(insel, 1, constant_values=True)   # the frame edge is no selection edge
        for dy in (-1, 0, 1):
            for dx in (-1, 0, 1):
                er &= p[1 + dy:161 + dy, 1 + dx:161 + dx]
        want = set()
        for R in range(-(-160 // f)):
            for C in range(-(-160 // f)):
                blk = er[R * f:(R + 1) * f, C * f:(C + 1) * f]
                if blk.size and blk.all():
                    want.add((cells.R0 + R, cells.C0 + C))
        self.assertEqual(set(seen), want)
        self.assertTrue(want)


class ReaderTests(unittest.TestCase):
    def test_gap_takes_the_model_outside_is_join(self):
        f = 4
        cells = FakeCells(f)
        z0 = np.full((12, 12), 50.0, np.float32)
        z0[0:4, 4:8] = NO_DATA              # a whole model cell the lidar has no ground in: not covered
        z0[5, 5] = NO_DATA                  # a hole in a covered cell
        z0[4, 8] = 70.0
        z0[5, 9] = NO_DATA                  # a hole in a cell the lidar covers only partly
        z0[5, 4] = 20.0
        key = cells.keys(0, 12, 0, 12)
        R, C = key // WORLD_W, key % WORLD_W
        mk = lambda sel: Covered.from_tiles([(cells.R0, cells.C0, sel)])
        cov = np.ones((3, 3), np.bool_)
        cov[0, 1] = cov[1, 2] = False
        ins = np.ones((3, 3), np.bool_)
        ins[2, 2] = False                   # beyond the lidar region
        model = lambda a, b, c, e: (np.arange(a, b)[:, None] * 0 + np.arange(c, e)[None, :] * 0 + 1234.0
                                    ).astype(np.float32)
        read = lidar_reader(lambda a, b, c, e: z0[a:b, c:e], cells, mk(cov), mk(ins), model)
        z = read(0, 12, 0, 12)
        np.testing.assert_array_equal(z[0:4, 4:8], 1234.0 - LIFT)
        self.assertEqual(z[5, 5], 20.0, 'a hole in a covered cell takes the lowest lidar beside it')
        self.assertEqual(z[5, 9], 1234.0 - LIFT, 'a hole in a cell not covered takes the model')
        self.assertEqual(z[4, 8], 70.0, 'the lidar kept where it has ground')
        self.assertTrue((z[8:12, 8:12] == JOIN).all())
        self.assertEqual(int((z == JOIN).sum()), 16)


    def test_wide_hole_in_a_covered_cell_takes_its_cells_lowest(self):
        f = 12
        cells = FakeCells(f)
        z0 = np.full((24, 24), 80.0, np.float32)
        z0[0:12, 0:12] = 60.0
        z0[11, 11] = 55.0                   # the lowest lidar in the first model cell
        z0[2:10, 2:10] = NO_DATA            # 8 wide: more than `fill_holes` reaches
        z0[3, 3] = 90.0
        z0[3, 3] = NO_DATA
        mk = lambda m: Covered.from_tiles([(cells.R0, cells.C0, m)])
        ones = np.ones((2, 2), np.bool_)
        model = lambda a, b, c, e: np.full((b - a, e - c), 1234.0, np.float32)
        def raw(a, b, c, e):
            out = np.full((b - a, e - c), NO_DATA, np.float32)
            ra, rb, ca, cb = max(a, 0), min(b, 24), max(c, 0), min(e, 24)
            out[ra - a:rb - a, ca - c:cb - c] = z0[ra:rb, ca:cb]
            return out
        read = lidar_reader(raw, cells, mk(ones), mk(ones), model)
        z = read(0, 24, 0, 24)
        self.assertFalse((z <= NO_DATA).any(), 'no hole left')
        self.assertTrue((z[2:10, 2:10] >= 55.0).all())
        self.assertEqual(z[5, 5], 55.0)
        np.testing.assert_array_equal(z[12:, 12:], 80.0)


if __name__ == '__main__':
    unittest.main()
