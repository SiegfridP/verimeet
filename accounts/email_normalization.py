"""Canonical representation shared by ownership and invitation matching."""
import re

from django.core.exceptions import ValidationError
from django.core.validators import validate_email


ADDRESS_PATTERN = r"[a-z0-9!#$%&'*+/=?^_`{|}~.-]+@[a-z0-9.-]+"
ALLOWED_CHARACTERS = "!#$%&'*+/=?^_`{|}~.@abcdefghijklmnopqrstuvwxyz0123456789-"


def canonical_email(value):
    try:
        local, domain = value.strip().rsplit('@', 1)
        address = local.lower() + '@' + domain.encode('idna').decode('ascii').lower()
    except (ValueError, UnicodeError, AttributeError) as exc:
        raise ValidationError('Enter a valid email address.') from exc
    if not local.isascii() or len(address) > 254 or not re.fullmatch(ADDRESS_PATTERN, address):
        raise ValidationError('Enter a supported email address.')
    validate_email(address)
    return address


def invitation_recipient_key(value):
    try:
        return canonical_email(value)
    except ValidationError:
        return ''
