from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.http import HttpResponse, HttpResponseBadRequest, HttpResponseForbidden, HttpResponseNotAllowed
from django.shortcuts import get_object_or_404, render
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_http_methods

from accounts.dashboard_context import workflow_redirect
from accounts.views import has_membership, is_global_admin
from accounts.models import User

from .forms import AssignParticipantsForm, MeetingForm
from .models import Attendance, AuditLog, HistoricalRoster, Meeting
from .roster import lock_departments
from .workflow import (DOCUMENT, MINIMUM_ATTENDANCE, conversion_allowed, frozen_present, global_admin_conflicts,
                       roster_entries, workflow_write)


def managed_by(user, department):
    return user.is_active and department.is_active and (
        is_global_admin(user) or has_membership(user, department, 'AP'))


@login_required
@require_http_methods(['GET', 'POST'])
@csrf_protect
def confirm_meeting_deletion(request, meeting_id):
    from . import meeting_deletion

    meeting = get_object_or_404(Meeting.objects.select_related('department'), pk=meeting_id)
    if not managed_by(request.user, meeting.department):
        return HttpResponseForbidden()
    if request.method == 'POST':
        if request.POST.get('delete') != 'yes':
            return HttpResponseBadRequest('Confirm permanent deletion to continue.')
        try:
            meeting_deletion.delete_meeting(request.user, meeting, request.POST.get('confirmation', ''))
        except signing.BadSignature:
            return HttpResponseBadRequest('Invalid or expired meeting deletion confirmation.')
        except meeting_deletion.DeletionChanged as exc:
            return render(request, 'meetings/delete_meeting.html', {
                'meeting': meeting, 'error': str(exc),
            }, status=409)
        except PermissionDenied:
            return HttpResponseForbidden()
        messages.success(request, 'Meeting deleted.')
        return workflow_redirect(request, 'department_dashboard', dept_id=meeting.department_id)
    try:
        confirmation, counts = meeting_deletion.prepare(request.user, meeting)
    except PermissionDenied:
        return HttpResponse('This meeting cannot be deleted.', status=409)
    return render(request, 'meetings/delete_meeting.html', {
        'meeting': meeting, 'confirmation': confirmation, 'counts': counts,
    })


def configure_form(form, roster, eligible_ids, assigned_ids=()):
    names = {entry['user_id']: entry['name'] for entry in roster}
    allowed = names.keys() & (set(eligible_ids) | set(assigned_ids))
    attendees = form.fields['participants']
    attendees.queryset = User.objects.filter(pk__in=allowed, is_admin=False, is_superuser=False).order_by('pk')
    attendees.label_from_instance = lambda user: (
        names[user.pk] if user.pk in eligible_ids else f'{names[user.pk]} (former or inactive)')
    attendees.label = 'Attendees'
    attendees.required = True
    attendees.error_messages['required'] = MINIMUM_ATTENDANCE
    form.has_captured_roster = True


def record_selection(request, meeting, roster, attendees, *, converting=False):
    existing = {row.user_id: row for row in meeting.attendees.all()}
    old_roster = {entry['user_id'] for entry in meeting.draft_roster}
    new_roster = {entry['user_id'] for entry in roster}
    removed = set(existing) - attendees
    added = attendees - set(existing)
    with workflow_write():
        for key in sorted(added):
            Attendance.objects.create(meeting=meeting, user_id=key, status='Attended')
        for key in sorted(removed):
            existing[key].delete()
        if converting:
            meeting.attendees.update(status='Attended')
        meeting.draft_roster = roster
        meeting.workflow_version = DOCUMENT
        meeting.save(update_fields=['draft_roster', 'workflow_version', 'updated_at'])
    if converting or added or removed or old_roster != new_roster:
        AuditLog.objects.create(
            department=meeting.department, meeting=meeting, user=request.user,
            event_type='meeting.workflow_converted' if converting else 'meeting.attendees_selected',
            action='Converted draft and recorded attendance' if converting else 'Recorded attendance',
            target_type='meeting', target_id=str(meeting.pk),
            metadata={'workflow_version': DOCUMENT, 'required_count': len(attendees),
                      'added_ids': sorted(added), 'removed_ids': sorted(removed),
                      'roster_added_ids': sorted(new_roster - old_roster),
                      'roster_removed_ids': sorted(old_roster - new_roster),
                      **({'roster_basis': 'eligible_membership_at_conversion'} if converting else {})})


@transaction.atomic
def create_document(request, department):
    if request.method not in ('GET', 'POST'):
        return HttpResponseNotAllowed(['GET', 'POST'])
    if request.method == 'POST':
        lock_departments([department.pk])
        department.refresh_from_db()
    if not managed_by(request.user, department):
        return HttpResponseForbidden()
    form = MeetingForm(request.POST if request.method == 'POST' else None, department=department)
    roster = roster_entries(department, lock=request.method == 'POST')
    configure_form(form, roster, {entry['user_id'] for entry in roster})
    if request.method == 'POST' and form.is_valid():
        attendees = {user.pk for user in form.cleaned_data['participants']}
        meeting = form.save(commit=False)
        meeting.department = department
        meeting.workflow_version = DOCUMENT
        with workflow_write():
            meeting.save()
        AuditLog.objects.create(department=department, meeting=meeting, user=request.user,
                                event_type='meeting.created', action='Created meeting minutes',
                                target_type='meeting', target_id=str(meeting.pk),
                                metadata={'workflow_version': DOCUMENT})
        record_selection(request, meeting, roster, attendees)
        return workflow_redirect(request, 'department_dashboard', dept_id=department.pk)
    return render(request, 'meetings/create_meeting.html', {'form': form, 'department': department})


