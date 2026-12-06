import base64
import datetime
import hmac
import io
import time
from urllib.parse import urlencode
import segno
from django.shortcuts import render, get_object_or_404, redirect
from django.urls import reverse
from django.core.exceptions import ValidationError
from django.contrib.auth.decorators import login_required
from django.views.decorators.cache import never_cache
from django.http import HttpResponseForbidden, HttpResponse, HttpResponseBadRequest, HttpResponseNotAllowed
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from core.display_time import format_pht_datetime
from django.contrib import messages
from django.db import transaction, IntegrityError
from django.core.paginator import Paginator
from .models import Meeting, Attendance, AuditLog, QRSession, QRUsage, VerificationQR
from .workflow import (ATTESTATION, ATTESTATION_TEXT, DOCUMENT, LEGACY, can_sign,
                       workflow_write)
from .crypto import document_signing_payload, verify_meeting_signature
from .attendance_integrity import lock_mutable_meetings
from .crypto import (
    generate_hmac_qr_token,
    generate_qr_session_token,
    sign_document_data,
    verify_document_signature,
    generate_verification_token,
    hash_verification_token,
    encrypt_verification_token,
    decrypt_verification_token,
)
from .forms import (
    MeetingEditForm,
    SignMeetingForm,
    MAX_ANNOTATION_LENGTH,
)
from accounts.models import Membership, Department, User
from accounts.dashboard_context import workflow_redirect, workflow_url
from accounts.views import is_global_admin, has_membership, department_scope, active_department_for_user

def user_in_department(user, meeting):
    if not user.is_authenticated:
        return False
    if is_global_admin(user):
        return True
    return has_membership(user, meeting.department)

@login_required
def authorized_personnel_dashboard(request):
    """Legacy compatibility route: redirects Authorized Personnel to canonical department dashboard."""
    dept_id = request.GET.get('dept_id')
    if dept_id:
        try:
            department = department_scope(request.user, 'AP').get(pk=dept_id)
        except (Department.DoesNotExist, ValueError):
            return HttpResponseForbidden('Team not found')
    elif request.user.department:
        department = request.user.department
    else:
        # Look for first AP membership
        ap_mem = Membership.objects.filter(user=request.user, role='AP').first()
        if ap_mem:
            department = ap_mem.department
        else:
            return HttpResponseForbidden('Authorized Personnel access required')

    if not is_global_admin(request.user) and not has_membership(request.user, department, role='AP'):
        return HttpResponseForbidden('Authorized Personnel access required')

    return redirect('department_dashboard', dept_id=department.id)

@login_required
def officer_dashboard(request):
    """Officer dashboard compatibility route: redirects Officers to canonical department dashboard."""
    dept_id = request.GET.get('dept_id')
    if dept_id:
        try:
            department = department_scope(request.user).get(pk=dept_id)
            if not is_global_admin(request.user) and not has_membership(request.user, department):
                return HttpResponseForbidden('No membership in this team')
            return redirect('department_dashboard', dept_id=department.id)
        except (Department.DoesNotExist, ValueError):
            return HttpResponseForbidden('Team not found')

    if is_global_admin(request.user):
        return redirect('admin_dashboard')
    department = active_department_for_user(request.user)
    if department:
        return redirect('department_dashboard', dept_id=department.pk)

    return redirect('waiting_room')

# Compatibility alias
student_dashboard = officer_dashboard

def _finalize_meeting_internal(request, meeting_id):
    """
    Shared implementation for finalizing/locking a Draft meeting to 'Finished'.
    Enforces server-side authorization (Global Admin or AP of meeting's department),
    POST method requirement (rejects GET), Draft status integrity, atomic transition
    with row-level locking against concurrent requests, and audit logging.
    """
    # Method check first: Finalization MUST be submitted via POST.
    # GET requests must never finalize or lock a meeting.
    if request.method != 'POST':
        return HttpResponseNotAllowed(['POST'], "Finalization requires a POST request.")

    with transaction.atomic():
        from .roster import lock_departments
        department_id = get_object_or_404(Meeting, pk=meeting_id).department_id
        lock_departments([department_id])
        # Lock the row to prevent concurrent finalization of the same meeting.
        meeting = get_object_or_404(Meeting.objects.select_for_update(), id=meeting_id)
        if meeting.department_id != department_id:
            return HttpResponseBadRequest('Meeting team changed. Retry finalization.')
        department = meeting.department

        if not department.is_active:
            return HttpResponseForbidden('An active team is required.')

        # Server-side authorization check: Global Admin or AP of the department.
        actor = get_object_or_404(User, pk=request.user.pk)
        if not actor.is_active or (not is_global_admin(actor) and not has_membership(actor, department, role='AP')):
            return HttpResponseForbidden("You are not authorized to finalize meetings for this team.")

        # Integrity check: Meeting must be currently in Draft status.
        # Finished or Archived cannot be finalized again.
        if meeting.status != 'Draft':
            return HttpResponseForbidden("Only Draft meetings can be finalized.")

        from .workflow import DOCUMENT, MINIMUM_ATTENDANCE, global_admin_conflicts, workflow_write
        if meeting.workflow_version == DOCUMENT:
            from .roster import validate_entries
            try:
                validate_entries(meeting.draft_roster, version=DOCUMENT)
            except ValidationError:
                return HttpResponseBadRequest('Document roster or attendance validation failed.')
            if not meeting.attendees.exists():
                return HttpResponseBadRequest(MINIMUM_ATTENDANCE)
        if global_admin_conflicts(meeting, lock=True):
            return HttpResponseBadRequest(
                'Global Admin accounts cannot be included in the finalized roster or attendees. '
                'This draft cannot be finalized.'
            )
        meeting.status = 'Finished'
        try:
            with transaction.atomic(), workflow_write():
                meeting.save(update_fields=['status', 'updated_at'])
        except ValidationError:
            return HttpResponseBadRequest('Document roster or attendance validation failed.')

        AuditLog.objects.create(
            department=department,
            meeting=meeting,
            user=request.user,
            event_type='meeting.finalized', target_type='meeting', target_id=str(meeting.pk), metadata={'previous_status': 'Draft', 'new_status': 'Finished',
                'workflow_version': meeting.workflow_version, 'roster_version': meeting.workflow_version,
                'required_count': meeting.attendees.count()},
            action="Finalized document for signing"
        )

    messages.success(request, f"Meeting '{meeting.title}' has been finalized and is open for signing.")
    return workflow_redirect(request, 'department_dashboard', dept_id=department.id)


@login_required
def lock_meeting(request, meeting_id):
    """
    Compatibility endpoint for locking/finalizing a meeting.
    Delegates to the shared finalization implementation to enforce identical authorization,
    method restrictions (POST only), Draft-status check, and audit logging.
    """
    return _finalize_meeting_internal(request, meeting_id)

