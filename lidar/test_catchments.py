"""
The catchment engine against the flood in one piece (`tiled.flood_core`, `tiled.walk_parents`).

    uv run --group lidar python -m unittest lidar/test_catchments.py
"""
import os
import sys
import unittest

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from catchments import NO_DATA, SEA, despike, reference, run, walk, walk_line  # noqa: E402


def noise(h, w, seed, scale=100.0, quantum=None):
    rng = np.random.default_rng(seed)
    z = rng.random((h, w)) * scale + 1
    if quantum:
        z = np.round(z / quantum) * quantum + 1
    return z.astype(np.float32)


def smooth_hills(h, w, seed, quantum=None):
    """Hills on a slope with rough ground on them: big tops, many small ones, long ridges."""
    rng = np.random.default_rng(seed)
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float64)
    z = 50 + 0.2 * xx
    for _ in range(max(3, h * w // 400)):
        cy, cx = rng.random() * h, rng.random() * w
        a, s = rng.random() * 120, 3 + rng.random() * 12
        z += a * np.exp(-((yy - cy) ** 2 + (xx - cx) ** 2) / (2 * s * s))
    z += rng.random((h, w)) * 6
    if quantum:
        z = np.round(z / quantum) * quantum
    return z.astype(np.float32)


def border_flags(z, rec):
    """By brute force: does a top's ground above its key col (all its land, an island's) reach the edge of the data?"""
    H, W = z.shape
    flat = z.ravel()
    out = []
    for top, col in zip(rec['top'].tolist(), rec['col'].tolist()):
        if col >= 0:
            cz = flat[col]
            ok = lambda q: flat[q] > cz or (flat[q] == cz and q < col)
        else:
            ok = lambda q: flat[q] > NO_DATA
        seen = {top}
        stack = [top]
        hit = False
        while stack:
            p = stack.pop()
            r, c = divmod(p, W)
            if r in (0, H - 1) or c in (0, W - 1) or any(
                    SEA < flat[rr * W + cc] <= NO_DATA for rr in (r - 1, r, r + 1) for cc in (c - 1, c, c + 1)
                    if 0 <= rr < H and 0 <= cc < W):
                hit = True                      # the window's edge, or a hole in the data (the sea is not)
                break
            for dy in (-1, 0, 1):
                for dx in (-1, 0, 1):
                    rr, cc = r + dy, c + dx
                    if 0 <= rr < H and 0 <= cc < W:
                        q = rr * W + cc
                        if q not in seen and ok(q):
                            seen.add(q)
                            stack.append(q)
        out.append(hit)
    return out


class DespikeTests(unittest.TestCase):
    def test_spikes_go_ground_stays(self):
        rng = np.random.default_rng(3)
        yy, xx = np.mgrid[0:40, 0:40]
        z = (300 + 40 * np.exp(-((yy - 12) ** 2 + (xx - 25) ** 2) / 60)        # a round top
             + 30 * np.exp(-((xx - 8) ** 2) / 2)                                # a sharp ridge
             + rng.random((40, 40)) * 0.5).astype(np.float32)                  # rough ground
        clean, n = despike(z)
        self.assertEqual(n, 0, 'hills, ridges and tops are not spikes')
        spiky = z.copy()
        spiky[32, 30] += 15                     # a lone spike
        spiky[20, 20] += 12                     # a pair
        spiky[20, 21] += 14
        out, n = despike(spiky)
        self.assertEqual(n, 3)
        self.assertTrue(np.all(out <= np.maximum(z, out)))
        for y, x in ((32, 30), (20, 20), (20, 21)):
            self.assertLess(out[y, x], z[y - 1:y + 2, x - 1:x + 2].max() + 0.01)


class EngineTests(unittest.TestCase):
    def check(self, z, tile, thr=10.0):
        H, W = z.shape
        rec, stats = run(lambda a, b, c, d: z[a:b, c:d], H, W, tile, thr)
        parents, ta, tb = walk(rec['top'], rec['col'], rec['hz'], rec['cz'], rec['far'])
        cutoffs = (thr, 3 * thr)
        ref = reference(z, thr, cutoffs)
        self.assertEqual(rec['top'].tolist(), ref['top'].tolist(), 'the same tops of P >= threshold')
        self.assertEqual(rec['col'].tolist(), ref['col'].tolist(), 'the same key cols')
        np.testing.assert_array_equal(rec['hz'], ref['hz'])
        np.testing.assert_array_equal(rec['cz'], ref['cz'])
        self.assertEqual(parents.tolist(), ref['parent'].tolist(), 'the same parents')
        for cutoff in cutoffs:
            line = walk_line(rec['top'], rec['col'], rec['hz'], rec['cz'], rec['far'], cutoff)
            self.assertEqual(line.tolist(), ref['line'][cutoff].tolist(), f'the same line parents at {cutoff}')
        if H * W * len(rec['top']) <= 3_000_000:
            self.assertEqual(rec['border'].tolist(), border_flags(z, rec), 'reaching the window\'s edge')
        return rec, stats, (ta, tb)

    def test_noise(self):
        for seed in range(4):
            z = noise(37, 41, seed)
            for tile in (41, 16, 9, 5, 2):
                with self.subTest(seed=seed, tile=tile):
                    self.check(z, tile)

    def test_quantised_noise_with_plateaus(self):
        for seed in range(4):
            z = noise(40, 40, seed, scale=60, quantum=7)
            for tile in (40, 10, 7, 3):
                with self.subTest(seed=seed, tile=tile):
                    self.check(z, tile)

    def test_hills(self):
        for seed in range(3):
            z = smooth_hills(64, 80, seed)
            for tile in (80, 32, 13, 8):
                with self.subTest(seed=seed, tile=tile):
                    self.check(z, tile)

    def test_hills_quantised(self):
        for seed in range(3):
            z = smooth_hills(60, 60, seed, quantum=2.0)
            for tile in (60, 16, 9):
                with self.subTest(seed=seed, tile=tile):
                    self.check(z, tile)

    def test_flat_plateau(self):
        z = smooth_hills(48, 48, 7)
        z[10:38, 12:40] = 150.0                   # one flat table across several tiles
        for tile in (48, 16, 6):
            with self.subTest(tile=tile):
                self.check(z, tile)

    def test_terraces(self):
        yy, xx = np.mgrid[0:50, 0:50]
        z = (np.floor((60 - np.hypot(yy - 25, xx - 25)) / 4) * 4 + 20).astype(np.float32)
        z += (noise(50, 50, 3, scale=3) > 3.5) * 11   # some small bumps on the steps
        for tile in (50, 12, 5):
            with self.subTest(tile=tile):
                self.check(z.astype(np.float32), tile)

    def test_ridge_along_a_seam(self):
        rng = np.random.default_rng(5)
        yy, xx = np.mgrid[0:40, 0:48]
        z = 200 - np.abs(xx - 16) * 6 + rng.random((40, 48)) * 30   # the crest on column 16
        z = z.astype(np.float32)
        for tile in (16, 8, 4):                   # and the seam right on it
            with self.subTest(tile=tile):
                self.check(z, tile)

    def test_holes_in_the_data(self):
        z = smooth_hills(60, 60, 11)
        z[20:30, 5:50] = NO_DATA                  # a lake right across, and specks
        z[noise(60, 60, 12) > 98] = NO_DATA
        for tile in (60, 15, 7):
            with self.subTest(tile=tile):
                self.check(z, tile)

    def test_the_sea_settles_what_reaches_it(self):
        # an island in the sea: its ground reaching the shore is settled (the sea is final), unlike a hole
        z = smooth_hills(60, 60, 21)
        yy, xx = np.mgrid[0:60, 0:60]
        z[(yy - 30) ** 2 + (xx - 30) ** 2 > 26 ** 2] = SEA
        hole = z.copy()
        hole[z <= SEA] = NO_DATA
        for tile in (60, 15, 7):
            with self.subTest(tile=tile):
                rec, _, _ = self.check(z, tile)
                self.assertFalse(rec['border'].any(), 'nothing reaches unknown ground')
                self.assertTrue((rec['col'] < 0).any(), 'the island high point')
                rec2, _, _ = self.check(hole, tile)
                self.assertTrue(rec2['border'].any(), 'the same ground beside a hole is unsettled')
                self.assertEqual(rec['top'].tolist(), rec2['top'].tolist())

    def test_a_ditch_beside_a_seam(self):
        # one cell of no data between two fields, along a tile's edge: no pass across it (it joined them at -1000)
        z = smooth_hills(64, 64, 3)
        z[:, 31] = NO_DATA
        for tile in (64, 32, 16, 8, 4):
            with self.subTest(tile=tile):
                rec, _, _ = self.check(z, tile)
                self.assertFalse((rec['cz'][rec['col'] >= 0] <= NO_DATA).any(), 'no key col on no data')

    def test_below_sea_level(self):
        # polders: ground below 0 is ground, holes in it no data; a col below 0 gives more prominence than height
        z = smooth_hills(60, 60, 13) - 120
        z[25:28, :] = NO_DATA                     # a ditch right across
        z[noise(60, 60, 14) > 99] = NO_DATA
        self.assertTrue((z[z > NO_DATA] < 0).mean() > 0.5, 'most of the ground below sea level')
        for tile in (60, 15, 7):
            with self.subTest(tile=tile):
                rec, _, _ = self.check(z, tile)
                low = rec['col'] >= 0
                self.assertTrue((rec['cz'][low] < 0).any(), 'key cols below sea level')

    def test_strips(self):
        z = smooth_hills(1, 300, 2)
        for tile in (300, 37, 4):
            with self.subTest(tile=tile):
                self.check(z, tile)
        z = smooth_hills(200, 3, 4)
        for tile in (200, 11, 2):
            with self.subTest(tile=tile):
                self.check(z, tile)

    def test_threshold(self):
        z = smooth_hills(64, 64, 9)
        for thr in (0.0, 1.0, 30.0, 100.0):
            with self.subTest(thr=thr):
                self.check(z, 13, thr)

    def test_ties_reported(self):
        # B 40 over a col of 20, C 50 over a col of 30: both P20, and B's walk passes C on to A
        x = np.arange(21)
        z = np.interp(x, [0, 2, 5, 8, 11, 14, 20], [5, 40, 20, 50, 30, 100, 90]).astype(np.float32)[None, :]
        for tile in (21, 6):
            with self.subTest(tile=tile):
                rec, _, (ta, tb) = self.check(z, tile, thr=1.0)
                self.assertEqual(list(zip(ta.tolist(), tb.tolist())), [(2, 8)])

    def test_pruning_shrinks_the_graph(self):
        z = smooth_hills(120, 120, 1)
        rec, stats, _ = self.check(z, 30)
        tops = sum(t['tops'] for t in stats['tiles'])
        self.assertLess(len(rec['top']), tops / 3)


if __name__ == '__main__':
    unittest.main()


class LineParentTests(unittest.TestCase):
    """
    `tiled.walk_line_parents` on synthetic ground, against what the definition says rather than
    how the walk goes: the line parent is higher, of at least the cutoff, and on the island the
    summit is cut off from when the water reaches its key col; with no cutoff it is the first
    higher summit, never further than the prominence parent.
    """

    def deaths(self, z2d):
        from tiled import flood_core
        h, w = z2d.shape
        z = np.ascontiguousarray(z2d, dtype=np.float32).ravel()
        order = np.argsort(-z, kind='stable')
        d_top, d_col, d_isle, d_far, *_ = flood_core(order, z, np.arange(len(z), dtype=np.int64),
                                                     np.zeros(len(z), np.bool_), np.empty(1, np.int64),
                                                     np.empty(1, np.int64), w, h)
        srt = np.argsort(d_top)
        d_top, d_col, d_isle, d_far = d_top[srt], d_col[srt], d_isle[srt], d_far[srt]
        hz = z[d_top]
        cz = np.where(d_col >= 0, z[np.maximum(d_col, 0)], np.nan).astype(np.float32)
        return z, d_top, d_col, d_isle, d_far, hz, cz

    def above(self, z, a, b):
        return z[a] > z[b] or (z[a] == z[b] and a < b)

    def island(self, z, w, h, start, col):
        """The cells connected to `start` through cells above `col` in the strict order."""
        seen, todo = {start}, [start]
        while todo:
            c = todo.pop()
            r, x = divmod(c, w)
            for dy in (-1, 0, 1):
                for dx in (-1, 0, 1):
                    rr, xx = r + dy, x + dx
                    q = rr * w + xx
                    if 0 <= rr < h and 0 <= xx < w and q not in seen and self.above(z, q, col):
                        seen.add(q)
                        todo.append(q)
        return seen

    def test_the_definition_on_rough_ground(self):
        from tiled import _far, walk_line_parents, walk_parents
        for seed in range(6):
            for z2d in (noise(40, 50, seed), smooth_hills(60, 60, seed, quantum=5.0)):
                h, w = z2d.shape
                z, tops, col, isle, far, hz, cz = self.deaths(z2d)
                prom = np.where(col >= 0, hz - cz, hz)
                for cutoff in (0.0, 5.0, 20.0):
                    starts = tops[prom >= cutoff]
                    line = walk_line_parents(z.reshape(h, w), h, w, tops, col, isle, hz, cz, far, starts, cutoff)
                    parents = walk_parents(z.reshape(h, w), h, w, tops, col, isle, hz, cz, far, starts)
                    for s, l, p in zip(starts.tolist(), line.tolist(), parents.tolist()):
                        i = int(np.searchsorted(tops, s))
                        if col[i] < 0:
                            self.assertEqual(l, -1)        # the island high point: none
                            continue
                        with self.subTest(seed=seed, cutoff=cutoff, top=s):
                            self.assertGreaterEqual(l, 0)
                            j = int(np.searchsorted(tops, l))
                            self.assertTrue(self.above(z, l, s))
                            self.assertGreaterEqual(prom[j], cutoff)
                            self.assertIn(l, self.island(z, w, h, int(isle[i]), int(col[i])))
                            # The prominence parent is higher and of at least the cutoff
                            # too, so the walk meets the line parent first, or at it.
                            walked, q = [], s
                            while q != p and q >= 0 and len(walked) < 100000:
                                q = _far(z.reshape(h, w), h, w, tops, col, isle, cz, far, q)
                                walked.append(q)
                            self.assertIn(l, walked)


class CheckpointTests(unittest.TestCase):
    """A run cut off anywhere and started again from its checkpoint gives the same result."""

    class Cut(Exception):
        pass

    def plain(self, z, tile):
        H, W = z.shape
        rec, _ = run(lambda a, b, c, d: z[a:b, c:d], H, W, tile, 10.0)
        return rec

    def assertSame(self, a, b):
        for k in ('top', 'col', 'hz', 'cz', 'far', 'border'):
            np.testing.assert_array_equal(a[k], b[k], err_msg=k)

    def test_cut_after_any_tile(self):
        import tempfile
        z = noise(37, 41, 3)
        H, W = z.shape
        want = self.plain(z, 9)
        tiles = -(-H // 9) * -(-W // 9)
        for cut in range(1, tiles):
            with self.subTest(cut=cut), tempfile.TemporaryDirectory() as ckpt:
                calls = [0]

                def flaky(a, b, c, d):
                    calls[0] += 1
                    if calls[0] > cut:
                        raise self.Cut
                    return z[a:b, c:d]
                with self.assertRaises(self.Cut):
                    run(flaky, H, W, 9, 10.0, checkpoint=ckpt)
                rec, _ = run(lambda a, b, c, d: z[a:b, c:d], H, W, 9, 10.0, checkpoint=ckpt)
                self.assertSame(rec, want)

    def test_cut_during_any_write(self):
        import tempfile
        import catchments
        z = smooth_hills(48, 48, 2)
        H, W = z.shape
        want = self.plain(z, 8)
        real = catchments.Checkpoint.save
        for cut in range(1, 70):
            with self.subTest(cut=cut), tempfile.TemporaryDirectory() as ckpt:
                count = [0]

                def save(store, *a, **k):
                    count[0] += 1
                    if count[0] == cut:
                        raise self.Cut           # a power cut before this write lands
                    return real(store, *a, **k)
                catchments.Checkpoint.save = save
                try:
                    run(lambda a, b, c, d: z[a:b, c:d], H, W, 8, 10.0, checkpoint=ckpt)
                    cut_happened = False
                except self.Cut:
                    cut_happened = True
                finally:
                    catchments.Checkpoint.save = real
                if not cut_happened:
                    break
                rec, _ = run(lambda a, b, c, d: z[a:b, c:d], H, W, 8, 10.0, checkpoint=ckpt)
                self.assertSame(rec, want)

    def test_another_runs_directory_is_refused(self):
        import tempfile
        z = noise(20, 20, 1)
        with tempfile.TemporaryDirectory() as ckpt:
            run(lambda a, b, c, d: z[a:b, c:d], 20, 20, 7, 10.0, checkpoint=ckpt)
            with self.assertRaises(ValueError):
                run(lambda a, b, c, d: z[a:b, c:d], 20, 20, 5, 10.0, checkpoint=ckpt)


class ResettleTests(unittest.TestCase):
    """
    `recap.resettle`: lowering tops after the flood, against flooding the lowered ground again.
    Each top lowered keeps its own cell and stays above the rest of its ground (above its key
    col), so the second flood sees the same cols and the same top cells, only lower.
    """

    def lowered(self, z, rec, s, thr):
        """ Top s's cell lowered to just above the rest of the ground it stands on (or its key col
        plus the threshold), or None when that would not lower it. """
        H, W = z.shape
        r0, c0 = divmod(int(rec['top'][s]), W)
        level = rec['cz'][s] if rec['col'][s] >= 0 else 0.0
        seen, todo, rest = {(r0, c0)}, [(r0, c0)], -np.inf
        while todo:
            r, c = todo.pop()
            for dr in (-1, 0, 1):
                for dc in (-1, 0, 1):
                    rr, cc = r + dr, c + dc
                    if 0 <= rr < H and 0 <= cc < W and (rr, cc) not in seen and z[rr, cc] > level:
                        seen.add((rr, cc))
                        todo.append((rr, cc))
                        rest = max(rest, z[rr, cc])
        new = np.float32(max(rest, level + thr) + 0.25)
        return new if new < z[r0, c0] else None

    def test_lowered_tops_as_a_new_flood_has_them(self):
        from recap import resettle
        thr, done = 10.0, 0
        for seed in range(12):
            z = smooth_hills(40, 44, seed)
            H, W = z.shape
            rec, _ = run(lambda a, b, c, d: z[a:b, c:d], H, W, 11, thr)
            z2, hz = z.copy(), rec['hz'].copy()
            order = np.argsort(-rec['hz'])
            for s in order[1:4]:              # three of the highest: the swaps that matter
                new = self.lowered(z, rec, s, thr)
                if new is None:
                    continue
                r, c = divmod(int(rec['top'][s]), W)
                z2[r, c] = new
                hz[s] = new
            if np.array_equal(hz, rec['hz']):
                continue
            col, cz, far = resettle(rec['top'], rec['col'], hz, rec['cz'], rec['far'])
            rec2, _ = run(lambda a, b, c, d: z2[a:b, c:d], H, W, 11, thr)
            with self.subTest(seed=seed):
                self.assertEqual(rec2['top'].tolist(), rec['top'].tolist())
                np.testing.assert_array_equal(rec2['hz'], hz)
                self.assertEqual(col.tolist(), rec2['col'].tolist(), 'the same key cols')
                self.assertEqual(far.tolist(), rec2['far'].tolist(), 'the same tops across them')
                p1, _, _ = walk(rec2['top'], col, hz, cz, far)
                p2, _, _ = walk(rec2['top'], rec2['col'], rec2['hz'], rec2['cz'], rec2['far'])
                self.assertEqual(p1.tolist(), p2.tolist(), 'the same parents')
                done += 1
        self.assertGreater(done, 5)

    def test_a_spike_capped_hands_the_key_col_over(self):
        # Vinson and Tyree: two hills nearly level, the lesser one read high by a spike on its top;
        # capped, it becomes the lesser, and the key col changes hands
        from recap import resettle
        swaps = 0
        for seed in range(8):
            rng = np.random.default_rng(seed)
            H, W = 40, 44
            yy, xx = np.mgrid[0:H, 0:W].astype(np.float64)
            z = 40 + 0.1 * xx + rng.random((H, W)) * 3
            for cy, cx, a in ((10, 10, 90), (28, 32, 95), (rng.random() * H, rng.random() * W, 60)):
                z += a * np.exp(-((yy - cy) ** 2 + (xx - cx) ** 2) / (2 * 5 ** 2))
            z = z.astype(np.float32)
            r, c = np.unravel_index(np.argmax(np.where(np.hypot(yy - 10, xx - 10) < 4, z, 0)), z.shape)
            z[r, c] += 20                     # the spike
            rec, _ = run(lambda a, b, c_, d: z[a:b, c_:d], H, W, 11, 10.0)
            s = int(np.flatnonzero(rec['top'] == r * W + c)[0])
            z2 = z.copy()
            z2[r, c] = np.float32(max(z[max(r - 1, 0):r + 2, max(c - 1, 0):c + 2].ravel().tolist()
                                      [:4] + z[max(r - 1, 0):r + 2, max(c - 1, 0):c + 2].ravel().tolist()[5:]) + 0.25)
            hz = rec['hz'].copy()
            hz[s] = z2[r, c]
            col, cz, far = resettle(rec['top'], rec['col'], hz, rec['cz'], rec['far'])
            rec2, _ = run(lambda a, b, c_, d: z2[a:b, c_:d], H, W, 11, 10.0)
            with self.subTest(seed=seed):
                self.assertEqual(rec2['top'].tolist(), rec['top'].tolist())
                self.assertEqual(col.tolist(), rec2['col'].tolist(), 'the same key cols')
                self.assertEqual(far.tolist(), rec2['far'].tolist(), 'the same tops across them')
                p1, _, _ = walk(rec2['top'], col, hz, cz, far)
                p2, _, _ = walk(rec2['top'], rec2['col'], rec2['hz'], rec2['cz'], rec2['far'])
                self.assertEqual(p1.tolist(), p2.tolist(), 'the same parents')
            swaps += int((col != rec['col']).any())
        self.assertGreaterEqual(swaps, 3, 'the key col changed hands')


class StoreTests(unittest.TestCase):
    """
    `run_store`: blocks kept by the hash of what decides them. The same result as `run`; a run
    with changed data floods only the tiles the change reaches, and still gives what a fresh run
    gives; a top settled (and a parent proven) on part of the data stays so on all of it.
    """

    keys = ('top', 'col', 'hz', 'cz', 'far', 'border')

    @staticmethod
    def fp(z):
        import hashlib
        return lambda a, b, c, d: hashlib.sha1(z[a:b, c:d].tobytes()).hexdigest() if (z[a:b, c:d] > NO_DATA).any() else None

    def stored(self, z, tile, store, tiles=None, jobs=1, thr=10.0):
        from catchments import run_store
        H, W = z.shape
        return run_store(lambda a, b, c, d: z[a:b, c:d], self.fp(z), store, H, W, tile, thr, tiles=tiles, jobs=jobs)

    def assertSame(self, a, b):
        for k in self.keys:
            np.testing.assert_array_equal(a[k], b[k], err_msg=k)

    def test_as_run(self):
        import tempfile
        cases = [(noise(37, 41, 1), 9), (noise(37, 41, 2, quantum=5), 5), (smooth_hills(60, 50, 3), 8),
                 (smooth_hills(64, 64, 4, quantum=1), 16)]
        holes = smooth_hills(60, 60, 5)
        holes[10:30, 5:22] = NO_DATA            # a hole, whole tiles of it
        holes[:, 41:43] = NO_DATA
        holes[44:, :20] = NO_DATA
        cases += [(holes, 10), (holes, 7)]
        for z, tile in cases:
            with self.subTest(shape=z.shape, tile=tile), tempfile.TemporaryDirectory() as d:
                want, _ = run(lambda a, b, c, e: z[a:b, c:e], z.shape[0], z.shape[1], tile, 10.0)
                got, _ = self.stored(z, tile, d)
                self.assertSame(got, want)
                again, stats = self.stored(z, tile, d)
                self.assertEqual(stats['flooded'], 0, 'all kept')
                self.assertSame(again, want)

    def test_in_parallel(self):
        import tempfile
        z = smooth_hills(80, 70, 6)
        want, _ = run(lambda a, b, c, e: z[a:b, c:e], 80, 70, 9, 10.0)
        with tempfile.TemporaryDirectory() as d:
            got, _ = self.stored(z, 9, d, jobs=4)
        self.assertSame(got, want)

    def test_more_data_floods_only_what_it_reaches(self):
        import tempfile
        for seed in range(4):
            z = smooth_hills(72, 72, 10 + seed)
            part = z.copy()
            part[:, 40:] = NO_DATA              # the first country; the second comes later
            tile = 8
            with self.subTest(seed=seed), tempfile.TemporaryDirectory() as d:
                self.stored(part, tile, d)
                got, stats = self.stored(z, tile, d)
                want, _ = run(lambda a, b, c, e: z[a:b, c:e], 72, 72, tile, 10.0)
                self.assertSame(got, want)
                # tiles whose window (the tile and its ring) reaches column 40 or beyond
                changed = sum(1 for i in range(9) for j in range(9) if (j + 1) * tile + 1 > 40)
                self.assertEqual(stats['flooded'], changed)

    def test_tiles_chosen(self):
        import tempfile
        z = smooth_hills(64, 64, 7)
        tiles = [(i, j) for i in range(8) for j in range(8) if (i - 3) ** 2 + (j - 4) ** 2 <= 9]
        cut = np.full_like(z, NO_DATA)
        for i, j in tiles:
            cut[i * 8:(i + 1) * 8, j * 8:(j + 1) * 8] = z[i * 8:(i + 1) * 8, j * 8:(j + 1) * 8]
        want, _ = run(lambda a, b, c, e: cut[a:b, c:e], 64, 64, 8, 10.0)
        with tempfile.TemporaryDirectory() as d:
            got, _ = self.stored(z, 8, d, tiles=tiles)
        self.assertSame(got, want)

    def test_settled_stays_settled(self):
        """ What part of the data settles, all of it confirms: key col, heights, and the parents
        `walk_settled` calls proven. """
        import tempfile
        from catchments import walk_settled
        checked = proven = 0
        for seed in range(24):
            z = smooth_hills(80, 80, 20 + seed, quantum=1 if seed % 2 else None)
            if seed % 3 == 2:
                z = noise(80, 80, seed, quantum=3)
            if seed % 4 == 3:                   # holes: lakes, gaps in the survey
                rng = np.random.default_rng(seed)
                for _ in range(6):
                    r, c = rng.integers(0, 70, 2)
                    z[r:r + rng.integers(2, 12), c:c + rng.integers(2, 12)] = NO_DATA
            tile = (8, 5, 16)[seed % 3]
            n = -(-80 // tile)
            for tiles in ([(i, j) for i in range(n) for j in range(n * 6 // 10)],
                          [(i, j) for i in range(n) for j in range(n) if (i - n / 2) ** 2 + (j - n / 2) ** 2 <= n * n / 8]):
                with self.subTest(seed=seed, n=len(tiles)), tempfile.TemporaryDirectory() as d:
                    sub, _ = self.stored(z, tile, d, tiles=tiles)
                    full, _ = self.stored(z, tile, d)
                    ps, _, _ = walk(sub['top'], sub['col'], sub['hz'], sub['cz'], sub['far'])
                    ok = walk_settled(sub['top'], sub['col'], sub['hz'], sub['cz'], sub['far'], sub['border'], sub['weak'])
                    pf, _, _ = walk(full['top'], full['col'], full['hz'], full['cz'], full['far'])
                    where = {t: i for i, t in enumerate(full['top'].tolist())}
                    for i, t in enumerate(sub['top'].tolist()):
                        if sub['border'][i]:
                            continue
                        checked += 1
                        self.assertIn(t, where, 'a settled top is a top')
                        j = where[t]
                        self.assertEqual(sub['col'][i], full['col'][j], 'its key col')
                        self.assertEqual(sub['cz'][i], full['cz'][j])
                        self.assertFalse(full['border'][j])
                        if ok[i]:
                            proven += 1
                            self.assertEqual(ps[i], pf[j], 'a proven parent')
        self.assertGreater(checked, 300)
        self.assertGreater(proven, 150)

    def test_cut_anywhere(self):
        import tempfile
        import catchments
        z = smooth_hills(48, 48, 2)
        want, _ = run(lambda a, b, c, e: z[a:b, c:e], 48, 48, 8, 10.0)
        real = catchments.Store._write
        for cut in range(1, 200):
            with self.subTest(cut=cut), tempfile.TemporaryDirectory() as d:
                count = [0]

                def write(store, *a, **k):
                    count[0] += 1
                    if count[0] == cut:
                        raise CheckpointTests.Cut      # a power cut before this write lands
                    return real(store, *a, **k)
                catchments.Store._write = write
                try:
                    self.stored(z, 8, d)
                    happened = False
                except CheckpointTests.Cut:
                    happened = True
                finally:
                    catchments.Store._write = real
                if not happened:
                    break
                got, _ = self.stored(z, 8, d)
                self.assertSame(got, want)


class ForwardingTests(unittest.TestCase):
    def test_a_cycle_raises(self):
        """ A forwarding that loops is an error, not a hang: 1 -> 2 -> 1. """
        from catchments import resolve, resolve_table, resolve_weak
        keys, vals = np.array([1, 2], np.int64), np.array([2, 1], np.int64)
        with self.assertRaises(ValueError):
            resolve(np.array([1], np.int64), keys, vals)
        with self.assertRaises(ValueError):
            resolve_weak(np.array([1], np.int64), keys, vals, np.zeros(2, np.bool_))
        with self.assertRaises(ValueError):
            resolve_table(keys, vals)

    def test_chains_resolve(self):
        from catchments import resolve, resolve_table
        keys, vals = np.array([1, 2, 3, 5], np.int64), np.array([2, 3, 7, -1], np.int64)
        self.assertEqual(resolve(np.array([1, 4, 5, -1], np.int64), keys, vals).tolist(), [7, 4, -1, -1])
        self.assertEqual(resolve_table(keys, vals).tolist(), [7, 7, 7, -1])
