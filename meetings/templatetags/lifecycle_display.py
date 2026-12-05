from django import template


register = template.Library()


@register.filter
def lifecycle_label(status):
    return 'Signing Locked' if status == 'Archived' else status
