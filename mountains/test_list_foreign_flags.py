"""
The summit list shows the flags of a peak a row refers to (key col, parents) where its countries are
not the row's own.
"""
from django.test import TestCase
from django.urls import reverse

from core.templatetags.countries import foreign_flags
from mountains.test_factories import make_col, make_country, make_summit


class ForeignFlagsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.sk, cls.pl = make_country('sk'), make_country('pl')
        cls.parent = make_summit('Parent', 2000, 49.20, 20.00)
        cls.parent.point.countries.set([cls.pl])
        cls.col = make_col('Saddle', 1500, 49.21, 20.01)
        cls.col.point.countries.set([cls.sk])
        cls.child = make_summit('Child', 1800, 49.22, 20.02, key_col=cls.col, prominence_parent=cls.parent)
        cls.child.point.countries.set([cls.sk])

    def test_other_country_shows_its_flag(self):
        self.assertIn('alt="pl"', foreign_flags(self.parent, self.child))

    def test_same_country_shows_nothing(self):
        self.assertEqual(foreign_flags(self.col, self.child), '')

    def test_a_shared_border_peak_shows_both(self):
        self.parent.point.countries.set([self.pl, self.sk])
        out = foreign_flags(self.parent, self.child)
        self.assertIn('alt="pl"', out)
        self.assertIn('alt="sk"', out)

    def test_missing_shows_nothing(self):
        self.assertEqual(foreign_flags(None, self.child), '')

    def test_the_list_row(self):
        html = self.client.get(reverse('mountain-list')).content.decode()
        row = html[html.index('Child'):]
        row = row[:row.index('</tr>')]
        self.assertIn('alt="pl"', row)                  # the parent across the border
        self.assertEqual(row.count('foreign-flags'), 1)  # the col is in the row's own country
