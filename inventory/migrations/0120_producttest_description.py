from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("inventory", "0119_deciderfeedback_learning"),
    ]

    operations = [
        migrations.AddField(
            model_name="producttest",
            name="description",
            field=models.TextField(
                blank=True,
                default="",
                help_text="Description visuelle (auto-générée des photos) pour la "
                          "reconnaissance IA par photo.",
            ),
        ),
    ]
