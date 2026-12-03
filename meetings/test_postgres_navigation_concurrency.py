"""Independent-connection regressions for the guarded PostgreSQL runner."""
import json
from concurrent.futures import Future, ThreadPoolExecutor
from threading import Event
from time import monotonic
from unittest import SkipTest
from unittest.mock import patch

from django.conf import settings
from django.db import connection, connections, transaction
from django.test import Client, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from accounts import audit
from accounts.dashboard_context import rendering_context
from accounts.middleware import OnboardingMiddleware
from accounts.models import Department, Membership, RoleElevationRequest, User
from accounts.test_fixtures import complete_onboarding

from . import reading
from .attendance_integrity import lock_mutable_meetings
from .crypto import build_canonical_signing_payload, sign_document_data, verify_attendance_signature
from .models import Attendance, AuditLog, HistoricalRoster, Meeting


class PostgreSQLNavigationConcurrencyTests(TransactionTestCase):
    @classmethod
    def setUpClass(cls):
        if settings.SETTINGS_MODULE != 'core.postgres_test_settings':
            raise SkipTest('Requires the guarded disposable PostgreSQL runner')
        from accounts.run_postgres_department_tests import validate_wrapper

        validate_wrapper(connection)
        super().setUpClass()

    def setUp(self):
        self.department = Department.objects.create(name='Concurrency department')
        self.officer = User.objects.create_user(username='review-officer')
        self.ap = User.objects.create_user(username='attendance-ap')
        self.admin = User.objects.create_user(username='concurrency-admin', is_admin=True)
        complete_onboarding(self.officer, self.ap)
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

    def compete(self, first, second, ready, release, lock_query):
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

    def test_attendance_waiting_on_archive_cannot_commit_stale_write(self):
        meeting, signed, unsigned = self.meeting_fixture()
        original_timestamp = signed.status_updated_at
        url = reverse('meeting_attendance', args=[meeting.pk])
        ready, release = Future(), Event()

        def archive():
            with transaction.atomic():
                locked = Meeting.objects.get(pk=meeting.pk)
                locked.status = 'Archived'
                locked.save()
                self.checkpoint(ready, release)

        _, attendance = self.compete(
            archive,
            lambda: self.request(self.ap, 'post', url, {'attendance_id': signed.pk, 'status': 'Absent'}),
            ready, release, lambda sql: sql.startswith('UPDATE "meetings_meeting"'),
        )
        self.assertEqual(attendance.status_code, 403)
        archived = Meeting.objects.get(pk=meeting.pk)
        self.assertEqual((archived.status, archived.minutes_content), ('Archived', meeting.minutes_content))
        self.assertEqual(Attendance.objects.get(pk=signed.pk).status_updated_at, original_timestamp)
        self.assertEqual(Attendance.objects.get(pk=unsigned.pk).status, 'Late')
        self.assertEqual(list(AuditLog.objects.filter(meeting=meeting).values_list('event_type', flat=True)),
                         ['meeting.archived'])
        self.assert_signed_evidence(archived, signed)
