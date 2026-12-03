from unittest.mock import patch

from django.db import connection
from django.test import RequestFactory, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import resolve, reverse

from meetings.models import Meeting

from . import signatures
from .dashboard_context import rendering_context
from .models import Department, Membership, User
from .test_fixtures import complete_onboarding, signature_storage


class NavigationPerformanceTests(TestCase):
    def setUp(self):
        signature_storage(self)
        self.user = User.objects.create_user(username='navigation-test')
        complete_onboarding(self.user)
        self.department = Department.objects.create(name='Navigation')
        Membership.objects.create(user=self.user, department=self.department, role='AP')
        self.client.force_login(self.user)

    def test_dashboard_queries_are_bounded_as_rows_and_switchers_grow(self):
        url = reverse('department_dashboard', args=[self.department.pk])
        Meeting.objects.create(department=self.department, title='First meeting')
        for count in (1, 20):
            with CaptureQueriesContext(connection) as queries:
                response = self.client.get(url)
            self.assertContains(response, 'First meeting')
            self.assertEqual(len(response.context['meetings']), count)
            with self.subTest(count=count):
                self.assertFalse(any('"minutes_content"' in query['sql'] for query in queries))
                if count == 1:
                    baseline = len(queries)
                else:
                    self.assertEqual(len(queries), baseline)
            if count == 1:
                for index in range(19):
                    Meeting.objects.create(department=self.department, title=f'Meeting {index}')
                for index in range(5):
                    other = Department.objects.create(name=f'Switch {index}')
                    Membership.objects.create(user=self.user, department=other, role='O')

    def test_render_context_copies_values_and_checks_changed_inputs(self):
        url = reverse('department_dashboard', args=[self.department.pk])
        request = RequestFactory().get(url, {'q': ' initial ', 'page': '2'})
        request.user = self.user
        request.resolver_match = resolve(url)
        first = rendering_context(request)
        first.pop('page')
        with self.assertNumQueries(0):
            self.assertEqual(rendering_context(request)['page'], '2')
        request.GET = RequestFactory().get(url, {'q': ' changed '}).GET
        self.assertEqual(rendering_context(request)['q'], 'changed')
        other = Department.objects.create(name='Unjoined')
        request.resolver_match = resolve(reverse('department_dashboard', args=[other.pk]))
        self.assertIsNone(rendering_context(request))

    def test_settings_reuses_completed_validation_but_preview_checks_again(self):
        field = self.user.signature_image
        with patch.object(signatures, 'validated_signature_data', wraps=signatures.validated_signature_data) as validate:
            with patch.object(field.storage, 'open', wraps=field.storage.open) as storage_open:
                self.assertContains(self.client.get(reverse('account_settings')), reverse('signature_preview'))
                self.assertEqual((validate.call_count, storage_open.call_count), (1, 1))
                preview = self.client.get(reverse('signature_preview'))
                self.assertEqual((validate.call_count, storage_open.call_count), (2, 2))
        self.assertEqual(preview.status_code, 200)
        self.assertEqual(preview['Cache-Control'], 'private, no-store')
