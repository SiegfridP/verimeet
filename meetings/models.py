from django.db import models, router, transaction
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models.expressions import Col
from django.db.models.lookups import In
from accounts.models import Department, User
from .evidence_objects import PrivateEvidenceObject  # Register private storage model.

class MeetingQuerySet(models.QuerySet):
    def update(self, **kwargs):
        from django.db.models import F
        from .workflow import DOCUMENT

        if not kwargs:
            return super().update(**kwargs)
        # Preserve the internal row-lock no-op used by attendance and roster guards.
        if (set(kwargs.keys()) == {'status'}
                and isinstance(kwargs['status'], F) and kwargs['status'].name == 'status'):
            return super().update(**kwargs)
        if {'workflow_version', 'draft_roster'} & kwargs.keys():
            raise ValidationError('Use the document workflow to update redesigned minutes.')

        source = self._chain()
        source._for_write = True
        using = source.db
        pk_column = Col(source.query.get_initial_alias(), self.model._meta.pk)
        with transaction.atomic(using=using):
            rows = list(source.order_by().values_list(pk_column, 'department_id'))
            if not rows:
                return 0
            pks = [pk for pk, _ in rows]
            dept_ids = {dept_id for _, dept_id in rows}
            target_dept = kwargs.get('department_id', kwargs.get('department'))
            if target_dept is not None:
                target_dept_id = getattr(target_dept, 'pk', target_dept)
                if not isinstance(target_dept_id, int):
                    raise ValidationError('Meeting department reassignment requires a concrete department.')
                dept_ids.add(target_dept_id)
            from .roster import lock_departments
            lock_departments(dept_ids, using)
            locked = list(
                Meeting.objects.using(using)
                .select_for_update()
                .filter(pk__in=pks)
                .order_by('pk')
                .values('pk', 'status', 'workflow_version', 'department_id')
            )
            if any(row['department_id'] not in dept_ids for row in locked):
                raise ValidationError('Meeting department changed during update. Retry.')

            frozen_pks = list(source.filter(In(pk_column, pks)).order_by().values_list(pk_column, flat=True))
            if not frozen_pks:
                return 0
            frozen_set = set(frozen_pks)
            locked_frozen = [row for row in locked if row['pk'] in frozen_set]

            if 'status' in kwargs:
                value = kwargs['status']
                if not isinstance(value, str) or any(row['status'] != value for row in locked_frozen):
                    raise ValidationError('Finalize through Meeting.save(), not queryset update.')
            if {'title', 'minutes_content', 'department', 'department_id'} & kwargs.keys():
                if any(row['workflow_version'] == DOCUMENT for row in locked_frozen):
                    raise ValidationError('Use the document workflow to update redesigned minutes.')
                if any(row['status'] in ('Finished', 'Archived') for row in locked_frozen):
                    raise ValidationError('Finalized document content is immutable.')

            target_qs = source.using(using)
            target_qs.query.clear_where()
            target_qs.query.reset_refcounts({})
            target_qs.query.add_q(models.Q(In(pk_column, frozen_pks)))
            return models.QuerySet.update(target_qs, **kwargs)

    def bulk_update(self, objs, fields, batch_size=None):
        from .workflow import DOCUMENT

        objs = list(objs)
        fields_set = set(fields)
        if not objs or not fields_set:
            return super().bulk_update(objs, fields, batch_size=batch_size)
        if {'workflow_version', 'draft_roster'} & fields_set:
            raise ValidationError('Use the document workflow to update redesigned minutes.')
        if 'status' in fields_set:
            raise ValidationError('Finalize through Meeting.save(), not bulk_update.')

        if {'title', 'minutes_content', 'department', 'department_id'} & fields_set:
            pks = [obj.pk for obj in objs if obj.pk is not None]
            if len(pks) != len(objs):
                raise ValidationError('Cannot bulk_update unsaved Meeting records.')
            using = self._db or router.db_for_write(self.model)
            moving = bool({'department', 'department_id'} & fields_set)
            with transaction.atomic(using=using):
                rows = list(
                    Meeting.objects.using(using)
                    .filter(pk__in=pks)
                    .values_list('pk', 'department_id')
                    .order_by('pk')
                )
                dept_ids = {dept_id for _, dept_id in rows}
                if moving:
                    for obj in objs:
                        if not isinstance(obj.department_id, int):
                            raise ValidationError('Meeting department reassignment requires a concrete department.')
                        dept_ids.add(obj.department_id)
                from .roster import lock_departments
                lock_departments(dept_ids, using)
                locked = list(
                    Meeting.objects.using(using)
                    .select_for_update()
                    .filter(pk__in=pks)
                    .order_by('pk')
                    .values('pk', 'status', 'workflow_version', 'department_id')
                )
                if len(locked) != len(set(pks)) or any(row['department_id'] not in dept_ids for row in locked):
                    raise ValidationError('Meeting records changed during bulk_update. Retry.')
                if any(row['workflow_version'] == DOCUMENT for row in locked):
                    raise ValidationError('Use the document workflow to update redesigned minutes.')
                if any(row['status'] in ('Finished', 'Archived') for row in locked):
                    raise ValidationError('Finalized document content is immutable.')
                # Django implements bulk_update with CASE expressions. Here
                # the rows and concrete destinations have already been locked.
                target = models.QuerySet(self.model, query=self.query.chain(), using=using)
                pk_column = Col(target.query.get_initial_alias(), self.model._meta.pk)
                return target.filter(In(pk_column, pks)).bulk_update(objs, fields, batch_size=batch_size)

        return super().bulk_update(objs, fields, batch_size=batch_size)

    def bulk_create(self, objs, batch_size=None, ignore_conflicts=False, update_conflicts=False,
                    update_fields=None, unique_fields=None):
        if update_conflicts or update_fields or unique_fields:
            raise ValidationError('Conflict updates are not supported for Meeting bulk creation.')
        objs = list(objs)
        if any(obj.status != 'Draft' or obj.workflow_version != 1 or obj.draft_roster for obj in objs):
            raise ValidationError('Bulk creation supports Draft meetings only.')
        return super().bulk_create(objs, batch_size=batch_size, ignore_conflicts=ignore_conflicts)


