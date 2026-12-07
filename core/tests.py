from decimal import Decimal
import json
import uuid

from django.contrib.auth import get_user_model
from django.apps import apps
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.utils import timezone

from .access import set_user_role_permissions, user_effective_roles
from .forms import ClientForm, InventoryItemForm, PurchaseOrderStatusForm
from .models import (
    Brand,
    BusinessLocation,
    BusinessProfile,
    Category,
    Client,
    ClientCompany,
    InventoryItem,
    Invoice,
    Location,
    Payment,
    PurchaseOrder,
    PurchaseOrderLine,
    SalesOrder,
    Site,
    StockMovement,
    StockRequest,
    Quotation,
    Supplier,
    SystemResetAudit,
    UserProfile,
    classify_transfer,
    create_payment_and_receipt,
    create_sales_order_with_invoice,
    deliver_sales_order,
    fulfill_stock_request,
    get_location_stock_quantity,
    get_main_store,
    get_main_warehouse,
    get_stock_quantity,
    record_stock_movement,
    receive_purchase_order,
    split_purchase_order_line,
    update_purchase_order_split_quantity,
)


class NoImplicitStockPlacesTests(TestCase):
    def test_deleted_designated_store_and_warehouse_stay_deleted(self):
        user = get_user_model().objects.create_superuser(
            username="places-admin", password="secret",
        )
        self.client.force_login(user)
        Location.objects.update(is_default_warehouse=False, is_default_store=False)
        area = BusinessLocation.objects.create(name="Test Area", code="TST")
        site = Site.objects.create(name="Test Site", code="TST", location=area)
        warehouse = Location.objects.create(
            name="Chosen Warehouse", code="TST-W01", kind=Location.KIND_WAREHOUSE,
            site=site, geographic_location=area, is_default_warehouse=True,
        )
        store = Location.objects.create(
            name="Chosen Store", code="TST-F01", kind=Location.KIND_STORE,
            role=Location.ROLE_FRONT, site=site, geographic_location=area,
            is_default_store=True,
        )
        for place in (store, warehouse):
            response = self.client.post("/inventory/locations/", {
                "action": "delete_location", "location_id": place.pk,
            })
            self.assertRedirects(response, "/inventory/locations/")
            self.assertFalse(Location.objects.filter(pk=place.pk).exists())
        count = Location.objects.count()
        for path in ("/", "/inventory/", "/reports/", "/inventory/locations/"):
            self.assertEqual(self.client.get(path).status_code, 200)
        self.assertEqual(Location.objects.count(), count)
        self.assertIsNone(get_main_warehouse())
        self.assertIsNone(get_main_store())


class ClientContactTests(TestCase):
    def test_client_page_creates_and_lists_company_contact(self):
        user = get_user_model().objects.create_superuser(
            username="client-admin", password="test-password"
        )
        self.client.force_login(user)
        response = self.client.post("/contacts/clients/", {
            "client_type": "Company", "new_company": "Movit Limited",
            "contact_person": "Marta Uwera", "designation": "Sales Manager",
            "phone": "0700000001", "email": "marta@example.com", "credit_limit": "0",
        })
        self.assertRedirects(response, "/contacts/clients/")
        page = self.client.get("/contacts/clients/?q=Marta")
        self.assertContains(page, "Movit Limited")
        self.assertContains(page, "Sales Manager")

    def test_company_can_have_distinct_contacts_without_duplicate_company(self):
        first = ClientForm(data={
            "client_type": "Company", "new_company": "Movit Limited",
            "contact_person": "Marta Uwera", "designation": "Sales Manager",
            "phone": "0700000001", "email": "marta@example.com", "credit_limit": "0",
        })
        self.assertTrue(first.is_valid(), first.errors)
        first_client = first.save()
        second = ClientForm(data={
            "client_type": "Company", "company": first_client.company_id,
            "contact_person": "Shina Mutunda", "designation": "Procurement Officer",
            "phone": "0700000002", "email": "marta@example.com", "credit_limit": "0",
        })
        self.assertTrue(second.is_valid(), second.errors)
        second_client = second.save()
        self.assertEqual(ClientCompany.objects.count(), 1)
        self.assertEqual(first_client.name, "Movit Limited")
        self.assertEqual(second_client.company, first_client.company)
        self.assertIn("Shina Mutunda", str(second_client))

        duplicate = ClientForm(data={
            "client_type": "Company", "company": first_client.company_id,
            "contact_person": "marta uwera", "designation": "Sales Manager",
            "phone": "0700000003", "email": "other@example.com", "credit_limit": "0",
        })
        self.assertFalse(duplicate.is_valid())
        self.assertIn("contact_person", duplicate.errors)
        self.assertFalse(ClientForm(data={
            "client_type": "Company", "new_company": "  MOVIT   LIMITED  ",
            "contact_person": "Other", "designation": "Buyer",
            "phone": "0700000004", "email": "other@example.com", "credit_limit": "0",
        }).is_valid())

    def test_individual_and_duplicate_email(self):
        first = ClientForm(data={
            "client_type": "Individual", "name": "Alex Buyer", "phone": "0700000005",
            "email": "alex@example.com", "credit_limit": "0",
        })
        self.assertTrue(first.is_valid(), first.errors)
        first.save()
        duplicate = ClientForm(data={
            "client_type": "Individual", "name": "Another Buyer", "phone": "0700000006",
            "email": "ALEX@example.com", "credit_limit": "0",
        })
        self.assertFalse(duplicate.is_valid())
        self.assertIn("email", duplicate.errors)

    def test_api_rejects_duplicate_company_contact(self):
        user = get_user_model().objects.create_superuser(
            username="client-api-admin", password="test-password"
        )
        self.client.force_login(user)
        company = ClientCompany.objects.create(name="Movit Limited")
        Client.objects.create(
            client_type=Client.TYPE_COMPANY, company=company,
            contact_person="Marta Uwera", designation="Sales Manager",
            phone="0700000001", email="marta@example.com",
        )
        response = self.client.post("/api/clients/", {
            "client_type": "Company", "company": company.pk,
            "name": "Movit Limited", "contact_person": "MARTA UWERA",
            "designation": "Sales Manager", "phone": "0700000009",
            "email": "new@example.com", "credit_limit": "0",
        })
        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(Client.objects.count(), 1)


class WorkflowGuideTests(TestCase):
    def test_workflow_describes_current_site_and_sales_process(self):
        user = get_user_model().objects.create_superuser(
            username="workflow-admin", password="test-password"
        )
        self.client.force_login(user)
        response = self.client.get("/workflow/")
        self.assertEqual(response.status_code, 200)
        for text in (
            "partition stores", "Stock Requests", "front store",
            "Sell on credit", "contact person and designation",
        ):
            self.assertContains(response, text)
        self.assertNotContains(response, "Click on the 'New Invoice' button")

    def test_new_business_profile_does_not_use_previous_company_contact_details(self):
        profile = BusinessProfile.objects.create()
        self.assertEqual(profile.business_name, "Your Business")
        for field in ("business_address", "business_phone", "business_email", "business_website"):
            self.assertEqual(getattr(profile, field), "")
        response = self.client.get("/login/")
        self.assertNotContains(response, "gmiterralinkinfo@gmail.com")
        self.assertNotContains(response, "www.gmi-terralink.com")


class ThemeColorSettingsTests(TestCase):
    def setUp(self):
        user = get_user_model().objects.create_superuser(
            username="theme-owner", password="test-password"
        )
        self.client.force_login(user)

    def test_theme_colors_are_saved_and_rendered_on_dashboard(self):
        response = self.client.post(
            "/settings/",
            {
                "action": "profile",
                "theme_color": "#2A6DC0",
                "dashboard_color": "#E5F0FF",
                "workspace_color": "#F0F4FA",
                "sidebar_color": "#F5F5F5",
                "text_color": "#123456",
            },
        )

        self.assertRedirects(response, "/settings/")
        profile = BusinessProfile.objects.get(pk=1)
        self.assertEqual(profile.theme_color, "#2a6dc0")
        self.assertEqual(profile.dashboard_color, "#e5f0ff")
        self.assertEqual(profile.workspace_color, "#f0f4fa")
        self.assertEqual(profile.sidebar_color, "#f5f5f5")
        self.assertEqual(profile.text_color, "#123456")
        settings_page = self.client.get("/settings/")
        self.assertContains(settings_page, 'name="theme_color" value="#2a6dc0"')
        self.assertContains(settings_page, 'name="text_color" value="#123456"')
        dashboard = self.client.get("/")
        self.assertContains(dashboard, "--brand-color: #2a6dc0")
        self.assertContains(dashboard, "--dashboard-color: #e5f0ff")
        self.assertContains(dashboard, "--workspace-color: #f0f4fa")
        self.assertContains(dashboard, "--sidebar-ink: #15171a")
        self.assertContains(dashboard, 'class="dashboard-page"')

    def test_invalid_theme_color_is_rejected(self):
        self.client.post("/settings/", {"action": "profile", "sidebar_color": "red;"})

        self.assertEqual(BusinessProfile.objects.get(pk=1).sidebar_color, "#0d0d0f")

    def test_login_uses_configured_business_identity_and_theme(self):
        profile, _created = BusinessProfile.objects.get_or_create(pk=1)
        profile.business_name = "Citi Scape Supplies"
        profile.business_address = "Kampala Central"
        profile.business_phone = "+256700000001"
        profile.business_email = "hello@citiscape.example"
        profile.business_website = "citiscape.example"
        profile.theme_color = "#265dc9"
        profile.save()
        self.client.logout()

        login_page = self.client.get("/login/")
        self.assertContains(login_page, "Citi Scape Supplies", count=3)
        self.assertContains(login_page, "--brand-color: #265dc9")
        self.assertContains(login_page, "/static/css/site.css?v=site-7")
        self.assertContains(login_page, "Kampala Central")
        self.assertContains(login_page, "+256700000001")
        self.assertContains(login_page, "hello@citiscape.example")
        self.assertContains(login_page, "citiscape.example")
        self.assertNotContains(login_page, "GMI Terralink")
        self.assertNotContains(login_page, "gmiterralinkinfo@gmail.com")


