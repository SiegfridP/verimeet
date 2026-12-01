from base64 import urlsafe_b64encode
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from io import StringIO
from unittest.mock import patch

import requests
from allauth.account.models import EmailAddress
from django.core.management import call_command
from django.core.mail import mailers as django_mailers
from django.test import SimpleTestCase, TransactionTestCase, override_settings
from django.utils import timezone as django_timezone

from core import email_outbox_worker
from . import email_dispatch
from .models import Department, Invitation, InvitationDelivery, User, VerificationEmailDelivery


DISPATCH_ENV = {
    'EMAIL_DISPATCH_ENABLED': 'true',
    'EMAIL_DISPATCH_REPOSITORY': 'owner/repository',
    'EMAIL_DISPATCH_REF': 'main',
    'EMAIL_DISPATCH_TOKEN': 'test-token',
}


class EmailDispatchTests(SimpleTestCase):
    def setUp(self):
        for name, value in (('_last_attempt', None), ('_attempt_day', None), ('_daily_attempts', 0)):
            state = patch.object(email_dispatch, name, value)
            state.start()
            self.addCleanup(state.stop)
        env = patch.dict('os.environ', DISPATCH_ENV)
        env.start()
        self.addCleanup(env.stop)
        session = patch('accounts.email_dispatch.requests.Session')
        self.session = session.start()
        self.addCleanup(session.stop)
        self.client = self.session.return_value.__enter__.return_value
        self.response = self.client.post.return_value.__enter__.return_value
        self.response.status_code = 200

    def test_disabled_and_alias(self):
        with patch('accounts.email_dispatch.transaction.on_commit') as register:
            with patch.dict('os.environ', {'EMAIL_DISPATCH_ENABLED': ''}):
                email_dispatch.dispatch_after_commit(using='other')
            register.assert_not_called()
            email_dispatch.dispatch_after_commit(using='other')
            register.assert_called_once_with(email_dispatch._dispatch, using='other')

    def test_missing_configuration(self):
        with patch.dict('os.environ', {'EMAIL_DISPATCH_TOKEN': ''}):
            with self.assertLogs(email_dispatch.logger, 'WARNING'):
                email_dispatch._dispatch()
        self.session.assert_not_called()
        self.assertEqual(email_dispatch._daily_attempts, 0)

    def test_post_contract(self):
        with self.assertLogs(email_dispatch.logger, 'INFO') as logs:
            email_dispatch._dispatch()
        self.assertIn('dispatch accepted', logs.output[0])
        args, kwargs = self.client.post.call_args
        self.assertEqual(args, ('https://api.github.com/repos/owner/repository/actions/workflows/email-outboxes.yml/dispatches',))
        self.assertEqual(kwargs['json'], {'ref': 'main'})
        self.assertEqual(kwargs['timeout'], (1, 1))
        self.assertFalse(kwargs['allow_redirects'])
        self.assertEqual(kwargs['headers']['Authorization'], 'Bearer test-token')
        self.assertEqual(self.client.mount.call_args.args[1].max_retries.total, 0)
        self.assertNotIn('test-token', str(logs.output))

    def test_rejections_and_ambiguous_timeout_consume_attempts(self):
        with patch.object(email_dispatch, 'monotonic', side_effect=[0, 30, 60, 120, 121]):
            with self.assertLogs(email_dispatch.logger, 'WARNING') as logs:
                self.response.status_code = 302
                email_dispatch._dispatch()
                email_dispatch._dispatch()
                self.response.status_code = 403
                email_dispatch._dispatch()
                self.client.post.side_effect = requests.ReadTimeout('sensitive response content')
                email_dispatch._dispatch()
                email_dispatch._dispatch()
        self.assertEqual(self.client.post.call_count, 3)
        self.assertEqual(email_dispatch._daily_attempts, 3)
        self.assertIn('HTTP 302', logs.output[0])
        self.assertIn('HTTP 403', logs.output[1])
        self.assertNotIn('sensitive response content', str(logs.output))

    def test_daily_limit_resets_at_utc_midnight(self):
        with patch.object(email_dispatch, 'datetime') as clock:
            clock.now.return_value = datetime(2026, 12, 1, tzinfo=timezone.utc)
            with patch.object(email_dispatch, 'monotonic', side_effect=range(0, 23 * 60, 60)):
                for _ in range(22):
                    email_dispatch._dispatch()
                self.assertEqual(self.client.post.call_count, 20)
                clock.now.return_value = datetime(2026, 12, 2, tzinfo=timezone.utc)
                email_dispatch._dispatch()
        self.assertEqual(self.client.post.call_count, 21)
        clock.now.assert_called_with(timezone.utc)

    def test_concurrent_attempts_reserve_only_one_post(self):
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(lambda _: email_dispatch._dispatch(), range(20)))
        self.client.post.assert_called_once()


WORKER_ENV = dict.fromkeys((
    'DATABASE_URL', 'DJANGO_SECRET_KEY',
    'GOOGLE_CLIENT_ID', 'GOOGLE_CLIENT_SECRET', 'EMAIL_HOST_USER',
    'EMAIL_HOST_PASSWORD', 'DEFAULT_FROM_EMAIL',
), 'test-value') | {
    'APPLICATION_ORIGIN': 'https://testserver',
    'EMAIL_SETUP_STARTED': '100',
    'SIGNING_KEY_ENCRYPTION_KEY': urlsafe_b64encode(bytes(32)).decode(),
}
VERIFICATION = 'process_verification_deliveries'
INVITATION = 'process_invitation_deliveries'


