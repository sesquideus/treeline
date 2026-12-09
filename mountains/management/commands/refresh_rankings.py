"""
Rebuild what the summit pages list under "slope to" and "horizon to" (`mountains.rankings`):
the only way it is rebuilt. Run it after an import or a batch of them, after edits, and after
`migrate` on a deploy; until then the pages list the summits as last ranked.
"""
import time

from django.core.management.base import BaseCommand

from mountains.rankings import refresh_rankings


class Command(BaseCommand):
    help = "Rebuild the summits each summit page ranks by slope and by horizon angle."

    def handle(self, **options):
        start = time.time()
        last = {}

        def progress(stage, done, total):
            if done == total or done - last.get(stage, 0) >= 50000:
                last[stage] = done
                self.stdout.write(f'{stage}: {done}/{total} ({time.time() - start:.0f} s)')

        n = refresh_rankings(progress)
        self.stdout.write(self.style.SUCCESS(f'{n} summits in {time.time() - start:.1f} s'))
