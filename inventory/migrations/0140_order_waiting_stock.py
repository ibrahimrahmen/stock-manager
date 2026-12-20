from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("inventory", "0139_deletedorder"),
    ]

    operations = [
        migrations.AddField(
            model_name="order",
            name="waiting_stock_at",
            field=models.DateTimeField(blank=True, db_index=True, null=True),
        ),
        migrations.AddField(
            model_name="order",
            name="waiting_stock_note",
            field=models.CharField(blank=True, default="", max_length=400),
        ),
    ]
