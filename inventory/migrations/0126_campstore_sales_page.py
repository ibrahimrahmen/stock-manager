from django.db import migrations

# Must match MESSENGER_PAGE_TO_SALESPAGE / _REPLY_PAGES in inventory/views.py,
# which route the CampStore Facebook page (1348854238318876) to this id.
CAMPSTORE_ID = 20
CAMPSTORE_NAME = "CampStore"


def _norm(name):
    return "".join((name or "").lower().split())


def ensure_campstore(apps, schema_editor):
    """Create the 'CampStore' SalesPage at a fixed id (20), well above the ids in
    use (max 13), so views.py can map the Facebook page to it. Idempotent.
    Never renames or overwrites another page: if id 20 were somehow taken by a
    different page, CampStore is created with a normal id instead (and the
    mapping in views.py must then be updated)."""
    SalesPage = apps.get_model("inventory", "SalesPage")
    at_id = SalesPage.objects.filter(id=CAMPSTORE_ID).first()
    if at_id is not None:
        if _norm(at_id.name) == _norm(CAMPSTORE_NAME):
            if not at_id.is_active:
                at_id.is_active = True
                at_id.save(update_fields=["is_active"])
        elif not SalesPage.objects.filter(name__iexact=CAMPSTORE_NAME).exists():
            SalesPage.objects.create(name=CAMPSTORE_NAME, is_active=True)
        return
    if SalesPage.objects.filter(name__iexact=CAMPSTORE_NAME).exists():
        return  # already exists under another id — leave it untouched
    SalesPage.objects.create(id=CAMPSTORE_ID, name=CAMPSTORE_NAME, is_active=True)

    # An explicit id doesn't advance PostgreSQL's id counter; move it past the
    # highest id so the next page created from the admin can't collide.
    if schema_editor.connection.vendor == "postgresql":
        table = SalesPage._meta.db_table
        with schema_editor.connection.cursor() as cur:
            cur.execute(
                "SELECT setval(pg_get_serial_sequence(%s, 'id'), "
                "(SELECT MAX(id) FROM " + schema_editor.quote_name(table) + "))",
                [table])


def noop(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        ("inventory", "0125_ad_meta_purchases"),
    ]

    operations = [
        migrations.RunPython(ensure_campstore, noop),
    ]
