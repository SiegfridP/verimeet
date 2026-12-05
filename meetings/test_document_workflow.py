from unittest.mock import patch

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection, transaction
from django.db.models import F, QuerySet, Value
from django.test import Client, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from accounts.models import Department, Membership, User
from accounts.test_fixtures import complete_onboarding, signature_storage
from .crypto import (build_canonical_signing_payload, build_legacy_signing_payload,
                     document_signing_payload, sign_document_data, verify_meeting_signature)
from .models import Attendance, AuditLog, Meeting, QRSession, SigningVisualSnapshot
from .pdf import capture_document
from .workflow import ATTESTATION_TEXT, DOCUMENT


class DocumentWorkflowTests(TestCase):
    def setUp(self):
        signature_storage(self)
        self.department = Department.objects.create(name='Minutes department')
        self.ap = User.objects.create_user(username='minutes-ap')
        self.officer = User.objects.create_user(username='present-officer')
        self.absent = User.objects.create_user(username='absent-officer')
        self.admin = User.objects.create_user(username='global-admin', is_admin=True)
        complete_onboarding(self.ap, self.officer, self.absent)
        for user, role in ((self.ap, 'AP'), (self.officer, 'O'), (self.absent, 'O')):
            Membership.objects.create(department=self.department, user=user, role=role)
        self.client.force_login(self.ap)
        self.dashboard = reverse('department_dashboard', args=[self.department.pk])

    def create_document(self, *present):
        return self.client.post(reverse('create_meeting_dept', args=[self.department.pk]),
                                {'title': 'Approved minutes', 'minutes_content': 'Attendance review',
                                 'applicable_roster': [self.ap.pk, self.officer.pk, self.absent.pk], 'roster_reviewed': 'yes',
                                 'participants': [user.pk for user in present]})

    def route(self, name, *args):
        return reverse(name, args=[self.meeting.pk, *args])

    def assert_pending_count(self, response, count):
        self.assertContains(response, 'id="pending-signatures-heading">Pending Signatures')
        self.assertContains(response, f'<span class="badge badge-neutral vm-pending-count">{count}</span>',
                            count=1, html=True)

    def finalize(self, *present):
        self.assertEqual(self.create_document(*present).status_code, 302)
        self.meeting = Meeting.objects.latest('pk')
        self.assertEqual(self.client.post(self.route('finalize_meeting')).status_code, 302)
        self.meeting.refresh_from_db()

    def signing_session(self, signer=None):
        from django.test import Client
        workstation = Client()
        workstation.force_login(signer or self.officer)
        self.assertEqual(workstation.post(self.route('generate_personal_signing_qr')).status_code, 302)
        return QRSession.objects.get(meeting=self.meeting, scope=QRSession.PERSONAL,
                                     created_by=signer or self.officer, is_revoked=False)

    def test_automatic_roster_and_dashboard_finalize(self):
        self.assertContains(self.create_document(), 'Please select at least one attendee.')
        self.assertContains(self.create_document(self.admin), 'Select a valid choice')
        self.assertFalse(Meeting.objects.exists())
        self.assertEqual(self.client.post(reverse('create_meeting_dept', args=[self.department.pk]), {
            'title': 'Automatic roster', 'applicable_roster': [self.admin.pk], 'participants': [self.ap.pk],
        }).status_code, 302)
        self.meeting = Meeting.objects.get()
        self.assertEqual(self.meeting.workflow_version, DOCUMENT)
        captured = {entry['user_id'] for entry in self.meeting.draft_roster}
        self.assertEqual(captured, {self.ap.pk, self.officer.pk, self.absent.pk})
        newcomer = User.objects.create_user(username='late-joiner')
        Membership.objects.create(user=newcomer, department=self.department)
        Membership.objects.filter(user=self.absent).delete()
        self.assertNotContains(self.client.get(self.route('assign_participants')), 'Applicable roster')
        self.assertContains(self.client.post(self.route('assign_participants'), {
            'participants': [newcomer.pk]}), 'Select a valid choice')
        self.assertContains(self.client.post(self.route('assign_participants'), {
            'participants': [self.absent.pk]}), 'Select a valid choice')
        self.assertContains(self.client.post(self.route('assign_participants'), {
            'participants': []}), 'Please select at least one attendee.')
        self.assertContains(self.client.get(self.dashboard), self.route('finalize_meeting'), count=2)
        self.assertEqual(self.client.post(self.route('finalize_meeting')).status_code, 302)
        self.assertNotContains(self.client.get(self.dashboard), self.route('finalize_meeting'))
        self.assertEqual({entry['user_id'] for entry in self.meeting.historical_roster.entries}, captured)

    def test_conversion_is_explicit_and_refuses_history(self):
        self.meeting = Meeting.objects.create(department=self.department, title='Legacy draft')
        Attendance.objects.create(meeting=self.meeting, user=self.absent)
        data = {'applicable_roster': [self.officer.pk], 'participants': [self.officer.pk]}
        self.assertContains(self.client.post(self.route('assign_participants'), data), 'Confirm the conversion')
        self.assertEqual(self.client.post(self.route('assign_participants'), dict(data, convert='yes')).status_code, 302)
        self.meeting.refresh_from_db()
        self.assertEqual(self.meeting.workflow_version, DOCUMENT)
        self.assertEqual({entry['user_id'] for entry in self.meeting.draft_roster},
                         {self.ap.pk, self.officer.pk, self.absent.pk})
        event = AuditLog.objects.get(meeting=self.meeting, event_type='meeting.workflow_converted')
        self.assertEqual(event.metadata['roster_basis'], 'eligible_membership_at_conversion')
        self.meeting = Meeting.objects.create(department=self.department, title='Evidence-bearing draft')
        Attendance.objects.create(meeting=self.meeting, user=self.officer, status='Late')
        self.assertEqual(self.client.post(self.route('assign_participants'), dict(data, convert='yes')).status_code, 403)

    def test_retired_urls_signing_and_archive(self):
        self.finalize(self.ap, self.officer)
        session = self.signing_session()
        for route, args in (('generate_attendance_qr', ()), ('scan_attendance_qr', ()),
                            ('update_attendance_status', (self.meeting.attendees.first().pk,))):
            self.assertEqual(self.client.post(self.route(route, *args), {'token': session.token}).status_code, 410)
        self.assert_pending_count(self.client.get(self.dashboard), 1)
        old_confirmation = self.client.get(self.route('archive_meeting')).context['confirmation']
        self.client.force_login(self.absent)
        self.assertContains(self.client.get(self.route('review_meeting')), 'absent-officer')
        self.assertEqual(self.client.post(self.route('sign_meeting'), {
            'token': session.token, 'acknowledge': 'yes'}).status_code, 403)
        self.assert_pending_count(self.client.get(self.dashboard), 0)
        self.client.force_login(self.officer)
        self.assert_pending_count(self.client.get(self.dashboard), 1)
        self.assertContains(self.client.get(self.route('sign_meeting'), {'token': session.token}), ATTESTATION_TEXT)
        self.assertEqual(self.client.post(self.route('sign_meeting'), {'token': session.token}).status_code, 400)
        with patch('meetings.visual_evidence.capture', side_effect=ValueError):
            self.assertEqual(self.client.post(self.route('sign_meeting'), {
                'token': session.token, 'acknowledge': 'yes'}).status_code, 400)
        row = self.meeting.attendees.get(user=self.officer)
        self.assertFalse(row.has_signed)
        self.assertEqual(self.client.post(self.route('sign_meeting'), {
            'token': session.token, 'acknowledge': 'yes', 'annotation': 'Reviewed'}).status_code, 302)
        row.refresh_from_db()
        self.assertTrue(SigningVisualSnapshot.objects.filter(attendance=row).exists())
        self.assert_pending_count(self.client.get(self.dashboard), 0)
        self.assertEqual(self.client.post(self.route('sign_meeting'), {
            'token': session.token, 'acknowledge': 'yes'}).status_code, 403)
        self.client.force_login(self.ap)
        stale = self.client.post(self.route('archive_meeting'), {'confirmation': old_confirmation, 'archive': 'yes'})
        self.assertContains(stale, 'Signature progress changed', status_code=409)
        self.assertEqual(stale.context['outstanding_count'], 1)
        self.assertEqual(self.client.post(self.route('archive_meeting'), {
            'confirmation': stale.context['confirmation'], 'archive': 'yes'}).status_code, 302)
        self.meeting.refresh_from_db()
        self.assertEqual(self.meeting.status, 'Archived')
        event = AuditLog.objects.get(meeting=self.meeting, event_type='meeting.archived')
        self.assertEqual(event.user, self.ap)
        self.assertEqual(event.metadata['outstanding_ids'], [self.ap.pk])
        document = capture_document(self.meeting.pk)
        self.assertEqual([item['status'] for item in document['attendees']], ['Present', 'Present'])
        self.assertEqual([item['verification'] for item in document['attendees']],
                         ['Unsigned', 'Valid roster-bound ECDSA signature'])
        self.assertEqual(document['absent'], [{'name': self.absent.username}])
        self.assert_pending_count(self.client.get(self.dashboard), 0)
        self.assertEqual(self.client.get(self.route('sign_meeting'), {'token': session.token}).status_code, 403)

    def test_archived_public_qr_and_access_after_membership_change(self):
        self.finalize(self.officer)
        session = self.signing_session()
        roster = self.meeting.historical_roster.entries
        self.client.force_login(self.officer)
        membership = Membership.objects.get(department=self.department, user=self.officer)
        membership.role = 'AP'
        membership.save(update_fields=['role'])
        self.assert_pending_count(self.client.get(self.dashboard), 1)
        self.assertEqual(self.client.post(self.route('sign_meeting'), {
            'token': session.token, 'acknowledge': 'yes'}).status_code, 302)
        self.client.force_login(self.ap)
        self.assertEqual(self.client.post(self.route('archive_meeting'), {
            'confirmation': 'invalid', 'archive': 'yes'}).status_code, 400)
        confirmation = self.client.get(self.route('archive_meeting')).context['confirmation']
        self.assertEqual(self.client.post(self.route('archive_meeting'), {
            'confirmation': confirmation}).status_code, 400)
        self.meeting.refresh_from_db()
        self.assertEqual(self.meeting.status, 'Finished')
        self.assertEqual(self.client.post(self.route('archive_meeting'), {
            'confirmation': confirmation, 'archive': 'yes'}).status_code, 302)
        self.client.force_login(self.officer)
        response = self.client.post(self.route('my_signature_verification_qr'))
        self.assertIn(response.status_code, (200, 302))
        from .crypto import decrypt_verification_token
        from .models import VerificationQR
        qr = VerificationQR.objects.get(attendance__user=self.officer)
        public_url = reverse('verify_individual_signature')
        public_data = {'token': decrypt_verification_token(qr.encrypted_token)}
        self.client.logout()
        self.assertContains(self.client.get(public_url, public_data), 'The signer confirmed attendance')
        self.client.force_login(self.officer)
        self.assertEqual(self.client.post(self.route('revoke_my_signature_verification_qr')).status_code, 302)
        self.assertContains(self.client.get(public_url, public_data), 'revoked')
        membership.delete()
        self.assertEqual(Meeting.objects.get(pk=self.meeting.pk).historical_roster.entries, roster)
        self.client.force_login(self.absent)
        self.assertContains(self.client.get(self.route('review_meeting')), 'Signing is closed.')
        with patch('meetings.pdf.generate_meeting_pdf', return_value=b'%PDF-test') as render_pdf:
            self.assertEqual(self.client.get(self.route('export_meeting_pdf')).status_code, 200)
        self.assertTrue(render_pdf.call_args.args[0]['officer_read_only'])

    def test_payload_dispatch_and_tampering(self):
        self.finalize(self.officer)
        snapshot = self.meeting.historical_roster
        signature = sign_document_data(self.officer.private_key,
            document_signing_payload(self.meeting, self.officer.pk, 'note', snapshot))
        verify = lambda value: verify_meeting_signature(self.meeting, self.officer.pk,
            self.officer.public_key, 'note', value, snapshot)
        self.assertTrue(verify(signature)['valid'])
        with patch('meetings.workflow.ATTESTATION', 2):
            self.assertFalse(verify(signature)['valid'])
        snapshot.entries[0]['name'] = 'Altered roster identity'
        self.assertFalse(verify(signature)['valid'])
        legacy = Meeting.objects.create(department=self.department, title='Legacy', minutes_content='Text')
        for payload, expected in (
                (build_canonical_signing_payload(legacy.pk, self.department.pk, 'Legacy', 'Text', 'note'), 'canonical'),
                (build_legacy_signing_payload('Text', 'note'), 'legacy')):
            signed = sign_document_data(self.officer.private_key, payload)
            result = verify_meeting_signature(legacy, self.officer.pk, self.officer.public_key, 'note', signed)
            self.assertEqual(result['format'], expected)
            self.assertFalse(verify(signed)['valid'])

    def test_pending_query_count_does_not_grow_with_rows(self):
        from .models import HistoricalRoster
        self.finalize(self.officer, self.ap)
        entries = self.meeting.historical_roster.entries
        counts = {self.officer.pk: [], self.ap.pk: []}
        previous = 1
        for total in (1, 12, 32, 100, 500):
            # Replicate finalized fixture data in batches to measure dashboard reads.
            copies = QuerySet(model=Meeting, using=connection.alias).bulk_create([
                Meeting(department=self.department, status='Finished', title=f'Fixture {index}',
                        workflow_version=DOCUMENT) for index in range(previous, total)
            ])
            QuerySet(model=HistoricalRoster, using=connection.alias).bulk_create([
                HistoricalRoster(meeting=copy, version=DOCUMENT, entries=entries) for copy in copies
            ])
            QuerySet(model=Attendance, using=connection.alias).bulk_create([
                Attendance(meeting=copy, user=user, status='Attended')
                for copy in copies for user in (self.ap, self.officer)
            ])
            previous = total
            for user in (self.officer, self.ap):
                self.client.force_login(user)
                with CaptureQueriesContext(connection) as queries:
                    response = self.client.get(self.dashboard)
                    self.assert_pending_count(response, total)
                    self.assertEqual(len(response.context['pending_documents']), min(10, total))
                counts[user.pk].append(len(queries))
                self.assertTrue(any(f'LIMIT {min(10, total)}' in query['sql'] and 'EXCEPT' in query['sql']
                                    for query in queries))
                self.assertFalse(any('meetings_qrsession' in query['sql'].lower() for query in queries))
        for user in (self.officer, self.ap):
            self.assertEqual(len(set(counts[user.pk])), 1, counts)
        print(f'Dashboard queries for 1, 12, 32, 100, 500: Officer {counts[self.officer.pk]}, AP {counts[self.ap.pk]}')

    def test_personal_qr_owner_and_shared_compatibility(self):
        self.finalize(self.ap, self.officer)
        self.assertEqual(self.client.post(self.route('generate_signing_qr')).status_code, 403)
        self.assertEqual(self.client.post(self.route('projector_qr_view')).status_code, 403)
        self.assertNotContains(self.client.get(self.route('review_meeting')), 'Display Projector QR')
        officer_qr = self.signing_session()
        self.assertEqual(self.signing_session().pk, officer_qr.pk)
        ap_qr = self.signing_session(self.ap)
        self.assertNotEqual(ap_qr.pk, officer_qr.pk)
        display = self.route('view_personal_signing_qr', officer_qr.pk)
        sign = self.route('sign_meeting')
        for user in (self.ap, self.admin, self.absent):
            self.client.force_login(user)
            self.assertEqual(self.client.get(display).status_code, 404)
            self.assertEqual(self.client.get(sign, {'token': officer_qr.token}).status_code, 403)
            self.assertEqual(self.client.post(sign, {'token': officer_qr.token, 'acknowledge': 'yes'}).status_code, 403)
        self.assertEqual(self.client.post(self.route('generate_personal_signing_qr')).status_code, 403)
        self.client.force_login(self.ap)
        self.assertEqual(self.client.get(self.route('view_qr_session', officer_qr.pk)).status_code, 404)
        self.assertEqual(self.client.post(self.route('revoke_qr_session', officer_qr.pk)).status_code, 404)
        self.assertNotContains(self.client.get(self.route('projector_qr_view')), officer_qr.token)
        ap_view = self.client.get(self.route('view_personal_signing_qr', ap_qr.pk))
        self.assertContains(ap_view, 'Personal Signing')
        self.assertIn('no-store', ap_view['Cache-Control'])
        self.assertEqual(ap_view['Referrer-Policy'], 'strict-origin')
        shared = QRSession.objects.create(meeting=self.meeting, created_by=self.ap, purpose='signing',
                                          token='pre-existing-shared', expires_at=ap_qr.expires_at)
        self.assertEqual(shared.scope, QRSession.SHARED)
        self.assertContains(self.client.get(self.route('view_qr_session', shared.pk)), shared.token)
        self.client.force_login(self.officer)
        self.assertContains(self.client.get(sign, {'token': shared.token}), ATTESTATION_TEXT)
        with self.assertRaises(PermissionDenied):
            QRSession.objects.filter(pk=officer_qr.pk).update(created_by=self.ap)
        officer_qr.scope = QRSession.SHARED
        with self.assertRaises(PermissionDenied):
            officer_qr.save(update_fields=['scope'])

    def test_personal_qr_mobile_login_expiry_revoke_and_closure(self):
        from datetime import timedelta
        from allauth.account.models import EmailAddress
        from django.utils import timezone

        self.officer.email = 'qr-officer@example.com'
        self.officer.set_password('personal-test-password')
        self.officer.save(update_fields=['email', 'password'])
        EmailAddress.objects.create(user=self.officer, email=self.officer.email, verified=True, primary=True)
        self.finalize(self.officer)
        session = self.signing_session()
        QRSession.objects.filter(pk=session.pk).update(expires_at=timezone.now() - timedelta(seconds=1))
        self.client.force_login(self.officer)
        self.assertEqual(self.client.get(self.route('view_personal_signing_qr', session.pk)).status_code, 410)
        self.client.post(self.route('generate_personal_signing_qr'))
        replacement = QRSession.objects.latest('pk')
        self.assertNotEqual(replacement.pk, session.pk)
        self.assertEqual(self.client.post(self.route('revoke_personal_signing_qr', replacement.pk)).status_code, 302)
        self.client.post(self.route('generate_personal_signing_qr'))
        current = QRSession.objects.latest('pk')
        self.assertNotEqual(current.pk, replacement.pk)
        mobile = Client()
        scan = self.route('sign_meeting') + '?token=' + current.token
        login = reverse('account_login')
        self.assertTrue(mobile.get(scan)['Location'].startswith(login + '?next='))
        credentials = {'login': self.officer.username, 'password': 'personal-test-password', 'next': scan}
        self.assertRedirects(mobile.post(login, credentials), scan)
        self.assertContains(mobile.get(scan), ATTESTATION_TEXT)
        self.client.force_login(self.ap)
        closure = self.client.get(self.route('archive_meeting'))
        self.assertContains(closure, 'Confirm Signing Lock')
        self.assertContains(closure, 'cannot be undone')
        self.assertEqual(self.client.post(self.route('archive_meeting'), {
            'archive': 'yes', 'confirmation': closure.context['confirmation'],
        }).status_code, 302)
        self.assertContains(self.client.get(self.dashboard, {'status': 'Archived'}), 'Signing Locked')
        self.assert_pending_count(mobile.get(self.dashboard), 0)
        self.assertEqual(mobile.post(self.route('generate_personal_signing_qr')).status_code, 403)
        self.assertEqual(mobile.post(scan, {'acknowledge': 'yes'}).status_code, 403)
        self.assertFalse(self.meeting.attendees.filter(has_signed=True).exists())

    def personal_csrf_paths(self, operation, session):
        if operation == 'sign':
            action = self.route('sign_meeting')
            return f'{action}?token={session.token}', action
        return (self.route('view_personal_signing_qr', session.pk),
                self.route('revoke_personal_signing_qr', session.pk))

    def assert_personal_csrf_state(self, session, *, signed=False, revoked=False):
        attendance = self.meeting.attendees.get(user=self.officer)
        session.refresh_from_db()
        self.assertIs(attendance.has_signed, signed)
        self.assertEqual(attendance.cryptographic_signature is not None, signed)
        self.assertEqual(attendance.signed_at is not None, signed)
        self.assertEqual(SigningVisualSnapshot.objects.filter(attendance=attendance).count(), int(signed))
        self.assertEqual(list(session.usages.values_list('user_id', flat=True)),
                         [self.officer.pk] if signed else [])
        self.assertIs(session.is_revoked, revoked)
        self.assertEqual(session.revoked_at is not None, revoked)
        self.assertEqual(session.revoked_by_id, self.officer.pk if revoked else None)
        events = AuditLog.objects.filter(meeting=self.meeting)
        self.assertEqual(events.filter(event_type='signature.created').count(), int(signed))
        self.assertEqual(events.filter(event_type='qr.revoked').count(), int(revoked))

    @override_settings(SECURE_PROXY_SSL_HEADER=('HTTP_X_FORWARDED_PROTO', 'https'),
                       SECURE_SSL_REDIRECT=True, CSRF_COOKIE_SECURE=True, SESSION_COOKIE_SECURE=True,
                       CSRF_TRUSTED_ORIGINS=['https://testserver'])
    def test_personal_signing_and_revocation_enforce_csrf_over_https(self):
        with override_settings(SECURE_SSL_REDIRECT=False):
            self.finalize(self.officer, self.ap)
            session = self.signing_session()
            ap_session = self.signing_session(self.ap)
        origin = 'https://testserver'
        for operation in ('sign', 'revoke'):
            page, action = self.personal_csrf_paths(operation, session)
            for case, headers, invalid, expected in (
                ('same origin', {'HTTP_ORIGIN': origin, 'HTTP_REFERER': origin + '/'}, None, 302),
                ('origin only', {'HTTP_ORIGIN': origin}, None, 302),
                ('referer only', {'HTTP_REFERER': origin + '/'}, None, 302),
                ('opaque origin', {'HTTP_ORIGIN': 'null'}, None, 403),
                ('missing headers', {}, None, 403),
                ('foreign origin', {'HTTP_ORIGIN': 'https://other.example'}, None, 403),
                ('foreign referer', {'HTTP_REFERER': 'https://other.example/'}, None, 403),
                ('missing cookie', {'HTTP_ORIGIN': origin}, 'missing cookie', 403),
                ('mismatched cookie', {'HTTP_ORIGIN': origin}, 'mismatched cookie', 403),
                ('missing token', {'HTTP_ORIGIN': origin}, 'missing token', 403),
                ('mismatched token', {'HTTP_ORIGIN': origin}, 'mismatched token', 403),
            ):
                with self.subTest(operation=operation, case=case), transaction.atomic():
                    client = Client(enforce_csrf_checks=True, HTTP_X_FORWARDED_PROTO='https')
                    client.force_login(self.officer)
                    form = client.get(page)
                    self.assertContains(form, 'name="csrfmiddlewaretoken"')
                    self.assertTrue(form.wsgi_request.is_secure())
                    self.assertEqual(form['Referrer-Policy'], 'strict-origin')
                    self.assertIn('no-store', form['Cache-Control'])
                    data = {'csrfmiddlewaretoken': str(form.context['csrf_token']),
                            'token': session.token, 'acknowledge': 'yes'}
                    if invalid == 'missing cookie':
                        del client.cookies['csrftoken']
                    elif invalid == 'mismatched cookie':
                        client.cookies['csrftoken'] = 'A' * 32
                    elif invalid == 'missing token':
                        del data['csrfmiddlewaretoken']
                    elif invalid == 'mismatched token':
                        data['csrfmiddlewaretoken'] = 'A' * 64
                    response = client.post(action, data, **headers)
                    self.assertEqual(response.status_code, expected)
                    if expected == 403:
                        self.assertContains(response, 'CSRF verification failed', status_code=403)
                    self.assert_personal_csrf_state(session, signed=expected == 302 and operation == 'sign',
                                                  revoked=expected == 302 and operation == 'revoke')
                    transaction.set_rollback(True)

            other_client = Client(enforce_csrf_checks=True, HTTP_X_FORWARDED_PROTO='https')
            other_client.force_login(self.ap)
            own_page, _ = self.personal_csrf_paths(operation, ap_session)
            own_form = other_client.get(own_page)
            self.assertEqual(own_form.status_code, 200)
            denied = other_client.post(action, {'csrfmiddlewaretoken': str(own_form.context['csrf_token']),
                                               'token': session.token, 'acknowledge': 'yes'}, HTTP_ORIGIN=origin)
            self.assertEqual(denied.status_code, 403 if operation == 'sign' else 404)
            self.assertNotContains(denied, 'CSRF verification failed', status_code=denied.status_code)
            self.assert_personal_csrf_state(session)

    @override_settings(SECURE_PROXY_SSL_HEADER=('HTTP_X_FORWARDED_PROTO', 'https'),
                       SECURE_SSL_REDIRECT=True, CSRF_COOKIE_SECURE=True, SESSION_COOKIE_SECURE=True,
                       CSRF_TRUSTED_ORIGINS=['https://testserver'])
    def test_personal_forms_require_fresh_csrf_token_after_login(self):
        from allauth.account.models import EmailAddress

        self.officer.email = 'csrf-officer@example.com'
        self.officer.set_password('personal-csrf-test-password')
        self.officer.save(update_fields=['email', 'password'])
        EmailAddress.objects.create(user=self.officer, email=self.officer.email, verified=True, primary=True)
        with override_settings(SECURE_SSL_REDIRECT=False):
            self.finalize(self.officer)
            session = self.signing_session()
        for operation in ('sign', 'revoke'):
            with self.subTest(operation=operation), transaction.atomic():
                page, action = self.personal_csrf_paths(operation, session)
                client = Client(enforce_csrf_checks=True, HTTP_X_FORWARDED_PROTO='https',
                                HTTP_ORIGIN='https://testserver')
                continuation = client.get(page)
                self.assertEqual(continuation.status_code, 302)
                login = client.get(continuation['Location'])
                stale = str(login.context['csrf_token'])
                previous_cookie = client.cookies['csrftoken'].value
                login_result = client.post(continuation['Location'], {
                    'login': self.officer.username, 'password': 'personal-csrf-test-password',
                    'csrfmiddlewaretoken': stale, 'next': page,
                })
                self.assertRedirects(login_result, page, fetch_redirect_response=False)
                self.assertNotEqual(previous_cookie, client.cookies['csrftoken'].value)
                form = client.get(page)
                self.assertContains(form, 'name="csrfmiddlewaretoken"')
                data = {'csrfmiddlewaretoken': stale, 'token': session.token, 'acknowledge': 'yes'}
                self.assertContains(client.post(action, data), 'CSRF verification failed', status_code=403)
                self.assert_personal_csrf_state(session)
                data['csrfmiddlewaretoken'] = str(form.context['csrf_token'])
                self.assertEqual(client.post(action, data).status_code, 302)
                self.assert_personal_csrf_state(session, signed=operation == 'sign', revoked=operation == 'revoke')
                transaction.set_rollback(True)

    def test_legacy_attendee_can_issue_and_use_personal_qr(self):
        self.meeting = Meeting.objects.create(department=self.department, title='Legacy QR')
        attendance = Attendance.objects.create(meeting=self.meeting, user=self.officer, status='Late')
        self.meeting.status = 'Finished'
        self.meeting.save()
        session = self.signing_session()
        mobile = Client()
        mobile.force_login(self.officer)
        self.assertEqual(mobile.post(self.route('sign_meeting'), {'token': session.token}).status_code, 302)
        attendance.refresh_from_db()
        self.assertTrue(verify_meeting_signature(self.meeting, self.officer.pk, self.officer.public_key,
                                               attendance.annotation, attendance.cryptographic_signature)['valid'])
        self.assertEqual(session.usages.get().user_id, self.officer.pk)

    def test_historical_global_admin_cannot_sign_with_any_legacy_token(self):
        from datetime import timedelta
        from django.utils import timezone
        from .crypto import generate_hmac_qr_token

        self.meeting = Meeting.objects.create(department=self.department, title='Historical assignments')
        attendees = [self.meeting.attendees.create(user=user, status=status)
                     for user, status in ((self.officer, 'Attended'), (self.ap, 'Late'))]
        self.meeting.status = 'Finished'
        self.meeting.save()
        shared = QRSession.objects.create(meeting=self.meeting, created_by=self.admin, purpose='signing',
                                          token='historical-shared', expires_at=timezone.now() + timedelta(hours=1))
        timestamp = str(int(timezone.now().timestamp()))
        for attendance in attendees:
            user = attendance.user
            personal = self.signing_session(user)
            # Model an inconsistent historical assignment, outside supported role writes.
            User._base_manager.filter(pk=user.pk).update(is_admin=True)
            user.refresh_from_db()
            self.client.force_login(user)
            for data in ({'token': shared.token}, {'token': personal.token}, *(
                {'t': timestamp, 'sig': generate_hmac_qr_token(self.meeting.pk, timestamp, purpose=purpose)}
                for purpose in (None, 'signing')
            )):
                with self.subTest(status=attendance.status, data=data):
                    self.assertEqual(self.client.get(self.route('sign_meeting'), data).status_code, 403)
                    self.assertEqual(self.client.post(self.route('sign_meeting'), data).status_code, 403)
            attendance.refresh_from_db()
            self.assertFalse(attendance.has_signed)
            self.assertIsNone(attendance.cryptographic_signature)
            self.assertFalse(personal.usages.exists())
        self.assertFalse(shared.usages.exists())
        self.assertFalse(SigningVisualSnapshot.objects.exists())
        self.assertFalse(AuditLog.objects.filter(meeting=self.meeting, event_type='signature.created').exists())

    def test_existing_legacy_signature_verifies_after_historical_admin_role_change(self):
        from .crypto import decrypt_verification_token
        from .models import VerificationQR

        self.meeting = Meeting.objects.create(department=self.department, title='Historical signature')
        attendance = self.meeting.attendees.create(user=self.ap, status='Late')
        self.meeting.status = 'Finished'
        self.meeting.save()
        session = self.signing_session(self.ap)
        self.assertEqual(self.client.post(self.route('sign_meeting'), {'token': session.token}).status_code, 302)
        self.assertEqual(self.client.post(self.route('my_signature_verification_qr')).status_code, 302)
        qr = VerificationQR.objects.get(attendance=attendance)
        User._base_manager.filter(pk=self.ap.pk).update(is_superuser=True)
        response = Client().get(reverse('verify_individual_signature'), {
            'token': decrypt_verification_token(qr.encrypted_token),
        })
        self.assertContains(response, 'Authentic Digital Signature Verified')

    def test_signing_rechecks_global_admin_exclusion_after_locking(self):
        from datetime import timedelta
        from django.utils import timezone
        from .attendance_integrity import lock_mutable_meetings

        self.meeting = Meeting.objects.create(department=self.department, title='Legacy revalidation')
        attendance = self.meeting.attendees.create(user=self.officer, status='Attended')
        self.meeting.status = 'Finished'
        self.meeting.save()
        session = QRSession.objects.create(meeting=self.meeting, created_by=self.ap, purpose='signing',
                                           token='legacy-role-recheck', expires_at=timezone.now() + timedelta(hours=1))

        def lock_then_simulate_historical_admin(meeting_ids):
            lock_mutable_meetings(meeting_ids)
            User._base_manager.filter(pk=self.officer.pk).update(is_superuser=True)

        self.client.force_login(self.officer)
        with patch('meetings.views.lock_mutable_meetings', side_effect=lock_then_simulate_historical_admin):
            response = self.client.post(self.route('sign_meeting'), {'token': session.token})
        self.assertContains(response, 'Signing is no longer available.', status_code=403)
        attendance.refresh_from_db()
        self.assertFalse(attendance.has_signed)
        self.assertFalse(SigningVisualSnapshot.objects.filter(attendance=attendance).exists())
        self.assertFalse(session.usages.exists())
        self.assertFalse(AuditLog.objects.filter(meeting=self.meeting, event_type='signature.created').exists())

    def test_revoked_personal_session_cannot_be_reactivated_after_replacement(self):
        self.finalize(self.officer)
        stale = self.signing_session()
        self.client.force_login(self.officer)
        self.assertEqual(self.client.post(self.route('revoke_personal_signing_qr', stale.pk)).status_code, 302)
        replacement = self.signing_session()
        self.assertNotEqual(stale.pk, replacement.pk)
        self.assertEqual(self.signing_session().pk, replacement.pk)
        sessions = QRSession.objects.filter(pk=stale.pk)
        for write, operation in (
            ('full save', stale.save),
            ('partial save', lambda: stale.save(update_fields=['is_revoked'])),
            ('queryset update', lambda: sessions.update(is_revoked=False)),
            ('expression update', lambda: sessions.update(is_revoked=Value(False))),
            ('bulk update', lambda: QRSession.objects.bulk_update([stale], ['is_revoked'])),
            ('bulk conflict update', lambda: QRSession.objects.bulk_create(
                [stale], update_conflicts=True, update_fields=['is_revoked'], unique_fields=['token'],
            )),
        ):
            with self.subTest(write=write):
                with self.assertRaises(PermissionDenied):
                    operation()
                persisted = sessions.get()
                self.assertIs(persisted.is_revoked, True)
                self.assertFalse(persisted.is_active)
                self.assertIsNotNone(persisted.revoked_at)
                self.assertEqual(persisted.revoked_by_id, self.officer.pk)
        self.assertTrue(replacement.is_active)
        self.assertEqual(self.client.get(self.route('view_personal_signing_qr', stale.pk)).status_code, 410)
        self.assertEqual(self.client.post(self.route('sign_meeting'), {
            'token': stale.token, 'acknowledge': 'yes',
        }).status_code, 403)
        self.assertEqual(QRSession.objects.filter(meeting=self.meeting, is_revoked=False).count(), 1)

    def test_revoked_personal_session_rejects_expression_saves(self):
        self.finalize(self.officer)
        session = self.signing_session()
        self.client.force_login(self.officer)
        self.assertEqual(self.client.post(self.route('revoke_personal_signing_qr', session.pk)).status_code, 302)
        session.refresh_from_db()
        revoked_at = session.revoked_at
        self.assertIsNotNone(revoked_at)

        for value in (Value(False), ~F('is_revoked'), Value(True), 0, '0'):
            for fields in (None, ['is_revoked']):
                with self.subTest(value=value, update_fields=fields):
                    session.is_revoked = value
                    with self.assertNumQueries(0), self.assertRaisesMessage(
                        PermissionDenied, 'revocation requires a Boolean value',
                    ):
                        session.save(update_fields=fields)
                    session.refresh_from_db()
                    self.assertIs(session.is_revoked, True)
                    self.assertFalse(session.is_active)
                    self.assertEqual(session.revoked_at, revoked_at)
                    self.assertEqual(session.revoked_by_id, self.officer.pk)

    def test_personal_session_requires_boolean_revocation_on_active_save_and_insert(self):
        self.finalize(self.officer)
        session = self.signing_session()
        session.is_revoked = Value(True)
        with self.assertRaisesMessage(PermissionDenied, 'revocation requires a Boolean value'):
            session.save(update_fields=['is_revoked'])
        session.refresh_from_db()
        self.assertIs(session.is_revoked, False)
        self.assertTrue(session.is_active)

        with self.assertRaisesMessage(PermissionDenied, 'revocation requires a Boolean value'):
            QRSession.objects.create(meeting=self.meeting, created_by=self.officer,
                                     purpose=QRSession.PURPOSE_SIGNING, scope=QRSession.PERSONAL,
                                     token='invalid-revocation-value', expires_at=session.expires_at,
                                     is_revoked=0)
        self.assertFalse(QRSession.objects.filter(token='invalid-revocation-value').exists())

    def test_partial_save_of_expiry_preserves_persisted_revocation(self):
        from datetime import timedelta

        self.finalize(self.officer)
        stale = self.signing_session()
        session = QRSession.objects.get(pk=stale.pk)
        session.is_revoked = True
        session.save(update_fields=['is_revoked'])
        session.refresh_from_db()
        self.assertIs(session.is_revoked, True)
        self.assertFalse(session.is_active)

        for value in (False, Value(False)):
            with self.subTest(value=value):
                stale.is_revoked = value
                stale.expires_at += timedelta(minutes=1)
                stale.save(update_fields=['expires_at'])
                session.refresh_from_db()
                self.assertEqual(session.expires_at, stale.expires_at)
                self.assertIs(session.is_revoked, True)
                self.assertFalse(session.is_active)

    def test_shared_display_never_renders_inactive_tokens(self):
        from datetime import timedelta
        from django.utils import timezone

        self.finalize(self.officer)
        personal = self.signing_session()
        self.assertNotContains(self.client.get(self.route('view_qr_session', personal.pk)),
                               personal.token, status_code=404)
        shared = QRSession.objects.create(meeting=self.meeting, created_by=self.ap, purpose='signing',
                                          token='existing-shared-v2', expires_at=personal.expires_at)
        url = self.route('view_qr_session', shared.pk)
        self.assertContains(self.client.get(url), shared.token)
        QRSession.objects.filter(pk=shared.pk).update(expires_at=timezone.now() - timedelta(seconds=1))
        self.assertNotContains(self.client.get(url), shared.token, status_code=410)
        QRSession.objects.filter(pk=shared.pk).update(expires_at=personal.expires_at)
        closing = QRSession.objects.create(meeting=self.meeting, created_by=self.ap, purpose='signing',
                                           token='open-until-lock', expires_at=personal.expires_at)
        self.assertEqual(self.client.post(self.route('revoke_qr_session', shared.pk)).status_code, 302)
        self.assertNotContains(self.client.get(url), shared.token, status_code=410)
        confirmation = self.client.get(self.route('archive_meeting')).context['confirmation']
        self.assertEqual(self.client.post(self.route('archive_meeting'), {
            'confirmation': confirmation, 'archive': 'yes',
        }).status_code, 302)
        response = self.client.get(self.route('view_qr_session', closing.pk))
        self.assertNotContains(response, closing.token, status_code=410)
        self.assertNotContains(response, self.route('sign_meeting'), status_code=410)

    def test_finalized_and_archived_immutability_across_orm_operations(self):
        other_dept = Department.objects.create(name='Other department')
        self.finalize(self.officer)
        session = self.signing_session()
        self.client.force_login(self.officer)
        self.assertEqual(self.client.post(self.route('sign_meeting'), {
            'token': session.token, 'acknowledge': 'yes', 'annotation': 'Finalized note',
        }).status_code, 302)

        row = self.meeting.attendees.get(user=self.officer)
        original_sig = row.cryptographic_signature
        original_roster = list(self.meeting.historical_roster.entries)

        def assert_intact(expected_status):
            fresh = Meeting.objects.get(pk=self.meeting.pk)
            self.assertEqual(fresh.title, 'Approved minutes')
            self.assertEqual(fresh.minutes_content, 'Attendance review')
            self.assertEqual(fresh.department_id, self.department.pk)
            self.assertEqual(fresh.status, expected_status)
            self.assertEqual(fresh.workflow_version, DOCUMENT)
            self.assertEqual(fresh.historical_roster.entries, original_roster)
            att = Attendance.objects.get(pk=row.pk)
            self.assertEqual(att.cryptographic_signature, original_sig)
            self.assertTrue(verify_meeting_signature(
                fresh, self.officer.pk, self.officer.public_key, 'Finalized note',
                att.cryptographic_signature, fresh.historical_roster,
            )['valid'])

        for expected_status in ('Finished', 'Archived'):
            if expected_status == 'Archived':
                self.client.force_login(self.ap)
                confirmation = self.client.get(self.route('archive_meeting')).context['confirmation']
                self.assertEqual(self.client.post(self.route('archive_meeting'), {
                    'confirmation': confirmation, 'archive': 'yes',
                }).status_code, 302)

            for idx, mutation in enumerate((
                lambda: Meeting.objects.filter(pk=self.meeting.pk).update(title='Tampered'),
                lambda: Meeting.objects.filter(pk=self.meeting.pk).update(minutes_content='Tampered'),
                lambda: Meeting.objects.filter(pk=self.meeting.pk).update(department=other_dept),
                lambda: Meeting.objects.filter(pk=self.meeting.pk).update(status='Draft'),
                lambda: Meeting.objects.filter(pk=self.meeting.pk).update(workflow_version=1),
                lambda: Meeting.objects.filter(pk=self.meeting.pk).update(draft_roster=[]),
                lambda: Meeting.objects.bulk_update([Meeting.objects.get(pk=self.meeting.pk)], ['title']),
                lambda: Meeting.objects.bulk_update([Meeting.objects.get(pk=self.meeting.pk)], ['minutes_content']),
                lambda: Meeting.objects.bulk_update([Meeting.objects.get(pk=self.meeting.pk)], ['status']),
                lambda: Meeting.objects.bulk_update([Meeting.objects.get(pk=self.meeting.pk)], ['workflow_version']),
                lambda: Meeting.objects.bulk_update([Meeting.objects.get(pk=self.meeting.pk)], ['draft_roster']),
                lambda: Meeting.objects.bulk_update([Meeting.objects.get(pk=self.meeting.pk)], ['department']),
                lambda: Meeting.objects.bulk_create(
                    [Meeting(department=self.department, title='Conflict')],
                    update_conflicts=True, update_fields=['title'], unique_fields=['id'],
                ),
                lambda: other_dept.meeting_set.add(Meeting.objects.get(pk=self.meeting.pk)),
                lambda: self.department.meeting_set.update(title='Tampered'),
                lambda: setattr(m := Meeting.objects.get(pk=self.meeting.pk), 'title', 'Tampered') or m.save(),
                lambda: setattr(m := Meeting.objects.get(pk=self.meeting.pk), 'status', 'Draft') or m.save(),
            )):
                with self.subTest(idx=idx, expected_status=expected_status):
                    with self.assertRaises(ValidationError):
                        mutation()
                    assert_intact(expected_status)

        legacy = Meeting.objects.create(
            department=self.department, title='Legacy finished', minutes_content='Legacy body', status='Finished',
        )
        with self.assertRaises(ValidationError):
            Meeting.objects.filter(pk=legacy.pk).update(title='Tampered legacy')
        with self.assertRaises(ValidationError):
            Meeting.objects.bulk_update([legacy], ['minutes_content'])
        legacy.refresh_from_db()
        self.assertEqual((legacy.title, legacy.minutes_content), ('Legacy finished', 'Legacy body'))

    def test_global_admin_type_is_fixed_at_provisioning(self):
        self.finalize(self.officer)
        for user, field, value in ((self.officer, 'is_admin', True),
                                   (self.officer, 'is_superuser', True),
                                   (self.admin, 'is_admin', False)):
            with self.subTest(user=user, field=field):
                with self.assertRaises(PermissionDenied):
                    User.objects.filter(pk=user.pk).update(**{field: value})
                setattr(user, field, value)
                with self.assertRaises(PermissionDenied):
                    user.save(update_fields=[field])
                user.refresh_from_db()
                self.assertIs(getattr(user, field), not value)
        with self.assertRaises(PermissionDenied):
            Membership.objects.create(user=self.admin, department=self.department)
        self.assertEqual(self.signing_session().created_by_id, self.officer.pk)

    def test_frozen_roster_validation_and_pending_signatures_consistency(self):
        from django.db import models
        from .models import HistoricalRoster
        from .workflow import can_sign, frozen_present

        self.finalize(self.ap, self.officer)
        officer_att = self.meeting.attendees.get(user=self.officer)
        self.assertEqual(frozen_present(self.meeting), {self.ap.pk, self.officer.pk})
        self.assertTrue(can_sign(self.officer, self.meeting, officer_att))
        self.client.force_login(self.officer)
        self.assert_pending_count(self.client.get(self.dashboard), 1)

        # 1. Contradictory Attendance classification ('Late' in DOCUMENT meeting)
        models.QuerySet.update(Attendance.objects.filter(pk=officer_att.pk), status='Late')
        officer_att.refresh_from_db()
        with self.assertRaises(ValidationError):
            frozen_present(self.meeting)
        self.assertFalse(can_sign(self.officer, self.meeting, officer_att))
        self.assert_pending_count(self.client.get(self.dashboard), 0)
        self.client.force_login(self.ap)
        self.assertEqual(self.client.get(self.route('archive_meeting')).status_code, 400)
        models.QuerySet.update(Attendance.objects.filter(pk=officer_att.pk), status='Attended')

        # 2. Missing required Attendance row for another Present member
        ap_att = self.meeting.attendees.get(user=self.ap)
        with connection.cursor() as cursor:
            cursor.execute('DELETE FROM meetings_attendance WHERE id = %s', [ap_att.pk])
        with self.assertRaises(ValidationError):
            frozen_present(self.meeting)
        self.client.force_login(self.officer)
        self.assertFalse(can_sign(self.officer, self.meeting, officer_att))
        self.assert_pending_count(self.client.get(self.dashboard), 0)

        # 3. Malformed HistoricalRoster entries
        models.QuerySet.update(
            HistoricalRoster.objects.filter(meeting=self.meeting),
            entries=[{'user_id': self.officer.pk, 'name': 'x', 'role': 'O', 'assigned': False, 'member': True}],
        )
        with self.assertRaises(ValidationError):
            frozen_present(self.meeting)
        self.assert_pending_count(self.client.get(self.dashboard), 0)

        # 4. Valid legacy Finished meeting remains eligible in Pending Signatures
        legacy = Meeting.objects.create(department=self.department, title='Legacy finished', status='Draft')
        legacy_att = Attendance.objects.create(meeting=legacy, user=self.officer, status='Late')
        legacy.status = 'Finished'
        legacy.save()
        self.assertTrue(can_sign(self.officer, legacy, legacy_att))
        self.assert_pending_count(self.client.get(self.dashboard), 1)
        self.assertContains(self.client.get(self.dashboard), 'Legacy finished')

    def test_dashboard_does_not_classify_attendance_from_malformed_frozen_rosters(self):
        from django.db.models import QuerySet
        from .models import HistoricalRoster

        self.finalize(self.officer)
        roster = HistoricalRoster.objects.filter(meeting=self.meeting)
        for user, expected in ((self.officer, 'Present'), (self.absent, 'Absent')):
            self.client.force_login(user)
            self.assertContains(self.client.get(self.dashboard), f'{expected} &middot;')

        for entries in ({'unexpected': True}, ['invalid entry'], [{'user_id': self.officer.pk}]):
            QuerySet.update(roster, entries=entries)
            for user in (self.officer, self.absent):
                with self.subTest(entries=entries, user=user.username):
                    self.client.force_login(user)
                    response = self.client.get(self.dashboard)
                    self.assertContains(response, self.meeting.title)
                    self.assertContains(response, 'Attendance unavailable')
                    self.assertNotContains(response, 'Present &middot;')
                    self.assertNotContains(response, 'Absent &middot;')
                    self.assertNotContains(response, 'Scan the signing QR')
                    self.assertEqual(response.context['pending_count'], 0)

    def test_pending_signatures_pagination_wording(self):
        for _ in range(12):
            self.client.force_login(self.ap)
            self.finalize(self.officer)
        self.client.force_login(self.officer)
        page1 = self.client.get(self.dashboard)
        self.assert_pending_count(page1, 12)
        self.assertContains(page1, '<li class="vm-pending-row">', count=10)
        self.assertContains(page1, '<span class="status-badge status-pending">Pending Signature</span>',
                            count=10, html=True)
        self.assertContains(page1, 'Next pending signatures')
        self.assertNotContains(page1, 'View all pending signatures')
        page2 = self.client.get(self.dashboard, {'pending_page': 2})
        self.assert_pending_count(page2, 12)
        self.assertContains(page2, '<li class="vm-pending-row">', count=2)
        self.assertContains(page2, 'Previous pending signatures')

    def test_legacy_draft_expression_updates_and_bulk_department_move(self):
        meeting = Meeting.objects.create(department=self.department, title='Draft')
        drafts = Meeting.objects.filter(pk=meeting.pk).annotate(replacement=Value('Revised'))
        self.assertEqual(drafts.update(title=F('replacement')), 1)
        meeting.refresh_from_db()
        self.assertEqual(meeting.title, 'Revised')
        destination = Department.objects.create(name='Destination')
        meeting.department = destination
        self.assertEqual(Meeting.objects.bulk_update([meeting], ['department']), 1)
        meeting.refresh_from_db()
        self.assertEqual(meeting.department, destination)
        with self.assertRaises(ValidationError):
            drafts.update(department_id=F('department_id'))
        meeting.status = 'Finished'
        meeting.save()
        with self.assertRaises(ValidationError):
            drafts.update(title=F('replacement'))

    def test_historical_global_admin_roster_conflict_fails_without_rewriting(self):
        from django.db.models import QuerySet
        self.assertEqual(self.create_document(self.officer).status_code, 302)
        self.meeting = Meeting.objects.get()
        # Simulate historical data, outside the supported account provisioning paths.
        QuerySet.update(User.objects.filter(pk=self.officer.pk), is_admin=True)
        before = self.meeting.draft_roster
        self.assertContains(self.client.get(self.route('review_meeting')), 'Finalization Blocked')
        self.assertEqual(self.client.post(self.route('finalize_meeting')).status_code, 400)
        self.assertEqual(self.client.post(self.route('assign_participants'), {
            'participants': [self.ap.pk], 'applicable_roster': [self.ap.pk],
        }).status_code, 400)
        self.meeting.refresh_from_db()
        self.assertEqual(self.meeting.draft_roster, before)
        self.assertTrue(self.meeting.attendees.filter(user=self.officer).exists())
