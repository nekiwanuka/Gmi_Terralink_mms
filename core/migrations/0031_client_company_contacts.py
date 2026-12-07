from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [("core", "0030_credit_sales")]

    operations = [
        migrations.CreateModel(
            name="ClientCompany",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("name", models.CharField(max_length=200)),
                ("name_key", models.CharField(editable=False, max_length=200, unique=True)),
            ],
        ),
        migrations.AddField(
            model_name="client", name="client_type",
            field=models.CharField(choices=[("Individual", "Individual"), ("Company", "Company")], default="Individual", max_length=12),
        ),
        migrations.AddField(
            model_name="client", name="company",
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name="contacts", to="core.clientcompany"),
        ),
        migrations.AddField(
            model_name="client", name="contact_person",
            field=models.CharField(blank=True, max_length=200),
        ),
        migrations.AddField(
            model_name="client", name="designation",
            field=models.CharField(blank=True, max_length=120),
        ),
        migrations.AlterField(
            model_name="client", name="email",
            field=models.EmailField(blank=True, max_length=254),
        ),
    ]
