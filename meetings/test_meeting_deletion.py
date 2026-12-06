from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import patch

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection, connections, transaction
from django.test import Client, TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from accounts.dashboard_context import packed
from accounts.models import Department, Membership, User
from accounts.test_fixtures import complete_onboarding, signature_storage, verified_email_fixture

from . import meeting_deletion as deletion
from .models import Attendance, AuditLog, HistoricalRoster, Meeting, QRSession, QRUsage, SigningVisualSnapshot, VerificationQR
from .roster import lock_departments


class MeetingDeletionTests(TestCase):
    def setUp(self):
        signature_storage(self)
        self.team = Department.objects.create(name='Meeting Team')
        self.other_team = Department.objects.create(name='Other Team')
        self.ga = User.objects.create_user(username='ga', is_admin=True, public_key='test')
        self.ap = User.objects.create_user(username='ap', public_key='test')
        self.member = User.objects.create_user(username='member', public_key='test')
        complete_onboarding(self.ap, self.member)
        verified_email_fixture(self.ap)
        verified_email_fixture(self.member)
        self.membership = Membership.objects.create(user=self.ap, department=self.team, role='AP')
        Membership.objects.create(user=self.member, department=self.team, role='O')
        Membership.objects.create(user=self.member, department=self.other_team, role='O')

    def meeting(self, status='Draft', team=None):
        meeting = Meeting.objects.create(department=team or self.team, title='Minutes')
        attendance = Attendance.objects.create(meeting=meeting, user=self.member, annotation='Ordinary note')
        if status != 'Draft':
            meeting.status = 'Finished'
            meeting.save()
        if status == 'Archived':
            meeting.status = 'Archived'
            meeting.save()
        return meeting, attendance

    def url(self, meeting, name='delete_meeting'):
        return reverse(name, args=[meeting.pk])

    def confirm(self, meeting, token, **data):
        return self.client.post(self.url(meeting), {'confirmation': token, 'delete': 'yes', **data})

    def test_ga_and_same_team_ap_delete_draft_and_unsigned_finished(self):
        for actor, team in ((self.ga, self.other_team), (self.ap, self.team)):
            self.client.force_login(actor)
            for status in ('Draft', 'Finished'):
                with self.subTest(actor=actor.username, status=status):
                    meeting, attendance = self.meeting(status, team)
                    self.assertContains(self.client.get(self.url(meeting, 'review_meeting')), 'Delete Meeting')
                    qr = QRSession.objects.create(meeting=meeting, purpose='signing', token=f'qr-{meeting.pk}',
                                                  created_by=actor, expires_at=timezone.now())
                    usage = QRUsage.objects.create(qr_session=qr, user=self.member)
                    old = AuditLog.objects.create(meeting=meeting, event_type='meeting.edited')
                    page = self.client.get(self.url(meeting))
                    self.assertContains(page, 'cannot be undone')
                    self.assertTrue(Meeting.objects.filter(pk=meeting.pk).exists())
                    self.assertEqual(HistoricalRoster.objects.filter(meeting=meeting).exists(), status == 'Finished')
                    self.assertRedirects(self.confirm(meeting, page.context['confirmation']),
                                         reverse('department_dashboard', args=[team.pk]), fetch_redirect_response=False)
                    for obj in (meeting, attendance, qr, usage):
                        self.assertFalse(type(obj).objects.filter(pk=obj.pk).exists())
                    self.assertFalse(HistoricalRoster.objects.filter(meeting_id=meeting.pk).exists())
                    old.refresh_from_db()
                    self.assertIsNone(old.meeting_id)
                    audit = AuditLog.objects.get(event_type='meeting.deleted', target_id=str(meeting.pk))
                    self.assertEqual((audit.user_id, audit.department_id, audit.meeting_id), (actor.pk, team.pk, None))
                    self.assertEqual(audit.metadata['previous_status'], status)
                    self.assertEqual(audit.metadata['affected_counts'], {
                        'attendance': 1, 'historical_rosters': int(status == 'Finished'), 'qr_sessions': 1, 'qr_usages': 1,
                    })

    def test_member_other_team_ap_inactive_and_revoked_authority(self):
        meeting, _ = self.meeting(team=self.other_team)
        for actor in (self.ap, self.member):
            self.client.force_login(actor)
            self.assertEqual(self.client.get(self.url(meeting)).status_code, 403)
            self.assertEqual(self.confirm(meeting, 'forged').status_code, 403)
        meeting, _ = self.meeting()
        token, _ = deletion.prepare(self.ap, meeting)
        Membership.objects.filter(pk=self.membership.pk).update(role='O')
        self.client.force_login(self.ap)
        self.assertEqual(self.confirm(meeting, token).status_code, 403)
        token, _ = deletion.prepare(self.ga, meeting)
        User._base_manager.filter(pk=self.ga.pk).update(is_active=False)
        with self.assertRaises(PermissionDenied):
            deletion.delete_meeting(self.ga, meeting, token)

    def test_archived_and_each_draft_signature_inconsistency_are_blocked(self):
        self.client.force_login(self.ga)
        archived, _ = self.meeting('Archived')
        self.assertEqual(self.client.get(self.url(archived)).status_code, 409)
        self.assertEqual(self.confirm(archived, 'forged').status_code, 409)
        self.assertNotContains(self.client.get(self.url(archived, 'review_meeting')), 'Delete Meeting')
        for evidence in ('signature', 'flag', 'date', 'snapshot', 'verification', 'audit', 'detached audit'):
            with self.subTest(evidence=evidence):
                meeting, attendance = self.meeting('Finished' if evidence == 'signature' else 'Draft')
                token, _ = deletion.prepare(self.ga, meeting)
                if evidence in ('signature', 'flag', 'date'):
                    fields = {'signature': {'cryptographic_signature': 'single-signature'},
                              'flag': {'has_signed': True}, 'date': {'signed_at': timezone.now()}}
                    Attendance.objects.filter(pk=attendance.pk).update(**fields[evidence])
                elif evidence == 'snapshot':
                    SigningVisualSnapshot.objects.create(attendance=attendance, storage_identifier='a' * 32,
                                                         content_sha256='b' * 64, byte_length=1, width=1, height=1)
                elif evidence == 'verification':
                    VerificationQR.objects.create(attendance=attendance, token_hash='verification',
                                                   encrypted_token='fixture', is_revoked=True)
                elif evidence == 'audit':
                    AuditLog.objects.create(event_type='signature.created', target_type='attendance',
                                            target_id=str(attendance.pk))
                else:
                    AuditLog.objects.create(event_type='signature.created', metadata={'meeting_id': meeting.pk})
                self.assertEqual(self.confirm(meeting, token).status_code, 409)
                self.assertTrue(Attendance.objects.filter(pk=attendance.pk).exists())
        self.assertFalse(AuditLog.objects.filter(event_type='meeting.deleted').exists())

    def test_team_deactivation_after_preview_blocks_delete(self):
        self.client.force_login(self.ga)
        meeting, _ = self.meeting()
        token, _ = deletion.prepare(self.ga, meeting)
        Department.objects.filter(pk=self.team.pk).update(is_active=False)
        self.assertEqual(self.confirm(meeting, token).status_code, 403)
        self.assertTrue(Meeting.objects.filter(pk=meeting.pk).exists())

    def test_confirmation_binding_expiration_and_stale_records(self):
        meeting, _ = self.meeting()
        another, _ = self.meeting()
        token, _ = deletion.prepare(self.ga, meeting)
        self.client.force_login(self.ap)
        self.assertEqual(self.confirm(meeting, token).status_code, 409)
        self.client.force_login(self.ga)
        self.assertEqual(self.confirm(another, token).status_code, 409)
        self.assertEqual(self.confirm(meeting, 'invalid').status_code, 400)
        self.assertEqual(self.confirm(meeting, token, delete='no').status_code, 400)
        with patch('django.core.signing.time.time', return_value=10**12):
            self.assertEqual(self.confirm(meeting, token).status_code, 400)
        meeting.title = 'Changed minutes'
        meeting.save()
        self.assertEqual(self.confirm(meeting, token).status_code, 409)
        self.assertEqual(self.client.put(self.url(meeting)).status_code, 405)
        self.assertEqual(Meeting.objects.count(), 2)

    def test_csrf_and_dashboard_context(self):
        meeting, _ = self.meeting()
        self.client = Client(enforce_csrf_checks=True)
        self.client.force_login(self.ga)
        context = packed({'kind': 'overview', 'q': 'Minutes', 'page': '2'})
        page = self.client.get(self.url(meeting), {'dashboard_context': context})
        token = page.context['confirmation']
        self.assertContains(page, 'name="dashboard_context"')
        self.assertEqual(self.confirm(meeting, token).status_code, 403)
        self.assertTrue(Meeting.objects.filter(pk=meeting.pk).exists())
        response = self.confirm(meeting, token, csrfmiddlewaretoken=self.client.cookies['csrftoken'].value,
                                dashboard_context=context)
        self.assertRedirects(response, reverse('admin_dashboard') + '?q=Minutes', fetch_redirect_response=False)

    def test_failure_rolls_back_roster_and_audit_and_scope_closes(self):
        meeting, attendance = self.meeting('Finished')
        token, _ = deletion.prepare(self.ga, meeting)
        with patch.object(Meeting, 'delete', side_effect=PermissionDenied('collector failed')):
            with self.assertRaisesMessage(PermissionDenied, 'collector failed'):
                deletion.delete_meeting(self.ga, meeting, token)
        self.assertTrue(HistoricalRoster.objects.filter(meeting=meeting).exists())
        self.assertTrue(Attendance.objects.filter(pk=attendance.pk).exists())
        self.assertFalse(AuditLog.objects.filter(event_type='meeting.deleted').exists())
        with self.assertRaises(PermissionDenied), transaction.atomic():
            HistoricalRoster.objects.filter(meeting=meeting).delete()

    def test_unscoped_orm_and_admin_cannot_delete_even_empty_draft(self):
        meeting = Meeting.objects.create(department=self.team, title='Empty')
        for delete in (meeting.delete, Meeting.objects.filter(pk=meeting.pk).delete):
            with self.assertRaises(PermissionDenied), transaction.atomic():
                delete()
        superuser = User.objects.create_superuser(username='site-admin', public_key='test')
        self.client.force_login(superuser)
        self.assertEqual(self.client.post(reverse('admin:meetings_meeting_delete', args=[meeting.pk]),
                                          {'post': 'yes'}).status_code, 403)
        listing = reverse('admin:meetings_meeting_changelist')
        self.assertNotContains(self.client.get(listing), 'value="delete_selected"')
        self.client.post(listing, {'action': 'delete_selected', '_selected_action': [meeting.pk], 'post': 'yes'})
        self.assertTrue(Meeting.objects.filter(pk=meeting.pk).exists())

    def test_finished_and_archived_content_stays_immutable(self):
        for status in ('Finished', 'Archived'):
            meeting, _ = self.meeting(status)
            meeting.minutes_content = 'Altered'
            with self.assertRaises(ValidationError), transaction.atomic():
                meeting.save()


