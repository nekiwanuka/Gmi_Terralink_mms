from decimal import Decimal
import re
import uuid

from django.contrib import messages
from django.contrib.auth import get_user_model, login, logout
from django.contrib.auth.forms import AuthenticationForm
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.validators import DecimalValidator
from django.db import IntegrityError, transaction
from django.db.models.deletion import ProtectedError
from django.db.models import Count, DecimalField, ExpressionWrapper, F, Q, Sum
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.utils.translation import gettext as _
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import BasePermission, IsAuthenticated
from rest_framework.response import Response

from .access import (
    ensure_role_permission_groups,
    get_selected_role_permissions,
    get_user_primary_role,
    role_value_set,
    set_user_role_permissions,
    user_effective_roles,
)
from .decorators import role_required
from .site_access import (
    accessible_locations, accessible_sites, accessible_stock_places,
    can_manage_place_structure, has_all_site_access, parse_user_site_scope,
    require_company_wide_access, require_stock_place_access,
    save_user_site_scope,
    scoped_quotations, scoped_sales_orders, scoped_stock_movements,
    scoped_stock_requests,
)
from .forms import (
    ClientForm,
    ExpenseForm,
    InventoryItemForm,
    MiningEntryForm,
    NoticeTaskForm,
    PayrollEntryForm,
    PurchaseOrderForm,
    PurchaseOrderStatusForm,
    QuotationForm,
    SupplierForm,
)
from .models import (
    ActionRequest,
    BusinessProfile,
    BusinessLocation,
    Brand,
    Category,
    Client,
    Expense,
    InventoryItem,
    Invoice,
    Location,
    MiningEntry,
    NoticeTask,
    PayrollEntry,
    Payment,
    PurchaseOrder,
    PurchaseOrderLine,
    Quotation,
    QuotationLine,
    Receipt,
    SalesOrder,
    SalesOrderLine,
    Site,
    StockLocation,
    StockMovement,
    Supplier,
    UserProfile,
    convert_quotation_to_sales_order,
    classify_transfer,
    create_payment_and_receipt,
    create_sales_order_with_invoice,
    deliver_sales_order,
    fulfill_stock_request,
    generate_code,
    get_available_front_store_quantity,
    get_stock_quantity,
    receive_purchase_order,
    record_stock_movement,
    split_purchase_order_line,
    update_purchase_order_split_quantity,
)
from .models import StockRequest
from .serializers import (
    ClientSerializer,
    ExpenseSerializer,
    InventoryItemSerializer,
    MiningEntrySerializer,
    PayrollEntrySerializer,
    PaymentCreateWithReceiptSerializer,
    PaymentSerializer,
    PurchaseOrderReceiveSerializer,
    PurchaseOrderSerializer,
    ReceiptSerializer,
    SalesOrderSerializer,
    SupplierSerializer,
)
from django.contrib.auth.decorators import login_required


@login_required
def workflow_view(request):
    return render(request, "workflow.html")


# ---------- DRF ViewSets (API kept intact) ----------


class FullSiteAPIPermission(BasePermission):
    """Legacy API resources lack site fields; restricted users cannot use them."""

    def has_permission(self, request, view):
        return has_all_site_access(request.user)


class FullSiteAPIModelViewSet(viewsets.ModelViewSet):
    permission_classes = [IsAuthenticated, FullSiteAPIPermission]


class SupplierViewSet(FullSiteAPIModelViewSet):
    queryset = Supplier.objects.all().order_by("-id")
    serializer_class = SupplierSerializer


class ClientViewSet(FullSiteAPIModelViewSet):
    queryset = Client.objects.all().order_by("-id")
    serializer_class = ClientSerializer


class InventoryItemViewSet(FullSiteAPIModelViewSet):
    queryset = InventoryItem.objects.all().order_by("-id")
    serializer_class = InventoryItemSerializer


