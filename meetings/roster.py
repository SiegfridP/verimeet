"""Finalization roster. Department -> Meeting -> Attendance lock order."""
from django.core.exceptions import ValidationError, PermissionDenied
from django.db.models import F, Q, Exists, OuterRef
from django.db.models.expressions import Col
from accounts.models import Department, User, Membership


def lock_departments(ids, using='default'):
    from django.db import connections
    if not connections[using].in_atomic_block:
        raise PermissionDenied('Roster write guards require an atomic transaction.')
    for pk in sorted(set(ids) - {None}):
        Department.objects.using(using).filter(pk=pk).update(name=F('name'))


def user_department_scope(ids, using='default'):
    # Include the legacy anchor even while explicit membership suppresses it:
    # removing the last explicit membership can activate that relationship.
    from .models import Attendance
    departments = set(Membership.objects.using(using).filter(user_id__in=ids).values_list('department_id', flat=True))
    departments.update(User.objects.using(using).filter(pk__in=ids).exclude(department_id=None).values_list('department_id', flat=True))
    departments.update(Attendance.objects.using(using).filter(user_id__in=ids).values_list('meeting__department_id', flat=True))
    return departments


def user_membership_state(ids, using='default'):
    # Membership identity and role matter even when the Department set is unchanged.
    # Active/legacy state affects classification; assignment identity affects scope.
    from .models import Attendance
    return (
        tuple(User.objects.using(using).filter(pk__in=ids).order_by('pk').values_list('pk', 'is_active', 'department_id')),
        tuple(Membership.objects.using(using).filter(user_id__in=ids).order_by('pk').values_list('pk', 'user_id', 'department_id', 'role')),
        tuple(Attendance.objects.using(using).filter(user_id__in=ids).order_by('pk').values_list('pk', 'user_id', 'meeting_id', 'meeting__department_id')),
    )


class ProfileScopeChanged(PermissionDenied):
    pass


class _UserScope:
    def __init__(self, ids, using, extra_departments=()):
        self.ids = tuple(sorted(set(ids)))
        self.using = using
        self.before = user_membership_state(self.ids, using)
        self.departments = user_department_scope(self.ids, using) | set(extra_departments)
        self.user = None
        lock_departments(self.departments, using)
        self.validate()

    def validate(self):
        if (user_membership_state(self.ids, self.using) != self.before
                or not user_department_scope(self.ids, self.using).issubset(self.departments)):
            raise ProfileScopeChanged('Roster relationship scope changed. Retry the entire operation.')


def lock_user_scope(ids, using='default', extra_departments=()):
    return _UserScope(ids, using, extra_departments).ids


def run_profile_write(user_id, operation):
    """Retry a changed scope only after the failed attempt releases its locks."""
    from django.db import transaction

    for attempt in range(2):
        try:
            with transaction.atomic():
                scope = _UserScope([user_id], 'default')
                user = User.objects.select_for_update().get(pk=user_id)
                scope.user = user
                try:
                    scope.validate()
                    return operation(user, scope)
                finally:
                    scope.user = None
        except ProfileScopeChanged:
            if attempt == 1:
                raise


def lock_profile_names(users, using='default', extra_departments=()):
    # Evaluate a mutable caller filter exactly once. All subsequent reads/writes
    # use these IDs, never a reevaluation of the original filter.
    targets = users.all()
    pk_column = Col(targets.query.get_initial_alias(), User._meta.pk)
    ids = tuple(sorted(set(targets.values_list(pk_column, flat=True))))
    lock_user_scope(ids, using, extra_departments)
    frozen = User.objects.using(using).filter(pk__in=ids)
    persisted = list(frozen.values('pk', 'first_name', 'last_name', 'department_id'))
    if {row['pk'] for row in persisted} != set(ids):
        raise PermissionDenied('Profile targets changed. Retry the entire operation.')
    return frozen


def validate_entries(entries, version=1):
    if version not in (1, 2):
        raise ValidationError('Unsupported roster version.')
    keys = {'user_id', 'name', 'role', 'assigned', 'member'}
    if not isinstance(entries, list) or len(entries) > 10000:
        raise ValidationError('Invalid or oversized historical roster.')
    last = 0
    for row in entries:
        if (not isinstance(row, dict) or set(row) != keys or type(row['user_id']) is not int
                or row['user_id'] <= last or type(row['assigned']) is not bool
                or type(row['member']) is not bool or not (row['assigned'] or row['member'])
                or row['role'] not in (None, 'AP', 'O') or not isinstance(row['name'], str)
                or not row['name'] or len(row['name']) > 300):
            raise ValidationError('Invalid historical roster entry.')
        if version == 2 and (not row['member'] or row['role'] not in ('AP', 'O')):
            raise ValidationError('Invalid applicable roster member.')
        last = row['user_id']


