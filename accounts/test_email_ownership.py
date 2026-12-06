from datetime import timedelta
from io import StringIO
import re

from allauth.account.models import EmailAddress, EmailConfirmationHMAC
from allauth.core.context import request_context
from allauth.socialaccount.internal.flows.login import complete_login
from allauth.socialaccount.models import SocialAccount, SocialLogin
from django.contrib import admin
from django.core.cache import cache
from django.core.management import call_command
from django.db import IntegrityError, transaction
from django.test import Client, SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.test.client import RequestFactory
from django.urls import reverse
from django.utils import timezone

from .email_challenges import challenge_token, queue_challenge
from .email_ownership import lock_owner, verified_owner, write_email
from .email_tokens import OwnershipResetToken
from .models import EmailOwnershipChallenge, User, VerificationEmailDelivery
from .verification_delivery import process_one

PASSWORD = 'correct-horse-verimeet-test'


class PostgreSQLOwnershipExpressionTests(SimpleTestCase):
    def test_equivalent_catalog_check_formatting(self):
        from .email_schema import ALLOWED, PG_CHECK, pg_expression

        deparsed = f"""(("primary" AND
            ((email)::text = lower(((email)::text COLLATE "C")))) AND
            (translate((email)::text, '{ALLOWED}'::text, ''::text) = ''::text) AND
            ((email)::text ~~ '_%@%_'::text) AND ((email)::text !~~ '%@%@%'::text))"""
        self.assertEqual(pg_expression(PG_CHECK)[0], 'and')
        self.assertEqual(pg_expression(deparsed), pg_expression(PG_CHECK))
        self.assertEqual(pg_expression('LOWER(((email)::text))'), pg_expression('lower(email)'))

    def test_collation_binding_is_significant(self):
        from .email_schema import pg_expression

        self.assertNotEqual(pg_expression('lower(email COLLATE "C")'),
                            pg_expression('lower(email) COLLATE "C"'))
        self.assertNotEqual(pg_expression('a AND (b OR c)'), pg_expression('(a AND b) OR c'))

    def test_catalog_verifier_rejects_incorrect_collation_binding(self):
        from unittest.mock import MagicMock
        from .email_schema import PG_CHECK, PG_NAME, schema_problems

        connection = MagicMock(vendor='postgresql')
        cursor = connection.cursor.return_value.__enter__.return_value
        indexes = [('verimeet_unique_email_owner', 'lower((email)::text)', True, True),
                   ('verimeet_one_email_per_user', 'user_id', True, True)]
        cursor.fetchall.side_effect = [
            indexes, [(PG_NAME, PG_CHECK, True)],
            indexes, [(PG_NAME, PG_CHECK.replace('lower(email COLLATE "C")', 'lower(email) COLLATE "C"'), True)],
        ]
        self.assertEqual(schema_problems(connection), {})
        self.assertEqual(schema_problems(connection), {PG_NAME: 'incorrect definition'})


def account(username, email='', verified=True):
    user = User.objects.create_user(username=username, password=PASSWORD)
    if email:
        with transaction.atomic():
            user = lock_owner(user.pk)
            write_email(user, email, verified=verified)
    return user


def signup_data(username, email):
    return {'username': username, 'email': email, 'password1': PASSWORD, 'password2': PASSWORD}


def google_login(uid, email, verified=True):
    from django.contrib.auth.models import AnonymousUser
    from django.contrib.messages.storage.fallback import FallbackStorage
    from django.contrib.sessions.middleware import SessionMiddleware
    request = RequestFactory().get('/accounts/auth/google/login/callback/')
    SessionMiddleware(lambda request: None).process_request(request)
    request.user = AnonymousUser()
    request._messages = FallbackStorage(request)
    social = SocialLogin(
        user=User(email=email, first_name='Google'),
        account=SocialAccount(provider='google', uid=uid),
        email_addresses=[EmailAddress(email=email, verified=verified, primary=True)],
    )
    with request_context(request):
        response = complete_login(request, social)
    return request, response


