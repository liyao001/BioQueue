from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("QueueDB", "0057_api_idempotency"),
    ]

    operations = [
        migrations.AddField(
            model_name="protocollist",
            name="hooks",
            field=models.TextField(blank=True, default=""),
        ),
        migrations.AddField(
            model_name="job",
            name="hooks_state",
            field=models.SmallIntegerField(
                choices=[(0, "No hooks owed"), (1, "Hooks owed"), (2, "Hooks running")],
                default=0,
                editable=False,
            ),
        ),
    ]
