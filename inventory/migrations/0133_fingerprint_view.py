from django.db import migrations, models


class Migration(migrations.Migration):
    """AI-only photos added from « Descriptions IA » carry their version
    (porté / dos / à plat / détail) — owner 2026-12-12."""

    dependencies = [
        ("inventory", "0132_offer_views"),
    ]

    operations = [
        migrations.AddField(
            model_name="offerfingerprintimage",
            name="view",
            field=models.CharField(
                blank=True, default="", max_length=10,
                choices=[("worn", "Porté"), ("back", "Dos"), ("flatlay", "À plat"),
                         ("detail", "Détail"), ("other", "Autre")]),
        ),
    ]
