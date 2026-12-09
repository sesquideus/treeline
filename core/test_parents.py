"""
`core.functions.parents`: the branch-and-bound slope and horizon parents must be exactly those
of the exhaustive search the admin actions used to run (every summit against every other).
"""
import math
import random
from collections.abc import Callable

from django.test import SimpleTestCase
from geographiclib.geodesic import Geodesic

from core.functions.parents import (angle, horizon_parents, horizon_rankings, slope, slope_parents,
                                    slope_rankings)


type Summits = list[tuple[int, float, float, float]]


def brute(summits: Summits, score: Callable[[float, float, float], float],
          positive: bool) -> dict[int, int | None]:
    out: dict[int, int | None] = {}
    for k, lat, lon, h in summits:
        best, best_score = None, -math.inf
        for q, qlat, qlon, qh in summits:
            if q == k or qh <= h:
                continue
            s = score(h, qh, Geodesic.WGS84.Inverse(lat, lon, qlat, qlon)['s12'])
            if s > best_score:
                best, best_score = q, s
        if best is None or (positive and best_score <= 0):
            out[k] = None
        else:
            out[k] = best
    return out


def scatter(seed: int, n: int, lat: tuple[float, float] = (-90, 90), lon: tuple[float, float] = (-180, 180),
            cluster: tuple[float, float, float] | None = None) -> Summits:
    rnd = random.Random(seed)
    out = []
    for k in range(n):
        if cluster:
            clat, clon, spread = cluster
            la, lo = clat + rnd.gauss(0, spread), clon + rnd.gauss(0, spread)
            if abs(la) > 90:          # over the pole, not piled up on it
                la, lo = math.copysign(180, la) - la, lo + 180
            lo = (lo + 180) % 360 - 180
        else:
            la, lo = rnd.uniform(*lat), rnd.uniform(*lon)
        out.append((k, la, lo, round(rnd.uniform(0, 5000), 1)))
    return out


class ExactTests(SimpleTestCase):
    def check(self, summits: Summits) -> None:
        mine = {k: p for k, (p, _) in slope_parents(summits).items()}
        self.assertEqual(mine, brute(summits, slope, positive=False), 'slope parents')
        for k in (0.0, 0.14):
            mine = {key: p for key, (p, _) in horizon_parents(summits, refraction=k).items()}
            self.assertEqual(mine, brute(summits, angle(k), positive=True), f'horizon parents at k={k}')

    def test_the_whole_globe(self) -> None:
        for seed in range(3):
            with self.subTest(seed=seed):
                self.check(scatter(seed, 300))

    def test_a_dense_range(self) -> None:
        for seed in range(3):
            with self.subTest(seed=seed):
                self.check(scatter(seed, 400, cluster=(49.2, 20.0, 0.3)))

    def test_across_the_antimeridian_and_at_a_pole(self) -> None:
        for cluster in ((65.0, 180.0, 2.0), (-89.0, 0.0, 1.5), (89.5, 45.0, 0.5)):
            with self.subTest(cluster=cluster):
                self.check(scatter(7, 300, cluster=cluster))

    def test_equal_heights_and_the_highest_summit(self) -> None:
        summits = scatter(3, 200, cluster=(46.5, 9.0, 0.5))
        summits = [(k, la, lo, float(int(h / 500) * 500)) for k, la, lo, h in summits]   # many ties
        top = max(summits, key=lambda s: s[3])[0]
        result = slope_parents(summits)
        self.assertIsNone(result[top][0])
        for k, (p, _) in result.items():
            if p is not None:
                self.assertGreater(dict((s[0], s[3]) for s in summits)[p], dict((s[0], s[3]) for s in summits)[k])

    def test_only_some(self) -> None:
        summits = scatter(5, 300, cluster=(46.5, 9.0, 1.0))
        some = slope_parents(summits, keys=[1, 2, 3])
        self.assertEqual(set(some), {1, 2, 3})
        self.assertEqual({k: p for k, (p, _) in some.items()},
                         {k: p for k, p in brute(summits, slope, False).items() if k in (1, 2, 3)})


