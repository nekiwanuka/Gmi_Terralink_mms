"""Measured values for the administration landing page."""

from datetime import timedelta

from django import template
from django.contrib.admin.models import LogEntry
from django.db.models import Sum
from django.utils import timezone

from core.models import (
    BusinessProfile, Client, InventoryItem, Location, Payment, PurchaseOrder,
    SalesOrder, StockLocation, StockRequest, Supplier,
)


register = template.Library()


@register.simple_tag
def admin_dashboard_data():
    today = timezone.localdate()
    days = [today - timedelta(days=offset) for offset in range(6, -1, -1)]
    payments = Payment.objects.filter(
        is_refunded=False, created_at__date__gte=days[0],
    )
    daily = {
        day: payments.filter(created_at__date=day).aggregate(total=Sum("amount"))["total"] or 0
        for day in days
    }
    largest = max(daily.values(), default=0)
    chart = [
        {
            "label": day.strftime("%a"),
            "date": day.strftime("%d %b"),
            "amount": daily[day],
            "height": round(float(daily[day] / largest) * 100) if largest else 0,
        }
        for day in days
    ]
    profile = BusinessProfile.objects.order_by("pk").first()
    return {
        "currency": profile.currency_code if profile else "UGX",
        "inventory_items": InventoryItem.objects.count(),
        "stock_units": StockLocation.objects.aggregate(total=Sum("quantity"))["total"] or 0,
        "clients": Client.objects.count(),
        "sales_orders": SalesOrder.objects.count(),
        "payments_total": Payment.objects.filter(is_refunded=False).aggregate(
            total=Sum("amount")
        )["total"] or 0,
        "week_total": sum(daily.values()),
        "chart": chart,
        "pending_orders": PurchaseOrder.objects.filter(status=PurchaseOrder.STATUS_PENDING).count(),
        "stock_requests": StockRequest.objects.count(),
        "warehouses": Location.objects.filter(kind=Location.KIND_WAREHOUSE).count(),
        "front_stores": Location.objects.filter(kind=Location.KIND_STORE, role=Location.ROLE_FRONT).count(),
        "suppliers": Supplier.objects.count(),
        "recent_sales": SalesOrder.objects.select_related("client").order_by("-sale_datetime")[:5],
        "recent_actions": LogEntry.objects.select_related("user", "content_type").order_by("-action_time")[:6],
    }
