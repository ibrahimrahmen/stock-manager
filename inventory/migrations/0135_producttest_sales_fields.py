from django.db import migrations, models


class Migration(migrations.Migration):
    """Test products sold like normal ones by luna (owner 2026-12-14): price,
    price options, what's included, and the ads that promote the test."""

    dependencies = [
        ("inventory", "0134_unrecognized_photo"),
    ]

    operations = [
        migrations.AddField(
            model_name="producttest",
            name="price",
            field=models.DecimalField(blank=True, decimal_places=3, help_text="Prix de vente (DT), ex: 79.", max_digits=10, null=True),
        ),
        migrations.AddField(
            model_name="producttest",
            name="price_options",
            field=models.CharField(blank=True, default="", help_text="Autres prix / options, ex: « 129 DT avec sneakers ».", max_length=300),
        ),
        migrations.AddField(
            model_name="producttest",
            name="included",
            field=models.CharField(blank=True, default="", help_text="Ce qui est inclus, ex: « veste + pantalon ».", max_length=300),
        ),
        migrations.AddField(
            model_name="producttest",
            name="ad_refs",
            field=models.TextField(blank=True, default="", help_text="Pubs liées, une par ligne : nom de la campagne, ID de la pub ou lien de la publication."),
        ),
    ]