class WholeTeamCompatibilityTests(TransactionTestCase):
    def test_ga_team_deletion_includes_signed_archived_meeting(self):
        from accounts.department_deletion import delete_departments, prepare

        team = Department.objects.create(name='Whole Team')
        actor = User.objects.create_user(username='team-deleter', is_admin=True, public_key='test')
        member = User.objects.create_user(username='team-member', public_key='test')
        meeting = Meeting.objects.create(department=team, title='Signed minutes')
        attendance = Attendance.objects.create(meeting=meeting, user=member)
        meeting.status = 'Finished'
        meeting.save()
        Attendance.objects.filter(pk=attendance.pk).update(cryptographic_signature='signed')
        meeting.status = 'Archived'
        meeting.save()
        confirmation = prepare(actor, [team.pk])[2]

        delete_departments(actor, [team.pk], confirmation=confirmation, typed='DELETE', reason='Compatibility test')

        self.assertFalse(Meeting.objects.filter(pk=meeting.pk).exists())
        self.assertFalse(Attendance.objects.filter(pk=attendance.pk).exists())
        self.assertTrue(AuditLog.objects.filter(event_type='department.deleted', target_id=str(team.pk)).exists())
        self.assertFalse(AuditLog.objects.filter(event_type='meeting.deleted').exists())


