"""Replace a local development database with a repeatable inventory demonstration."""

import sqlite3
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management import BaseCommand, CommandError, call_command
from django.db import connection

from core.models import (
    Brand, BusinessLocation, BusinessProfile, Category, Client, InventoryItem,
    Location, Site, StockMovement, StockRequest, Supplier, record_stock_movement,
)


class Command(BaseCommand):
    help = "Back up, flush, and seed the local SQLite database for a demo."

    def add_arguments(self, parser):
        parser.add_argument("--reset", action="store_true", help="Acknowledge deletion of local records")

    def handle(self, *args, **options):
        db_path = Path(settings.DATABASES["default"]["NAME"]).resolve()
        expected = (Path(settings.BASE_DIR) / "db.sqlite3").resolve()
        if not options["reset"]:
            raise CommandError("Pass --reset to acknowledge that all local records will be replaced.")
        if not settings.DEBUG or connection.vendor != "sqlite" or db_path != expected:
            raise CommandError("Demo reset is allowed only for this project's local DEBUG SQLite database.")
        if not db_path.exists():
            raise CommandError(f"Local database does not exist: {db_path}")
        backup_dir = Path(settings.BASE_DIR) / ".demo-backups"
        backup_dir.mkdir(exist_ok=True)
        backup = backup_dir / f"db-{datetime.now():%Y%m%d-%H%M%S}.sqlite3"
        connection.close()
        with sqlite3.connect(db_path) as source, sqlite3.connect(backup) as destination:
            source.backup(destination)
        self.stdout.write(f"Backup: {backup}")

        call_command("flush", interactive=False, verbosity=0)
        user = get_user_model().objects.create_superuser(
            username="admin", email="admin@example.local", password="password"
        )
        BusinessProfile.objects.create(business_name="CITI SCAPE — DEMO")

        kampala = BusinessLocation.objects.create(name="Kampala", code="KAM")
        mbale = BusinessLocation.objects.create(name="Mbale", code="MBA")
        central = Site.objects.create(name="Central Branch", code="CEN", location=kampala)
        east = Site.objects.create(name="East Yard", code="EAS", location=kampala)
        mbale_site = Site.objects.create(name="Mbale Branch", code="MBL", location=mbale)

        def place(name, code, kind, *, site=None, area=None, parent=None, role="Internal", **extra):
            return Location.objects.create(
                name=name, code=code, kind=kind, role=role, site=site,
                geographic_location=area, parent=parent, **extra
            )

        central_wh = place("Central Warehouse", "KAM-CEN-W01", "Warehouse",
                           site=central, area=kampala, is_default_warehouse=True)
        east_wh = place("East Warehouse", "KAM-EAS-W01", "Warehouse", site=east, area=kampala)
        mbale_wh = place("Mbale Warehouse", "MBA-MBL-W01", "Warehouse",
                         site=mbale_site, area=mbale)
        central_store = place("Electrical Partition", "KAM-CEN-W01-S01", "Store",
                              parent=central_wh)
        central_shelf = place("Socket Shelf", "KAM-CEN-W01-S01-H01", "Shelf",
                              parent=central_store)
        east_store = place("Tools Partition", "KAM-EAS-W01-S01", "Store", parent=east_wh)
        east_shelf = place("Power Tools Shelf", "KAM-EAS-W01-S01-H01", "Shelf",
                           parent=east_store)
        kampala_front = place("Kampala Front Store", "KAM-F01", "Store",
                              site=central, area=kampala, role="Front", is_default_store=True)
        place("East Yard Front Store", "KAM-EAS-F01", "Store",
              site=east, area=kampala, role="Front")
        mbale_front = place("Mbale Front Store", "MBA-F01", "Store",
                            site=mbale_site, area=mbale, role="Front")

        electrical = Category.objects.create(name="Electrical")
        tools = Category.objects.create(name="Tools")
        demo_brand = Brand.objects.create(name="DemoLine")
        supplier = Supplier.objects.create(
            name="Demo Electrical Supplies", country="Uganda",
            contact_person="Demo Supplier", payment_terms="Demo account"
        )
        Client.objects.create(name="Walk-in Demo Customer", phone="+256700000000",
                              email="demo@example.local")
        sockets = InventoryItem.objects.create(
            sku="DEMO-SOCKET-001", name="13A Socket", description="Demo item: follow the stock path and balance.",
            category="Electrical", category_ref=electrical, brand=demo_brand,
            unit="Box", pieces_per_unit=10, supplier=supplier,
            unit_cost=Decimal("25000"), selling_price=Decimal("35000")
        )
        drill = InventoryItem.objects.create(
            sku="DEMO-DRILL-001", name="Cordless Drill", category="Tools",
            category_ref=tools, brand=demo_brand, unit="Piece", supplier=supplier,
            unit_cost=Decimal("180000"), selling_price=Decimal("240000")
        )
        record_stock_movement(kind=StockMovement.KIND_PURCHASE, item=sockets, quantity=1000,
                              destination=central_shelf, reference="DEMO-RECEIPT-001", user=user)
        record_stock_movement(kind=StockMovement.KIND_TRANSFER, item=sockets, quantity=200,
                              source=central_shelf, destination=kampala_front,
                              reference="DEMO-TRANSFER-001", user=user)
        record_stock_movement(kind=StockMovement.KIND_PURCHASE, item=drill, quantity=50,
                              destination=east_shelf, reference="DEMO-RECEIPT-002", user=user)
        record_stock_movement(kind=StockMovement.KIND_PURCHASE, item=drill, quantity=30,
                              destination=mbale_wh, reference="DEMO-RECEIPT-003", user=user)
        StockRequest.objects.create(item=drill, quantity=5, source=east_shelf,
                                    destination=kampala_front, requested_by=user,
                                    note="Demo pending request: approve and fulfil to see balances update.")
        StockRequest.objects.create(item=drill, quantity=3, source=mbale_wh,
                                    destination=mbale_front, requested_by=user,
                                    note="Demo Mbale request; cannot use the Kampala front store.")
        self.stdout.write(self.style.SUCCESS(
            "Demo ready: admin/password, 2 locations, 3 sites, 3 warehouses, "
            "2 front stores, 2 items, 2 requests. Socket shelf: 800; Kampala front: 200."
        ))
