from django.db import migrations, models
import django.db.models.deletion
from django.db.models import Q


def attach_existing_locations(apps, schema_editor):
    BusinessLocation = apps.get_model("core", "BusinessLocation")
    Site = apps.get_model("core", "Site")
    StockPlace = apps.get_model("core", "Location")
    for site in Site.objects.all():
        geographic_location = BusinessLocation.objects.create(
            name=site.name, code=site.code
        )
        site.location_id = geographic_location.pk
        site.save(update_fields=["location"])
    for place in StockPlace.objects.select_related("site", "parent").order_by("pk"):
        if place.site_id:
            place.geographic_location_id = place.site.location_id
            if place.kind == "Store" and place.role == "Front":
                place.site_id = None
            place.save(update_fields=["geographic_location", "site"])
    # Front-store shelves previously inherited the site's association.
    for place in StockPlace.objects.filter(kind="Shelf", parent__role="Front"):
        place.geographic_location_id = place.parent.geographic_location_id
        place.site_id = None
        place.save(update_fields=["geographic_location", "site"])


class Migration(migrations.Migration):
    dependencies = [("core", "0020_sites_and_front_stores")]

    operations = [
        migrations.CreateModel(
            name="BusinessLocation",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("name", models.CharField(max_length=120)),
                ("code", models.CharField(max_length=3, unique=True)),
            ],
        ),
        migrations.AddField(
            model_name="site", name="location",
            field=models.ForeignKey(null=True, on_delete=django.db.models.deletion.PROTECT,
                                    related_name="sites", to="core.businesslocation"),
        ),
        migrations.AddField(
            model_name="location", name="geographic_location",
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT,
                                    related_name="stock_places", to="core.businesslocation"),
        ),
        migrations.RemoveConstraint(model_name="location", name="one_front_store_per_site"),
        migrations.RunPython(attach_existing_locations, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="site", name="location",
            field=models.ForeignKey(on_delete=django.db.models.deletion.PROTECT,
                                    related_name="sites", to="core.businesslocation"),
        ),
        migrations.AddConstraint(
            model_name="location",
            constraint=models.UniqueConstraint(
                fields=("geographic_location",), condition=Q(kind="Store", role="Front"),
                name="one_front_store_per_location",
            ),
        ),
    ]
