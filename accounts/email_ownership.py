"""EmailAddress owns the address; User.email is a compatibility mirror."""
from hashlib import sha256
import json
from datetime import timedelta

from allauth.account.models import EmailAddress
from allauth.socialaccount.models import SocialAccount
from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone

from .models import User
from .signature_guards import _lock_user_row
from .email_normalization import canonical_email


def google_linked(user):
    return SocialAccount.objects.filter(user_id=user.pk, provider='google').exists()


def ownership(user):
    if not user.email:
        return None
    try:
        if canonical_email(user.email) != user.email:
            return None
    except ValidationError:
        return None
    return EmailAddress.objects.filter(user_id=user.pk, primary=True, email=user.email).first()


def mirror_inconsistent(user, address):
    return address is None and (
        bool(user.email) or EmailAddress.objects.filter(user_id=user.pk).exists()
    )


def verified_owner(user, email=None):
    if not user.is_active or user.google_email_blocked:
        return False
    try:
        if email is not None and canonical_email(email) != user.email:
            return False
    except ValidationError:
        return False
    address = ownership(user)
    return bool(address and address.verified and google_provenance_valid(user, address))


def google_proof(address, provider_id, uid):
    payload = json.dumps([address.user_id, address.pk, address.email, provider_id, uid])
    return sha256(payload.encode()).hexdigest()


def google_provenance_valid(user, address):
    providers = list(SocialAccount.objects.filter(user_id=user.pk, provider='google').values_list('pk', 'uid'))
    if not providers:
        return not user.google_email_proof
    return any(user.google_email_proof == google_proof(address, pk, uid) for pk, uid in providers)


def establish_google_provenance(user, address, account):
    user.google_email_proof = google_proof(address, account.pk, account.uid)
    user.google_email_blocked = user.google_email_hold = False
    User.objects.filter(pk=user.pk).update(google_email_proof=user.google_email_proof,
                                          google_email_blocked=False, google_email_hold=False)


def lock_owner(pk):
    _lock_user_row(pk)
    return User.objects.get(pk=pk)


def write_email(user, address, *, verified):
    """The caller owns the User lock and an atomic transaction."""
    address = canonical_email(address) if address else ''
    EmailAddress.objects.filter(user_id=user.pk).delete()
    row = None
    if address:
        row = EmailAddress.objects.create(user=user, email=address, primary=True, verified=verified)
    user.email = address
    user.email_reserved_at = timezone.now() if address and not verified else None
    user.session_version += 1
    user.google_email_proof = ''
    models.QuerySet.update(
        User.objects.filter(pk=user.pk), email=address, email_reserved_at=user.email_reserved_at,
        session_version=user.session_version, google_email_blocked=user.google_email_blocked,
        google_email_hold=user.google_email_hold, google_email_proof='',
    )
    return row


def recoverable(user, row):
    from .models import EmailOwnershipChallenge, Membership
    from meetings.models import AuditLog
    from django.contrib.admin.models import LogEntry
    if (not row or row.verified or not user.is_active or user.email != row.email
            or user.is_admin or user.is_superuser or user.is_staff
            or (user.last_login and user.email_reserved_at and user.last_login < user.email_reserved_at)
            or user.signature_image or user.signature_validated or user.department_id
            or user.groups.exists() or user.user_permissions.exists()
            or not user.email_reserved_at
            or user.email_reserved_at > timezone.now() - timedelta(hours=24)
            or SocialAccount.objects.filter(user=user).exists()
            or Membership.objects.filter(user=user).exists()
            or AuditLog.objects.filter(target_type='user', target_id=str(user.pk)).exists()
            or LogEntry.objects.filter(content_type__app_label='accounts', content_type__model='user',
                                       object_id=str(user.pk)).exists()):
        return False
    # Restrict automatic release to untouched signup identities. Reverse relations
    # cover meeting participation, signatures, invitations, audit actors and other history.
    for relation in User._meta.related_objects:
        if relation.related_model in (EmailAddress, EmailOwnershipChallenge):
            continue
        accessor = relation.get_accessor_name()
        if not accessor or relation.hidden:
            continue
        related = getattr(user, accessor, None)
        if related is not None and (not hasattr(related, 'exists') or related.exists()):
            return False
    return True
