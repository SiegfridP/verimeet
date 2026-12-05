"""Document workflow rules shared by the application and evidence projections."""
from contextlib import contextmanager
from contextvars import ContextVar

from django.core.exceptions import ValidationError
from django.db.models import Q

from accounts.models import Membership

LEGACY = 1
DOCUMENT = 2
ATTESTATION = 1
ATTESTATION_TEXT = 'By signing, I confirm that I attended this meeting and acknowledge these finalized minutes.'
MINIMUM_ATTENDANCE = 'Please select at least one attendee.'
_write = ContextVar('document_workflow_write', default=False)


@contextmanager
def workflow_write():
    token = _write.set(True)
    try:
        yield
    finally:
        _write.reset(token)


def writing():
    return _write.get()


def roster_entries(department, *, lock=False):
    from accounts.models import User
    from .reading import participant_name

    memberships = Membership.objects.filter(department=department, role__in=('O', 'AP'))
    roles = dict(memberships.values_list('user_id', 'role'))
    users = User.objects.filter(pk__in=roles, is_admin=False, is_superuser=False, is_active=True).order_by('pk')
    if lock:
        users = users.select_for_update()
    return [dict(user_id=user.pk, name=participant_name(user.first_name, user.last_name, user.username),
                 role=roles[user.pk], assigned=False, member=True) for user in users]

def global_admin_conflicts(meeting, using=None, *, lock=False):
    """Return current Global Admin user IDs present in draft_roster or Draft attendees."""
    from accounts.models import User
    candidate_ids = {entry['user_id'] for entry in (meeting.draft_roster or [])}
    candidate_ids.update(meeting.attendees.values_list('user_id', flat=True))
    if not candidate_ids:
        return set()
    users = User.objects.using(using or meeting._state.db).filter(pk__in=candidate_ids)
    if lock:
        return {pk for pk, admin, superuser in users.select_for_update().order_by('pk')
                .values_list('pk', 'is_admin', 'is_superuser') if admin or superuser}
    return set(users.filter(Q(is_admin=True) | Q(is_superuser=True)).values_list('pk', flat=True))


def frozen_present(meeting):
    from .models import Attendance, HistoricalRoster
    from .roster import validate_frozen_roster
    if meeting.workflow_version != DOCUMENT:
        raise ValidationError('Unsupported document workflow.')
    snapshot = HistoricalRoster.objects.get(meeting=meeting, version=DOCUMENT)
    attendance_rows = list(Attendance.objects.filter(meeting=meeting).values_list('user_id', 'status'))
    return validate_frozen_roster(snapshot.entries, attendance_rows, version=snapshot.version)


def can_sign(user, meeting, attendance):
    if (user.is_admin or user.is_superuser or not attendance
            or attendance.has_signed or meeting.status != 'Finished'):
        return False
    if meeting.workflow_version == LEGACY:
        from .views import user_in_department
        return user_in_department(user, meeting) and attendance.status in ('Attended', 'Late')
    if (meeting.workflow_version != DOCUMENT or not user.is_active or not meeting.department.is_active
            or attendance.status != 'Attended' or attendance.user_id != user.pk
            or not Membership.objects.filter(user=user, department_id=meeting.department_id,
                                              role__in=('O', 'AP')).exists()):
        return False
    from .models import HistoricalRoster
    try:
        return user.pk in frozen_present(meeting)
    except (HistoricalRoster.DoesNotExist, ValidationError):
        return False


def conversion_allowed(meeting):
    from .models import AuditLog, HistoricalRoster, QRSession
    return (
        meeting.status == 'Draft' and meeting.workflow_version == LEGACY
        and not meeting.attendees.filter(
            Q(status_updated_at__isnull=False) | ~Q(status='Absent') | Q(has_signed=True)
            | Q(cryptographic_signature__isnull=False) | Q(signed_at__isnull=False)
            | Q(annotation__isnull=False) | Q(visual_snapshot__isnull=False)
            | Q(verification_qrs__isnull=False)).exists()
        and not QRSession.objects.filter(meeting=meeting).exists()
        and not HistoricalRoster.objects.filter(meeting=meeting).exists()
        and not AuditLog.objects.filter(meeting=meeting).filter(
            Q(event_type__startswith='attendance.') | Q(event_type__startswith='signature.')
            | Q(event_type__startswith='qr.') | Q(event_type__startswith='verification_qr.')
            | Q(event_type='legacy')).exists()
    )
