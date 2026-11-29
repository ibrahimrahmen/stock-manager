from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("inventory", "0117_offer_fingerprint_image"),
    ]

    operations = [
        migrations.CreateModel(
            name="DeciderFeedback",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True,
                                           serialize=False, verbose_name="ID")),
                ("conv_id", models.BigIntegerField(db_index=True)),
                ("sender_name", models.CharField(blank=True, max_length=120)),
                ("intent", models.CharField(blank=True, max_length=40)),
                ("suggestion", models.TextField(blank=True)),
                ("verdict", models.CharField(
                    choices=[("ok", "Correct"), ("bad", "Faux")], max_length=8)),
                ("note", models.CharField(blank=True, max_length=300)),
                ("by_user", models.CharField(blank=True, max_length=120)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
            ],
            options={
                "ordering": ["-created_at"],
            },
        ),
        migrations.AddIndex(
            model_name="deciderfeedback",
            index=models.Index(fields=["conv_id", "-created_at"],
                               name="inv_decfb_conv_created_idx"),
        ),
    ]
