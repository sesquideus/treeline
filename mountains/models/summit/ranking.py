from django.contrib.postgres.fields import ArrayField
from django.db import models


class SummitRanking(models.Model):
    """
    The summits a summit's page lists under "slope to" and "horizon to": the pks of the best
    `mountains.rankings.DEPTH` by slope and by horizon angle (no refraction) from this summit,
    best first, lower summits included. Derived data, rebuilt whole by
    `mountains.rankings.refresh_rankings` (`manage.py refresh_rankings`): ranking them live
    means measuring every summit there is, seconds a page.

    Only the order is kept. The page measures the few summits named here for the numbers it
    shows, so those are never stale; which summits are named is, until the next rebuild.

    A side table, as `SummitMapZoom` is: rebuilding it must not count as an edit of the data.
    """
    summit = models.OneToOneField('Summit', primary_key=True, on_delete=models.CASCADE,
                                  related_name='ranking')
    slope = ArrayField(models.BigIntegerField())
    horizon = ArrayField(models.BigIntegerField())

    def __str__(self) -> str:
        return f'ranking of summit #{self.summit_id}'