class PurchaseOrderViewSet(FullSiteAPIModelViewSet):
    queryset = PurchaseOrder.objects.prefetch_related("lines").order_by("-id")
    serializer_class = PurchaseOrderSerializer

    @action(detail=True, methods=["post"])
    def receive(self, request, pk=None):
        po = self.get_object()
        serializer = PurchaseOrderReceiveSerializer(
            data=request.data, context={"po": po}
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response({"detail": "Receiving applied and inventory updated."})


class SalesOrderViewSet(FullSiteAPIModelViewSet):
    queryset = SalesOrder.objects.prefetch_related("lines").order_by("-id")
    serializer_class = SalesOrderSerializer

    def get_serializer_context(self):
        ctx = super().get_serializer_context()
        ctx["deposit"] = self.request.data.get("deposit", "0")
        return ctx

    @action(detail=True, methods=["post"])
    def deliver(self, request, pk=None):
        order = self.get_object()
        deliver_sales_order(order)
        return Response({"detail": "Order delivered and inventory reduced."})


class PaymentViewSet(FullSiteAPIModelViewSet):
    queryset = Payment.objects.select_related("invoice").order_by("-id")
    serializer_class = PaymentSerializer

    @action(detail=False, methods=["post"])
    def with_receipt(self, request):
        serializer = PaymentCreateWithReceiptSerializer(
            data=request.data,
            context={"invoice_model": Invoice},
        )
        serializer.is_valid(raise_exception=True)
        receipt = serializer.save()
        return Response(
            {"receipt_id": receipt.id, "receipt_code": receipt.code},
            status=status.HTTP_201_CREATED,
        )


class ReceiptViewSet(viewsets.ReadOnlyModelViewSet):
    permission_classes = [IsAuthenticated, FullSiteAPIPermission]
    queryset = Receipt.objects.select_related("payment", "payment__invoice").order_by(
        "-id"
    )
    serializer_class = ReceiptSerializer


class ExpenseViewSet(FullSiteAPIModelViewSet):
    queryset = Expense.objects.select_related("supplier").order_by("-id")
    serializer_class = ExpenseSerializer


class MiningEntryViewSet(FullSiteAPIModelViewSet):
    queryset = MiningEntry.objects.all().order_by("-date", "-id")
    serializer_class = MiningEntrySerializer


class PayrollEntryViewSet(FullSiteAPIModelViewSet):
    queryset = PayrollEntry.objects.all().order_by("-date", "-id")
    serializer_class = PayrollEntrySerializer


# ---------- Internal helpers ----------


def _get_profile():
    profile, _ = BusinessProfile.objects.get_or_create(id=1)
    return profile


# Backward-compat alias used by older code paths
get_profile = _get_profile


def _current_user_role(request):
    return get_user_primary_role(request.user)


def _current_user_roles(request):
    return user_effective_roles(request.user)


def _effective_notice_roles(user_roles):
    return set(user_roles)


def _can_complete_notice_task(request, task):
    if task.is_done:
        return False
    user_roles = _current_user_roles(request)
    if request.user.is_superuser or user_roles.intersection(
        {
            UserProfile.ROLE_OWNER,
            UserProfile.ROLE_ADMIN,
            UserProfile.ROLE_GENERAL_MANAGER,
        }
    ):
        return True
    return task.target_role in _effective_notice_roles(user_roles)


def _build_alerts():
    alerts = []
    currency_code = _get_profile().currency_code
    has_warehouse = Location.objects.filter(kind=Location.KIND_WAREHOUSE).exists()
    has_store = Location.front_stores().exists()
    for item in InventoryItem.objects.all():
        stock = StockLocation.objects.filter(item=item)
        front_stock = Q(location__role=Location.ROLE_FRONT) | Q(location__parent__role=Location.ROLE_FRONT)
        warehouse_qty = stock.exclude(front_stock).aggregate(total=Sum("quantity"))["total"] or 0
        store_qty = stock.filter(front_stock).aggregate(total=Sum("quantity"))["total"] or 0
        if has_warehouse and warehouse_qty <= item.reorder_level:
            alerts.append(
                f"Warehouse low stock: {item.sku} — {warehouse_qty} available."
            )
        if has_store and store_qty <= item.reorder_level:
            alerts.append(f"Storefront low stock: {item.sku} — {store_qty} available.")
        if item.status in (InventoryItem.STATUS_DAMAGED, InventoryItem.STATUS_EXPIRED):
            alerts.append(
                f"Attention needed: {item.sku} is marked {item.status.lower()}."
            )
    for inv in Invoice.objects.filter(balance__gt=0):
        alerts.append(
            f"Unpaid invoice {inv.code}: balance {currency_code} {inv.balance:,}."
        )
    for client in Client.objects.all():
        outstanding = sum(inv.balance for inv in client.invoices.all())
        if outstanding > client.credit_limit > 0:
            alerts.append(f"Credit limit exceeded: {client.name}.")
    if not alerts:
        alerts.append("All critical indicators are currently healthy.")
    return alerts[:12]


build_alerts = _build_alerts


def _parse_lines(post_data):
    lines = []
    i = 0
    while True:
        item_id = post_data.get(f"line_{i}_item")
        qty = post_data.get(f"line_{i}_qty")
        price = post_data.get(f"line_{i}_price")
        if item_id is None:
            break
        if item_id and qty and price:
            try:
                lines.append(
                    {
                        "item_id": int(item_id),
                        "quantity": int(qty),
                        "unit_price": Decimal(price),
                    }
                )
            except (ValueError, Exception):
                pass
        i += 1
    return lines


def _parse_purchase_order_lines(post_data):
    """Validate all submitted PO rows, including rows after a removed first row."""
    indices = sorted({int(match.group(1)) for key in post_data for match in
                      [re.fullmatch(r"line_(\d+)_item", key)] if match})
    if not indices:
        raise ValidationError("Add at least one item line.")
    lines = []
    seen_items = set()
    seen_names = set()
    seen_skus = set()
    for index in indices:
        item_id = post_data.get(f"line_{index}_item", "").strip()
        qty_text = post_data.get(f"line_{index}_qty", "").strip()
        price_text = post_data.get(f"line_{index}_price", "").strip()
        if not item_id and not qty_text and not price_text:
            continue
        try:
            quantity = int(qty_text)
            unit_price = Decimal(price_text)
        except (ValueError, ArithmeticError) as exc:
            raise ValidationError(f"Line {index + 1} needs an item, whole-number quantity and price.") from exc
        if quantity <= 0 or not unit_price.is_finite() or unit_price < 0:
            raise ValidationError(f"Line {index + 1} needs a positive quantity and non-negative price.")
        DecimalValidator(14, 2)(unit_price)
        if item_id == "new":
            name = post_data.get(f"line_{index}_name", "").strip()
            sku = post_data.get(f"line_{index}_sku", "").strip()
            unit = post_data.get(f"line_{index}_unit", "").strip()
            category = post_data.get(f"line_{index}_category", "").strip() or "Uncategorized"
            brand = post_data.get(f"line_{index}_brand", "").strip()
            if not name or not unit:
                raise ValidationError(f"Line {index + 1} needs a new item name and unit of measure.")
            if (len(name) > 200 or len(sku) > 80 or len(unit) > 50
                    or len(category) > 100 or len(brand) > 120):
                raise ValidationError(f"Line {index + 1} has an item detail that is too long.")
            if name.casefold() in seen_names or InventoryItem.objects.filter(name__iexact=name).exists():
                raise ValidationError(f"Item '{name}' already exists; select it from the list.")
            if sku and (sku.casefold() in seen_skus or InventoryItem.objects.filter(sku__iexact=sku).exists()):
                raise ValidationError(f"SKU '{sku}' already exists; select the existing item or use another SKU.")
            seen_names.add(name.casefold())
            if sku:
                seen_skus.add(sku.casefold())
            lines.append({
                "new_item": {"name": name, "sku": sku, "unit": unit,
                             "category": category, "brand": brand},
                "quantity": quantity, "unit_price": unit_price,
            })
        else:
            try:
                item_pk = int(item_id)
            except ValueError as exc:
                raise ValidationError(f"Line {index + 1} has an invalid item.") from exc
            if not InventoryItem.objects.filter(pk=item_pk).exists():
                raise ValidationError(f"Line {index + 1} has an invalid item.")
            if item_pk in seen_items:
                raise ValidationError("Add each item only once per purchase order.")
            seen_items.add(item_pk)
            lines.append({"item_id": item_pk, "quantity": quantity, "unit_price": unit_price})
    if not lines:
        raise ValidationError("Add at least one item line.")
    return lines


# ---------- Authentication ----------


def login_view(request):
    if request.user.is_authenticated:
        return redirect("dashboard")
    form = AuthenticationForm(request, data=request.POST or None)
    if request.method == "POST" and form.is_valid():
        login(request, form.get_user())
        return redirect(request.GET.get("next", "dashboard"))
    return render(request, "auth/login.html", {"form": form})


def logout_view(request):
    logout(request)
    return redirect("login")


def access_denied(request):
    return render(request, "auth/access_denied.html")


# ---------- Dashboard ----------


@role_required("Owner", "Procurement", "Finance", "Warehouse", "Sales", "Operations")
def dashboard(request):
    if not has_all_site_access(request.user):
        orders = scoped_sales_orders(request.user, SalesOrder.objects.all())
        invoices = Invoice.objects.filter(sales_order__in=orders)
        payments = Payment.objects.filter(invoice__in=invoices, is_refunded=False)
        balances = StockLocation.objects.filter(location__in=accessible_stock_places(request.user))
        now = timezone.localdate()
        total_invoiced = invoices.aggregate(total=Sum("total_amount"))["total"] or 0
        total_paid = payments.aggregate(total=Sum("amount"))["total"] or 0
        stock_by_item = dict(balances.values("item_id").annotate(total=Sum("quantity")).values_list("item_id", "total"))
        low_stock_count = sum(
            1 for item_id, threshold in InventoryItem.objects.filter(
                pk__in=stock_by_item
            ).values_list("pk", "reorder_level")
            if 0 < stock_by_item[item_id] <= threshold
        )
        return render(request, "dashboard.html", {
            "scoped_dashboard": True,
            "total_invoiced": total_invoiced, "total_paid": total_paid,
            "outstanding": total_invoiced - total_paid,
            "expenses": 0, "supplier_dues": 0,
            "low_stock_count": low_stock_count,
            "out_of_stock_count": 0,
            "month_sales": payments.filter(created_at__year=now.year, created_at__month=now.month).aggregate(total=Sum("amount"))["total"] or 0,
            "today_sales": payments.filter(created_at__date=now).aggregate(total=Sum("amount"))["total"] or 0,
            "month_output": 0,
            "warehouse_stock": balances.filter(location__kind=Location.KIND_WAREHOUSE).aggregate(total=Sum("quantity"))["total"] or 0,
            "storefront_stock": balances.filter(location__role=Location.ROLE_FRONT).aggregate(total=Sum("quantity"))["total"] or 0,
            "pending_requests": scoped_stock_requests(request.user, StockRequest.objects.filter(status=StockRequest.STATUS_PENDING)).count(),
            "top_products": SalesOrderLine.objects.filter(sales_order__in=orders, sales_order__status=SalesOrder.STATUS_DELIVERED).values("item__sku", "item__name").annotate(qty=Sum("quantity"), revenue=Sum(F("quantity") * F("unit_price"))).order_by("-qty")[:5],
            "top_customers": invoices.values("client__name").annotate(total=Sum("total_amount")).order_by("-total")[:5],
            "recent_orders": orders.select_related("client").order_by("-id")[:10],
            "recent_pos": PurchaseOrder.objects.none(), "alerts": [],
        })
    total_invoiced = Invoice.objects.aggregate(x=Sum("total_amount")).get("x") or 0
    total_paid = Payment.objects.aggregate(x=Sum("amount")).get("x") or 0
    outstanding = total_invoiced - total_paid
    expenses_total = Expense.objects.aggregate(x=Sum("amount")).get("x") or 0

    supplier_dues = 0
    for s in Supplier.objects.prefetch_related("purchase_orders", "expenses"):
        po_total = sum(po.total_amount for po in s.purchase_orders.all())
        spent = s.expenses.aggregate(x=Sum("amount")).get("x") or 0
        supplier_dues += max(0, po_total - spent)

    items = InventoryItem.objects.all()
    out_of_stock = items.filter(stock_on_hand__lte=F("reserved_stock")).count()
    low_stock = [i for i in items if 0 < i.available_stock <= i.reorder_level]
    warehouse_stock = (
        StockLocation.objects.exclude(
            Q(location__role=Location.ROLE_FRONT) | Q(location__parent__role=Location.ROLE_FRONT)
        )
        .aggregate(x=Sum("quantity"))
        .get("x")
        or 0
    )
    storefront_stock = (
        StockLocation.objects.filter(
            Q(location__role=Location.ROLE_FRONT) | Q(location__parent__role=Location.ROLE_FRONT)
        )
        .aggregate(x=Sum("quantity"))
        .get("x")
        or 0
    )

    now = timezone.localdate()
    month_sales = (
        Payment.objects.filter(created_at__year=now.year, created_at__month=now.month)
        .aggregate(x=Sum("amount"))
        .get("x")
        or 0
    )
    today_sales = (
        Payment.objects.filter(created_at__date=now, is_refunded=False)
        .aggregate(x=Sum("amount"))
        .get("x")
        or 0
    )
    top_products = (
        SalesOrderLine.objects.filter(sales_order__actual_delivery_date__isnull=False)
        .values("item__sku", "item__name")
        .annotate(qty=Sum("quantity"), revenue=Sum(F("quantity") * F("unit_price")))
        .order_by("-qty")[:5]
    )
    month_output = (
        MiningEntry.objects.filter(date__year=now.year, date__month=now.month)
        .aggregate(x=Sum("quantity_produced"))
        .get("x")
        or 0
    )
    top_customers = (
        Invoice.objects.values("client__name")
        .annotate(total=Sum("total_amount"))
        .order_by("-total")[:5]
    )
    return render(
        request,
        "dashboard.html",
        {
            "total_invoiced": total_invoiced,
            "total_paid": total_paid,
            "outstanding": outstanding,
            "expenses": expenses_total,
            "supplier_dues": supplier_dues,
            "low_stock_count": len(low_stock),
            "out_of_stock_count": out_of_stock,
            "month_sales": month_sales,
            "today_sales": today_sales,
            "month_output": month_output,
            "warehouse_stock": warehouse_stock,
            "storefront_stock": storefront_stock,
            "pending_requests": StockRequest.objects.filter(
                status=StockRequest.STATUS_PENDING
            ).count(),
            "top_products": top_products,
            "top_customers": top_customers,
            "recent_orders": SalesOrder.objects.select_related("client").order_by(
                "-id"
            )[:10],
            "recent_pos": PurchaseOrder.objects.select_related("supplier").order_by(
                "-id"
            )[:10],
            "alerts": _build_alerts(),
        },
    )


# ---------- Settings ----------


@role_required("Owner")
def switch_currency(request):
    if request.method == "POST":
        profile = _get_profile()
        currency_code = request.POST.get("currency_code", profile.currency_code)
        if currency_code in dict(BusinessProfile.CURRENCY_CHOICES):
            profile.currency_code = currency_code
            profile.save(update_fields=["currency_code"])
            messages.success(request, f"Currency switched to {currency_code}.")
    next_url = request.POST.get("next") or request.META.get("HTTP_REFERER") or "/"
    if not next_url.startswith("/"):
        next_url = "/"
    return redirect(next_url)


@role_required("Owner")
def settings_page(request):
    profile = _get_profile()
    User = get_user_model()
    can_manage_users = (
        request.user.is_superuser
        or get_user_primary_role(request.user) == UserProfile.ROLE_OWNER
        or UserProfile.ROLE_OWNER in get_selected_role_permissions(request.user)
    )
    can_manage_admins = request.user.is_superuser
    if can_manage_users:
        ensure_role_permission_groups()
    users = (
        UserProfile.objects.select_related("user")
        .prefetch_related("user__groups")
        .order_by("user__username")
    )
    if not can_manage_admins:
        users = users.exclude(
            Q(user__is_superuser=True)
            | Q(role=UserProfile.ROLE_ADMIN)
            | Q(user__groups__name=UserProfile.ROLE_ADMIN)
        )
    search_query = request.GET.get("q", "").strip()
    role_filter = request.GET.get("role", "").strip()
    status_filter = request.GET.get("status", "").strip()
    if search_query:
        users = users.filter(
            Q(user__username__icontains=search_query)
            | Q(user__first_name__icontains=search_query)
            | Q(user__last_name__icontains=search_query)
            | Q(user__email__icontains=search_query)
        )
    if role_filter in role_value_set():
        if role_filter == UserProfile.ROLE_ADMIN and not can_manage_admins:
            users = users.none()
        else:
            users = users.filter(role=role_filter)
    if status_filter == "active":
        users = users.filter(user__is_active=True)
    elif status_filter == "inactive":
        users = users.filter(user__is_active=False)
    users = users.distinct()
    if request.method == "POST":
        act = request.POST.get("action")
        if act == "profile":
            profile.business_name = request.POST.get(
                "business_name", profile.business_name
            )
            profile.business_address = request.POST.get(
                "business_address", profile.business_address
            )
            profile.business_phone = request.POST.get(
                "business_phone", profile.business_phone
            )
            profile.business_email = request.POST.get(
                "business_email", profile.business_email
            )
            profile.business_website = request.POST.get(
                "business_website", profile.business_website
            )
            currency_code = request.POST.get("currency_code", profile.currency_code)
            if currency_code in dict(BusinessProfile.CURRENCY_CHOICES):
                profile.currency_code = currency_code
            color_fields = (
                "theme_color", "dashboard_color", "workspace_color",
                "sidebar_color", "text_color",
            )
            colors = {
                field: request.POST.get(field, getattr(profile, field))
                for field in color_fields
            }
            if any(not re.fullmatch(r"#[0-9a-fA-F]{6}", color) for color in colors.values()):
                messages.error(request, "Choose valid six-digit colors.")
                return redirect("settings")
            for field, color in colors.items():
                setattr(profile, field, color.lower())
            if request.FILES.get("logo"):
                profile.logo = request.FILES["logo"]
            profile.save()
            messages.success(request, "Business profile updated.")
        elif act == "create_user":
            if not can_manage_users:
                messages.error(request, "You cannot create users.")
                return redirect("settings")
            username = request.POST.get("username", "").strip()
            email = request.POST.get("email", "").strip()
            first_name = request.POST.get("first_name", "").strip()
            last_name = request.POST.get("last_name", "").strip()
            password = request.POST.get("password", "")
            password_confirm = request.POST.get("password_confirm", "")
            new_role = request.POST.get("role")
            selected_permissions = request.POST.getlist("permissions")
            try:
                site_scope = parse_user_site_scope(request.POST)
            except ValidationError as exc:
                messages.error(request, str(exc))
                return redirect("settings")
            if not username or not password:
                messages.error(request, "Username and password are required.")
                return redirect("settings")
            if password != password_confirm:
                messages.error(request, "Passwords do not match.")
                return redirect("settings")
            if User.objects.filter(username__iexact=username).exists():
                messages.error(request, "A user with that username already exists.")
                return redirect("settings")
            if new_role not in role_value_set():
                messages.error(request, "Choose a valid role.")
                return redirect("settings")
            if not can_manage_admins and (new_role == UserProfile.ROLE_ADMIN
                    or UserProfile.ROLE_ADMIN in selected_permissions):
                messages.error(request, "Only an Admin can grant Admin access.")
                return redirect("settings")
            admin_grant = (new_role == UserProfile.ROLE_ADMIN
                           or UserProfile.ROLE_ADMIN in selected_permissions)
            user = User.objects.create_user(
                username=username,
                email=email,
                password=password,
                first_name=first_name,
                last_name=last_name,
                is_active=request.POST.get("is_active") == "on",
                is_staff=admin_grant,
                is_superuser=admin_grant,
            )
            profile_obj, _created = UserProfile.objects.get_or_create(user=user)
            profile_obj.role = new_role
            profile_obj.save(update_fields=["role"])
            set_user_role_permissions(user, selected_permissions, new_role)
            save_user_site_scope(profile_obj, site_scope)
            messages.success(request, f"User {user.username} created.")
        elif act == "update_user":
            if not can_manage_users:
                messages.error(request, "You cannot update users.")
                return redirect("settings")
            user_id = request.POST.get("user_id")
            new_role = request.POST.get("role")
            selected_permissions = request.POST.getlist("permissions")
            try:
                site_scope = parse_user_site_scope(request.POST)
            except ValidationError as exc:
                messages.error(request, str(exc))
                return redirect("settings")
            if new_role not in role_value_set():
                messages.error(request, "Choose a valid role.")
                return redirect("settings")
            user = get_object_or_404(User, pk=user_id)
            if not can_manage_admins and (user.is_superuser
                    or user.profile.role == UserProfile.ROLE_ADMIN
                    or UserProfile.ROLE_ADMIN in get_selected_role_permissions(user)
                    or new_role == UserProfile.ROLE_ADMIN
                    or UserProfile.ROLE_ADMIN in selected_permissions):
                messages.error(request, "Only an Admin can manage Admin users or permissions.")
                return redirect("settings")
            old_admin_grant = (user.profile.role == UserProfile.ROLE_ADMIN
                               or UserProfile.ROLE_ADMIN in get_selected_role_permissions(user))
            admin_grant = (new_role == UserProfile.ROLE_ADMIN
                           or UserProfile.ROLE_ADMIN in selected_permissions)
            user.email = request.POST.get("email", "").strip()
            user.first_name = request.POST.get("first_name", "").strip()
            user.last_name = request.POST.get("last_name", "").strip()
            if user == request.user:
                user.is_active = True
            else:
                user.is_active = request.POST.get("is_active") == "on"
            user.is_superuser = admin_grant or (user.is_superuser and not old_admin_grant)
            user.is_staff = user.is_superuser
            user.save(
                update_fields=[
                    "email",
                    "first_name",
                    "last_name",
                    "is_active",
                    "is_staff",
                    "is_superuser",
                ]
            )
            profile_obj, _created = UserProfile.objects.get_or_create(user=user)
            profile_obj.role = new_role
            profile_obj.save(update_fields=["role"])
            set_user_role_permissions(user, selected_permissions, new_role)
            save_user_site_scope(profile_obj, site_scope)
            messages.success(request, f"User {user.username} updated.")
        return redirect("settings")
    for user_profile in users:
        selected_permissions = get_selected_role_permissions(user_profile.user)
        user_profile.assigned_role_permissions = sorted(selected_permissions or {user_profile.role})
        user_profile.assigned_location_ids = set(user_profile.allowed_locations.values_list("pk", flat=True))
        user_profile.assigned_site_ids = set(user_profile.allowed_sites.values_list("pk", flat=True))
        user_profile.scope_label = (
            "All locations" if user_profile.access_all_sites else
            f"{len(user_profile.assigned_location_ids)} locations, {len(user_profile.assigned_site_ids)} sites"
        )
        user_profile.can_edit = can_manage_users and (
            can_manage_admins or not (
                user_profile.user.is_superuser
                or user_profile.role == UserProfile.ROLE_ADMIN
                or UserProfile.ROLE_ADMIN in selected_permissions
            )
        )
    return render(
        request,
        "settings.html",
        {
            "profile": profile,
            "currency_choices": BusinessProfile.CURRENCY_CHOICES,
            "users": users,
            "role_choices": (
                UserProfile.ROLE_CHOICES if can_manage_admins else
                [choice for choice in UserProfile.ROLE_CHOICES
                 if choice[0] != UserProfile.ROLE_ADMIN]
            ),
            "access_locations": BusinessLocation.objects.order_by("name"),
            "access_sites": Site.objects.select_related("location").order_by("location__name", "name"),
            "can_manage_users": can_manage_users,
            "can_manage_admins": can_manage_admins,
            "search_query": search_query,
            "role_filter": role_filter,
            "status_filter": status_filter,
        },
    )


# ---------- Notice Board ----------


@role_required(
    "Owner",
    "Admin",
    "General Manager",
    "Procurement",
    "Finance",
    "Warehouse",
    "Warehouse Manager",
    "Sales",
    "Sales Attendant",
    "Store Manager",
    "Operations",
)
def notice_board(request):
    form = NoticeTaskForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        task = form.save(commit=False)
        task.created_by = request.user
        task.save()
        messages.success(request, f"Task sent to {task.target_role}.")
        return redirect("notice_board")

    tasks = list(
        NoticeTask.objects.select_related("created_by", "completed_by").filter(
            Q(title__icontains=request.GET.get("q", ""))
            | Q(details__icontains=request.GET.get("q", ""))
            | Q(target_role__icontains=request.GET.get("q", ""))
        ).order_by(
            "completed_at", "-created_at"
        )[:200]
    )
    for task in tasks:
        task.can_mark_done = _can_complete_notice_task(request, task)
    user_roles = _current_user_roles(request)
    my_open_count = sum(
        1
        for task in tasks
        if not task.is_done and task.target_role in _effective_notice_roles(user_roles)
    )
    return render(
        request,
        "notice_board.html",
        {"form": form, "tasks": tasks, "my_open_count": my_open_count},
    )


@role_required(
    "Owner",
    "Admin",
    "General Manager",
    "Procurement",
    "Finance",
    "Warehouse",
    "Warehouse Manager",
    "Sales",
    "Sales Attendant",
    "Store Manager",
    "Operations",
)
def notice_task_done(request, pk):
    task = get_object_or_404(NoticeTask, pk=pk)
    if request.method == "POST":
        if _can_complete_notice_task(request, task):
            task.mark_done(request.user)
            messages.success(request, f"Task '{task.title}' marked done.")
        else:
            messages.error(request, "Only the receiving team can mark this task done.")
    return redirect("notice_board")


# ---------- Procurement ----------


@role_required("Owner", "Procurement", "Warehouse", "Finance")
def procurement_list(request):
    status_filter = request.GET.get("status", "")
    pos = (
        PurchaseOrder.objects.select_related("supplier", "parent_order")
        .order_by("-id")
    )
    if status_filter:
        pos = pos.filter(status=status_filter)
    q = request.GET.get("q", "").strip()
    if q:
        pos = pos.filter(Q(code__icontains=q) | Q(supplier__name__icontains=q)
                         | Q(lines__item__sku__icontains=q)).distinct()
    return render(
        request,
        "procurement/list.html",
        {
            "pos": pos,
            "status_choices": PurchaseOrder.STATUS_CHOICES,
            "current_status": status_filter,
        },
    )


@role_required("Owner", "Procurement", "Warehouse", "Finance")
def procurement_detail(request, pk):
    po = get_object_or_404(
        PurchaseOrder.objects.select_related("supplier", "parent_order")
        .prefetch_related("lines__item", "lines__split_orders"), pk=pk,
    )
    return render(request, "procurement/detail.html", {
        "po": po,
        "items": InventoryItem.objects.order_by("name"),
        "suppliers": Supplier.objects.exclude(pk=po.supplier_id).order_by("name"),
        "status_choices": PurchaseOrder.STATUS_CHOICES,
    })


def _po_line_values(request):
    try:
        quantity = int(request.POST.get("quantity", ""))
        price = Decimal(request.POST.get("unit_price", ""))
        DecimalValidator(14, 2)(price)
    except (ValueError, ArithmeticError, ValidationError) as exc:
        raise ValidationError("Enter a whole-number quantity and a valid unit price.") from exc
    if quantity < 1 or not price.is_finite() or price < 0:
        raise ValidationError("Quantity must be positive and price cannot be negative.")
    return quantity, price


@role_required("Owner", "Procurement", "Warehouse")
def procurement_add_line(request, pk):
    po = get_object_or_404(PurchaseOrder, pk=pk)
    if request.method == "POST":
        try:
            if po.received_at or po.is_split:
                raise ValidationError("Received and split purchase orders cannot add entries.")
            item = InventoryItem.objects.get(pk=request.POST.get("item"))
            if po.lines.filter(item=item).exists():
                raise ValidationError("This item is already on the purchase order.")
            quantity, price = _po_line_values(request)
            PurchaseOrderLine.objects.create(
                purchase_order=po, item=item, quantity=quantity, unit_price=price,
            )
            messages.success(request, "Entry added.")
        except (InventoryItem.DoesNotExist, ValueError):
            messages.error(request, "Choose a valid item.")
        except ValidationError as exc:
            messages.error(request, "; ".join(exc.messages))
    return redirect("procurement_detail", pk=pk)


@role_required("Owner", "Procurement", "Warehouse")
def procurement_update_line(request, pk):
    line = get_object_or_404(PurchaseOrderLine.objects.select_related("purchase_order"), pk=pk)
    if request.method == "POST":
        try:
            if line.purchase_order.received_at or line.purchase_order.is_split or line.split_orders.exists():
                raise ValidationError("Received or split-linked entries cannot be edited here.")
            quantity, price = _po_line_values(request)
            line.quantity = quantity
            line.unit_price = price
            line.save(update_fields=["quantity", "unit_price"])
            messages.success(request, "Entry updated.")
        except ValidationError as exc:
            messages.error(request, "; ".join(exc.messages))
    return redirect("procurement_detail", pk=line.purchase_order_id)


@role_required("Owner", "Procurement", "Warehouse")
def procurement_delete_line(request, pk):
    line = get_object_or_404(PurchaseOrderLine.objects.select_related("purchase_order"), pk=pk)
    if request.method == "POST":
        if line.purchase_order.received_at or line.purchase_order.is_split or line.split_orders.exists():
            messages.error(request, "Received or split-linked entries cannot be deleted.")
        else:
            line.delete()
            messages.success(request, "Entry deleted.")
    return redirect("procurement_detail", pk=line.purchase_order_id)


@role_required("Owner", "Procurement", "Warehouse")
def procurement_create(request):
    items = InventoryItem.objects.all().order_by("name")
    form = PurchaseOrderForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        try:
            lines = _parse_purchase_order_lines(request.POST)
        except ValidationError as exc:
            messages.error(request, "; ".join(exc.messages))
        else:
            try:
                with transaction.atomic():
                    po = form.save(commit=False)
                    po.code = generate_code("PO")
                    po.save()
                    for ln in lines:
                        item_id = ln.get("item_id")
                        if "new_item" in ln:
                            details = ln["new_item"]
                            category = Category.objects.filter(
                                name__iexact=details["category"], parent__isnull=True,
                            ).first() or Category.objects.create(name=details["category"])
                            brand = None
                            if details["brand"]:
                                brand = Brand.objects.filter(name__iexact=details["brand"]).first()
                                brand = brand or Brand.objects.create(name=details["brand"])
                            item = InventoryItem.objects.create(
                                name=details["name"],
                                sku=details["sku"] or f"PO-{uuid.uuid4().hex[:12].upper()}",
                                unit=details["unit"], category=category.name,
                                category_ref=category, brand=brand, supplier=po.supplier,
                                unit_cost=ln["unit_price"],
                            )
                            item_id = item.pk
                        PurchaseOrderLine.objects.create(
                            purchase_order=po,
                            item_id=item_id,
                            quantity=ln["quantity"],
                            unit_price=ln["unit_price"],
                        )
            except IntegrityError:
                messages.error(request, "An item SKU or purchase-order code was already used. Check the details and retry.")
            else:
                messages.success(request, f"Purchase order {po.code} created.")
                return redirect("procurement_list")
    indices = sorted({int(match.group(1)) for key in request.POST for match in
                      [re.fullmatch(r"line_(\d+)_item", key)] if match}) if request.method == "POST" else [0]
    line_rows = [
        {
            "index": index, "number": index + 1,
            "item_id": request.POST.get(f"line_{index}_item", ""),
            "qty": request.POST.get(f"line_{index}_qty", "1"),
            "price": request.POST.get(f"line_{index}_price", "0"),
            "name": request.POST.get(f"line_{index}_name", ""),
            "sku": request.POST.get(f"line_{index}_sku", ""),
            "unit": request.POST.get(f"line_{index}_unit", ""),
            "category": request.POST.get(f"line_{index}_category", ""),
            "brand": request.POST.get(f"line_{index}_brand", ""),
        }
        for index in indices
    ] or [{"index": 0, "number": 1, "item_id": "", "qty": "1", "price": "0"}]
    return render(request, "procurement/create.html", {
        "form": form, "items": items, "line_rows": line_rows,
        "next_line_index": max(indices, default=0) + 1,
    })


@role_required("Owner", "Procurement", "Warehouse")
def procurement_update_status(request, pk):
    po = get_object_or_404(PurchaseOrder, pk=pk)
    if request.method == "POST":
        form = PurchaseOrderStatusForm(request.POST, instance=po)
        if form.is_valid():
            form.save()
            messages.success(request, f"{po.code} updated.")
        else:
            messages.error(request, "; ".join(
                str(error) for errors in form.errors.values() for error in errors
            ))
    return redirect("procurement_detail", pk=pk)


@role_required("Owner", "Procurement", "Warehouse")
def procurement_split_line(request, pk):
    line = get_object_or_404(
        PurchaseOrderLine.objects.select_related("purchase_order", "item"), pk=pk
    )
    if request.method == "POST":
        try:
            supplier = Supplier.objects.get(pk=request.POST.get("supplier"))
            split_po = split_purchase_order_line(
                parent_line=line,
                supplier=supplier,
                quantity=request.POST.get("quantity", 0),
            )
            messages.success(
                request,
                f"Created split PO {split_po.code}; main PO balance was updated.",
            )
        except Supplier.DoesNotExist:
            messages.error(request, "Choose a supplier for the split quantity.")
        except (ValidationError, ValueError) as e:
            messages.error(request, str(e))
    return redirect("procurement_detail", pk=line.purchase_order_id)


@role_required("Owner", "Procurement", "Warehouse")
def procurement_update_split_quantity(request, pk):
    split_po = get_object_or_404(PurchaseOrder, pk=pk)
    if request.method == "POST":
        try:
            update_purchase_order_split_quantity(
                split_po=split_po,
                quantity=request.POST.get("quantity", 0),
            )
            messages.success(request, f"Split quantity for {split_po.code} updated.")
        except (
            PurchaseOrderLine.DoesNotExist,
            PurchaseOrderLine.MultipleObjectsReturned,
            ValidationError,
            ValueError,
        ) as e:
            messages.error(request, str(e))
    return redirect("procurement_detail", pk=pk)


@role_required("Owner", "Procurement", "Warehouse")
def warehouse_receive(request, pk):
    po = get_object_or_404(PurchaseOrder.objects.prefetch_related("lines__item"), pk=pk)
    if request.method == "POST":
        line_updates = [
            {
                "line": line,
                "received_quantity": request.POST.get(f"received_{line.pk}", 0),
                "damaged_quantity": request.POST.get(f"damaged_{line.pk}", 0),
                "missing_quantity": request.POST.get(f"missing_{line.pk}", 0),
                "selling_price": request.POST.get(f"selling_price_{line.pk}") or None,
                "category_id": request.POST.get(f"category_{line.pk}") or None,
                "brand_id": request.POST.get(f"brand_{line.pk}") or None,
            }
            for line in po.lines.all()
        ]
        try:
            warehouse_id = request.POST.get("destination_warehouse")
            if not warehouse_id:
                raise ValidationError("Choose a destination warehouse.")
            warehouse = get_object_or_404(Location, pk=warehouse_id,
                                          kind=Location.KIND_WAREHOUSE)
            require_stock_place_access(request.user, warehouse)
            receive_purchase_order(po, line_updates, destination_warehouse=warehouse)
            messages.success(request, f"PO {po.code} received. Inventory updated.")
            return redirect("procurement_detail", pk=pk)
        except (ValidationError, ValueError, TypeError) as e:
            messages.error(request, str(e))
    return render(
        request,
        "procurement/receive.html",
        {
            "po": po,
            "categories": Category.objects.order_by("name"),
            "brands": Brand.objects.order_by("name"),
            "warehouses": accessible_stock_places(request.user).filter(kind=Location.KIND_WAREHOUSE).select_related("site").order_by("site__name", "name"),
        },
    )


# ---------- Inventory ----------


@role_required("Owner", "Warehouse", "Sales", "Operations")
def inventory_list(request):
    q = request.GET.get("q", "").strip()
    items = InventoryItem.objects.all().order_by("name")
    if q:
        items = items.filter(Q(name__icontains=q) | Q(sku__icontains=q)
                             | Q(barcode__icontains=q) | Q(category__icontains=q)
                             | Q(brand__name__icontains=q))
    locations = list(accessible_stock_places(request.user).select_related(
        "parent", "parent__parent", "site").order_by("name"))
    location_paths = {location.pk: location.path for location in locations}
    deepest_first = sorted(
        locations, key=lambda location: location.full_path.count(" / "),
        reverse=True,
    )
    items = list(
        items.prefetch_related("stock_locations__location", "brand", "supplier")
    )
    scoped_reserved = {}
    if not has_all_site_access(request.user):
        scoped_reserved = dict(SalesOrderLine.objects.filter(
            sales_order__in=scoped_sales_orders(request.user, SalesOrder.objects.filter(
                status=SalesOrder.STATUS_PROCESSING))
        ).values("item_id").annotate(total=Sum("quantity")).values_list("item_id", "total"))
    for item in items:
        visible_location_ids = set(location_paths)
        direct = {row.location_id: row.quantity for row in item.stock_locations.all()
                  if row.location_id in visible_location_ids}
        item.stock_on_hand = sum(direct.values())
        if not has_all_site_access(request.user):
            item.reserved_stock = scoped_reserved.get(item.pk, 0)
        site_totals = {}
        for location in locations:
            key = ((location.site.code, location.site.name) if location.site_id else
                   (location.geographic_location.code, "Front store"))
            site_totals[key] = site_totals.get(key, 0) + direct.get(location.pk, 0)
        item.site_balances = [(f"{code} / {name}", quantity)
                              for (code, name), quantity in site_totals.items() if quantity]
        totals = direct.copy()
        for location in deepest_first:
            if location.parent_id:
                totals[location.parent_id] = totals.get(location.parent_id, 0) + totals.get(location.pk, 0)
        item.store_qty = sum(
            direct.get(location.pk, 0) for location in locations
            if location.role == Location.ROLE_FRONT
            or (location.parent and location.parent.role == Location.ROLE_FRONT)
        )
        item.warehouse_qty = item.stock_on_hand - item.store_qty
        item.location_balances = [
            {"path": location_paths[location.pk], "direct": direct.get(location.pk, 0),
             "quantity": totals.get(location.pk, 0)}
            for location in locations if totals.get(location.pk, 0) > 0
        ]
    return render(
        request,
        "inventory/list.html",
        {"items": items, "q": q},
    )


@role_required("Owner", "Warehouse")
def inventory_create(request):
    form = InventoryItemForm(request.POST or None, request.FILES or None)
    form.fields["warehouse_location"].queryset = accessible_stock_places(request.user).filter(
        pk__in=Location.valid_stock_locations().values("pk"))
    if request.method == "POST" and form.is_valid():
        qty = form.cleaned_data.get("quantity_stocked") or 0
        location = form.cleaned_data.get("warehouse_location")
        if qty > 0:
            require_stock_place_access(request.user, location)
        item = form.save()
        if qty > 0:
            record_stock_movement(
                kind=StockMovement.KIND_PURCHASE,
                item=item,
                quantity=qty,
                destination=location,
                reference=f"STK-{timezone.now().strftime('%Y%m%d%H%M%S')}",
                note="Warehouse stocking form",
                user=request.user if request.user.is_authenticated else None,
            )
        messages.success(
            request,
            _("Item %(sku)s added with %(qty)s units stocked.")
            % {"sku": item.sku, "qty": qty},
        )
        return redirect("inventory_list")
    return render(
        request, "inventory/form.html", {"form": form, "title": _("Add New Item")}
    )


@role_required("Owner", "Warehouse")
def inventory_edit(request, pk):
    item = get_object_or_404(InventoryItem, pk=pk)
    if not has_all_site_access(request.user) and item.stock_locations.exclude(
        location__in=accessible_stock_places(request.user)
    ).exists():
        raise PermissionDenied("This shared item has stock outside your assigned sites.")
    form = InventoryItemForm(request.POST or None, request.FILES or None, instance=item)
    form.fields["warehouse_location"].queryset = accessible_stock_places(request.user).filter(
        pk__in=Location.valid_stock_locations().values("pk"))
    if request.method == "POST" and form.is_valid():
        qty = form.cleaned_data.get("quantity_stocked") or 0
        location = form.cleaned_data.get("warehouse_location")
        if qty > 0:
            require_stock_place_access(request.user, location)
        item = form.save()
        if qty > 0:
            record_stock_movement(
                kind=StockMovement.KIND_PURCHASE,
                item=item,
                quantity=qty,
                destination=location,
                reference=f"STK-{timezone.now().strftime('%Y%m%d%H%M%S')}",
                note="Additional warehouse stock",
                user=request.user if request.user.is_authenticated else None,
            )
        messages.success(request, _("Item %(sku)s updated.") % {"sku": item.sku})
        return redirect("inventory_list")
    return render(
        request,
        "inventory/form.html",
        {
            "form": form,
            "title": _("Edit %(sku)s") % {"sku": item.sku},
            "item": item,
        },
    )


# ---------- Sales ----------


@role_required("Owner", "Sales", "Finance")
def sales_list(request):
    status_filter = request.GET.get("status", "")
    orders = scoped_sales_orders(request.user, SalesOrder.objects.select_related("client")).order_by("-id")
    if status_filter:
        orders = orders.filter(status=status_filter)
    q = request.GET.get("q", "").strip()
    if q:
        orders = orders.filter(Q(code__icontains=q) | Q(client__name__icontains=q)
                               | Q(front_store__name__icontains=q)
                               | Q(lines__item__sku__icontains=q)).distinct()
    return render(
        request,
        "sales/list.html",
        {
            "orders": orders,
            "status_choices": SalesOrder.STATUS_CHOICES,
            "current_status": status_filter,
        },
    )


@role_required("Owner", "Sales")
def sales_create(request):
    clients = Client.objects.all().order_by("name")
    front_stores = list(Location.front_stores().filter(site__in=accessible_sites(request.user)).select_related("site", "site__location").order_by("site__location__name", "site__name"))
    site_id = request.POST.get("site") if request.method == "POST" else request.GET.get("site")
    store = next((front for front in front_stores if str(front.site_id) == str(site_id)), None)
    if request.method == "GET" and store is None:
        store = front_stores[0] if front_stores else None
    items = list(InventoryItem.objects.all().order_by("name"))
    site_stock = {
        str(front.site_id): {
            str(item.pk): get_available_front_store_quantity(item, front)
            for item in items
        } for front in front_stores
    }
    initial_lines = []
    if request.method == "POST":
        index = 0
        while f"line_{index}_item" in request.POST:
            initial_lines.append({
                "item": request.POST.get(f"line_{index}_item", ""),
                "qty": request.POST.get(f"line_{index}_qty", "1"),
                "price": request.POST.get(f"line_{index}_price", "0"),
            })
            index += 1
    context = {
        "clients": clients,
        "items": items,
        "payment_modes": Payment.MODE_CHOICES,
        "front_stores": front_stores,
        "selected_front_store": store,
        "site_stock": site_stock,
        "initial_lines": initial_lines,
        "submission_key": request.POST.get("submission_key") if request.method == "POST" else uuid.uuid4().hex,
        "today": timezone.localdate(),
    }
    if request.method == "POST":
        if not store:
            messages.error(request, "Select a valid site with a front store.")
            return render(request, "sales/create.html", context)
        submission_key = (request.POST.get("submission_key") or "").strip()
        if not submission_key or len(submission_key) > 64:
            messages.error(request, "Refresh the POS page before submitting this sale.")
            return render(request, "sales/create.html", context)
        existing = SalesOrder.objects.filter(pos_submission_key=submission_key).first()
        if existing:
            return redirect("sales_detail", pk=existing.pk)
        action = request.POST.get("sale_action")
        if action not in ("handover", "order"):
            messages.error(request, "Choose Complete & hand over or Save order/backorder.")
            return render(request, "sales/create.html", context)
        sale_type = request.POST.get("sale_type", "pay_now")
        if sale_type not in ("pay_now", "credit"):
            messages.error(request, "Choose Pay now or Sell on credit.")
            return render(request, "sales/create.html", context)
        try:
            credit_due_date = parse_date(request.POST.get("credit_due_date", "")) if sale_type == "credit" else None
        except ValueError:
            credit_due_date = None
        client_id = request.POST.get("client")
        try:
            deposit = Decimal(request.POST.get("deposit", "0") or "0")
            discount = Decimal(request.POST.get("discount", "0") or "0")
            tax = Decimal(request.POST.get("tax", "0") or "0")
        except (ValueError, ArithmeticError):
            messages.error(request, "Enter valid payment, discount and tax amounts.")
            return render(request, "sales/create.html", context)
        if sale_type == "credit" and not client_id:
            messages.error(request, "Choose a named customer for a credit sale.")
            return render(request, "sales/create.html", context)
        if client_id:
            try:
                client = Client.objects.get(pk=int(client_id))
            except (Client.DoesNotExist, ValueError, TypeError):
                messages.error(request, "Please select a valid client.")
                return render(request, "sales/create.html", context)
        else:
            client, _ = Client.objects.get_or_create(
                name="Walk-in Customer",
                defaults={
                    "phone": "-",
                    "email": "walkin@example.com",
                    "credit_limit": 0,
                },
            )
        if not initial_lines or any(not line["item"] for line in initial_lines):
            messages.error(request, "Add at least one order line.")
            return render(request, "sales/create.html", context)
        parsed = []
        for ln in initial_lines:
            try:
                it = InventoryItem.objects.get(pk=int(ln["item"]))
                parsed.append(
                    {
                        "item": it,
                        "quantity": int(ln["qty"]),
                        "unit_price": Decimal(ln["price"]),
                    }
                )
            except (InventoryItem.DoesNotExist, ValueError, ArithmeticError):
                messages.error(request, "Check the item, quantity and price on every line.")
                return render(request, "sales/create.html", context)
        try:
            order = create_sales_order_with_invoice(
                client=client,
                estimated_delivery_date=None,
                allow_override=action == "order",
                lines=parsed,
                deposit=deposit,
                discount_amount=discount,
                tax_amount=tax,
                payment_method=request.POST.get("payment_method", Payment.MODE_CASH),
                payment_transaction_id=request.POST.get("transaction_id", ""),
                salesperson=request.user if request.user.is_authenticated else None,
                front_store=store,
                fulfill_immediately=action == "handover",
                pos_submission_key=submission_key,
                is_credit_sale=sale_type == "credit",
                credit_due_date=credit_due_date,
            )
            change = max(Decimal("0"), deposit - order.total_due) if action == "handover" and order.payment_method == Payment.MODE_CASH else Decimal("0")
            success = f"Sale {order.code} handed over." if action == "handover" else f"Order {order.code} saved; stock has not been handed over."
            if change:
                success += f" Change due: {change:.2f}."
            if order.is_credit_sale:
                success += f" Credit balance due: {order.invoice.balance:.2f} by {order.credit_due_date}."
            messages.success(request, success)
            return redirect("sales_detail", pk=order.pk)
        except IntegrityError:
            existing = SalesOrder.objects.filter(pos_submission_key=submission_key).first()
            if existing:
                return redirect("sales_detail", pk=existing.pk)
            raise
        except ValidationError as e:
            msg = e.messages[0]
            messages.error(request, msg)
    return render(request, "sales/create.html", context)


@role_required("Owner", "Sales", "Finance")
def sales_detail(request, pk):
    order = get_object_or_404(
        scoped_sales_orders(request.user, SalesOrder.objects.select_related("client").prefetch_related("lines__item")),
        pk=pk,
    )
    invoice = getattr(order, "invoice", None)
    payments = invoice.payments.all() if invoice else []
    receipts = (
        Receipt.objects.filter(payment__invoice=invoice).order_by("-id")
        if invoice
        else []
    )
    source_quotation = getattr(order, "source_quotation", None)
    return render(
        request,
        "sales/detail.html",
        {
            "order": order,
            "invoice": invoice,
            "payments": payments,
            "receipts": receipts,
            "source_quotation": source_quotation,
            "payment_modes": Payment.MODE_CHOICES,
        },
    )


@role_required("Owner", "Warehouse", "Sales")
def sales_deliver(request, pk):
    order = get_object_or_404(scoped_sales_orders(request.user, SalesOrder.objects.all()), pk=pk)
    if request.method == "POST":
        try:
            deliver_sales_order(order)
            messages.success(request, f"Order {order.code} marked as delivered.")
        except ValidationError as e:
            msg = e.message if hasattr(e, "message") else str(e)
            messages.error(request, msg)
    return redirect("sales_detail", pk=pk)


@role_required("Owner", "Finance")
def sales_pay_invoice(request, pk):
    invoice = get_object_or_404(Invoice.objects.filter(sales_order__in=scoped_sales_orders(request.user, SalesOrder.objects.all())), pk=pk)
    if request.method == "POST":
        amount_str = (request.POST.get("amount", "0") or "0").strip()
        mode = request.POST.get("mode", Payment.MODE_CASH)
        try:
            receipt = create_payment_and_receipt(
                invoice=invoice, amount=Decimal(amount_str), mode=mode,
                transaction_id=request.POST.get("transaction_id", ""),
            )
            messages.success(
                request, f"Payment recorded. Receipt {receipt.code} generated."
            )
        except (ValidationError, Exception) as e:
            msg = e.messages[0] if isinstance(e, ValidationError) else str(e)
            messages.error(request, msg)
    return redirect("sales_detail", pk=invoice.sales_order.pk)


# ---------- Billing ----------


@role_required("Owner", "Finance")
def billing_overview(request):
    invoices = Invoice.objects.filter(sales_order__in=scoped_sales_orders(request.user, SalesOrder.objects.all())).select_related("client", "sales_order").order_by("-id")
    q = request.GET.get("q", "").strip()
    if q:
        invoices = invoices.filter(Q(code__icontains=q) | Q(client__name__icontains=q)
                                   | Q(sales_order__code__icontains=q))
    agg = invoices.aggregate(
        ti=Sum("total_amount"), tp=Sum("paid_amount"), tb=Sum("balance")
    )
    return render(
        request,
        "billing/overview.html",
        {
            "invoices": invoices,
            "total_invoiced": agg["ti"] or 0,
            "total_paid": agg["tp"] or 0,
            "total_balance": agg["tb"] or 0,
            "payment_modes": Payment.MODE_CHOICES,
        },
    )


@role_required("Owner", "Finance")
def billing_pay_invoice(request, pk):
    invoice = get_object_or_404(Invoice.objects.filter(sales_order__in=scoped_sales_orders(request.user, SalesOrder.objects.all())), pk=pk)
    if request.method == "POST":
        amount_str = (request.POST.get("amount", "0") or "0").strip()
        mode = request.POST.get("mode", Payment.MODE_CASH)
        try:
            receipt = create_payment_and_receipt(
                invoice=invoice, amount=Decimal(amount_str), mode=mode,
                transaction_id=request.POST.get("transaction_id", ""),
            )
            messages.success(request, f"Payment saved. Receipt: {receipt.code}")
        except (ValidationError, Exception) as e:
            msg = e.messages[0] if isinstance(e, ValidationError) else str(e)
            messages.error(request, msg)
    return redirect("billing_overview")


@role_required("Owner", "Finance")
def billing_expenses(request):
    require_company_wide_access(request.user)
    form = ExpenseForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, _("Expense recorded."))
        return redirect("billing_expenses")
    expenses = Expense.objects.select_related("supplier").order_by("-id")
    q = request.GET.get("q", "").strip()
    if q:
        expenses = expenses.filter(Q(notes__icontains=q) | Q(expense_type__icontains=q)
                                   | Q(supplier__name__icontains=q))
    total = expenses.aggregate(x=Sum("amount")).get("x") or 0
    return render(
        request,
        "billing/expenses.html",
        {"form": form, "expenses": expenses, "total": total},
    )


