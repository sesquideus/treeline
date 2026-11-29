from django import template
from django.utils.safestring import mark_safe

register = template.Library()


@register.filter
def flag(code):
    if not code or len(code) != 2:
        return ''
    return mark_safe(f'<img class="flag" src="https://flagpedia.net/data/flags/mini/{code}.png" alt="{code}"/>')
    return ''.join(chr(0x1F1E6 + ord(c) - ord('A')) for c in code.upper())


@register.filter
def flags(point):
    return mark_safe(''.join([flag(country.code) for country in point.countries.all()]))


@register.simple_tag()
def flaglet(code: str):
    return mark_safe(f'<img class="flag" src="https://flagpedia.net/data/flags/mini/{code}.png" alt="{code}"/>')


@register.filter
def foreign_flags(other, own):
    """
    The flags of `other` (a point, or a summit or col wrapping one) where its countries are not the
    countries of `own` (the summit whose row it is): a parent across a border shows where it stands.
    Nothing where both have the same countries, or either is missing.
    """
    other = getattr(other, 'point', other)
    own = getattr(own, 'point', own)
    if other is None or own is None:
        return ''
    theirs = [c.code for c in other.countries.all()]
    if not theirs or set(theirs) == {c.code for c in own.countries.all()}:
        return ''
    return mark_safe('<span class="flags foreign-flags">' + ''.join(flag(code) for code in theirs) + '</span>')
