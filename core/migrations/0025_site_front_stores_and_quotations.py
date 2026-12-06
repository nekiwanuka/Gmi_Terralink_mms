from itertools import product
from string import ascii_uppercase

from django.db import migrations, models
from django.db.models import Q
import django.db.models.deletion


def assign_front_stores_to_sites(apps, schema_editor):
    Site = apps.get_model("core", "Site")
    Location = apps.get_model("core", "Location")
    for front in Location.objects.filter(kind="Store", role="Front").order_by("pk"):
        if front.site_id:
            continue
        sites = Site.objects.filter(location_id=front.geographic_location_id)
        default_warehouse = Location.objects.filter(
            kind="Warehouse", is_default_warehouse=True,
            geographic_location_id=front.geographic_location_id,
        ).first()
        site = (sites.filter(pk=default_warehouse.site_id).first()
                if default_warehouse else None)
        site = site or sites.order_by("pk").first()
        if site is None:
            used_codes = set(Site.objects.values_list("code", flat=True))
            code = next("".join(letters) for letters in product(ascii_uppercase, repeat=3)
                        if "".join(letters) not in used_codes)
            site = Site.objects.create(
                name=f"Front Store Site - {front.geographic_location.name}",
                code=code, location_id=front.geographic_location_id,
            )
        front.site_id = site.pk
        front.save(update_fields=["site"])
        Location.objects.filter(parent_id=front.pk, kind="Shelf").update(site_id=site.pk)


class Migration(migrations.Migration):
    # PostgreSQL cannot create the new partial unique index while the FK
    # updates above still have pending trigger events in the same transaction.
    atomic = False
    dependencies = [("core", "0024_payment_transaction_id")]

    operations = [
        migrations.AddField(
            model_name="quotation", name="site",
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT,
                                    related_name="quotations", to="core.site"),
        ),
        migrations.AddField(
            model_name="quotation", name="front_store",
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT,
                                    related_name="quotations", to="core.location"),
        ),
        migrations.RemoveConstraint(model_name="location", name="one_front_store_per_location"),
        migrations.RunPython(
            assign_front_stores_to_sites, migrations.RunPython.noop, atomic=True,
        ),
        migrations.AddConstraint(
            model_name="location",
            constraint=models.UniqueConstraint(
                fields=("site",), condition=Q(kind="Store", role="Front"),
                name="one_front_store_per_site",
            ),
        ),
    ]
