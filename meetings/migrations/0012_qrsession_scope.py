from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('meetings', '0011_document_workflow')]

    operations = [
        migrations.AddField(
            model_name='qrsession',
            name='scope',
            field=models.CharField(choices=[('shared', 'Shared'), ('personal', 'Personal')],
                                   default='shared', editable=False, max_length=8),
        ),
        migrations.AddConstraint(
            model_name='qrsession',
            constraint=models.CheckConstraint(
                condition=models.Q(scope='shared') | models.Q(scope='personal', purpose='signing'),
                name='qr_session_valid_scope',
            ),
        ),
        migrations.AddIndex(
            model_name='qrsession',
            index=models.Index(fields=['meeting', 'created_by', 'expires_at'],
                               condition=models.Q(scope='personal', is_revoked=False),
                               name='qr_personal_session_lookup'),
        ),
    ]
