from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    """« 📷 Photos non reconnues »: customer photos no model recognised, with
    each model's attempt, for the team to sort (owner 2026-12-12)."""

    dependencies = [
        ("inventory", "0133_fingerprint_view"),
    ]

    operations = [
        migrations.CreateModel(
            name="UnrecognizedPhoto",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True,
                                           serialize=False, verbose_name="ID")),
                ("conversation_id", models.IntegerField(db_index=True)),
                ("sender_name", models.CharField(blank=True, default="", max_length=200)),
                ("platform", models.CharField(blank=True, default="", max_length=20)),
                ("sales_page_id", models.IntegerField(blank=True, null=True)),
                ("image", models.ImageField(upload_to="unrecognized/")),
                ("img_hash", models.CharField(blank=True, db_index=True, default="",
                                              max_length=40)),
                ("customer_view", models.CharField(blank=True, default="", max_length=10)),
                ("seen", models.TextField(blank=True, default="")),
                ("attempts", models.JSONField(blank=True, default=list)),
                ("status", models.CharField(
                    choices=[("pending", "À trier"), ("assigned", "Produit trouvé"),
                             ("not_ours", "Pas chez nous"),
                             ("not_clothing", "Pas un vêtement")],
                    db_index=True, default="pending", max_length=15)),
                ("view", models.CharField(blank=True, default="", max_length=10)),
                ("resolved_by", models.CharField(blank=True, default="", max_length=120)),
                ("resolved_at", models.DateTimeField(blank=True, null=True)),
                ("created_at", models.DateTimeField(auto_now_add=True, db_index=True)),
                ("offer", models.ForeignKey(
                    blank=True, null=True,
                    on_delete=django.db.models.deletion.SET_NULL,
                    related_name="unrecognized_photos", to="inventory.offer")),
            ],
            options={"ordering": ["-created_at"]},
        ),
    ]
