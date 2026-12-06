from django.test import TestCase
from django.urls import reverse
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from tempfile import TemporaryDirectory
from .models import Department, Membership, User
from .test_onboarding import png


class DashboardNavigationPerformanceTests(TestCase):
    def setUp(self):
        from .test_fixtures import complete_onboarding, signature_storage, verified_email_fixture

        signature_storage(self)
        self.team = Department.objects.create(name='Navigation Team')
        self.ga = User.objects.create_user(username='navigation-ga', is_admin=True, public_key='test')
        self.ap = User.objects.create_user(username='navigation-ap', public_key='test')
        self.member = User.objects.create_user(username='navigation-member', public_key='test')
        for actor, role in ((self.ap, 'AP'), (self.member, 'O')):
            complete_onboarding(actor)
            verified_email_fixture(actor)
            Membership.objects.create(user=actor, department=self.team, role=role)

    def test_role_dashboards_render_one_meeting_and_action_set_per_row(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        from meetings.models import Attendance, Meeting

        for i in range(21):
            meeting = Meeting.objects.create(department=self.team, title=f'Navigation meeting {i:02d}')
            Attendance.objects.create(meeting=meeting, user=self.member)
            meeting.status = 'Finished'
            meeting.save()
        for actor, view, args, limit in (
            (self.ga, 'admin_dashboard', [], 7),
            (self.ap, 'department_dashboard', [self.team.pk], 13),
            (self.member, 'department_dashboard', [self.team.pk], 14),
        ):
            with self.subTest(actor=actor.username):
                self.client.force_login(actor)
                with CaptureQueriesContext(connection) as queries:
                    response = self.client.get(reverse(view, args=args))
                self.assertContains(response, '<strong>Navigation meeting 20</strong>', count=1)
                self.assertContains(response, 'role="table" aria-label="Meetings"', count=1)
                action = 'Read Minutes' if actor == self.member else '>Document History<'
                self.assertContains(response, action, count=20)
                self.assertContains(response, 'Page 1 of 2')
                self.assertLessEqual(len(queries), limit)
                self.assertLessEqual(len(response.content), 35000)

    def test_central_dashboard_reuses_ownership_once_and_rechecks_next_request(self):
        from allauth.account.models import EmailAddress
        from .models import Invitation

        Invitation.objects.create(email=self.member.email, inviter=self.ap, department=self.team)
        url = reverse('central_dashboard')
        self.client.force_login(self.member)
        with self.assertNumQueries(7):
            response = self.client.get(url)
        self.assertEqual(len(response.context['pending_invitations']), 1)
        EmailAddress.objects.filter(user=self.member).update(verified=False)
        self.assertRedirects(self.client.get(url), reverse('account_email'), fetch_redirect_response=False)

    def test_dashboard_ownership_proof_cannot_be_reused_for_changed_actor_or_email(self):
        from django.test import RequestFactory
        from unittest.mock import patch
        from .invitations import dashboard_invitations
        from .models import Invitation

        Invitation.objects.create(email=self.member.email, inviter=self.ap, department=self.team)
        marker = (self.member, self.member.email, self.member.session_version)
        request = RequestFactory().get(reverse('central_dashboard'))
        request.session = {}
        request.user = self.ap
        request.central_dashboard_owner = marker
        self.assertEqual(dashboard_invitations(request), [])
        request.user = self.member
        request.user.email = self.ap.email
        with patch('accounts.email_ownership.verified_owner', return_value=False) as fresh_check:
            self.assertEqual(dashboard_invitations(request), [])
            fresh_check.assert_called_once_with(self.member)


class CentralDashboardTests(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        override = override_settings(PRIVATE_SIGNATURE_ROOT=directory.name)
        override.enable()
        self.addCleanup(override.disable)
        self.user = User.objects.create_user(username='central-user')
        self.complete_onboarding(self.user)
        self.a = Department.objects.create(name='Alpha')
        self.b = Department.objects.create(name='Beta')
        self.inactive = Department.objects.create(name='Inactive', is_active=False)
        self.other = Department.objects.create(name='Unjoined')
        self.url = reverse('central_dashboard')

    def complete_onboarding(self, user):
        user.signature_image.save('signature.png', SimpleUploadedFile('signature.png', png()))

    def test_anonymous_and_default_routing(self):
        self.assertRedirects(self.client.get(self.url), reverse('account_login') + '?next=' + self.url)
        self.client.force_login(self.user)
        self.assertRedirects(self.client.get(reverse('routing_view')), self.url)
        self.assertContains(self.client.get(self.url), 'You have no active teams')

    def test_memberships_roles_navigation_and_no_mutations(self):
        Membership.objects.create(user=self.user, department=self.a, role='AP')
        Membership.objects.create(user=self.user, department=self.b, role='O')
        Membership.objects.create(user=self.user, department=self.inactive)
        self.client.force_login(self.user)
        before = list(Membership.objects.values())
        response = self.client.get(self.url)
        entries = response.context['department_entries']
        self.assertEqual([(e['department'].pk, e['role']) for e in entries],
                         [(self.a.pk, 'Authorized Personnel'), (self.b.pk, 'Officer')])
        self.assertContains(response, 'Your role: Member')
        self.assertNotContains(response, 'Unjoined')
        self.assertNotContains(response, 'Inactive')
        self.assertEqual(before, list(Membership.objects.values()))
        for department in (self.a, self.b):
            self.assertRedirects(self.client.get(reverse('routing_view')), self.url)
            page = self.client.get(reverse('department_dashboard', args=[department.pk]))
            self.assertContains(page, 'href="' + self.url + '"')
            self.assertNotContains(page, 'aria-label="Switch team"')
            department_links = []
            for target in (self.a, self.b):
                url = reverse('department_dashboard', args=[target.pk])
                current = ' aria-current="page"' if target == department else ''
                department_links.append(f'<a href="{url}"{current}>{target.name}</a>')
            self.assertContains(
                page,
                f'<nav aria-label="Workspace teams">{"".join(department_links)}</nav>',
                html=True,
            )
            self.assertNotContains(page, 'Create Team')
        self.assertEqual(self.client.get(reverse('department_dashboard', args=[self.other.pk])).status_code, 404)

    def test_legacy_access_is_officer_and_real_memberships_override(self):
        self.user.department = self.a
        self.user.save()
        self.client.force_login(self.user)
        response = self.client.get(self.url)
        self.assertContains(response, 'Your role: Member')
        entries = response.context['department_entries']
        self.assertEqual([(e['department'].pk, e['role']) for e in entries], [(self.a.pk, 'Officer')])
        self.assertFalse(Membership.objects.filter(user=self.user).exists())
        self.assertEqual(self.client.get(reverse('invite_member', args=[self.a.pk])).status_code, 404)
        Department.objects.filter(pk=self.a.pk).update(is_active=False)
        self.assertEqual(self.client.get(self.url).context['department_entries'], [])
        Department.objects.filter(pk=self.a.pk).update(is_active=True)
        Membership.objects.create(user=self.user, department=self.inactive)
        self.assertEqual(self.client.get(self.url).context['department_entries'], [])
        self.assertEqual(self.client.get(reverse('department_dashboard', args=[self.a.pk])).status_code, 404)

    def test_admin_staff_and_compatibility(self):
        for flags in ({'is_admin': True}, {'is_superuser': True}, {'is_staff': True}):
            user = User.objects.create_user(username=next(iter(flags)), **flags)
            if not (user.is_admin or user.is_superuser):
                self.complete_onboarding(user)
            self.client.force_login(user)
            admin = not flags.get('is_staff')
            destination = reverse('admin_dashboard') if admin else self.url
            self.assertRedirects(self.client.get(reverse('routing_view')), destination)
            response = self.client.get(reverse('waiting_room'), follow=True)
            self.assertEqual(response.redirect_chain, [(destination, 302)])
            if admin:
                self.assertRedirects(self.client.get(self.url), destination)
                self.assertContains(response, 'Create Team')
                page = self.client.get(reverse('department_dashboard', args=[self.a.pk]))
                self.assertContains(page, 'Global Admin Dashboard')
                self.assertNotContains(page, 'Back to My Dashboard')

    def test_officer_compatibility_selects_active_memberships_deterministically(self):
        from .views import active_department_for_user
        Membership.objects.create(user=self.user, department=self.inactive)
        # Reverse insertion order: selection follows department ID, not row ID.
        Membership.objects.create(user=self.user, department=self.b, role='AP')
        Membership.objects.create(user=self.user, department=self.a, role='O')
        self.client.force_login(self.user)
        self.assertEqual(active_department_for_user(self.user), self.a)
        for route in ('officer_dashboard', 'student_dashboard'):
            self.assertRedirects(self.client.get(reverse(route)),
                                 reverse('department_dashboard', args=[self.a.pk]))
        Department.objects.filter(pk=self.a.pk).update(is_active=False)
        response = self.client.get(reverse('officer_dashboard'), follow=True)
        self.assertTemplateUsed(response, 'accounts/authorized_dashboard.html')
        self.assertEqual(response.context['department'], self.b)
        self.assertTrue(response.context['can_manage'])

    def test_officer_compatibility_inactive_only_suppresses_legacy_fallback(self):
        self.user.department = self.a
        self.user.save(update_fields=['department'])
        Membership.objects.create(user=self.user, department=self.inactive)
        self.client.force_login(self.user)
        response = self.client.get(reverse('officer_dashboard'), follow=True)
        self.assertEqual(response.redirect_chain, [(reverse('waiting_room'), 302), (self.url, 302)])
        self.assertEqual(response.context['department_entries'], [])
        self.assertEqual(self.client.get(reverse('department_dashboard', args=[self.a.pk])).status_code, 404)

    def test_officer_compatibility_legacy_and_explicit_scope(self):
        self.client.force_login(self.user)
        self.assertRedirects(self.client.get(reverse('officer_dashboard')), reverse('waiting_room'),
                             fetch_redirect_response=False)
        self.user.department = self.a
        self.user.save(update_fields=['department'])
        self.assertRedirects(self.client.get(reverse('officer_dashboard')),
                             reverse('department_dashboard', args=[self.a.pk]))
        self.assertTemplateUsed(self.client.get(reverse('department_dashboard', args=[self.a.pk])),
                                'accounts/member_dashboard.html')
        Department.objects.filter(pk=self.a.pk).update(is_active=False)
        self.assertRedirects(self.client.get(reverse('officer_dashboard')), reverse('waiting_room'),
                             fetch_redirect_response=False)
        Department.objects.filter(pk=self.a.pk).update(is_active=True)
        Membership.objects.create(user=self.user, department=self.b, role='O')
        self.assertRedirects(self.client.get(reverse('officer_dashboard')),
                             reverse('department_dashboard', args=[self.b.pk]))
        for department in (self.a, self.inactive, self.other):
            self.assertEqual(self.client.get(reverse('officer_dashboard'),
                                            {'dept_id': department.pk}).status_code, 403)

    def test_officer_compatibility_global_admin_precedence(self):
        for flags in ({'is_admin': True}, {'is_superuser': True}):
            user = User.objects.create_user(username='compat-' + next(iter(flags)), **flags)
            # Model a legacy account that already had inconsistent memberships.
            Membership._base_manager.bulk_create([
                Membership(user=user, department=self.inactive),
                Membership(user=user, department=self.a, role='O'),
            ])
            self.client.force_login(user)
            self.assertRedirects(self.client.get(reverse('officer_dashboard')), reverse('admin_dashboard'))
            # An explicit authorized department context still takes precedence.
            self.assertRedirects(self.client.get(reverse('officer_dashboard'), {'dept_id': self.b.pk}),
                                 reverse('department_dashboard', args=[self.b.pk]))
