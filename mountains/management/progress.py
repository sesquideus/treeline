"""
Progress bars for the management commands: one tqdm bar per stage, on stderr, fed by the
`progress(stage, done, total)` callbacks the rebuilds take (`core.functions.progress`), so the
rebuilds themselves know nothing of tqdm and stay quiet when called from a test or a request.
"""
from collections.abc import Mapping
from typing import Self

from tqdm import tqdm


class Bars:
    """
    A `StageProgress`. `labels`: {stage: (description, unit)}. A stage's bar opens at its first
    report and closes when it reaches its total; `close()` (or leaving the `with`) closes any
    left open.
    """

    def __init__(self, labels: Mapping[str, tuple[str, str]], width: int | None = None) -> None:
        self.labels = labels
        self.width = width or max(len(desc) for desc, _ in labels.values())
        self.bars: dict[str, tqdm] = {}

    def __call__(self, stage: str, done: int, total: int) -> None:
        bar = self.bars.get(stage)
        if bar is None:
            desc, unit = self.labels[stage]
            digits = len(str(total))
            bar = self.bars[stage] = tqdm(
                total=total, desc=desc.ljust(self.width), unit=unit, leave=True,
                bar_format=f'{{desc}} {{percentage:5.1f}} % |{{bar}}| {{n:{digits}d}}/{{total:{digits}d}} '
                           f'[{{elapsed}} < {{remaining}}]')
        bar.update(done - bar.n)
        if done >= total:
            bar.close()

    @staticmethod
    def write(text: str) -> None:
        """A line above the bars, which do not then tear."""
        tqdm.write(text)

    def close(self) -> None:
        for bar in self.bars.values():
            bar.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
