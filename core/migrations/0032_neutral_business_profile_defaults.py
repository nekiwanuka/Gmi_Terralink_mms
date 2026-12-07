from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("core", "0031_client_company_contacts")]

    operations = [
        migrations.AlterField(
            model_name="businessprofile", name="business_address",
            field=models.TextField(blank=True, default=""),
        ),
        migrations.AlterField(
            model_name="businessprofile", name="business_phone",
            field=models.CharField(blank=True, default="", max_length=40),
        ),
        migrations.AlterField(
            model_name="businessprofile", name="business_email",
            field=models.EmailField(blank=True, default="", max_length=254),
        ),
        migrations.AlterField(
            model_name="businessprofile", name="business_website",
            field=models.CharField(blank=True, default="", max_length=120),
        ),
    ]
