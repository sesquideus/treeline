import math

from django.contrib.gis.db import models
from django.contrib.gis.db.models.functions import Distance
from django.core.exceptions import ValidationError
from django.db.models import Prefetch, F, Value, Q, CharField
from django.db.models.functions import Concat, Coalesce
from django.urls import reverse
from django.utils.html import format_html

from mountains.models.base import GeoModel
from mountains.models.col import Col


def summit_dict(summit):
    """
    A summit as the river popup wants it, or None.

    `Summit.point` is nullable, so a summit without one yields None rather than a label
    with a hole in it. `pk` is a **Summit** pk — `static/js/map.js` builds `/summit/<pk>/`
    from it and looks it up in the summit skeleton, and both go quietly wrong if anything
    else is put here.
    """
    if summit is None or summit.point is None:
        return None
    return {'pk': summit.pk, 'name': summit.point.display_name(),
            'alt': summit.point.altitude}


def point_dict(point):
    """
    A named point as the river popup wants it, or None.

    `pk` is a **NamedPoint** pk, and `summit` the pk of the Summit that point belongs to if
    it is one at all. They are kept apart on purpose: the popup links through the point, but
    the hover highlight can only find a marker in the summit skeleton, which carries summit
    pks and nothing else. Collapsing the two would build `/summit/<namedpoint pk>/` — a URL
    that resolves to an unrelated mountain rather than 404ing.

    `getattr` rather than a try/except: Django's `RelatedObjectDoesNotExist` subclasses
    `AttributeError` precisely so a missing reverse one-to-one reads as absent.
    """
    if point is None:
        return None
    summit = getattr(point, 'summit', None)
    return {'pk': point.pk, 'summit': summit.pk if summit else None,
            'name': point.display_name(), 'alt': point.altitude}


class RiverQuerySet(models.QuerySet):
    def with_source(self):
        return self.select_related('source').prefetch_related('source__names')

    def with_parent(self):
        return self.select_related('parent').prefetch_related('parent__source__names')

    def with_mouth(self):
        """
        Where the river ends. `to_dict()` reads the position and altitude through it, so
        without this the flat endpoint is a query per river.
        """
        return self.select_related('mouth')

    def with_source_summit(self):
        """The dominant peak above the source — a catalogued summit, and its point."""
        return self.select_related('source_summit__point')

    def with_watershed_high_point(self):
        """
        The highest ground in the basin, which is a `NamedPoint` and need not be a summit at
        all — that is the whole reason it is not a `Summit` FK.

        The `__summit` hop is a *reverse* one-to-one, and it is what lets `point_dict()` say
        whether the point is a summit without a query per river.
        """
        return self.select_related('watershed_high_point__summit')

    def with_full_name(self):
        return self.annotate(
            full_name=Concat(
                F('source__name'),
                Value(' ('),
                F('source__altitude'),
                Value(')'),
                output_field=CharField(),
            )
        )

    def with_displacement(self):
        return self.annotate(
            displacement=Distance('source__location', 'mouth__location'),
        )

    def with_tributaries(self):
        return self.prefetch_related(
            Prefetch(
                'tributaries',
                queryset=River.objects.with_source().with_full_name().order_by('-mouth__altitude'),
            )
        )

    def with_branches(self):
        """Rivers that bifurcate off this one; their sources are junctions on it."""
        return self.prefetch_related(
            Prefetch(
                'branches',
                queryset=River.objects.with_source().with_full_name().order_by('-source__altitude'),
            )
        )

    def with_cols(self):
        return self.prefetch_related(
            Prefetch(
                'cols',
                # The point too: the river page's table prints each col's name and altitude.
                queryset=Col.objects.with_minor().select_related('point').order_by('-depth'),
            )
        )

    def with_direct_length(self):
        return self.annotate(
            direct_length=Distance('source__location', 'mouth__location'),
        )

    def with_db_status(self):
        return self.annotate(
            complete=(
                Q(source__location__isnull=False) & Q(source__altitude__isnull=False) &
                Q(mouth__isnull=False) & Q(mouth__altitude__isnull=False) & Q(mouth_side__isnull=False) &
                Q(parent__isnull=False) & Q(watershed_high_point__isnull=False) &
                (Q(source_summit__isnull=False) | Q(branches_off__isnull=False))
            ),
        )


