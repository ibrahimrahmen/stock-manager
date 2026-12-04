from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('inventory', '0124_ai_office_nour_per_offer'),
    ]

    operations = [
        migrations.AddField(
            model_name='ad',
            name='meta_purchases',
            field=models.IntegerField(
                default=0,
                help_text="Achats attribués à cette campagne par Meta (pixel) "
                          "sur la période synchronisée. Sert à répartir les "
                          "commandes site entre campagnes qui vendent la même "
                          "offre."),
        ),
    ]