def _generate_qr_png_b64(url: str, scale: int = 6) -> str:
    """Return a base64-encoded PNG of a real, scannable QR code for the given URL.

    Uses the ``segno`` library which produces ISO/IEC 18004-compliant QR codes.
    The returned string is suitable for use as an ``<img src="data:image/png;base64,…">``
    attribute without any further encoding.

    ``scale`` controls module size in pixels (default 6 → each module is 6×6 px).
    """
    qr = segno.make(url, error='m')
    buf = io.BytesIO()
    qr.save(buf, kind='png', scale=scale)
    return base64.b64encode(buf.getvalue()).decode('ascii')


@login_required
@transaction.atomic
def projector_qr_view(request, meeting_id):
    """Displays the QR code for the projector."""
    if request.method not in ('GET', 'POST'):
        return HttpResponseNotAllowed(['GET', 'POST'])
    meeting = get_object_or_404(Meeting, id=meeting_id)
    can_access = is_global_admin(request.user) or has_membership(request.user, meeting.department, role='AP')
    if not can_access or meeting.status != 'Finished':
        return HttpResponseForbidden()

    if request.method == 'POST':
        lock_mutable_meetings([meeting.pk])
    meeting.refresh_from_db(fields=['status'])
    if meeting.status != 'Finished':
        return HttpResponseForbidden()

    if request.method == 'POST' and meeting.workflow_version != LEGACY:
        return HttpResponseForbidden('Use your personal Signing QR for this document.')
    # Reuse or create active signing QR session under the Meeting guard.
    qr_session = QRSession.objects.filter(
        meeting=meeting,
        purpose=QRSession.PURPOSE_SIGNING,
        scope=QRSession.SHARED,
        is_revoked=False,
        expires_at__gt=timezone.now()
    ).first()

    if not qr_session and request.method == 'POST':
        token = generate_qr_session_token()
        expires_at = timezone.now() + datetime.timedelta(seconds=3600)
        qr_session = QRSession.objects.create(
            meeting=meeting,
            purpose=QRSession.PURPOSE_SIGNING,
            token=token,
            created_by=request.user,
            expires_at=expires_at,
        )
        AuditLog.objects.create(
            department=meeting.department,
            meeting=meeting,
            user=request.user,
            event_type='qr.generated', target_type='qr_session', target_id=str(qr_session.pk), metadata={'qr_session_id': qr_session.pk, 'purpose': qr_session.purpose, 'expires_at': qr_session.expires_at.isoformat()},
            action="Generated Signing QR code"
        )

    signing_url = (request.build_absolute_uri(reverse('sign_meeting', args=[meeting.id])) + f"?token={qr_session.token}"
                   if qr_session else None)
    qr_image_b64 = _generate_qr_png_b64(signing_url, scale=8) if signing_url else None

    return render(request, 'meetings/qr_projector.html', {
        'meeting': meeting,
        'qr_session': qr_session,
        'signing_url': signing_url,
        'qr_image_b64': qr_image_b64,
    })


def retired_attendance_workflow(request, *args, **kwargs):
    return HttpResponse('Attendance recording has been retired.', status=410)


generate_attendance_qr = retired_attendance_workflow
scan_attendance_qr = retired_attendance_workflow
update_attendance_status = retired_attendance_workflow


@login_required
@transaction.atomic
def generate_signing_qr(request, meeting_id):
    """
    Authorized Personnel generates a Signing QR code for an eligible Finished meeting.
    Draft and Archived meetings cannot have Signing QR codes.
    """
    if request.method != 'POST':
        return HttpResponseNotAllowed(['POST'])
    meeting = get_object_or_404(Meeting, id=meeting_id)
    can_access = is_global_admin(request.user) or has_membership(request.user, meeting.department, role='AP')
    if not can_access:
        return HttpResponseForbidden("You are not authorized to generate QR codes for this team.")

    if meeting.status != 'Finished':
        return HttpResponseForbidden("Signing QR codes can only be generated for Finished meetings.")

    lock_mutable_meetings([meeting.pk])
    meeting.refresh_from_db(fields=['status'])
    if meeting.status != 'Finished':
        return HttpResponseForbidden("Signing QR codes can only be generated for Finished meetings.")

    if meeting.workflow_version != LEGACY:
        return HttpResponseForbidden('Use your personal Signing QR for this document.')
    token = generate_qr_session_token()
    expires_at = timezone.now() + datetime.timedelta(seconds=3600)
    qr_session = QRSession.objects.create(
        meeting=meeting,
        purpose=QRSession.PURPOSE_SIGNING,
        token=token,
        created_by=request.user,
        expires_at=expires_at,
    )

    AuditLog.objects.create(
        department=meeting.department,
        meeting=meeting,
        user=request.user,
        event_type='qr.generated', target_type='qr_session', target_id=str(qr_session.pk), metadata={'qr_session_id': qr_session.pk, 'purpose': qr_session.purpose, 'expires_at': qr_session.expires_at.isoformat()},
        action="Generated Signing QR code"
    )

    messages.success(request, "Signing QR code generated successfully.")
    return workflow_redirect(request, 'view_qr_session', meeting_id=meeting.id, session_id=qr_session.id)


def personal_signing_eligible(user, meeting, attendance):
    return (user.is_active and not is_global_admin(user) and bool(user.private_key)
            and meeting.department.is_active and Membership.objects.filter(
                user=user, department_id=meeting.department_id, role__in=('O', 'AP')).exists()
            and can_sign(user, meeting, attendance))


@never_cache
@login_required
def generate_personal_signing_qr(request, meeting_id):
    if request.method != 'POST':
        return HttpResponseNotAllowed(['POST'])
    from .roster import lock_departments
    from accounts.signature_guards import _lock_user_row

    initial = get_object_or_404(Meeting, pk=meeting_id)
    if not personal_signing_eligible(request.user, initial, initial.attendees.filter(user=request.user).first()):
        return HttpResponseForbidden('Personal signing is unavailable for this document.')
    with transaction.atomic():
        lock_departments([initial.department_id])
        lock_mutable_meetings([initial.pk])
        meeting = get_object_or_404(Meeting, pk=initial.pk)
        if meeting.department_id != initial.department_id or meeting.status != 'Finished':
            return HttpResponseForbidden('Personal signing is unavailable for this document.')
        _lock_user_row(request.user.pk)
        signer = get_object_or_404(User, pk=request.user.pk)
        session = QRSession.objects.select_for_update().filter(
            meeting=meeting, created_by=signer, scope=QRSession.PERSONAL,
            purpose=QRSession.PURPOSE_SIGNING, is_revoked=False, expires_at__gt=timezone.now(),
        ).first()
        attendance = meeting.attendees.select_for_update().filter(user=signer).first()
        if not personal_signing_eligible(signer, meeting, attendance):
            return HttpResponseForbidden('Personal signing is unavailable for this document.')
        if session is None or session.is_expired:
            session = QRSession.objects.create(
                meeting=meeting, created_by=signer, scope=QRSession.PERSONAL,
                purpose=QRSession.PURPOSE_SIGNING, token=generate_qr_session_token(),
                expires_at=timezone.now() + datetime.timedelta(hours=1),
            )
            AuditLog.objects.create(
                department=meeting.department, meeting=meeting, user=signer,
                event_type='qr.generated', target_type='qr_session', target_id=str(session.pk),
                metadata={'qr_session_id': session.pk, 'purpose': session.purpose,
                          'expires_at': session.expires_at.isoformat()},
                action='Generated personal Signing QR code',
            )
    return redirect(workflow_url(request, 'view_personal_signing_qr', args=[meeting.pk, session.pk]))


