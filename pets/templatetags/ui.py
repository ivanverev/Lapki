from django import template
from django.templatetags.static import static
from django.utils.html import format_html

from pets.zones import offset_hint, zone_name

register = template.Library()
register.filter("offset_hint", offset_hint)
register.filter("zone_name", zone_name)


@register.simple_tag
def intake_status(row, as_of):
    return {"state": row.state_at(as_of), "label": row.label_at(as_of)}


@register.simple_tag
def icon(name):
    return format_html(
        '<svg class="icon" aria-hidden="true"><use href="{}#{}"></use></svg>',
        static("vendor/icons.svg"),
        name,
    )


@register.filter
def weight(value):
    return format(value.normalize(), "f").replace(".", ",") if value is not None else "—"
