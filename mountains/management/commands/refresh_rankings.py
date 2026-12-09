"""
Rebuild what the summit pages list under "slope to" and "horizon to" (`mountains.rankings`):
the only way it is rebuilt. Run it after an import or a batch of them, after edits, and after
`migrate` on a deploy; until then the pages list the summits as last ranked.

A progress bar for each ranking and one for storing (tqdm, on stderr).
"""
import time
from typing import Any

from django.core.management.base import BaseCommand

from mountains.management.progress import Bars
from mountains.rankings import refresh_rankings

STAGES = {'slope': ('ranking by slope', 'summit'), 'horizon': ('ranking by horizon', 'summit'),
          'store': ('storing', 'summit')}


class Command(BaseCommand):
    help = "Rebuild the summits each summit page ranks by slope and by horizon angle."

    def handle(self, **options: Any) -> None:
        start = time.time()
        with Bars(STAGES) as bars:
            n = refresh_rankings(bars)
        self.stdout.write(self.style.SUCCESS(f'{n} summits in {time.time() - start:.1f} s'))