@never_cache
@login_required
def view_qr_session(request, meeting_id, session_id, *, personal=False):
    if request.method not in ('GET', 'HEAD'):
        return HttpResponseNotAllowed(['GET', 'HEAD'])
    meeting = get_object_or_404(Meeting, id=meeting_id)
    if personal:
        qr_session = get_object_or_404(QRSession, id=session_id, meeting=meeting,
                                       scope=QRSession.PERSONAL, created_by=request.user)
        if not qr_session.is_active or not personal_signing_eligible(
                request.user, meeting, meeting.attendees.filter(user=request.user).first()):
            return HttpResponse('This personal Signing QR is unavailable. Return to your dashboard.', status=410)
    elif not (is_global_admin(request.user) or has_membership(request.user, meeting.department, role='AP')):
        return HttpResponseForbidden("You are not authorized to view QR sessions for this team.")
    else:
        qr_session = get_object_or_404(QRSession, id=session_id, meeting=meeting, scope=QRSession.SHARED)
    if (qr_session.purpose != QRSession.PURPOSE_SIGNING
            or meeting.status != 'Finished' or not qr_session.is_active):
        return HttpResponse('This QR session is closed.', status=410)
    scan_path = workflow_url(request, 'sign_meeting', args=[meeting.id])
    separator = '&' if '?' in scan_path else '?'
    scan_url = request.build_absolute_uri(scan_path + separator + urlencode({'token': qr_session.token}))
    purpose_display = 'Personal Signing' if personal else 'Digital Signing'

    qr_image_b64 = _generate_qr_png_b64(scan_url, scale=6)

    response = render(request, 'meetings/qr_display.html', {
        'meeting': meeting,
        'qr_session': qr_session,
        'scan_url': scan_url,
        'purpose_display': purpose_display,
        'qr_image_b64': qr_image_b64,
        'personal': personal,
    })
    response['Referrer-Policy'] = 'strict-origin'
    return response


@login_required
@transaction.atomic
def revoke_qr_session(request, meeting_id, session_id, *, personal=False):
    """
    AP view to revoke an active QR session immediately.
    """
    if request.method != 'POST':
        return HttpResponseNotAllowed(['POST'], "Revoking a QR session requires a POST request.")

    from accounts.signature_guards import _lock_user_row
    from .roster import lock_departments

    initial = get_object_or_404(Meeting, id=meeting_id)
    # Take the signing locks before the session. Revocation and its audit row
    # need foreign-key locks on these parent rows at commit.
    lock_departments([initial.department_id])
    meeting = get_object_or_404(Meeting.objects.select_for_update(no_key=True),
                                id=meeting_id, department_id=initial.department_id)
    can_access = is_global_admin(request.user) or has_membership(request.user, meeting.department, role='AP')
    if not personal and not can_access:
        return HttpResponseForbidden("You are not authorized to revoke QR sessions for this team.")

    _lock_user_row(request.user.pk)
    scope = {'scope': QRSession.PERSONAL, 'created_by': request.user} if personal else {'scope': QRSession.SHARED}
    qr_session = get_object_or_404(QRSession.objects.select_for_update(), id=session_id, meeting=meeting, **scope)

    if qr_session.purpose != QRSession.PURPOSE_SIGNING:
        return retired_attendance_workflow(request)

    if not qr_session.is_revoked:
        qr_session.is_revoked = True
        qr_session.revoked_at = timezone.now()
        qr_session.revoked_by = request.user
        qr_session.save(update_fields=['is_revoked', 'revoked_at', 'revoked_by'])

        AuditLog.objects.create(
            department=meeting.department,
            meeting=meeting,
            user=request.user,
            event_type='qr.revoked', target_type='qr_session', target_id=str(qr_session.pk), metadata={'qr_session_id': qr_session.pk, 'purpose': qr_session.purpose},
            action=f"Revoked {qr_session.get_purpose_display()} QR code"
        )
        messages.success(request, f"{qr_session.get_purpose_display()} QR code has been revoked.")

    if personal:
        return redirect(workflow_url(request, 'department_dashboard', kwargs={'dept_id': meeting.department_id}))
    return workflow_redirect(request, 'view_qr_session', meeting_id=meeting.id, session_id=qr_session.id)


