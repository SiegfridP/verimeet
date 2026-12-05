from allauth.account import app_settings
from allauth.account.forms import ResetPasswordForm, SignupForm
from allauth.account.internal.flows import signup
from allauth.account.models import EmailAddress
from allauth.account.views import ConfirmEmailView, PasswordResetFromKeyView, SignupView
from allauth.core.exceptions import ImmediateHttpResponse
from django.core.exceptions import ValidationError
from django.db import IntegrityError, OperationalError, transaction
from django.http import HttpResponseForbidden
from django.shortcuts import redirect
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters

from .email_ownership import canonical_email, lock_owner, verified_owner
from .models import User


def ownership_write_conflict(exc):
    if isinstance(exc, OperationalError):
        from sqlite3 import SQLITE_BUSY, SQLITE_LOCKED
        cause = getattr(exc, '__cause__', None)
        code = getattr(cause, 'sqlite_errorcode', None)
        return (code is not None and (code & 255) in (SQLITE_BUSY, SQLITE_LOCKED)) or str(exc).startswith(
            ('database is locked', 'database table is locked', 'database schema is locked'),
        )
    message = str(exc).lower()
    return any(indicator in message for indicator in (
        'verimeet_unique_email_owner', 'verimeet_one_email_per_user',
        'unique_verified_email', 'account_emailaddress.email', 'account_emailaddress.user_id',
        'accounts_user.username', 'accounts_user_username_key',
        'socialaccount_socialaccount_provider_uid',
    ))


class OwnershipSignupForm(SignupForm):
    def clean_email(self):
        email = self.cleaned_data['email']
        return self.validate_unique_email(canonical_email(email)) if email else email


class OwnershipSignupView(SignupView):
    form_class = OwnershipSignupForm

    def form_valid(self, form):
        try:
            with transaction.atomic():
                self.user, response = form.try_save(self.request)
                if response:
                    return response
                User.objects.filter(pk=self.user.pk).update(email_reserved_at=timezone.now())
                try:
                    return signup.complete_signup(
                        self.request, user=self.user, redirect_url=self.get_success_url(),
                        email_verification=app_settings.EmailVerificationMethod.MANDATORY,
                        by_passkey=form.by_passkey,
                    )
                except ImmediateHttpResponse as exc:
                    return exc.response
        except (IntegrityError, OperationalError) as exc:
            if not ownership_write_conflict(exc):
                raise
            form.add_error(None, 'Registration could not be completed. Check your details and try again.')
            return self.form_invalid(form)


class VerifiedResetForm(ResetPasswordForm):
    def clean_email(self):
        email = canonical_email(self.cleaned_data['email'])
        rows = EmailAddress.objects.filter(email=email, verified=True, primary=True).select_related('user')
        self.users = [row.user for row in rows if verified_owner(row.user, email)]
        return email


class OwnershipConfirmView(ConfirmEmailView):
    def logout_other_user(self, confirmation):
        # Opening a link must not change the visitor's authenticated identity.
        pass

    def post(self, *args, **kwargs):
        confirmation = self.get_object()
        if self.request.user.pk != confirmation.email_address.user_id:
            return HttpResponseForbidden('Sign in to the account that requested verification.')
        return super().post(*args, **kwargs)


@method_decorator(never_cache, name='dispatch')
@method_decorator(sensitive_post_parameters('password1', 'password2'), name='dispatch')
class OwnershipResetView(PasswordResetFromKeyView):
    def form_valid(self, form):
        with transaction.atomic():
            user = lock_owner(self.reset_user.pk)
            if not app_settings.PASSWORD_RESET_TOKEN_GENERATOR().check_token(user, self.key):
                return redirect('account_reset_password')
            # Re-bind the form to the locked, current user before writing the password.
            form.user = self.reset_user = user
            return super().form_valid(form)