class EmailOwnershipTests(TestCase):
    def setUp(self):
        cache.clear()

    def proof(self, challenge):
        return reverse('email_ownership_proof', args=[challenge_token(challenge)])

    def test_signup_email_required_normalized_and_reserved_once(self):
        url = reverse('account_signup')
        self.assertEqual(self.client.post(url, signup_data('missing', '')).status_code, 200)
        self.assertFalse(User.objects.filter(username='missing').exists())
        response = self.client.post(url, signup_data('first', 'SAME@Example.com'))
        self.assertEqual(response.status_code, 302)
        first = User.objects.get(username='first')
        row = EmailAddress.objects.get(user=first)
        self.assertEqual((row.email, first.email, row.verified, row.primary),
                         ('same@example.com', 'same@example.com', False, True))
        self.assertIsNotNone(first.email_reserved_at)
        self.assertEqual(self.client.post(url, signup_data('second', 'sAME@example.com')).status_code, 200)
        self.assertFalse(User.objects.filter(username='second').exists())
        EmailAddress.objects.filter(pk=row.pk).update(verified=True)
        self.assertEqual(self.client.post(url, signup_data('third', row.email)).status_code, 200)

    def test_database_rejects_invalid_or_duplicate_ownership(self):
        first = account('first', 'one@example.com', verified=False)
        other = account('other')
        for user, email, primary in [
            (first, 'two@example.com', True), (other, 'one@example.com', True),
            (other, 'ONE@example.com', True), (other, '', True),
            (other, 'badé@example.com', True), (other, 'two@example.com', False),
        ]:
            with self.subTest(email=email, primary=primary), self.assertRaises(IntegrityError), transaction.atomic():
                EmailAddress.objects.create(user=user, email=email, primary=primary)

    def test_canonical_email_normalizes_idna_without_provider_alias_rules(self):
        from django.core.exceptions import ValidationError
        from .email_ownership import canonical_email
        self.assertEqual(canonical_email(' A.B+tag@bücher.example '), 'a.b+tag@xn--bcher-kva.example')
        with self.assertRaises(ValidationError):
            canonical_email('bücher@example.com')

    def test_workspace_gate_and_email_less_admin(self):
        user = account('ordinary')
        self.client.force_login(user)
        self.assertRedirects(self.client.get(reverse('central_dashboard')), reverse('account_email'),
                             fetch_redirect_response=False)
        self.assertEqual(self.client.get(reverse('account_email')).status_code, 200)
        admin_user = User.objects.create_superuser(username='global', email='', password=PASSWORD)
        self.client.logout()
        self.assertTrue(self.client.login(username=admin_user.username, password=PASSWORD))
        self.assertRedirects(self.client.get(reverse('home')), reverse('admin_dashboard'),
                             fetch_redirect_response=False)
        self.assertEqual(self.client.get(reverse('admin:index')).status_code, 200)

    def test_mirror_drift_blocks_workspace_and_recovery(self):
        user = account('drift', 'owner@example.com')
        User.objects.filter(pk=user.pk).update(email='mirror@example.com')
        user.refresh_from_db()
        self.client.force_login(user)
        self.assertFalse(verified_owner(user))
        self.assertEqual(self.client.get(reverse('central_dashboard')).url, reverse('account_email'))
        from .email_auth import VerifiedResetForm
        for address in ('mirror@example.com', 'owner@example.com'):
            form = VerifiedResetForm({'email': address})
            self.assertTrue(form.is_valid())
            self.assertFalse(form.users)

    def test_google_uid_claims_and_conflict_preserves_identity(self):
        request, response = google_login('provider-1', 'Google@Example.com')
        self.assertEqual(response.status_code, 302)
        user = SocialAccount.objects.get(uid='provider-1').user
        self.assertEqual(request.user.pk, user.pk)
        self.assertTrue(user.username_confirmation_required)
        self.assertTrue(verified_owner(user, 'google@example.com'))
        self.client.force_login(user)
        account('other', 'other@example.com', verified=False)
        _, response = google_login('provider-1', 'other@example.com')
        self.assertEqual(response.status_code, 400)
        user.refresh_from_db()
        self.assertTrue(user.google_email_blocked)
        self.assertEqual(user.email, 'google@example.com')
        self.assertEqual(self.client.get(reverse('central_dashboard')).url, reverse('account_email'))
        _, response = google_login('provider-1', 'changed@example.com')
        self.assertEqual(response.status_code, 302)
        user.refresh_from_db()
        self.assertTrue(verified_owner(user, 'changed@example.com'))
        self.assertEqual(SocialAccount.objects.count(), 1)
        self.assertEqual(google_login('provider-2', 'else@example.com', False)[1].status_code, 400)
        self.assertEqual(self.client.post(reverse('socialaccount_connections')).status_code, 403)

    def test_replacement_keeps_old_address_until_verified_and_invalidates_reset(self):
        user = account('replace', 'old@example.com')
        self.client.force_login(user)
        generator = OwnershipResetToken()
        reset_token = generator.make_token(user)
        result = self.client.post(reverse('account_email'), {
            'action': 'replace', 'email': 'new@example.com', 'password': PASSWORD,
        })
        self.assertEqual(result.status_code, 302)
        self.assertTrue(verified_owner(user, 'old@example.com'))
        challenge = EmailOwnershipChallenge.objects.get(user=user)
        self.client.post(self.proof(challenge))
        user.refresh_from_db()
        self.assertTrue(verified_owner(user, 'new@example.com'))
        self.assertFalse(generator.check_token(user, reset_token))
        self.assertTrue(VerificationEmailDelivery.objects.filter(
            challenge__purpose='notice', recipient='old@example.com',
        ).exists())
        self.client.post(self.proof(challenge))
        self.assertEqual(EmailOwnershipChallenge.objects.filter(purpose='notice').count(), 1)

    def test_replacement_conflicts_and_expiration_preserve_address(self):
        user = account('replace', 'old@example.com')
        account('other', 'taken@example.com')
        self.client.force_login(user)
        old = EmailAddress.objects.get(user=user)
        challenge = queue_challenge(user, old, 'replace', 'taken@example.com')
        self.client.post(self.proof(challenge))
        user.refresh_from_db()
        self.assertTrue(verified_owner(user, 'old@example.com'))
        EmailOwnershipChallenge.objects.filter(pk=challenge.pk).update(expires_at=timezone.now())
        self.client.post(self.proof(challenge))
        self.assertEqual(EmailAddress.objects.get(user=user).pk, old.pk)

    def test_reservation_proof_releases_only_eligible_address(self):
        user = account('abandoned', 'abandoned@example.com', verified=False)
        row = EmailAddress.objects.get(user=user)
        stale_key = EmailConfirmationHMAC(row).key
        url = reverse('email_reservation_recovery')
        self.client.post(url, {'email': row.email})
        self.assertFalse(EmailOwnershipChallenge.objects.exists())
        User.objects.filter(pk=user.pk).update(email_reserved_at=timezone.now() - timedelta(hours=25))
        self.client.post(url, {'email': row.email})
        challenge = EmailOwnershipChallenge.objects.get(purpose='recover')
        self.assertTrue(EmailAddress.objects.filter(pk=row.pk).exists())
        self.client.post(self.proof(challenge))
        user.refresh_from_db()
        self.assertEqual(user.email, '')
        self.assertTrue(user.check_password(PASSWORD))
        self.assertIsNone(EmailConfirmationHMAC.from_key(stale_key))
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_confirmation_requires_originating_account(self):
        user = account('unverified', 'mine@example.com', verified=False)
        row = EmailAddress.objects.get(user=user)
        url = reverse('account_confirm_email', args=[EmailConfirmationHMAC(row).key])
        self.assertEqual(self.client.post(url).status_code, 403)
        self.client.force_login(user)
        self.assertEqual(self.client.post(url).status_code, 302)
        row.refresh_from_db()
        self.assertTrue(row.verified)

    def test_reset_consumes_only_current_verified_grant(self):
        from allauth.account.utils import user_pk_to_url_str
        user = account('reset', 'reset@example.com')
        key = OwnershipResetToken().make_token(user)
        secret_url = reverse('account_reset_password_from_key', args=[user_pk_to_url_str(user), key])
        reset_url = self.client.get(secret_url).url
        new_password = 'new-password-for-current-owner'
        response = self.client.post(reset_url, {'password1': new_password, 'password2': new_password})
        self.assertEqual(response.url, reverse('account_reset_password_from_key_done'))
        user.refresh_from_db()
        self.assertTrue(user.check_password(new_password))
        self.assertFalse(OwnershipResetToken().check_token(user, key))

    def test_current_ownership_controls_invitation_after_replacement(self):
        from .invitations import recipient_invitations
        from .models import Department, Invitation, Membership
        from .test_fixtures import complete_onboarding, signature_storage
        signature_storage(self)
        user = account('invited', 'old@example.com')
        complete_onboarding(user)
        team = Department.objects.create(name='Team')
        invite = Invitation.objects.create(email=user.email, department=team, inviter=user)
        self.client.force_login(user)
        self.assertEqual(list(recipient_invitations(user)), [invite])
        challenge = queue_challenge(user, EmailAddress.objects.get(user=user), 'replace', 'new@example.com')
        self.client.post(self.proof(challenge))
        user.refresh_from_db()
        self.assertFalse(list(recipient_invitations(user)))
        self.assertEqual(self.client.post(reverse('accept_invitation', args=[invite.token])).status_code, 403)
        self.assertFalse(Membership.objects.filter(user=user).exists())
        self.assertTrue(Invitation.objects.filter(pk=invite.pk, accepted=False).exists())

    def test_admin_email_and_provider_records_are_read_only(self):
        request = RequestFactory().post('/')
        request.user = User.objects.create_superuser(username='global', email='', password=PASSWORD)
        for model in (EmailAddress, SocialAccount):
            model_admin = admin.site.get_model_admin(model)
            self.assertFalse(model_admin.has_add_permission(request))
            self.assertFalse(model_admin.has_change_permission(request))
            self.assertFalse(model_admin.has_delete_permission(request))
        self.assertIn('email', admin.site.get_model_admin(User).get_readonly_fields(request))

    def test_legacy_idna_invitation_discovery_and_acceptance(self):
        from .invitations import recipient_invitations
        from .models import Department, Invitation, Membership
        from .test_fixtures import complete_onboarding, signature_storage

        signature_storage(self)
        user = account('idna', 'owner@xn--bcher-kva.example')
        complete_onboarding(user)
        team = Department.objects.create(name='Team')
        invite = Invitation.objects.create(email='owner@b\u00fccher.example', department=team, inviter=user)
        Invitation.objects.create(email='different@b\u00fccher.example', department=team, inviter=user)
        original = (invite.pk, invite.token, invite.expires_at, invite.email)
        self.assertEqual(list(recipient_invitations(user)), [invite])
        self.client.force_login(user)
        self.assertRedirects(self.client.post(reverse('accept_invitation', args=[invite.token])),
                             reverse('department_dashboard', args=[team.pk]), fetch_redirect_response=False)
        invite.refresh_from_db()
        self.assertEqual((invite.pk, invite.token, invite.expires_at, invite.email), original)
        self.assertTrue(Membership.objects.filter(user=user, department=team).exists())


