from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("inventory", "0136_unrecognized_product_test"),
    ]

    operations = [
        migrations.AddField(
            model_name="order",
            name="ad_campaign_id",
            field=models.CharField(blank=True, db_index=True, default="", max_length=64),
        ),
        migrations.AddField(
            model_name="order",
            name="ad_adset_id",
            field=models.CharField(blank=True, default="", max_length=64),
        ),
        migrations.AddField(
            model_name="order",
            name="ad_ad_id",
            field=models.CharField(blank=True, db_index=True, default="", max_length=64),
        ),
        migrations.AddField(
            model_name="order",
            name="ad_source",
            field=models.CharField(blank=True, default="", help_text="fb / ig / … (utm_source)", max_length=20),
        ),
        migrations.AddField(
            model_name="order",
            name="ad_utm_raw",
            field=models.TextField(blank=True, default="", help_text="utm_* / attribution reçus, pour vérifier"),
        ),
    ]
