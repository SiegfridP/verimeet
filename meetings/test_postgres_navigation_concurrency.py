"""Independent-connection regressions for the guarded PostgreSQL runner."""
import json
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from time import monotonic
from unittest import SkipTest
from unittest.mock import patch

from django.conf import settings
from django.contrib.messages.middleware import MessageMiddleware
from django.contrib.sessions.middleware import SessionMiddleware
from django.http import HttpResponse
from django.db import connection, connections, transaction
from django.test import Client, RequestFactory, TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from accounts import audit
from accounts.dashboard_context import rendering_context
from accounts.middleware import OnboardingMiddleware
from accounts.models import Department, Membership, RoleElevationRequest, User
from accounts.test_fixtures import complete_onboarding, signature_storage, verified_email_fixture

from . import reading
from .attendance_integrity import lock_mutable_meetings
from .crypto import build_canonical_signing_payload, sign_document_data, verify_attendance_signature
from .models import Attendance, AuditLog, HistoricalRoster, Meeting


class NavigationFixtures:
    def setUp(self):
        super().setUp()
        self.department = Department.objects.create(name='Concurrency department')
        self.officer = User.objects.create_user(username='review-officer')
        self.ap = User.objects.create_user(username='attendance-ap')
        self.admin = User.objects.create_user(username='concurrency-admin', is_admin=True)
        complete_onboarding(self.officer, self.ap)
        verified_email_fixture(self.officer)
        verified_email_fixture(self.ap)
        Membership.objects.create(user=self.officer, department=self.department, role='O')
        Membership.objects.create(user=self.ap, department=self.department, role='AP')

    def meeting_fixture(self):
        meeting = Meeting.objects.create(
            department=self.department, title='Final minutes', minutes_content='Protected agenda and decisions',
        )
        signed = Attendance.objects.create(meeting=meeting, user=self.officer, status='Attended')
        unsigned = Attendance.objects.create(meeting=meeting, user=self.ap, status='Late')
        meeting.status = 'Finished'
        meeting.save()
        annotation = 'Signed fixture note'
        payload = build_canonical_signing_payload(
            meeting.pk, self.department.pk, meeting.title, meeting.minutes_content, annotation,
        )
        Attendance.objects.filter(pk=signed.pk).update(
            has_signed=True, signed_at=timezone.now(), annotation=annotation,
            cryptographic_signature=sign_document_data(self.officer.private_key, payload),
        )
        signed.refresh_from_db()
        return meeting, signed, unsigned


class NavigationFixtureTests(NavigationFixtures, TestCase):
    def setUp(self):
        signature_storage(self)
        super().setUp()

    def test_member_and_authorized_personnel_reach_protected_views(self):
        meeting, signed, _ = self.meeting_fixture()
        self.client.force_login(self.officer)
        response = self.client.get(reverse('review_meeting', args=[meeting.pk]))
        self.assertContains(response, meeting.minutes_content)

        self.client.force_login(self.ap)
        meeting.status = 'Archived'
        meeting.save()
        response = self.client.post(reverse('meeting_attendance', args=[meeting.pk]),
                                    {'attendance_id': signed.pk, 'status': 'Absent'})
        self.assertEqual(response.status_code, 410)


