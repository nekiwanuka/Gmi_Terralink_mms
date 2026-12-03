from django.conf import settings
from django.db import migrations


def grant_existing_admin_access(apps, schema_editor):
    app_label, model_name = settings.AUTH_USER_MODEL.split(".")
    User = apps.get_model(app_label, model_name)
    UserProfile = apps.get_model("core", "UserProfile")
    admin_user_ids = set(
        UserProfile.objects.filter(role="Admin").values_list("user_id", flat=True)
    )
    admin_user_ids.update(
        User.objects.filter(groups__name="Admin").values_list("pk", flat=True)
    )
    User.objects.filter(pk__in=admin_user_ids).update(
        is_staff=True, is_superuser=True
    )


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0022_partition_store_label"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [migrations.RunPython(grant_existing_admin_access, migrations.RunPython.noop)]
