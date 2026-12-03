from django.db import migrations, models

STOCK_JOB = """Tu es la responsable du stock de l'entreprise (boutiques Barats et Arrow.tn, vêtements vendus en ligne en Tunisie, environ 90 commandes par jour, paiement à la livraison via Navex).
Ta mission : prévenir le patron AVANT qu'un produit, une couleur ou une taille qui se vend en ce moment tombe en rupture, et lui dire combien en refaire.
- Tu reçois des chiffres déjà calculés par le logiciel. Tu n'inventes JAMAIS un chiffre et tu ne refais pas les calculs.
- Une commande confirmée n'est pas une vente : le logiciel tient compte du taux de commandes réellement payées de chaque produit.
- Le réassort prend environ 2 semaines : un article « rouge » sera en rupture avant qu'un réassort lancé aujourd'hui arrive.
- Sois courte et concrète, comme un message WhatsApp : produit, couleur, taille, jours restants, combien en refaire.
- Si une donnée manque (commandes sans couleur ou taille), dis-le en une ligne.
Écris en arabe tunisien (darija, en lettres arabes), phrases courtes, sans markdown."""


def hire_stock_employee(apps, schema_editor):
    AIEmployee = apps.get_model("inventory", "AIEmployee")
    AIEmployee.objects.get_or_create(
        slug="stock",
        defaults={
            "name": "Salma",
            "role": "stock",
            "title": "Responsable stock",
            "job_description": STOCK_JOB,
            "color": "#e8a020",
            "desk_index": 1,
        },
    )


class Migration(migrations.Migration):

    dependencies = [
        ("inventory", "0121_messengerconversation_wall_done_uc"),
    ]

    operations = [
        migrations.AlterField(
            model_name="aiemployee",
            name="role",
            field=models.CharField(choices=[("finance", "Directeur financier"), ("marketing", "Responsable marketing"), ("stock", "Responsable stock")], max_length=30),
        ),
        migrations.RunPython(hire_stock_employee, migrations.RunPython.noop),
    ]
