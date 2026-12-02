from django.core.validators import RegexValidator
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0017_businessprofile_theme_color"),
    ]

    operations = [
        migrations.AddField(
            model_name="businessprofile",
            name="dashboard_color",
            field=models.CharField(default="#f5f4ef", max_length=7, validators=[RegexValidator(r"^#[0-9a-fA-F]{6}$")]),
        ),
        migrations.AddField(
            model_name="businessprofile",
            name="workspace_color",
            field=models.CharField(default="#f5f4ef", max_length=7, validators=[RegexValidator(r"^#[0-9a-fA-F]{6}$")]),
        ),
        migrations.AddField(
            model_name="businessprofile",
            name="sidebar_color",
            field=models.CharField(default="#0d0d0f", max_length=7, validators=[RegexValidator(r"^#[0-9a-fA-F]{6}$")]),
        ),
        migrations.AddField(
            model_name="businessprofile",
            name="text_color",
            field=models.CharField(default="#15171a", max_length=7, validators=[RegexValidator(r"^#[0-9a-fA-F]{6}$")]),
        ),
    ]