class PostgreSQLNavigationConcurrencyTests(NavigationFixtures, TransactionTestCase):
    @classmethod
    def setUpClass(cls):
        if settings.SETTINGS_MODULE != 'core.postgres_test_settings':
            raise SkipTest('Requires the guarded disposable PostgreSQL runner')
        from accounts.run_postgres_department_tests import validate_wrapper

        validate_wrapper(connection)
        super().setUpClass()

    def assert_signed_evidence(self, meeting, signed):
        persisted = Attendance.objects.get(pk=signed.pk)
        fields = ('user_id', 'meeting_id', 'status', 'has_signed', 'signed_at', 'annotation',
                  'cryptographic_signature')
        self.assertEqual([getattr(persisted, field) for field in fields],
                         [getattr(signed, field) for field in fields])
        result = verify_attendance_signature(
            self.officer.public_key, meeting.pk, self.department.pk, meeting.title,
            meeting.minutes_content, persisted.annotation, persisted.cryptographic_signature,
        )
        self.assertTrue(result['valid'])

    def request(self, user, method, url, data=None):
        client = Client()
        client.force_login(user)
        return getattr(client, method)(url, data)

    @staticmethod
    def workflow_request(user, data=None):
        request = RequestFactory().post('/', data or {})
        request.user = user
        SessionMiddleware(HttpResponse).process_request(request)
        MessageMiddleware(HttpResponse).process_request(request)
        return request

    @staticmethod
    def backend_pid():
        with connection.cursor() as cursor:
            cursor.execute('SELECT pg_backend_pid()')
            return cursor.fetchone()[0]

    @staticmethod
    def run_worker(action):
        try:
            return action()
        finally:
            connections.close_all()

    def checkpoint(self, ready, release):
        ready.set_result(self.backend_pid())
        self.assertTrue(release.wait(12), 'Timed out waiting for checkpoint release')

    def interleave_read(self, read, ready, release, write):
        with ThreadPoolExecutor(max_workers=1) as pool:
            reader = pool.submit(self.run_worker, read)
            try:
                self.assertNotEqual(ready.result(timeout=10), self.backend_pid())
                write()
            finally:
                release.set()
                response = reader.result(timeout=35)
        return response

    def assert_blocked(self, waiter, blocker):
        self.assertEqual(len({self.backend_pid(), waiter, blocker}), 3)
        deadline = monotonic() + 3
        poll = Event()
        with connection.cursor() as cursor:
            while monotonic() < deadline:
                cursor.execute('SELECT pg_blocking_pids(%s)', [waiter])
                if blocker in cursor.fetchone()[0]:
                    return
                poll.wait(0.02)
        self.fail('PostgreSQL did not report the expected lock wait')

    def compete(self, first, second, ready, release, lock_query, *, after_block=None):
        waiter = Future()

        def observe_lock(execute, sql, params, many, context):
            if not waiter.done() and lock_query(sql):
                waiter.set_result(connection.connection.info.backend_pid)
            return execute(sql, params, many, context)

        def observed_second():
            with connection.execute_wrapper(observe_lock):
                return second()

        with ThreadPoolExecutor(max_workers=2) as pool:
            winner = pool.submit(self.run_worker, first)
            loser = None
            try:
                blocker = ready.result(timeout=10)
                loser = pool.submit(self.run_worker, observed_second)
                self.assert_blocked(waiter.result(timeout=4), blocker)
                if after_block:
                    after_block()
            finally:
                release.set()
                first_result = winner.result(timeout=35)
                if loser is not None:
                    second_result = loser.result(timeout=35)
        return first_result, second_result

    def test_officer_review_rechecks_after_committed_revocation(self):
        meeting, signed, _ = self.meeting_fixture()
        url = reverse('review_meeting', args=[meeting.pk])
        ready, release = Future(), Event()
        capture = reading.capture_read_document
        process_view = OnboardingMiddleware.process_view

        def prime_context(middleware, request, view, args, kwargs):
            result = process_view(middleware, request, view, args, kwargs)
            if result is None and request.path == url:
                self.assertEqual(rendering_context(request),
                                 {'kind': 'department', 'dept': self.department.pk})
            return result

        def pause_after_capture(meeting_id):
            document = capture(meeting_id)
            self.assertEqual(document['minutes_content'], meeting.minutes_content)
            self.checkpoint(ready, release)
            return document

        def revoke():
            with transaction.atomic():
                Membership.objects.get(user=self.officer, department=self.department).delete()

        with patch.object(OnboardingMiddleware, 'process_view', prime_context), \
                patch.object(reading, 'capture_read_document', pause_after_capture):
            response = self.interleave_read(
                lambda: self.request(self.officer, 'get', url, {
                    'dashboard_context': json.dumps({'kind': 'department', 'dept': self.department.pk}),
                }), ready, release, revoke,
            )
        self.assertNotContains(response, meeting.minutes_content, status_code=403)
        self.assertFalse(Membership.objects.filter(user=self.officer, department=self.department).exists())
        self.assert_signed_evidence(meeting, signed)

    def test_read_keeps_historical_identity_with_live_attendance_during_archive(self):
        meeting, signed, unsigned = self.meeting_fixture()
        snapshot = HistoricalRoster.objects.get(meeting=meeting)
        url = reverse('review_meeting', args=[meeting.pk])
        ready, release = Future(), Event()
        groups = reading.roster_groups

        def pause_before_roster(meeting_id, status):
            self.assertEqual(status, 'Finished')
            self.checkpoint(ready, release)
            return groups(meeting_id, status)

        def update_and_archive():
            with transaction.atomic():
                self.ap.username = 'renamed-after-finalization'
                self.ap.save(update_fields=['username'])
                lock_mutable_meetings([meeting.pk])
                Attendance.objects.filter(pk=unsigned.pk).update(status='Absent')
                archived = Meeting.objects.get(pk=meeting.pk)
                archived.status = 'Archived'
                archived.save()

        with patch.object(reading, 'roster_groups', pause_before_roster):
            response = self.interleave_read(
                lambda: self.request(self.officer, 'get', url), ready, release, update_and_archive,
            )

        # The historical identity is frozen. Attendance is a documented live overlay.
        fresh = self.request(self.officer, 'get', url)
        self.assertEqual(fresh.context['meeting']['status'], 'Archived')
        expected = {
            'review-officer': ('Attended', 'Signed'),
            'attendance-ap': ('Absent', 'Not eligible'),
        }
        for review in (response, fresh):
            self.assertContains(review, meeting.minutes_content)
            self.assertEqual(review.context['meeting']['minutes_content'], meeting.minutes_content)
            self.assertEqual(len(review.context['attendees']), len(expected))
            self.assertEqual({row['name']: (row['status'], row['signing'])
                              for row in review.context['attendees']}, expected)
        self.assertEqual(HistoricalRoster.objects.get(meeting=meeting).entries, snapshot.entries)
        self.assertEqual(Attendance.objects.get(pk=unsigned.pk).status, 'Absent')
        self.assertEqual(AuditLog.objects.filter(meeting=meeting, event_type='meeting.archived').count(), 1)
        self.assert_signed_evidence(meeting, signed)

    def test_competing_elevation_decisions_use_pending_row_lock(self):
        pending = RoleElevationRequest.objects.create(
            department=self.department, target_user=self.officer, requester=self.officer,
        )
        other_admin = User.objects.create_user(username='competing-admin', is_admin=True)
        url = reverse('admin_dashboard')
        ready, release = Future(), Event()
        grant = audit.grant_ap

        def pause_after_lock(*args):
            self.checkpoint(ready, release)
            return grant(*args)

        with patch('accounts.views.grant_ap', pause_after_lock):
            approved, rejected = self.compete(
                lambda: self.request(self.admin, 'post', url, {'action': 'approve', 'request_id': pending.pk}),
                lambda: self.request(other_admin, 'post', url, {'action': 'reject', 'request_id': pending.pk}),
                ready, release, lambda sql: 'accounts_roleelevationrequest' in sql and 'FOR UPDATE' in sql,
            )
        self.assertEqual((approved.status_code, rejected.status_code), (302, 404))
        pending.refresh_from_db()
        self.assertEqual((pending.status, pending.reviewer_id), ('A', self.admin.pk))
        self.assertIsNotNone(pending.reviewed_at)
        membership = Membership.objects.get(user=self.officer, department=self.department)
        self.assertEqual(membership.role, 'AP')
        event = AuditLog.objects.get(event_type='user.role_changed', target_id=str(membership.pk))
        self.assertEqual((event.user_id, event.department_id), (self.admin.pk, self.department.pk))
        self.assertEqual(event.metadata, {
            'user_id': self.officer.pk,
            'actor_id': self.admin.pk,
            'department_id': self.department.pk,
            'previous_role': 'O',
            'new_role': 'AP',
        })

    def test_archive_and_signing_serialize_in_both_orders(self):
        from django.core import signing
        from .document_views import archive_counts, archive_meeting, create_document
        from .models import QRSession
        from .views import finalize_meeting, generate_personal_signing_qr

        for signing_first in (True, False):
            with self.subTest(signing_first=signing_first):
                before = list(Meeting.objects.values_list('pk', flat=True))
                create = self.workflow_request(self.ap, {'title': 'Concurrent archive',
                    'applicable_roster': [self.ap.pk, self.officer.pk], 'roster_reviewed': 'yes',
                    'participants': [self.officer.pk]})
                self.assertEqual(create_document(create, self.department).status_code, 302)
                meeting = Meeting.objects.exclude(pk__in=before).get()
                self.assertEqual(finalize_meeting(self.workflow_request(self.ap, {}), meeting.pk).status_code, 302)
                meeting.refresh_from_db()
                self.assertEqual(generate_personal_signing_qr(self.workflow_request(self.officer, {}), meeting.pk).status_code, 302)
                session = QRSession.objects.get(meeting=meeting)
                confirmation = signing.dumps({
                    'actor': self.ap.pk, 'meeting': meeting.pk, 'version': 1,
                    **archive_counts(meeting)}, salt='meetings.archive-confirmation')
                signer = Client()
                signer.force_login(self.officer)

                def sign():
                    return signer.post(reverse('sign_meeting', args=[meeting.pk]), {
                        'token': session.token, 'acknowledge': 'yes',
                    })

                def archive():
                    return archive_meeting(self.workflow_request(self.ap, {
                        'confirmation': confirmation, 'archive': 'yes'}), meeting.pk)

                ready, release = Future(), Event()
                def first():
                    with transaction.atomic():
                        response = (sign if signing_first else archive)()
                        self.checkpoint(ready, release)
                        return response
                winner, loser = self.compete(
                    first, archive if signing_first else sign, ready, release,
                    lambda sql: sql.startswith('UPDATE "accounts_department"'))
                self.assertEqual(winner.status_code, 302)
                self.assertEqual(loser.status_code, 409 if signing_first else 403)
                meeting.refresh_from_db()
                self.assertEqual(meeting.status, 'Finished' if signing_first else 'Archived')
                self.assertEqual(meeting.attendees.get().has_signed, signing_first)
                self.assertEqual(AuditLog.objects.filter(
                    meeting=meeting, event_type='meeting.archived').count(), 0 if signing_first else 1)

    def test_selection_and_conversion_serialize_with_finalization(self):
        from .document_views import create_document, select_attendees
        from .views import finalize_meeting
        from .workflow import DOCUMENT, LEGACY

        roster = [self.ap.pk, self.officer.pk]
        for convert in (False, True):
            for selection_first in (False, True):
                with self.subTest(convert=convert, selection_first=selection_first):
                    if convert:
                        meeting = Meeting.objects.create(department=self.department, title='Legacy race')
                        Attendance.objects.create(meeting=meeting, user=self.officer)
                    else:
                        data = {'title': 'Selection race', 'applicable_roster': roster,
                                'participants': [self.officer.pk], 'roster_reviewed': 'yes'}
                        self.assertEqual(create_document(self.workflow_request(self.ap, data), self.department).status_code, 302)
                        meeting = Meeting.objects.latest('pk')

                    def select():
                        return select_attendees(self.workflow_request(self.ap, {'applicable_roster': roster,
                            'participants': roster, 'convert': 'yes'}), meeting.pk)

                    def finalize():
                        return finalize_meeting(self.workflow_request(self.ap, {}), meeting.pk)

                    ready, release = Future(), Event()

                    def first():
                        with transaction.atomic():
                            response = (select if selection_first else finalize)()
                            self.checkpoint(ready, release)
                            return response

                    winner, loser = self.compete(
                        first, finalize if selection_first else select, ready, release,
                        lambda sql: sql.startswith('UPDATE "accounts_department"'))
                    self.assertEqual(winner.status_code, 302)
                    self.assertEqual(loser.status_code, 302 if selection_first else 403)
                    meeting.refresh_from_db()
                    self.assertEqual(meeting.status, 'Finished')
                    self.assertEqual(meeting.workflow_version, LEGACY if convert and not selection_first else DOCUMENT)
                    expected = set(roster if selection_first else [self.officer.pk])
                    self.assertEqual(set(meeting.attendees.values_list('user_id', flat=True)), expected)
                    self.assertEqual({entry['user_id'] for entry in meeting.historical_roster.entries
                                      if entry['assigned']}, expected)

    def test_membership_removal_and_signing_serialize_in_both_orders(self):
        from .document_views import create_document
        from .models import QRSession
        from .views import finalize_meeting, generate_personal_signing_qr, sign_meeting

        for signing_first in (False, True):
            with self.subTest(signing_first=signing_first):
                if not Membership.objects.filter(user=self.officer, department=self.department).exists():
                    Membership.objects.create(user=self.officer, department=self.department)
                data = {'title': 'Membership race', 'applicable_roster': [self.ap.pk, self.officer.pk],
                        'participants': [self.officer.pk], 'roster_reviewed': 'yes'}
                self.assertEqual(create_document(self.workflow_request(self.ap, data), self.department).status_code, 302)
                meeting = Meeting.objects.latest('pk')
                self.assertEqual(finalize_meeting(self.workflow_request(self.ap), meeting.pk).status_code, 302)
                self.assertEqual(generate_personal_signing_qr(self.workflow_request(self.officer), meeting.pk).status_code, 302)
                session = QRSession.objects.get(meeting=meeting)

                def sign():
                    return sign_meeting(self.workflow_request(self.officer, {'token': session.token,
                        'acknowledge': 'yes'}), meeting.pk).status_code

                def remove():
                    Membership.objects.get(user=self.officer, department=self.department).delete()
                    return 302

                ready, release = Future(), Event()

                def first():
                    with transaction.atomic():
                        result = (sign if signing_first else remove)()
                        self.checkpoint(ready, release)
                        return result

                winner, loser = self.compete(first, remove if signing_first else sign, ready, release,
                    lambda sql: sql.startswith('UPDATE "accounts_department"'))
                self.assertEqual(winner, 302)
                self.assertEqual(loser, 302 if signing_first else 403)
                self.assertEqual(meeting.attendees.get().has_signed, signing_first)
                self.assertEqual(AuditLog.objects.filter(meeting=meeting,
                    event_type='signature.created').count(), int(signing_first))
                roster = HistoricalRoster.objects.get(meeting=meeting)
                self.assertEqual({entry['user_id'] for entry in roster.entries if entry['assigned']},
                                 {self.officer.pk})

    def test_retired_attendance_stays_closed_after_archive(self):
        meeting, signed, unsigned = self.meeting_fixture()
        original_timestamp = signed.status_updated_at
        url = reverse('meeting_attendance', args=[meeting.pk])
        meeting.status = 'Archived'
        meeting.save()
        attendance = self.request(self.ap, 'post', url, {'attendance_id': signed.pk, 'status': 'Absent'})
        self.assertEqual(attendance.status_code, 410)
        archived = Meeting.objects.get(pk=meeting.pk)
        self.assertEqual((archived.status, archived.minutes_content), ('Archived', meeting.minutes_content))
        self.assertEqual(Attendance.objects.get(pk=signed.pk).status_updated_at, original_timestamp)
        self.assertEqual(Attendance.objects.get(pk=unsigned.pk).status, 'Late')
        self.assertEqual(list(AuditLog.objects.filter(meeting=meeting).values_list('event_type', flat=True)),
                         ['meeting.archived'])
        self.assert_signed_evidence(archived, signed)

    def test_signing_session_lifecycle_during_transaction_wait(self):
        from .crypto import verify_meeting_signature
        from .document_views import create_document
        from .models import QRSession, SigningVisualSnapshot
        from .views import finalize_meeting, generate_personal_signing_qr, revoke_qr_session, sign_meeting
        from .visual_evidence import read_snapshot

        for outcome in ('revocation_first', 'signing_first', 'expires_while_waiting'):
            with self.subTest(outcome=outcome):
                data = {'title': 'Signing session race', 'applicable_roster': [self.ap.pk, self.officer.pk],
                        'participants': [self.officer.pk], 'roster_reviewed': 'yes'}
                self.assertEqual(create_document(self.workflow_request(self.ap, data), self.department).status_code, 302)
                meeting = Meeting.objects.latest('pk')
                self.assertEqual(finalize_meeting(self.workflow_request(self.ap), meeting.pk).status_code, 302)
                self.assertEqual(generate_personal_signing_qr(self.workflow_request(self.officer), meeting.pk).status_code, 302)
                session = QRSession.objects.get(meeting=meeting)
                ready, release, expired = Future(), Event(), Event()

                def revoke():
                    return revoke_qr_session(self.workflow_request(self.officer), meeting.pk, session.pk, personal=True)

                def sign():
                    return sign_meeting(self.workflow_request(self.officer, {
                        'token': session.token, 'acknowledge': 'yes',
                    }), meeting.pk)

                def hold_session():
                    # An isolated row lock lets the clock advance after signing has checked the token.
                    QRSession.objects.select_for_update().get(pk=session.pk)

                def first():
                    with transaction.atomic():
                        operation = {'revocation_first': revoke, 'signing_first': sign,
                                     'expires_while_waiting': hold_session}[outcome]
                        result = operation()
                        self.checkpoint(ready, release)
                        return result

                actual_now = timezone.now

                def clock():
                    return session.expires_at + timedelta(seconds=1) if expired.is_set() else actual_now()

                def awaited_lock(sql):
                    if outcome == 'expires_while_waiting':
                        return 'meetings_qrsession' in sql and 'FOR UPDATE' in sql
                    return sql.startswith('UPDATE "accounts_department"')

                with patch.object(timezone, 'now', side_effect=clock):
                    winner, loser = self.compete(
                        first, revoke if outcome == 'signing_first' else sign, ready, release, awaited_lock,
                        after_block=expired.set if outcome == 'expires_while_waiting' else None,
                    )
                signed = outcome == 'signing_first'
                revoked = outcome != 'expires_while_waiting'
                if revoked:
                    self.assertEqual(winner.status_code, 302)
                else:
                    self.assertIsNone(winner)
                self.assertEqual(loser.status_code, 302 if signed else 403)
                if not signed:
                    rejection = b'This QR code has been revoked.' if revoked else b'This QR code has expired.'
                    self.assertEqual(loser.content, rejection)
                session.refresh_from_db()
                self.assertEqual(session.is_revoked, revoked)
                self.assertEqual(session.revoked_by_id, self.officer.pk if revoked else None)
                self.assertEqual(session.revoked_at is not None, revoked)
                attendance = meeting.attendees.get(user=self.officer)
                self.assertEqual(attendance.has_signed, signed)
                snapshots = SigningVisualSnapshot.objects.filter(attendance=attendance)
                if signed:
                    self.assertIsNotNone(attendance.signed_at)
                    self.assertTrue(verify_meeting_signature(
                        meeting, self.officer.pk, self.officer.public_key,
                        attendance.annotation, attendance.cryptographic_signature,
                    )['valid'])
                    snapshot = snapshots.get()
                    snapshot_bytes = read_snapshot(snapshot.storage_identifier, snapshot.content_sha256,
                                                   snapshot.byte_length, snapshot.width, snapshot.height)
                    with self.officer.signature_image.open('rb') as signature:
                        self.assertEqual(snapshot_bytes, signature.read())
                else:
                    self.assertIsNone(attendance.signed_at)
                    self.assertIsNone(attendance.cryptographic_signature)
                    self.assertFalse(snapshots.exists())
                self.assertEqual(list(session.usages.values_list('user_id', flat=True)),
                                 [self.officer.pk] if signed else [])
                events = AuditLog.objects.filter(meeting=meeting)
                self.assertEqual(list(events.filter(event_type='signature.created').values_list('user_id', 'target_id')),
                                 [(self.officer.pk, str(attendance.pk))] if signed else [])
                self.assertEqual(list(events.filter(event_type='qr.revoked').values_list('user_id', 'target_id')),
                                 [(self.officer.pk, str(session.pk))] if revoked else [])

    def test_stale_personal_session_save_waits_for_revocation_and_cannot_reverse_it(self):
        from django.core.exceptions import PermissionDenied
        from .models import QRSession
        from .views import generate_personal_signing_qr, revoke_qr_session

        meeting = self.personal_qr_document()
        self.assertEqual(generate_personal_signing_qr(
            self.workflow_request(self.officer), meeting.pk).status_code, 302)
        stale = QRSession.objects.get(meeting=meeting)
        ready, release = Future(), Event()

        def revoke():
            with transaction.atomic():
                response = revoke_qr_session(
                    self.workflow_request(self.officer), meeting.pk, stale.pk, personal=True)
                self.checkpoint(ready, release)
                return response.status_code

        def save_stale():
            with self.assertRaises(PermissionDenied):
                stale.save()

        revoked, _ = self.compete(revoke, save_stale, ready, release,
            lambda sql: 'meetings_qrsession' in sql and 'FOR UPDATE' in sql)
        self.assertEqual(revoked, 302)
        stale.refresh_from_db()
        self.assertTrue(stale.is_revoked)
        self.assertEqual(stale.revoked_by_id, self.officer.pk)
        self.assertIsNotNone(stale.revoked_at)
        self.assertEqual(AuditLog.objects.filter(meeting=meeting, event_type='qr.revoked').count(), 1)
        self.assertEqual(generate_personal_signing_qr(
            self.workflow_request(self.officer), meeting.pk).status_code, 302)
        self.assertFalse(QRSession.objects.get(pk=stale.pk).is_active)
        self.assertEqual(QRSession.objects.filter(meeting=meeting, is_revoked=False).count(), 1)

    def test_simultaneous_signing_submissions_produce_single_signature(self):
        from .document_views import create_document
        from .models import QRSession, QRUsage, SigningVisualSnapshot
        from .views import finalize_meeting, generate_personal_signing_qr, sign_meeting

        data = {'title': 'Simultaneous sign', 'applicable_roster': [self.ap.pk, self.officer.pk],
                'participants': [self.officer.pk], 'roster_reviewed': 'yes'}
        self.assertEqual(create_document(self.workflow_request(self.ap, data), self.department).status_code, 302)
        meeting = Meeting.objects.latest('pk')
        self.assertEqual(finalize_meeting(self.workflow_request(self.ap), meeting.pk).status_code, 302)
        self.assertEqual(generate_personal_signing_qr(self.workflow_request(self.officer), meeting.pk).status_code, 302)
        session = QRSession.objects.get(meeting=meeting)

        ready, release = Future(), Event()

        def submit_sign(annotation):
            return sign_meeting(self.workflow_request(self.officer, {
                'token': session.token, 'acknowledge': 'yes', 'annotation': annotation,
            }), meeting.pk)

        def first():
            with transaction.atomic():
                response = submit_sign('First submission')
                self.checkpoint(ready, release)
                return response

        winner, loser = self.compete(
            first, lambda: submit_sign('Second submission'), ready, release,
            lambda sql: sql.startswith('UPDATE "accounts_department"'),
        )
        self.assertEqual(winner.status_code, 302)
        self.assertEqual(loser.status_code, 403)
        attendance = meeting.attendees.get(user=self.officer)
        self.assertTrue(attendance.has_signed)
        self.assertEqual(attendance.annotation, 'First submission')
        self.assertEqual(SigningVisualSnapshot.objects.filter(attendance=attendance).count(), 1)
        self.assertEqual(QRUsage.objects.filter(qr_session=session, user=self.officer).count(), 1)
        self.assertEqual(AuditLog.objects.filter(meeting=meeting, event_type='signature.created').count(), 1)

    def test_meeting_queryset_update_and_finalize_serialize_under_lock(self):
        from django.core.exceptions import ValidationError
        from .views import finalize_meeting

        meeting = Meeting.objects.create(
            department=self.department, title='Original draft', minutes_content='Original body',
        )
        Attendance.objects.create(meeting=meeting, user=self.officer, status='Attended')

        ready, release = Future(), Event()

        def finalize_first():
            with transaction.atomic():
                response = finalize_meeting(self.workflow_request(self.ap), meeting.pk)
                self.checkpoint(ready, release)
                return response

        def update_draft_filtered():
            return Meeting.objects.filter(pk=meeting.pk, status='Draft').update(
                title='Mutated title', minutes_content='Mutated body',
            )

        winner, updated_rows = self.compete(
            finalize_first, update_draft_filtered, ready, release,
            lambda sql: sql.startswith('UPDATE "accounts_department"'),
        )
        self.assertEqual(winner.status_code, 302)
        self.assertEqual(updated_rows, 0)
        meeting.refresh_from_db()
        self.assertEqual((meeting.status, meeting.title, meeting.minutes_content),
                         ('Finished', 'Original draft', 'Original body'))

        with self.assertRaises(ValidationError):
            Meeting.objects.filter(pk=meeting.pk).update(title='Mutated title')
        meeting.refresh_from_db()
        self.assertEqual(meeting.title, 'Original draft')

        meeting = Meeting.objects.create(department=self.department, title='Update first')
        Attendance.objects.create(meeting=meeting, user=self.officer, status='Attended')
        ready, release = Future(), Event()

        def update_first():
            with transaction.atomic():
                count = update_draft_filtered()
                self.checkpoint(ready, release)
                return count

        count, finalized = self.compete(
            update_first, lambda: finalize_meeting(self.workflow_request(self.ap), meeting.pk),
            ready, release, lambda sql: sql.startswith('UPDATE "accounts_department"'),
        )
        self.assertEqual(count, 1)
        self.assertEqual(finalized.status_code, 302)
        meeting.refresh_from_db()
        self.assertEqual((meeting.status, meeting.title, meeting.minutes_content),
                         ('Finished', 'Mutated title', 'Mutated body'))
        self.assertEqual({entry['user_id'] for entry in meeting.historical_roster.entries
                          if entry['assigned']}, {self.officer.pk})

    def test_prohibited_admin_transition_during_roster_operations(self):
        from django.core.exceptions import PermissionDenied
        from .document_views import create_document, select_attendees
        from .views import finalize_meeting

        for operation in ('create', 'select', 'finalize'):
            with self.subTest(operation=operation):
                data = {'title': operation, 'participants': [self.officer.pk]}
                self.assertEqual(create_document(self.workflow_request(self.ap, data), self.department).status_code, 302)
                draft = Meeting.objects.latest('pk')
                ready, release = Future(), Event()

                def hold_roster_operation():
                    with transaction.atomic():
                        if operation == 'create':
                            result = create_document(self.workflow_request(self.ap, data), self.department)
                        elif operation == 'select':
                            result = select_attendees(self.workflow_request(self.ap, {
                                'participants': [self.officer.pk, self.ap.pk]}), draft.pk)
                        else:
                            result = finalize_meeting(self.workflow_request(self.ap), draft.pk)
                        self.checkpoint(ready, release)
                        return result.status_code

                def attempt_promotion():
                    account = User.objects.get(pk=self.officer.pk)
                    account.is_superuser = True
                    with self.assertRaises(PermissionDenied):
                        account.save(update_fields=['is_superuser'])
                    return User.objects.get(pk=account.pk).is_superuser

                result, promoted = self.compete(hold_roster_operation, attempt_promotion, ready, release,
                    lambda sql: sql.startswith('UPDATE "accounts_department"'))
                self.assertEqual(result, 302)
                self.assertFalse(promoted)
                self.assertFalse(AuditLog.objects.filter(event_type='user.role_changed').exists())
                draft.refresh_from_db()
                self.assertIn(self.officer.pk, {entry['user_id'] for entry in draft.draft_roster})

    def test_creation_snapshot_serializes_with_membership(self):
        from .document_views import create_document
        for join_first in (True, False):
            with self.subTest(join_first=join_first):
                newcomer = User.objects.create_user(username=f'newcomer-{join_first}')

                def join():
                    Membership.objects.create(user=newcomer, department=self.department)
                    return True

                def create():
                    response = create_document(self.workflow_request(self.ap, {
                        'title': 'Snapshot', 'participants': [self.ap.pk],
                    }), self.department)
                    self.assertEqual(response.status_code, 302)
                    return Meeting.objects.latest('pk').pk

                ready, release = Future(), Event()
                def first():
                    with transaction.atomic():
                        result = (join if join_first else create)()
                        self.checkpoint(ready, release)
                        return result

                winner, loser = self.compete(first, create if join_first else join, ready, release,
                    lambda sql: sql.startswith('UPDATE "accounts_department"'))
                meeting = Meeting.objects.get(pk=loser if join_first else winner)
                self.assertEqual(newcomer.pk in {entry['user_id'] for entry in meeting.draft_roster}, join_first)

    def personal_qr_document(self):
        from .document_views import create_document
        from .views import finalize_meeting
        data = {'title': 'Personal QR race', 'participants': [self.ap.pk, self.officer.pk]}
        self.assertEqual(create_document(self.workflow_request(self.ap, data), self.department).status_code, 302)
        meeting = Meeting.objects.latest('pk')
        self.assertEqual(finalize_meeting(self.workflow_request(self.ap), meeting.pk).status_code, 302)
        meeting.refresh_from_db()
        return meeting

    def test_simultaneous_personal_issuance_same_and_different_signers(self):
        from .models import QRSession
        from .views import generate_personal_signing_qr
        for same_signer in (True, False):
            with self.subTest(same_signer=same_signer):
                meeting = self.personal_qr_document()
                ready, release = Future(), Event()

                def issue(user):
                    return generate_personal_signing_qr(self.workflow_request(user), meeting.pk)

                def first():
                    with transaction.atomic():
                        response = issue(self.officer)
                        self.checkpoint(ready, release)
                        return response

                winner, loser = self.compete(first, lambda: issue(self.officer if same_signer else self.ap),
                    ready, release, lambda sql: sql.startswith('UPDATE "accounts_department"'))
                self.assertEqual((winner.status_code, loser.status_code), (302, 302))
                self.assertEqual(winner.url == loser.url, same_signer)
                self.assertEqual(set(QRSession.objects.filter(meeting=meeting, scope='personal')
                                     .values_list('created_by_id', flat=True)),
                                 {self.officer.pk} if same_signer else {self.officer.pk, self.ap.pk})
                self.assertEqual(QRSession.objects.filter(meeting=meeting).count(), 1 if same_signer else 2)

    def test_personal_issuance_and_signing_lock_both_orders(self):
        from django.core import signing
        from .document_views import archive_counts, archive_meeting
        from .models import QRSession, SigningVisualSnapshot
        from .views import generate_personal_signing_qr, sign_meeting
        for issue_first in (True, False):
            with self.subTest(issue_first=issue_first):
                meeting = self.personal_qr_document()
                claims = {'actor': self.ap.pk, 'meeting': meeting.pk, 'version': 1, **archive_counts(meeting)}
                confirmation = signing.dumps(claims, salt='meetings.archive-confirmation')

                def issue():
                    return self.request(self.officer, 'post', reverse('generate_personal_signing_qr', args=[meeting.pk]))

                def close():
                    return archive_meeting(self.workflow_request(self.ap, {
                        'archive': 'yes', 'confirmation': confirmation,
                    }), meeting.pk)

                ready, release = Future(), Event()
                def first():
                    with transaction.atomic():
                        response = (issue if issue_first else close)()
                        self.checkpoint(ready, release)
                        return response

                winner, loser = self.compete(first, close if issue_first else issue, ready, release,
                    lambda sql: sql.startswith('UPDATE "accounts_department"'))
                self.assertEqual(winner.status_code, 302)
                self.assertEqual(loser.status_code, 302 if issue_first else 403)
                meeting.refresh_from_db()
                self.assertEqual(meeting.status, 'Archived')
                self.assertEqual(QRSession.objects.filter(meeting=meeting).count(), int(issue_first))
                if issue_first:
                    session = QRSession.objects.get(meeting=meeting)
                    self.assertEqual(sign_meeting(self.workflow_request(self.officer, {
                        'token': session.token, 'acknowledge': 'yes',
                    }), meeting.pk).status_code, 403)
                self.assertFalse(meeting.attendees.filter(has_signed=True).exists())
                self.assertFalse(SigningVisualSnapshot.objects.filter(attendance__meeting=meeting).exists())

    def test_regeneration_waiting_on_signing_does_not_issue_again(self):
        from .models import QRSession, SigningVisualSnapshot
        from .views import generate_personal_signing_qr, sign_meeting
        meeting = self.personal_qr_document()

        def issue():
            return generate_personal_signing_qr(self.workflow_request(self.officer), meeting.pk)

        self.assertEqual(issue().status_code, 302)
        session = QRSession.objects.get(meeting=meeting)
        ready, release = Future(), Event()

        def sign():
            with transaction.atomic():
                response = sign_meeting(self.workflow_request(self.officer, {
                    'token': session.token, 'acknowledge': 'yes',
                }), meeting.pk)
                self.checkpoint(ready, release)
                return response

        signed, retried = self.compete(sign, issue, ready, release,
            lambda sql: sql.startswith('UPDATE "accounts_department"'))
        self.assertEqual((signed.status_code, retried.status_code), (302, 403))
        self.assertEqual(QRSession.objects.filter(meeting=meeting).count(), 1)
        self.assertEqual(SigningVisualSnapshot.objects.filter(attendance__meeting=meeting).count(), 1)

    def test_pending_signatures_validate_postgresql_roster_data(self):
        from django.db.models import QuerySet
        from .document_views import create_document
        from .views import finalize_meeting
        from .workflow import frozen_present

        data = {'title': 'Pending roster', 'applicable_roster': [self.ap.pk, self.officer.pk],
                'participants': [self.officer.pk], 'roster_reviewed': 'yes'}
        self.assertEqual(create_document(self.workflow_request(self.ap, data), self.department).status_code, 302)
        meeting = Meeting.objects.latest('pk')
        self.assertEqual(finalize_meeting(self.workflow_request(self.ap), meeting.pk).status_code, 302)
        meeting.refresh_from_db()
        self.assertEqual(frozen_present(meeting), {self.officer.pk})
        dashboard = reverse('department_dashboard', args=[self.department.pk])
        client = Client()
        client.force_login(self.officer)

        def assert_pending_count(count):
            self.assertContains(
                client.get(dashboard),
                '<h2 id="pending-signatures-heading">Pending Signatures '
                f'<span class="badge badge-neutral vm-pending-count">{count}</span></h2>',
                html=True,
            )

        assert_pending_count(1)
        rosters = HistoricalRoster.objects.filter(meeting=meeting)
        original = rosters.get().entries
        for invalid in ({'unexpected': True}, ['not a roster entry'], list(reversed(original)),
                        [dict(entry, assigned=False) for entry in original]):
            with self.subTest(entries=invalid):
                QuerySet.update(rosters, entries=invalid)
                assert_pending_count(0)
        QuerySet.update(rosters, entries=original)
        QuerySet.update(meeting.attendees.all(), status='Late')
        assert_pending_count(0)