# ---------- Contacts ----------


@role_required("Owner", "Sales", "Finance")
def contacts_suppliers(request):
    form = SupplierForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        s = form.save()
        messages.success(request, f"Supplier '{s.name}' added.")
        return redirect("contacts_suppliers")
    return render(
        request,
        "contacts/suppliers.html",
        {
            "form": form,
            "suppliers": Supplier.objects.filter(
                Q(name__icontains=request.GET.get("q", ""))
                | Q(contact_person__icontains=request.GET.get("q", ""))
            ).order_by("name"),
        },
    )


@role_required("Owner", "Sales", "Finance")
def contacts_edit_supplier(request, pk):
    supplier = get_object_or_404(Supplier, pk=pk)
    form = SupplierForm(request.POST or None, instance=supplier)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, f"Supplier '{supplier.name}' updated.")
        return redirect("contacts_suppliers")
    return render(
        request, "contacts/supplier_form.html", {"form": form, "supplier": supplier}
    )


@role_required("Owner", "Sales", "Finance")
def contacts_clients(request):
    form = ClientForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        c = form.save()
        messages.success(request, f"Client '{c.name}' added.")
        return redirect("contacts_clients")
    return render(
        request,
        "contacts/clients.html",
        {
            "form": form,
            "clients": Client.objects.filter(
                Q(name__icontains=request.GET.get("q", ""))
                | Q(contact_person__icontains=request.GET.get("q", ""))
                | Q(designation__icontains=request.GET.get("q", ""))
                | Q(phone__icontains=request.GET.get("q", ""))
                | Q(email__icontains=request.GET.get("q", ""))
            ).select_related("company").order_by("name", "contact_person"),
        },
    )


