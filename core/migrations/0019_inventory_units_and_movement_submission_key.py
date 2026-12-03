from django.db import migrations, models


def backfill_categories(apps, schema_editor):
    Category = apps.get_model("core", "Category")
    InventoryItem = apps.get_model("core", "InventoryItem")
    for item in InventoryItem.objects.filter(category_ref__isnull=True).iterator():
        name = (item.category or "").strip()
        if not name:
            continue
        category = Category.objects.filter(
            name__iexact=name, parent__isnull=True
        ).first()
        if category is None:
            category = Category.objects.create(name=name)
        item.category_ref_id = category.pk
        item.save(update_fields=["category_ref"])


class Migration(migrations.Migration):
    dependencies = [("core", "0018_businessprofile_layout_colors")]

    operations = [
        migrations.AddField(
            model_name="inventoryitem",
            name="pieces_per_unit",
            field=models.PositiveIntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="stockmovement",
            name="submission_key",
            field=models.CharField(blank=True, max_length=32, null=True, unique=True),
        ),
        migrations.RunPython(backfill_categories, migrations.RunPython.noop),
    ]