@override_settings(CSRF_COOKIE_SECURE=True, CSRF_TRUSTED_ORIGINS=[])
class EmailProofCSRFTests(TestCase):
    origin = 'https://testserver'
    address = 'new-owner@example.com'

    def setUp(self):
        cache.clear()
        self.owner = account('email-less-owner')
        self.client = Client(enforce_csrf_checks=True)
        self.client.force_login(self.owner)

    def form_token(self, response):
        self.assertEqual(response.status_code, 200)
        field = re.search(rb'name="csrfmiddlewaretoken" value="([A-Za-z0-9]+)"', response.content)
        self.assertIsNotNone(field)
        return field.group(1).decode('ascii')

    def proof_form(self, challenge, client=None):
        client = client or self.client
        url = reverse('email_ownership_proof', args=[challenge_token(challenge)])
        return url, self.form_token(client.get(url, secure=True))

    def assert_pending_without_email(self, challenge):
        self.owner.refresh_from_db()
        challenge.refresh_from_db()
        self.assertIsNone(challenge.consumed_at)
        self.assertEqual(self.owner.email, '')
        self.assertFalse(EmailAddress.objects.filter(user=self.owner).exists())

    def test_proof_get_sets_origin_only_policy_and_csrf_cookie_without_consuming(self):
        challenge = queue_challenge(self.owner, None, 'replace', self.address)
        url = reverse('email_ownership_proof', args=[challenge_token(challenge)])
        response = self.client.get(url, secure=True)
        token = self.form_token(response)
        self.assertEqual(response['Referrer-Policy'], 'strict-origin')
        cookie = response.cookies['csrftoken']
        self.assertTrue(cookie.value)
        self.assertTrue(cookie['secure'])
        self.assert_pending_without_email(challenge)
        # Passing the rendered token and GET cookie through CSRF validates the pair.
        reply = self.client.post(url, {'csrfmiddlewaretoken': token}, secure=True, HTTP_ORIGIN=self.origin)
        self.assertRedirects(reply, reverse('home'), fetch_redirect_response=False)

    def test_origin_only_referer_permits_confirmation_without_origin(self):
        challenge = queue_challenge(self.owner, None, 'replace', self.address)
        url, token = self.proof_form(challenge)
        reply = self.client.post(url, {'csrfmiddlewaretoken': token}, secure=True, HTTP_REFERER=self.origin + '/')
        self.assertRedirects(reply, reverse('home'), fetch_redirect_response=False)
        self.owner.refresh_from_db()
        self.assertTrue(verified_owner(self.owner, self.address))

    def test_missing_foreign_or_null_origin_evidence_is_rejected(self):
        challenge = queue_challenge(self.owner, None, 'replace', self.address)
        url, token = self.proof_form(challenge)
        for headers in (
            {},
            {'HTTP_ORIGIN': 'null'},
            {'HTTP_ORIGIN': 'https://other.example.com', 'HTTP_REFERER': self.origin + '/'},
            {'HTTP_REFERER': 'https://other.example.com/'},
        ):
            with self.subTest(headers=headers):
                response = self.client.post(url, {'csrfmiddlewaretoken': token}, secure=True, **headers)
                self.assertEqual(response.status_code, 403)
                self.assert_pending_without_email(challenge)

    def test_missing_or_invalid_csrf_token_is_rejected(self):
        challenge = queue_challenge(self.owner, None, 'replace', self.address)
        url, token = self.proof_form(challenge)
        invalid = ('b' if token[0] == 'a' else 'a') + token[1:]
        for data in ({}, {'csrfmiddlewaretoken': invalid}):
            with self.subTest(token_present=bool(data)):
                response = self.client.post(url, data, secure=True, HTTP_ORIGIN=self.origin)
                self.assertEqual(response.status_code, 403)
                self.assert_pending_without_email(challenge)

    def test_email_less_account_recovers_workspace_access_and_rejects_replay(self):
        from .test_fixtures import complete_onboarding, signature_storage

        signature_storage(self)
        complete_onboarding(self.owner)
        owner_id = self.owner.pk
        dashboard = reverse('central_dashboard')
        settings_url = reverse('account_email')
        self.assertRedirects(self.client.get(dashboard, secure=True), settings_url, fetch_redirect_response=False)
        token = self.form_token(self.client.get(settings_url, secure=True))
        requested = self.client.post(settings_url, {
            'action': 'replace', 'email': self.address, 'password': PASSWORD, 'csrfmiddlewaretoken': token,
        }, secure=True, HTTP_ORIGIN=self.origin)
        self.assertRedirects(requested, settings_url, fetch_redirect_response=False)
        challenge = EmailOwnershipChallenge.objects.get(user_id=owner_id, purpose='replace')
        self.assert_pending_without_email(challenge)

        url, token = self.proof_form(challenge)
        confirmed = self.client.post(url, {'csrfmiddlewaretoken': token}, secure=True, HTTP_ORIGIN=self.origin)
        self.assertRedirects(confirmed, reverse('home'), fetch_redirect_response=False)
        self.owner.refresh_from_db()
        challenge.refresh_from_db()
        address = EmailAddress.objects.get(email=self.address)
        self.assertEqual(address.user_id, owner_id)
        self.assertTrue(verified_owner(self.owner, self.address))
        self.assertIsNotNone(challenge.consumed_at)
        self.assertEqual(self.client.session['_auth_user_id'], str(owner_id))
        self.assertEqual(self.client.get(dashboard, secure=True).status_code, 200)

        consumed_at = challenge.consumed_at
        url, token = self.proof_form(challenge)
        replay = self.client.post(url, {'csrfmiddlewaretoken': token}, secure=True, HTTP_ORIGIN=self.origin)
        self.assertRedirects(replay, settings_url, fetch_redirect_response=False)
        challenge.refresh_from_db()
        self.assertEqual(challenge.consumed_at, consumed_at)
        self.assertEqual(EmailAddress.objects.get(user_id=owner_id).pk, address.pk)

    def test_wrong_account_cannot_confirm_with_valid_csrf(self):
        challenge = queue_challenge(self.owner, None, 'replace', self.address)
        wrong_user = account('wrong-account', 'wrong-account@example.com')
        other_client = Client(enforce_csrf_checks=True)
        other_client.force_login(wrong_user)
        url, token = self.proof_form(challenge, other_client)
        response = other_client.post(url, {'csrfmiddlewaretoken': token}, secure=True, HTTP_ORIGIN=self.origin)
        self.assertRedirects(response, reverse('account_email'), fetch_redirect_response=False)
        self.assert_pending_without_email(challenge)
        wrong_user.refresh_from_db()
        self.assertTrue(verified_owner(wrong_user, 'wrong-account@example.com'))

    def test_already_claimed_email_cannot_be_confirmed_with_valid_csrf(self):
        challenge = queue_challenge(self.owner, None, 'replace', self.address)
        existing_owner = account('already-owns-address', self.address)
        url, token = self.proof_form(challenge)
        response = self.client.post(url, {'csrfmiddlewaretoken': token}, secure=True, HTTP_ORIGIN=self.origin)
        self.assertRedirects(response, reverse('account_email'), fetch_redirect_response=False)
        self.assert_pending_without_email(challenge)
        self.assertEqual(EmailAddress.objects.get(email=self.address).user_id, existing_owner.pk)
        self.assertTrue(verified_owner(existing_owner, self.address))


