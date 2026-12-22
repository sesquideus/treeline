from django import forms
from django.core.cache import cache
from django.db.models import Count
from django.forms import CharField

from core.fields import CountryMultipleChoiceField, CountryPicker, RangeFormField
from core.models import Country
from mountains.models import NamedPoint


class FilterForm(forms.Form):
    countries = CountryMultipleChoiceField(
        queryset=Country.objects.all(),
        to_field_name='code',
        required=False,
        widget=CountryPicker,
    )
    name = CharField(label="Name contains", required=False, help_text="Name")

    # What the country counts count: the cols here, the summits in SummitFilterForm
    counted = 'col'

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Only the countries with something to list, each with how many; the counts are cached per
        # data version (a count over every point is a few hundred milliseconds).
        from mountains.views.cache import versioned_key
        key = versioned_key(f'country-counts:{self.counted}')
        counts = cache.get(key)
        if counts is None:
            # from the countries' join table, inner-joined to the summits (or cols): 0.4 s at 1.8 M summits, where
            # counting from Country through a left join to every point took 2 s
            through = NamedPoint.countries.through
            counts = dict(through.objects.filter(**{f'namedpoint__{self.counted}__isnull': False})
                          .values_list('country__code').annotate(n=Count('pk')).values_list('country__code', 'n'))
            cache.set(key, counts, 24 * 3600)
        chosen = self.data.getlist('countries') if hasattr(self.data, 'getlist') else self.data.get('countries') or []
        chosen = {chosen} if isinstance(chosen, str) else set(chosen)
        countries = [c for c in Country.objects.filter(code__in=set(counts) | chosen)]
        for c in countries:
            c.n = counts.get(c.code, 0)
        field = self.fields['countries']
        field.queryset = Country.objects.filter(code__in=[c.code for c in countries])
        field.widget.choices = [(forms.models.ModelChoiceIteratorValue(c.code, c), c.name) for c in countries]


class SummitFilterForm(FilterForm):
    """
    The mountain list's filters: the shared ones plus the three numeric ranges.

    Kept apart from `FilterForm` because the col list shares that form and applies none of
    these — a rendered filter that the view ignores is worse than a missing one. Units match
    the columns they filter, so isolation is kilometres (as `distance` prints it) while the
    two altitude-derived metrics are metres.
    """
    counted = 'summit'
    altitude = RangeFormField(label="Altitude (m)")
    prominence = RangeFormField(label="Prominence (m)", min_value=0)
    isolation = RangeFormField(label="Isolation (km)", min_value=0)
