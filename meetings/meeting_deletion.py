"""Confirmed deletion of one unsigned meeting."""

from contextvars import ContextVar
import json

from django.core import signing
from django.core.exceptions import PermissionDenied
from django.db import connections, transaction
from django.db.models import CharField, Q
from django.db.models.functions import Cast
from django.utils.crypto import salted_hmac

from accounts.audit import record
from accounts.models import Membership, User
from accounts.signature_guards import _lock_user_row

from .models import Attendance, AuditLog, HistoricalRoster, Meeting, QRSession, QRUsage
from .roster import lock_departments


SALT = 'meetings.delete-confirmation'
_scope = ContextVar('individual_meeting_deletion_scope', default=None)


class DeletionChanged(PermissionDenied):
    pass


def individually_scoped(instance, using):
    scope = _scope.get()
    return bool(scope and scope[0] == using and connections[using].in_atomic_block
                and instance.pk in scope[1].get(type(instance), ()))


def eligible(meeting):
    if meeting.status not in ('Draft', 'Finished'):
        return False
    using = meeting._state.db
    return not (
        Attendance.objects.using(using).filter(meeting=meeting).filter(
            (Q(cryptographic_signature__isnull=False) & ~Q(cryptographic_signature=''))
            | Q(has_signed=True) | Q(signed_at__isnull=False)
            | Q(visual_snapshot__isnull=False) | Q(verification_qrs__isnull=False)
        ).exists()
        or AuditLog.objects.using(using).filter(event_type='signature.created').filter(
            Q(meeting=meeting) | Q(metadata__meeting_id=meeting.pk)
            | Q(target_type='attendance', target_id__in=meeting.attendees.annotate(
                audit_id=Cast('pk', output_field=CharField())).values('audit_id'))
        ).exists()
    )


def _snapshot(actor_id, meeting):
    using = meeting._state.db
    queries = {
        'attendance': Attendance.objects.filter(meeting=meeting),
        'historical_rosters': HistoricalRoster.objects.filter(meeting=meeting),
        'qr_sessions': QRSession.objects.filter(meeting=meeting),
        'qr_usages': QRUsage.objects.filter(qr_session__meeting=meeting),
    }
    rows = {name: list(query.using(using).order_by('pk').values()) for name, query in queries.items()}
    counts = {name: len(items) for name, items in rows.items()}
    document = Meeting.objects.using(using).filter(pk=meeting.pk).values().get()
    revision = salted_hmac(SALT, json.dumps([document, rows], default=str, sort_keys=True),
                           algorithm='sha256').hexdigest()
    return {'actor': actor_id, 'meeting': meeting.pk, 'team': meeting.department_id,
            'revision': revision}, counts, rows


def prepare(actor, meeting):
    from .document_views import managed_by

    if not managed_by(actor, meeting.department) or not eligible(meeting):
        raise PermissionDenied('This meeting cannot be deleted.')
    try:
        claims, counts, _ = _snapshot(actor.pk, meeting)
    except Meeting.DoesNotExist:
        raise DeletionChanged('The meeting is no longer available.') from None
    return signing.dumps(claims, salt=SALT), counts


def delete_meeting(actor, meeting, confirmation):
    from .document_views import is_global_admin, managed_by

    using = meeting._state.db
    with transaction.atomic(using=using):
        lock_departments([meeting.department_id], using)
        locked = Meeting.objects.using(using).select_for_update().filter(pk=meeting.pk).first()
        if locked is None or locked.department_id != meeting.department_id:
            raise DeletionChanged('The meeting changed. Review it before confirming again.')
        _lock_user_row(actor.pk, using)
        current_actor = User.objects.using(using).filter(pk=actor.pk).first()
        # Also serialize direct role updates that do not take the Team lock.
        membership = Membership.objects.using(using).select_for_update().filter(
            user_id=actor.pk, department_id=locked.department_id).first()
        if (current_actor is None or not managed_by(current_actor, locked.department)
                or not (is_global_admin(current_actor) or (membership and membership.role == 'AP'))):
            raise PermissionDenied('You are not authorized to delete meetings for this Team.')
        list(QRSession.objects.using(using).select_for_update().filter(meeting=locked).order_by('pk'))
        list(Attendance.objects.using(using).select_for_update().filter(meeting=locked).order_by('pk'))
        if not eligible(locked):
            raise DeletionChanged('This meeting is no longer eligible for deletion.')
        reviewed = signing.loads(confirmation, salt=SALT, max_age=600)
        claims, counts, rows = _snapshot(actor.pk, locked)
        if reviewed != claims:
            raise DeletionChanged('The meeting or its related records changed. Review before confirming again.')
        scope = {
            Meeting: {locked.pk},
            Attendance: {row['id'] for row in rows['attendance']},
            HistoricalRoster: {row['id'] for row in rows['historical_rosters']},
        }
        marker = _scope.set((using, scope))
        try:
            record(current_actor, 'meeting.deleted', locked, locked.department, {
                'meeting_id': locked.pk, 'previous_status': locked.status, 'affected_counts': counts,
            }, using=using)
            HistoricalRoster.objects.using(using).filter(pk__in=scope[HistoricalRoster]).delete()
            locked.delete(using=using)
        finally:
            _scope.reset(marker)
