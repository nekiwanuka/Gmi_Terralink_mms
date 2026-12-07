from django.db import migrations, models


def mark_unpaid_orders(apps, schema_editor):
    SalesOrder = apps.get_model("core", "SalesOrder")
    SalesOrder.objects.filter(
        invoice__paid_amount=0, invoice__balance__gt=0,
    ).update(payment_status="Unpaid")


class Migration(migrations.Migration):
    dependencies = [("core", "0029_systemresetaudit")]

    operations = [
        migrations.AddField(
            model_name="salesorder",
            name="is_credit_sale",
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name="salesorder",
            name="credit_due_date",
            field=models.DateField(blank=True, null=True),
        ),
        migrations.AlterField(
            model_name="salesorder",
            name="payment_status",
            field=models.CharField(
                choices=[
                    ("Unpaid", "Unpaid"),
                    ("Partially Paid", "Partially Paid"),
                    ("Paid", "Paid"),
                ],
                default="Unpaid",
                max_length=20,
            ),
        ),
        migrations.RunPython(mark_unpaid_orders, migrations.RunPython.noop),
    ]
