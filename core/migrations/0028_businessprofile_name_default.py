from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0027_userprofile_access_all_sites_and_more"),
    ]

    operations = [
        migrations.AlterField(
            model_name="businessprofile",
            name="business_name",
            field=models.CharField(default="Your Business", max_length=200),
        ),
    ]