@never_cache
@login_required
def sign_meeting(request, meeting_id):
    """Officer view to annotate and sign."""
    if request.method not in ('GET', 'HEAD', 'POST'):
        return HttpResponseNotAllowed(['GET', 'HEAD', 'POST'])
    meeting = get_object_or_404(Meeting, id=meeting_id)
    if not user_in_department(request.user, meeting) or meeting.status != 'Finished':
        return HttpResponseForbidden()

    # 1. Verify the QR session token or HMAC token from the URL to ensure they scanned the QR
    qr_token = request.GET.get('token') or request.POST.get('token')
    timestamp = request.GET.get('t') or request.POST.get('t')
    received_sig = request.GET.get('sig') or request.POST.get('sig')

    qr_session = None

    if qr_token:
        qr_session = QRSession.objects.filter(token=qr_token, meeting=meeting).first()
        if not qr_session:
            return HttpResponseForbidden("Invalid QR code.")
        if qr_session.scope == QRSession.PERSONAL and qr_session.created_by_id != request.user.pk:
            return HttpResponseForbidden('Sign in as the attendee who opened this personal Signing QR.')
        if qr_session.purpose != QRSession.PURPOSE_SIGNING:
            return HttpResponseForbidden("Attendance QR tokens cannot be used for signing.")
        if qr_session.is_revoked:
            return HttpResponseForbidden("This QR code has been revoked.")
        if qr_session.is_expired:
            return HttpResponseForbidden("This QR code has expired.")
    elif meeting.workflow_version == LEGACY and timestamp and received_sig:
        purpose_param = request.GET.get('purpose') or request.POST.get('purpose')
        if purpose_param == 'attendance':
            return HttpResponseForbidden("Attendance QR tokens cannot be used for signing.")

        try:
            ts = int(timestamp)
            now = int(time.time())
            token_age = now - ts
            if token_age < 0 or token_age > 3600:
                return HttpResponseForbidden("Invalid or expired QR code.")

            expected_sig = generate_hmac_qr_token(meeting_id, timestamp)
            expected_sig_signing = generate_hmac_qr_token(meeting_id, timestamp, purpose='signing')
            if not (hmac.compare_digest(expected_sig, received_sig) or hmac.compare_digest(expected_sig_signing, received_sig)):
                return HttpResponseForbidden("Invalid or expired QR code.")
        except (ValueError, TypeError):
            return HttpResponseForbidden("Invalid or expired QR code.")
    else:
        return HttpResponseForbidden("Missing security token.")

    # 2. Verify Officer is an assigned eligible signer for this meeting
    try:
        attendance = Attendance.objects.get(meeting=meeting, user=request.user)
    except Attendance.DoesNotExist:
        return HttpResponseForbidden("You are not an assigned eligible signer for this meeting.")

    if attendance.has_signed:
        return HttpResponseForbidden("You have already signed this document.")

    # Check the legacy attendance gate or the redesigned frozen roster.
    personal = qr_session and qr_session.scope == QRSession.PERSONAL
    eligible = personal_signing_eligible if personal else can_sign
    if not eligible(request.user, meeting, attendance):
        if meeting.workflow_version == LEGACY and not is_global_admin(request.user):
            return HttpResponseForbidden('Your attendance must be recorded as Attended or Late before you can sign.')
        return HttpResponseForbidden('You are not eligible to sign this document.')

    if request.method == 'POST':
        if meeting.workflow_version == DOCUMENT and request.POST.get('acknowledge') != 'yes':
            return HttpResponseBadRequest('Confirm the signing acknowledgment before submitting.')
        annotation = request.POST.get('annotation', '')
        if len(annotation) > MAX_ANNOTATION_LENGTH:
            return HttpResponseBadRequest(
                f"Annotation exceeds maximum allowed length of {MAX_ANNOTATION_LENGTH} characters."
            )

        if not request.user.private_key:
            return HttpResponseBadRequest("Digital signature key is unavailable. Please contact your administrator.")

        # Atomically persist the signature and audit record only if still unsigned and eligible.
        # This conditional update guarantees that concurrent requests or revoked attendance status cannot succeed.
        from .roster import lock_departments
        department_id = meeting.department_id
        with transaction.atomic():
            lock_departments([department_id])
            lock_mutable_meetings([meeting.pk])
            from accounts.signature_guards import _lock_user_row
            _lock_user_row(request.user.pk)
            signer = User.objects.select_for_update().get(pk=request.user.pk)
            meeting.refresh_from_db()
            if (meeting.department_id != department_id or not signer.is_active
                    or not user_in_department(signer, meeting) or meeting.status != 'Finished'):
                return HttpResponseForbidden('Signing is no longer available.')
            if qr_session:
                # Acquire authorization after the Meeting guard and before Attendance.
                qr_session = QRSession.objects.select_for_update().filter(
                    pk=qr_session.pk, token=qr_token, meeting=meeting
                ).first()
                if not qr_session:
                    return HttpResponseForbidden("Invalid QR code.")
                if (qr_session.scope != (QRSession.PERSONAL if personal else QRSession.SHARED)
                        or (personal and qr_session.created_by_id != signer.pk)):
                    return HttpResponseForbidden('Invalid QR code.')
                if qr_session.purpose != QRSession.PURPOSE_SIGNING:
                    return HttpResponseForbidden("Attendance QR tokens cannot be used for signing.")
                if qr_session.is_revoked:
                    return HttpResponseForbidden("This QR code has been revoked.")
                if qr_session.is_expired:
                    return HttpResponseForbidden("This QR code has expired.")
            else:
                # The HMAC was authenticated above; recheck its age after waiting.
                token_age = int(time.time()) - ts
                if token_age < 0 or token_age > 3600:
                    return HttpResponseForbidden("Invalid or expired QR code.")
            attendance = Attendance.objects.select_for_update().filter(
                pk=attendance.pk, meeting=meeting, user=signer).first()
            if not eligible(signer, meeting, attendance):
                return HttpResponseForbidden('Signing is no longer available.')
            try:
                digital_sig = sign_document_data(signer.private_key,
                    document_signing_payload(meeting, signer.pk, annotation))
            except Exception:
                transaction.set_rollback(True)
                return HttpResponseBadRequest('Signing evidence could not be saved. Please retry.')
            if qr_session and qr_session.is_expired:
                return HttpResponseForbidden('This QR code has expired.')
            if not qr_session and int(time.time()) - ts > 3600:
                return HttpResponseForbidden('Invalid or expired QR code.')
            with workflow_write():
                updated = Attendance.objects.filter(
                    pk=attendance.pk, has_signed=False, meeting__status='Finished',
                    status__in=['Attended', 'Late'],
                ).update(annotation=annotation, has_signed=True,
                         cryptographic_signature=digital_sig, signed_at=timezone.now())

            if updated == 0:
                current = Attendance.objects.filter(pk=attendance.pk).first()
                if current and current.has_signed:
                    return HttpResponseForbidden("You have already signed this document.")
                return HttpResponseForbidden("Your attendance must be recorded as Attended or Late before you can sign.")

            try:
                from .visual_evidence import capture
                capture(attendance, signer)
            except Exception:
                transaction.set_rollback(True)
                return HttpResponseBadRequest('Signing evidence could not be saved. Please retry.')

            if qr_session:
                QRUsage.objects.get_or_create(qr_session=qr_session, user=request.user)

            AuditLog.objects.create(
                department=meeting.department,
                meeting=meeting,
                user=request.user,
                event_type='signature.created', target_type='attendance', target_id=str(attendance.pk), metadata={'attendance_id': attendance.pk, 'officer_id': attendance.user_id, 'signed_at': Attendance.objects.get(pk=attendance.pk).signed_at.isoformat(), 'annotation_included': bool(annotation),
                    'payload_version': meeting.workflow_version,
                    **({'attestation_version': ATTESTATION} if meeting.workflow_version == DOCUMENT else {})},
                action="Signed document with annotation"
            )
        messages.success(request, 'Your document signature was recorded successfully.')
        return workflow_redirect(request, 'department_dashboard', dept_id=meeting.department_id)

    form = SignMeetingForm()
    response = render(request, 'meetings/sign_document.html', {
        'meeting': meeting,
        'attendance': attendance,
        'form': form,
        'qr_token': qr_token,
        'timestamp': timestamp,
        'sig': received_sig,
        'attestation_text': ATTESTATION_TEXT,
    })
    response['Referrer-Policy'] = 'strict-origin'
    return response


def _build_signing_payload(meeting, annotation: str = '') -> str:
    """Return the canonical meeting-bound signing payload.

    Binds the meeting ID, department ID, meeting title, finalized minutes content,
    and signer annotation into a deterministic byte sequence for signing and verification.
    """
    minutes = meeting.minutes_content or ''
    ann = annotation or ''
    return (
        f"meeting_id:{meeting.id}\n"
        f"department_id:{meeting.department_id}\n"
        f"title:{meeting.title}\n"
        f"{minutes}\n"
        f"---ANNOTATION---\n"
        f"{ann}"
    )


