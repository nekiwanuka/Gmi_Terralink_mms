from django.db import migrations
from django.db.models.deletion import ProtectedError


def remove_unused_seeded_places(apps, schema_editor):
    Location = apps.get_model("core", "Location")
    for code, names in (
        ("MAIN-STORE", {"Main Store", "Front Store - Main"}),
        ("MAIN-WH", {"Main Warehouse"}),
    ):
        place = Location.objects.filter(code=code, name__in=names).first()
        if not place or place.children.exists() or place.stock_items.exists():
            continue
        try:
            place.delete()
        except ProtectedError:
            # Keep locations referenced by sales, quotations or stock history.
            pass
    Location.objects.update(is_default_warehouse=False, is_default_store=False)


class Migration(migrations.Migration):
    dependencies = [("core", "0032_neutral_business_profile_defaults")]

    operations = [migrations.RunPython(remove_unused_seeded_places, migrations.RunPython.noop)]