@login_required
@transaction.atomic
def select_attendees(request, meeting_id):
    if request.method not in ('GET', 'POST'):
        return HttpResponseNotAllowed(['GET', 'POST'])
    initial = get_object_or_404(Meeting, pk=meeting_id)
    if request.method == 'POST':
        lock_departments([initial.department_id])
        meeting = get_object_or_404(Meeting.objects.select_for_update(), pk=meeting_id)
    else:
        meeting = initial
    if (meeting.department_id != initial.department_id or meeting.status != 'Draft'
            or not managed_by(request.user, meeting.department)):
        return HttpResponseForbidden()
    converting = meeting.workflow_version != DOCUMENT
    if converting and not conversion_allowed(meeting):
        return HttpResponseForbidden('This legacy draft contains historical evidence.')
    assigned = list(meeting.attendees.values_list('user_id', flat=True))
    form = AssignParticipantsForm(request.POST if request.method == 'POST' else None,
                                  department=meeting.department, meeting=meeting,
                                  initial={'participants': assigned})
    # Lock a Draft's complete captured user set in one order, including former attendees.
    # Conversion locks current roster users and keeps legacy assignments under the Meeting guard.
    conflicts = global_admin_conflicts(meeting, lock=request.method == 'POST' and not converting)
    current = roster_entries(meeting.department, lock=request.method == 'POST' and converting)
    roster = current if converting else meeting.draft_roster
    eligible_ids = {entry['user_id'] for entry in current}
    configure_form(form, roster, eligible_ids, () if converting else assigned)
    if request.method == 'POST' and form.is_valid():
        if converting and request.POST.get('convert') != 'yes':
            form.add_error(None, 'Confirm the conversion after reviewing the attendance.')
        else:
            attendees = {user.pk for user in form.cleaned_data['participants']}
            if conflicts:
                return HttpResponseBadRequest('This draft has a Global Admin roster or attendance conflict.')
            record_selection(request, meeting, roster, attendees, converting=converting)
            return workflow_redirect(request, 'department_dashboard', dept_id=meeting.department_id)
    return render(request, 'meetings/assign_participants.html',
                  {'form': form, 'meeting': meeting, 'department': meeting.department,
                   'converting': converting, 'global_admin_conflicts': bool(conflicts)})


def archive_counts(meeting):
    rows = meeting.attendees.all()
    required = (frozen_present(meeting) if meeting.workflow_version == DOCUMENT
                else set(rows.values_list('user_id', flat=True)))
    signed = set(rows.filter(has_signed=True).exclude(cryptographic_signature__isnull=True)
                 .exclude(cryptographic_signature='').values_list('user_id', flat=True))
    outstanding = sorted(required - signed)
    return {'required_count': len(required), 'signed_count': len(required & signed),
            'outstanding_count': len(outstanding), 'outstanding_ids': outstanding}


@login_required
@transaction.atomic
def archive_meeting(request, meeting_id):
    if request.method not in ('GET', 'POST'):
        return HttpResponseNotAllowed(['GET', 'POST'])
    meeting = get_object_or_404(Meeting, pk=meeting_id)
    if request.method == 'POST':
        department_id = meeting.department_id
        lock_departments([department_id])
        meeting = get_object_or_404(Meeting.objects.select_for_update(), pk=meeting_id)
        if meeting.department_id != department_id:
            return HttpResponseForbidden()
    actor = request.user
    if request.method == 'POST':
        actor = User.objects.select_for_update().get(pk=actor.pk)
    if not actor.is_active or meeting.status != 'Finished' or not managed_by(actor, meeting.department):
        return HttpResponseForbidden()
    try:
        counts = archive_counts(meeting)
    except (HistoricalRoster.DoesNotExist, ValidationError):
        return HttpResponseBadRequest('Document roster integrity check failed.')
    claims = {'actor': request.user.pk, 'meeting': meeting.pk, 'version': 1, **counts}
    salt = 'meetings.archive-confirmation'
    changed = False
    if request.method == 'POST':
        try:
            reviewed = signing.loads(request.POST.get('confirmation', ''), salt=salt, max_age=600)
        except signing.BadSignature:
            return HttpResponseBadRequest('Invalid or expired signing lock confirmation.')
        if (not isinstance(reviewed, dict) or any(reviewed.get(key) != claims[key]
                for key in ('actor', 'meeting', 'version')) or request.POST.get('archive') != 'yes'):
            return HttpResponseBadRequest('Confirm the signing lock to continue.')
        if reviewed == claims:
            meeting._archive_actor = actor
            meeting._archive_metadata = {'previous_status': 'Finished', 'new_status': 'Archived',
                                         'workflow_version': meeting.workflow_version, **counts}
            meeting.status = 'Archived'
            with workflow_write():
                meeting.save(update_fields=['status', 'updated_at'])
            messages.success(request, 'Signing is locked. Finalized minutes and existing signatures remain accessible.')
            return workflow_redirect(request, 'review_meeting', meeting_id=meeting.pk)
        changed = True
    return render(request, 'meetings/archive_meeting.html',
                  {'meeting': meeting, **counts, 'changed': changed,
                   'confirmation': signing.dumps(claims, salt=salt)}, status=409 if changed else 200)