def _build_legacy_signing_payload(meeting, annotation: str = '') -> str:
    """Return the original legacy signing payload format.

    Preserves backward compatibility for signatures generated before
    meeting-bound canonical payloads were introduced.
    """
    minutes = meeting.minutes_content or ''
    ann = annotation or ''
    return f"{minutes}\n---ANNOTATION---\n{ann}"


@login_required
def create_meeting(request, dept_id=None):
    """
    Authorized Personnel creates a new meeting within their authorized department
    and assigns eligible department members as participants and intended signers.
    """
    target_dept_id = dept_id or request.GET.get('dept_id') or request.POST.get('department_id')
    department = None

    if target_dept_id:
        try:
            from accounts.views import department_scope
            department = department_scope(request.user, 'AP').get(pk=target_dept_id)
        except (Department.DoesNotExist, ValueError):
            return HttpResponseForbidden("Invalid or inactive team.")
    elif request.user.department and (is_global_admin(request.user) or has_membership(request.user, request.user.department, role='AP')):
        department = request.user.department
    else:
        ap_memberships = Membership.objects.filter(user=request.user, role='AP').select_related('department')
        if ap_memberships.count() == 1:
            department = ap_memberships.first().department
        elif ap_memberships.count() > 1:
            return render(request, 'meetings/select_department.html', {
                'departments': [m.department for m in ap_memberships]
            })
        elif is_global_admin(request.user):
            active_depts = Department.objects.filter(is_active=True)
            if active_depts.count() == 1:
                department = active_depts.first()
            elif active_depts.exists():
                return render(request, 'meetings/select_department.html', {
                    'departments': active_depts
                })
            else:
                return HttpResponseForbidden("No active teams available.")
        else:
            return HttpResponseForbidden("Authorized Personnel access required.")

    # Strict server-side authorization check
    if not is_global_admin(request.user) and not has_membership(request.user, department, role='AP'):
        return HttpResponseForbidden("You are not authorized to create meetings for this team.")

    from .document_views import create_document
    return create_document(request, department)


@login_required
@transaction.atomic
def edit_meeting(request, meeting_id):
    """
    Authorized Personnel edits an existing Draft meeting within their authorized department.
    Enforces that finalized or locked meetings cannot be modified.
    """
    meeting = get_object_or_404(Meeting, id=meeting_id)
    department = meeting.department

    if not department.is_active:
        return HttpResponseForbidden('An active team is required.')

    # Server-side authorization check: Global Admin or AP of the department
    if not is_global_admin(request.user) and not has_membership(request.user, department, role='AP'):
        return HttpResponseForbidden("You are not authorized to edit meetings for this team.")

    # Integrity check: cannot edit finalized or locked documents
    if meeting.status != 'Draft':
        return HttpResponseForbidden("Cannot edit a locked or finalized meeting.")

    if request.method == 'POST':
        from .roster import lock_departments
        department_id = department.pk
        lock_departments([department_id])
        meeting = get_object_or_404(Meeting.objects.select_for_update(), id=meeting_id)
        if meeting.department_id != department_id:
            return HttpResponseBadRequest('Meeting team changed. Retry editing.')
        department = meeting.department
        if not department.is_active:
            return HttpResponseForbidden('An active team is required.')
        if not is_global_admin(request.user) and not has_membership(request.user, department, role='AP'):
            return HttpResponseForbidden('You are not authorized to edit meetings for this team.')
        if meeting.status != 'Draft':
            return HttpResponseForbidden('Cannot edit a locked or finalized meeting.')
        form = MeetingEditForm(request.POST, instance=meeting)
        if form.is_valid():
            updated_meeting = meeting
            if form.has_changed():
                with transaction.atomic():
                    updated_meeting = form.save(commit=False)
                    # Guarantee that department association and Draft status are preserved
                    updated_meeting.department = department
                    updated_meeting.status = 'Draft'
                    updated_meeting.save()

                    AuditLog.objects.create(
                        department=department,
                        meeting=meeting,
                        user=request.user,
                        event_type='meeting.edited', target_type='meeting', target_id=str(meeting.pk), metadata={'changed_fields': sorted(form.changed_data)},
                        action=f"Edited draft meeting minutes for '{updated_meeting.title[:50]}'"
                    )
            if form.has_changed():
                messages.success(request, f"Meeting '{updated_meeting.title}' updated successfully.")
            else:
                messages.info(request, 'No changes to save.')
            return workflow_redirect(request, 'department_dashboard', dept_id=department.id)
    else:
        form = MeetingEditForm(instance=meeting)

    return render(request, 'meetings/edit_meeting.html', {
        'form': form,
        'meeting': meeting,
        'department': department,
    })


@login_required
def review_meeting(request, meeting_id):
    """
    Read-only preview of meeting minutes before or after finalization.
    Does not modify meeting or document content.
    """
    from accounts.models import Membership
    from .reading import capture_read_document, member_readable_meetings

    meeting = get_object_or_404(Meeting.objects.select_related('department'), id=meeting_id)
    department = meeting.department

    global_admin = is_global_admin(request.user)
    memberships = Membership.objects.filter(user=request.user)
    role = None if global_admin else memberships.filter(department=department).values_list('role', flat=True).first()
    can_manage = global_admin or role == 'AP'
    if can_manage:
        context = {'meeting': meeting, 'department': department,
                   'attendees': meeting.attendees.select_related('user').all()}
    else:
        if request.method not in ('GET', 'HEAD'):
            return HttpResponseNotAllowed(['GET', 'HEAD'])
        if (not request.user.is_active or not department.is_active
                or meeting.status not in ('Finished', 'Archived')
                or not (role == 'O' or (request.user.department_id == department.pk and not memberships.exists()))):
            return HttpResponseForbidden('Not authorized to read this meeting.')
        try:
            document = capture_read_document(meeting.pk)
        except (Meeting.DoesNotExist, ValueError):
            return HttpResponseForbidden('Meeting content is unavailable.')
        if not member_readable_meetings(request.user).filter(
                pk=meeting.pk, department_id=document['department_id']).exists():
            return HttpResponseForbidden('Not authorized to read this meeting.')
        context = {'meeting': document, 'department': {'id': document['department_id'],
                   'pk': document['department_id'], 'name': document['department_name']},
                   'attendees': document['attendees'], 'absent': document['absent'],
                   'historical_roster_available': document['historical_roster_available']}
    if can_manage:
        from .meeting_deletion import eligible
        from .roster import roster_groups
        context['can_delete_meeting'] = request.user.is_active and department.is_active and eligible(meeting)
        groups = roster_groups(meeting.pk, meeting.status)
        context.update(absent=groups[1] if groups else [], historical_roster_available=groups is not None)
        context['attendees'] = list(context['attendees'])
        if groups:
            names = {entry['user_id']: entry['name'] for entry in meeting.historical_roster.entries if entry['assigned']}
            for attendee in context['attendees']:
                attendee.display_name = names.get(attendee.user_id, 'Name not provided')
            from types import SimpleNamespace
            existing = {attendee.user_id for attendee in context['attendees']}
            for user_id, name in names.items():
                if user_id not in existing:
                    context['attendees'].append(SimpleNamespace(user_id=user_id, display_name=name, user=None, status='Record unavailable', has_signed=False))
            context['attendees'].sort(key=lambda attendee: attendee.user_id)
        else:
            from .reading import participant_name
            for attendee in context['attendees']:
                user = attendee.user
                attendee.display_name = participant_name(user.first_name, user.last_name, user.username)
    if can_manage and meeting.status == 'Draft':
        from .workflow import conversion_allowed, global_admin_conflicts
        context['can_convert'] = conversion_allowed(meeting)
        context['global_admin_conflicts'] = bool(global_admin_conflicts(meeting))
        if meeting.workflow_version == DOCUMENT:
            present = {att.user_id for att in context['attendees']}
            context['absent'] = [entry for entry in meeting.draft_roster if entry['user_id'] not in present]
            context['historical_roster_available'] = True
    context.update(can_manage_meeting=can_manage, officer_read_only=not can_manage,
                   can_export_meeting_pdf=context['meeting'].status in ('Finished', 'Archived') if can_manage else True)
    return render(request, 'meetings/review_meeting.html', context)


