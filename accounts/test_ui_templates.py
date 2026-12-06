from pathlib import Path
from django.test import Client, TestCase
from django.template.loader import get_template
from django.contrib.staticfiles import finders
from django.templatetags.static import static
from django.urls import reverse


class ApplicationPresentationTests(TestCase):
    def test_project_templates_compile_and_stylesheet_is_discoverable(self):
        root = Path(__file__).resolve().parent.parent
        count = 0
        for directory in (root / 'accounts/templates', root / 'meetings/templates'):
            for path in directory.rglob('*.html'):
                with self.subTest(template=str(path)):
                    get_template(path.relative_to(directory).as_posix())
                    count += 1
        self.assertGreaterEqual(count, 47)
        self.assertTrue(finders.find('css/verimeet.css'))
        for asset in ('verimeet-favicon-32.png', 'verimeet-logo-header.webp',
                      'verimeet-logo-white-header.webp', 'verimeet-icon.webp',
                      'verimeet-icon-white.webp'):
            with self.subTest(asset=asset):
                self.assertTrue(finders.find(f'images/{asset}'))

    def assert_branding_favicon(self, response):
        self.assertContains(
            response,
            f'<link rel="icon" type="image/png" sizes="32x32" '
            f'href="{static("images/verimeet-favicon-32.png")}">',
            html=True, count=1,
        )

    def test_django_admin_login_has_favicon(self):
        self.assert_branding_favicon(self.client.get(reverse('admin:login')))

    def test_django_admin_displays_teams_on_existing_department_routes(self):
        from django.contrib.admin.models import ADDITION, LogEntry
        from django.contrib.contenttypes.models import ContentType
        from .models import Department, User

        admin = User.objects.create_superuser(username='team-admin', email='admin@example.com')
        team = Department.objects.create(name='Academic Council')
        content_type = ContentType.objects.get_for_model(team)
        LogEntry.objects.create(user=admin, content_type=content_type, object_id=team.pk,
                                object_repr=team.name, action_flag=ADDITION)
        self.client.force_login(admin)

        index = self.client.get(reverse('admin:index'))
        self.assertContains(index, f'<a href="{reverse("admin:accounts_department_changelist")}">Teams</a>',
                            html=True)
        self.assertContains(index, '<span class="mini quiet">Team</span>', html=True)
        self.assertContains(self.client.get(reverse('admin:accounts_department_add')), 'Add team')
        self.assertContains(self.client.get(reverse('admin:accounts_department_change', args=[team.pk])),
                            'Change team')
        self.assertContains(self.client.get(reverse('admin:auth_group_add')), 'Can add team')
        self.assertEqual(content_type.model, 'department')

    def test_authentication_shell_and_forms_render(self):
        # The approved Inter delivery preserves the current typography across
        # browsers. Allow only these exact links, not other resources from Google
        # or any other third party.
        approved_font_links = (
            '<link rel="preconnect" href="https://fonts.googleapis.com">',
            '<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>',
            '<link rel="stylesheet" '
            'href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800&display=swap">',
        )
        for route in ('account_login', 'account_signup', 'account_reset_password'):
            with self.subTest(route=route):
                response = self.client.get(reverse(route))
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, 'css/verimeet.css')
                self.assertContains(response, 'Skip to content')
                self.assertContains(response, 'csrfmiddlewaretoken')
                self.assertContains(response, 'method="post"')
                self.assert_branding_favicon(response)
                html = response.content.decode(response.charset)
                for link in approved_font_links:
                    self.assertContains(response, link, count=1)
                    html = html.replace(link, '', 1)
                self.assertNotRegex(html, r'''(?i)https?://|(?<=[\s"'=])//''')

    def test_standard_error_templates_render_without_request_context(self):
        for code in ('403', '404', '500'):
            html = get_template(code + '.html').render({})
            self.assertIn('css/verimeet.css', html)
            self.assertIn('main-content', html)

    def test_signup_provider_button_is_scoped_to_signup(self):
        from unittest.mock import patch
        from allauth.socialaccount.adapter import get_adapter

        google = reverse('google_login') + '?process=login'
        signup = self.client.get(reverse('account_signup'))
        self.assertContains(signup, f'<a class="button" title="Google" href="{google}">Google</a>',
                            html=True, count=1)
        self.assertNotContains(signup, f'<li><a class="button" title="Google" href="{google}">Google</a></li>',
                               html=True)
        recovery = reverse('email_reservation_recovery')
        self.assertContains(signup, f'<a class="button btn-secondary" href="{recovery}">'
                            'Recover an abandoned email reservation</a>', html=True)
        self.assertEqual(self.client.get(recovery).status_code, 200)
        signin = self.client.get(reverse('account_login'))
        self.assertContains(signin, f'<ul><li><a title="Google" href="{google}">Google</a></li></ul>',
                            html=True, count=1)
        with patch.object(type(get_adapter()), 'list_providers', return_value=[]):
            self.assertNotContains(self.client.get(reverse('account_signup')), google)

    def test_email_settings_keeps_google_csrf_post(self):
        from urllib.parse import urlencode
        from allauth.socialaccount.models import SocialAccount
        from .models import User

        user = User.objects.create_user(username='google-ui')
        SocialAccount.objects.create(user=user, provider='google', uid='email-settings-ui')
        client = Client(enforce_csrf_checks=True)
        client.force_login(user)
        email_url = reverse('account_email')
        google_url = reverse('google_login') + '?' + urlencode({'next': email_url})
        response = client.get(email_url)
        self.assertContains(response, f'<form method="post" action="{google_url}">')
        self.assertContains(response, 'name="csrfmiddlewaretoken"')
        self.assertContains(response, '<button type="submit">Continue with Google</button>', html=True)
        self.assertContains(response, f'<a class="button btn-secondary" href="{reverse("home")}">'
                            'Continue to VeriMeet</a>', html=True)
        self.assertEqual(client.post(google_url).status_code, 403)

    def test_whole_team_deletion_cancel_links_keep_their_destinations(self):
        from .models import Department, User

        team = Department.objects.create(name='Cancel Team')
        self.client.force_login(User.objects.create_superuser(username='delete-ui', email='delete@example.com'))
        for route, destination in (
            ('delete_department', 'admin_dashboard'),
            ('admin:accounts_department_delete', 'admin:accounts_department_changelist'),
        ):
            with self.subTest(route=route):
                response = self.client.get(reverse(route, args=[team.pk]))
                self.assertContains(response, f'<a class="button btn-secondary" href="{reverse(destination)}">'
                                    'Cancel</a>', html=True)
                self.assertContains(response, '<button class="btn-danger" type="submit">'
                                    'Permanently delete all listed Teams</button>', html=True)

    def test_authenticated_logout_keeps_confirmation_post(self):
        from .models import User
        user = User.objects.create_user(username='ui-logout')
        self.client.force_login(user)
        response = self.client.get(reverse('account_logout'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'css/verimeet.css')
        self.assertContains(response, 'csrfmiddlewaretoken')
        self.assertContains(response, 'method="post"')

    def test_notifications_render_once_in_shared_region(self):
        from types import SimpleNamespace
        from django.contrib.auth.models import AnonymousUser
        from django.contrib.messages.storage.fallback import FallbackStorage
        from django.contrib import messages
        from django.test import RequestFactory
        for template in ('base_app.html', 'allauth/layouts/base.html',
                         'accounts/account_settings.html', 'accounts/central_dashboard.html',
                         'accounts/waiting_room.html', 'accounts/onboarding.html',
                         'meetings/verification_qr_display.html'):
            with self.subTest(template=template):
                request = RequestFactory().get('/')
                request.user = AnonymousUser()
                request.session = {}
                request._messages = FallbackStorage(request)
                messages.success(request, 'Unique success notice')
                messages.warning(request, 'Unique warning notice')
                messages.error(request, 'Unique error notice')
                context = {}
                if template == 'meetings/verification_qr_display.html':
                    context = {
                        'meeting': {'id': 1, 'department': {'id': 1}},
                        'signer': SimpleNamespace(first_name='', last_name='', username='officer'),
                    }
                html = get_template(template).render(context, request)
                self.assertEqual(html.count('aria-label="Notifications" role="status"'), 1)
                self.assertEqual(html.count('Unique success notice'), 1)
                self.assertEqual(html.count('Unique warning notice'), 1)
                self.assertEqual(html.count('Unique error notice'), 1)
                self.assertIn('class="message success"', html)
                self.assertIn('class="message warning"', html)
                self.assertIn('class="message error"', html)
                self.assertInHTML(
                    '<footer class="vm-footer">VeriMeet | Meeting Management &amp; '
                    'Document Verification by PIRULA</footer>', html, count=1,
                )

    def test_public_verification_footer_uses_the_same_wording(self):
        response = self.client.get(reverse('verify_individual_signature'))
        text = 'VeriMeet | Meeting Management &amp; Document Verification by PIRULA'
        self.assertContains(response, f'<footer>{text}</footer>', html=True, count=1, status_code=400)
        self.assertContains(response, f'<footer class="vm-footer">{text}</footer>', html=True, count=1, status_code=400)

    def test_department_cancel_is_a_link_in_the_submit_action_row(self):
        response = get_template('accounts/create_department.html').render({})
        self.assertInHTML(
            '<div class="actions"><button type="submit">Create Team</button>'
            f'<a class="button btn-secondary" href="{reverse("routing_view")}">Cancel</a></div>',
            response, count=1,
        )

    def test_onboarding_actions_keep_upload_and_logout_semantics(self):
        from .models import User

        self.client.force_login(User.objects.create_user(username='onboarding-actions'))
        response = self.client.get(reverse('onboarding'))
        self.assertContains(response, '<form method="post" enctype="multipart/form-data">')
        self.assertContains(response, 'name="csrfmiddlewaretoken"')
        self.assertContains(response, 'type="file"')
        self.assertContains(
            response,
            '<div class="actions"><button type="submit">Save and continue</button>'
            f'<a class="button btn-secondary" href="{reverse("account_logout")}">Log out</a></div>',
            html=True, count=1,
        )
        self.assertEqual(self.client.get(reverse('account_logout')).status_code, 200)
        self.assertIn('_auth_user_id', self.client.session)

    def test_get_logout_does_not_end_session(self):
        from .models import User
        user = User.objects.create_user(username='ui-confirm-logout')
        self.client.force_login(user)
        response = self.client.get(reverse('account_logout'))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.wsgi_request.user.is_authenticated)
        self.assertIn('_auth_user_id', self.client.session)
        self.client.post(reverse('account_logout'))
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_workspace_navigation_active_state_and_public_variants(self):
        from types import SimpleNamespace
        from django.test import RequestFactory
        from .models import User
        user = User.objects.create_user(username='workspace-navigation')
        request = RequestFactory().get(reverse('account_settings'))
        request.user = user
        request.session = {}
        request.resolver_match = SimpleNamespace(url_name='account_settings')
        html = get_template('base_app.html').render({}, request)
        self.assertIn('id="workspace-navigation"', html)
        self.assertIn('aria-controls="workspace-navigation"', html)
        self.assertIn('aria-expanded="true"', html)
        self.assertIn('href="' + reverse('account_settings') + '" aria-current="page"', html)
        self.assertNotIn('Manage accounts', html)
        for name in ('allauth/layouts/base.html', '403.html', '404.html', '500.html',
                     'meetings/individual_signature_verification.html', 'meetings/qr_projector.html'):
            with self.subTest(template=name):
                department = SimpleNamespace(id=1, pk=1, name='Public display')
                context = {'status': 'invalid', 'meeting': None}
                if name.endswith('qr_projector.html'):
                    context = {'meeting': SimpleNamespace(id=1, title='Projector', department=department),
                               'qr_session': True, 'qr_image_b64': 'preview', 'signing_url': '/sign/'}
                html = get_template(name).render(context, request)
                self.assertNotIn('id="workspace-navigation"', html)
                self.assertNotIn('aria-label="Account"', html)
                if name.endswith('qr_projector.html'):
                    self.assertIn('width="280"', html)
                    self.assertIn('height="280"', html)
                    self.assertIn('id="signing-link"', html)

    def test_signing_fields_and_annotation_handler_remain_in_workspace(self):
        from types import SimpleNamespace
        from django.test import RequestFactory
        from .models import User
        request = RequestFactory().get('/')
        request.user = User(username='signer')
        request.session = {}
        department = SimpleNamespace(id=1, pk=1, name='Department')
        html = get_template('meetings/sign_document.html').render({
            'meeting': SimpleNamespace(id=1, title='Final document', department=department, minutes_content='Minutes'),
            'attendance': SimpleNamespace(status='Attended'),
            'qr_token': 'test-token', 'timestamp': '123', 'sig': 'test-signature',
        }, request)
        for fragment in ('name="token" value="test-token"', 'name="t" value="123"',
                         'name="sig" value="test-signature"', 'name="annotation"',
                         'id="char-counter"', 'id="btn-sign-submit"', 'oninput=',
                         'csrfmiddlewaretoken', 'method="post"'):
            self.assertIn(fragment, html)

    def test_dashboard_polish_preserves_native_preview_and_department_destination(self):
        from types import SimpleNamespace
        from django.test import RequestFactory
        request = RequestFactory().get('/')
        request.user = SimpleNamespace(is_authenticated=True, is_superuser=False, signature_validated=True)
        request.session = {}
        request.resolver_match = SimpleNamespace(url_name='central_dashboard')
        name = 'A long department name ' * 8 + '<Research & Development>'
        department = SimpleNamespace(pk=123, name=name)
        html = get_template('accounts/central_dashboard.html').render({
            'department_entries': [SimpleNamespace(department=department, role='Officer')],
        }, request)
        self.assertInHTML('<header class="vm-page-header"><h1>My Dashboard</h1></header>', html)
        self.assertIn('<details class="vm-signature-preview">', html)
        self.assertIn(f'href="{static("images/verimeet-favicon-32.png")}"', html)
        for classes in ('vm-brand vm-brand-dashboard', 'vm-brand'):
            self.assertInHTML(
                f'<a class="{classes}" href="{reverse("central_dashboard")}" aria-label="VeriMeet">'
                '<span class="vm-brand-art" aria-hidden="true"></span></a>', html, count=1,
            )
        self.assertIn('<summary>', html)
        self.assertIn('Your signature preview', html)
        preview_url = reverse('signature_preview')
        self.assertIn(f'data-signature-src="{preview_url}"', html)
        self.assertNotIn(f' src="{preview_url}"', html)
        self.assertIn(f'<noscript><a href="{preview_url}">View your saved signature</a></noscript>', html)
        self.assertIn('alt="Your saved signature"', html)
        self.assertIn('class="vm-department-entry" href="' + reverse('department_dashboard', args=[123]) + '"', html)
        self.assertIn('class="vm-department-role"', html)
        self.assertIn('&lt;Research &amp; Development&gt;', html)
        self.assertIn('class="vm-info-note"', html)
        self.assertIn("To accept an invitation, open the link provided by your team's Authorized Personnel.", html)
        self.assertLess(html.index('</section>'), html.index('<details class="vm-signature-preview">'))
        self.assertLess(html.index('</details>'), html.index('id="invitation-region"'))
        self.assertIn('data-invitation-fragment', html)
        self.assertIn('id="invitation-region"', html)
        self.assertIn('id="invitation-status"', html)
        self.assertNotIn('<details class="vm-signature-preview" open', html)

    def test_return_links_remain_anchors_with_original_account_destinations(self):
        from types import SimpleNamespace
        from django.test import RequestFactory
        from django.contrib.auth.models import AnonymousUser
        request = RequestFactory().get('/')
        request.user = AnonymousUser()
        request.session = {}
        html = get_template('accounts/account_settings.html').render({}, request)
        self.assertIn('href="' + reverse('central_dashboard') + '" class="vm-return"', html)
        self.assertIn('<span>Back to My Dashboard</span>', html)
        self.assertIn('href="' + reverse('account_email') + '">Manage email addresses and verification</a>', html)
