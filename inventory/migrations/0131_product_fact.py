from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    """Product knowledge luna learns from the team's answers (owner 2026-12-10)."""

    dependencies = [
        ("inventory", "0130_unit_missing_status"),
    ]

    operations = [
        migrations.CreateModel(
            name="ProductFact",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True,
                                           serialize=False, verbose_name="ID")),
                ("topic", models.CharField(max_length=120)),
                ("question", models.CharField(blank=True, default="", max_length=300)),
                ("answer", models.TextField()),
                ("source", models.CharField(default="team", max_length=20)),
                ("conversation_id", models.IntegerField(blank=True, null=True)),
                ("team_text", models.CharField(blank=True, default="", max_length=500)),
                ("by_user", models.CharField(blank=True, default="", max_length=120)),
                ("active", models.BooleanField(db_index=True, default=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("offer", models.ForeignKey(
                    on_delete=django.db.models.deletion.CASCADE,
                    related_name="facts", to="inventory.offer")),
            ],
            options={"ordering": ["offer_id", "topic"]},
        ),
    ]