class PaymentTransactionIdTests(TestCase):
    def setUp(self):
        user = get_user_model().objects.create_superuser(
            username="payment-owner", password="test-password"
        )
        self.client.force_login(user)
        client = Client.objects.create(name="Payment Buyer", phone="123")
        self.order = SalesOrder.objects.create(code="SO-PAY-1", client=client)
        self.invoice = Invoice.objects.create(
            code="INV-PAY-1", sales_order=self.order, client=client,
            total_amount=Decimal("100.00"), balance=Decimal("100.00"),
        )

    def test_electronic_payment_requires_and_displays_transaction_id(self):
        response = self.client.post(f"/billing/pay/{self.invoice.pk}/", {
            "amount": "30.00", "mode": Payment.MODE_MOBILE,
        }, follow=True)
        self.assertContains(response, "Enter the transaction ID")
        self.assertFalse(Payment.objects.exists())

        response = self.client.post(f"/billing/pay/{self.invoice.pk}/", {
            "amount": "30.00", "mode": Payment.MODE_MOBILE,
            "transaction_id": "  MM-12345  ",
        })
        self.assertRedirects(response, "/billing/")
        payment = Payment.objects.get()
        self.assertEqual(payment.transaction_id, "MM-12345")
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.balance, Decimal("70.00"))
        detail = self.client.get(f"/sales/{self.order.pk}/")
        self.assertContains(detail, "MM-12345")
        receipt = self.client.get(f"/documents/receipt/{payment.receipt.pk}/")
        self.assertContains(receipt, "Transaction ID")
        self.assertContains(receipt, "MM-12345")

    def test_cash_can_omit_transaction_id_and_paid_payment_is_locked(self):
        receipt = create_payment_and_receipt(
            invoice=self.invoice, amount=Decimal("100.00"), mode=Payment.MODE_CASH,
        )
        self.assertEqual(receipt.payment.transaction_id, "")
        receipt.payment.transaction_id = "LATE-REF"
        with self.assertRaises(ValidationError):
            receipt.payment.save(update_fields=["transaction_id"])

    def test_payment_forms_include_transaction_id(self):
        self.assertContains(self.client.get("/sales/new/"), 'name="transaction_id"')
        self.assertContains(self.client.get(f"/sales/{self.order.pk}/"), 'name="transaction_id"')
        self.assertContains(self.client.get("/billing/"), 'name="transaction_id"')

    def test_pos_deposit_passes_transaction_id_to_payment(self):
        area = BusinessLocation.objects.create(name="Kampala", code="KAM")
        site = Site.objects.create(name="Central", code="CEN", location=area)
        front = Location.objects.create(
            name="Front", code="KAM-F01", kind=Location.KIND_STORE,
            role=Location.ROLE_FRONT, site=site, geographic_location=area,
        )
        item = InventoryItem.objects.create(
            sku="PAY-ITEM", name="Payment test item", category="Test", unit="Piece",
        )
        order = create_sales_order_with_invoice(
            client=self.invoice.client, estimated_delivery_date=None,
            allow_override=True, front_store=front,
            lines=[{"item": item, "quantity": 1, "unit_price": Decimal("20.00")}],
            deposit=Decimal("15.00"), payment_method=Payment.MODE_BANK,
            payment_transaction_id="BANK-987",
        )
        self.assertEqual(order.invoice.payments.get().transaction_id, "BANK-987")


class StockHierarchyTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser(
            username="stock-owner", password="test-password"
        )
        self.client.force_login(self.user)
        Location.objects.filter(is_default_warehouse=True).update(is_default_warehouse=False)
        self.area = BusinessLocation.objects.create(name="Kampala", code="KAM")
        self.site = Site.objects.create(name="Central Branch", code="CEN", location=self.area)
        self.warehouse = Location.objects.create(
            name="Kampala", code="KLA-WH", kind=Location.KIND_WAREHOUSE,
            is_default_warehouse=True, site=self.site,
        )
        self.east = Location.objects.create(
            name="East", code="EAST", kind=Location.KIND_STORE, parent=self.warehouse
        )
        self.shelf = Location.objects.create(
            name="Socket Shelf", code="SHELF-1", kind=Location.KIND_SHELF,
            parent=self.east,
        )
        self.front = Location.objects.create(
            name="Front", code="FRONT", kind=Location.KIND_STORE,
            role=Location.ROLE_FRONT, site=self.site,
        )
        self.item = InventoryItem.objects.create(
            sku="SOCKET-1", name="Socket", category="Electrical", unit="Piece"
        )

    def test_location_parent_rules(self):
        with self.assertRaises(ValidationError):
            Location(name="Orphan", code="ORPHAN", kind=Location.KIND_STORE).full_clean()
        with self.assertRaises(ValidationError):
            Location.objects.create(name="Orphan", code="ORPHAN", kind=Location.KIND_STORE)
        with self.assertRaises(ValidationError):
            Location(name="Wrong", code="WRONG", kind=Location.KIND_SHELF,
                     parent=self.warehouse).full_clean()
        with self.assertRaises(ValidationError):
            Location(name="Nested", code="NESTED", kind=Location.KIND_WAREHOUSE,
                     parent=self.east).full_clean()
        self.shelf.full_clean()
        self.assertEqual(self.shelf.path, "SHELF-1")
        self.assertEqual(self.shelf.full_path, "KAM / CEN / KLA-WH / EAST / SHELF-1")
        self.assertContains(self.client.get("/inventory/locations/"), 'data-kind="Store"')
        self.assertContains(self.client.get("/inventory/requests/new/"), 'data-parent="')
        self.client.post("/inventory/locations/", {
            "name": "Invalid Shelf", "code": "BAD-SHELF",
            "kind": Location.KIND_SHELF, "parent": self.warehouse.pk,
        })
        self.assertFalse(Location.objects.filter(code="BAD-SHELF").exists())

    def test_shelf_request_reduces_each_ancestor_balance_without_double_counting(self):
        record_stock_movement(
            kind=StockMovement.KIND_PURCHASE, item=self.item, quantity=1000,
            destination=self.shelf,
        )
        response = self.client.post("/inventory/requests/new/", {
            "item": self.item.pk, "quantity": 200,
            "source_warehouse": self.warehouse.pk,
            "source_store": self.east.pk, "source_shelf": self.shelf.pk,
            "destination_mode": "front", "destination_front": self.front.pk,
        })
        self.assertRedirects(response, "/inventory/requests/")
        req = StockRequest.objects.get(item=self.item)
        self.assertEqual(req.source, self.shelf)
        self.assertEqual(req.destination, self.front)
        self.assertEqual(get_stock_quantity(self.item, self.shelf), 1000)
        req.status = StockRequest.STATUS_APPROVED
        req.save(update_fields=["status"])
        fulfill_stock_request(req, self.user)
        self.item.refresh_from_db()
        self.assertEqual(get_stock_quantity(self.item, self.shelf), 800)
        self.assertEqual(get_location_stock_quantity(self.item, self.east), 800)
        self.assertEqual(get_location_stock_quantity(self.item, self.front), 200)
        self.assertEqual(get_location_stock_quantity(self.item, self.warehouse), 800)
        self.assertEqual(self.item.stock_on_hand, 1000)
        self.assertEqual(get_stock_quantity(self.item, self.warehouse), 0)
        ledger_item = next(
            item for item in self.client.get("/inventory/").context["items"]
            if item.pk == self.item.pk
        )
        self.assertEqual(ledger_item.warehouse_qty, 800)
        self.assertEqual(
            {entry["path"]: entry["quantity"] for entry in ledger_item.location_balances},
            {
                "KLA-WH": 800,
                "EAST": 800,
                "SHELF-1": 800,
                "FRONT": 200,
            },
        )

    def test_stock_requests_only_replenish_front_stores(self):
        page = self.client.get("/inventory/requests/new/")
        self.assertContains(page, 'name="destination_front"')
        self.assertNotContains(page, 'name="destination_mode"')
        self.assertNotContains(page, 'name="destination_warehouse"')
        self.assertContains(page, "For storage moves, use Warehouse Transfer.")
        record_stock_movement(
            kind=StockMovement.KIND_PURCHASE, item=self.item, quantity=20,
            destination=self.shelf,
        )
        storage_request = self.client.post("/inventory/requests/new/", {
            "item": self.item.pk, "quantity": 5,
            "source_warehouse": self.warehouse.pk,
            "source_store": self.east.pk, "source_shelf": self.shelf.pk,
            "destination_mode": "storage",
            "destination_warehouse": self.warehouse.pk,
        })
        self.assertEqual(storage_request.status_code, 200)
        self.assertFalse(StockRequest.objects.exists())
        self.assertContains(storage_request, "Stock requests can only replenish a front store.")
        missing_front = self.client.post("/inventory/requests/new/", {
            "item": self.item.pk, "quantity": 5,
            "source_warehouse": self.warehouse.pk,
            "source_store": self.east.pk, "source_shelf": self.shelf.pk,
        })
        self.assertEqual(missing_front.status_code, 200)
        self.assertContains(missing_front, "Select a front store at the source location.")
        self.assertFalse(StockRequest.objects.exists())
        front_request = self.client.post("/inventory/requests/new/", {
            "item": self.item.pk, "quantity": 5,
            "source_warehouse": self.warehouse.pk,
            "source_store": self.east.pk, "source_shelf": self.shelf.pk,
            "destination_front": self.front.pk,
        })
        self.assertRedirects(front_request, "/inventory/requests/")
        self.assertEqual(StockRequest.objects.get().destination, self.front)

    def test_old_storage_request_cannot_be_fulfilled(self):
        record_stock_movement(
            kind=StockMovement.KIND_PURCHASE, item=self.item, quantity=20,
            destination=self.shelf,
        )
        old_request = StockRequest.objects.create(
            item=self.item, quantity=5, source=self.shelf,
            destination=self.warehouse, status=StockRequest.STATUS_APPROVED,
        )
        with self.assertRaises(ValidationError):
            fulfill_stock_request(old_request, self.user)
        self.assertEqual(get_stock_quantity(self.item, self.shelf), 20)

    def test_request_rejects_mismatched_store_and_parent_without_direct_stock(self):
        other_warehouse = Location.objects.create(
            name="Other", code="OTHER-WH", kind=Location.KIND_WAREHOUSE,
            site=self.site, geographic_location=self.area,
        )
        response = self.client.post("/inventory/requests/new/", {
            "item": self.item.pk, "quantity": 10,
            "source_warehouse": other_warehouse.pk,
            "source_store": self.east.pk,
            "destination_mode": "front", "destination_front": self.front.pk,
        })
        self.assertEqual(response.status_code, 200)
        self.assertFalse(StockRequest.objects.exists())
        record_stock_movement(
            kind=StockMovement.KIND_PURCHASE, item=self.item, quantity=1000,
            destination=self.shelf,
        )
        response = self.client.post("/inventory/requests/new/", {
            "item": self.item.pk, "quantity": 10,
            "source_warehouse": self.warehouse.pk,
            "source_store": self.east.pk,
            "destination_mode": "front", "destination_front": self.front.pk,
        })
        self.assertEqual(response.status_code, 200)
        self.assertFalse(StockRequest.objects.exists())

    def test_direct_stock_at_each_level_and_transfer_without_double_counting(self):
        for location, quantity in (
            (self.warehouse, 100), (self.east, 50), (self.shelf, 25)
        ):
            record_stock_movement(
                kind=StockMovement.KIND_PURCHASE, item=self.item,
                quantity=quantity, destination=location,
            )
        self.assertEqual(get_location_stock_quantity(self.item, self.warehouse), 175)
        self.assertEqual(get_location_stock_quantity(self.item, self.east), 75)
        record_stock_movement(
            kind=StockMovement.KIND_TRANSFER, item=self.item, quantity=30,
            source=self.warehouse, destination=self.east,
        )
        self.item.refresh_from_db()
        self.assertEqual(get_stock_quantity(self.item, self.warehouse), 70)
        self.assertEqual(get_stock_quantity(self.item, self.east), 80)
        self.assertEqual(get_stock_quantity(self.item, self.shelf), 25)
        self.assertEqual(get_location_stock_quantity(self.item, self.warehouse), 175)
        self.assertEqual(self.item.stock_on_hand, 175)

    def test_transfer_and_adjustment_retry_do_not_duplicate_movements(self):
        record_stock_movement(
            kind=StockMovement.KIND_PURCHASE, item=self.item, quantity=100,
            destination=self.shelf,
        )
        transfer_key = uuid.uuid4().hex
        transfer = {
            "item": self.item.pk, "quantity": 30,
            "source": self.shelf.pk, "destination": self.front.pk,
            "submission_key": transfer_key,
        }
        self.assertRedirects(self.client.post("/inventory/transfer/", transfer),
                             "/inventory/movements/")
        self.assertRedirects(self.client.post("/inventory/transfer/", transfer),
                             "/inventory/movements/")
        self.assertEqual(StockMovement.objects.filter(submission_key=transfer_key).count(), 1)
        self.assertEqual(get_stock_quantity(self.item, self.shelf), 70)
        self.assertEqual(get_stock_quantity(self.item, self.front), 30)
        audit_page = self.client.get("/inventory/movements/")
        audited_transfer = next(m for m in audit_page.context["movements"]
                                if m.submission_key == transfer_key)
        self.assertEqual(audited_transfer.source_stock_after, 70)
        self.assertEqual(audited_transfer.destination_stock_after, 30)
        self.assertEqual(audited_transfer.stock_after, 100)
        transfer_page = self.client.get("/inventory/transfer/")
        self.assertEqual(transfer_page.context["balances"][str(self.item.pk)][str(self.shelf.pk)], 70)
        self.assertNotContains(transfer_page, "on hand")

        adjustment_key = uuid.uuid4().hex
        adjustment = {
            "item": self.item.pk, "location": self.shelf.pk,
            "direction": "remove", "quantity": 10, "reason": "Damaged",
            "submission_key": adjustment_key,
        }
        self.assertRedirects(self.client.post("/inventory/adjust/", adjustment),
                             "/inventory/movements/")
        self.assertRedirects(self.client.post("/inventory/adjust/", adjustment),
                             "/inventory/movements/")
        self.assertEqual(StockMovement.objects.filter(submission_key=adjustment_key).count(), 1)
        self.assertEqual(get_stock_quantity(self.item, self.shelf), 60)
        self.item.refresh_from_db()
        self.assertEqual(self.item.stock_on_hand, 90)
        filtered_audit = self.client.get(f"/inventory/movements/?q=TRF-{transfer_key.upper()}")
        self.assertEqual(len(filtered_audit.context["movements"]), 1)
        self.assertEqual(filtered_audit.context["movements"][0].source_stock_after, 70)
        self.assertEqual(filtered_audit.context["movements"][0].stock_after, 100)

    def test_site_scopes_front_requests_and_classifies_transfers(self):
        front_shelf = Location.objects.create(
            name="Front Shelf", code="KAM-F01-H01", kind=Location.KIND_SHELF,
            parent=self.front,
        )
        self.assertIn(front_shelf, Location.valid_stock_locations())
        self.assertEqual(classify_transfer(self.shelf, front_shelf), "Warehouse to front store")
        second = Location.objects.create(
            name="Kampala Warehouse Two", code="KAM-W02",
            kind=Location.KIND_WAREHOUSE, site=self.site,
        )
        mbale_area = BusinessLocation.objects.create(name="Mbale", code="MBA")
        mbale = Site.objects.create(name="Mbale Branch", code="MBL", location=mbale_area)
        mbale_warehouse = Location.objects.create(
            name="Mbale Warehouse", code="MBA-W01",
            kind=Location.KIND_WAREHOUSE, site=mbale,
        )
        self.assertEqual(Location.next_code(site=self.site, kind=Location.KIND_WAREHOUSE), "KAM-CEN-W01")
        self.assertEqual(classify_transfer(self.shelf, second), "Between warehouses")
        self.assertEqual(classify_transfer(self.shelf, self.front), "Warehouse to front store")
        self.assertEqual(classify_transfer(self.shelf, mbale_warehouse), "Between locations")
        east_site = Site.objects.create(name="East Yard", code="EAS", location=self.area)
        east_wh = Location.objects.create(name="East Yard Warehouse", code="KAM-EAS-W01",
                                          kind=Location.KIND_WAREHOUSE, site=east_site)
        self.assertEqual(classify_transfer(self.shelf, east_wh), "Between sites")
        self.assertEqual(classify_transfer(east_wh, self.front), "Warehouse to front store")
        record_stock_movement(kind="Purchase", item=self.item, quantity=10,
                              destination=east_wh)
        same_location_request = self.client.post("/inventory/requests/new/", {
            "item": self.item.pk, "quantity": 5,
            "source_area": self.area.pk, "source_site": east_site.pk,
            "source_warehouse": east_wh.pk,
            "destination_mode": "front", "destination_site": self.site.pk,
            "destination_front": self.front.pk,
        })
        self.assertRedirects(same_location_request, "/inventory/requests/")
        self.assertEqual(StockRequest.objects.filter(source=east_wh, destination=self.front).count(), 1)
        req = StockRequest.objects.get(source=east_wh, destination=self.front)
        req.status = StockRequest.STATUS_APPROVED
        req.save(update_fields=["status"])
        fulfill_stock_request(req, self.user)
        self.assertEqual(get_stock_quantity(self.item, east_wh), 5)
        self.assertEqual(get_stock_quantity(self.item, self.front), 5)
        with self.assertRaises(ValidationError):
            Location.objects.create(name="Another Front", code="KAM-F02", kind="Store",
                                    role=Location.ROLE_FRONT, site=self.site)
        record_stock_movement(kind="Purchase", item=self.item, quantity=20,
                              destination=mbale_warehouse)
        response = self.client.post("/inventory/requests/new/", {
            "item": self.item.pk, "quantity": 5,
            "source_warehouse": mbale_warehouse.pk,
            "destination_mode": "front", "destination_front": self.front.pk,
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(StockRequest.objects.filter(source=mbale_warehouse).count(), 0)

    def test_sale_uses_chosen_front_store_balance(self):
        record_stock_movement(kind="Purchase", item=self.item, quantity=12,
                              destination=self.front)
        client = Client.objects.create(name="Buyer", phone="123")
        order = create_sales_order_with_invoice(
            client=client, estimated_delivery_date=None, allow_override=False,
            lines=[{"item": self.item, "quantity": 5, "unit_price": Decimal("2.00")}],
            front_store=self.front,
        )
        self.assertEqual(order.front_store_id, self.front.pk)
        deliver_sales_order(order)
        self.assertEqual(get_stock_quantity(self.item, self.front), 7)
        self.assertEqual(get_location_stock_quantity(self.item, self.warehouse), 0)

    def test_site_assignment_filters_sales_and_blocks_direct_writes(self):
        other_site = Site.objects.create(name="West Branch", code="WES", location=self.area)
        other_front = Location.objects.create(
            name="West Front", code="KAM-WES-F01", kind=Location.KIND_STORE,
            role=Location.ROLE_FRONT, site=other_site,
        )
        buyer = Client.objects.create(name="Scope Buyer", phone="234")
        own_order = SalesOrder.objects.create(code="SO-SCOPE-OWN", client=buyer, front_store=self.front)
        other_order = SalesOrder.objects.create(code="SO-SCOPE-OTHER", client=buyer, front_store=other_front)
        own_invoice = Invoice.objects.create(code="INV-SCOPE-OWN", sales_order=own_order, client=buyer,
                                             total_amount=Decimal("5"), balance=Decimal("5"))
        other_invoice = Invoice.objects.create(code="INV-SCOPE-OTHER", sales_order=other_order, client=buyer,
                                               total_amount=Decimal("9"), balance=Decimal("9"))
        other_quote = Quotation.objects.create(code="QT-SCOPE-OTHER", client=buyer,
                                               site=other_site, front_store=other_front)
        user = get_user_model().objects.create_user(username="branch-sales", password="pass")
        user.profile.role = UserProfile.ROLE_GENERAL_MANAGER
        user.profile.access_all_sites = False
        user.profile.save(update_fields=["role", "access_all_sites"])
        user.profile.allowed_sites.add(self.site)
        self.client.force_login(user)

        pos = self.client.get("/sales/new/")
        self.assertContains(pos, self.site.name)
        self.assertNotContains(pos, other_site.name)
        self.assertEqual(self.client.get(f"/sales/{own_order.pk}/").status_code, 200)
        self.assertEqual(self.client.get(f"/sales/{other_order.pk}/").status_code, 404)
        self.assertEqual(self.client.get(f"/quotations/{other_quote.pk}/").status_code, 404)
        self.assertEqual(self.client.get(f"/documents/invoice/{other_invoice.pk}/").status_code, 404)
        self.assertEqual(list(self.client.get("/billing/").context["invoices"]), [own_invoice])
        self.assertEqual(self.client.get("/api/sales-orders/").status_code, 403)
        rejected = self.client.post("/sales/new/", {
            "site": other_site.pk, "submission_key": uuid.uuid4().hex,
            "sale_action": "order", "line_0_item": self.item.pk,
            "line_0_qty": 1, "line_0_price": "10",
        })
        self.assertContains(rejected, "Select a valid site")
        self.assertEqual(SalesOrder.objects.count(), 2)
        dashboard = self.client.get("/")
        self.assertEqual(dashboard.status_code, 200)
        self.assertEqual(list(dashboard.context["recent_orders"]), [own_order])
        self.assertEqual(self.client.get("/reports/").status_code, 403)

    def test_location_assignment_includes_sites_and_guards_stock_routes(self):
        other_area = BusinessLocation.objects.create(name="Mbale", code="MBA")
        other_site = Site.objects.create(name="Mbale Branch", code="MBL", location=other_area)
        other_wh = Location.objects.create(
            name="Mbale WH", code="MBA-MBL-W01", kind=Location.KIND_WAREHOUSE,
            site=other_site,
        )
        user = get_user_model().objects.create_user(username="kampala-warehouse", password="pass")
        user.profile.role = UserProfile.ROLE_WAREHOUSE
        user.profile.access_all_sites = False
        user.profile.save(update_fields=["role", "access_all_sites"])
        user.profile.allowed_locations.add(self.area)
        self.client.force_login(user)
        self.assertContains(self.client.get("/inventory/locations/"), self.site.name)
        self.assertNotContains(self.client.get("/inventory/locations/"), other_site.name)
        self.assertEqual(self.client.post("/inventory/locations/", {
            "action": "site", "name": "Forbidden", "code": "FOR",
            "geographic_location": self.area.pk,
        }).status_code, 403)
        rejected = self.client.post("/inventory/transfer/", {
            "submission_key": uuid.uuid4().hex, "item": self.item.pk,
            "source": self.warehouse.pk, "destination": other_wh.pk,
            "quantity": 1, "note": "outside scope",
        })
        self.assertEqual(rejected.status_code, 403)
        self.assertFalse(StockMovement.objects.exists())

    def test_pos_handover_uses_site_stock_and_cash_change(self):
        other_site = Site.objects.create(name="East Yard", code="EAS", location=self.area)
        other_front = Location.objects.create(
            name="East Front", code="KAM-EAS-F01", kind=Location.KIND_STORE,
            role=Location.ROLE_FRONT, site=other_site,
        )
        record_stock_movement(kind="Purchase", item=self.item, quantity=10,
                              destination=self.front)
        page = self.client.get("/sales/new/")
        self.assertEqual(page.context["site_stock"][str(self.site.pk)][str(self.item.pk)], 10)
        self.assertEqual(page.context["site_stock"][str(other_site.pk)][str(self.item.pk)], 0)
        payload = {
            "site": self.site.pk, "submission_key": uuid.uuid4().hex,
            "sale_action": "handover", "payment_method": "Cash", "deposit": "25.00",
            "line_0_item": self.item.pk, "line_0_qty": 2, "line_0_price": "10.00",
        }
        response = self.client.post("/sales/new/", payload, follow=True)
        self.assertContains(response, "Change due: 5.00")
        order = SalesOrder.objects.get(pos_submission_key=payload["submission_key"])
        self.assertEqual(order.status, SalesOrder.STATUS_DELIVERED)
        self.assertEqual(order.front_store_id, self.front.pk)
        self.assertEqual(order.invoice.payments.get().amount, Decimal("20.00"))
        self.assertEqual(get_stock_quantity(self.item, self.front), 8)
        self.client.post("/sales/new/", payload)
        self.assertEqual(SalesOrder.objects.filter(pos_submission_key=payload["submission_key"]).count(), 1)
        self.assertEqual(get_stock_quantity(self.item, self.front), 8)
        denied = self.client.post("/sales/new/", {
            **payload, "submission_key": uuid.uuid4().hex,
            "site": other_site.pk,
        })
        self.assertContains(denied, "Only 0")
        self.assertEqual(get_stock_quantity(self.item, other_front), 0)

    def test_pos_reserved_and_duplicate_lines_cannot_oversell(self):
        record_stock_movement(kind="Purchase", item=self.item, quantity=8,
                              destination=self.front)
        buyer = Client.objects.create(name="Reserved Buyer", phone="123")
        create_sales_order_with_invoice(
            client=buyer, estimated_delivery_date=None, allow_override=False,
            lines=[{"item": self.item, "quantity": 5, "unit_price": Decimal("10.00")}],
            front_store=self.front,
        )
        payload = {
            "site": self.site.pk, "submission_key": uuid.uuid4().hex,
            "sale_action": "handover", "deposit": "0",
            "line_0_item": self.item.pk, "line_0_qty": 2, "line_0_price": "10.00",
            "line_1_item": self.item.pk, "line_1_qty": 2, "line_1_price": "10.00",
        }
        response = self.client.post("/sales/new/", payload)
        self.assertContains(response, "Only 3")
        self.assertEqual(len(response.context["initial_lines"]), 2)
        self.assertEqual(SalesOrder.objects.count(), 1)
        payload["sale_action"] = "order"
        self.client.post("/sales/new/", payload)
        order = SalesOrder.objects.get(pos_submission_key=payload["submission_key"])
        self.assertEqual(order.status, SalesOrder.STATUS_AWAITING)
        self.assertEqual(order.lines.count(), 1)
        self.assertEqual(order.lines.get().quantity, 4)
        self.assertEqual(get_stock_quantity(self.item, self.front), 8)

    def test_pos_electronic_payment_requires_reference_and_keeps_cart(self):
        record_stock_movement(kind="Purchase", item=self.item, quantity=3,
                              destination=self.front)
        payload = {
            "site": self.site.pk, "submission_key": uuid.uuid4().hex,
            "sale_action": "handover", "payment_method": Payment.MODE_MOBILE,
            "deposit": "10", "line_0_item": self.item.pk,
            "line_0_qty": 1, "line_0_price": "10",
        }
        rejected = self.client.post("/sales/new/", payload)
        self.assertContains(rejected, "Enter the transaction ID")
        self.assertContains(rejected, 'name="deposit" id="deposit" value="10"')
        self.assertFalse(SalesOrder.objects.exists())
        accepted = self.client.post("/sales/new/", {**payload, "transaction_id": "MM-123"})
        self.assertEqual(accepted.status_code, 302)
        order = SalesOrder.objects.get()
        self.assertEqual(order.invoice.payments.get().transaction_id, "MM-123")
        self.assertEqual(get_stock_quantity(self.item, self.front), 2)

    def test_pos_credit_sale_tracks_due_date_balance_and_later_payment(self):
        record_stock_movement(kind="Purchase", item=self.item, quantity=5,
                              destination=self.front)
        buyer = Client.objects.create(name="Credit Buyer", phone="123", credit_limit=100)
        page = self.client.get("/sales/new/")
        self.assertContains(page, 'value="credit"')
        payload = {
            "site": self.site.pk, "submission_key": uuid.uuid4().hex,
            "sale_action": "handover", "sale_type": "credit",
            "credit_due_date": str(timezone.localdate()), "client": buyer.pk,
            "payment_method": "Cash", "deposit": "5",
            "line_0_item": self.item.pk, "line_0_qty": 2, "line_0_price": "10",
        }
        response = self.client.post("/sales/new/", payload)
        self.assertEqual(response.status_code, 302)
        order = SalesOrder.objects.get(pos_submission_key=payload["submission_key"])
        self.assertTrue(order.is_credit_sale)
        self.assertEqual(order.credit_due_date, timezone.localdate())
        self.assertEqual(order.status, SalesOrder.STATUS_DELIVERED)
        self.assertEqual(order.payment_status, SalesOrder.PAYMENT_PARTIAL)
        self.assertEqual(order.invoice.paid_amount, Decimal("5"))
        self.assertEqual(order.invoice.balance, Decimal("15"))
        self.assertEqual(get_stock_quantity(self.item, self.front), 3)
        self.assertContains(self.client.get(f"/sales/{order.pk}/"), "Credit sale")
        create_payment_and_receipt(invoice=order.invoice, amount=Decimal("15"), mode="Cash")
        order.refresh_from_db()
        self.assertEqual(order.payment_status, SalesOrder.PAYMENT_PAID)
        self.assertEqual(order.invoice.balance, Decimal("0"))

    def test_pos_unpaid_credit_requires_customer_and_due_date(self):
        record_stock_movement(kind="Purchase", item=self.item, quantity=5,
                              destination=self.front)
        buyer = Client.objects.create(name="Credit Buyer", phone="123", credit_limit=30)
        payload = {
            "site": self.site.pk, "submission_key": uuid.uuid4().hex,
            "sale_action": "handover", "sale_type": "credit",
            "credit_due_date": str(timezone.localdate()), "payment_method": "Cash",
            "deposit": "0", "line_0_item": self.item.pk,
            "line_0_qty": 2, "line_0_price": "10",
        }
        self.assertContains(self.client.post("/sales/new/", payload), "named customer")
        self.assertContains(self.client.post("/sales/new/", {
            **payload, "client": buyer.pk, "credit_due_date": "bad-date",
        }), "Choose a credit due date")
        self.assertFalse(SalesOrder.objects.exists())
        self.client.post("/sales/new/", {**payload, "client": buyer.pk})
        order = SalesOrder.objects.get()
        self.assertEqual(order.payment_status, SalesOrder.PAYMENT_UNPAID)
        self.assertEqual(order.invoice.balance, Decimal("20"))
        self.assertFalse(order.invoice.payments.exists())

    def test_pos_credit_limit_and_pay_now_full_payment_are_enforced(self):
        record_stock_movement(kind="Purchase", item=self.item, quantity=8,
                              destination=self.front)
        buyer = Client.objects.create(name="Limited Buyer", phone="123", credit_limit=15)
        payload = {
            "site": self.site.pk, "submission_key": uuid.uuid4().hex,
            "sale_action": "handover", "client": buyer.pk,
            "payment_method": "Cash", "deposit": "0",
            "line_0_item": self.item.pk, "line_0_qty": 2, "line_0_price": "10",
        }
        self.assertContains(self.client.post("/sales/new/", payload), "choose Sell on credit")
        self.assertContains(self.client.post("/sales/new/", {
            **payload, "sale_type": "credit", "credit_due_date": str(timezone.localdate()),
        }), "Credit limit exceeded")
        self.assertFalse(SalesOrder.objects.exists())
        self.assertEqual(get_stock_quantity(self.item, self.front), 8)
        accepted = self.client.post("/sales/new/", {
            **payload, "sale_type": "credit", "credit_due_date": str(timezone.localdate()),
            "deposit": "10",
        })
        self.assertEqual(accepted.status_code, 302)
        self.assertEqual(SalesOrder.objects.get().invoice.balance, Decimal("10"))
        rejected = self.client.post("/sales/new/", {
            **payload, "submission_key": uuid.uuid4().hex, "sale_type": "credit",
            "credit_due_date": str(timezone.localdate()), "line_0_qty": 1,
        })
        self.assertContains(rejected, "Credit limit exceeded")
        self.assertEqual(SalesOrder.objects.count(), 1)

    def test_sales_api_can_record_credit_terms(self):
        self.front.is_default_store = True
        self.front.save(update_fields=["is_default_store"])
        buyer = Client.objects.create(name="API Credit Buyer", phone="123", credit_limit=50)
        response = self.client.post(
            "/api/sales-orders/",
            data=json.dumps({
                "client": buyer.pk,
                "front_store": self.front.pk,
                "allow_no_stock_override": True,
                "is_credit_sale": True,
                "credit_due_date": str(timezone.localdate()),
                "lines": [{"item": self.item.pk, "quantity": 1, "unit_price": "10.00"}],
            }),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 201, response.content)
        order = SalesOrder.objects.get()
        self.assertTrue(order.is_credit_sale)
        self.assertEqual(order.payment_status, SalesOrder.PAYMENT_UNPAID)
        self.assertEqual(order.invoice.balance, Decimal("10"))

    def test_each_site_has_its_own_front_store_and_quote_stock(self):
        east_site = Site.objects.create(name="East Yard", code="EAS", location=self.area)
        east_front = Location.objects.create(
            name="East Front", code="KAM-EAS-F01", kind=Location.KIND_STORE,
            role=Location.ROLE_FRONT, site=east_site,
        )
        self.assertEqual(east_front.geographic_location, self.area)
        self.assertEqual(
            Location.next_code(site=east_site, kind=Location.KIND_STORE,
                               role=Location.ROLE_FRONT), "KAM-EAS-F02",
        )
        record_stock_movement(kind="Purchase", item=self.item, quantity=8,
                              destination=self.front)
        page = self.client.get("/quotations/new/")
        self.assertContains(page, 'id="quote-site"')
        self.assertEqual(page.context["site_stock"][str(self.site.pk)][str(self.item.pk)], 8)
        self.assertNotIn(str(self.item.pk), page.context["site_stock"].get(str(east_site.pk), {}))
        buyer = Client.objects.create(name="Quotation Buyer", phone="12345")
        payload = {
            "client": buyer.pk, "quote_date": timezone.localdate().isoformat(),
            "line_0_item": self.item.pk, "line_0_qty": 5, "line_0_price": "10.00",
        }
        empty_site = self.client.post("/quotations/new/", {**payload, "site": east_site.pk})
        self.assertEqual(empty_site.status_code, 200)
        self.assertFalse(Quotation.objects.exists())
        self.assertContains(empty_site, "Only 0")
        too_many = self.client.post("/quotations/new/", {**payload, "site": self.site.pk,
                                                           "line_0_qty": 9})
        self.assertEqual(too_many.status_code, 200)
        self.assertFalse(Quotation.objects.exists())
        created = self.client.post("/quotations/new/", {**payload, "site": self.site.pk})
        self.assertEqual(created.status_code, 302)
        quote = Quotation.objects.get()
        self.assertEqual((quote.site_id, quote.front_store_id), (self.site.pk, self.front.pk))
        self.assertEqual(get_stock_quantity(self.item, self.front), 8)
        self.assertContains(self.client.get(f"/documents/quotation/{quote.pk}/"), self.site.name)
        wrong_store = self.client.post(f"/quotations/{quote.pk}/convert/",
                                       {"front_store": east_front.pk})
        self.assertEqual(wrong_store.status_code, 302)
        quote.refresh_from_db()
        self.assertIsNone(quote.converted_sales_order_id)
        record_stock_movement(kind="Sale", item=self.item, quantity=4,
                              source=self.front)
        stale = self.client.post(f"/quotations/{quote.pk}/convert/",
                                 {"front_store": self.front.pk})
        self.assertEqual(stale.status_code, 302)
        quote.refresh_from_db()
        self.assertIsNone(quote.converted_sales_order_id)
        record_stock_movement(kind="Purchase", item=self.item, quantity=1,
                              destination=self.front)
        converted = self.client.post(f"/quotations/{quote.pk}/convert/",
                                     {"front_store": self.front.pk})
        self.assertEqual(converted.status_code, 302)
        quote.refresh_from_db()
        self.assertEqual(quote.status, Quotation.STATUS_CONVERTED)
        self.assertEqual(quote.converted_sales_order.front_store_id, self.front.pk)

    def test_request_destination_site_must_match_front_store(self):
        record_stock_movement(kind="Purchase", item=self.item, quantity=5,
                              destination=self.shelf)
        other_site = Site.objects.create(name="East Yard", code="EAS", location=self.area)
        rejected = self.client.post("/inventory/requests/new/", {
            "item": self.item.pk, "quantity": 2,
            "source_warehouse": self.warehouse.pk, "source_store": self.east.pk,
            "source_shelf": self.shelf.pk, "destination_site": other_site.pk,
            "destination_front": self.front.pk,
        })
        self.assertEqual(rejected.status_code, 200)
        self.assertFalse(StockRequest.objects.exists())
        accepted = self.client.post("/inventory/requests/new/", {
            "item": self.item.pk, "quantity": 2,
            "source_warehouse": self.warehouse.pk, "source_store": self.east.pk,
            "source_shelf": self.shelf.pk, "destination_site": self.site.pk,
            "destination_front": self.front.pk,
        })
        self.assertRedirects(accepted, "/inventory/requests/")

    def test_quotation_excludes_stock_committed_to_processing_sales(self):
        record_stock_movement(kind="Purchase", item=self.item, quantity=8,
                              destination=self.front)
        buyer = Client.objects.create(name="Reserved Buyer", phone="98765")
        create_sales_order_with_invoice(
            client=buyer, estimated_delivery_date=None, allow_override=False,
            lines=[{"item": self.item, "quantity": 5, "unit_price": Decimal("10.00")}],
            front_store=self.front,
        )
        page = self.client.get("/quotations/new/")
        self.assertEqual(page.context["site_stock"][str(self.site.pk)][str(self.item.pk)], 3)
        rejected = self.client.post("/quotations/new/", {
            "site": self.site.pk, "client": buyer.pk,
            "quote_date": timezone.localdate().isoformat(),
            "line_0_item": self.item.pk, "line_0_qty": 4,
            "line_0_price": "10.00",
        })
        self.assertContains(rejected, "Only 3")
        self.assertFalse(Quotation.objects.exists())

    def test_record_pages_accept_search(self):
        for path in (
            "/", "/notice-board/", "/inventory/", "/inventory/locations/",
            "/inventory/requests/", "/inventory/movements/", "/sales/",
            "/quotations/", "/procurement/", "/billing/",
            "/billing/expenses/", "/contacts/clients/", "/contacts/suppliers/",
            "/mining/", "/payroll/", "/reports/",
        ):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path, {"q": "missing-record"}).status_code, 200)

    def test_location_form_generates_hierarchical_codes(self):
        self.assertRedirects(self.client.post("/inventory/locations/", {
            "name": "Warehouse Two", "site": self.site.pk, "kind": "Warehouse",
        }), "/inventory/locations/")
        warehouse = Location.objects.get(code="KAM-CEN-W01")
        self.client.post("/inventory/locations/", {
            "name": "Parts Store", "site": self.site.pk, "kind": "Store",
            "role": "Internal", "parent": warehouse.pk,
        })
        store = Location.objects.get(code="KAM-CEN-W01-S01")
        self.client.post("/inventory/locations/", {
            "name": "Socket Shelf", "site": self.site.pk, "kind": "Shelf",
            "parent": store.pk,
        })
        shelf = Location.objects.get(code="KAM-CEN-W01-S01-H01")
        self.assertEqual(shelf.path, "KAM-CEN-W01-S01-H01")
        self.assertEqual(shelf.full_path, "KAM / CEN / KAM-CEN-W01 / KAM-CEN-W01-S01 / KAM-CEN-W01-S01-H01")

    def test_site_code_can_be_set_without_changing_stock_location_codes(self):
        record_stock_movement(kind="Purchase", item=self.item, quantity=4,
                              destination=self.shelf)
        self.client.post("/inventory/locations/", {
            "action": "rename_site", "site_id": self.site.pk,
            "name": "Kampala Central", "code": "KLC",
        })
        self.site.refresh_from_db()
        self.shelf.refresh_from_db()
        self.assertEqual(self.site.code, "KLC")
        self.assertEqual(self.shelf.code, "SHELF-1")
        self.assertEqual(get_stock_quantity(self.item, self.shelf), 4)
        self.assertEqual(self.shelf.path, "SHELF-1")
        self.assertTrue(self.shelf.full_path.startswith("KAM / KLC /"))


