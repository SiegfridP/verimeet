from copy import copy

from django.contrib import admin
from core.display_time import format_pht_datetime
from django.contrib.auth.admin import GroupAdmin, UserAdmin
from django.contrib.auth.models import Group
from .models import User, Department, Membership
from django.db import transaction
from .audit import record
from django import forms
from django.db import models
from django.contrib.auth.forms import UserChangeForm
from .signatures import validate_signature_upload
from django.core import signing
from django.utils.safestring import SafeData, mark_safe
from allauth.account.models import EmailAddress
from allauth.socialaccount.models import SocialAccount


class OwnershipReadOnlyAdmin(admin.ModelAdmin):
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


def protect_email_admin():
    for protected_model in (EmailAddress, SocialAccount):
        if admin.site.is_registered(protected_model):
            admin.site.unregister(protected_model)
        admin.site.register(protected_model, OwnershipReadOnlyAdmin)


SECURITY_FLAGS = ('is_admin', 'is_superuser', 'is_staff', 'is_active')


def valid_security_snapshot(pk, baseline, target_pk):
    return (type(pk) is int and pk == target_pk and type(baseline) is dict
            and set(baseline) == {*SECURITY_FLAGS, 'session_version'}
            and all(type(baseline[field]) is bool for field in SECURITY_FLAGS)
            and type(baseline['session_version']) is int and baseline['session_version'] >= 0)


class SignatureUserChangeForm(UserChangeForm):
    security_state = forms.CharField(required=False, widget=forms.HiddenInput)
    confirm_account_status = forms.BooleanField(required=False,
        label='I confirm this account status change and session revocation.')
    # A bounded FileField validates before saving; storage enforces the same
    # policy even when callers bypass forms or model full_clean().
    signature_image = forms.FileField(required=False, widget=forms.FileInput,
                                      validators=[validate_signature_upload])

    class Meta(UserChangeForm.Meta):
        model = User

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk:
            self.fields.pop('signature_image', None)
            flags = (*SECURITY_FLAGS, 'session_version')
            self.security_initial = {field: getattr(self.instance, field) for field in flags}
            self.fields['security_state'].initial = signing.dumps(
                [self.instance.pk, self.security_initial], salt='admin-security-state')
            if self.is_bound:
                try:
                    snapshot = signing.loads(self.data.get('security_state', ''),
                                             salt='admin-security-state', max_age=3600)
                    if type(snapshot) is not list or len(snapshot) != 2:
                        raise signing.BadSignature()
                    pk, baseline = snapshot
                    if not valid_security_snapshot(pk, baseline, self.instance.pk):
                        raise signing.BadSignature()
                    self.security_initial = baseline
                    # Compare posted flags to what the administrator actually saw.
                    self.initial.update(baseline)
                except (signing.BadSignature, ValueError, TypeError):
                    self.security_initial = None

    def clean(self):
        data = super().clean()
        if self.instance.pk and getattr(self, 'security_initial', None) is None:
            self.add_error('security_state', 'Refresh this account before editing security state.')
        baseline = getattr(self, 'security_initial', None)
        if (self.instance.pk and baseline is not None and 'is_active' in self.fields
                and data.get('is_active') != baseline['is_active'] and not data.get('confirm_account_status')):
            self.add_error('confirm_account_status', 'Confirm the account status change.')
        return data

class TeamListFilter(admin.RelatedFieldListFilter):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.title = 'team'


class TeamFieldAdminMixin:
    @admin.display(description='Team', ordering='department')
    def team(self, obj):
        return obj.department

    def get_form(self, request, obj=None, **kwargs):
        form = super().get_form(request, obj, **kwargs)
        form._meta.labels = {**(form._meta.labels or {}), 'department': 'Team'}
        if 'department' in form.base_fields:
            form.base_fields['department'].label = 'Team'
        return form


