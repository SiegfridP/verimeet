from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('meetings', '0010_privateevidenceobject')]
    operations = [
        migrations.AddField('meeting', 'workflow_version',
                            models.PositiveSmallIntegerField(default=1, editable=False)),
        migrations.AddField('meeting', 'draft_roster',
                            models.JSONField(default=list, blank=True, editable=False)),
    ]