class River(GeoModel):
    MOUTH_CHOICES = (
        ('L', 'left'),      # Left tributary
        ('R', 'right'),     # Right tributary
        ('O', 'other'),     # Not decidable
        ('S', 'sea'),       # Reaches the sea, so no bank to name
    )

    source = models.OneToOneField('NamedPoint', on_delete=models.SET_NULL, null=True, blank=True, related_name='+')

    source_summit = models.ForeignKey('Summit', on_delete=models.SET_NULL, null=True, blank=True,
                                      related_name='rivers',
                                      help_text='Dominant up-slope summit from the source')
    # A NamedPoint and not a Summit: the highest ground in a basin is often a named point
    # nobody has catalogued as a summit. When it is one, `point.summit` gives it back.
    watershed_high_point = models.ForeignKey('NamedPoint', on_delete=models.SET_NULL,
                                             null=True, blank=True, related_name='drains',
                                             help_text='Highest point within the watershed')

    branches_off = models.ForeignKey('River', on_delete=models.SET_NULL, null=True, blank=True,
                                     default=None,
                                     related_name='branches',
                                     help_text='Set if the source is a branch off another river')

    #: Where the river ends — its confluence with the parent, or the sea.
    #:
    #: A `NamedPoint` and not a loose point plus altitude, so the junction can carry the
    #: countries it sits in and, where the river changes name there, that name. Symmetric
    #: with `source`, which has always been one.
    #:
    #: A ForeignKey rather than a OneToOne because a mouth is a *place*, and two rivers can
    #: end at the same one: Kňazov potok joins Lomniansky potok exactly where Lomniansky
    #: potok joins Neresnica. One row for that junction means one set of countries and one
    #: name, instead of two rows to keep in step by hand.
    mouth = models.ForeignKey('NamedPoint', on_delete=models.SET_NULL, null=True, blank=True,
                              related_name='mouths')
    mouth_side = models.CharField(max_length=1, choices=MOUTH_CHOICES, null=True, blank=True)

    #: The mark shown for each `mouth_side`: a sprite id in
    #: `mountains/blocks/mouth-side-sprite.html`, and the wording behind it.
    #:
    #: A drawing of the confluence rather than a character: Unicode has no glyph for "a
    #: confluence with the minor stream on the left", and the arrows that come closest say
    #: only a direction, which is not the thing being recorded.
    #:
    #: The picture is one thick line of constant width for the main river, a thin one for
    #: the tributary, and an arrowhead where the two meet so the direction of flow is not
    #: in doubt either. The main line is centred and runs the full height of the glyph, so
    #: a column of these reads as one river with tributaries arriving from alternating
    #: sides rather than as a row of separate pictures.
    #:
    #: The water flows **up** the picture, and that is what makes the marks literal. Left
    #: and right bank are named facing downstream; face that way over a map with downstream
    #: toward the top and your left hand points across to the picture's left — so a
    #: left-bank tributary is drawn arriving from the left, with no mental flip in between.
    #: It also puts the parent above its tributaries and the sea at the top, which is how
    #: every other tree here is drawn. The sprite defines the left-bank shape and mirrors
    #: it to get the right.
    #:
    #: `None` for `mouth_side` is not the same as 'O' — 'O' records that the side was looked
    #: at and could not be decided, `None` that nobody has looked.
    MOUTH_SIDE_MARKS = {
        'L': ('left', 'joins from the left bank, looking downstream'),
        'R': ('right', 'joins from the right bank, looking downstream'),
        'O': ('undecided', 'joins, but the bank could not be decided'),
        'S': ('sea', 'reaches the sea, so neither bank applies'),
    }

    parent = models.ForeignKey('River', on_delete=models.CASCADE, null=True, blank=True, related_name='tributaries')

    objects = RiverQuerySet.as_manager()

    #: m a mouth may lie below its parent's, in EGM2008: junctions at sea level are given as 0 m in
    #: whichever datum their source used, and those zeros lie up to a few decimetres apart in EGM2008
    MOUTH_TOLERANCE = 0.5

    def _check_mouth_altitude(self):
        if not (self.parent and self.mouth and self.parent.mouth):
            return
        if self.mouth.height < self.parent.mouth.height - self.MOUTH_TOLERANCE:
            raise ValidationError({
                'mouth': (
                    f'{self.name()} mouth ({self.mouth.height:.1f} m) '
                    f'must not be lower than the mouth of its parent '
                    f'{self.parent.name()} ({self.parent.mouth.height:.1f} m).'
                )
            })

    def clean(self):
        super().clean()
        self._check_mouth_altitude()

    def __str__(self):
        if self.source:
            if self.source.name:
                return f"{self.source.name}"
            else:
                return f"unnamed river ({self.source.location.y:.6f}° {self.source.location.x:.6f}°)"
        else:
            return f"unsourced river"

    def name(self):
        return f"{self.source.name}"

    def confluence_name(self):
        return f"{self.source.name} → {self.parent.source.name}"

    def get_absolute_url(self):
        return reverse('river-detail', kwargs={'pk': self.pk})

    def mouth_side_mark(self):
        """
        The sprite to draw and the wording behind it, or `None` while the side is unrecorded.

        `code` is half of a contract with `static/js/map.js`, which builds the same `<use>`
        reference for the popup: both spell the sprite id `mouth-side-{code}`, and the ids
        themselves live in `mountains/blocks/mouth-side-sprite.html`.
        """
        mark = self.MOUTH_SIDE_MARKS.get(self.mouth_side)
        return {'code': mark[0], 'title': mark[1]} if mark else None

    def mouth_side_abbr(self):
        """`mouth_side_mark()` as the markup the templates print, or nothing at all."""
        mark = self.mouth_side_mark()
        if mark is None:
            return ''
        return format_html(
            '<abbr title="{}"><svg class="mouth-side" role="img">'
            '<use href="#mouth-side-{}"></use></svg></abbr>',
            mark['title'], mark['code'])

    def mouth_side_abbr_down(self):
        """
        `mouth_side_abbr()` for a list running downstream: the water flowing down the mark
        (the sprite's `-down` variants). An unrecorded side still gets a mark, a plain one,
        so a column of them reads as one continuous flow.
        """
        mark = self.mouth_side_mark()
        code, title = ((mark['code'], mark['title']) if mark
                       else ('unrecorded', 'joins; the bank is not recorded yet'))
        return format_html(
            '<abbr title="{} {}"><svg class="mouth-side" role="img">'
            '<use href="#mouth-side-{}-down"></use></svg></abbr>',
            self, title, code)

    def to_dict(self):
        return {
            'pk': self.pk,
            'name': self.__str__(),
            # A river is named by its source point, so are its names in other languages.
            'local_names': self.source.local_names() if self.source else [],
            'source': {
                'lat': self.source.location.y,
                'lon': self.source.location.x,
                'alt': self.source.altitude,
            },
            'parent': {
                'name': self.parent.source.name,
                'id': self.parent_id,
            } if self.parent else None,
            'mouth': {
                'lat': self.mouth.location.y,
                'lon': self.mouth.location.x,
                'alt': self.mouth.altitude,
                'pk': self.mouth.pk,
                'name': self.mouth.name,
            } if self.mouth and self.mouth.location else None,
            # Which bank of the parent this one joins; the popup prints it beside the
            # parent's name, so it travels whether or not the mouth has coordinates.
            'mouth_side': self.mouth_side_mark(),
            # The two landmarks a river names: the peak above its source, and the highest
            # point of the basin it drains. Different claims, usually different places, and
            # different kinds of object — see `summit_dict` and `point_dict`.
            'source_summit': summit_dict(self.source_summit),
            'watershed_high_point': point_dict(self.watershed_high_point),
        }

    def get_waypoints(self):
        """
        Get an ordered list of waypoints for this river.

        Between the source and the mouth the channel passes two kinds of junction: the
        mouths of its tributaries, and — where the river bifurcates — the sources of the
        rivers that branch off it. Both are ordered together by descending altitude, the
        order in which the water reaches them; taking only the tributaries would drop a
        bifurcation out of the polyline entirely.

        The related managers are read with `.all()` and filtered in Python so that a
        caller who prefetched them (`with_tributaries().with_branches()`) pays no extra
        query per river.
        """
        return [point.location for point in self.course()]

    def course(self, enter=None, leave=None):
        """
        The `NamedPoint`s along the channel, in the order the water reaches them: source,
        junctions, mouth (see `get_waypoints()`). With `enter` and `leave` — point pks, such
        as the mouth of a tributary — only the stretch between them; an end not on the
        course is left open.
        """
        # Ties in altitude are broken by position: tributaries and branches come from the
        # database in no particular order (a River has none), and a stable sort would carry
        # that order into the line — the same river drawn differently from one load to the next.
        junctions = [
            trib.mouth
            for trib in self.tributaries.all()
            if trib.mouth and trib.mouth.location
        ] + [
            branch.source
            for branch in self.branches.all()
            if branch.source is not None and branch.source.location is not None
        ]
        # An unknown altitude sorts first, which is what NULLS FIRST gave us under the
        # previous `order_by('-mouth__altitude')`.
        junctions.sort(key=lambda point: (math.inf if point.altitude is None else point.altitude,
                                          point.location.x, point.location.y),
                       reverse=True)

        points = []
        if self.source and self.source.location:
            points.append(self.source)
        points.extend(junctions)
        if self.mouth and self.mouth.location:
            points.append(self.mouth)

        pks = [point.pk for point in points]
        start = pks.index(enter) if enter in pks else 0
        end = len(pks) - 1 - pks[::-1].index(leave) if leave in pks else len(pks) - 1
        return points[start:end + 1]

    def to_geojson(self):
        waypoints = self.get_waypoints()

        if len(waypoints) < 2:
            return None
        else:
            return {
                'type': 'Feature',
                'geometry': {
                    'type': 'LineString',
                    'coordinates': [[p.x, p.y] for p in waypoints],
                },
                'properties': {
                    'type': 'river',
                    **self.to_dict(),
                }
            }
