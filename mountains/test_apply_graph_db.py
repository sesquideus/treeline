"""
`apply_graph_db`: the box emptied and written from graph_db.py's tops; names, rivers and the summits outside
the box carried over to the new ones.
"""
import io
import json
import os
import tempfile

import numpy as np
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase

from mountains.models import Col, NamedPoint, Note, PointName, River, Summit
from mountains.test_factories import make_col, make_country, make_point, make_summit
from mountains.test_point_names import make_language

D = 0.001
NAN = float('nan')


def graph(folder):
    """ Three new tops: an island high point, a summit under it (proven), one that cannot tell. """
    z = dict(run=np.arange(3), lat=np.array([49.0, 49.1, 49.2]), lon=np.array([19.0, 19.0, 19.0]),
             h=np.array([2000.0, 1500.0, 1000.0]), prom=np.array([2000.0, 600.0, 100.0]),
             region=np.array([0, 0, 2], np.int8),
             col_lat=np.array([NAN, 49.1 + D, 49.2]), col_lon=np.array([NAN, 19.0, 19.003]),
             col_h=np.array([NAN, 900.0, 900.0]), col_region=np.array([-1, 0, 2], np.int8),
             parent=np.array([-1, 0, -1]), flag=np.array([2, 0, 1], np.int8),
             nhp_lat=np.array([NAN, 49.05, 49.15]), nhp_lon=np.array([NAN, 19.0, 19.0]),
             iso=np.array([-1, 0, -1]),
             countries=np.array(['sk', 'sk', 'sk,pl']), source=np.array(['DMR 5.0', 'DMR 5.0', 'GEDTM30 v1.2']),
             alt=np.array([1999.5, 1499.5, 1000.0]), datum=np.array(['Bpv', 'Bpv', 'EGM2008']),
             egm=np.array([2000.0, 1500.0, 1000.0]),
             col_countries=np.array(['', 'sk', 'sk']), col_source=np.array(['', 'DMR 5.0', 'GEDTM30 v1.2']),
             col_alt=np.array([0.0, 899.5, 900.0]), col_datum=np.array(['EGM2008', 'Bpv', 'EGM2008']),
             col_egm=np.array([NAN, 900.0, 900.0]))
    path = os.path.join(folder, 'graph-db.npz')
    np.savez(path, **z)
    meta = dict(box=[-18, -35, 180, 82], keep=[], source='test graph', datums=[], places=True,
                counts=dict(written=3, written_by_region=dict(lidar=2, gap=0, model=1),
                            parents=dict(proven=1), nhn_given=True))
    json.dump(meta, open(os.path.join(folder, 'graph-db.json'), 'w'))
    return path


class ApplyGraphDbTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        get_user_model().objects.create_superuser('admin', 'admin@example.invalid', 'x')
        cls.sk = make_language('sk', 1)
        make_country('sk'), make_country('pl')
        river_mouth = make_point('Ústie', 300.0, 48.0, 18.0)
        cls.river = River.objects.create(mouth=river_mouth)
        cls.old_col = make_col('Staré sedlo', 905.0, 49.1 + D + 0.0005, 19.0, confluence_river=cls.river)
        cls.old = make_summit('Starý vrch', 1490.0, 49.1005, 19.0, key_col=cls.old_col)
        PointName.objects.create(point=cls.old.point, language=cls.sk, name='Starý vrch', local=True)
        cls.river.source_summit = cls.old
        cls.river.save()
        cls.lost = make_summit('Stratený', 700.0, 49.5, 19.5)
        cls.unnamed = make_summit(None, 600.0, 49.6, 19.6)
        # outside the box (South America), its parent the old summit
        cls.outside = make_summit('Afuera', 1000.0, -30.0, -70.0, prominence_parent=cls.old,
                                  key_col=make_col(None, 500.0, -30.01, -70.0))

    def run_it(self, *args):
        folder = tempfile.mkdtemp()
        out = io.StringIO()
        call_command('apply_graph_db', graph(folder), '--review', folder, *args, stdout=out)
        return out.getvalue(), folder

    def test_dry_run_changes_nothing(self):
        text, _ = self.run_it('--dry-run')
        self.assertIn('dry run', text)
        self.assertEqual(Summit.objects.count(), 4)
        self.assertTrue(Summit.objects.filter(pk=self.old.pk).exists())

    def test_the_box_is_rewritten(self):
        text, folder = self.run_it()
        self.assertFalse(Summit.objects.filter(pk__in=[self.old.pk, self.lost.pk, self.unnamed.pk]).exists())
        self.assertEqual(Summit.objects.count(), 4)                    # three new, one outside
        top, mid, low = (Summit.objects.get(point__location__distance_lte=(f'POINT(19.0 {la})', 1))
                         for la in (49.0, 49.1, 49.2))
        self.assertTrue(top.island_high_point)
        self.assertIsNone(top.key_col)
        # the name, its PointName rows: carried to the top within 150 m and 30 m
        self.assertEqual(mid.point.name, 'Starý vrch')
        self.assertEqual(list(mid.point.names.values_list('name', flat=True)), ['Starý vrch'])
        self.assertEqual(mid.point.altitude_datum.code, 'Bpv')
        self.assertEqual(mid.point.height, 1500.0)
        self.assertEqual(mid.prominence_parent, top)
        self.assertEqual(mid.prominence_source.name, 'test graph')
        self.assertEqual(mid.isolation_parent, top)
        self.assertIsNotNone(mid.nearest_higher_point)
        self.assertEqual(sorted(mid.point.countries.values_list('code', flat=True)), ['sk'])
        # cannot tell: no parent, a note saying so
        self.assertIsNone(low.prominence_parent)
        self.assertTrue(Note.objects.filter(point=low.point, text__contains='cannot tell').exists())
        # the river: its col moved to the new key col (within 300 m), its source summit to the new summit
        self.river.refresh_from_db()
        self.assertEqual(self.river.source_summit, mid)
        self.assertEqual(Col.objects.get(confluence_river=self.river), mid.key_col)
        self.assertFalse(Col.objects.filter(pk=self.old_col.pk).exists())
        self.assertEqual(mid.key_col.point.name, 'Staré sedlo')
        # outside: its parent the new summit the old one matched
        self.outside.refresh_from_db()
        self.assertEqual(self.outside.prominence_parent, mid)
        # the unmatched named summit listed
        rows = json.load(open(os.path.join(folder, 'unmatched-names.json')))
        self.assertEqual([r['name'] for r in rows], ['Stratený'])
        self.assertFalse(NamedPoint.objects.filter(name='Stratený').exists())
        self.assertIn('summits deleted: 3', text)

    def test_a_river_col_with_no_new_col_near_stays_plain(self):
        self.old_col.point.location = f'POINT(19.01 49.1)'      # 730 m off
        self.old_col.point.save()
        self.run_it()
        self.assertTrue(Col.objects.filter(pk=self.old_col.pk, confluence_river=self.river).exists())
        self.assertFalse(hasattr(Col.objects.get(pk=self.old_col.pk), 'key_for'))


