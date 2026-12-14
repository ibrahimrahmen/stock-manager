import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    """« Photos non reconnues » can be assigned to a TEST product too
    (owner 2026-12-14)."""

    dependencies = [
        ("inventory", "0135_producttest_sales_fields"),
    ]

    operations = [
        migrations.AddField(
            model_name="unrecognizedphoto",
            name="product_test",
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="unrecognized_photos", to="inventory.producttest"),
        ),
    ]
