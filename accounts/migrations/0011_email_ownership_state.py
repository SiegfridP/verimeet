from django.db import migrations, models
import django.db.models.deletion
from django.db.models import F


def initialize_email_state(apps, editor):
    from accounts.email_normalization import invitation_recipient_key

    alias = editor.connection.alias
    users = apps.get_model('accounts', 'User').objects.using(alias)
    social = apps.get_model('socialaccount', 'SocialAccount').objects.using(alias)
    models.QuerySet.update(users.filter(pk__in=social.filter(provider='google').values('user_id')),
        google_email_blocked=True, session_version=F('session_version') + 1,
    )
    invitations = apps.get_model('accounts', 'Invitation').objects.using(alias)
    batch = []
    for invitation in invitations.only('id', 'email').iterator(chunk_size=500):
        invitation.recipient_key = invitation_recipient_key(invitation.email)
        batch.append(invitation)
        if len(batch) == 500:
            invitations.bulk_update(batch, ['recipient_key'])
            batch.clear()
    if batch:
        invitations.bulk_update(batch, ['recipient_key'])


class Migration(migrations.Migration):
    dependencies = [('accounts', '0010_verificationemaildelivery'),
                    ('socialaccount', '0006_alter_socialaccount_extra_data')]
    operations = [
        migrations.AddField('user', 'email_reserved_at', models.DateTimeField(null=True, editable=False)),
        migrations.AddField('user', 'google_email_blocked', models.BooleanField(default=False, editable=False)),
        migrations.AddField('user', 'google_email_hold', models.BooleanField(default=False, editable=False)),
        migrations.AddField('user', 'google_email_proof',
                            models.CharField(max_length=64, blank=True, editable=False)),
        migrations.AddField('invitation', 'recipient_key',
                            models.CharField(max_length=254, blank=True, db_index=True, editable=False)),
        migrations.RunPython(initialize_email_state, migrations.RunPython.noop),
        migrations.CreateModel(
            name='EmailOwnershipChallenge',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('purpose', models.CharField(max_length=12)),
                ('target', models.EmailField(max_length=254)),
                ('address_id_at_issue', models.PositiveBigIntegerField(null=True)),
                ('session_version', models.PositiveBigIntegerField()),
                ('security_hash', models.CharField(max_length=128)),
                ('expires_at', models.DateTimeField()),
                ('consumed_at', models.DateTimeField(null=True)),
                ('user', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, to='accounts.user')),
            ],
        ),
        migrations.AddField('verificationemaildelivery', 'challenge', models.OneToOneField(
            null=True, on_delete=django.db.models.deletion.SET_NULL, to='accounts.emailownershipchallenge')),
        migrations.RemoveConstraint('verificationemaildelivery', 'verify_one_active'),
        migrations.AddConstraint('verificationemaildelivery', models.UniqueConstraint(
            fields=['original_address_id'],
            condition=models.Q(status__in=['pending', 'processing'], challenge__isnull=True),
            name='verify_one_active')),
    ]