class OwnershipDeliveryAndRemediationTests(TransactionTestCase):
    def test_legacy_google_cutover_requires_fresh_provenance(self):
        from django.db import connection
        from django.db.migrations.executor import MigrationExecutor
        from allauth.account.forms import EmailAwarePasswordResetTokenGenerator
        from allauth.account.utils import user_pk_to_url_str
        from django.conf import settings
        from django.contrib.sessions.backends.db import SessionStore
        from .email_auth import VerifiedResetForm
        from .models import Department, Invitation
        from .invitations import recipient_invitations

        previous = [('accounts', '0010_verificationemaildelivery')]
        latest = [('accounts', '0012_email_ownership_constraints')]
        executor = MigrationExecutor(connection)
        executor.migrate(previous)
        try:
            apps = executor.loader.project_state(previous + [('socialaccount', '0006_alter_socialaccount_extra_data')]).apps
            legacy = apps.get_model('accounts', 'User')(username='legacy', email='local@example.com')
            from django.contrib.auth.hashers import make_password
            legacy.password = make_password(PASSWORD)
            legacy.save()
            row = apps.get_model('account', 'EmailAddress').objects.create(
                user_id=legacy.pk, email=legacy.email, primary=True, verified=True,
            )
            SocialAccount.objects.create(user_id=legacy.pk, provider='google', uid='legacy-uid',
                                         extra_data={'email': legacy.email, 'email_verified': True})
            legacy_team = apps.get_model('accounts', 'Department').objects.create(name='Legacy Team')
            legacy_invite = apps.get_model('accounts', 'Invitation').objects.create(
                email='owner@b\u00fccher.example', department_id=legacy_team.pk, inviter_id=legacy.pk,
            )
            pre_cutover_user = User(pk=legacy.pk, email=legacy.email, password=legacy.password)
            old_key = EmailAwarePasswordResetTokenGenerator().make_token(pre_cutover_user)
            session = SessionStore()
            session['_auth_user_id'] = str(legacy.pk)
            session['_auth_user_backend'] = 'django.contrib.auth.backends.ModelBackend'
            session['_auth_user_hash'] = pre_cutover_user.get_session_auth_hash()
            session.save()
            self.client.cookies[settings.SESSION_COOKIE_NAME] = session.session_key
        finally:
            MigrationExecutor(connection).migrate(latest)
        user = User.objects.get(pk=legacy.pk)
        migrated_invite = Invitation.objects.get(pk=legacy_invite.pk)
        self.assertEqual(migrated_invite.recipient_key, 'owner@xn--bcher-kva.example')
        self.assertEqual((migrated_invite.email, migrated_invite.token, migrated_invite.expires_at),
                         (legacy_invite.email, legacy_invite.token, legacy_invite.expires_at))
        self.assertEqual(EmailAddress.objects.get(user=user).pk, row.pk)
        self.assertTrue(user.google_email_blocked)
        self.assertFalse(user.google_email_proof)
        self.assertTrue(user.check_password(PASSWORD))
        self.assertTrue(self.client.get(reverse('central_dashboard')).url.startswith(reverse('account_login')))
        self.client.force_login(user)
        self.assertEqual(self.client.get(reverse('central_dashboard')).url, reverse('account_email'))
        invitation = Invitation.objects.create(email=user.email, department=Department.objects.create(name='Team'),
                                               inviter=user)
        self.assertFalse(recipient_invitations(user).exists())
        self.assertEqual(self.client.post(reverse('accept_invitation', args=[invitation.token])).status_code, 403)
        reset = VerifiedResetForm({'email': user.email})
        self.assertTrue(reset.is_valid())
        self.assertFalse(reset.users)
        unreconciled_key = OwnershipResetToken().make_token(user)
        self.assertFalse(OwnershipResetToken().check_token(user, unreconciled_key))
        stale = reverse('account_reset_password_from_key', args=[user_pk_to_url_str(user), old_key])
        rejected = self.client.get(stale)
        self.assertEqual(rejected.status_code, 200)
        self.assertTrue(rejected.context['token_fail'])
        account('other', 'taken@example.com')
        self.assertEqual(google_login('legacy-uid', 'taken@example.com')[1].status_code, 400)
        user.refresh_from_db()
        self.assertEqual(EmailAddress.objects.get(user=user).pk, row.pk)
        self.assertFalse(verified_owner(user))
        self.assertEqual(google_login('legacy-uid', 'provider@example.com')[1].status_code, 302)
        user.refresh_from_db()
        self.assertTrue(verified_owner(user, 'provider@example.com'))
        self.assertFalse(OwnershipResetToken().check_token(user, old_key))
        self.assertFalse(OwnershipResetToken().check_token(user, unreconciled_key))
        self.assertEqual(SocialAccount.objects.get(uid='legacy-uid').user_id, user.pk)

    def test_sqlite_rebuild_detection_and_guarded_restoration(self):
        from django.core.management.base import CommandError
        from django.db import connection, models
        from .email_schema import schema_problems
        if connection.vendor != 'sqlite':
            self.skipTest('SQLite table rebuild')
        with connection.schema_editor() as editor:
            editor.add_constraint(EmailAddress, models.CheckConstraint(
                condition=models.Q(email__isnull=False), name='verimeet_test_rebuild'))
        try:
            self.assertEqual(list(schema_problems(connection).values()), ['missing'] * 4)
            for command in ('check_email_ownership', 'remediate_email_ownership'):
                with self.assertRaisesMessage(CommandError, 'Ownership schema failed'):
                    call_command(command, stdout=StringIO())
            with self.assertRaisesMessage(CommandError, 'writer-freeze'):
                call_command('check_email_ownership', '--restore-missing', stdout=StringIO())
            with connection.cursor() as cursor:
                cursor.execute('CREATE INDEX verimeet_unique_email_owner ON account_emailaddress(email)')
            self.assertEqual(schema_problems(connection)['verimeet_unique_email_owner'], 'incorrect definition')
            with self.assertRaisesMessage(CommandError, 'Incorrect ownership definitions'):
                call_command('check_email_ownership', '--restore-missing', '--confirm-writers-paused', stdout=StringIO())
        finally:
            with connection.cursor() as cursor:
                cursor.execute('DROP INDEX IF EXISTS verimeet_unique_email_owner')
            call_command('check_email_ownership', '--restore-missing', '--confirm-writers-paused', stdout=StringIO())
        self.assertEqual(schema_problems(connection), {})

    def test_malformed_privileged_write_fails_closed_and_is_reported(self):
        from django.core.management.base import CommandError
        user = account('malformed')
        EmailAddress.objects.create(user=user, email='a..b@.', primary=True, verified=True)
        User.objects.filter(pk=user.pk).update(email='a..b@.')
        user.refresh_from_db()
        self.assertFalse(verified_owner(user))
        output = StringIO()
        call_command('remediate_email_ownership', '--dry-run', stdout=output)
        self.assertIn('"unsupported": 1', output.getvalue())
        self.assertNotIn(user.email, output.getvalue())
        with self.assertRaisesMessage(CommandError, 'preflight failed'):
            call_command('check_email_ownership', stdout=StringIO())

    def test_release_hold_requires_matching_approved_state_and_preserves_identity(self):
        from django.core.management.base import CommandError
        from .management.commands.remediate_email_ownership import apply_manifest, snapshot
        from .models import Department, Membership
        google = account('stranded')
        provider = SocialAccount.objects.create(user=google, provider='google', uid='stranded')
        membership = Membership.objects.create(user=google, department=Department.objects.create(name='Team'))
        source = account('source', 'held@example.com')
        apply_manifest({'actions': [
            {'id': source.pk, 'expected': snapshot(source)[2], 'action': 'reset'},
            {'id': google.pk, 'expected': snapshot(google)[2], 'action': 'google_hold', 'source_user_id': source.pk},
        ]})
        google.refresh_from_db()
        row = EmailAddress.objects.get(user=google)
        challenge = queue_challenge(google, row, 'recover', row.email)
        plan = {'actions': [{'id': google.pk, 'expected': snapshot(google)[2], 'action': 'google_release_hold'}]}
        apply_manifest(plan)
        google.refresh_from_db()
        challenge.refresh_from_db()
        self.assertTrue(challenge.consumed_at)
        self.assertFalse(google.google_email_hold)
        self.assertTrue(google.google_email_blocked)
        self.assertEqual(google.email, '')
        self.assertFalse(EmailAddress.objects.filter(pk=row.pk).exists())
        self.assertTrue(SocialAccount.objects.filter(pk=provider.pk, uid='stranded', user=google).exists())
        self.assertTrue(Membership.objects.filter(pk=membership.pk, user=google).exists())
        with self.assertRaisesMessage(CommandError, 'has changed'):
            apply_manifest(plan)
        account('ordinary-claim', 'held@example.com')
        self.assertEqual(google_login('stranded', 'available@example.com')[1].status_code, 302)

    def test_legacy_collision_blocks_migration_until_explicit_cleanup(self):
        from django.db import connection
        from django.db.migrations.executor import MigrationExecutor
        from .management.commands.remediate_email_ownership import apply_manifest, snapshot

        previous = [('accounts', '0011_email_ownership_state')]
        latest = [('accounts', '0012_email_ownership_constraints')]
        MigrationExecutor(connection).migrate(previous)
        try:
            traditional = account('traditional', 'collision@example.com')
            retained = account('retained')
            EmailAddress.objects.create(user=retained, email='COLLISION@example.com', primary=True)
            User.objects.filter(pk=retained.pk).update(email='COLLISION@example.com')
            with self.assertRaisesMessage(RuntimeError, 'Email ownership preflight failed'):
                MigrationExecutor(connection).migrate(latest)
            retained.refresh_from_db()
            apply_manifest({'actions': [
                {'id': retained.pk, 'expected': snapshot(retained)[2], 'action': 'reset'},
            ]})
            self.assertEqual(EmailAddress.objects.get(user=traditional).email, 'collision@example.com')
            self.assertTrue(User.objects.get(pk=retained.pk).check_password(PASSWORD))
        finally:
            if 'retained' in locals():
                EmailAddress.objects.filter(user=retained).delete()
                User.objects.filter(pk=retained.pk).update(email='')
            MigrationExecutor(connection).migrate(latest)

    def test_challenge_delivery_uses_existing_worker_and_retry(self):
        from unittest.mock import patch
        user = account('member', 'old@example.com')
        challenge = queue_challenge(user, EmailAddress.objects.get(user=user), 'replace', 'new@example.com')
        delivery = VerificationEmailDelivery.objects.get(challenge=challenge)
        with patch('django.core.mail.EmailMessage.send', return_value=0):
            self.assertEqual(process_one(delivery.pk, 'http://localhost'), 'retried')
        VerificationEmailDelivery.objects.filter(pk=delivery.pk).update(next_attempt_at=timezone.now())
        self.assertEqual(process_one(delivery.pk, 'http://localhost'), 'submitted')

    def test_dry_run_and_approved_google_hold_preserve_users(self):
        from .management.commands.remediate_email_ownership import apply_manifest, snapshot
        from .models import Department, Membership
        traditional = account('traditional', 'held@example.com')
        team = Department.objects.create(name='Preserved Team')
        membership = Membership.objects.create(user=traditional, department=team)
        original_keys = (traditional.public_key, traditional.private_key)
        google = account('google')
        SocialAccount.objects.create(user=google, provider='google', uid='existing')
        output = StringIO()
        call_command('remediate_email_ownership', '--dry-run', stdout=output)
        self.assertIn('"google_inconsistent": 1', output.getvalue())
        self.assertNotIn('held@example.com', output.getvalue())
        apply_manifest({'actions': [
            {'id': traditional.pk, 'expected': snapshot(traditional)[2], 'action': 'reset'},
            {'id': google.pk, 'expected': snapshot(google)[2], 'action': 'google_hold',
             'source_user_id': traditional.pk},
        ]})
        traditional.refresh_from_db()
        google.refresh_from_db()
        self.assertTrue(traditional.check_password(PASSWORD))
        self.assertEqual((traditional.public_key, traditional.private_key), original_keys)
        self.assertTrue(Membership.objects.filter(pk=membership.pk, user=traditional, department=team).exists())
        self.assertEqual(google.email, 'held@example.com')
        self.assertFalse(EmailAddress.objects.get(user=google).verified)
        self.assertEqual(google_login('existing', 'different@example.com')[1].status_code, 400)
        self.assertEqual(google_login('existing', 'held@example.com')[1].status_code, 302)
        google.refresh_from_db()
        self.assertTrue(verified_owner(google))
