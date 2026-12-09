"""
Slope and horizon parents of every summit (or those given), by branch and bound
(`mountains.slope_horizon`): seconds where the exhaustive admin actions took days.

    uv run python manage.py compute_slope_horizon                    # all three, every summit
    uv run python manage.py compute_slope_horizon --kind slope --pk 62 63

A progress bar for the search and one for storing (tqdm, on stderr).
"""
import time
from typing import Any

from django.core.management.base import BaseCommand, CommandParser

from mountains.management.progress import Bars
from mountains.models import Summit
from mountains.slope_horizon import KINDS, compute

STAGES = {'search': 'searching', 'store': 'storing'}


class Command(BaseCommand):
    help = 'Compute slope and horizon parents (all summits are candidates).'

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument('--kind', choices=list(KINDS), action='append',
                            help='which parent (default: all three); may be repeated')
        parser.add_argument('--pk', type=int, nargs='+', help='only these summits\' parents')

    def handle(self, kind: list[str] | None = None, pk: list[int] | None = None, **options: Any) -> None:
        summits = Summit.objects.filter(pk__in=pk) if pk else None
        width = max(len(k) for k in KINDS) + 1 + max(len(v) for v in STAGES.values())
        for k in kind or list(KINDS):
            start = time.time()
            with Bars({stage: (f'{k} {verb}', 'summit') for stage, verb in STAGES.items()},
                      width) as bars:
                changed = compute(k, summits, progress=bars,
                                  say=lambda text, k=k: bars.write(f'{k}: {text}'))
            self.stdout.write(self.style.SUCCESS(f'{k}: {len(changed)} changed in {time.time() - start:.0f} s'))
