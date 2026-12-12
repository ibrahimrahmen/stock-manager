from django.db import migrations, models


class Migration(migrations.Migration):
    """« 📝 Descriptions IA »: per-version (worn / flat lay / back / detail)
    offer descriptions + the version of each offer photo (owner 2026-12-12)."""

    dependencies = [
        ("inventory", "0131_product_fact"),
    ]

    operations = [
        migrations.AddField(
            model_name="offer",
            name="view_descriptions",
            field=models.JSONField(blank=True, default=dict),
        ),
        migrations.AddField(
            model_name="offerimage",
            name="view",
            field=models.CharField(
                blank=True, default="", max_length=10,
                choices=[("worn", "Porté"), ("back", "Dos"), ("flatlay", "À plat"),
                         ("detail", "Détail"), ("other", "Autre")]),
        ),
    ]
