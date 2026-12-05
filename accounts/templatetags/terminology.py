from django import template


register = template.Library()


@register.filter
def role_label(label):
    return 'Member' if label == 'Officer' else label


@register.filter
def inventory_label(label):
    return 'Teams' if label == 'accounts.Department' else label


@register.filter
def audit_description(action):
    return {
        'department.created': 'Team created',
        'department.updated': 'Team updated',
        'department.deleted': 'Team deleted',
        'Department deletion confirmation claimed': 'Team deletion confirmation claimed',
        'Department deletion lock failure': 'Team deletion lock failure',
    }.get(action, action)
