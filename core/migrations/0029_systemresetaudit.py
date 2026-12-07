from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0028_businessprofile_name_default"),
    ]

    operations = [
        migrations.CreateModel(
            name="SystemResetAudit",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("flow_id", models.UUIDField(editable=False, unique=True)),
                ("performed_at", models.DateTimeField(auto_now_add=True)),
                ("actor_username", models.CharField(max_length=150)),
                ("summary", models.JSONField(default=dict)),
            ],
            options={"ordering": ["-performed_at"]},
        ),
    ]