@role_required("Owner", "Sales", "Finance")
def contacts_edit_client(request, pk):
    client = get_object_or_404(Client, pk=pk)
    form = ClientForm(request.POST or None, instance=client)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, f"Client '{client.name}' updated.")
        return redirect("contacts_clients")
    return render(
        request, "contacts/client_form.html", {"form": form, "client": client}
    )


# ---------- Payroll ----------


@role_required("Owner", "Finance", "Operations")
def payroll_list(request):
    require_company_wide_access(request.user)
    month = request.GET.get("month", "")
    entries = PayrollEntry.objects.all().order_by("-date", "-id")
    q = request.GET.get("q", "").strip()
    if q:
        entries = entries.filter(Q(worker_name__icontains=q) | Q(role__icontains=q)
                                 | Q(notes__icontains=q))
    if month:
        try:
            year, mo = month.split("-")
            entries = entries.filter(date__year=int(year), date__month=int(mo))
        except ValueError:
            pass
    totals = entries.aggregate(total_pay=Sum("pay_per_role"))
    return render(
        request,
        "payroll/list.html",
        {"entries": entries, "totals": totals, "month": month},
    )


@role_required("Owner", "Finance", "Operations")
def payroll_create(request):
    require_company_wide_access(request.user)
    form = PayrollEntryForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        entry = form.save()
        messages.success(request, f"Payroll entry for {entry.role} recorded.")
        return redirect("payroll_list")
    return render(request, "payroll/create.html", {"form": form})