@login_required
def finalize_meeting(request, meeting_id):
    """
    Authorized Personnel explicitly finalizes a Draft meeting, locking it to 'Finished'.
    Requires POST request. Rejects GET and prevents duplicate finalization.
    """
    return _finalize_meeting_internal(request, meeting_id)


@login_required
def verify_signature(request, meeting_id, attendance_id):
    """Internal signature verification endpoint (Batch 05).

    Access control:
    - Global Admin: may verify any meeting's signatures.
    - Authorized Personnel (AP): may verify signatures within their own department only.
    - Officers: not permitted.

    Supports:
    1. Canonical meeting-bound format (meeting_id, department_id, title, content, annotation).
    2. Legacy format (minutes_content + annotation) for backward compatibility.
    Distinguishes them explicitly in the response without falsely attributing meeting-bound
    integrity to legacy signatures.
    """
    import json

    meeting = get_object_or_404(Meeting, id=meeting_id)
    department = meeting.department

    # Authorization: Global Admin or AP of the meeting's department.
    if not is_global_admin(request.user) and not has_membership(request.user, department, role='AP'):
        return HttpResponseForbidden("You are not authorized to verify signatures for this team.")

    attendance = get_object_or_404(Attendance, id=attendance_id, meeting=meeting)

    signer = attendance.user
    stored_signature = attendance.cryptographic_signature
    public_key_pem = signer.public_key if signer else None

    if not attendance.has_signed or not stored_signature:
        result = {
            'valid': False,
            'reason': 'No signature on record for this attendance entry.',
            'format': None,
            'is_legacy': False,
            'meeting_bound': False,
            'meeting_id': meeting.id,
            'attendance_id': attendance.id,
            'signer': signer.username if signer else None,
        }
        return HttpResponse(json.dumps(result, indent=2), content_type='application/json')

    if meeting.workflow_version != LEGACY:
        result = _verify_single_signature(attendance)
        result.update(meeting_id=meeting.pk, department_id=meeting.department_id,
                      attendance_id=attendance.pk, signer=signer.username,
                      signed_at=attendance.signed_at.isoformat() if attendance.signed_at else None)
        return HttpResponse(json.dumps(result, indent=2), content_type='application/json')

    # 1. Attempt verification with the canonical meeting-bound payload.
    canonical_payload = _build_signing_payload(meeting, attendance.annotation or '')
    if verify_document_signature(public_key_pem, canonical_payload, stored_signature):
        result = {
            'valid': True,
            'format': 'canonical',
            'is_legacy': False,
            'meeting_bound': True,
            'meeting_id': meeting.id,
            'department_id': meeting.department_id,
            'attendance_id': attendance.id,
            'signer': signer.username if signer else None,
            'signed_at': attendance.signed_at.isoformat() if attendance.signed_at else None,
        }
        return HttpResponse(json.dumps(result, indent=2), content_type='application/json')

    # 2. Backward compatibility: Attempt verification with the legacy payload.
    legacy_payload = _build_legacy_signing_payload(meeting, attendance.annotation or '')
    if verify_document_signature(public_key_pem, legacy_payload, stored_signature):
        result = {
            'valid': True,
            'format': 'legacy',
            'is_legacy': True,
            'meeting_bound': False,
            'meeting_id': meeting.id,
            'department_id': meeting.department_id,
            'attendance_id': attendance.id,
            'signer': signer.username if signer else None,
            'signed_at': attendance.signed_at.isoformat() if attendance.signed_at else None,
            'note': 'Signature verified using legacy format without meeting ID, department, or title binding.',
        }
        return HttpResponse(json.dumps(result, indent=2), content_type='application/json')

    # 3. Neither payload format verified.
    result = {
        'valid': False,
        'format': None,
        'is_legacy': False,
        'meeting_bound': False,
        'meeting_id': meeting.id,
        'attendance_id': attendance.id,
        'signer': signer.username if signer else None,
        'signed_at': attendance.signed_at.isoformat() if attendance.signed_at else None,
        'reason': 'Signature verification failed for both canonical and legacy payload formats.',
    }
    return HttpResponse(json.dumps(result, indent=2), content_type='application/json')


@login_required
@transaction.atomic
def meeting_attendance(request, meeting_id):
    """
    Authorized Personnel views attendance records and assigned participants
    for a meeting within their authorized department.
    """
    queryset = Meeting.objects.select_related('department') if request.method in ('GET', 'HEAD') else Meeting.objects.all()
    meeting = get_object_or_404(queryset, id=meeting_id)
    department = meeting.department

    # Server-side authorization check: Global Admin or AP of the department
    if not is_global_admin(request.user) and not has_membership(request.user, department, role='AP'):
        return HttpResponseForbidden("You are not authorized to view or manage attendance for this team.")

    if request.method not in ('GET', 'HEAD'):
        return retired_attendance_workflow(request)
    if meeting.workflow_version == DOCUMENT:
        return workflow_redirect(request, 'review_meeting', meeting_id=meeting.pk)
    attendees = meeting.attendees.select_related('user')

    return render(request, 'meetings/attendance.html', {
        'meeting': meeting,
        'department': department,
        'attendees': attendees,
    })


@login_required
def my_attendance(request, meeting_id):
    """
    Officer view to inspect their personal attendance record and status for a meeting.
    Officers cannot view other attendees' private details or edit records.
    """
    meeting = get_object_or_404(Meeting.objects.select_related('department'), id=meeting_id)
    department = meeting.department

    if not user_in_department(request.user, meeting):
        return HttpResponseForbidden("You do not belong to this team.")

    try:
        attendance = Attendance.objects.get(meeting=meeting, user=request.user)
    except Attendance.DoesNotExist:
        return HttpResponseForbidden("You are not an assigned participant for this meeting.")

    if request.method == 'POST':
        return HttpResponseForbidden("Members are not permitted to modify attendance records.")

    return render(request, 'meetings/my_attendance.html', {
        'meeting': meeting,
        'department': department,
        'attendance': attendance,
    })