def validate_frozen_roster(entries, attendance_rows, *, version=2):
    """Validate a frozen roster snapshot and its 1-to-1 Attendance correspondence."""
    if version != 2:
        raise ValidationError('Unsupported roster version.')
    validate_entries(entries, version=2)
    present_ids = {entry['user_id'] for entry in entries if entry['assigned']}
    if not present_ids:
        raise ValidationError('The attendee set must match the applicable roster.')
    seen_users = set()
    for user_id, status in attendance_rows:
        if user_id in seen_users:
            raise ValidationError('Duplicate attendance record for frozen roster.')
        seen_users.add(user_id)
        if status != 'Attended':
            raise ValidationError('Invalid attendance classification for redesigned document.')
    if seen_users != present_ids:
        raise ValidationError('Attendance records do not match Present roster entries.')
    return present_ids


def capture_roster(meeting, using='default'):
    from .models import Attendance, HistoricalRoster
    from .reading import participant_name
    assignments = set(Attendance.objects.using(using).filter(meeting=meeting).values_list('user_id', flat=True))
    if meeting.workflow_version == 2:
        entries = [dict(entry, assigned=entry['user_id'] in assignments) for entry in meeting.draft_roster]
        if not assignments or assignments != {entry['user_id'] for entry in entries if entry['assigned']}:
            raise ValidationError('The attendee set must match the applicable roster.')
        snapshot = HistoricalRoster(meeting=meeting, entries=entries, version=2)
        snapshot._capture_authorized = True
        snapshot.save(using=using)
        return
    memberships = dict(Membership.objects.using(using).filter(department_id=meeting.department_id).values_list('user_id','role'))
    users = User.objects.using(using).annotate(any_membership=Exists(Membership.objects.using(using).filter(user_id=OuterRef('pk'))))
    users = users.filter(Q(pk__in=assignments) | Q(is_active=True, pk__in=memberships) |
                         Q(is_active=True, department_id=meeting.department_id, any_membership=False)).order_by('pk')
    entries = []
    for user in users:
        role = memberships.get(user.pk)
        legacy = user.department_id == meeting.department_id and not user.any_membership
        member = user.is_active and (role is not None or legacy)
        entries.append(dict(user_id=user.pk, name=participant_name(user.first_name, user.last_name, user.username),
                            role=role or ('O' if legacy else None), assigned=user.pk in assignments, member=bool(member)))
    snapshot = HistoricalRoster(meeting=meeting, entries=entries)
    snapshot._capture_authorized = True
    snapshot.save(using=using)


def guard_assignment(attendance, using):
    from .models import Attendance, Meeting
    old = Attendance.objects.using(using).filter(pk=attendance.pk).values('meeting_id','user_id').first() if attendance.pk else None
    structural = old is None or old['meeting_id'] != attendance.meeting_id or old['user_id'] != attendance.user_id
    if structural:
        ids = {attendance.meeting_id} | ({old['meeting_id']} if old else set())
        meetings = Meeting.objects.using(using).filter(pk__in=ids)
        department_ids = set(meetings.values_list('department_id', flat=True))
        lock_departments(department_ids, using)
        for pk in sorted(ids):
            Meeting.objects.using(using).filter(pk=pk).update(status=F('status'))
        if meetings.exclude(department_id__in=department_ids).exists():
            raise PermissionDenied('Meeting department changed. Retry the assignment.')
        if old and not Attendance.objects.using(using).filter(pk=attendance.pk, **old).exists():
            raise PermissionDenied('Attendance changed. Retry the assignment.')
        if meetings.exclude(status='Draft').exists():
            raise PermissionDenied('Assignments are frozen after finalization.')
        flags = User.objects.using(using).select_for_update().filter(pk=attendance.user_id).values_list(
            'is_admin', 'is_superuser',
        ).first()
        if flags and any(flags):
            raise PermissionDenied('Global Admin accounts cannot be attendees.')


def roster_groups(meeting_id, status):
    from .models import HistoricalRoster, Attendance
    snapshot = HistoricalRoster.objects.filter(meeting_id=meeting_id).first()
    if not snapshot:
        return None
    live = {row['user_id']: row for row in Attendance.objects.filter(meeting_id=meeting_id).values('user_id','status','has_signed')}
    assigned, absent = [], []
    for entry in snapshot.entries:
        if entry['assigned']:
            row = live.get(entry['user_id'])
            attendance = row['status'] if row else 'Record unavailable'
            signing = ('Signed' if row and row['has_signed'] else
                       'Eligible by attendance; signing access required' if row and status == 'Finished' and attendance in ('Attended','Late') else 'Not eligible')
            if snapshot.version == 2:
                attendance, signing = 'Present', 'Signed' if row and row['has_signed'] else 'Unsigned'
            assigned.append(dict(name=entry['name'], status=attendance, signing=signing))
        elif entry['member']:
            absent.append(dict(name=entry['name']))
    return assigned, absent
