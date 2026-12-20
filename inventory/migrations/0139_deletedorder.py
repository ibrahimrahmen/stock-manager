from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("inventory", "0138_unrecognizedphoto_wa_message_id"),
    ]

    operations = [
        migrations.CreateModel(
            name="DeletedOrder",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True,
                                           serialize=False, verbose_name="ID")),
                ("order_id", models.IntegerField(unique=True)),
                ("order_created_at", models.DateTimeField(db_index=True)),
                ("deleted_at", models.DateTimeField(auto_now_add=True)),
                ("deleted_by", models.CharField(blank=True, default="", max_length=150)),
                ("status", models.CharField(blank=True, default="", max_length=30)),
                ("phone", models.CharField(blank=True, default="", max_length=30)),
                ("page_name", models.CharField(blank=True, default="", max_length=150)),
                ("articles", models.TextField(blank=True, default="")),
                ("total", models.DecimalField(decimal_places=3, default=0, max_digits=12)),
                ("is_exchange", models.BooleanField(default=False)),
                ("ad_campaign_id", models.CharField(blank=True, db_index=True, default="", max_length=64)),
                ("ad_ad_id", models.CharField(blank=True, default="", max_length=64)),
                ("ad_source", models.CharField(blank=True, default="", max_length=20)),
            ],
            options={"ordering": ["-deleted_at"]},
        ),
    ]
