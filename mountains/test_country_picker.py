"""
The country filter on the lists (core.fields.CountryPicker): only the countries with something to
list, each with its count, grouped by continent and region; the query string stays as it was.
"""
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse

from core.models import Country
from mountains.forms.filter import FilterForm, SummitFilterForm
from mountains.test_factories import make_col, make_country, make_summit


class CountryPickerTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.sk = make_country('sk', 'Slovensko')
        cls.pl = make_country('pl', 'Polska')
        cls.at = make_country('at', 'Österreich')
        cls.fj = make_country('fj', 'Fiji')            # nothing in it
        Country.objects.filter(code__in=['sk', 'pl']).update(continent='Europe', region='Eastern Europe')
        Country.objects.filter(code='at').update(continent='Europe', region='Western Europe', english_name='Austria')
        Country.objects.filter(code='fj').update(continent='Oceania', region='Melanesia')
        for i, (c, lat) in enumerate([(cls.sk, 49.1), (cls.sk, 49.2), (cls.pl, 49.3), (cls.at, 47.1)]):
            s = make_summit(f'S{i}', 1000.0 + i, lat, 20.0, key_col=make_col(None, 500.0, lat - 0.01, 20.0))
            s.point.countries.add(c)
        cls.sk_col = make_col('Sedlo', 800.0, 49.15, 20.0)
        cls.sk_col.point.countries.add(cls.sk)

    def setUp(self):
        cache.clear()

    def context(self, form):
        bound = form['countries']
        return bound.field.widget.get_context('countries', bound.value(), {'id': 'id_countries'})

    def test_only_countries_with_summits_with_their_counts(self):
        ctx = self.context(SummitFilterForm())
        found = {o['code']: o['n'] for c in ctx['groups'] for r in c['regions'] for o in r['options']}
        self.assertEqual(found, {'sk': 2, 'pl': 1, 'at': 1})

    def test_the_col_list_counts_cols(self):
        ctx = self.context(FilterForm())
        found = {o['code']: o['n'] for c in ctx['groups'] for r in c['regions'] for o in r['options']}
        # every summit's key col is unnamed and has no country; only Sedlo counts
        self.assertEqual(found, {'sk': 1})

    def test_grouped_by_continent_and_region(self):
        ctx = self.context(SummitFilterForm())
        europe = ctx['groups'][0]
        self.assertEqual(europe['name'], 'Europe')
        self.assertEqual([r['name'] for r in europe['regions']], ['Eastern Europe', 'Western Europe'])
        self.assertEqual([o['code'] for o in europe['regions'][0]['options']], ['pl', 'sk'])

    def test_a_chosen_country_stays_even_when_empty(self):
        form = SummitFilterForm({'countries': ['fj']})
        self.assertTrue(form.is_valid())
        ctx = self.context(form)
        fiji = [o for c in ctx['groups'] for r in c['regions'] for o in r['options'] if o['code'] == 'fj']
        self.assertEqual(len(fiji), 1)
        self.assertTrue(fiji[0]['checked'])
        self.assertEqual(fiji[0]['n'], 0)

    def test_searchable_by_both_names_without_diacritics(self):
        ctx = self.context(SummitFilterForm())
        austria = ctx['groups'][0]['regions'][1]['options'][0]
        self.assertEqual(austria['search'].split(), ['osterreich', 'austria', 'at'])

    def test_the_list_filters_by_the_same_query_string(self):
        response = self.client.get(reverse('mountain-list'), {'countries': ['pl', 'at']})
        self.assertEqual(response.status_code, 200)
        names = sorted(m.point.name for m in response.context['mountains'])
        self.assertEqual(names, ['S2', 'S3'])
        self.assertContains(response, 'value="pl" checked')
        self.assertContains(response, 'country-picker.js')