class PostgreSQLMeetingDeletionTests(TransactionTestCase):
    def setUp(self):
        super().setUp()
        if getattr(settings, 'SETTINGS_MODULE', None) != 'core.postgres_test_settings':
            self.skipTest('Requires the guarded disposable PostgreSQL runner')
        from accounts.run_postgres_department_tests import validate_wrapper
        validate_wrapper(connection)

    def test_deletion_revalidates_after_waiting_for_competing_writes(self):
        for change in ('signing', 'finalization', 'archiving', 'AP revocation'):
            with self.subTest(change=change):
                team = Department.objects.create(name=change)
                actor = User.objects.create_user(username=f'ap-{team.pk}', public_key='test')
                member = User.objects.create_user(username=f'member-{team.pk}', public_key='test')
                membership = Membership.objects.create(user=actor, department=team, role='AP')
                meeting = Meeting.objects.create(department=team, title='Concurrent minutes')
                attendance = Attendance.objects.create(meeting=meeting, user=member)
                if change in ('signing', 'archiving'):
                    meeting.status = 'Finished'
                    meeting.save()
                token, _ = deletion.prepare(actor, meeting)
                started = Event()

                def begin_lock(execute, sql, params, many, context):
                    if sql.startswith('UPDATE "accounts_department"'):
                        started.set()
                    return execute(sql, params, many, context)

                def attempt():
                    try:
                        with connections['default'].execute_wrapper(begin_lock):
                            deletion.delete_meeting(actor, meeting, token)
                    finally:
                        connections.close_all()

                with ThreadPoolExecutor(max_workers=1) as worker:
                    with transaction.atomic():
                        lock_departments([team.pk])
                        locked = Meeting.objects.select_for_update().get(pk=meeting.pk)
                        future = worker.submit(attempt)
                        self.assertTrue(started.wait(5))
                        if change == 'signing':
                            Attendance.objects.filter(pk=attendance.pk).update(cryptographic_signature='signed')
                        elif change == 'AP revocation':
                            Membership.objects.filter(pk=membership.pk).update(role='O')
                        else:
                            locked.status = 'Finished' if change == 'finalization' else 'Archived'
                            locked.save()
                    with self.assertRaises(PermissionDenied):
                        future.result(timeout=10)
                self.assertTrue(Meeting.objects.filter(pk=meeting.pk).exists())
                self.assertFalse(AuditLog.objects.filter(event_type='meeting.deleted').exists())