class Meeting(models.Model):
    objects = MeetingQuerySet.as_manager()
    STATUS_CHOICES = [
        ('Draft', 'Draft (Editable)'),
        ('Finished', 'Finished (Locked for Signing)'),
        ('Archived', 'Archived (PDF Generated)'),
    ]

    department = models.ForeignKey(Department, on_delete=models.CASCADE)
    workflow_version = models.PositiveSmallIntegerField(default=1, editable=False)
    draft_roster = models.JSONField(default=list, blank=True, editable=False)
    title = models.CharField(max_length=200)
    minutes_content = models.TextField(blank=True, help_text="The actual HTML/Text of the minutes.")
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='Draft')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.title} ({self.department.name})"

    def clean(self):
        super().clean()
        if not self.pk:
            return

        using = self._state.db or 'default'
        orig = Meeting.objects.using(using).filter(pk=self.pk).values(
            'status', 'title', 'minutes_content', 'department_id'
        ).first()
        if not orig:
            return

        # Content immutability for finalized or archived meetings
        if orig['status'] in ('Finished', 'Archived'):
            if (
                self.title != orig['title']
                or self.minutes_content != orig['minutes_content']
                or self.department_id != orig['department_id']
            ):
                raise ValidationError("Finalized document content is immutable.")

        # Irreversible status transition rules
        orig_status = orig['status']
        new_status = self.status
        if orig_status == 'Draft':
            if new_status not in ('Draft', 'Finished'):
                raise ValidationError("Invalid status transition from Draft.")
        elif orig_status == 'Finished':
            if new_status not in ('Finished', 'Archived'):
                raise ValidationError("Invalid status transition from Finished.")
        elif orig_status == 'Archived':
            if new_status != 'Archived':
                raise ValidationError("Signing Locked documents cannot change status.")

    def save(self, *args, **kwargs):
        using = kwargs.get('using') or router.db_for_write(type(self), instance=self)
        with transaction.atomic(using=using):
            from .roster import lock_departments, capture_roster
            initial = type(self).objects.using(using).filter(pk=self.pk).values('status', 'department_id').first() if self.pk else None
            finalizing = self.status in ('Finished', 'Archived') and (initial is None or initial['status'] == 'Draft')
            archiving = self.status == 'Archived' and initial is not None and initial['status'] == 'Finished'
            guarded_departments = {self.department_id} | ({initial['department_id']} if initial else set())
            moving = initial is not None and initial['department_id'] != self.department_id
            if finalizing or archiving or moving:
                lock_departments(guarded_departments, using)
            previous = None
            if self.pk:
                previous = type(self).objects.using(using).select_for_update().filter(
                    pk=self.pk
                ).values('status', 'department_id', 'workflow_version', 'draft_roster').first()
                if previous and previous['department_id'] not in guarded_departments:
                    if finalizing:
                        raise ValidationError('Meeting department changed. Retry finalization.')
                    raise ValidationError('Meeting department changed. Retry the operation.')
                self.full_clean()
            from .workflow import DOCUMENT, LEGACY, MINIMUM_ATTENDANCE, global_admin_conflicts, writing
            from .roster import validate_entries
            if self.workflow_version not in (LEGACY, DOCUMENT):
                raise ValidationError('Unsupported workflow version.')
            if not writing() and ((previous and (
                    previous['workflow_version'] != self.workflow_version
                    or previous['draft_roster'] != self.draft_roster))
                    or (not previous and (self.workflow_version == DOCUMENT or self.draft_roster))):
                raise ValidationError('Use the document workflow to change the roster.')
            if self.workflow_version == DOCUMENT:
                validate_entries(self.draft_roster, DOCUMENT)
                if previous and previous['department_id'] != self.department_id:
                    raise ValidationError('The department is fixed for redesigned minutes.')
                if previous and not writing() and previous['status'] != self.status:
                    raise ValidationError('Use the document workflow to change lifecycle.')
                if previous and self.status in ('Draft', 'Finished') and not self.attendees.exists():
                    raise ValidationError(MINIMUM_ATTENDANCE)
            update_fields = kwargs.get('update_fields')
            writes_status = update_fields is None or 'status' in update_fields
            if (writes_status and self.status == 'Finished' and previous
                    and previous['status'] == 'Draft' and global_admin_conflicts(self, using, lock=True)):
                raise ValidationError('Reconcile Global Admin accounts before finalizing.')
            super().save(*args, **kwargs)
            if writes_status and self.status in ('Finished', 'Archived') and (previous is None or previous['status'] == 'Draft'):
                capture_roster(self, using)
            if (previous and previous['status'] == 'Finished'
                    and self.status == 'Archived' and writes_status):
                AuditLog.objects.using(using).create(
                    department_id=self.department_id,
                    meeting=self,
                    user=getattr(self, '_archive_actor', None),
                    action='Archived document',
                    event_type='meeting.archived',
                    target_type='meeting', target_id=str(self.pk),
                    metadata=getattr(self, '_archive_metadata', None) or {
                        'source': 'system',
                        'reason': 'No request actor available',
                        'meeting_id': self.pk,
                        'department_id': self.department_id,
                    },
                )


