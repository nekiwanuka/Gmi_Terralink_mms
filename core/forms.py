from django import forms
from django.db import transaction
from django.utils.translation import gettext_lazy as _

from .models import (
    Brand,
    Category,
    Client,
    Expense,
    InventoryItem,
    Location,
    MiningEntry,
    NoticeTask,
    PayrollEntry,
    PurchaseOrder,
    PurchaseOrderLine,
    Quotation,
    Supplier,
)


class _StyledMixin:
    """Add form-input CSS class to every widget automatically."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            w = field.widget
            cls = w.attrs.get("class", "")
            w.attrs["class"] = f"{cls} form-input".strip()


class SupplierForm(_StyledMixin, forms.ModelForm):
    class Meta:
        model = Supplier
        fields = ["name", "country", "contact_person", "payment_terms"]


class ClientForm(_StyledMixin, forms.ModelForm):
    class Meta:
        model = Client
        fields = ["name", "phone", "email", "credit_limit"]


class InventoryItemForm(_StyledMixin, forms.ModelForm):
    quantity_stocked = forms.IntegerField(min_value=0, initial=0, required=False)
    category = forms.CharField(required=False, widget=forms.HiddenInput)
    new_category = forms.CharField(max_length=120, required=False)
    new_brand = forms.CharField(max_length=120, required=False)
    pieces_per_unit = forms.IntegerField(min_value=1, required=False)
    warehouse_location = forms.ModelChoiceField(
        queryset=Location.objects.none(), required=False
    )

    UNIT_CHOICES = [
        ("Piece", _("Piece")),
        ("Box", _("Box")),
        ("Kg", _("Kg")),
        ("Litre", _("Litre")),
        ("Metre", _("Metre")),
        ("Pack", _("Pack")),
        ("Set", _("Set")),
    ]

    unit = forms.ChoiceField(choices=UNIT_CHOICES)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["category_ref"].queryset = Category.objects.order_by("name")
        self.fields["brand"].queryset = Brand.objects.order_by("name")
        self.fields["warehouse_location"].queryset = Location.valid_stock_locations().order_by("kind", "name")
        self.fields["warehouse_location"].label_from_instance = lambda location: location.path
        self.fields["warehouse_location"].empty_label = _("Main Warehouse")
        self.fields["supplier"].empty_label = _("No supplier selected")
        if self.instance and self.instance.pk:
            self.fields["quantity_stocked"].initial = 0

    def clean(self):
        cleaned = super().clean()
        new_category = (cleaned.get("new_category") or "").strip()
        category = cleaned.get("category_ref")
        if new_category:
            cleaned["category"] = new_category
        elif category:
            cleaned["category"] = category.name
        elif self.instance.pk and self.instance.category:
            cleaned["category"] = self.instance.category
        else:
            self.add_error("category_ref", _("Select a category or enter a new one."))
        cleaned["new_category"] = new_category
        cleaned["new_brand"] = (cleaned.get("new_brand") or "").strip()
        return cleaned

    def save(self, commit=True):
        if not commit:
            return super().save(commit=False)
        with transaction.atomic():
            name = self.cleaned_data.get("new_category")
            if not name and not self.cleaned_data.get("category_ref"):
                name = self.instance.category
            if name:
                category = Category.objects.filter(
                    name__iexact=name, parent__isnull=True
                ).first()
                self.instance.category_ref = category or Category.objects.create(name=name)
                self.instance.category = self.instance.category_ref.name
            brand_name = self.cleaned_data.get("new_brand")
            if brand_name:
                brand = Brand.objects.filter(name__iexact=brand_name).first()
                self.instance.brand = brand or Brand.objects.create(name=brand_name)
            return super().save(commit=True)

    class Meta:
        model = InventoryItem
        fields = [
            "name",
            "description",
            "sku",
            "barcode",
            "category",
            "category_ref",
            "new_category",
            "brand",
            "new_brand",
            "unit",
            "pieces_per_unit",
            "weight_or_volume",
            "serial_number_tracking",
            "batch_number",
            "supplier",
            "unit_cost",
            "selling_price",
            "date_stocked",
            "expiry_date",
            "quantity_stocked",
            "reorder_level",
            "warehouse_location",
            "warehouse_position",
            "product_image",
            "status",
        ]
        widgets = {
            "description": forms.Textarea(attrs={"rows": 3}),
            "date_stocked": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
            "expiry_date": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
        }


class PurchaseOrderForm(_StyledMixin, forms.ModelForm):
    class Meta:
        model = PurchaseOrder
        fields = [
            "supplier",
            "expected_shipment_date",
            "bill_of_lading",
            "tracking_details",
        ]
        widgets = {
            "expected_shipment_date": forms.DateInput(
                attrs={"type": "date"}, format="%Y-%m-%d"
            ),
        }


class PurchaseOrderStatusForm(_StyledMixin, forms.ModelForm):
    class Meta:
        model = PurchaseOrder
        fields = ["status"]

    def clean_status(self):
        status = self.cleaned_data["status"]
        if status == PurchaseOrder.STATUS_ARRIVED and not self.instance.received_at:
            raise forms.ValidationError("Use Receive to mark an order Arrived and update stock.")
        if self.instance.received_at and status != PurchaseOrder.STATUS_ARRIVED:
            raise forms.ValidationError("A received order must remain Arrived.")
        return status


class ExpenseForm(_StyledMixin, forms.ModelForm):
    class Meta:
        model = Expense
        fields = ["expense_type", "supplier", "amount", "notes"]


class PayrollEntryForm(_StyledMixin, forms.ModelForm):
    class Meta:
        model = PayrollEntry
        fields = [
            "date",
            "worker_name",
            "department",
            "mining_activity",
            "role",
            "pay_per_role",
            "notes",
        ]
        widgets = {
            "date": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
        }


class MiningEntryForm(_StyledMixin, forms.ModelForm):
    class Meta:
        model = MiningEntry
        fields = [
            "date",
            "mineral_type",
            "quantity_produced",
            "hours_worked",
            "production_line",
            "line_staff_count",
            "expatriates_count",
        ]
        widgets = {
            "date": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
        }


class QuotationForm(_StyledMixin, forms.ModelForm):
    class Meta:
        model = Quotation
        fields = ["site", "client", "quote_date", "valid_until", "notes"]
        widgets = {
            "quote_date": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
            "valid_until": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
            "notes": forms.Textarea(attrs={"rows": 3}),
        }


class NoticeTaskForm(_StyledMixin, forms.ModelForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["target_role"].choices = [
            (value, _("Director / Owner") if value == "Owner" else label)
            for value, label in self.fields["target_role"].choices
        ]

    class Meta:
        model = NoticeTask
        fields = ["target_role", "title", "details"]
        labels = {
            "target_role": _("Send to"),
            "title": _("Task"),
            "details": _("Details"),
        }
        widgets = {
            "details": forms.Textarea(attrs={"rows": 3}),
        }
