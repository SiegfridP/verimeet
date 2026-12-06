from django.contrib import admin
from accounts.admin import TeamFieldAdminMixin, TeamListFilter
from accounts.templatetags.terminology import audit_description
from core.display_time import format_pht_datetime
from .models import Meeting, Attendance, AuditLog
from django.db import transaction
from django.core.exceptions import PermissionDenied
from .templatetags.lifecycle_display import lifecycle_label


class LifecycleFilter(admin.SimpleListFilter):
    title = 'status'
    parameter_name = 'status__exact'

    def lookups(self, request, model_admin):
        return [(value, lifecycle_label(value)) for value, _ in Meeting.STATUS_CHOICES]

    def queryset(self, request, queryset):
        return queryset.filter(status=self.value()) if self.value() else queryset


class MeetingAdmin(TeamFieldAdminMixin, admin.ModelAdmin):
    actions = None
    list_display = ('title', 'team', 'lifecycle', 'created_at_pht', 'updated_at_pht')
    list_filter = (LifecycleFilter, ('department', TeamListFilter))
    list_select_related = True
    search_fields = ('title', 'minutes_content')

    @admin.display(description='Status', ordering='status')
    def lifecycle(self, obj):
        return lifecycle_label(obj.status)

    @admin.display(description='Created at', ordering='created_at')
    def created_at_pht(self, obj):
        return format_pht_datetime(obj.created_at)

    @admin.display(description='Updated at', ordering='updated_at')
    def updated_at_pht(self, obj):
        return format_pht_datetime(obj.updated_at)

    def save_model(self, request, obj, form, change):
        with transaction.atomic():
            previous = Meeting.objects.select_for_update().filter(pk=obj.pk).first() if change else None
            super().save_model(request, obj, form, change)
            changed = [name for name in ('title', 'minutes_content', 'department')
                       if previous and getattr(previous, name) != getattr(obj, name)]
            metadata = {'changed_fields': changed}
            if 'department' in changed:
                metadata.update(previous_department_id=previous.department_id,
                                new_department_id=obj.department_id)
            if not change or changed:
                AuditLog.objects.create(
                    user=request.user, meeting=obj, department=obj.department,
                    action='Edited draft meeting minutes' if change else 'Created meeting',
                    event_type='meeting.edited' if change else 'meeting.created',
                    target_type='meeting', target_id=str(obj.pk),
                    metadata=metadata,
                )

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def delete_model(self, request, obj):
        raise PermissionDenied('Use the confirmed meeting deletion workflow.')

    def delete_queryset(self, request, queryset):
        raise PermissionDenied('Use the confirmed meeting deletion workflow.')

    def get_readonly_fields(self, request, obj=None):
        if obj and obj.status in ('Finished', 'Archived'):
            return ['title', 'minutes_content', 'department', 'lifecycle', 'created_at_pht', 'updated_at_pht']
        fields = ['lifecycle', 'created_at_pht', 'updated_at_pht']
        if obj and obj.workflow_version == 2:
            fields.append('department')
        return fields

admin.site.register(Meeting, MeetingAdmin)
@admin.register(Attendance)
class AttendanceAdmin(admin.ModelAdmin):
    list_display = ('meeting', 'user', 'classification', 'has_signed')
    list_select_related = ('meeting', 'user')
    actions = None
    readonly_fields = tuple(field.name for field in Attendance._meta.fields)

    @admin.display(description='Attendance')
    def classification(self, obj):
        return 'Present' if obj.meeting.workflow_version == 2 else obj.status

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def save_model(self, request, obj, form, change):
        raise PermissionDenied('Attendance is read-only in Admin.')

    def delete_model(self, request, obj):
        raise PermissionDenied('Attendance is read-only in Admin.')

    def delete_queryset(self, request, queryset):
        raise PermissionDenied('Attendance is read-only in Admin.')


@admin.register(AuditLog)
class AuditLogAdmin(TeamFieldAdminMixin, admin.ModelAdmin):
    list_display = ('timestamp_pht', 'event_type', 'user', 'meeting', 'team')
    readonly_fields = ('timestamp_pht', 'action_description')
    list_filter = ('event_type', ('department', TeamListFilter))
    actions = None

    @admin.display(description='Timestamp', ordering='timestamp')
    def timestamp_pht(self, obj):
        return format_pht_datetime(obj.timestamp)

    @admin.display(description='Action')
    def action_description(self, obj):
        return audit_description(obj.action)

    def get_fields(self, request, obj=None):
        fields = super().get_fields(request, obj)
        return ['action_description' if field == 'action' else field
                for field in fields if field != 'action_description']

    def get_queryset(self, request):
        queryset = super().get_queryset(request)
        if request.user.is_superuser or request.user.is_admin:
            return queryset
        return queryset.filter(
            department__memberships__user=request.user,
            department__memberships__role='AP',
        ).distinct()

    def get_list_filter(self, request):
        if request.user.is_superuser or request.user.is_admin:
            return self.list_filter
        return ('event_type',)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