Meeting._meta.base_manager = Meeting.objects


class AttendanceQuerySet(models.QuerySet):
    def update(self, **kwargs):
        from .workflow import DOCUMENT, writing
        if {'meeting', 'meeting_id', 'user', 'user_id'} & kwargs.keys():
            raise ValidationError('Structural assignment updates require Attendance.save().')
        if writing() or not kwargs:
            return super().update(**kwargs)
        from django.db.models import F
        with transaction.atomic(using=self.db):
            targets = dict(self.values_list('pk', 'meeting_id'))
            meetings = Meeting.objects.using(self.db)
            for meeting_id in sorted(set(targets.values())):
                meetings.filter(pk=meeting_id).update(status=F('status'))
            frozen = self.filter(pk__in=targets)
            if frozen.filter(meeting__workflow_version=DOCUMENT).exists():
                raise ValidationError('Use the document workflow to update attendance.')
            return models.QuerySet.update(frozen, **kwargs)

    def bulk_create(self, objs, **kwargs):
        raise ValidationError('Use Attendance.save() for assignment creation.')


class Attendance(models.Model):
    objects = AttendanceQuerySet.as_manager()
    ATTENDANCE_STATUS_CHOICES = [
        ('Attended', 'Attended'),
        ('Late', 'Late'),
        ('Absent', 'Absent'),
    ]

    meeting = models.ForeignKey(Meeting, on_delete=models.CASCADE, related_name='attendees')
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    status = models.CharField(
        max_length=20,
        choices=ATTENDANCE_STATUS_CHOICES,
        default='Absent'
    )
    status_updated_at = models.DateTimeField(null=True, blank=True)
    annotation = models.TextField(blank=True, null=True, help_text="Appended under the signature.")
    has_signed = models.BooleanField(default=False)
    cryptographic_signature = models.TextField(blank=True, null=True)
    signed_at = models.DateTimeField(blank=True, null=True)

    class Meta:
        unique_together = ('meeting', 'user')

    def save(self, *args, **kwargs):
        using = kwargs.get('using') or self._state.db or 'default'
        with transaction.atomic(using=using):
            from .roster import guard_assignment
            from .workflow import DOCUMENT, writing
            guard_assignment(self, using)
            meeting_ids = {self.meeting_id}
            if self.pk:
                meeting_ids.update(type(self).objects.using(using).filter(pk=self.pk)
                                   .values_list('meeting_id', flat=True))
            if not writing():
                from django.db.models import F
                meetings = Meeting.objects.using(using)
                for meeting_id in sorted(meeting_ids - {None}):
                    meetings.filter(pk=meeting_id).update(status=F('status'))
                if meetings.filter(pk__in=meeting_ids, workflow_version=DOCUMENT).exists():
                    raise ValidationError('Use the document workflow to change attendance.')
            return super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.user.username} - {self.meeting.title} ({self.status})"

    @property
    def verification_qr(self):
        return self.verification_qrs.filter(is_revoked=False).first()