@patch.dict('os.environ', WORKER_ENV)
class EmailOutboxWorkerTests(SimpleTestCase):
    def test_processors_run_independently_and_report_sanitized_timings(self):
        for failed in ('process_verification_deliveries', 'process_invitation_deliveries'):
            with self.subTest(failed=failed):
                def run(command, **kwargs):
                    if command == failed:
                        raise RuntimeError('private information')
                    django_mailers.create_connection('default').send_messages([])

                mailers = {'default': {
                    'BACKEND': 'django.core.mail.backends.smtp.EmailBackend',
                    'OPTIONS': {'host': 'smtp.example.test', 'use_tls': True},
                }}
                with (self.settings(MAILERS=mailers),
                      patch.object(email_outbox_worker.logging, 'disable'),
                      patch.object(email_outbox_worker, 'time', return_value=140),
                      patch.object(email_outbox_worker.django, 'setup') as setup,
                      patch.object(email_outbox_worker, 'call_command', side_effect=run) as command,
                      patch.object(email_outbox_worker.EmailBackend, 'send_messages', return_value=1) as send,
                      patch('sys.stdout', new_callable=StringIO) as stdout):
                    self.assertEqual(email_outbox_worker.main(), 1)
                setup.assert_called_once()
                send.assert_called_once()
                self.assertEqual([call.args[0] for call in command.call_args_list],
                                 ['process_verification_deliveries', 'process_invitation_deliveries'])
                self.assertEqual(mailers['default']['BACKEND'], 'core.email_outbox_worker.TimedSMTPBackend')
                self.assertIn('django_initialization_seconds=', stdout.getvalue())
                self.assertIn('smtp_calls=1', stdout.getvalue())
                self.assertNotIn('private information', stdout.getvalue())

    def test_optional_passes_and_failure_reporting(self):
        for age, due, fail_second in ((1, False, False), (40, True, False), (1, True, True)):
            with self.subTest(age=age, due=due, fail_second=fail_second):
                mailers = {'default': {'BACKEND': 'django.core.mail.backends.smtp.EmailBackend'}}
                with (self.settings(MAILERS=mailers),
                      patch.object(email_outbox_worker.logging, 'disable'),
                      patch.object(email_outbox_worker.django, 'setup'),
                      patch.object(email_outbox_worker, 'time', return_value=100 + age),
                      patch.object(VerificationEmailDelivery.objects, 'filter') as verification,
                      patch.object(InvitationDelivery.objects, 'filter') as invitations,
                      patch.object(email_outbox_worker, 'call_command') as command,
                      patch('sys.stdout', new_callable=StringIO) as stdout):
                    for query in (verification, invitations):
                        query.return_value.exists.return_value = due
                    if fail_second:
                        command.side_effect = [None, None, RuntimeError('private'), None]
                    self.assertEqual(email_outbox_worker.main(), int(fail_second))
                expected = [VERIFICATION, INVITATION] * (2 if fail_second else 1)
                self.assertEqual([call.args[0] for call in command.call_args_list], expected)
                for query in (verification, invitations):
                    self.assertEqual(query.call_count, int(age < 40))
                self.assertTrue(all(call.kwargs['limit'] == 5 for call in command.call_args_list))
                self.assertNotIn('private', stdout.getvalue())


@patch.dict('os.environ', WORKER_ENV)
class EmailOutboxSecondDrainTests(TransactionTestCase):
    @override_settings(APPLICATION_ORIGIN='https://testserver', EMAIL_PRODUCTION=False,
                       ALLOWED_HOSTS=['testserver'])
    def test_late_rows_are_claimed_and_future_retry_is_left_pending(self):
        user = User.objects.create_user(username='late-mail')
        department = Department.objects.create(name='Late mail')
        address = EmailAddress.objects.create(user=user, email='late@example.test')
        invitation = Invitation.objects.create(email='invite@example.test', department=department,
                                               inviter=user)
        retry = Invitation.objects.create(email='retry@example.test', department=department,
                                          inviter=user)
        retry_delivery = InvitationDelivery.objects.create(invitation=retry)
        calls = []

        def run(command, **kwargs):
            calls.append(command)
            result = call_command(command, **kwargs)
            if calls == [VERIFICATION, INVITATION]:
                VerificationEmailDelivery.objects.create(
                    address=address, original_address_id=address.pk, original_user_id=user.pk,
                    recipient=address.email, session_version=user.session_version)
                InvitationDelivery.objects.create(invitation=invitation)
            return result

        mailers = {'default': {'BACKEND': 'django.core.mail.backends.smtp.EmailBackend',
                               'OPTIONS': {'host': 'smtp.example.test'}}}
        with (self.settings(MAILERS=mailers),
              patch.object(email_outbox_worker.logging, 'disable'),
              patch.object(email_outbox_worker.django, 'setup'),
              patch.object(email_outbox_worker, 'time', return_value=101),
              patch.object(email_outbox_worker, 'call_command', side_effect=run),
              patch.object(email_outbox_worker.EmailBackend, 'send_messages', side_effect=[0, 1, 1]) as smtp,
              patch('sys.stdout', new_callable=StringIO)):
            self.assertEqual(email_outbox_worker.main(), 0)
        self.assertEqual(calls, [VERIFICATION, INVITATION, VERIFICATION, INVITATION])
        self.assertEqual(smtp.call_count, 3)
        retry_delivery.refresh_from_db()
        self.assertEqual((retry_delivery.status, retry_delivery.attempts), ('pending', 1))
        self.assertGreater(retry_delivery.next_attempt_at, django_timezone.now())
        for row in (VerificationEmailDelivery.objects.get(), InvitationDelivery.objects.get(invitation=invitation)):
            self.assertEqual((row.status, row.attempts, row.claim_id, row.lease_expires_at),
                             ('submitted', 1, None, None))
