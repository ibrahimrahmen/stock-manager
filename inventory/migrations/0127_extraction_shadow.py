from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ("inventory", "0126_campstore_sales_page"),
    ]

    operations = [
        migrations.CreateModel(
            name="ExtractionShadow",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True,
                                        serialize=False, verbose_name="ID")),
                ("convo_hash", models.CharField(db_index=True, max_length=32)),
                ("convo_text", models.TextField(blank=True, default="")),
                ("haiku", models.JSONField(blank=True, null=True)),
                ("luna", models.JSONField(blank=True, null=True)),
                ("luna_model", models.CharField(blank=True, default="", max_length=60)),
                ("luna_ms", models.IntegerField(default=0)),
                ("luna_error", models.CharField(blank=True, default="", max_length=300)),
                ("created_at", models.DateTimeField(auto_now_add=True, db_index=True)),
                ("conversation", models.ForeignKey(
                    blank=True, null=True,
                    on_delete=django.db.models.deletion.SET_NULL,
                    related_name="extraction_shadows",
                    to="inventory.messengerconversation")),
            ],
            options={"ordering": ["-created_at"]},
        ),
    ]