class ImmutableSnapshotQuerySet(models.QuerySet):
    def update(self, **kwargs):
        from django.core.exceptions import PermissionDenied
        raise PermissionDenied('Signing snapshots are immutable.')

    def bulk_update(self, *args, **kwargs):
        from django.core.exceptions import PermissionDenied
        raise PermissionDenied('Signing snapshots are immutable.')

    def bulk_create(self, *args, **kwargs):
        from django.core.exceptions import PermissionDenied
        raise PermissionDenied('Use the signing evidence service.')


class SigningVisualSnapshot(models.Model):
    attendance = models.OneToOneField(Attendance, on_delete=models.PROTECT, related_name='visual_snapshot')
    storage_identifier = models.CharField(max_length=36, unique=True, editable=False)
    content_sha256 = models.CharField(max_length=64, editable=False)
    byte_length = models.PositiveIntegerField(editable=False)
    width = models.PositiveIntegerField(editable=False)
    height = models.PositiveIntegerField(editable=False)
    captured_at = models.DateTimeField(auto_now_add=True)
    signer_name = models.CharField(max_length=300, editable=False)
    provenance = models.CharField(max_length=32, default='signing-current-png', editable=False)
    objects = ImmutableSnapshotQuerySet.as_manager()

    def save(self, *args, **kwargs):
        from django.core.exceptions import PermissionDenied
        if not self._state.adding or (self.pk and type(self).objects.filter(pk=self.pk).exists()):
            raise PermissionDenied('Signing snapshots are immutable.')
        # Never let Django's insert fallback update a concurrently inserted PK.
        kwargs['force_insert'] = True
        return super().save(*args, **kwargs)


class AuditLog(models.Model):
    department = models.ForeignKey(Department, on_delete=models.SET_NULL, null=True, blank=True)
    meeting = models.ForeignKey(Meeting, on_delete=models.SET_NULL, null=True, blank=True)
    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True)
    action = models.CharField(max_length=255) # e.g., "Changed status to Finished", "Signed Document"
    timestamp = models.DateTimeField(auto_now_add=True)
    event_type = models.CharField(max_length=64, default='legacy')
    metadata = models.JSONField(default=dict)
    target_type = models.CharField(max_length=64, blank=True)
    target_id = models.CharField(max_length=64, blank=True)

    @property
    def safe_metadata(self):
        allowed = {
            'operation_id', 'departments', 'affected_counts', 'evidence_bytes_retained',
            'format', 'export_scope', 'template_version', 'lifecycle_status', 'attendee_count',
            'source', 'reason', 'meeting_id', 'department_id', 'actor_id',
            'workflow_version', 'roster_version', 'payload_version', 'attestation_version',
            'required_count', 'signed_count', 'outstanding_count', 'outstanding_ids',
            'roster_basis', 'roster_added_ids', 'roster_removed_ids', 'changed_fields', 'added_ids',
            'removed_ids', 'added_count', 'removed_count',
            'participant_count', 'attendance_id', 'officer_id', 'previous_status',
            'new_status', 'method', 'signed_at', 'annotation_included', 'qr_session_id',
            'purpose', 'expires_at', 'verification_qr_id', 'previous_qr_id',
            'replacement_qr_id', 'previous_role', 'new_role', 'user_id',
            'previous_meeting_id', 'new_meeting_id', 'previous_officer_id',
            'new_officer_id', 'previous_department_id', 'new_department_id',
        }
        return {key: value for key, value in self.metadata.items() if key in allowed}

    def save(self, *args, **kwargs):
        if self._state.adding and self.event_type != 'legacy':
            # Retain stable identifiers without copying document or personal content.
            self.metadata = dict(self.metadata)
            for key, value in (('meeting_id', self.meeting_id),
                               ('department_id', self.department_id), ('actor_id', self.user_id)):
                if value is not None:
                    self.metadata.setdefault(key, value)
        super().save(*args, **kwargs)


