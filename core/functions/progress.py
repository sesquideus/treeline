"""
The progress callbacks the long computations take, so that they report how far they are
without knowing who listens: a tqdm bar in a management command, nothing in a test.
"""
from collections.abc import Callable

#: `progress(done, total)`: one computation, `done` of `total` units finished.
type Progress = Callable[[int, int], None]

#: `progress(stage, done, total)`: a rebuild of several stages, each counted on its own.
type StageProgress = Callable[[str, int, int], None]
