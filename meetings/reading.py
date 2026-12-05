"""Finalized, department-wide reading policy and minimal participant projection."""
from accounts.models import Membership
from .models import Attendance, Meeting
from .roster import roster_groups


def officer_can_read(user, meeting):
    return (user.is_authenticated and user.is_active and meeting.department.is_active
            and meeting.status in ('Finished', 'Archived')
            and (Membership.objects.filter(user=user, department_id=meeting.department_id, role='O').exists()
                 or (user.department_id == meeting.department_id and not Membership.objects.filter(user=user).exists())))


def participant_name(first, last, username):
    first, last = ' '.join((first or '').split()), ' '.join((last or '').split())
    return (username or '').strip() or (f'{first} {last}' if first and last else 'Name not provided')


def capture_read_document(meeting_id):
    fields = ('id', 'title', 'department_id', 'department__name', 'status',
              'minutes_content', 'created_at', 'updated_at', 'workflow_version')
    # Finalized document content is immutable. Load it once, independently of
    # roster size, and keep participant identities and statuses in the same read.
    result = Meeting.objects.values(*fields).get(pk=meeting_id)
    status = result['status']
    if status not in ('Finished', 'Archived'):
        raise ValueError('Only finalized documents can be read.')
    result['department_name'] = result.pop('department__name')
    groups = roster_groups(meeting_id, status)
    if groups is not None:
        result['attendees'], result['absent'] = groups
    else:
        live = Attendance.objects.filter(meeting_id=meeting_id).order_by('pk').values_list(
            'user__first_name', 'user__last_name', 'user__username', 'status', 'has_signed',
        )
        result['attendees'] = [
            {'name': participant_name(first, last, username), 'status': attendance,
             'signing': ('Signed' if signed else
                         'Eligible by attendance; signing access required'
                         if status == 'Finished' and attendance in ('Attended', 'Late') else 'Not eligible')}
            for first, last, username, attendance, signed in live
        ]
        result['absent'] = []
    result['historical_roster_available'] = groups is not None
    result['officer_read_only'] = True
    return result
