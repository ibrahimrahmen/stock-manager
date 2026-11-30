from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("inventory", "0118_deciderfeedback"),
    ]

    operations = [
        migrations.AddField(
            model_name="deciderfeedback",
            name="message",
            field=models.CharField(blank=True, max_length=400),
        ),
        migrations.AddField(
            model_name="deciderfeedback",
            name="correct_intent",
            field=models.CharField(blank=True, max_length=40),
        ),
    ]
