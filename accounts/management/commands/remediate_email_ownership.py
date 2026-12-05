"""Run with writers and mail workers stopped. A manifest never prints addresses."""
import json
from collections import Counter, defaultdict
from pathlib import Path

from allauth.account.models import EmailAddress, EmailConfirmation
from allauth.socialaccount.models import SocialAccount
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone
from django.utils.crypto import salted_hmac

from accounts.email_ownership import canonical_email, lock_owner, verified_owner, write_email
from accounts.models import EmailOwnershipChallenge, Invitation, InvitationDelivery, User, VerificationEmailDelivery
from accounts.verification_delivery import cancel


def fingerprint(value):
    return salted_hmac('verimeet.email-remediation.v1', json.dumps(value, default=str)).hexdigest()


def snapshot(user):
    rows = list(EmailAddress.objects.filter(user=user).order_by('pk').values_list(
        'pk', 'email', 'verified', 'primary',
    ))
    providers = list(SocialAccount.objects.filter(user=user, provider='google').order_by('pk')
                     .values_list('pk', 'uid'))
    expected = fingerprint([user.pk, user.email, user.session_version, user.is_active,
                            user.is_admin, user.is_superuser, user.is_staff, user.last_login,
                            user.email_reserved_at, user.google_email_blocked, user.google_email_hold,
                            user.google_email_proof, user.password, rows, providers])
    return rows, providers, expected


def normalized(value):
    try:
        return canonical_email(value) if value else None
    except ValidationError:
        return None


def report():
    groups = defaultdict(dict)
    counts = Counter(dict.fromkeys([
        'missing', 'multiple', 'duplicates', 'mixed_verification', 'mirror_mismatch',
        'google_inconsistent', 'google_cached_claim_mismatch',
        'google_reconciliation_required', 'google_reconciliation_unmarked', 'unverified',
        'unsupported', 'noncanonical', 'affected_admins',
        'confirmations', 'active_deliveries', 'pending_invitations',
    ], 0))
    states = {}
    for user in User.objects.order_by('pk').iterator():
        rows, providers, expected = snapshot(user)
        flags = set()
        if not rows and not (user.is_admin or user.is_superuser):
            flags.add('missing')
        if rows and not any(row[2] for row in rows):
            flags.add('unverified')
        keys = {normalized(value) for value in [user.email, *(row[1] for row in rows)]} - {None}
        if len(rows) > 1 or len(keys) > 1:
            flags.add('multiple')
        if (rows or user.email) and (len(rows) != 1 or rows[0][1] != user.email or not rows[0][3]):
            flags.add('mirror_mismatch')
        for value, verified in [(user.email, None), *((r[1], r[2]) for r in rows)]:
            key = normalized(value)
            if key:
                groups[key].setdefault(user.pk, set()).add(verified)
                if key != value:
                    flags.add('noncanonical')
            elif value or verified is not None:
                flags.add('unsupported')
        if providers and (flags or not rows or not rows[0][2] or user.google_email_blocked
                          or not user.google_email_proof):
            flags.add('google_inconsistent')
        if user.google_email_hold:
            flags.add('google_hold')
        if providers:
            if not verified_owner(user):
                flags.add('google_reconciliation_required')
                if not user.google_email_blocked:
                    flags.add('google_reconciliation_unmarked')
            snapshots = SocialAccount.objects.filter(user=user, provider='google').values_list('extra_data', flat=True)
            if not any(isinstance(data, dict) and normalized(data.get('email')) == user.email
                       for data in snapshots):
                flags.add('google_cached_claim_mismatch')
        states[user.pk] = (flags, rows, providers, expected, user.is_admin or user.is_superuser)

    duplicate_groups = []
    for key, owners in groups.items():
        if len(owners) > 1:
            duplicate_groups.append({'key': fingerprint(key), 'account_ids': sorted(owners)})
            counts['duplicates'] += 1
            if any(True in proof and any(False in peer for uid, peer in owners.items() if uid != pk)
                   for pk, proof in owners.items()):
                counts['mixed_verification'] += 1
            for pk in owners:
                states[pk][0].add('duplicate')
                if states[pk][2]:
                    states[pk][0].add('google_inconsistent')

    accounts = []
    affected_ids = set()
    for pk, (flags, rows, providers, expected, admin) in states.items():
        if not flags:
            continue
        affected_ids.add(pk)
        counts.update(flag for flag in flags if flag != 'duplicate')
        counts['affected_admins'] += admin
        accounts.append({'id': pk, 'expected': expected, 'flags': sorted(flags),
                         'address_ids': [row[0] for row in rows], 'google': bool(providers)})
    counts['confirmations'] = EmailConfirmation.objects.filter(email_address__user_id__in=affected_ids).count()
    counts['active_deliveries'] = VerificationEmailDelivery.objects.filter(
        original_user_id__in=affected_ids, status__in=('pending', 'processing'),
    ).count()
    affected_keys = {key for key, owners in groups.items() if affected_ids.intersection(owners)}
    invitations = [
        {'id': row.pk, 'expected': invitation_fingerprint(row)}
        for row in Invitation.objects.filter(accepted=False, expires_at__gt=timezone.now())
        if normalized(row.email) in affected_keys
    ]
    counts['pending_invitations'] = len(invitations)
    return {'counts': dict(counts), 'accounts': accounts, 'duplicate_groups': duplicate_groups,
            'invitations': invitations}


