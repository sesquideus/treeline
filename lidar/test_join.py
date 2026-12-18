"""
Regions on grids of different cells, each run on its own and joined (`catchments.join`), against the flood
of the same graph in one piece (`tiled.flood_core` on its explicit neighbours): the lidar's 1 m cells and the
model's 30 m ones are such grids.

    uv run --group lidar python -m unittest lidar/test_join.py
"""
import hashlib
import os
import sys
import tempfile
import unittest

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from catchments import JOIN, NO_DATA, SEA, join, run, run_store, walk  # noqa: E402
from tiled import flood_core  # noqa: E402


def terrain(y, x, seed):
    """Smooth hills plus a ridge, sampled anywhere (cell centres in coarse units)."""
    rng = np.random.default_rng(seed)
    z = 50 + 3 * x
    for _ in range(12):
        cy, cx, a, s = rng.random() * 20, rng.random() * 24, rng.random() * 120, 1 + rng.random() * 4
        z = z + a * np.exp(-((y - cy) ** 2 + (x - cx) ** 2) / (2 * s * s))
    return z


class Scene:
    """
    A coarse grid (HB × WB) with the sea round its edge, and inside it a blob of coarse cells given
    instead as a fine grid (f × f cells each): region A the fine cells of the blob, region B the coarse
    cells outside it. Each grid is its own frame; the other region's cells are JOIN in it.
    """

    def __init__(self, seed, f=3, HB=20, WB=24, noise=15.0, blob=None):
        rng = np.random.default_rng(seed + 100)
        self.f, self.HB, self.WB = f, HB, WB
        HA, WA = HB * f, WB * f
        self.HA, self.WA = HA, WA
        yy, xx = np.mgrid[0:HB, 0:WB]
        sea = (yy == 0) | (yy == HB - 1) | (xx == 0) | (xx == WB - 1)
        if blob is None:
            blob = ((yy - HB * 0.45) ** 2 / 30 + (xx - WB * 0.5) ** 2 / 45 < 1) & ~sea
        self.blob, self.sea = blob, sea
        zb = terrain(yy + 0.5, xx + 0.5, seed) + rng.random((HB, WB)) * noise
        fy, fx = np.mgrid[0:HA, 0:WA]
        za = terrain((fy + 0.5) / f, (fx + 0.5) / f, seed) + rng.random((HA, WA)) * noise
        cb = blob[fy // f, fx // f]
        csea = sea[fy // f, fx // f]
        self.zA = np.where(cb, za, np.where(csea, SEA, JOIN)).astype(np.float32)
        self.zB = np.where(blob, JOIN, np.where(sea, SEA, zb)).astype(np.float32)
        self.offA, self.offB = 0, HA * WA
        # pairs across: a fine cell of the blob and each coarse cell (not the sea) its neighbours fall in
        pa, pb = [], []
        for r, c in zip(*np.nonzero(cb)):
            for dy in (-1, 0, 1):
                for dx in (-1, 0, 1):
                    rr, cc = r + dy, c + dx
                    if not (0 <= rr < HA and 0 <= cc < WA):
                        continue
                    br, bc = rr // f, cc // f
                    if blob[br, bc] or sea[br, bc]:
                        continue
                    pa.append(self.offA + r * WA + c)
                    pb.append(self.offB + br * WB + bc)
        self.cross = (np.array(pa, np.int64), np.array(pb, np.int64))

    def engine(self, tile_a, tile_b, thr_a, thr_b, store=None):
        zA, zB = self.zA, self.zB
        if store:       # through the store, twice: the second time everything is read back
            for _ in range(2):
                ra, rb = (run_store(lambda a, b, c, d, z=z: z[a:b, c:d],
                                    lambda a, b, c, d, z=z: hashlib.sha256(z[a:b, c:d].tobytes()).hexdigest(),
                                    store, H, W, t, thr, keep=True)[0]
                          for z, H, W, t, thr in ((zA, self.HA, self.WA, tile_a, thr_a),
                                                  (zB, self.HB, self.WB, tile_b, thr_b)))
            rec, _ = join([(ra, self.offA), (rb, self.offB)], self.cross)
            return rec
        ra, _ = run(lambda a, b, c, d: zA[a:b, c:d], self.HA, self.WA, tile_a, thr_a, keep=True)
        rb, _ = run(lambda a, b, c, d: zB[a:b, c:d], self.HB, self.WB, tile_b, thr_b, keep=True)
        rec, _ = join([(ra, self.offA), (rb, self.offB)], self.cross)
        return rec

    def reference(self, thr_a, thr_b):
        """The same graph in one piece: vertices the ground of both regions, edges the grids' and the pairs."""
        verts, zs = [], []
        for z, off, W in ((self.zA, self.offA, self.WA), (self.zB, self.offB, self.WB)):
            r, c = np.nonzero(z > NO_DATA)
            verts.append(off + r * W + c)
            zs.append(z[r, c])
        gid = np.concatenate(verts)
        z = np.concatenate(zs).astype(np.float32)
        srt = np.argsort(gid)
        gid, z = gid[srt], z[srt]
        idx = {g: i for i, g in enumerate(gid.tolist())}
        nb = [[] for _ in gid]
        for zg, off, W, H in ((self.zA, self.offA, self.WA, self.HA), (self.zB, self.offB, self.WB, self.HB)):
            for g in gid[(gid >= off) & (gid < off + W * H)].tolist():
                r, c = divmod(g - off, W)
                for dy in (-1, 0, 1):
                    for dx in (-1, 0, 1):
                        if dy == 0 and dx == 0:
                            continue
                        rr, cc = r + dy, c + dx
                        if 0 <= rr < H and 0 <= cc < W:
                            q = off + rr * W + cc
                            if q in idx:
                                nb[idx[g]].append(idx[q])
        for a, b in zip(*self.cross):
            nb[idx[int(a)]].append(idx[int(b)])
            nb[idx[int(b)]].append(idx[int(a)])
        ptr = np.zeros(len(gid) + 1, np.int64)
        ptr[1:] = np.cumsum([len(x) for x in nb])
        nbr = np.array([q for x in nb for q in sorted(set(x))] or [0], np.int64)
        ptr[1:] = np.cumsum([len(set(x)) for x in nb])
        order = np.lexsort((gid, -z.astype(np.float64)))
        d_top, d_col, d_isle, d_far, *_ = flood_core(order, z, gid, np.zeros(len(z), np.bool_), ptr, nbr, 0, 0)
        thr = np.where(gid < self.offB, thr_a, thr_b).astype(np.float32)
        top, col = d_top, d_col
        hz = z[top]
        cz = np.where(col >= 0, z[np.maximum(col, 0)], np.nan).astype(np.float32)
        prom = np.where(col >= 0, hz - cz, hz)
        kept = prom >= thr[top]
        far_of = dict(zip(top.tolist(), d_far.tolist()))
        col_of = dict(zip(top.tolist(), col.tolist()))
        kept_set = set(top[kept].tolist())

        def resolve(t):
            # a top below its threshold is passed on to what lies across its own col, as the engine forwards it
            seen = set()
            while t >= 0 and t not in kept_set:
                if t in seen:
                    raise AssertionError('a cycle')
                seen.add(t)
                t = far_of[t] if col_of.get(t, -1) >= 0 else -1
            return t

        sel = np.flatnonzero(kept)
        sel = sel[np.argsort(gid[top[sel]])]
        far = np.array([gid[resolve(far_of[t])] if col_of[t] >= 0 and resolve(far_of[t]) >= 0 else -1
                        for t in top[sel].tolist()], np.int64)
        return dict(top=gid[top[sel]], col=np.where(col[sel] >= 0, gid[np.maximum(col[sel], 0)], -1),
                    hz=hz[sel], cz=cz[sel], far=far)


class JoinTests(unittest.TestCase):
    def check(self, scene, tiles=((60, 20), (16, 7), (7, 5)), thr=(2.0, 5.0)):
        ref = scene.reference(*thr)
        rp, _, _ = walk(ref['top'], ref['col'], ref['hz'], ref['cz'], ref['far'])
        for ta, tb in tiles:
            with self.subTest(tiles=(ta, tb)):
                rec = scene.engine(ta, tb, *thr)
                self.assertEqual(rec['top'].tolist(), ref['top'].tolist(), 'the same tops')
                self.assertEqual(rec['col'].tolist(), ref['col'].tolist(), 'the same key cols')
                np.testing.assert_array_equal(rec['hz'], ref['hz'])
                np.testing.assert_array_equal(rec['cz'], ref['cz'])
                self.assertEqual(rec['far'].tolist(), ref['far'].tolist(), 'the same ground across each col')
                ep, _, _ = walk(rec['top'], rec['col'], rec['hz'], rec['cz'], rec['far'])
                self.assertEqual(ep.tolist(), rp.tolist(), 'the same parents')
                self.assertFalse(rec['border'].any(), 'closed by the sea: nothing unsettled')
                self.assertFalse(rec['weak'].any())
        return ref

    def test_a_blob_of_fine_cells(self):
        for seed in range(3):
            with self.subTest(seed=seed):
                ref = self.check(Scene(seed))
                tops = ref['top']
                self.assertTrue((tops < Scene(seed).offB).any() and (tops >= Scene(seed).offB).any(), 'tops on both grids')
                self.assertGreater(len(ref["top"]), 8)

    def test_other_resolutions(self):
        for f in (2, 5):
            with self.subTest(f=f):
                self.check(Scene(7, f=f), tiles=((200, 30), (13, 6)))

    def test_rough_seam(self):
        # much noise: the two grids disagree at the seam by tens of metres, and cols land on it
        ref = self.check(Scene(11, noise=40.0))
        sc = Scene(11, noise=40.0)
        across = [(c < sc.offB) != (t < sc.offB) for t, c in zip(ref['top'].tolist(), ref['col'].tolist()) if c >= 0]
        self.assertTrue(any(across), 'key cols in the other grid than their tops')

    def test_through_the_store(self):
        sc = Scene(5)
        ref = sc.reference(2.0, 5.0)
        with tempfile.TemporaryDirectory() as d:
            for ta, tb in ((60, 20), (16, 7)):
                rec = sc.engine(ta, tb, 2.0, 5.0, store=d)
                for k in ('top', 'col', 'far'):
                    self.assertEqual(rec[k].tolist(), ref[k].tolist(), k)
                self.assertFalse(rec['border'].any())

    def test_two_blobs_and_a_hole(self):
        HB, WB = 20, 24
        yy, xx = np.mgrid[0:HB, 0:WB]
        blob = (((yy - 6) ** 2 + (xx - 7) ** 2 < 12) | ((yy - 13) ** 2 + (xx - 16) ** 2 < 16)) & \
            ~((yy - 13) ** 2 + (xx - 16) ** 2 < 2)
        self.check(Scene(3, blob=blob))


if __name__ == '__main__':
    unittest.main()