class InventoryClassificationTests(TestCase):
    def test_new_category_and_brand_are_reused_and_pieces_are_typed(self):
        data = {
            "name": "Socket Box", "sku": "BOX-1", "unit": "Box",
            "pieces_per_unit": "12", "new_category": "Electrical",
            "new_brand": "Town Brand", "unit_cost": "10.00",
            "selling_price": "15.00", "date_stocked": timezone.localdate(),
            "reorder_level": "1", "status": "Available",
        }
        form = InventoryItemForm(data=data)
        self.assertTrue(form.is_valid(), form.errors)
        item = form.save()
        self.assertEqual(item.category_ref.name, "Electrical")
        self.assertEqual(item.brand.name, "Town Brand")
        self.assertEqual(item.pieces_per_unit, 12)

        data.update({"sku": "BOX-2", "new_category": "electrical",
                     "new_brand": "town brand"})
        second = InventoryItemForm(data=data)
        self.assertTrue(second.is_valid(), second.errors)
        second_item = second.save()
        self.assertEqual(second_item.category_ref_id, item.category_ref_id)
        self.assertEqual(second_item.brand_id, item.brand_id)
        self.assertEqual(Category.objects.filter(parent__isnull=True).count(), 1)
        self.assertEqual(Brand.objects.count(), 1)
        self.assertIn(item.category_ref, InventoryItemForm().fields["category_ref"].queryset)
        self.assertIn(item.brand, InventoryItemForm().fields["brand"].queryset)