def geodesics(summits: Summits) -> dict[tuple[int, int], float]:
    return {(a[0], b[0]): Geodesic.WGS84.Inverse(a[1], a[2], b[1], b[2])['s12']
            for a in summits for b in summits if a[0] != b[0]}


def brute_top(summits: Summits, score: Callable[[float, float, float], float], k: int,
              apart: dict[tuple[int, int], float]) -> dict[int, list[tuple[float, int]]]:
    """ The best k scores from each summit over every other, lower ones included, best first. """
    out = {}
    for key, _, _, h in summits:
        scores = [(score(h, qh, apart[key, q]), q) for q, _, _, qh in summits
                  if q != key and apart[key, q] > 0]
        out[key] = sorted(scores, key=lambda s: -s[0])[:k]
    return out


class RankingTests(SimpleTestCase):
    """ `slope_rankings` / `horizon_rankings`: the best k of the exhaustive search, scores and all. """
    K = 26

    def check(self, summits: Summits, k: int = K) -> None:
        apart = geodesics(summits)
        for name, mine, score in (('slope', slope_rankings(summits, k), slope),
                                  ('horizon', horizon_rankings(summits, k), angle(0.0)),
                                  ('horizon k=0.14', horizon_rankings(summits, k, refraction=0.14), angle(0.14))):
            truth = brute_top(summits, score, k, apart)
            self.assertEqual(set(mine), set(truth), name)
            for key in truth:
                got = mine[key]
                # Ties may come in either order: the scores must match one for one, and the
                # summits wherever the score is not tied.
                self.assertEqual(len(got), len(truth[key]), f'{name} of {key}')
                for (s, _), (q, t) in zip(truth[key], got):
                    self.assertAlmostEqual(s, t, delta=1e-9 * max(1.0, abs(s)), msg=f'{name} of {key}')
                tied = {s for s, _ in truth[key] if sum(1 for u, _ in truth[key] if u == s) > 1}
                self.assertEqual([q for s, q in truth[key] if s not in tied],
                                 [q for q, t in got if t not in tied], f'{name} of {key}')

    def test_the_whole_globe(self) -> None:
        for seed in range(2):
            with self.subTest(seed=seed):
                self.check(scatter(seed, 250))

    def test_a_dense_range(self) -> None:
        for seed in range(2):
            with self.subTest(seed=seed):
                self.check(scatter(seed, 300, cluster=(49.2, 20.0, 0.3)))

    def test_a_range_and_its_plain(self) -> None:
        # Low summits far from the high ones: most of a low summit's best are lower than it,
        # and a high summit sees all of its best below the horizon.
        hills = [(k + 1000, la, lo, h / 20) for k, la, lo, h in scatter(4, 150, cluster=(47.5, 19.0, 1.5))]
        self.check(scatter(4, 150, cluster=(46.5, 9.0, 0.4)) + hills)

    def test_across_the_antimeridian_and_at_a_pole(self) -> None:
        for cluster in ((65.0, 180.0, 2.0), (-89.0, 0.0, 1.5)):
            with self.subTest(cluster=cluster):
                self.check(scatter(7, 250, cluster=cluster))

    def test_ties_and_a_shared_spot(self) -> None:
        summits = scatter(3, 200, cluster=(46.5, 9.0, 0.5))
        summits = [(k, la, lo, float(int(h / 500) * 500)) for k, la, lo, h in summits]
        summits.append((999, summits[0][1], summits[0][2], 1234.0))     # on summit 0's spot
        self.check(summits)
        self.assertNotIn(999, [q for q, _ in slope_rankings(summits, 300)[0]])

    def test_fewer_than_k(self) -> None:
        summits = scatter(1, 10)
        self.check(summits, k=26)

    def test_only_some(self) -> None:
        summits = scatter(5, 300, cluster=(46.5, 9.0, 1.0))
        some = slope_rankings(summits, 5, keys=[1, 2, 3])
        self.assertEqual(set(some), {1, 2, 3})
