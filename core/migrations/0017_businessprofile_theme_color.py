from django.core.validators import RegexValidator
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0016_purchaseorder_split_tracking"),
    ]

    operations = [
        migrations.AddField(
            model_name="businessprofile",
            name="theme_color",
            field=models.CharField(
                default="#c9a227",
                max_length=7,
                validators=[RegexValidator(r"^#[0-9a-fA-F]{6}$", "Enter a six-digit hex color.")],
            ),
        ),
    ]