class PurchaseOrderSplitTests(TestCase):
    def setUp(self):
        self.main_supplier = Supplier.objects.create(
            name="Main Supplier",
            country="Uganda",
            contact_person="Buyer One",
            payment_terms="Cash",
        )
        self.split_supplier = Supplier.objects.create(
            name="Split Supplier",
            country="Uganda",
            contact_person="Buyer Two",
            payment_terms="Cash",
        )
        self.item = InventoryItem.objects.create(
            sku="CHAIR-001",
            name="Chair",
            category="Furniture",
            unit="Piece",
            unit_cost=Decimal("10.00"),
            selling_price=Decimal("15.00"),
        )
        self.po = PurchaseOrder.objects.create(
            code="PO-TEST-001",
            supplier=self.main_supplier,
            expected_shipment_date=timezone.localdate(),
        )
        self.line = PurchaseOrderLine.objects.create(
            purchase_order=self.po,
            item=self.item,
            quantity=12,
            unit_price=Decimal("10.00"),
        )

    def test_order_list_links_to_detail_without_expanding_entries(self):
        self.client.force_login(get_user_model().objects.create_superuser(
            username="po-list-admin", password="secret",
        ))
        response = self.client.get("/procurement/")
        self.assertContains(response, f"/procurement/{self.po.pk}/")
        self.assertNotContains(response, "CHAIR-001")
        self.assertContains(self.client.get(f"/procurement/{self.po.pk}/"), "CHAIR-001")

    def test_order_detail_can_add_edit_and_delete_entry(self):
        self.client.force_login(get_user_model().objects.create_superuser(
            username="po-entry-admin", password="secret",
        ))
        another = InventoryItem.objects.create(
            sku="DESK-001", name="Desk", category="Furniture", unit="Piece",
        )
        add_url = f"/procurement/{self.po.pk}/entries/add/"
        self.client.post(add_url, {"item": another.pk, "quantity": "2", "unit_price": "8.50"})
        entry = self.po.lines.get(item=another)
        self.client.post(f"/procurement/entries/{entry.pk}/update/", {
            "quantity": "3", "unit_price": "9.25",
        })
        entry.refresh_from_db()
        self.assertEqual((entry.quantity, entry.unit_price), (3, Decimal("9.25")))
        self.client.post(f"/procurement/entries/{entry.pk}/delete/")
        self.assertFalse(self.po.lines.filter(pk=entry.pk).exists())
        self.client.post(add_url, {"item": self.item.pk, "quantity": "1", "unit_price": "1"})
        self.assertEqual(self.po.lines.count(), 1)

    def test_received_order_entries_cannot_be_changed(self):
        self.client.force_login(get_user_model().objects.create_superuser(
            username="po-received-admin", password="secret",
        ))
        self.po.received_at = timezone.now()
        self.po.save(update_fields=["received_at"])
        self.client.post(f"/procurement/entries/{self.line.pk}/update/", {
            "quantity": "1", "unit_price": "1",
        })
        self.client.post(f"/procurement/entries/{self.line.pk}/delete/")
        self.line.refresh_from_db()
        self.assertEqual(self.line.quantity, 12)

    def test_split_linked_entry_cannot_be_deleted(self):
        self.client.force_login(get_user_model().objects.create_superuser(
            username="po-split-admin", password="secret",
        ))
        split_po = split_purchase_order_line(
            parent_line=self.line, supplier=self.split_supplier, quantity=4,
        )
        self.client.post(f"/procurement/entries/{self.line.pk}/delete/")
        self.client.post(f"/procurement/entries/{split_po.lines.get().pk}/delete/")
        self.assertTrue(PurchaseOrderLine.objects.filter(pk=self.line.pk).exists())
        self.assertTrue(split_po.lines.exists())

    def test_split_creates_child_po_and_leaves_balance_on_main_po(self):
        split_po = split_purchase_order_line(
            parent_line=self.line,
            supplier=self.split_supplier,
            quantity=6,
        )

        self.line.refresh_from_db()
        split_line = split_po.lines.get()

        self.assertEqual(self.line.quantity, 6)
        self.assertEqual(split_line.quantity, 6)
        self.assertEqual(split_po.parent_order, self.po)
        self.assertEqual(split_po.split_from_line, self.line)
        self.assertEqual(self.po.total_amount, Decimal("60"))
        self.assertEqual(split_po.total_amount, Decimal("60"))

    def test_split_quantity_edit_rebalances_main_po(self):
        split_po = split_purchase_order_line(
            parent_line=self.line,
            supplier=self.split_supplier,
            quantity=6,
        )

        update_purchase_order_split_quantity(split_po=split_po, quantity=4)

        self.line.refresh_from_db()
        split_line = split_po.lines.get()
        self.assertEqual(self.line.quantity, 8)
        self.assertEqual(split_line.quantity, 4)

        with self.assertRaises(ValidationError):
            update_purchase_order_split_quantity(split_po=split_po, quantity=12)

    def test_split_requires_more_than_two_items_and_main_balance(self):
        self.line.quantity = 2
        self.line.save(update_fields=["quantity"])

        with self.assertRaises(ValidationError):
            split_purchase_order_line(
                parent_line=self.line,
                supplier=self.split_supplier,
                quantity=1,
            )

        self.line.quantity = 12
        self.line.save(update_fields=["quantity"])
        with self.assertRaises(ValidationError):
            split_purchase_order_line(
                parent_line=self.line,
                supplier=self.split_supplier,
                quantity=12,
            )

    def test_receipt_cannot_post_twice_or_over_receive(self):
        area = BusinessLocation.objects.create(name="Kampala", code="KAM")
        site = Site.objects.create(name="Central", code="CEN", location=area)
        warehouse = Location.objects.create(
            name="Central Warehouse", code="KAM-CEN-W01", kind=Location.KIND_WAREHOUSE,
            site=site, geographic_location=area,
        )
        update = {
            "line": self.line, "received_quantity": 12,
            "damaged_quantity": 1, "missing_quantity": 1,
        }
        with self.assertRaises(ValidationError):
            receive_purchase_order(
                self.po, [{**update, "received_quantity": 13}], warehouse
            )
        self.assertEqual(get_stock_quantity(self.item, warehouse), 0)
        receive_purchase_order(self.po, [update], warehouse)
        self.assertEqual(get_stock_quantity(self.item, warehouse), 10)
        self.po.refresh_from_db()
        self.assertEqual(self.po.status, PurchaseOrder.STATUS_ARRIVED)
        with self.assertRaises(ValidationError):
            receive_purchase_order(self.po, [update], warehouse)
        self.assertEqual(get_stock_quantity(self.item, warehouse), 10)
        self.assertEqual(StockMovement.objects.filter(reference=self.po.code).count(), 1)

    def test_arrived_status_requires_receipt(self):
        form = PurchaseOrderStatusForm(
            data={"status": PurchaseOrder.STATUS_ARRIVED}, instance=self.po,
        )
        self.assertFalse(form.is_valid())
        self.assertIn("Use Receive", str(form.errors))

    def test_status_update_does_not_erase_tracking_details(self):
        self.po.bill_of_lading = "BOL-123"
        self.po.tracking_details = "On route"
        self.po.save(update_fields=["bill_of_lading", "tracking_details"])
        form = PurchaseOrderStatusForm(
            data={"status": PurchaseOrder.STATUS_SHIPPED}, instance=self.po,
        )
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        self.po.refresh_from_db()
        self.assertEqual(self.po.bill_of_lading, "BOL-123")
        self.assertEqual(self.po.tracking_details, "On route")

    def test_create_form_accepts_line_after_first_row_removed(self):
        user = get_user_model().objects.create_superuser(username="po-admin", password="secret")
        self.client.force_login(user)
        response = self.client.post("/procurement/new/", {
            "supplier": self.main_supplier.pk,
            "expected_shipment_date": timezone.localdate().isoformat(),
            "line_1_item": self.item.pk, "line_1_qty": "4", "line_1_price": "9.50",
        })
        self.assertRedirects(response, "/procurement/")
        created = PurchaseOrder.objects.exclude(pk=self.po.pk).get()
        self.assertEqual(created.lines.get().quantity, 4)

    def test_create_rejects_invalid_rows_instead_of_silently_skipping(self):
        user = get_user_model().objects.create_superuser(username="po-admin", password="secret")
        self.client.force_login(user)
        response = self.client.post("/procurement/new/", {
            "supplier": self.main_supplier.pk,
            "expected_shipment_date": timezone.localdate().isoformat(),
            "line_0_item": self.item.pk, "line_0_qty": "-3", "line_0_price": "9.50",
        }, follow=True)
        self.assertContains(response, "positive quantity")
        self.assertEqual(PurchaseOrder.objects.count(), 1)
        self.assertContains(response, 'value="-3"')

    def test_purchase_order_can_add_manual_item_without_stocking_it(self):
        user = get_user_model().objects.create_superuser(username="po-admin", password="secret")
        self.client.force_login(user)
        response = self.client.post("/procurement/new/", {
            "supplier": self.main_supplier.pk,
            "expected_shipment_date": timezone.localdate().isoformat(),
            "line_0_item": "new", "line_0_name": "Manual Socket",
            "line_0_sku": "", "line_0_unit": "Box",
            "line_0_category": "Electrical", "line_0_brand": "Test Brand",
            "line_0_qty": "12", "line_0_price": "25000.00",
        })
        self.assertRedirects(response, "/procurement/")
        created = PurchaseOrder.objects.exclude(pk=self.po.pk).get()
        line = created.lines.select_related("item").get()
        item = line.item
        self.assertEqual(line.quantity, 12)
        self.assertEqual(item.name, "Manual Socket")
        self.assertTrue(item.sku.startswith("PO-"))
        self.assertEqual(item.unit, "Box")
        self.assertEqual(item.category_ref.name, "Electrical")
        self.assertEqual(item.brand.name, "Test Brand")
        self.assertEqual(item.supplier, self.main_supplier)
        self.assertEqual(item.stock_on_hand, 0)
        self.assertFalse(StockMovement.objects.filter(item=item).exists())
        area = BusinessLocation.objects.create(name="Kampala", code="KAM")
        site = Site.objects.create(name="Central", code="CEN", location=area)
        warehouse = Location.objects.create(
            name="Central Warehouse", code="KAM-CEN-W01", kind=Location.KIND_WAREHOUSE,
            site=site, geographic_location=area,
        )
        receive_purchase_order(created, [{
            "line": line, "received_quantity": 12,
            "damaged_quantity": 0, "missing_quantity": 0,
        }], warehouse)
        item.refresh_from_db()
        self.assertEqual(item.stock_on_hand, 12)
        self.assertEqual(get_stock_quantity(item, warehouse), 12)

    def test_purchase_order_can_mix_existing_and_manual_items(self):
        user = get_user_model().objects.create_superuser(username="po-admin", password="secret")
        self.client.force_login(user)
        response = self.client.post("/procurement/new/", {
            "supplier": self.main_supplier.pk,
            "expected_shipment_date": timezone.localdate().isoformat(),
            "line_0_item": str(self.item.pk), "line_0_qty": "2", "line_0_price": "10.00",
            "line_1_item": "new", "line_1_name": "New Drill",
            "line_1_sku": "DRILL-NEW", "line_1_unit": "Piece",
            "line_1_qty": "3", "line_1_price": "50.00",
        })
        self.assertRedirects(response, "/procurement/")
        created = PurchaseOrder.objects.exclude(pk=self.po.pk).get()
        self.assertEqual(set(created.lines.values_list("item__sku", flat=True)),
                         {self.item.sku, "DRILL-NEW"})
        self.assertEqual(InventoryItem.objects.get(sku="DRILL-NEW").stock_on_hand, 0)

    def test_manual_item_requires_details_and_rejects_catalogue_duplicates(self):
        user = get_user_model().objects.create_superuser(username="po-admin", password="secret")
        self.client.force_login(user)
        base = {
            "supplier": self.main_supplier.pk,
            "expected_shipment_date": timezone.localdate().isoformat(),
            "line_0_item": "new", "line_0_qty": "2", "line_0_price": "10.00",
            "line_0_unit": "Piece",
        }
        missing = self.client.post("/procurement/new/", base)
        self.assertContains(missing, "new item name and unit")
        duplicate = self.client.post("/procurement/new/", {
            **base, "line_0_name": "Chair", "line_0_sku": "NEW-CHAIR",
        })
        self.assertContains(duplicate, "already exists")
        duplicate_sku = self.client.post("/procurement/new/", {
            **base, "line_0_name": "Different Chair", "line_0_sku": "chair-001",
        })
        self.assertContains(duplicate_sku, "already exists")
        self.assertEqual(PurchaseOrder.objects.count(), 1)
        self.assertEqual(InventoryItem.objects.count(), 1)

    def test_admin_purchase_order_is_review_only_for_stock_critical_fields(self):
        user = get_user_model().objects.create_superuser(username="po-admin", password="secret")
        self.client.force_login(user)
        admin_index = self.client.get("/admin/")
        self.assertContains(admin_index, "DEVTOWN TECHNOLOGIES")
        self.assertContains(admin_index, "Purchase orders")
        response = self.client.get(f"/admin/core/purchaseorder/{self.po.pk}/change/")
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'name="status"')
        self.assertNotContains(response, 'name="lines-0-quantity"')


