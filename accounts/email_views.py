from allauth.account.models import EmailAddress
from allauth.core.internal.ratelimit import consume
from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import IntegrityError, OperationalError, transaction
from django.http import HttpResponse, HttpResponseForbidden
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_http_methods

from .email_auth import ownership_write_conflict
from .email_challenges import consume_challenge, queue_challenge, resolve_token
from .email_ownership import canonical_email, google_linked, lock_owner, mirror_inconsistent, ownership, recoverable
from .invitations import pending_invitation_url


class AddressForm(forms.Form):
    email = forms.EmailField(label='Email address')

    def clean_email(self):
        return canonical_email(self.cleaned_data['email'])


class ReplacementForm(AddressForm):
    password = forms.CharField(label='Current password', widget=forms.PasswordInput, strip=False)


def limited(request, action, key=''):
    config = {
        'resend': '5/15m/ip,1/30s/key',
        'replace': '8/15m/ip,5/15m/key',
        'recover': '8/15m/ip,3/30m/key',
        'confirm': '15/15m/ip',
    }
    return consume(request, action=action, config=config, key=key) is None


@never_cache
@login_required
@sensitive_post_parameters('password')
@require_http_methods(['GET', 'POST'])
def email_settings(request):
    user = request.user
    google = google_linked(user)
    address = ownership(user)
    form = ReplacementForm()
    if request.method == 'POST':
        action = request.POST.get('action')
        if google or action not in ('resend', 'replace'):
            return HttpResponseForbidden('This email operation is unavailable.')
        if limited(request, action, str(user.pk)):
            return HttpResponse('Try again later.', status=429)
        if action == 'resend':
            from .verification_delivery import enqueue
            if address and not address.verified:
                enqueue(address)
            messages.info(request, 'If verification is needed, a message has been requested.')
            return redirect('account_email')
        form = ReplacementForm(request.POST)
        if form.is_valid():
            with transaction.atomic():
                user = lock_owner(user.pk)
                current = ownership(user)
                if (not user.is_active or google_linked(user) or mirror_inconsistent(user, current)
                        or user.get_session_auth_hash() != request.user.get_session_auth_hash()
                        or not user.check_password(form.cleaned_data['password'])):
                    form.add_error(None, 'Email change could not be authorized.')
                elif current and current.email == form.cleaned_data['email']:
                    form.add_error('email', 'Enter a different email address.')
                else:
                    queue_challenge(user, current, 'replace', form.cleaned_data['email'])
                    messages.info(request, 'Check the new address for a confirmation link.')
                    return redirect('account_email')
    return render(request, 'account/email.html', {
        'address': address, 'google_managed': google, 'form': form,
        'email_inconsistent': mirror_inconsistent(user, address),
        'google_email_blocked': user.google_email_blocked,
        'email_continue': pending_invitation_url(request) or reverse('account_email'),
    })


@never_cache
@require_http_methods(['GET', 'POST'])
def recover_reservation(request):
    form = AddressForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        email = form.cleaned_data['email']
        if not limited(request, 'recover', email):
            row = EmailAddress.objects.filter(email=email, verified=False).first()
            if row:
                with transaction.atomic():
                    user = lock_owner(row.user_id)
                    current = ownership(user)
                    if current and current.pk == row.pk and recoverable(user, current):
                        queue_challenge(user, current, 'recover', email)
        messages.info(request, 'If this address is eligible, a confirmation link will be sent.')
        return redirect('email_reservation_recovery')
    return render(request, 'account/email_ownership_action.html', {'form': form, 'recovery': True})


@never_cache
@require_http_methods(['GET', 'POST'])
def confirm_challenge(request, token):
    challenge = resolve_token(token)
    if request.method == 'POST':
        success = False
        if challenge and not limited(request, 'confirm'):
            try:
                success = consume_challenge(challenge, request.user)
            except (IntegrityError, OperationalError) as exc:
                if not ownership_write_conflict(exc):
                    raise
        if success:
            messages.success(request, 'Email ownership updated.')
            if challenge.purpose == 'replace':
                destination = request.session.get('pending_invite_token')
                from django.contrib.auth import update_session_auth_hash
                from .models import User
                update_session_auth_hash(request, User.objects.get(pk=request.user.pk))
                if destination:
                    next_url = pending_invitation_url(request)
                    if next_url:
                        return redirect(next_url)
                return redirect('home')
            return redirect('account_signup')
        messages.error(request, 'This email request could not be completed.')
        return redirect('email_reservation_recovery' if challenge and challenge.purpose == 'recover' else 'account_email')
    response = render(request, 'account/email_ownership_action.html', {'challenge': challenge})
    response['Referrer-Policy'] = 'strict-origin'
    return response


def disabled_social_operation(request):
    return HttpResponseForbidden('Manual Google account changes are unavailable.')
