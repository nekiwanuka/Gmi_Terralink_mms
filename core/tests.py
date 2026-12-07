from decimal import Decimal
import uuid

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.utils import timezone

from .access import set_user_role_permissions, user_effective_roles
from .forms import InventoryItemForm
from .models import (
    Brand,
    BusinessLocation,
    BusinessProfile,
    Category,
    Client,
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
    UserProfile,
    classify_transfer,
    create_payment_and_receipt,
    create_sales_order_with_invoice,
    deliver_sales_order,
    fulfill_stock_request,
    get_location_stock_quantity,
    get_stock_quantity,
    record_stock_movement,
    split_purchase_order_line,
    update_purchase_order_split_quantity,
)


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
        self.assertContains(login_page, "/static/css/site.css?v=site-4")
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
            name="Other", code="OTHER-WH", kind=Location.KIND_WAREHOUSE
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
