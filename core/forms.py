from django import forms
from django.db import transaction
from django.utils.translation import gettext_lazy as _

from .models import (
    Brand,
    Category,
    Client,
    ClientCompany,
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
    new_company = forms.CharField(max_length=200, required=False, label=_("New company"))

    class Meta:
        model = Client
        fields = ["client_type", "company", "new_company", "name", "contact_person", "designation", "phone", "email", "credit_limit"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["name"].required = False
        self.fields["company"].queryset = ClientCompany.objects.order_by("name")
        self.fields["company"].empty_label = _("Select an existing company")

    def clean(self):
        data = super().clean()
        kind = data.get("client_type")
        name = " ".join((data.get("name") or "").split())
        contact = " ".join((data.get("contact_person") or "").split())
        new_company = " ".join((data.get("new_company") or "").split())
        company = data.get("company")
        others = Client.objects.exclude(pk=self.instance.pk) if self.instance.pk else Client.objects.all()
        if kind == Client.TYPE_COMPANY:
            if company and new_company:
                self.add_error("new_company", _("Select a company or enter a new one, not both."))
            if not company and not new_company:
                self.add_error("company", _("Select or enter a company."))
            if not contact:
                self.add_error("contact_person", _("Enter the contact person's name."))
            if not data.get("designation", "").strip():
                self.add_error("designation", _("Enter the contact person's designation."))
            company_key = (company.name if company else new_company).casefold()
            if new_company and ClientCompany.objects.filter(name_key=company_key).exists():
                self.add_error("new_company", _("This company already exists. Select it from the list."))
            if company and contact and any(
                c.contact_person.strip().casefold() == contact.casefold()
                for c in others.filter(client_type=Client.TYPE_COMPANY, company=company)
            ):
                self.add_error("contact_person", _("This contact already has an account at this company."))
            data["name"] = company.name if company else new_company
            data["contact_person"] = contact
        elif kind == Client.TYPE_INDIVIDUAL:
            if not name:
                self.add_error("name", _("Enter the individual's name."))
            if name and data.get("phone") and any(
                c.name.strip().casefold() == name.casefold()
                and c.phone.strip() == data["phone"].strip()
                for c in others.filter(client_type=Client.TYPE_INDIVIDUAL)
            ):
                self.add_error("name", _("An individual with this name and phone already exists."))
            data["name"] = name
            data["company"] = None
            data["contact_person"] = ""
            data["designation"] = ""
        email = (data.get("email") or "").strip().casefold()
        if email and email != "walkin@example.com" and any(
            c.email.strip().casefold() == email
            and not (kind == Client.TYPE_COMPANY and company and c.company_id == company.pk)
            for c in others.exclude(email="")
        ):
            self.add_error("email", _("This email is already used by another client."))
        data["new_company"] = new_company
        return data

    @transaction.atomic
    def save(self, commit=True):
        client = super().save(commit=False)
        if client.client_type == Client.TYPE_COMPANY:
            if self.cleaned_data["new_company"]:
                company = ClientCompany(name=self.cleaned_data["new_company"])
                if commit:
                    company.save()
                client.company = company
            client.name = client.company.name
        else:
            client.company = None
        if commit:
            client.save()
        return client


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
        self.fields["warehouse_location"].empty_label = _("Select stock place")
        self.fields["supplier"].empty_label = _("No supplier selected")
        if self.instance and self.instance.pk:
            self.fields["quantity_stocked"].initial = 0

    def clean(self):
        cleaned = super().clean()
        if (cleaned.get("quantity_stocked") or 0) > 0 and not cleaned.get("warehouse_location"):
            self.add_error("warehouse_location", _("Select a stock place for the quantity stocked."))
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
