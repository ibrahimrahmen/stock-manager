from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("inventory", "0127_extraction_shadow"),
    ]

    operations = [
        migrations.AddField(
            model_name="aiconversation",
            name="wa_id",
            field=models.CharField(blank=True, db_index=True, default="", max_length=32),
        ),
    ]
