from django.db import migrations, models


class Migration(migrations.Migration):
    """New team role « Produits + Suivi commande » (owner 2026-12-25): sees only
    the products and 📍 Suivi commande. Choices change only (no data change)."""

    dependencies = [
        ("inventory", "0140_order_waiting_stock"),
    ]

    operations = [
        migrations.AlterField(
            model_name="userprofile",
            name="role",
            field=models.CharField(
                choices=[
                    ("shipping", "Shipping"),
                    ("office", "Office"),
                    ("messages", "Messages Team"),
                    ("producer", "Producteur (Testing & Production)"),
                    ("products_track", "Produits + Suivi commande"),
                ],
                default="office",
                max_length=20,
            ),
        ),
    ]