class ClimbMatchTests(ApplyGraphDbTests):
    """ --climbed: an old name the 150 m / 30 m rule leaves goes to the top its point climbs to, if that is free. """

    def climbed(self, run_index):
        folder = tempfile.mkdtemp()
        path = os.path.join(folder, 'old-climb.json')
        json.dump({str(self.lost.pk): run_index}, open(path, 'w'))
        return path

    def test_the_climbed_top_takes_the_name(self):
        text, folder = self.run_it('--climbed', self.climbed(2))
        self.assertTrue(Summit.objects.filter(point__name='Stratený', point__location__dwithin=(
            'POINT(19.0 49.2)', 0.0001)).exists())
        self.assertNotIn('Stratený', open(os.path.join(folder, 'unmatched-names.json')).read())

    def test_a_taken_top_leaves_it_unmatched(self):
        text, folder = self.run_it('--climbed', self.climbed(1))        # top 1 carries Starý vrch already
        self.assertFalse(NamedPoint.objects.filter(name='Stratený').exists())
        self.assertIn('Stratený', open(os.path.join(folder, 'unmatched-names.json')).read())


class RangeCarryTests(ApplyGraphDbTests):
    def test_a_range_membership_moves_with_its_name(self):
        from mountains.models import SummitRange
        from mountains.test_factories import make_range, make_range_system
        system = make_range_system('test')
        rng = make_range(system, 'Tatry')
        SummitRange.objects.create(summit=self.old, range=rng)
        self.run_it()
        new = Summit.objects.get(point__name='Starý vrch')
        self.assertEqual(list(new.range_memberships.values_list('range_id', 'system_id')), [(rng.pk, system.pk)])



class NoteCarryTests(ApplyGraphDbTests):
    """ The user's own notes move with the name; the pipelines' notes go with the old point. """

    def test_own_notes_move_and_pipeline_notes_go(self):
        import datetime
        admin = get_user_model().objects.get(username='admin')
        mine = Note.objects.create(point=self.old.point, author=admin, text='official 1488 but I do not trust it')
        Note.objects.filter(pk=mine.pk).update(created=datetime.datetime(2026, 5, 4, 12, tzinfo=datetime.timezone.utc))
        Note.objects.create(point=self.old.point, author=admin, text='Found in DMR 5.0 at 1490 m (catchment flood), P 590 m.')
        lost = Note.objects.create(point=self.lost.point, author=admin, text='not sure about the name')
        Note.objects.filter(pk=lost.pk).update(created=datetime.datetime(2026, 4, 18, 9, tzinfo=datetime.timezone.utc))
        text, folder = self.run_it()
        new = Summit.objects.get(point__name='Starý vrch')
        notes = list(Note.objects.filter(point=new.point).values_list('text', 'created'))
        self.assertIn(('official 1488 but I do not trust it',
                       datetime.datetime(2026, 5, 4, 12, tzinfo=datetime.timezone.utc)), notes)
        self.assertFalse(any(t.startswith('Found in') for t, _ in notes))
        # the old summit with no new one to carry its note stays, the note on it
        self.assertTrue(Note.objects.filter(point__name='Stratený', text='not sure about the name').exists())
        self.assertEqual(json.load(open(os.path.join(folder, 'unmatched-notes.json'))), [])

    def test_a_summit_kept_for_its_note_takes_the_climbed_parent(self):
        import datetime
        admin = get_user_model().objects.get(username='admin')
        n = Note.objects.create(point=self.lost.point, author=admin, text='a real top, checked on the ground')
        Note.objects.filter(pk=n.pk).update(created=datetime.datetime(2026, 4, 18, 9, tzinfo=datetime.timezone.utc))
        folder = tempfile.mkdtemp()
        path = os.path.join(folder, 'climbed.json')
        json.dump({str(self.lost.pk): 1}, open(path, 'w'))
        text, _ = self.run_it('--climbed', path)
        self.lost.refresh_from_db()
        self.assertEqual(self.lost.prominence_parent.point.location.y, 49.1)
        self.assertIn('summits kept for their notes: parent from the climb: 1', text)
        self.assertFalse(Summit.objects.filter(pk=self.unnamed.pk).exists())     # no note: gone