class QRSessionQuerySet(models.QuerySet):
    identity_fields = {'meeting', 'meeting_id', 'created_by', 'created_by_id', 'purpose', 'token'}

    def update(self, **kwargs):
        if 'is_revoked' in kwargs and kwargs['is_revoked'] is not True:
            raise PermissionDenied('QR session revocation is irreversible.')
        if 'scope' in kwargs:
            raise PermissionDenied('Personal signing session identity is immutable.')
        if self.identity_fields & kwargs.keys():
            if self.filter(scope='personal').exists():
                raise PermissionDenied('Personal signing session identity is immutable.')
            return super(QRSessionQuerySet, self.exclude(scope='personal')).update(**kwargs)
        return super().update(**kwargs)

    def bulk_update(self, objs, fields, batch_size=None):
        if 'is_revoked' in fields:
            raise PermissionDenied('Use a queryset update to revoke QR sessions in bulk.')
        if {'scope', *self.identity_fields} & set(fields):
            raise PermissionDenied('Bulk updates to signing session identity are disabled.')
        return super().bulk_update(objs, fields, batch_size=batch_size)

    def bulk_create(self, objs, batch_size=None, ignore_conflicts=False, update_conflicts=False,
                    update_fields=None, unique_fields=None):
        if 'is_revoked' in (update_fields or ()):
            raise PermissionDenied('Bulk conflict updates cannot change QR session revocation.')
        if {'scope', *self.identity_fields} & set(update_fields or ()):
            raise PermissionDenied('Bulk conflict updates to signing session identity are disabled.')
        return super().bulk_create(objs, batch_size, ignore_conflicts, update_conflicts,
                                   update_fields, unique_fields)