class UserPermissionManagementTests(TestCase):
    def setUp(self):
        self.User = get_user_model()
        self.superuser = self.User.objects.create_superuser(
            username="owner", password="pass"
        )

    def test_owner_assigns_location_or_site_scope(self):
        area = BusinessLocation.objects.create(name="Kampala", code="KAM")
        site = Site.objects.create(name="Central", code="CEN", location=area)
        other_area = BusinessLocation.objects.create(name="Mbale", code="MBA")
        other_site = Site.objects.create(name="Mbale Branch", code="MBL", location=other_area)
        self.client.force_login(self.superuser)
        response = self.client.post("/settings/", {
            "action": "create_user", "username": "site-clerk",
            "password": "secret123", "password_confirm": "secret123",
            "role": UserProfile.ROLE_SALES, "is_active": "on",
            "access_scope": "selected", "allowed_sites": [site.pk],
        })
        self.assertRedirects(response, "/settings/")
        clerk = self.User.objects.get(username="site-clerk")
        self.assertFalse(clerk.profile.access_all_sites)
        self.assertEqual(list(clerk.profile.allowed_sites.all()), [site])
        from .site_access import accessible_sites
        self.assertEqual(list(accessible_sites(clerk)), [site])
        self.client.post("/settings/", {
            "action": "update_user", "user_id": clerk.pk,
            "role": UserProfile.ROLE_SALES, "is_active": "on",
            "access_scope": "selected", "allowed_locations": [area.pk],
        })
        self.assertEqual(list(accessible_sites(clerk)), [site])
        self.assertNotIn(other_site, accessible_sites(clerk))
        invalid = self.client.post("/settings/", {
            "action": "update_user", "user_id": clerk.pk,
            "role": UserProfile.ROLE_SALES,
            "access_scope": "selected", "allowed_sites": [99999],
        }, follow=True)
        self.assertContains(invalid, "Select valid locations and sites")
        clerk.refresh_from_db()
        self.assertFalse(clerk.profile.access_all_sites)

    def test_superuser_creates_user_with_selected_role_permissions(self):
        self.client.force_login(self.superuser)

        response = self.client.post(
            "/settings/",
            {
                "action": "create_user",
                "username": "finance-sales",
                "email": "finance-sales@example.com",
                "password": "secret123",
                "password_confirm": "secret123",
                "role": UserProfile.ROLE_FINANCE,
                "permissions": [UserProfile.ROLE_FINANCE, UserProfile.ROLE_SALES],
                "is_active": "on",
            },
            follow=True,
        )

        self.assertEqual(response.status_code, 200)
        user = self.User.objects.get(username="finance-sales")
        self.assertEqual(user.profile.role, UserProfile.ROLE_FINANCE)
        self.assertFalse(user.is_staff)
        self.assertEqual(
            set(user.groups.values_list("name", flat=True)),
            {UserProfile.ROLE_FINANCE, UserProfile.ROLE_SALES},
        )
        self.assertEqual(
            user_effective_roles(user),
            {UserProfile.ROLE_FINANCE, UserProfile.ROLE_SALES},
        )

    def test_checked_permissions_are_authoritative_after_update(self):
        user = self.User.objects.create_user(username="manager", password="pass")
        user.profile.role = UserProfile.ROLE_FINANCE
        user.profile.save(update_fields=["role"])

        self.assertIn(UserProfile.ROLE_FINANCE, user_effective_roles(user))

        set_user_role_permissions(
            user, [UserProfile.ROLE_SALES], UserProfile.ROLE_FINANCE
        )

        self.assertEqual(
            user_effective_roles(user),
            {UserProfile.ROLE_FINANCE, UserProfile.ROLE_SALES},
        )
        self.assertNotIn(UserProfile.ROLE_WAREHOUSE, user_effective_roles(user))

    def test_owner_manages_business_users_but_cannot_grant_admin(self):
        owner = self.User.objects.create_user(username="owner-role", password="pass")
        owner.profile.role = UserProfile.ROLE_OWNER
        owner.profile.save(update_fields=["role"])
        set_user_role_permissions(
            owner, [UserProfile.ROLE_OWNER], UserProfile.ROLE_OWNER
        )
        self.client.force_login(owner)

        self.assertIn(UserProfile.ROLE_FINANCE, user_effective_roles(owner))
        self.assertContains(self.client.get("/settings/"), 'name="username"')
        self.assertNotContains(self.client.get("/settings/"), 'href="/admin/"')
        self.assertEqual(self.client.get("/admin/").status_code, 403)

        response = self.client.post(
            "/settings/",
            {
                "action": "create_user",
                "username": "sales-user",
                "password": "secret123",
                "password_confirm": "secret123",
                "role": UserProfile.ROLE_SALES,
                "permissions": [UserProfile.ROLE_SALES],
                "is_active": "on",
                "is_staff": "on",
            },
            follow=True,
        )

        self.assertEqual(response.status_code, 200)
        sales_user = self.User.objects.get(username="sales-user")
        self.assertFalse(sales_user.is_staff)
        self.assertFalse(sales_user.is_superuser)
        self.client.post("/settings/", {
            "action": "create_user", "username": "blocked-admin",
            "password": "secret123", "password_confirm": "secret123",
            "role": UserProfile.ROLE_ADMIN,
        })
        self.assertFalse(self.User.objects.filter(username="blocked-admin").exists())
        self.client.post("/settings/", {
            "action": "update_user", "user_id": sales_user.pk,
            "role": UserProfile.ROLE_SALES,
            "permissions": [UserProfile.ROLE_ADMIN],
        })
        sales_user.refresh_from_db()
        self.assertFalse(sales_user.is_superuser)
        self.assertNotIn(UserProfile.ROLE_ADMIN,
                         set(sales_user.groups.values_list("name", flat=True)))
        self.client.post("/settings/", {
            "action": "update_user", "user_id": self.superuser.pk,
            "role": UserProfile.ROLE_SALES,
        })
        self.superuser.refresh_from_db()
        self.assertTrue(self.superuser.is_superuser)

    def test_admin_role_has_all_access_including_admin_panel(self):
        self.client.force_login(self.superuser)
        self.client.post("/settings/", {
            "action": "create_user", "username": "system-admin",
            "password": "secret123", "password_confirm": "secret123",
            "role": UserProfile.ROLE_ADMIN, "is_active": "on",
        })
        admin_user = self.User.objects.get(username="system-admin")
        self.assertTrue(admin_user.is_superuser)
        self.assertTrue(admin_user.is_staff)
        self.assertEqual(admin_user.profile.role, UserProfile.ROLE_ADMIN)
        self.assertIn(UserProfile.ROLE_WAREHOUSE, user_effective_roles(admin_user))
        self.client.force_login(admin_user)
        self.assertEqual(self.client.get("/admin/").status_code, 200)
        self.assertContains(self.client.get("/settings/"), 'href="/admin/"')

    def test_owner_with_legacy_staff_flag_still_cannot_open_admin(self):
        owner = self.User.objects.create_user(
            username="old-staff-owner", password="pass", is_staff=True,
        )
        owner.profile.role = UserProfile.ROLE_OWNER
        owner.profile.save(update_fields=["role"])
        self.client.force_login(owner)
        self.assertEqual(self.client.get("/admin/").status_code, 403)

    def test_owner_user_list_excludes_all_admin_accounts(self):
        owner = self.User.objects.create_user(username="business-owner", password="pass")
        owner.profile.role = UserProfile.ROLE_OWNER
        owner.profile.save(update_fields=["role"])
        staff = self.User.objects.create_user(
            username="visible-sales", email="visible@example.com", password="pass",
        )
        role_admin = self.User.objects.create_user(username="hidden-role-admin", password="pass")
        role_admin.profile.role = UserProfile.ROLE_ADMIN
        role_admin.profile.save(update_fields=["role"])
        group_admin = self.User.objects.create_user(username="hidden-group-admin", password="pass")
        set_user_role_permissions(group_admin, [UserProfile.ROLE_ADMIN])

        self.client.force_login(owner)
        page = self.client.get("/settings/")
        self.assertEqual(
            {up.user.username for up in page.context["users"]},
            {"business-owner", "visible-sales"},
        )
        self.assertEqual(
            next(up for up in page.context["users"] if up.user == owner).assigned_role_permissions,
            [UserProfile.ROLE_OWNER],
        )
        for hidden_name in ("owner", "hidden-role-admin", "hidden-group-admin"):
            self.assertNotContains(page, f"@{hidden_name}")
        self.assertContains(page, 'id="user-search"')
        self.assertContains(page, "Edit user")

        filtered = self.client.get("/settings/?q=visible&role=Sales&status=active")
        self.assertEqual(
            [up.user.username for up in filtered.context["users"]],
            [staff.username],
        )
        hidden_search = self.client.get("/settings/?q=hidden&role=Admin")
        self.assertEqual(list(hidden_search.context["users"]), [])

        self.client.force_login(self.superuser)
        admin_page = self.client.get("/settings/")
        self.assertEqual(len(admin_page.context["users"]), 5)


