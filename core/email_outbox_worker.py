"""Run the Actions email drain and report aggregate timings."""

import logging
import os
from time import perf_counter, time

import django
from django.conf import settings
from django.core.mail.backends.smtp import EmailBackend
from django.core.management import call_command
from django.utils import timezone


# Leave headroom in the first runner minute and well before the job timeout.
# SMTP can still take longer, so this is a start cutoff, not a billing limit.
SECOND_DRAIN_START_SECONDS = 40


class TimedSMTPBackend(EmailBackend):
    calls = 0
    seconds = 0.0

    def send_messages(self, email_messages):
        start = perf_counter()
        try:
            return super().send_messages(email_messages)
        finally:
            TimedSMTPBackend.calls += 1
            TimedSMTPBackend.seconds += perf_counter() - start


def _process_batch(command, *, model=None, eligible=None, deadline=None):
    try:
        if deadline is not None:
            if perf_counter() >= deadline or not model.objects.filter(eligible(timezone.now())).exists():
                return True
            if perf_counter() >= deadline:
                return True
        start = perf_counter()
        smtp_calls, smtp_seconds = TimedSMTPBackend.calls, TimedSMTPBackend.seconds
        print(command, flush=True)
        try:
            call_command(command, base_url=os.environ['APPLICATION_ORIGIN'], limit=5)
        finally:
            print(f'processing_seconds={perf_counter() - start:.3f} '
                  f'smtp_calls={TimedSMTPBackend.calls - smtp_calls} '
                  f'smtp_seconds={TimedSMTPBackend.seconds - smtp_seconds:.3f}')
    except Exception:
        print('Processor stopped due to an operational error; details suppressed.')
        return False
    return True


def main():
    logging.disable(logging.CRITICAL)
    required = (
        'DATABASE_URL', 'DJANGO_SECRET_KEY', 'SIGNING_KEY_ENCRYPTION_KEY',
        'GOOGLE_CLIENT_ID', 'GOOGLE_CLIENT_SECRET', 'EMAIL_HOST_USER',
        'EMAIL_HOST_PASSWORD', 'DEFAULT_FROM_EMAIL',
    )
    if any(not os.environ.get(name, '').strip() for name in required):
        print('Required Actions secrets are missing; see docs/github-email-outboxes.md.')
        return 1
    start = perf_counter()
    try:
        setup_age = time() - int(os.environ['EMAIL_SETUP_STARTED'])
    except (KeyError, ValueError):
        setup_age = SECOND_DRAIN_START_SECONDS
    deadline = start + (SECOND_DRAIN_START_SECONDS - setup_age if setup_age >= 0 else 0)
    try:
        mailer = settings.MAILERS['default']
        if mailer['BACKEND'] != 'django.core.mail.backends.smtp.EmailBackend':
            raise ValueError('SMTP is required.')
        mailer['BACKEND'] = 'core.email_outbox_worker.TimedSMTPBackend'
        django.setup()
        from accounts import invitation_delivery, verification_delivery
        from accounts.models import InvitationDelivery, VerificationEmailDelivery
    except Exception:
        print('Production configuration could not initialize; details suppressed.')
        return 1
    finally:
        print(f'django_initialization_seconds={perf_counter() - start:.3f}')

    outboxes = (
        ('process_verification_deliveries', VerificationEmailDelivery, verification_delivery.eligible),
        ('process_invitation_deliveries', InvitationDelivery, invitation_delivery.eligible),
    )
    completed = [outbox for outbox in outboxes if _process_batch(outbox[0])]
    failed = len(completed) != len(outboxes)
    # A fresh snapshot catches some arrivals during the first passes. Arrivals
    # after this check still rely on a later run or the scheduled fallback.
    for command, model, eligible in completed:
        if not _process_batch(command, model=model, eligible=eligible, deadline=deadline):
            failed = True
    return int(failed)