class QRSession(models.Model):
    PURPOSE_ATTENDANCE = 'attendance'
    PURPOSE_SIGNING = 'signing'
    SHARED = 'shared'
    PERSONAL = 'personal'
    PURPOSE_CHOICES = [
        (PURPOSE_ATTENDANCE, 'Attendance'),
        (PURPOSE_SIGNING, 'Signing'),
    ]

    meeting = models.ForeignKey(Meeting, on_delete=models.CASCADE, related_name='qr_sessions')
    purpose = models.CharField(max_length=20, choices=PURPOSE_CHOICES)
    scope = models.CharField(max_length=8, choices=[(SHARED, 'Shared'), (PERSONAL, 'Personal')],
                             default=SHARED, editable=False)
    token = models.CharField(max_length=128, unique=True, db_index=True)
    created_by = models.ForeignKey(User, on_delete=models.CASCADE, related_name='created_qr_sessions')
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    is_revoked = models.BooleanField(default=False)
    revoked_at = models.DateTimeField(null=True, blank=True)
    revoked_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='revoked_qr_sessions'
    )

    objects = QRSessionQuerySet.as_manager()

    class Meta:
        ordering = ['-created_at']
        constraints = [models.CheckConstraint(
            condition=models.Q(scope='shared') | models.Q(scope='personal', purpose='signing'),
            name='qr_session_valid_scope',
        )]
        indexes = [models.Index(fields=['meeting', 'created_by', 'expires_at'],
                                condition=models.Q(scope='personal', is_revoked=False),
                                name='qr_personal_session_lookup')]

    def save(self, *args, **kwargs):
        fields = kwargs.get('update_fields')
        if fields is not None:
            fields = kwargs['update_fields'] = frozenset(fields)
        writes_revocation = fields is None or 'is_revoked' in fields
        # Leave unloaded values deferred so Django can omit them from the save.
        if writes_revocation and 'is_revoked' in self.__dict__ and type(self.is_revoked) is not bool:
            raise PermissionDenied('QR session revocation requires a Boolean value.')

        using = kwargs.get('using') or self._state.db or 'default'
        if self._state.adding:
            kwargs['force_insert'] = True
            return super().save(*args, **kwargs)
        with transaction.atomic(using=using):
            previous = type(self).objects.using(using).select_for_update().get(pk=self.pk)
            if writes_revocation and previous.is_revoked and self.is_revoked is False:
                raise PermissionDenied('QR session revocation is irreversible.')
            identity = {'meeting_id', 'created_by_id', 'purpose', 'token'}
            if fields is not None:
                identity = {field for field in identity if field in fields or field.removesuffix('_id') in fields}
            if (previous.scope != self.scope
                    or (self.scope == self.PERSONAL
                        and any(getattr(previous, field) != getattr(self, field) for field in identity))):
                raise PermissionDenied('Personal signing session identity is immutable.')
            return super().save(*args, **kwargs)

    def __str__(self):
        status = 'Revoked' if self.is_revoked else ('Expired' if self.is_expired else 'Active')
        return f"{self.meeting.title} - {self.get_purpose_display()} QR ({status})"

    @property
    def is_expired(self):
        from django.utils import timezone
        return timezone.now() > self.expires_at

    @property
    def is_active(self):
        return (not self.is_revoked) and (not self.is_expired)


class QRUsage(models.Model):
    qr_session = models.ForeignKey(QRSession, on_delete=models.CASCADE, related_name='usages')
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='qr_usages')
    used_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ('qr_session', 'user')

    def __str__(self):
        return f"{self.user.username} - {self.qr_session.purpose} on {self.qr_session.meeting.title}"


class VerificationQR(models.Model):
    """Batch 08: Individual signature verification QR code for a signed Attendance record.

    Completely separate from Batch 07 attendance/signing QRSession/QRUsage.
    Each QR belongs to exactly one Attendance record.
    The signer is the owner; the token proves their personal signed presence.
    """
    attendance = models.ForeignKey(
        Attendance,
        on_delete=models.CASCADE,
        related_name='verification_qrs',
    )
    token_hash = models.CharField(max_length=64, unique=True, db_index=True)
    encrypted_token = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)
    is_revoked = models.BooleanField(default=False)
    revoked_at = models.DateTimeField(null=True, blank=True)
    revoked_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='revoked_verification_qrs'
    )

    class Meta:
        ordering = ['-created_at']
        constraints = [
            models.UniqueConstraint(
                fields=['attendance'],
                condition=models.Q(is_revoked=False),
                name='unique_active_verification_qr_per_attendance'
            )
        ]

    def __str__(self):
        status = 'Revoked' if self.is_revoked else 'Active'
        return f"{self.attendance.meeting.title} — {self.attendance.user.username} Signature Verification QR ({status})"

    @property
    def is_active(self):
        return not self.is_revoked

    @property
    def meeting(self):
        return self.attendance.meeting

    @property
    def signer(self):
        return self.attendance.user


class HistoricalRoster(models.Model):
    meeting = models.OneToOneField(Meeting, on_delete=models.PROTECT, related_name='historical_roster')
    captured_at = models.DateTimeField(auto_now_add=True)
    version = models.PositiveSmallIntegerField(default=1, editable=False)
    entries = models.JSONField(default=list, editable=False)
    objects = ImmutableSnapshotQuerySet.as_manager()

    def clean(self):
        from .roster import validate_entries
        validate_entries(self.entries, self.version)

    def save(self, *args, **kwargs):
        from django.core.exceptions import PermissionDenied
        if not self._state.adding or not getattr(self, '_capture_authorized', False):
            raise PermissionDenied('Historical rosters are immutable; use finalization.')
        self.full_clean()
        kwargs['force_insert'] = True
        return super().save(*args, **kwargs)
