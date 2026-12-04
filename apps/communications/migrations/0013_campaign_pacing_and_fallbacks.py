from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("communications", "0012_receive_messages_by_default"),
    ]

    operations = [
        migrations.AddField(
            model_name="bulkcampaign",
            name="message_gap_min",
            field=models.PositiveIntegerField(default=0),
        ),
        migrations.AddField(
            model_name="bulkcampaign",
            name="message_gap_max",
            field=models.PositiveIntegerField(default=0),
        ),
        migrations.AddField(
            model_name="bulkcampaign",
            name="run_token",
            field=models.CharField(blank=True, default="", max_length=36),
        ),
        migrations.AddField(
            model_name="bulkcampaign",
            name="variable_fallbacks",
            field=models.JSONField(blank=True, default=dict),
        ),
    ]