class AdminSystemResetTests(TestCase):
    def setUp(self):
        self.User = get_user_model()
        self.admin_user = self.User.objects.create_superuser(
            username="reset-admin", password="admin-secret"
        )
        self.other_admin = self.User.objects.create_superuser(
            username="other-admin", password="other-secret"
        )
        self.owner = self.User.objects.create_user(username="owner-user", password="owner-secret")
        self.owner.profile.role = UserProfile.ROLE_OWNER
        self.owner.profile.save(update_fields=["role"])
        self.profile = BusinessProfile.objects.create(
            business_name="Keep My Business", theme_color="#123456"
        )
        self.supplier = Supplier.objects.create(
            name="Reset Supplier", country="Uganda", contact_person="Contact", payment_terms="Cash"
        )
        self.area = BusinessLocation.objects.create(name="Kampala", code="KAM")
        self.site = Site.objects.create(name="Central", code="CEN", location=self.area)
        self.warehouse = Location.objects.create(
            name="Warehouse", code="KAM-CEN-W01", kind=Location.KIND_WAREHOUSE,
            site=self.site, geographic_location=self.area,
        )
        self.item = InventoryItem.objects.create(
            sku="RESET-001", name="Reset item", category="Tools", unit="Piece",
            supplier=self.supplier,
        )
        record_stock_movement(
            kind=StockMovement.KIND_PURCHASE, item=self.item, quantity=10,
            destination=self.warehouse, user=self.admin_user,
        )

    def start_reset(self):
        return self.client.post("/admin/reset-system/", {"action": "start"})

    def verify_step(self, step, password="admin-secret"):
        return self.client.post(
            "/admin/reset-system/",
            {"action": "verify", "step": str(step), "password": password},
        )

    def complete_reset(self):
        self.start_reset()
        for step in (1, 2, 3):
            self.assertRedirects(self.verify_step(step), "/admin/reset-system/")
        return self.client.post(
            "/admin/reset-system/",
            {"action": "confirm", "step": "4", "confirmation": "RESET"},
        )

    def test_admin_index_links_to_reset_and_get_does_not_delete(self):
        self.client.force_login(self.admin_user)
        dashboard = self.client.get("/admin/")
        self.assertContains(dashboard, "/admin/reset-system/")
        self.assertContains(dashboard, "Control center")
        self.assertContains(dashboard, "Payments overview")
        self.assertContains(dashboard, "Recent sales orders")
        self.assertContains(dashboard, "1 supplier")
        self.assertContains(self.client.get("/admin/reset-system/"), "Reset system")
        self.assertContains(self.client.get("/admin/"), "System reset audits")
        self.assertTrue(InventoryItem.objects.filter(pk=self.item.pk).exists())

    def test_owner_cannot_access_reset_even_with_staff_flag(self):
        self.owner.is_staff = True
        self.owner.save(update_fields=["is_staff"])
        self.client.force_login(self.owner)
        self.assertEqual(self.client.get("/admin/reset-system/").status_code, 403)
        self.assertEqual(self.start_reset().status_code, 403)
        self.assertTrue(InventoryItem.objects.filter(pk=self.item.pk).exists())

    def test_passwords_and_confirmation_must_be_sequential(self):
        self.client.force_login(self.admin_user)
        self.start_reset()
        self.assertContains(self.client.get("/admin/reset-system/"), "STEP 1 OF 4")
        self.assertRedirects(self.verify_step(2), "/admin/reset-system/")
        self.assertEqual(self.client.session["admin_system_reset"]["step"], 1)
        self.assertContains(self.verify_step(1, "wrong"), "Incorrect admin password")
        self.assertEqual(self.client.session["admin_system_reset"]["step"], 1)
        for step in (1, 2, 3):
            self.verify_step(step)
            self.assertEqual(self.client.session["admin_system_reset"]["step"], step + 1)
        self.assertContains(self.client.get("/admin/reset-system/"), "Type RESET")
        self.assertContains(
            self.client.post("/admin/reset-system/", {
                "action": "confirm", "step": "4", "confirmation": "not reset",
            }), "Type RESET to confirm",
        )
        self.assertTrue(InventoryItem.objects.filter(pk=self.item.pk).exists())
        self.assertEqual(SystemResetAudit.objects.count(), 0)

    def test_three_wrong_passwords_cancel_flow(self):
        self.client.force_login(self.admin_user)
        self.start_reset()
        for _ in range(3):
            self.verify_step(1, "wrong")
        self.assertNotIn("admin_system_reset", self.client.session)
        self.assertTrue(InventoryItem.objects.filter(pk=self.item.pk).exists())

    def test_confirmed_reset_clears_business_data_but_preserves_admins_and_settings(self):
        company = ClientCompany.objects.create(name="Reset Company")
        Client.objects.create(
            client_type=Client.TYPE_COMPANY, company=company,
            contact_person="Reset Contact", designation="Buyer",
            phone="0700000099", email="reset-contact@example.com",
        )
        self.client.force_login(self.admin_user)
        response = self.complete_reset()
        self.assertRedirects(response, "/admin/")
        self.assertFalse(self.User.objects.filter(pk=self.owner.pk).exists())
        for admin_user in (self.admin_user, self.other_admin):
            self.assertTrue(self.User.objects.filter(pk=admin_user.pk, is_superuser=True).exists())
            self.assertTrue(UserProfile.objects.filter(user_id=admin_user.pk).exists())
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.business_name, "Keep My Business")
        self.assertEqual(self.profile.theme_color, "#123456")
        for model in apps.get_app_config("core").get_models():
            if model not in (BusinessProfile, UserProfile, SystemResetAudit):
                self.assertEqual(model.objects.count(), 0, model.__name__)
        audit = SystemResetAudit.objects.get()
        self.assertEqual(audit.actor_username, "reset-admin")
        self.assertEqual(audit.summary["records"]["InventoryItem"], 1)
        self.assertEqual(audit.summary["records"]["ClientCompany"], 1)
        self.assertEqual(audit.summary["stock_units"], 10)
        self.assertEqual(audit.summary["non_admin_users"], 1)
        self.assertEqual(self.client.get("/admin/").status_code, 200)

    def test_each_reset_keeps_its_own_pre_reset_summary(self):
        self.client.force_login(self.admin_user)
        self.complete_reset()
        self.complete_reset()
        audits = list(SystemResetAudit.objects.order_by("performed_at"))
        self.assertEqual(len(audits), 2)
        self.assertEqual(audits[0].summary["records"]["InventoryItem"], 1)
        self.assertEqual(audits[1].summary["records"]["InventoryItem"], 0)
        self.assertEqual(audits[1].summary["stock_units"], 0)
