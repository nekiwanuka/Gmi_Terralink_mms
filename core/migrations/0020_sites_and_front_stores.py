from django.db import migrations, models
import django.db.models.deletion
from django.db.models import Q


def migrate_locations(apps, schema_editor):
    Site = apps.get_model("core", "Site")
    Location = apps.get_model("core", "Location")
    SalesOrder = apps.get_model("core", "SalesOrder")
    site, _ = Site.objects.get_or_create(code="MNS", defaults={"name": "Main Site"})
    Location.objects.filter(site__isnull=True).update(site=site)
    front = Location.objects.filter(is_default_store=True).order_by("pk").first()
    if front:
        front.name = "Front Store - Main"
        front.role = "Front"
        front.parent = None
        front.save(update_fields=["name", "role", "parent"])
        SalesOrder.objects.filter(front_store__isnull=True).update(front_store=front)


class Migration(migrations.Migration):
    dependencies = [("core", "0019_inventory_units_and_movement_submission_key")]

    operations = [
        migrations.CreateModel(
            name="Site",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("name", models.CharField(max_length=120)),
                ("code", models.CharField(max_length=3, unique=True)),
            ],
        ),
        migrations.AddField(
            model_name="location", name="role",
            field=models.CharField(choices=[("Internal", "Warehouse store"), ("Front", "Front store")], default="Internal", max_length=20),
        ),
        migrations.AddField(
            model_name="location", name="site",
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name="locations", to="core.site"),
        ),
        migrations.AddField(
            model_name="salesorder", name="front_store",
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name="sales_orders", to="core.location"),
        ),
        migrations.RunPython(migrate_locations, migrations.RunPython.noop),
        migrations.AddConstraint(
            model_name="location",
            constraint=models.UniqueConstraint(fields=("site",), condition=Q(kind="Store", role="Front"), name="one_front_store_per_site"),
        ),
    ]