class TeamPermissionLabelsMixin:
    def formfield_for_manytomany(self, db_field, request, **kwargs):
        field = super().formfield_for_manytomany(db_field, request, **kwargs)
        if field is not None and db_field.name in ('permissions', 'user_permissions'):
            original_label = field.label_from_instance

            def label(permission):
                content_type = permission.content_type
                if content_type.app_label == 'accounts' and content_type.model == 'department':
                    name = permission.name
                    for verb in ('add', 'change', 'delete', 'view'):
                        if name == f'Can {verb} department':
                            name = f'Can {verb} team'
                            break
                    return f'{content_type.app_label.title()} | team | {name}'
                return original_label(permission)

            field.label_from_instance = label
        return field


class VeriMeetGroupAdmin(TeamPermissionLabelsMixin, GroupAdmin):
    pass


admin.site.unregister(Group)
admin.site.register(Group, VeriMeetGroupAdmin)


@admin.register(Department)
class DepartmentAdmin(admin.ModelAdmin):
    list_display = ('name', 'contact_email', 'is_active', 'created_at_pht')
    search_fields = ('name',)

    @staticmethod
    def _team_options(context):
        options = copy(context['opts'])
        options.verbose_name = 'team'
        options.verbose_name_plural = 'teams'
        context['opts'] = options
        context['title'] = str(context['title']).replace('department', 'team', 1)
        if 'cl' in context:
            context['cl'].opts = options

    def changelist_view(self, request, extra_context=None):
        response = super().changelist_view(request, extra_context)
        if getattr(response, 'context_data', None) and 'cl' in response.context_data:
            self._team_options(response.context_data)
        return response

    def render_change_form(self, request, context, *args, **kwargs):
        response = super().render_change_form(request, context, *args, **kwargs)
        self._team_options(response.context_data)
        return response

    def get_form(self, request, obj=None, **kwargs):
        kwargs.setdefault('error_messages', {
            'name': {'unique': 'A team with this name already exists.'},
        })
        return super().get_form(request, obj, **kwargs)

    def message_user(self, request, message, *args, **kwargs):
        if str(message).startswith('The department '):
            updated = str(message).replace('The department ', 'The team ', 1)
            message = mark_safe(updated) if isinstance(message, SafeData) else updated
        return super().message_user(request, message, *args, **kwargs)

    @admin.display(description='Created at', ordering='created_at')
    def created_at_pht(self, obj):
        return format_pht_datetime(obj.created_at)

    def save_model(self, request, obj, form, change):
        with transaction.atomic():
            super().save_model(request, obj, form, change)
            if not change or form.changed_data:
                record(request.user, 'department.updated' if change else 'department.created',
                       obj, obj, {'changed_fields': sorted(form.changed_data)})

    actions = ['delete_departments_confirmed']

    def get_actions(self, request):
        actions = super().get_actions(request)
        actions.pop('delete_selected', None)
        return actions

    def has_delete_permission(self, request, obj=None):
        from .department_deletion import authorized
        return authorized(request.user) and super().has_delete_permission(request, obj)

    def delete_model(self, request, obj):
        from django.core.exceptions import PermissionDenied
        raise PermissionDenied('Use the confirmed Team deletion workflow.')

    def delete_queryset(self, request, queryset):
        from django.core.exceptions import PermissionDenied
        raise PermissionDenied('Use the confirmed Team deletion workflow.')

    @admin.action(description='Permanently delete selected Teams', permissions=['delete'])
    def delete_departments_confirmed(self, request, queryset):
        from django.core.exceptions import PermissionDenied
        from .views import department_deletion_confirmation
        if not self.admin_site.has_permission(request) or not self.has_delete_permission(request):
            raise PermissionDenied
        return department_deletion_confirmation(request,
            list(queryset.values_list('pk', flat=True)), queryset.db, admin_action=True)

    def delete_view(self, request, object_id, extra_context=None):
        from django.core.exceptions import PermissionDenied
        from django.views.decorators.csrf import csrf_protect
        from .views import department_deletion_confirmation
        obj = self.get_object(request, object_id)
        if obj is None or not self.admin_site.has_permission(request) or not self.has_delete_permission(request, obj):
            raise PermissionDenied
        return csrf_protect(department_deletion_confirmation)(
            request, [obj.pk], obj._state.db, admin_action=True)


