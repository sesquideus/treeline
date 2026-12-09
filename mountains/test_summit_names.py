"""
The names section of a summit's page: five names unless asked for none or all of them, the
choice swapped in by htmx from `summit-names` (`SummitNamesView`).
"""
from django.test import TestCase
from django.urls import reverse

from core.models.world import Language
from mountains.models import PointName
from mountains.test_factories import make_summit


class NamesTests(TestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        cls.summit = make_summit('Many Names', 2000.0, 49.0, 20.0)
        language = Language.objects.create(iso639_1='xx', country_code='xx', name='Test',
                                           english_name='Test', priority=1)
        for i in range(8):
            PointName.objects.create(point=cls.summit.point, name=f'Name {i}', language=language)
        cls.url = reverse('summit-names', args=[cls.summit.pk])

    def test_the_page_shows_five(self) -> None:
        response = self.client.get(self.summit.get_absolute_url())
        self.assertEqual(len(response.context['names']), 5)
        self.assertEqual(response.context['names_hidden'], 3)
        self.assertContains(response, 'id="names"')
        self.assertContains(response, '3 more')

    def test_the_section_shows_what_it_is_asked(self) -> None:
        for show, count in (('none', 0), ('5', 5), ('all', 8), ('bogus', 5), (None, 5)):
            with self.subTest(show=show):
                response = self.client.get(self.url, {'show': show} if show else {})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(len(response.context['names']), count)
                self.assertEqual(response.context['names_total'], 8)
                # The section alone, for htmx to swap in: no page around it.
                self.assertNotContains(response, '<html')
                self.assertContains(response, f'data-show="{response.context["names_show"]}"', count=2)

    def test_the_choice_in_force_is_pressed(self) -> None:
        html = self.client.get(self.url, {'show': 'all'}).content.decode()
        self.assertRegex(html, r'data-show="all"[^>]*aria-pressed="true"')
        self.assertRegex(html, r'data-show="5"[^>]*aria-pressed="false"')
