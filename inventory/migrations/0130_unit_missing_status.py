from django.db import migrations, models


class Migration(migrations.Migration):
    """« Manquant » unit status + the « Marqué manquant / Retrouvé » stock
    movements (owner 2026-12-10). Choices only — no data change."""

    dependencies = [
        ("inventory", "0129_team_task"),
    ]

    operations = [
        migrations.AlterField(
            model_name="productunit",
            name="status",
            field=models.CharField(
                choices=[("in_stock", "En stock"), ("shipped", "Expédié"),
                         ("paid", "Payé"), ("returned", "Retourné"),
                         ("early_return", "Retour anticipé"),
                         ("at_depot", "Retour en dépôt Navex"),
                         ("missing", "Manquant")],
                default="in_stock", max_length=20),
        ),
        migrations.AlterField(
            model_name="stockmovement",
            name="movement_type",
            field=models.CharField(
                choices=[("received", "Réception"), ("shipped", "Expédition"),
                         ("paid", "Payé"), ("returned", "Retour"),
                         ("early_return", "Retour anticipé"),
                         ("at_depot", "Retour en dépôt Navex"),
                         ("missing", "Marqué manquant"), ("found", "Retrouvé")],
                max_length=20),
        ),
    ]
