"""Invitation continuation uses only server-generated local destinations."""
from django.urls import reverse
from .models import Invitation


DISCOVERY_LIMIT = 20


def recipient_invitations(user, *, token=None):
    """Bounded, deterministic discovery; a token only narrows verified ownership."""
    from .email_ownership import verified_owner
    if not user.is_authenticated or not verified_owner(user):
        return Invitation.objects.none()
    return _open_invitations(user.email, token=token)


def _open_invitations(email, *, token=None):
    from django.utils import timezone

    invitations = Invitation.objects.filter(
        recipient_key=email, accepted=False, expires_at__gt=timezone.now(),
        department__is_active=True).select_related('department').order_by('-created_at', '-pk')
    if token is not None:
        invitations = invitations.filter(token=token)
    return invitations[:DISCOVERY_LIMIT]


def dashboard_invitations(request):
    """Include an eligible continuation beyond the first page without changing session intent."""
    user = request.user
    verified = getattr(request, 'central_dashboard_owner', None)
    if (request.method == 'GET' and verified and verified[0] is user
            and verified[1:] == (user.email, user.session_version)):
        # Consume the proof on this read path only. Mutations and fragments
        # retain recipient_invitations()'s independent ownership check.
        del request.central_dashboard_owner
        lookup = lambda **kwargs: _open_invitations(user.email, **kwargs)
    else:
        lookup = lambda **kwargs: recipient_invitations(user, **kwargs)
    invitations = list(lookup())
    token = request.session.get('pending_invite_token')
    if (isinstance(token, str) and 0 < len(token) <= 64
            and all(invitation.token != token for invitation in invitations)):
        continuation = next(iter(lookup(token=token)), None)
        if continuation:
            invitations.append(continuation)
    return invitations


def clear_pending_invitation(request):
    request.session.pop('pending_invite_token', None)
    request.session.pop('invite_verification_intent', None)


def pending_invitation(request):
    token = request.session.get('pending_invite_token')
    if not isinstance(token, str) or not token or len(token) > 64:
        clear_pending_invitation(request)
        return None
    invitation = Invitation.objects.filter(token=token, accepted=False, department__is_active=True).first()
    if invitation and invitation.is_valid():
        return invitation
    clear_pending_invitation(request)
    return None


def pending_invitation_url(request):
    invitation = pending_invitation(request)
    if invitation:
        return reverse('accept_invitation', args=[invitation.token])
    return None
