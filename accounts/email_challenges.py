from datetime import timedelta

from django.core import signing
from django.db import transaction
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac

from .email_dispatch import dispatch_after_commit
from .email_ownership import google_linked, lock_owner, mirror_inconsistent, ownership, recoverable, write_email
from .models import EmailOwnershipChallenge, VerificationEmailDelivery

SALT = 'accounts.email-ownership.v1'
LIFETIME = timedelta(minutes=30)


def security_fingerprint(user):
    return salted_hmac(SALT, user.get_session_auth_hash(), algorithm='sha256').hexdigest()


@transaction.atomic
def queue_challenge(user, row, purpose, target):
    expires = timezone.now() + LIFETIME
    challenge = EmailOwnershipChallenge.objects.create(
        user=user, purpose=purpose, target=target, address_id_at_issue=row.pk if row else None,
        session_version=user.session_version, security_hash=security_fingerprint(user), expires_at=expires,
    )
    delivery = VerificationEmailDelivery.objects.create(
        challenge=challenge, original_address_id=0, original_user_id=user.pk,
        recipient=target, session_version=user.session_version, expires_at=expires,
    )
    dispatch_after_commit(using=delivery._state.db)
    return challenge


def challenge_valid(challenge, user, row):
    return (
        not challenge.consumed_at and challenge.expires_at > timezone.now()
        and user.is_active and challenge.session_version == user.session_version
        and constant_time_compare(challenge.security_hash, security_fingerprint(user))
        and challenge.address_id_at_issue == (row.pk if row else None)
    )


def challenge_token(challenge):
    return signing.dumps([challenge.pk, challenge.purpose], salt=SALT)


def resolve_token(token):
    try:
        pk, purpose = signing.loads(token, salt=SALT, max_age=LIFETIME.total_seconds())
    except (signing.BadSignature, ValueError, TypeError):
        return None
    return EmailOwnershipChallenge.objects.filter(pk=pk, purpose=purpose).first()


@transaction.atomic
def consume_challenge(challenge, actor):
    user = lock_owner(challenge.user_id)
    current = ownership(user)
    challenge = EmailOwnershipChallenge.objects.select_for_update().get(pk=challenge.pk)
    if not challenge_valid(challenge, user, current):
        return False
    if challenge.purpose == 'recover':
        if not recoverable(user, current):
            return False
        write_email(user, '', verified=False)
    elif challenge.purpose == 'replace':
        if (actor.pk != user.pk or google_linked(user)
                or not constant_time_compare(actor.get_session_auth_hash(), user.get_session_auth_hash())):
            return False
        if mirror_inconsistent(user, current):
            return False
        previous = current.email if current and current.verified else None
        write_email(user, challenge.target, verified=True)
        if previous and previous != challenge.target:
            queue_challenge(user, ownership(user), 'notice', previous)
    else:
        return False

    challenge.consumed_at = timezone.now()
    challenge.save(update_fields=['consumed_at'])
    return True