# ==============================================================================
# Batch 08 — Individual Signature Verification QR System
# ==============================================================================

def _verify_single_signature(attendance) -> dict:
    """Cryptographically verifies a single Attendance record's stored ECDSA signature.

    Returns safe metadata only — no private keys, raw tokens, or private annotations.
    Tries canonical meeting-bound format first, then falls back to legacy format.
    """
    meeting = attendance.meeting
    user = attendance.user

    if not attendance.has_signed or not attendance.cryptographic_signature:
        return {
            'valid': False,
            'format': None,
            'is_legacy': False,
            'meeting_bound': False,
            'reason': 'No signature on record for this attendance entry.',
        }

    if not user.public_key:
        return {
            'valid': False,
            'format': None,
            'is_legacy': False,
            'meeting_bound': False,
            'reason': 'Signer public key not found on record.',
        }

    return verify_meeting_signature(meeting, user.pk, user.public_key,
                                    attendance.annotation, attendance.cryptographic_signature)


@login_required
def my_signature_verification_qr(request, meeting_id):
    """Officer view: view, generate, or regenerate personal signature verification QR code.

    Available only to the assigned Officer for their own signed Attendance record on a
    Finished or Archived meeting.
    Unauthorized users, unsigned records, and Draft meetings return 403.
    GET is strictly read-only: displays active QR if exists, or an empty state with Generate button.
    POST generates the QR (or regenerates a new QR, invalidating previous active ones).
    """
    if request.method not in ('GET', 'POST'):
        return HttpResponseNotAllowed(['GET', 'POST'])

    meeting = get_object_or_404(Meeting, id=meeting_id)

    # 1. Department membership check
    if not user_in_department(request.user, meeting):
        return HttpResponseForbidden("You do not belong to this team.")

    # 2. Status check: Only Finished or Archived meetings
    if meeting.status not in ('Finished', 'Archived'):
        return HttpResponseForbidden("Signature verification QR codes are only available for finalized meetings.")

    # 3. Attendance check: Must be assigned
    try:
        attendance = Attendance.objects.select_related('user', 'meeting', 'meeting__department').get(
            meeting=meeting, user=request.user
        )
    except Attendance.DoesNotExist:
        return HttpResponseForbidden("You are not an assigned participant for this meeting.")

    # 4. Signature check: Must have signed
    if not attendance.has_signed or not attendance.cryptographic_signature:
        return HttpResponseForbidden("You must sign this document before generating a signature verification QR code.")

    # POST: Serialize generation for this Attendance where row locks are supported.
    if request.method == 'POST':
        try:
            with transaction.atomic():
                attendance = Attendance.objects.select_for_update().get(pk=attendance.pk)
                if not attendance.has_signed or not attendance.cryptographic_signature:
                    return HttpResponseForbidden("You must sign this document before generating a signature verification QR code.")
                active_qr = VerificationQR.objects.filter(attendance=attendance, is_revoked=False).first()
                previous_qr_id = active_qr.pk if active_qr else None
                if active_qr:
                    active_qr.is_revoked = True
                    active_qr.revoked_at = timezone.now()
                    active_qr.revoked_by = request.user
                    active_qr.save(update_fields=['is_revoked', 'revoked_at', 'revoked_by'])

                raw_token = generate_verification_token()
                token_hash = hash_verification_token(raw_token)
                encrypted_token = encrypt_verification_token(raw_token)

                active_qr = VerificationQR.objects.create(
                    attendance=attendance,
                    token_hash=token_hash,
                    encrypted_token=encrypted_token,
                )

                AuditLog.objects.create(
                    department=meeting.department, meeting=meeting, user=request.user,
                    action='Regenerated signature verification QR code' if previous_qr_id else 'Generated signature verification QR code',
                    event_type='verification_qr.regenerated' if previous_qr_id else 'verification_qr.generated',
                    target_type='verification_qr', target_id=str(active_qr.pk),
                    metadata={'attendance_id': attendance.pk, 'verification_qr_id': active_qr.pk,
                              'previous_qr_id': previous_qr_id, 'replacement_qr_id': active_qr.pk},
                )

        except IntegrityError:
            # Roll back revocation as well as the failed replacement.
            messages.warning(request, "QR generation conflicted with another request. Please review your current QR code and retry if needed.")
        else:
            messages.success(request, "Your personal signature verification QR code has been generated.")
        return workflow_redirect(request, 'my_signature_verification_qr', meeting_id=meeting.id)

    # GET: strictly read-only
    active_qr = VerificationQR.objects.filter(attendance=attendance, is_revoked=False).first()
    raw_token = None
    if active_qr:
        try:
            raw_token = decrypt_verification_token(active_qr.encrypted_token)
        except Exception:
            raw_token = None

    public_url = None
    qr_image_b64 = None
    if raw_token:
        verify_path = reverse('verify_individual_signature')
        public_url = request.build_absolute_uri(f"{verify_path}?token={raw_token}")
        qr_image_b64 = _generate_qr_png_b64(public_url, scale=7)

    return render(request, 'meetings/verification_qr_display.html', {
        'meeting': meeting,
        'attendance': attendance,
        'verification_qr': active_qr,
        'public_url': public_url,
        'qr_image_b64': qr_image_b64,
        'signer': request.user,
    })


@login_required
@transaction.atomic
def revoke_my_signature_verification_qr(request, meeting_id):
    """Revoke personal verification QR code. POST-only action.

    Only the signing Officer may revoke their own QR.
    Does NOT revoke or alter the underlying ECDSA signature.
    """
    if request.method != 'POST':
        return HttpResponseNotAllowed(['POST'])

    meeting = get_object_or_404(Meeting, id=meeting_id)
    if not user_in_department(request.user, meeting):
        return HttpResponseForbidden("You do not belong to this team.")

    if meeting.status not in ('Finished', 'Archived'):
        return HttpResponseForbidden("Action permitted on finalized meetings only.")

    try:
        attendance = Attendance.objects.get(meeting=meeting, user=request.user)
    except Attendance.DoesNotExist:
        return HttpResponseForbidden("You are not an assigned participant for this meeting.")

    if not attendance.has_signed or not attendance.cryptographic_signature:
        return HttpResponseForbidden("You have not signed this document.")

    Attendance.objects.select_for_update().get(pk=attendance.pk)
    active_qr = VerificationQR.objects.filter(attendance=attendance, is_revoked=False).first()
    if not active_qr:
        messages.info(request, "No active verification QR code to revoke.")
        return workflow_redirect(request, 'my_signature_verification_qr', meeting_id=meeting.id)

    with transaction.atomic():
        active_qr.is_revoked = True
        active_qr.revoked_at = timezone.now()
        active_qr.revoked_by = request.user
        active_qr.save(update_fields=['is_revoked', 'revoked_at', 'revoked_by'])
        AuditLog.objects.create(
            department=meeting.department, meeting=meeting, user=request.user,
            action='Revoked signature verification QR code', event_type='verification_qr.revoked',
            target_type='verification_qr', target_id=str(active_qr.pk),
            metadata={'attendance_id': attendance.pk, 'verification_qr_id': active_qr.pk},
        )

    messages.warning(request, "Signature verification QR code has been revoked.")
    return workflow_redirect(request, 'my_signature_verification_qr', meeting_id=meeting.id)


