from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.utils import timezone

from .access import set_user_role_permissions, user_effective_roles
from .models import (
    InventoryItem,
    PurchaseOrder,
    PurchaseOrderLine,
    Supplier,
    UserProfile,
    split_purchase_order_line,
    update_purchase_order_split_quantity,
)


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
        user.profile.role = UserProfile.ROLE_ADMIN
        user.profile.save(update_fields=["role"])

        self.assertIn(UserProfile.ROLE_FINANCE, user_effective_roles(user))

        set_user_role_permissions(
            user, [UserProfile.ROLE_SALES], UserProfile.ROLE_ADMIN
        )

        self.assertEqual(
            user_effective_roles(user),
            {UserProfile.ROLE_ADMIN, UserProfile.ROLE_SALES},
        )
        self.assertNotIn(UserProfile.ROLE_FINANCE, user_effective_roles(user))

    def test_non_superuser_cannot_manage_users_from_settings(self):
        owner = self.User.objects.create_user(username="owner-role", password="pass")
        owner.profile.role = UserProfile.ROLE_OWNER
        owner.profile.save(update_fields=["role"])
        set_user_role_permissions(
            owner, [UserProfile.ROLE_OWNER], UserProfile.ROLE_OWNER
        )
        self.client.force_login(owner)

        response = self.client.post(
            "/settings/",
            {
                "action": "create_user",
                "username": "blocked",
                "password": "secret123",
                "password_confirm": "secret123",
                "role": UserProfile.ROLE_SALES,
                "permissions": [UserProfile.ROLE_SALES],
                "is_active": "on",
            },
            follow=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(self.User.objects.filter(username="blocked").exists())
