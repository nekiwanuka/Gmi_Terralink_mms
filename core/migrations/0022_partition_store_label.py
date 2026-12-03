from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("core", "0021_geographic_locations")]

    operations = [
        migrations.AlterField(
            model_name="location",
            name="role",
            field=models.CharField(
                choices=[("Internal", "Partition store"), ("Front", "Front store")],
                default="Internal",
                max_length=20,
            ),
        ),
    ]