def verify_individual_signature(request):
    """Public read-only verification endpoint for an individual Officer's signature.

    Does NOT require authentication.
    Does NOT mutate any database state (no audit logs, no scan records, no usage counts).
    Displays ONLY:
      - Meeting title
      - Department name
      - Document status
      - Signer display name
      - Signing timestamp
      - Signature verification result (canonical / legacy / invalid)
    For revoked or unsupported tokens/statuses, displays generic messages without revealing
    meeting, department, or signer metadata.
    Never exposes other attendees, full minutes, annotations, usernames, public/private keys, or tokens.
    """
    if request.method != 'GET':
        return HttpResponseNotAllowed(['GET'])

    raw_token = request.GET.get('token', '').strip()
    if not raw_token:
        return render(request, 'meetings/individual_signature_verification.html', {
            'status': 'invalid',
            'error_message': 'No verification token provided.',
        }, status=400)

    token_hash = hash_verification_token(raw_token)
    qr_obj = VerificationQR.objects.select_related(
        'attendance',
        'attendance__user',
        'attendance__meeting',
        'attendance__meeting__department'
    ).filter(token_hash=token_hash).first()

    if not qr_obj:
        return render(request, 'meetings/individual_signature_verification.html', {
            'status': 'invalid',
            'error_message': 'Invalid verification token. No matching signature record found.',
        }, status=404)

    if qr_obj.is_revoked:
        return render(request, 'meetings/individual_signature_verification.html', {
            'status': 'revoked',
            'error_message': 'This signature verification QR code has been revoked by the signer and can no longer be used for verification.',
        })

    meeting = qr_obj.attendance.meeting
    if meeting.status not in ('Finished', 'Archived'):
        return render(request, 'meetings/individual_signature_verification.html', {
            'status': 'unsupported',
            'error_message': 'This document is in an unsupported status and cannot be verified.',
        })

    attendance = qr_obj.attendance
    if not attendance.has_signed or not attendance.cryptographic_signature:
        return render(request, 'meetings/individual_signature_verification.html', {
            'status': 'invalid',
            'error_message': 'No signature record found for this participant.',
        }, status=404)

    sig_result = _verify_single_signature(attendance)
    signer = attendance.user
    signer_display = signer.get_full_name().strip() or 'Name not provided'

    return render(request, 'meetings/individual_signature_verification.html', {
        'status': 'valid' if sig_result.get('valid') else 'invalid',
        'meeting': meeting,
        'signer_display': signer_display,
        'signed_at': attendance.signed_at,
        'sig_result': sig_result,
    })


@login_required
def document_history(request, meeting_id):
    """Read-only audit timeline; never resolve membership through a dashboard."""
    if request.method != 'GET':
        return HttpResponseNotAllowed(['GET'])
    meeting = get_object_or_404(Meeting.objects.select_related('department'), pk=meeting_id)
    if not is_global_admin(request.user) and not has_membership(request.user, meeting.department, role='AP'):
        return HttpResponseForbidden('Not authorized to view document history.')
    events = AuditLog.objects.filter(meeting=meeting).select_related('user').order_by('-timestamp', '-pk')
    page = Paginator(events, 25).get_page(request.GET.get('page'))
    for event in page:
        metadata = event.safe_metadata
        for key in ('signed_at', 'expires_at'):
            value = metadata.get(key)
            if isinstance(value, str):
                try:
                    parsed = parse_datetime(value)
                except ValueError:
                    continue
                if parsed is not None and timezone.is_aware(parsed):
                    metadata[key] = format_pht_datetime(parsed)
        event.display_metadata = metadata
    return render(request, 'meetings/document_history.html', {'meeting': meeting, 'page_obj': page})


@login_required
def export_meeting_pdf(request, meeting_id):
    """Offer a private full-document export; never finalize, archive or sign."""
    if request.method != 'GET':
        return HttpResponseNotAllowed(['GET'])
    from .pdf import capture_document, generate_meeting_pdf, TEMPLATE_VERSION
    from django.utils.text import slugify
    from django.utils.http import content_disposition_header

    meeting = get_object_or_404(Meeting, pk=meeting_id)
    from .reading import officer_can_read
    can_manage = is_global_admin(request.user) or has_membership(request.user, meeting.department, role='AP')
    if not can_manage and not officer_can_read(request.user, meeting):
        return HttpResponseForbidden('Not authorized to export this document.')
    if meeting.status not in ('Finished', 'Archived'):
        return HttpResponseForbidden('Only finalized documents can be exported.')
    try:
        document = capture_document(meeting.pk) if can_manage else capture_document(meeting.pk, officer_read_only=True)
    except Meeting.DoesNotExist:
        return HttpResponse('Document no longer exists.', status=404)
    except ValueError:
        if can_manage:
            raise
        return HttpResponseForbidden('Only finalized documents can be exported.')
    if can_manage:
        if not is_global_admin(request.user) and not has_membership(request.user, Department(pk=document['department_id']), role='AP'):
            return HttpResponseForbidden('Not authorized to export this document.')
    else:
        current = get_object_or_404(Meeting.objects.select_related('department'), pk=meeting.pk)
        if current.department_id != document['department_id'] or not officer_can_read(request.user, current):
            return HttpResponseForbidden('Not authorized to export this document.')
    try:
        pdf_bytes = generate_meeting_pdf(document)
    except Exception:
        return HttpResponse('PDF generation is unavailable.', status=503)
    if can_manage:
        # Required audit must succeed before any PDF bytes are returned.
        with transaction.atomic():
            AuditLog.objects.create(
                user=request.user, meeting=meeting, department_id=document['department_id'],
                action='Exported document as PDF', event_type='document.exported',
                target_type='meeting', target_id=str(meeting.pk),
                metadata={'format': 'PDF', 'export_scope': 'full_document',
                          'template_version': TEMPLATE_VERSION, 'lifecycle_status': document['status'],
                          'attendee_count': len(document['attendees'])},
            )
    filename = f"{slugify(document['title'])[:80] or 'meeting'}-{meeting.pk}.pdf"
    response = HttpResponse(pdf_bytes, content_type='application/pdf')
    response['Content-Disposition'] = content_disposition_header(True, filename)
    response['Cache-Control'] = 'private, no-store, max-age=0'
    response['Pragma'] = 'no-cache'
    response['X-Content-Type-Options'] = 'nosniff'
    return response
