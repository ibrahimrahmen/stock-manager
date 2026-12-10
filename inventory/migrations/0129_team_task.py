from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ("inventory", "0128_aiconversation_wa_id"),
    ]

    operations = [
        migrations.CreateModel(
            name="TeamTask",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True,
                                           serialize=False, verbose_name="ID")),
                ("sales_page_id", models.IntegerField(blank=True, db_index=True, null=True)),
                ("reason_code", models.CharField(blank=True, default="", max_length=40)),
                ("reason", models.CharField(blank=True, default="", max_length=300)),
                ("summary", models.TextField(blank=True, default="")),
                ("suggestion", models.TextField(blank=True, default="")),
                ("customer_text", models.CharField(blank=True, default="", max_length=400)),
                ("status", models.CharField(db_index=True, default="open", max_length=10)),
                ("created_at", models.DateTimeField(auto_now_add=True, db_index=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("done_at", models.DateTimeField(blank=True, null=True)),
                ("done_by", models.CharField(blank=True, default="", max_length=120)),
                ("done_action", models.CharField(blank=True, default="", max_length=20)),
                ("conversation", models.ForeignKey(
                    on_delete=django.db.models.deletion.CASCADE,
                    related_name="team_tasks",
                    to="inventory.messengerconversation")),
            ],
            options={"ordering": ["created_at"]},
        ),
    ]
