from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("core", "0023_admin_role_superuser_access")]

    operations = [
        migrations.AddField(
            model_name="payment",
            name="transaction_id",
            field=models.CharField(blank=True, max_length=100),
        ),
    ]