def invitation_fingerprint(row):
    return fingerprint([row.pk, row.email, row.department_id, row.token, row.accepted, row.expires_at])


@transaction.atomic
def apply_manifest(manifest):
    if not isinstance(manifest, dict) or not isinstance(manifest.get('actions'), list):
        raise CommandError('An approved manifest must contain an actions list.')
    actions = manifest['actions']
    if any(not isinstance(item, dict) or type(item.get('id')) is not int or item['id'] < 1 for item in actions):
        raise CommandError('Approved account actions require positive integer account IDs.')
    ids = [item['id'] for item in actions]
    if not ids or len(set(ids)) != len(ids):
        raise CommandError('Provide distinct approved account IDs.')
    users = {pk: lock_owner(pk) for pk in sorted(ids)}
    approved = {}
    for item in actions:
        user = users[item['id']]
        rows, providers, expected = snapshot(user)
        if expected != item['expected']:
            raise CommandError(f'Account {user.pk} has changed. Repeat preflight.')
        if any(not normalized(value) for value in [r[1] for r in rows] + ([user.email] if user.email else [])):
            raise CommandError(f'Account {user.pk} has an unsupported email. Resolve by operator review.')
        action = item['action']
        if action == 'reset' and not providers:
            approved[user.pk] = (action, '')
        elif action == 'google_hold' and len(providers) == 1:
            source_user = users[item['source_user_id']]
            source_id = item.get('source_address_id')
            if source_id is None:
                value = source_user.email
            else:
                source = EmailAddress.objects.get(pk=source_id, user=source_user)
                value = source.email
            approved[user.pk] = (action, canonical_email(value))
        elif (action == 'google_release_hold' and len(providers) == 1 and user.google_email_hold
              and user.google_email_blocked and not user.google_email_proof and user.email_reserved_at
              and len(rows) == 1 and rows[0][1] == user.email and not rows[0][2] and rows[0][3]):
            approved[user.pk] = (action, '')
        else:
            raise CommandError(f'Invalid approved action for account {user.pk}.')

    if report()['counts']['unsupported']:
        raise CommandError('Unsupported existing email formats require operator review before cleanup.')
    for pk, (_, target) in approved.items():
        if not target:
            continue
        for value in list(User.objects.exclude(pk__in=ids).values_list('email', flat=True)) + list(
            EmailAddress.objects.exclude(user_id__in=ids).values_list('email', flat=True)
        ):
            if normalized(value) == target:
                raise CommandError(f'Google hold for account {pk} conflicts with an unapproved account.')
    holds = [address for _, address in approved.values() if address]
    if len(set(holds)) != len(holds):
        raise CommandError('Google hold addresses must be distinct.')

    for pk, user in users.items():
        cancel(VerificationEmailDelivery.objects.filter(original_user_id=pk))
        EmailOwnershipChallenge.objects.filter(user=user, consumed_at__isnull=True).update(consumed_at=timezone.now())
        action, _ = approved[pk]
        user.google_email_blocked = action != 'reset'
        user.google_email_hold = action == 'google_hold'
        write_email(user, '', verified=False)
    for pk, (_, target) in approved.items():
        if target:
            write_email(users[pk], target, verified=False)

    from accounts.audit import record
    for pk, user in users.items():
        record(None, 'user.email_remediated', user, metadata={
            'action': approved[pk][0],
        })

    for item in manifest.get('invitations', []):
        old = Invitation.objects.select_for_update().get(pk=item['id'])
        if old.accepted or invitation_fingerprint(old) != item['expected']:
            raise CommandError('An approved invitation has changed. Repeat preflight.')
        replacement = Invitation.objects.create(
            email=canonical_email(item['reissue_to']), department_id=old.department_id,
            inviter_id=old.inviter_id, role=old.role,
        )
        InvitationDelivery.objects.create(invitation=replacement)
        record(None, 'invitation.revoked', old, old.department)
        record(None, 'invitation.created', replacement, replacement.department)
        old.delete()


class Command(BaseCommand):
    help = 'Inspect ownership or apply an explicitly approved email cleanup manifest during a writer freeze.'

    def add_arguments(self, parser):
        parser.add_argument('--dry-run', action='store_true')
        parser.add_argument('--apply-manifest', type=Path)
        parser.add_argument('--confirm-writers-paused', action='store_true')

    def handle(self, *args, **options):
        from django.db import connection
        from django.db.migrations.recorder import MigrationRecorder
        from accounts.email_schema import schema_problems

        if ('accounts', '0012_email_ownership_constraints') in MigrationRecorder(connection).applied_migrations():
            if problems := schema_problems(connection):
                raise CommandError(f'Ownership schema failed: {problems}. Run check_email_ownership --help.')
        path = options['apply_manifest']
        if not path or options['dry_run']:
            self.stdout.write(json.dumps(report(), indent=2))
            return
        if not options['confirm_writers_paused']:
            raise CommandError('Explicit writer-freeze confirmation is required.')
        try:
            apply_manifest(json.loads(path.read_text(encoding='utf-8')))
        except (KeyError, ValueError, ValidationError, User.DoesNotExist, EmailAddress.DoesNotExist,
                Invitation.DoesNotExist) as exc:
            raise CommandError('Invalid or stale approval manifest. Repeat preflight.') from exc
        self.stdout.write('Approved email remediation applied.')