# ---------- Mining ----------


@role_required("Owner", "Operations")
def mining_list(request):
    require_company_wide_access(request.user)
    month = request.GET.get("month", "")
    entries = MiningEntry.objects.all().order_by("-date", "-id")
    q = request.GET.get("q", "").strip()
    if q:
        entries = entries.filter(Q(mineral_type__icontains=q) | Q(production_line__icontains=q))
    if month:
        try:
            year, mo = month.split("-")
            entries = entries.filter(date__year=int(year), date__month=int(mo))
        except ValueError:
            pass
    totals = entries.aggregate(
        total_produced=Sum("quantity_produced"),
        total_hours=Sum("hours_worked"),
    )
    return render(
        request,
        "mining/list.html",
        {"entries": entries, "totals": totals, "month": month},
    )


@role_required("Owner", "Operations")
def mining_create(request):
    require_company_wide_access(request.user)
    form = MiningEntryForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        entry = form.save()
        messages.success(request, f"Production entry for {entry.date} recorded.")
        return redirect("mining_list")
    return render(request, "mining/create.html", {"form": form})


# ---------- Documents ----------


@role_required("Owner", "Finance", "Sales")
def invoice_document(request, invoice_id):
    invoice = get_object_or_404(
        Invoice.objects.filter(sales_order__in=scoped_sales_orders(request.user, SalesOrder.objects.all())).select_related("client", "sales_order"), id=invoice_id
    )
    return render(
        request,
        "documents/invoice.html",
        {
            "invoice": invoice,
            "order": invoice.sales_order,
            "lines": invoice.sales_order.lines.select_related("item"),
        },
    )


