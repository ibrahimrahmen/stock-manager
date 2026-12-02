from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("inventory", "0120_producttest_description"),
    ]

    operations = [
        migrations.AddField(
            model_name="messengerconversation",
            name="wall_done_uc",
            field=models.IntegerField(
                default=0,
                db_index=True,
                help_text="Customer-message count when staff marked the chat "
                          "'Fait' on the wall; hidden while current count <= "
                          "this. 0 = not marked.",
            ),
        ),
    ]
