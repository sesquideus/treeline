from django.db import models

from cairn.models import AdminModel


class Country(AdminModel):
    class Meta:
        verbose_name_plural = 'Countries'
        ordering = ['name']

    code = models.SlugField(max_length=3, unique=True)
    name = models.CharField(max_length=30)
    full_name = models.CharField(max_length=255, unique=True)
    english_name = models.CharField(max_length=255, unique=True)
    # Where it is, for grouping (the list filters): Natural Earth's continent and UN subregion
    continent = models.CharField(max_length=32, blank=True, default='')
    region = models.CharField(max_length=64, blank=True, default='')

    def __str__(self):
        return f"{self.code} - {self.name}"


class Language(models.Model):
    class Meta:
        ordering = ['priority', 'english_name']

    # The code OpenStreetMap's name:<code> keys use: ISO 639-1 where a language has one, else ISO 639-3
    # (fur, lld, gsw), as BCP 47 does. The field keeps its name; 8 leaves room for a script or region subtag.
    iso639_1 = models.SlugField(max_length=8, unique=True)
    iso639_3 = models.SlugField(max_length=3, unique=True, null=True, blank=True) # FixMe for now can be empty
    country_code = models.SlugField(max_length=2)

    name = models.CharField(max_length=64, unique=True)
    english_name = models.CharField(max_length=64, unique=True)
    priority = models.PositiveSmallIntegerField()

    def __str__(self):
        return self.english_name