@admin.register(User)
class CustomUserAdmin(TeamFieldAdminMixin, TeamPermissionLabelsMixin, UserAdmin):
    readonly_fields = ('signature_status', 'is_admin', 'is_superuser', 'email')

    @admin.display(description='Signature status')
    def signature_status(self, obj):
        return 'Validated' if obj.signature_validated else 'Not validated'
    form = SignatureUserChangeForm
    # Generic file widgets must never ask private storage for a public URL.
    formfield_overrides = {models.ImageField: {'widget': forms.FileInput}}
    list_display = ('username', 'email', 'team', 'is_admin')
    list_filter = (('department', TeamListFilter), 'is_admin')
    list_select_related = True
    fieldsets = UserAdmin.fieldsets + (
        ('VeriMeet SaaS Roles & Crypto', {
            'fields': ('department', 'is_admin', 'signature_status', 'confirm_account_status', 'security_state', 'public_key', 'private_key')
        }),
    )
    def save_model(self, request, obj, form, change):
        with transaction.atomic():
            from .account_status import lock_accounts, change_account_status
            from django.core.exceptions import PermissionDenied
            from meetings.roster import lock_user_scope
            account_ids = [request.user.pk] + ([obj.pk] if change else [])
            # The full model save can touch roster scope even on privilege-only edits.
            lock_user_scope(account_ids, extra_departments=[obj.department_id])
            lock_accounts(account_ids)
            previous = User.objects.select_for_update().filter(pk=obj.pk).first() if change else None
            previous_memberships = set(Membership.objects.filter(user_id=obj.pk).values_list('pk', flat=True)) if change else set()
            if previous:
                baseline = getattr(form, 'security_initial', None)
                if (not valid_security_snapshot(obj.pk, baseline, previous.pk)
                        or previous.is_active != baseline['is_active']
                        or previous.session_version != baseline['session_version']):
                    raise PermissionDenied('Account security state changed. Refresh before editing.')
                for field in ('is_admin', 'is_superuser', 'is_staff'):
                    if field not in form.changed_data:
                        setattr(obj, field, getattr(previous, field))
                    else:
                        baseline = getattr(form, 'security_initial', None)
                        if baseline is None or baseline[field] != getattr(previous, field):
                            raise PermissionDenied('Privileges changed. Refresh before editing.')
                # Status editing must not restore a password hash from a stale form.
                if 'password' not in form.changed_data:
                    obj.password = previous.password
                if obj.is_active != baseline['is_active']:
                    if not form.cleaned_data.get('confirm_account_status'):
                        raise PermissionDenied('Explicit status confirmation required.')
                    if previous.is_admin or previous.is_superuser or obj.is_admin or obj.is_superuser:
                        raise PermissionDenied('Global Admin accounts are protected.')
                    change_account_status(request.user, obj.pk, obj.is_active,
                                          expected_active=baseline['is_active'], expected_version=baseline['session_version'])
                else:
                    obj.is_active = previous.is_active
                obj.session_version = User.objects.values_list('session_version', flat=True).get(pk=obj.pk)
            super().save_model(request, obj, form, change)
            for membership in Membership.objects.filter(user=obj).exclude(pk__in=previous_memberships):
                record(request.user, 'membership.added', membership, membership.department,
                       {'user_id': obj.pk, 'new_role': membership.role})

    def delete_model(self, request, obj):
        with transaction.atomic():
            for membership in Membership.objects.filter(user=obj):
                record(request.user, 'membership.removed', membership, membership.department,
                       {'user_id': obj.pk, 'previous_role': membership.role})
            super().delete_model(request, obj)

    def delete_queryset(self, request, queryset):
        with transaction.atomic():
            for obj in queryset:
                self.delete_model(request, obj)
