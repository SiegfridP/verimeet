"""Independent connection races. Run through the guarded PostgreSQL runner."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from time import monotonic, sleep
from unittest import SkipTest

from allauth.account.models import EmailAddress, EmailConfirmationHMAC
from django.conf import settings
from django.db import connection, connections, transaction
from django.test import Client, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from .email_challenges import challenge_token, queue_challenge
from .email_tokens import OwnershipResetToken
from .models import Department, EmailOwnershipChallenge, Invitation, Membership, User
from .test_email_ownership import PASSWORD, account, google_login, signup_data
from .test_fixtures import complete_onboarding, signature_storage


def invitation_race_fixture(test):
    signature_storage(test)
    member = account('member', 'old@example.com')
    inviter = account('team-ap', 'team-ap@example.com')
    complete_onboarding(member, inviter)
    team = Department.objects.create(name='Team')
    Membership.objects.create(user=inviter, department=team, role='AP')
    invitation = Invitation.objects.create(email=member.email, department=team, inviter=inviter)
    test.assertTrue(invitation.is_valid())
    return member, team, invitation


class OwnershipRaces(TransactionTestCase):
    @classmethod
    def setUpClass(cls):
        if settings.SETTINGS_MODULE != 'core.postgres_test_settings':
            raise SkipTest('Requires the guarded disposable PostgreSQL runner')
        from .run_postgres_department_tests import validate_wrapper

        validate_wrapper(connection)
        super().setUpClass()

    def overlap(self, first, second, after_statement, *, blocks=True):
        parked, release, started = Event(), Event(), Event()
        pids = {}

        def execute(label, operation):
            try:
                with connection.cursor() as cursor:
                    cursor.execute('select pg_backend_pid()')
                    pids[label] = cursor.fetchone()[0]
                if label == 'second':
                    started.set()
                    return operation()

                def pause(execute_sql, sql, params, many, context):
                    result = execute_sql(sql, params, many, context)
                    if not parked.is_set() and after_statement(str(sql).lower()):
                        parked.set()
                        if not release.wait(10):
                            raise AssertionError('Timed out waiting to release the first transaction')
                    return result

                with connection.execute_wrapper(pause):
                    return operation()
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            left = pool.submit(execute, 'first', first)
            right = None
            try:
                if not parked.wait(6):
                    if left.done():
                        left.result()
                    self.fail('First transaction never reached the expected write')
                right = pool.submit(execute, 'second', second)
                self.assertTrue(started.wait(3), 'Second connection did not start')
                self.assertNotEqual(pids['first'], pids['second'])
                if blocks:
                    deadline = monotonic() + 3
                    while monotonic() < deadline:
                        if right.done():
                            right.result()
                            self.fail('Second operation completed without the expected database contention')
                        with connection.cursor() as cursor:
                            cursor.execute('select pg_blocking_pids(%s)', [pids['second']])
                            if pids['first'] in cursor.fetchone()[0]:
                                break
                        sleep(0.02)
                    else:
                        self.fail('PostgreSQL did not report the expected blocking transaction')
                else:
                    right.result(timeout=4)
            finally:
                release.set()
            return left.result(timeout=15), right.result(timeout=15)

    @staticmethod
    def address_insert(sql):
        return sql.startswith('insert into "account_emailaddress"')

    @staticmethod
    def user_lock(sql):
        return sql.startswith('update "accounts_user"') and 'set "username" = "accounts_user"."username"' in sql

    def assert_mirror(self, user, email):
        user.refresh_from_db()
        self.assertEqual(user.email, email)
        self.assertEqual(EmailAddress.objects.get(user=user).email, email)

    def signup(self, username, email):
        return Client().post(reverse('account_signup'), signup_data(username, email)).status_code

    def replacement(self, user, target):
        challenge = queue_challenge(user, EmailAddress.objects.get(user=user), 'replace', target)
        client = Client()
        client.force_login(user)
        return client, reverse('email_ownership_proof', args=[challenge_token(challenge)])

    def test_traditional_registration_race(self):
        statuses = self.overlap(lambda: self.signup('one', 'race@example.com'),
                                lambda: self.signup('two', 'RACE@example.com'), self.address_insert)
        self.assertEqual(statuses, (302, 200))
        self.assertEqual(User.objects.count(), 1)
        self.assertEqual(EmailAddress.objects.count(), 1)
        self.assert_mirror(User.objects.get(username='one'), 'race@example.com')

    def test_google_signup_against_registration(self):
        from allauth.socialaccount.models import SocialAccount
        result, status = self.overlap(lambda: google_login('uid-race', 'shared@example.com'),
                                      lambda: self.signup('traditional', 'shared@example.com'), self.address_insert)
        self.assertEqual((result[1].status_code, status), (302, 200))
        self.assertEqual(User.objects.count(), 1)
        self.assertEqual(EmailAddress.objects.count(), 1)
        linked = SocialAccount.objects.get(uid='uid-race', provider='google').user
        self.assert_mirror(linked, 'shared@example.com')

    def test_simultaneous_replacements(self):
        users = [account('one', 'one@example.com'), account('two', 'two@example.com')]
        first, second = [self.replacement(user, 'target@example.com') for user in users]
        self.overlap(lambda: first[0].post(first[1]), lambda: second[0].post(second[1]), self.address_insert)
        self.assert_mirror(users[0], 'target@example.com')
        self.assert_mirror(users[1], 'two@example.com')
        self.assertTrue(EmailOwnershipChallenge.objects.get(user=users[0], purpose='replace').consumed_at)
        self.assertIsNone(EmailOwnershipChallenge.objects.get(user=users[1], purpose='replace').consumed_at)
        first[0].post(first[1])
        self.assertEqual(EmailOwnershipChallenge.objects.filter(purpose='notice').count(), 1)
        self.assertEqual(EmailAddress.objects.filter(email='target@example.com').count(), 1)
        self.assertEqual(EmailAddress.objects.filter(email__in=['one@example.com', 'two@example.com']).count(), 1)
        for user in users:
            user.refresh_from_db()
            self.assertEqual(user.email, EmailAddress.objects.get(user=user).email)

    def test_verification_against_reservation_recovery(self):
        user = account('unverified', 'reserved@example.com', verified=False)
        User.objects.filter(pk=user.pk).update(email_reserved_at=timezone.now() - timedelta(days=2))
        user.refresh_from_db()
        address = EmailAddress.objects.get(user=user)
        challenge = queue_challenge(user, address, 'recover', address.email)
        verify = Client()
        verify.force_login(user)
        confirm_url = reverse('account_confirm_email', args=[EmailConfirmationHMAC(address).key])
        recovery_url = reverse('email_ownership_proof', args=[challenge_token(challenge)])
        self.overlap(lambda: verify.post(confirm_url), lambda: Client().post(recovery_url), self.user_lock)
        challenge.refresh_from_db()
        address = EmailAddress.objects.filter(pk=address.pk, verified=True).first()
        self.assertNotEqual(bool(address), bool(challenge.consumed_at))

    def test_replacement_against_password_reset_consumption(self):
        from allauth.account.utils import user_pk_to_url_str
        user = account('member', 'old@example.com')
        client, proof = self.replacement(user, 'new@example.com')
        reset = Client()
        key = OwnershipResetToken().make_token(user)
        reset_key = reverse('account_reset_password_from_key', args=[user_pk_to_url_str(user), key])
        reset_url = reset.get(reset_key).url
        new_password = 'new-correct-horse-credential'
        self.overlap(lambda: client.post(proof), lambda: reset.post(reset_url, {
            'password1': new_password, 'password2': new_password,
        }), self.user_lock)
        user.refresh_from_db()
        self.assertNotEqual(user.email == 'new@example.com', user.check_password(new_password))

    def test_replacement_against_invitation_acceptance(self):
        user, team, invitation = invitation_race_fixture(self)
        acceptance = Client()
        acceptance.force_login(user)
        client, proof = self.replacement(user, 'new@example.com')
        _, response = self.overlap(lambda: client.post(proof), lambda: acceptance.post(
            reverse('accept_invitation', args=[invitation.token]),
        ), self.user_lock)
        invitation.refresh_from_db()
        team_url = reverse('department_dashboard', args=[team.pk])
        self.assertEqual(invitation.accepted, response.headers.get('Location') == team_url)
        self.assertFalse(invitation.accepted)
        self.assertEqual(invitation.accepted, Membership.objects.filter(user=user, department=team).exists())
        self.assertEqual(User.objects.get(pk=user.pk).email, 'new@example.com')

    def test_invitation_wins_before_replacement_and_membership_survives(self):
        user, team, invitation = invitation_race_fixture(self)
        accept = Client()
        accept.force_login(user)
        replace, proof = self.replacement(user, 'new@example.com')
        result, _ = self.overlap(
            lambda: accept.post(reverse('accept_invitation', args=[invitation.token])),
            lambda: replace.post(proof),
            lambda sql: sql.startswith('update "accounts_invitation" set "accepted"'),
        )
        invitation.refresh_from_db()
        self.assertEqual(result.headers.get('Location'), reverse('department_dashboard', args=[team.pk]))
        self.assertTrue(invitation.accepted)
        self.assertTrue(Membership.objects.filter(user=user, department=team).exists())
        self.assert_mirror(user, 'new@example.com')

    def test_google_hold_never_leaves_an_open_claim_window(self):
        from allauth.socialaccount.models import SocialAccount
        from .management.commands.remediate_email_ownership import apply_manifest, snapshot
        traditional = account('traditional', 'held@example.com')
        google = account('google')
        SocialAccount.objects.create(user=google, provider='google', uid='hold')
        manifest = {'actions': [
            {'id': traditional.pk, 'expected': snapshot(traditional)[2], 'action': 'reset'},
            {'id': google.pk, 'expected': snapshot(google)[2], 'action': 'google_hold',
             'source_user_id': traditional.pk},
        ]}
        _, status = self.overlap(lambda: apply_manifest(manifest),
                                 lambda: self.signup('competing', 'held@example.com'),
                                 self.address_insert, blocks=False)
        self.assertEqual(status, 200)
        row = EmailAddress.objects.get(email='held@example.com')
        self.assertEqual(row.user_id, google.pk)
        self.assertFalse(row.verified)
        self.assertFalse(User.objects.filter(username='competing').exists())


    def test_overlapping_google_callbacks_serialize_provenance(self):
        from allauth.socialaccount.models import SocialAccount
        from .email_ownership import verified_owner
        user = account('linked', 'local@example.com')
        SocialAccount.objects.create(user=user, provider='google', uid='overlap')
        first, second = self.overlap(lambda: google_login('overlap', 'first@example.com'),
                                     lambda: google_login('overlap', 'second@example.com'), self.user_lock)
        self.assertEqual((first[1].status_code, second[1].status_code), (302, 302))
        self.assert_mirror(user, 'second@example.com')
        self.assertTrue(verified_owner(user))
        self.assertEqual(SocialAccount.objects.get(uid='overlap').user_id, user.pk)

    def test_deactivation_contends_with_replacement(self):
        from .account_status import change_account_status
        user = account('member', 'old@example.com')
        admin = User.objects.create_superuser(username='global', email='', password=PASSWORD)
        client, proof = self.replacement(user, 'new@example.com')
        self.overlap(lambda: change_account_status(admin, user.pk, False),
                     lambda: client.post(proof),
                     lambda sql: sql.startswith('update "accounts_user" set "is_active"'))
        self.assert_mirror(user, 'old@example.com')
        self.assertFalse(user.is_active)
        self.assertIsNone(EmailOwnershipChallenge.objects.get(user=user).consumed_at)

    def test_legacy_google_reconciliation_does_not_authorize_old_recovery(self):
        from allauth.socialaccount.models import SocialAccount
        from .email_auth import VerifiedResetForm
        user = account('legacy', 'local@example.com')
        SocialAccount.objects.create(user=user, provider='google', uid='legacy-recovery')
        old_key = OwnershipResetToken().make_token(user)

        def recovery():
            user.refresh_from_db()
            form = VerifiedResetForm({'email': user.email})
            self.assertTrue(form.is_valid())
            return bool(form.users), OwnershipResetToken().check_token(user, old_key)

        result, authorization = self.overlap(lambda: google_login('legacy-recovery', 'provider@example.com'),
                                             recovery, self.address_insert, blocks=False)
        self.assertEqual(result[1].status_code, 302)
        self.assertEqual(authorization, (False, False))
        self.assert_mirror(user, 'provider@example.com')

    def test_stranded_hold_release_contends_with_ownership_claim(self):
        from allauth.socialaccount.models import SocialAccount
        from .email_ownership import lock_owner, write_email
        from .management.commands.remediate_email_ownership import apply_manifest, snapshot
        google = account('stranded')
        SocialAccount.objects.create(user=google, provider='google', uid='stranded')
        source = account('source', 'held@example.com')
        apply_manifest({'actions': [
            {'id': source.pk, 'expected': snapshot(source)[2], 'action': 'reset'},
            {'id': google.pk, 'expected': snapshot(google)[2], 'action': 'google_hold', 'source_user_id': source.pk},
        ]})
        google.refresh_from_db()
        claim = account('claim')
        release = {'actions': [{'id': google.pk, 'expected': snapshot(google)[2], 'action': 'google_release_hold'}]}

        def claim_address():
            with transaction.atomic():
                write_email(lock_owner(claim.pk), 'held@example.com', verified=False)

        self.overlap(lambda: apply_manifest(release), claim_address,
                     lambda sql: sql.startswith('delete from "account_emailaddress"'))
        self.assert_mirror(claim, 'held@example.com')
        google.refresh_from_db()
        self.assertEqual(google.email, '')
        self.assertTrue(google.google_email_blocked)
        self.assertFalse(google.google_email_hold)
        self.assertEqual(SocialAccount.objects.get(uid='stranded').user_id, google.pk)

    def test_postgres_ownership_catalog_detection_and_restoration(self):
        from io import StringIO
        from django.core.management import call_command
        from .email_schema import schema_problems

        self.assertEqual(schema_problems(connection), {})
        with connection.cursor() as cursor:
            cursor.execute('DROP INDEX verimeet_unique_email_owner')
        try:
            self.assertEqual(schema_problems(connection), {'verimeet_unique_email_owner': 'missing'})
        finally:
            call_command('check_email_ownership', '--restore-missing', '--confirm-writers-paused', stdout=StringIO())
        self.assertEqual(schema_problems(connection), {})
