from allauth.account.adapter import DefaultAccountAdapter
from allauth.account.utils import get_next_redirect_url
from django.urls import reverse
from .invitations import pending_invitation, pending_invitation_url
from allauth.socialaccount.adapter import DefaultSocialAccountAdapter
from allauth.account.models import EmailAddress
from allauth.core.exceptions import ImmediateHttpResponse
from django.core.exceptions import ValidationError
from django.db import IntegrityError, OperationalError, transaction
from django.shortcuts import render

from .email_ownership import (
    canonical_email, establish_google_provenance, google_linked, google_proof, lock_owner, ownership, write_email,
)


class OnboardingSocialAdapter(DefaultSocialAccountAdapter):
    def can_authenticate_by_email(self, sociallogin, email):
        return False

    def _reject(self, request):
        raise ImmediateHttpResponse(render(request, 'socialaccount/authentication_error.html', status=400))

    def pre_social_login(self, request, sociallogin):
        if sociallogin.account.provider != 'google' or sociallogin.state.get('process') in ('connect', 'redirect'):
            self._reject(request)
        claims = [row for row in sociallogin.email_addresses if row.verified]
        try:
            address = canonical_email(claims[0].email) if len(claims) == 1 else None
        except ValidationError:
            address = None
        if sociallogin.is_existing:
            from .email_auth import ownership_write_conflict

            with transaction.atomic():
                user = lock_owner(sociallogin.user.pk)
                owned = ownership(user)
                try:
                    with transaction.atomic():
                        if (not address or (user.google_email_hold and (not owned or owned.email != address))
                                or not user.is_active or EmailAddress.objects.filter(
                            email=address,
                        ).exclude(user_id=user.pk).exists()):
                            raise ValidationError('Google address unavailable.')
                        provider = sociallogin.account
                        if (not owned or owned.email != address or not owned.verified
                                or user.google_email_blocked
                                or user.google_email_proof != google_proof(owned, provider.pk, provider.uid)):
                            owned = write_email(user, address, verified=True)
                            establish_google_provenance(user, owned, provider)
                except (ValidationError, IntegrityError, OperationalError) as exc:
                    if not isinstance(exc, ValidationError) and not ownership_write_conflict(exc):
                        raise
                    user.google_email_blocked = True
                    type(user).objects.filter(pk=user.pk).update(google_email_blocked=True)
                sociallogin.user = user
            if user.google_email_blocked:
                self._reject(request)
        elif not address or EmailAddress.objects.filter(email=address).exists():
            self._reject(request)
        else:
            sociallogin.user.email = address
            sociallogin.email_addresses = [EmailAddress(email=address, primary=True, verified=True)]
            sociallogin._verimeet_trusted_email = address

    def save_user(self, request, sociallogin, form=None):
        from .email_auth import ownership_write_conflict

        if form is not None or not getattr(sociallogin, '_verimeet_trusted_email', None):
            self._reject(request)
        sociallogin.user.username_confirmation_required = True
        try:
            with transaction.atomic():
                user = super().save_user(request, sociallogin, form)
                address = ownership(user)
                if not address or not address.verified or address.email != sociallogin._verimeet_trusted_email:
                    self._reject(request)
                establish_google_provenance(user, address, sociallogin.account)
                return user
        except (IntegrityError, OperationalError) as exc:
            if not ownership_write_conflict(exc):
                raise
            self._reject(request)


class InvitationAccountAdapter(DefaultAccountAdapter):
    def clean_email(self, email):
        return canonical_email(email) if email else email

    def unstash_verified_email(self, request):
        return None

    def set_password(self, user, password):
        user.set_password(password)
        user.save(update_fields=['password'])

    def confirm_email(self, request, email_address):
        with transaction.atomic():
            user = lock_owner(email_address.user_id)
            current = ownership(user)
            if (not current or current.pk != email_address.pk or current.verified
                    or not user.is_active or google_linked(user) or request.user.pk != user.pk
                    or request.user.get_session_auth_hash() != user.get_session_auth_hash()):
                return False
            return super().confirm_email(request, current)

    def render_mail(self, template_prefix, email, context, headers=None):
        from django.conf import settings
        from django.core.exceptions import ImproperlyConfigured
        from django.http.request import validate_host
        from urllib.parse import urlsplit
        import re
        import unicodedata
        from core.email_config import origin

        variables = {
            'account/email/email_confirmation_signup': 'activate_url',
            'account/email/email_confirmation': 'activate_url',
            'account/email/password_reset_key': 'password_reset_url',
            'account/email/unknown_account': 'signup_url',
            'account/email/account_already_exists': 'password_reset_url',
        }
        name = variables.get(template_prefix)
        if name is not None:
            canonical = getattr(settings, 'APPLICATION_ORIGIN', '')
            if canonical or getattr(settings, 'EMAIL_PRODUCTION', False):
                canonical = origin(canonical, getattr(settings, 'EMAIL_PRODUCTION', False))
            try:
                source = context[name]
                if (not isinstance(source, str) or not source
                        or any(c.isspace() or unicodedata.category(c).startswith('C') for c in source)
                        or '#' in source or "\\" in source
                        or re.search(r'%(?![0-9a-fA-F]{2})', source)
                        or re.search(r'%(?:0[0-9a-f]|1[0-9a-f]|7f)', source, re.I)):
                    raise ValueError
                parts = urlsplit(source)
                # Reuse strict authority validation, allowing HTTP source links even
                # when production rewrites them to canonical HTTPS.
                origin(parts.scheme + '://' + parts.netloc)
                if parts.port is not None and not 1 <= parts.port <= 65535:
                    raise ValueError
                trusted = [host for host in settings.ALLOWED_HOSTS if host != '*']
                if canonical:
                    trusted.append(urlsplit(canonical).hostname)
                if not validate_host(parts.hostname.lower(), trusted):
                    raise ValueError
                if canonical:
                    # Slice the original suffix to preserve even empty query markers,
                    # escaping and token bytes; never parse/re-encode the query.
                    authority = re.match(r'https?://[^/?#]+', source, re.I)
                    if authority is None:
                        raise ValueError
                    context = dict(context)
                    context[name] = canonical + source[authority.end():]
            except (KeyError, ValueError, TypeError, ImproperlyConfigured):
                raise ImproperlyConfigured('Invalid application URL in supported account email.') from None
        return super().render_mail(template_prefix, email, context, headers=headers)

    def send_confirmation_mail(self, request, emailconfirmation, signup):
        from .verification_delivery import enqueue
        enqueue(emailconfirmation.email_address, signup=signup)

    def post_login(self, request, user, **kwargs):
        destination = pending_invitation_url(request)
        # Allauth carries explicit next through password login, signup and OAuth state.
        target = kwargs.get('redirect_url') or get_next_redirect_url(request)
        if destination and target == destination:
            request.session['invite_verification_intent'] = [request.session['pending_invite_token'], user.pk]
        else:
            request.session.pop('invite_verification_intent', None)
        return super().post_login(request, user, **kwargs)

    def get_email_verification_redirect_url(self, email_address):
        from .email_ownership import verified_owner
        invitation = pending_invitation(self.request)
        intent = self.request.session.get('invite_verification_intent')
        if (invitation and email_address
                and self.request.user.is_authenticated
                and self.request.user.pk == email_address.user_id
                and intent == [invitation.token, email_address.user_id]
                and email_address.email == self.request.user.email
                and verified_owner(self.request.user, invitation.email)):
            return reverse('accept_invitation', args=[invitation.token])
        return super().get_email_verification_redirect_url(email_address)
