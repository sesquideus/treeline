from cairn.views import OrderableListView
from django.contrib.gis.measure import D
from django.core.paginator import Paginator
from django.utils.functional import cached_property
from django.db.models import F

from mountains.forms.filter import SummitFilterForm
from mountains.models import NamedPoint, Summit
from mountains.views.cache import CachedPageMixin


class CountedPaginator(Paginator):
    """ A paginator that counts another queryset of the same rows (one Postgres counts faster). """

    def __init__(self, *args, count_queryset=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.count_queryset = count_queryset

    @cached_property
    def count(self):
        return self.count_queryset.count() if self.count_queryset is not None else super().count


def within(qs, name, bounds, convert=float):
    """Apply an inclusive `(low, high)` range to a field or annotation; either end may be None."""
    low, high = bounds
    if low is not None:
        qs = qs.filter(**{f'{name}__gte': convert(low)})
    if high is not None:
        qs = qs.filter(**{f'{name}__lte': convert(high)})
    return qs


class MountainListView(CachedPageMixin, OrderableListView):
    model = Summit
    context_object_name = 'mountains'
    template_name = 'mountains/summit/list/list.html'
    paginate_by = 100

    ORDERING = {
        'name': 'point__name',
        'altitude': 'point__altitude',
        'parent-name': 'prominence_parent__point__name',
        'parent-alt': 'prominence_parent__point__altitude',
        'parent-dist': 'distance_to_parent',
        'prominence': 'prominence',
        'dominance': 'dominance',
        'key-col': 'key_col__point__name',
        'key-col-alt': 'key_col__point__altitude',
        'key-col-dist': 'distance_to_key_col',
        'key-col-slope': 'slope_to_key_col',
        'nhn': 'isolation_parent__point__name',
        'isolation': 'isolation',
        'slope': 'slope',
        'slope-parent': 'slope_parent__point__name',
        'slope-parent-dist': 'dd',
        'slope-parent-alt-diff': 'dh',
        'horizon': ('angle', {'nulls': 'first'}),
        'horizon-parent': 'horizon_parent__point__name',
        'horizon-parent-dist': 'distance_to_horizon',
    }

    def parse_get_arguments(self):
        super().parse_get_arguments()
        self.filter_form = SummitFilterForm(self.request.GET or None)
        self.filter_form.is_valid()  # all fields are optional, so this just populates cleaned_data

    def get_queryset(self):
        qs = (Summit.objects
            .with_point()
            .with_prominence()
            .with_distance_to_key_col()
            .with_slope_to_key_col()
            .with_isolation()
            .with_slope_parent()
            .with_horizon_parent()
            .with_countries()
            .with_full_name()
            # the countries of every peak a row refers to: shown where they differ from the row's own
            .prefetch_related('key_col__point__countries', 'prominence_parent__point__countries',
                              'isolation_parent__point__countries', 'slope_parent__point__countries',
                              'horizon_parent__point__countries')
        )

        data = getattr(self.filter_form, 'cleaned_data', {})
        if countries := data.get('countries'):
            # As a subquery, not a join: the join through the countries table can repeat a
            # row, and the DISTINCT that removed the repeats made Postgres compute every
            # annotation for every match instead of for the one page shown (0.5 s per query,
            # twice, for Slovakia's 8000 summits).
            qs = qs.filter(point__in=NamedPoint.objects.filter(countries__in=countries))
        if name := data.get('name'):
            qs = qs.filter(point__name__icontains=name)
        if altitude := data.get('altitude'):
            qs = within(qs, 'point__altitude', altitude)
        if prominence := data.get('prominence'):
            # Both metric filters drop the summits whose metric is NULL — no key col means no
            # prominence, no nearest higher point means no isolation (Everest has neither).
            qs = within(qs, 'prominence', prominence)
        if isolation := data.get('isolation'):
            # `isolation` is a Distance annotation, so its bounds have to be measures too;
            # the form takes kilometres because that is what the column shows.
            qs = within(qs, 'isolation', isolation, convert=lambda km: D(km=km))

        # the page: an inner join to the point (every summit has one). With the left join Django makes of the nullable
        # one-to-one, Postgres sorted all 1.8 M rows for a page (1.4 s); this way it walks the altitude index (33 ms).
        # The count: without it, where Postgres leaves the left joins out (0.03 s, against 0.3 s inner-joined).
        self.count_queryset = qs
        self.queryset = qs.filter(point__isnull=False)
        return super().get_queryset()

    def get_paginator(self, queryset, per_page, orphans=0, allow_empty_first_page=True, **kwargs):
        return CountedPaginator(queryset, per_page, orphans=orphans, allow_empty_first_page=allow_empty_first_page,
                                count_queryset=getattr(self, 'count_queryset', None), **kwargs)

    def get_ordering(self):
        """
        The requested ordering, or the model's, with the pk as the last tiebreak. Paged, an
        ordering has to be total: two summits of one altitude, or the many with no isolation,
        may otherwise come back in a different order on the next request, and one of them
        appears on two pages while another appears on none.
        """
        ordering = super().get_ordering() or list(Summit._meta.ordering)
        return [*ordering, F('pk').asc()]

    def get_context_data(self, **kwargs):
        return super().get_context_data(**kwargs) | {
            'filter_form': self.filter_form,
        }