@role_required("Owner", "Finance", "Sales")
def receipt_document(request, receipt_id):
    receipt = get_object_or_404(
        Receipt.objects.filter(payment__invoice__sales_order__in=scoped_sales_orders(request.user, SalesOrder.objects.all())).select_related(
            "payment", "payment__invoice", "payment__invoice__client"
        ),
        id=receipt_id,
    )
    return render(
        request,
        "documents/receipt.html",
        {
            "receipt": receipt,
            "invoice": receipt.payment.invoice,
            "client": receipt.payment.invoice.client,
        },
    )


# ---------- Quotations ----------


@role_required("Owner", "Sales", "Finance")
def quotation_list(request):
    status_filter = request.GET.get("status", "")
    quotes = (
        Quotation.objects.select_related("client", "converted_sales_order", "site__location", "front_store")
        .prefetch_related("lines")
        .order_by("-id")
    )
    quotes = scoped_quotations(request.user, quotes)
    if status_filter:
        quotes = quotes.filter(status=status_filter)
    site_id = request.GET.get("site", "")
    if site_id.isdigit():
        quotes = quotes.filter(site_id=site_id)
    q = request.GET.get("q", "").strip()
    if q:
        quotes = quotes.filter(Q(code__icontains=q) | Q(client__name__icontains=q)
                               | Q(lines__item__sku__icontains=q)
                               | Q(site__name__icontains=q)).distinct()
    return render(
        request,
        "quotations/list.html",
        {
            "quotes": quotes,
            "status_choices": Quotation.STATUS_CHOICES,
            "current_status": status_filter,
            "sites": accessible_sites(request.user).order_by("name"),
            "current_site": site_id,
        },
    )


@role_required("Owner", "Sales")
def quotation_create(request):
    clients = Client.objects.all().order_by("name")
    items = InventoryItem.objects.all().order_by("name")
    front_stores = Location.front_stores().filter(site__in=accessible_sites(request.user)).select_related("site", "site__location").order_by("site__name")
    site_stock = {}
    for balance in StockLocation.objects.filter(location__in=front_stores, quantity__gt=0):
        available = get_available_front_store_quantity(balance.item_id, balance.location)
        if available:
            site_stock.setdefault(str(balance.location.site_id), {})[str(balance.item_id)] = available
    form = QuotationForm(request.POST or None)
    form.fields["site"].queryset = accessible_sites(request.user)
    if request.method == "POST":
        raw_lines = _parse_lines(request.POST)
        if not form.is_valid():
            messages.error(request, "Please correct the errors below.")
        elif not raw_lines:
            messages.error(request, "Add at least one quotation line.")
        else:
            try:
                with transaction.atomic():
                    quote = form.save(commit=False)
                    front_store = front_stores.filter(site=quote.site).first()
                    if front_store is None:
                        raise ValidationError("Create a front store at the selected site before quoting.")
                    quote.front_store = front_store
                    requested = {}
                    for line in raw_lines:
                        if line["quantity"] <= 0:
                            raise ValidationError("Quotation quantities must be greater than zero.")
                        requested[line["item_id"]] = requested.get(line["item_id"], 0) + line["quantity"]
                    for item_id, quantity in requested.items():
                        available = get_available_front_store_quantity(item_id, front_store)
                        if quantity > available:
                            item = get_object_or_404(InventoryItem, pk=item_id)
                            raise ValidationError(
                                f"Only {available} {item.unit} of {item.sku} are available "
                                f"at {front_store.code}. Request stock first."
                            )
                    quote.code = generate_code("QT")
                    quote.full_clean()
                    quote.save()
                    for ln in raw_lines:
                        QuotationLine.objects.create(
                            quotation=quote,
                            item_id=ln["item_id"],
                            quantity=ln["quantity"],
                            unit_price=ln["unit_price"],
                        )
                messages.success(request, f"Quotation {quote.code} created.")
                return redirect("quotation_detail", pk=quote.pk)
            except ValidationError as exc:
                messages.error(request, str(exc))
    return render(
        request,
        "quotations/create.html",
        {"form": form, "clients": clients, "items": items,
         "front_stores": front_stores, "site_stock": site_stock,
         "today": timezone.localdate().isoformat()},
    )


@role_required("Owner", "Sales", "Finance")
def quotation_detail(request, pk):
    quote = get_object_or_404(
        scoped_quotations(request.user, Quotation.objects.select_related(
            "client", "converted_sales_order", "site__location", "front_store"
        ).prefetch_related("lines__item")),
        pk=pk,
    )
    converted_invoice = None
    converted_receipts = []
    if quote.converted_sales_order_id:
        converted_invoice = getattr(quote.converted_sales_order, "invoice", None)
        if converted_invoice:
            converted_receipts = Receipt.objects.filter(
                payment__invoice=converted_invoice
            ).order_by("-id")
    return render(
        request,
        "quotations/detail.html",
        {
            "quote": quote,
            "status_choices": Quotation.STATUS_CHOICES,
            "converted_invoice": converted_invoice,
            "converted_receipts": converted_receipts,
            "front_stores": Location.front_stores().filter(site__in=accessible_sites(request.user)).select_related("site", "geographic_location").order_by("site__name"),
        },
    )


@role_required("Owner", "Sales")
def quotation_set_status(request, pk):
    quote = get_object_or_404(scoped_quotations(request.user, Quotation.objects.all()), pk=pk)
    if request.method == "POST":
        new_status = request.POST.get("status")
        valid = {s for s, _ in Quotation.STATUS_CHOICES} - {Quotation.STATUS_CONVERTED}
        if new_status in valid and quote.status != Quotation.STATUS_CONVERTED:
            quote.status = new_status
            quote.save(update_fields=["status", "updated_at"])
            messages.success(request, f"Quotation marked as {new_status}.")
        else:
            messages.error(request, "Invalid status change.")
    return redirect("quotation_detail", pk=pk)


@role_required("Owner", "Sales", "Finance")
def quotation_convert(request, pk):
    quote = get_object_or_404(scoped_quotations(request.user, Quotation.objects.all()), pk=pk)
    if request.method == "POST":
        allow_override = request.POST.get("allow_no_stock_override") == "on"
        deposit_str = (request.POST.get("deposit", "0") or "0").strip()
        est_date = request.POST.get("estimated_delivery_date") or None
        try:
            deposit = Decimal(deposit_str)
        except Exception:
            deposit = Decimal("0")
        try:
            store_id = request.POST.get("front_store")
            if quote.site_id:
                front_store = quote.front_store
                if not front_store or str(front_store.pk) != store_id:
                    raise ValidationError("Use the quotation site's front store.")
            else:
                if not store_id:
                    raise ValidationError("Select a front store for this sale.")
                front_store = get_object_or_404(
                    Location.front_stores().filter(site__in=accessible_sites(request.user)), pk=store_id,
                )
            order = convert_quotation_to_sales_order(
                quote,
                allow_override=allow_override,
                deposit=deposit,
                estimated_delivery_date=est_date,
                front_store=front_store,
            )
            messages.success(
                request,
                f"Quotation {quote.code} converted to order {order.code}. "
                f"Invoice {order.invoice.code} generated.",
            )
            return redirect("sales_detail", pk=order.pk)
        except ValidationError as e:
            msg = e.message if hasattr(e, "message") else str(e)
            messages.error(request, msg)
    return redirect("quotation_detail", pk=pk)


@role_required("Owner", "Sales", "Finance")
def quotation_document(request, pk):
    quote = get_object_or_404(
        scoped_quotations(request.user, Quotation.objects.select_related("client", "site__location", "front_store").prefetch_related("lines__item")),
        pk=pk,
    )
    return render(
        request,
        "documents/quotation.html",
        {"quote": quote, "lines": quote.lines.select_related("item")},
    )


# ─── Financial Reports (Owner + Admin only) ───────────────────────────────────


