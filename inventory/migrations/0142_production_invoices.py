from datetime import datetime
from decimal import Decimal, InvalidOperation

import django.db.models.deletion
from django.db import migrations, models


CATEGORIES = [
    ("tissu", "🧵 Tissu"),
    ("facon", "✂️ Façon / Confection"),
    ("broderie", "🪡 Broderie"),
    ("serigraphie", "🖨️ Sérigraphie"),
    ("fournitures", "🔘 Fournitures (boutons, fermetures, étiquettes)"),
    ("patronnage", "📐 Patronnage / Échantillon"),
    ("emballage", "📦 Emballage"),
    ("transport", "🚚 Transport"),
    ("autre", "📎 Autre"),
]


def copy_spending_log(apps, schema_editor):
    """Each old « Ajouter dépense » entry becomes one invoice (category Autre)
    fully owned by its product. spending_log itself is left as a backup."""
    ProductTest = apps.get_model("inventory", "ProductTest")
    Invoice = apps.get_model("inventory", "ProductionInvoice")
    Share = apps.get_model("inventory", "ProductionInvoiceShare")
    for pt in ProductTest.objects.exclude(spending_log=[]).iterator():
        for e in (pt.spending_log or []):
            if not isinstance(e, dict):
                continue
            try:
                amt = Decimal(str(e.get("amount", 0) or 0))
            except (InvalidOperation, ValueError):
                continue
            if amt <= 0:
                continue
            d = None
            try:
                d = datetime.strptime(str(e.get("at") or ""), "%d/%m/%Y").date()
            except ValueError:
                d = None
            inv = Invoice.objects.create(
                category="autre", amount=amt, date=d,
                label=str(e.get("label") or "")[:200],
                photo=str(e.get("receipt") or "")[:300],
                added_by=str(e.get("by") or "")[:150])
            Share.objects.create(invoice=inv, product_test=pt, amount=amt)


class Migration(migrations.Migration):
    """🧾 Coût de production (owner 2026-12-26): invoices per product (shareable
    between products), cost validation fields, and the « Financier » role."""

    dependencies = [
        ("inventory", "0141_userprofile_products_track_role"),
    ]

    operations = [
        migrations.CreateModel(
            name="ProductionInvoice",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("category", models.CharField(choices=CATEGORIES, db_index=True, default="autre", max_length=20)),
                ("supplier", models.CharField(blank=True, default="", max_length=120)),
                ("number", models.CharField(blank=True, default="", help_text="N° de la facture", max_length=60)),
                ("date", models.DateField(blank=True, null=True)),
                ("amount", models.DecimalField(decimal_places=3, help_text="Total de la facture (DT)", max_digits=12)),
                ("quantity", models.DecimalField(blank=True, decimal_places=3, max_digits=12, null=True)),
                ("unit_price", models.DecimalField(blank=True, decimal_places=3, max_digits=12, null=True)),
                ("label", models.CharField(blank=True, default="", max_length=200)),
                ("photo", models.CharField(blank=True, default="", max_length=300)),
                ("added_by", models.CharField(blank=True, default="", max_length=150)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
            ],
            options={"ordering": ["-date", "-created_at"]},
        ),
        migrations.CreateModel(
            name="ProductionInvoiceShare",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("amount", models.DecimalField(decimal_places=3, max_digits=12)),
                ("invoice", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="shares", to="inventory.productioninvoice")),
                ("product_test", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="invoice_shares", to="inventory.producttest")),
            ],
            options={"ordering": ["id"]},
        ),
        migrations.AddField(
            model_name="producttest",
            name="cost_validated_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="producttest",
            name="cost_validated_pp",
            field=models.DecimalField(blank=True, decimal_places=3, max_digits=10, null=True),
        ),
        migrations.AddField(
            model_name="producttest",
            name="cost_validated_by",
            field=models.CharField(blank=True, default="", max_length=150),
        ),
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
                    ("financier", "Financier (Coût de production + Produits)"),
                ],
                default="office",
                max_length=20,
            ),
        ),
        migrations.RunPython(copy_spending_log, migrations.RunPython.noop),
    ]