@role_required("Owner", "Admin", "General Manager", "Store Manager")
def reports_overview(request):
    if not has_all_site_access(request.user):
        raise PermissionDenied("This report includes company-wide records without site attribution.")
    from datetime import date, timedelta

    today = timezone.localdate()
    start_str = request.GET.get("start") or (today - timedelta(days=30)).isoformat()
    end_str = request.GET.get("end") or today.isoformat()

    try:
        start = date.fromisoformat(start_str)
        end = date.fromisoformat(end_str)
    except ValueError:
        start = today - timedelta(days=30)
        end = today

    inv_q = Invoice.objects.filter(
        created_at__date__gte=start, created_at__date__lte=end
    )
    pay_q = Payment.objects.filter(
        created_at__date__gte=start, created_at__date__lte=end, is_refunded=False
    )
    exp_q = Expense.objects.filter(
        created_at__date__gte=start, created_at__date__lte=end
    )
    pr_q = PayrollEntry.objects.filter(date__gte=start, date__lte=end)
    mn_q = MiningEntry.objects.filter(date__gte=start, date__lte=end)

    invoiced = inv_q.aggregate(s=Sum("total_amount"))["s"] or Decimal("0")
    collected = pay_q.aggregate(s=Sum("amount"))["s"] or Decimal("0")
    expenses_total = exp_q.aggregate(s=Sum("amount"))["s"] or Decimal("0")
    payroll_total = pr_q.aggregate(s=Sum("pay_per_role"))["s"] or Decimal("0")

    ar_total = Invoice.objects.aggregate(s=Sum("balance"))["s"] or Decimal("0")
    overdue_30 = Invoice.objects.filter(
        balance__gt=0, created_at__date__lte=today - timedelta(days=30)
    ).aggregate(s=Sum("balance"))["s"] or Decimal("0")

    sales_net = collected
    inventory_valuation = sum(
        item.stock_on_hand * item.unit_cost for item in InventoryItem.objects.all()
    )
    warehouse_stock = list(
        StockLocation.objects.exclude(
            Q(location__role=Location.ROLE_FRONT) | Q(location__parent__role=Location.ROLE_FRONT)
        ).select_related(
            "item", "location"
        )
    )
    for row in warehouse_stock:
        row.value = row.quantity * row.item.unit_cost
    storefront_stock = list(
        StockLocation.objects.filter(
            Q(location__role=Location.ROLE_FRONT) | Q(location__parent__role=Location.ROLE_FRONT)
        ).select_related("item", "location")
    )
    low_stock_items = [
        item
        for item in InventoryItem.objects.all().order_by("name")
        if item.available_stock <= item.reorder_level
    ][:20]
    line_revenue = ExpressionWrapper(
        F("quantity") * F("unit_price"),
        output_field=DecimalField(max_digits=14, decimal_places=2),
    )
    fast_moving_items = (
        SalesOrderLine.objects.filter(sales_order__actual_delivery_date__gte=start)
        .values("item__sku", "item__name")
        .annotate(qty=Sum("quantity"), revenue=Sum(line_revenue))
        .order_by("-qty")[:10]
    )
    sold_item_ids = SalesOrderLine.objects.values_list("item_id", flat=True).distinct()
    dead_stock_items = list(
        InventoryItem.objects.exclude(id__in=sold_item_ids)
        .filter(stock_on_hand__gt=0)
        .order_by("name")[:20]
    )
    for item in dead_stock_items:
        item.stock_value = item.stock_on_hand * item.unit_cost
    transfer_history = StockMovement.objects.filter(
        kind=StockMovement.KIND_TRANSFER,
        created_at__date__gte=start,
        created_at__date__lte=end,
    ).select_related("item", "source", "destination", "user")[:20]
    supplier_purchase_history = (
        PurchaseOrderLine.objects.filter(
            purchase_order__created_at__date__gte=start,
            purchase_order__created_at__date__lte=end,
        )
        .values("purchase_order__supplier__name")
        .annotate(
            qty=Sum("quantity"),
            total=Sum(
                ExpressionWrapper(
                    F("quantity") * F("unit_price"),
                    output_field=DecimalField(max_digits=14, decimal_places=2),
                )
            ),
        )
        .order_by("-total")[:10]
    )

    payments_by_mode = (
        pay_q.values("mode")
        .annotate(total=Sum("amount"), count=Count("id"))
        .order_by("-total")
    )
    expenses_by_type = (
        exp_q.values("expense_type")
        .annotate(total=Sum("amount"), count=Count("id"))
        .order_by("-total")
    )
    expenses_by_supplier = (
        exp_q.exclude(supplier__isnull=True)
        .values("supplier__name")
        .annotate(total=Sum("amount"))
        .order_by("-total")[:10]
    )
    top_clients = (
        inv_q.values("client__name")
        .annotate(total=Sum("total_amount"), paid=Sum("paid_amount"))
        .order_by("-total")[:10]
    )
    payroll_by_role = (
        pr_q.values("role").annotate(total=Sum("pay_per_role")).order_by("-total")
    )
    payroll_by_worker = (
        pr_q.values("worker_name", "role", "department")
        .annotate(total=Sum("pay_per_role"), count=Count("id"))
        .order_by("-total")
    )
    payroll_by_department = (
        pr_q.values("department")
        .annotate(total=Sum("pay_per_role"), count=Count("id"))
        .order_by("department")
    )
    mining_by_mineral = (
        mn_q.values("mineral_type")
        .annotate(qty=Sum("quantity_produced"), hours=Sum("hours_worked"))
        .order_by("-qty")
    )
    outstanding_invoices = (
        Invoice.objects.filter(balance__gt=0)
        .select_related("client")
        .order_by("-balance")[:20]
    )

    return render(
        request,
        "reports/overview.html",
        {
            "start": start,
            "end": end,
            "invoiced": invoiced,
            "collected": collected,
            "expenses_total": expenses_total,
            "payroll_total": payroll_total,
            "sales_net": sales_net,
            "inventory_valuation": inventory_valuation,
            "ar_total": ar_total,
            "overdue_30": overdue_30,
            "payments_by_mode": payments_by_mode,
            "expenses_by_type": expenses_by_type,
            "expenses_by_supplier": expenses_by_supplier,
            "top_clients": top_clients,
            "payroll_by_role": payroll_by_role,
            "payroll_by_worker": payroll_by_worker,
            "payroll_by_department": payroll_by_department,
            "mining_by_mineral": mining_by_mineral,
            "outstanding_invoices": outstanding_invoices,
            "warehouse_stock": warehouse_stock,
            "storefront_stock": storefront_stock,
            "low_stock_items": low_stock_items,
            "fast_moving_items": fast_moving_items,
            "dead_stock_items": dead_stock_items,
            "transfer_history": transfer_history,
            "supplier_purchase_history": supplier_purchase_history,
        },
    )


# ─── Inventory Foundation Views ───────────────────────────────────────────────


@role_required("Owner", "Warehouse", "Operations")
def locations_list(request):
    if request.method == "POST":
        if not can_manage_place_structure(request.user):
            raise PermissionDenied("Only an Owner or Admin may manage locations and sites.")
        if request.POST.get("action") == "delete_location":
            location = get_object_or_404(Location, pk=request.POST.get("location_id"))
            if location.children.exists() or location.stock_items.exists():
                messages.error(request, "Move or remove child places and stock balances before deleting this stock place.")
            else:
                try:
                    code = location.code
                    location.delete()
                    messages.success(request, f"Stock place {code} deleted.")
                except (ProtectedError, IntegrityError):
                    messages.error(request, "This stock place is linked to records and cannot be deleted.")
            return redirect("locations_list")
        if request.POST.get("action") == "geographic_location":
            try:
                name = (request.POST.get("name") or "").strip()
                if not name:
                    raise ValidationError("Enter a location name.")
                BusinessLocation.objects.create(
                    name=name, code=(request.POST.get("code") or "").strip().upper()
                )
                messages.success(request, "Location added.")
            except (ValidationError, IntegrityError) as exc:
                messages.error(request, str(exc))
            return redirect("locations_list")
        if request.POST.get("action") == "rename_site":
            site = get_object_or_404(Site, pk=request.POST.get("site_id"))
            name = (request.POST.get("name") or "").strip()
            code = (request.POST.get("code") or site.code).strip().upper()
            if name:
                try:
                    site.name = name
                    site.code = code
                    site.save(update_fields=["name", "code"])
                    messages.success(request, "Site updated. Existing location codes and stock balances are unchanged.")
                except ValidationError as exc:
                    messages.error(request, str(exc))
            return redirect("locations_list")
        if request.POST.get("action") == "rename_location":
            location = get_object_or_404(Location, pk=request.POST.get("location_id"))
            name = (request.POST.get("name") or "").strip()
            if name:
                location.name = name
                location.save(update_fields=["name"])
                messages.success(request, "Location renamed; its code and stock history are unchanged.")
            return redirect("locations_list")
        if request.POST.get("action") == "site":
            name = (request.POST.get("name") or "").strip()
            code = (request.POST.get("code") or "").strip().upper()
            try:
                if not name:
                    raise ValidationError("Enter a site name.")
                geographic_location = get_object_or_404(
                    BusinessLocation, pk=request.POST.get("geographic_location")
                )
                Site.objects.create(name=name, code=code, location=geographic_location)
                messages.success(request, f"Site {code} added.")
            except (ValidationError, IntegrityError) as exc:
                messages.error(request, str(exc))
            return redirect("locations_list")
        name = (request.POST.get("name") or "").strip()
        kind = request.POST.get("kind") or Location.KIND_WAREHOUSE
        role = request.POST.get("role") or Location.ROLE_INTERNAL
        parent_id = request.POST.get("parent") or None
        geographic_location = BusinessLocation.objects.filter(
            pk=request.POST.get("geographic_location")
        ).first()
        site = Site.objects.filter(pk=request.POST.get("site")).first()
        parent = Location.objects.filter(pk=parent_id).first() if parent_id else None
        if parent:
            site = parent.site
            geographic_location = parent.geographic_location
        elif site:
            geographic_location = site.location
        if not name:
            messages.error(request, "Name is required.")
        elif not site and not (parent and parent.role == Location.ROLE_FRONT):
            messages.error(request, "Select a site.")
        else:
            try:
                code = Location.next_code(site=site, geographic_location=geographic_location,
                                          kind=kind, parent=parent, role=role)
                location = Location(name=name, code=code, kind=kind, role=role,
                                    site=site, geographic_location=geographic_location, parent=parent)
                location.full_clean()
                location.save()
                messages.success(request, f"Location {code} added.")
            except (ValidationError, ValueError, IntegrityError) as exc:
                messages.error(request, f"Invalid location: {exc}")
        return redirect("locations_list")

    locations = accessible_stock_places(request.user).select_related("parent", "site", "geographic_location")
    q = request.GET.get("q", "").strip()
    if q:
        locations = locations.filter(Q(code__icontains=q) | Q(name__icontains=q)
                                     | Q(site__name__icontains=q)
                                     | Q(geographic_location__name__icontains=q))
    return render(
        request,
        "inventory/locations.html",
        {
            "locations": locations,
            "kind_choices": Location.KIND_CHOICES,
            "sites": accessible_sites(request.user).order_by("name"),
            "geographic_locations": accessible_locations(request.user).order_by("name"),
            "role_choices": Location.ROLE_CHOICES,
            "can_manage_places": can_manage_place_structure(request.user),
        },
    )


def _stock_balance_data(user):
    balances = {}
    for row in StockLocation.objects.filter(location__in=accessible_stock_places(user)).values("item_id", "location_id", "quantity"):
        balances.setdefault(str(row["item_id"]), {})[str(row["location_id"])] = row["quantity"]
    return balances


@role_required("Owner", "Warehouse", "Operations")
def stock_transfer(request):
    items = InventoryItem.objects.all().order_by("name")
    locations = Location.valid_stock_locations().filter(site__in=accessible_sites(request.user)).select_related("parent", "parent__parent")
    submission_key = request.POST.get("submission_key") if request.method == "POST" else uuid.uuid4().hex
    if request.method == "POST":
        try:
            if not submission_key or not re.fullmatch(r"[0-9a-f]{32}", submission_key):
                raise ValidationError("Reload the form and try the transfer again.")
            item = get_object_or_404(InventoryItem, pk=request.POST.get("item"))
            source = get_object_or_404(Location, pk=request.POST.get("source"))
            destination = get_object_or_404(
                Location, pk=request.POST.get("destination")
            )
            require_stock_place_access(request.user, source)
            require_stock_place_access(request.user, destination)
            actual_scope = classify_transfer(source, destination)
            if request.POST.get("scope") and request.POST.get("scope") != actual_scope:
                raise ValidationError(f"This movement is {actual_scope}. Check the selected locations.")
            qty = int(request.POST.get("quantity") or 0)
            note = request.POST.get("note", "")
            record_stock_movement(
                kind=StockMovement.KIND_TRANSFER,
                item=item,
                quantity=qty,
                source=source,
                destination=destination,
                reference=f"TRF-{submission_key.upper()}",
                note=note,
                user=request.user if request.user.is_authenticated else None,
                submission_key=submission_key,
            )
            messages.success(
                request,
                f"Transferred {qty} {item.unit} of {item.sku} from "
                f"{source.code} to {destination.code}.",
            )
            return redirect("stock_movements")
        except ValidationError as e:
            messages.error(request, e.message if hasattr(e, "message") else str(e))
        except IntegrityError:
            messages.error(request, "This transfer was already submitted. Check the movement list.")
        except (ValueError, TypeError):
            messages.error(request, "Invalid form data.")
    return render(
        request,
        "inventory/transfer.html",
        {
            "items": items, "locations": locations,
            "balances": _stock_balance_data(request.user), "submission_key": submission_key,
        },
    )


@role_required("Owner", "Warehouse", "Operations")
def stock_adjust(request):
    items = InventoryItem.objects.all().order_by("name")
    locations = Location.valid_stock_locations().filter(site__in=accessible_sites(request.user)).select_related("parent", "parent__parent")
    submission_key = request.POST.get("submission_key") if request.method == "POST" else uuid.uuid4().hex
    if request.method == "POST":
        try:
            if not submission_key or not re.fullmatch(r"[0-9a-f]{32}", submission_key):
                raise ValidationError("Reload the form and try the adjustment again.")
            item = get_object_or_404(InventoryItem, pk=request.POST.get("item"))
            location = get_object_or_404(Location, pk=request.POST.get("location"))
            require_stock_place_access(request.user, location)
            direction = request.POST.get("direction")  # "add" or "remove"
            if direction not in ("add", "remove"):
                raise ValidationError("Choose add or remove.")
            qty = int(request.POST.get("quantity") or 0)
            reason = request.POST.get("reason", "")
            if not reason.strip():
                raise ValidationError("Enter a reason for this adjustment.")
            kwargs = dict(
                kind=StockMovement.KIND_ADJUSTMENT,
                item=item,
                quantity=qty,
                reference=f"ADJ-{submission_key.upper()}",
                note=reason,
                user=request.user if request.user.is_authenticated else None,
                submission_key=submission_key,
            )
            if direction == "add":
                kwargs["destination"] = location
            else:
                kwargs["source"] = location
            record_stock_movement(**kwargs)
            messages.success(
                request,
                f"Adjustment recorded: {direction} {qty} {item.unit} of "
                f"{item.sku} at {location.code}.",
            )
            return redirect("stock_movements")
        except ValidationError as e:
            messages.error(request, e.message if hasattr(e, "message") else str(e))
        except IntegrityError:
            messages.error(request, "This adjustment was already submitted. Check the movement list.")
        except (ValueError, TypeError):
            messages.error(request, "Invalid form data.")
    return render(
        request,
        "inventory/adjust.html",
        {
            "items": items, "locations": locations,
            "balances": _stock_balance_data(request.user), "submission_key": submission_key,
        },
    )


@role_required("Owner", "Warehouse", "Operations", "Sales", "Finance")
def stock_movements(request):
    q = request.GET.get("q", "").strip().lower()
    movements_qs = StockMovement.objects.select_related(
        "item", "source", "destination", "user"
    )
    movements_qs = scoped_stock_movements(request.user, movements_qs)
    movements = []
    item_balances = {}
    location_balances = {}
    current_totals = dict(
        StockLocation.objects.filter(location__in=accessible_stock_places(request.user)).values("item_id")
        .annotate(total=Sum("quantity"))
        .values_list("item_id", "total")
    )

    def location_balance(item_id, location_id):
        if not location_id:
            return None
        key = (item_id, location_id)
        if key not in location_balances:
            location_balances[key] = (
                StockLocation.objects.filter(item_id=item_id, location_id=location_id)
                .values_list("quantity", flat=True)
                .first()
                or 0
            )
        return location_balances[key]

    for movement in movements_qs.order_by("-created_at", "-pk").iterator(chunk_size=500):
        item_balances.setdefault(movement.item_id, current_totals.get(movement.item_id, 0))
        movement.source_stock_after = location_balance(
            movement.item_id, movement.source_id
        )
        movement.destination_stock_after = location_balance(
            movement.item_id, movement.destination_id
        )
        if movement.kind == StockMovement.KIND_PURCHASE:
            signed_quantity = movement.quantity
        elif movement.kind == StockMovement.KIND_SALE:
            signed_quantity = -movement.quantity
        elif movement.kind == StockMovement.KIND_ADJUSTMENT:
            signed_quantity = (
                movement.quantity if movement.destination_id else -movement.quantity
            )
        else:
            signed_quantity = 0
        movement.signed_quantity = signed_quantity
        movement.stock_after = item_balances[movement.item_id]
        item_balances[movement.item_id] -= signed_quantity
        if movement.source_id:
            location_balances[
                (movement.item_id, movement.source_id)
            ] += movement.quantity
        if movement.destination_id:
            location_balances[
                (movement.item_id, movement.destination_id)
            ] -= movement.quantity
        haystack = " ".join((movement.item.sku, movement.item.name,
                              movement.reference, movement.note,
                              movement.source.code if movement.source_id else "",
                              movement.destination.code if movement.destination_id else "",
                              movement.kind)).lower()
        if not q or q in haystack:
            movements.append(movement)
            if len(movements) >= 300:
                break
    return render(
        request,
        "inventory/movements.html",
        {"movements": movements},
    )


# ---------- Stock Requests ----------


def _selected_stock_location(post, prefix):
    """Resolve a warehouse -> optional partition store -> optional shelf path."""
    warehouse_id = post.get(f"{prefix}_warehouse")
    store_id = post.get(f"{prefix}_store")
    shelf_id = post.get(f"{prefix}_shelf")
    warehouse = (
        Location.objects.filter(pk=warehouse_id, kind=Location.KIND_WAREHOUSE).first()
        if warehouse_id else None
    )
    if warehouse is None:
        raise ValidationError(f"Select a valid {prefix} warehouse.")
    warehouse.full_clean()
    if post.get(f"{prefix}_area") and str(warehouse.geographic_location_id) != post.get(f"{prefix}_area"):
        raise ValidationError(f"Select a {prefix} warehouse in the chosen location.")
    if post.get(f"{prefix}_site") and str(warehouse.site_id) != post.get(f"{prefix}_site"):
        raise ValidationError(f"Select a {prefix} warehouse in the chosen site.")
    selected = warehouse
    if store_id:
        selected = Location.objects.filter(
            pk=store_id, kind=Location.KIND_STORE, parent=warehouse
        ).first()
        if selected is None:
            raise ValidationError(f"Select a partition store in the {prefix} warehouse.")
        selected.full_clean()
    if shelf_id:
        if not store_id:
            raise ValidationError(f"Select a {prefix} partition store before its shelf.")
        selected = Location.objects.filter(
            pk=shelf_id, kind=Location.KIND_SHELF, parent=selected
        ).first()
        if selected is None:
            raise ValidationError(f"Select a shelf in the {prefix} partition store.")
    selected.full_clean()
    return selected


@role_required("Owner", "Warehouse", "Sales", "Operations")
def stock_request_list(request):
    requests_qs = StockRequest.objects.select_related(
        "item", "source", "source__parent", "source__parent__parent",
        "destination", "destination__parent", "destination__parent__parent",
        "requested_by", "decided_by",
    )
    requests_qs = scoped_stock_requests(request.user, requests_qs)
    q = request.GET.get("q", "").strip()
    if q:
        requests_qs = requests_qs.filter(
            Q(item__sku__icontains=q) | Q(item__name__icontains=q)
            | Q(source__code__icontains=q) | Q(destination__code__icontains=q)
            | Q(note__icontains=q)
        )
    return render(
        request,
        "inventory/requests/list.html",
        {"requests": requests_qs},
    )


@role_required("Owner", "Sales", "Operations", "Warehouse")
def stock_request_create(request):
    items = InventoryItem.objects.order_by("name")
    locations = list(
        Location.valid_stock_locations().filter(site__in=accessible_sites(request.user))
        .select_related("parent")
        .order_by("kind", "name")
    )
    front_stores = Location.front_stores().filter(site__in=accessible_sites(request.user)).select_related("site", "site__location").order_by("site__name")
    if request.method == "POST":
        try:
            item = get_object_or_404(InventoryItem, pk=request.POST.get("item"))
            qty = int(request.POST.get("quantity") or 0)
            note = request.POST.get("note", "")
            if qty <= 0:
                raise ValidationError("Quantity must be > 0")
            source = _selected_stock_location(request.POST, "source")
            require_stock_place_access(request.user, source)
            if request.POST.get("destination_mode", "front") != "front":
                raise ValidationError("Stock requests can only replenish a front store. Use Warehouse Transfer for storage moves.")
            destination = Location.front_stores().filter(
                pk=request.POST.get("destination_front") or None
            ).first()
            if destination is None:
                raise ValidationError("Select a front store at the source location.")
            require_stock_place_access(request.user, destination)
            if request.POST.get("destination_site") and str(destination.site_id) != request.POST["destination_site"]:
                raise ValidationError("Select the front store for the chosen destination site.")
            available = get_stock_quantity(item, source)
            if available < qty:
                raise ValidationError(
                    f"Only {available} {item.unit} of {item.sku} "
                    f"is stored directly at {source.path}. Select the exact shelf or partition store holding it."
                )
            stock_request = StockRequest(
                item=item,
                quantity=qty,
                source=source,
                destination=destination,
                note=note,
                requested_by=request.user if request.user.is_authenticated else None,
            )
            stock_request.full_clean()
            stock_request.save()
            messages.success(request, f"Stock request raised for {qty} x {item.sku}.")
            return redirect("stock_request_list")
        except ValidationError as e:
            messages.error(request, e.message if hasattr(e, "message") else str(e))
        except (ValueError, TypeError):
            messages.error(request, "Invalid form data.")
    return render(
        request, "inventory/requests/create.html",
        {"items": items, "locations": locations, "front_stores": front_stores,
         "stock_balances": {f"{balance.item_id}:{balance.location_id}": balance.quantity
                            for balance in StockLocation.objects.filter(quantity__gt=0, location__in=accessible_stock_places(request.user))},
         "sites": accessible_sites(request.user).select_related("location").order_by("name"),
         "geographic_locations": accessible_locations(request.user).order_by("name")},
    )


@role_required("Owner", "Warehouse")
def stock_request_decide(request, pk):
    req = get_object_or_404(scoped_stock_requests(request.user, StockRequest.objects.all()), pk=pk)
    action = request.POST.get("action")
    if req.status != StockRequest.STATUS_PENDING:
        messages.error(request, "Only pending requests can be decided.")
        return redirect("stock_request_list")
    if action == "approve":
        req.status = StockRequest.STATUS_APPROVED
    elif action == "reject":
        req.status = StockRequest.STATUS_REJECTED
    else:
        messages.error(request, "Unknown action.")
        return redirect("stock_request_list")
    req.decided_by = request.user if request.user.is_authenticated else None
    req.decided_at = timezone.now()
    req.save(update_fields=["status", "decided_by", "decided_at", "updated_at"])
    messages.success(request, f"Request REQ-{req.pk} {req.status.lower()}.")
    return redirect("stock_request_list")


@role_required("Owner", "Warehouse")
def stock_request_fulfill(request, pk):
    req = get_object_or_404(scoped_stock_requests(request.user, StockRequest.objects.all()), pk=pk)
    try:
        fulfill_stock_request(
            req, user=request.user if request.user.is_authenticated else None
        )
        messages.success(request, f"Request REQ-{req.pk} fulfilled.")
    except ValidationError as e:
        messages.error(request, e.message if hasattr(e, "message") else str(e))
    return redirect("stock_request_list")


@role_required("Owner", "Sales", "Operations", "Warehouse")
def stock_request_cancel(request, pk):
    req = get_object_or_404(scoped_stock_requests(request.user, StockRequest.objects.all()), pk=pk)
    if req.status not in (StockRequest.STATUS_PENDING, StockRequest.STATUS_APPROVED):
        messages.error(request, "Only pending/approved requests can be cancelled.")
    else:
        req.status = StockRequest.STATUS_CANCELLED
        req.save(update_fields=["status", "updated_at"])
        messages.success(request, f"Request REQ-{req.pk} cancelled.")
    return redirect("stock_request_list")
