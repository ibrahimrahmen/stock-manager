from django.db import models
from django.utils import timezone


class Product(models.Model):
    name = models.CharField(max_length=255)
    code = models.CharField(max_length=10, unique=True, help_text="Short code used in barcode prefix, e.g. RLF")
    category = models.CharField(max_length=100, blank=True)
    description = models.TextField(blank=True)
    buy_price = models.DecimalField(max_digits=10, decimal_places=3, default=0)
    sell_price = models.DecimalField(max_digits=10, decimal_places=3, default=0)
    alert_threshold = models.PositiveIntegerField(default=5)
    alert_disabled = models.BooleanField(default=False, help_text="Skip low-stock alerts for this product (still active otherwise)")
    archived = models.BooleanField(default=False, help_text="Retired product — hidden from lists and emails, but scanning still works")

    # Season classification — used by the products page to split summer/winter inventory
    SEASON_SUMMER = "summer"
    SEASON_WINTER = "winter"
    SEASON_CHOICES = [
        (SEASON_SUMMER, "Été"),
        (SEASON_WINTER, "Hiver"),
    ]
    season = models.CharField(
        max_length=10, choices=SEASON_CHOICES, default=SEASON_SUMMER,
        help_text="Saison du produit — utilisée pour filtrer la liste des produits",
    )
    # Optional link to a "parent" product: used when V2/V3 versions of a product
    # share the same physical SKU. Stock is summed across parent + children when
    # checking availability for shipping. Leave NULL for independent products.
    parent_product = models.ForeignKey(
        "self", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="versions",
        help_text="Si ce produit est une V2/V3 d'un autre produit (même SKU physique), choisir le produit parent ici."
    )
    # Set when this catalogue product was created from a production test via
    # "Ajouter à mes produits". Used to count produced/scanned pieces for the
    # test's cost-per-unit.
    source_test = models.ForeignKey(
        "ProductTest", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="catalog_products",
        help_text="Test de production d'où ce produit a été créé.")
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.name} ({self.code})"

    @property
    def total_stock(self):
        return ProductUnit.objects.filter(
            variant__product=self,
            status__in=(ProductUnit.IN_STOCK, ProductUnit.RETURNED)
        ).count()

    @property
    def family_root(self):
        """The root product of this SKU family (self if it has no parent)."""
        return self.parent_product or self

    def family_products(self):
        """All products sharing this physical SKU (root + its versions)."""
        from django.db.models import Q
        root = self.family_root
        return Product.objects.filter(Q(id=root.id) | Q(parent_product=root))

    @property
    def family_total_stock(self):
        """Sellable stock summed across the whole SKU family (parent + V2/V3)."""
        fam_ids = list(self.family_products().values_list("id", flat=True))
        return ProductUnit.objects.filter(
            variant__product_id__in=fam_ids,
            status__in=(ProductUnit.IN_STOCK, ProductUnit.RETURNED)
        ).count()


class ProductVariant(models.Model):
    product = models.ForeignKey(Product, on_delete=models.PROTECT, related_name="variants")
    color_name = models.CharField(max_length=50, help_text="e.g. RED, GRN, BLU")
    color_label = models.CharField(max_length=50, help_text="Display name e.g. Rouge")
    image = models.ImageField(upload_to="variants/", blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ("product", "color_name")

    def __str__(self):
        return f"{self.product.name} — {self.color_label}"

    def save(self, *args, **kwargs):
        # On save, if the image was just (re)uploaded, resize it down so we
        # don't store 8MB WhatsApp photos. Max 1200×1200, JPEG quality 80.
        # Only runs when image is new (has 'file' attribute) — avoids re-resizing
        # when only other fields change.
        super().save(*args, **kwargs)
        if self.image:
            try:
                _resize_image_in_place(self.image.path, max_size=1200, quality=80)
            except Exception:
                # Don't crash the save if resize fails — log silently
                pass

    @property
    def stock_by_size(self):
        sizes = {}
        for unit in self.units.filter(status__in=(ProductUnit.IN_STOCK, ProductUnit.RETURNED)):
            sizes[unit.size] = sizes.get(unit.size, 0) + 1
        return sizes

    @property
    def total_stock(self):
        return self.units.filter(status__in=(ProductUnit.IN_STOCK, ProductUnit.RETURNED)).count()


def _resize_image_in_place(path, max_size=1200, quality=80):
    """Resize an image file on disk, in place, to a max bounding box.
    Skips images that are already small enough.
    Preserves PNG transparency where applicable; converts huge JPEGs.
    """
    import os
    from PIL import Image
    if not os.path.isfile(path):
        return
    with Image.open(path) as img:
        # Skip if already smaller than threshold (don't waste CPU)
        if max(img.width, img.height) <= max_size:
            # Re-save only if file is huge (>500KB) to recompress
            if os.path.getsize(path) <= 500_000:
                return
        # Preserve format. JPEG-friendly conversion for non-RGB images.
        original_format = (img.format or "JPEG").upper()
        if original_format == "PNG" and img.mode in ("RGBA", "LA"):
            # Keep transparency for PNG
            img.thumbnail((max_size, max_size), Image.LANCZOS)
            img.save(path, format="PNG", optimize=True)
        else:
            # Convert RGBA/P to RGB for JPEG
            if img.mode != "RGB":
                img = img.convert("RGB")
            img.thumbnail((max_size, max_size), Image.LANCZOS)
            img.save(path, format="JPEG", quality=quality, optimize=True, progressive=True)


class ProductUnit(models.Model):
    IN_STOCK      = "in_stock"
    SHIPPED       = "shipped"
    PAID          = "paid"
    RETURNED      = "returned"
    EARLY_RETURN  = "early_return"  # Navex returned status "Rtn client/agence" — customer refused, en route back
    AT_DEPOT      = "at_depot"      # Navex "Retour Depot Navex" — arrived at Navex hub, waiting for our physical pickup
    # In the system but NOT on the shelf (lost / count mismatch — owner
    # 2026-12-10). Not sellable: excluded from stock everywhere (luna, shop,
    # dashboards). Scanning it again (shipping / reception) brings it back.
    MISSING       = "missing"

    STATUS_CHOICES = [
        (IN_STOCK,     "En stock"),
        (SHIPPED,      "Expédié"),
        (PAID,         "Payé"),
        (RETURNED,     "Retourné"),
        (EARLY_RETURN, "Retour anticipé"),
        (AT_DEPOT,     "Retour en dépôt Navex"),
        (MISSING,      "Manquant"),
    ]

    variant = models.ForeignKey(ProductVariant, on_delete=models.PROTECT, related_name="units")
    barcode = models.CharField(max_length=100, unique=True)
    size = models.CharField(max_length=20, help_text="Ex: S, M, XL, 40, 41, 1, 2, UNIQUE...")
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=IN_STOCK)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.variant} / {self.size} — {self.barcode}"


class ShippingOrder(models.Model):
    OPEN             = "open"
    CLOSED           = "closed"
    PAID             = "paid"
    PARTIAL_PAID     = "partial_paid"
    RETURNED         = "returned"
    PARTIAL_RETURNED = "partial_returned"
    LIVRE            = "livre"
    PARTIAL_LIVRE    = "partial_livre"

    STATUS_CHOICES = [
        (OPEN,             "Ouvert"),
        (CLOSED,           "Fermé"),
        (PAID,             "Payé"),
        (PARTIAL_PAID,     "Partiellement payé"),
        (RETURNED,         "Retourné"),
        (PARTIAL_RETURNED, "Partiellement retourné"),
        (LIVRE,            "Livré"),
        (PARTIAL_LIVRE,    "Partiellement livré"),
    ]

    # Groups for business logic
    PAID_STATUSES    = (PAID, PARTIAL_PAID)
    LIVRE_STATUSES   = (LIVRE, PARTIAL_LIVRE)
    RETURNED_STATUSES = (RETURNED, PARTIAL_RETURNED)
    CLOSED_STATUSES  = (CLOSED, PAID, PARTIAL_PAID, RETURNED, PARTIAL_RETURNED, LIVRE, PARTIAL_LIVRE)

    SHIPPING_FEE = 7  # TND fixed shipping fee charged to client

    bordereau_barcode    = models.CharField(max_length=255, unique=True)
    payment_barcode      = models.CharField(max_length=255, blank=True, null=True, unique=True,
                                            help_text="Barcode from shipping company payment slip")
    shipping_company     = models.CharField(max_length=100, blank=True)
    status               = models.CharField(max_length=20, choices=STATUS_CHOICES, default=OPEN)
    opened_at            = models.DateTimeField(auto_now_add=True)
    closed_at            = models.DateTimeField(null=True, blank=True)
    paid_at              = models.DateTimeField(null=True, blank=True)
    # When the Navex sync first saw a "Livré Payé" status for this order. Used
    # as the paid_at date when the office later confirms the payment, so paid_at
    # reflects when Navex reported it paid (≈ real date) rather than the click.
    navex_paid_detected_at = models.DateTimeField(null=True, blank=True)
    amount_collected     = models.DecimalField(max_digits=10, decimal_places=3, null=True, blank=True,
                                               help_text="Actual amount collected from client")
    notes                = models.TextField(blank=True)
    # Client info from Navex
    client_name       = models.CharField(max_length=200, blank=True, default="")
    client_phone      = models.CharField(max_length=50, blank=True, default="")
    client_address    = models.CharField(max_length=500, blank=True, default="")
    client_ville      = models.CharField(max_length=100, blank=True, default="")
    navex_designation = models.CharField(max_length=500, blank=True, default="")

    # Link to the v2 Order this shipping was created for, if applicable.
    # Set automatically at scan-expedition time when the bordereau matches an
    # Order in the v2 system. Allows cross-navigation between v1 and v2.
    order = models.ForeignKey(
        "Order", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="shipping_orders",
        help_text="Order v2 lié à ce ShippingOrder, si applicable.",
    )

    def __str__(self):
        return f"Ordre {self.bordereau_barcode} ({self.status})"

    @property
    def unit_count(self):
        return self.items.count()

    @property
    def paid_items(self):
        return self.items.filter(unit__status=ProductUnit.PAID)

    @property
    def returned_items(self):
        return self.items.filter(unit__status=ProductUnit.RETURNED)

    @property
    def expected_amount(self):
        total = sum(item.unit.variant.product.sell_price for item in self.paid_items)
        return total + self.SHIPPING_FEE

    @property
    def is_overdue(self):
        """True if closed but not paid for more than 5 days."""
        if self.status == self.PAID:
            return False
        if self.status == self.CLOSED and self.closed_at:
            delta = timezone.now() - self.closed_at
            return delta.days >= 5
        return False


class OrderItem(models.Model):
    order           = models.ForeignKey(ShippingOrder, on_delete=models.PROTECT, related_name="items")
    unit            = models.ForeignKey(ProductUnit, on_delete=models.PROTECT, related_name="order_items")
    scanned_at      = models.DateTimeField(auto_now_add=True)
    # Snapshot of unit status at the time of each key event — never changes retroactively
    status_at_scan  = models.CharField(max_length=20, blank=True, default="in_order")
    status_at_close = models.CharField(max_length=20, blank=True, null=True)
    status_at_payment = models.CharField(max_length=20, blank=True, null=True)

    class Meta:
        unique_together = ("order", "unit")

    def __str__(self):
        return f"{self.order} — {self.unit.barcode}"

    @property
    def display_status(self):
        """
        Return the status of this unit IN THE CONTEXT OF THIS ORDER.
        Always uses snapshots — never the current live unit status.
        This prevents a unit re-used in another order from corrupting this order's display.
        """
        if self.status_at_payment:
            return self.status_at_payment
        if self.status_at_close:
            return self.status_at_close
        if self.status_at_scan:
            return self.status_at_scan
        # Fallback only if no snapshot exists (legacy data)
        return self.unit.status

    @property
    def display_status_label(self):
        labels = {
            "in_stock": "En stock",
            "shipped": "Expédié",
            "paid": "Payé",
            "returned": "Retourné",
            "refused_waiting": "Refusé — en attente",
            "shipped_refused": "Refusé — en attente",
        }
        return labels.get(self.display_status, self.display_status)


class Payment(models.Model):
    order            = models.OneToOneField(ShippingOrder, on_delete=models.PROTECT, related_name="payment")
    payment_barcode  = models.CharField(max_length=255, blank=True)
    amount_expected  = models.DecimalField(max_digits=10, decimal_places=3)
    amount_collected = models.DecimalField(max_digits=10, decimal_places=3)
    shipping_fee     = models.DecimalField(max_digits=10, decimal_places=3, default=7)
    notes            = models.TextField(blank=True)
    created_at       = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"Paiement ordre {self.order.bordereau_barcode} — {self.amount_collected} TND"


class NavexSyncLog(models.Model):
    """Tracks Navex sync results for shipped orders."""
    order = models.ForeignKey(ShippingOrder, on_delete=models.CASCADE, related_name="navex_logs")
    navex_status = models.CharField(max_length=100, blank=True)
    navex_amount = models.DecimalField(max_digits=10, decimal_places=3, null=True, blank=True)
    our_amount = models.DecimalField(max_digits=10, decimal_places=3, null=True, blank=True)
    amount_match = models.BooleanField(null=True)
    raw_response = models.TextField(blank=True)
    synced_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-synced_at"]

    def __str__(self):
        return f"{self.order.bordereau_barcode} — Navex: {self.navex_status} @ {self.synced_at:%Y-%m-%d %H:%M}"


class StockMovement(models.Model):
    RECEIVED     = "received"
    SHIPPED      = "shipped"
    PAID         = "paid"
    RETURNED     = "returned"
    EARLY_RETURN = "early_return"
    AT_DEPOT     = "at_depot"
    MISSING      = "missing"
    FOUND        = "found"

    TYPE_CHOICES = [
        (RECEIVED,     "Réception"),
        (SHIPPED,      "Expédition"),
        (PAID,         "Payé"),
        (RETURNED,     "Retour"),
        (EARLY_RETURN, "Retour anticipé"),
        (AT_DEPOT,     "Retour en dépôt Navex"),
        (MISSING,      "Marqué manquant"),
        (FOUND,        "Retrouvé"),
    ]

    unit          = models.ForeignKey(ProductUnit, on_delete=models.PROTECT, related_name="movements")
    movement_type = models.CharField(max_length=20, choices=TYPE_CHOICES)
    reference     = models.CharField(max_length=255, blank=True)
    moved_at      = models.DateTimeField(auto_now_add=True)
    # Phase 8: who performed the scan/action. Nullable = old movements before this field.
    user          = models.ForeignKey(
        "auth.User", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="stock_movements",
    )

    class Meta:
        ordering = ["-moved_at"]

    def __str__(self):
        return f"{self.unit.barcode} — {self.movement_type} @ {self.moved_at:%Y-%m-%d %H:%M}"


class SizeAlert(models.Model):
    """Alert threshold per variant + size combination."""
    variant   = models.ForeignKey(ProductVariant, on_delete=models.CASCADE, related_name="size_alerts")
    size      = models.CharField(max_length=20)
    threshold = models.PositiveIntegerField(default=3, help_text="Alert when stock drops below this number")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ("variant", "size")

    def __str__(self):
        return f"{self.variant} / {self.size} — seuil {self.threshold}"

    @property
    def current_stock(self):
        return ProductUnit.objects.filter(
            variant=self.variant,
            size=self.size,
            status__in=(ProductUnit.IN_STOCK, ProductUnit.RETURNED)
        ).count()

    @property
    def is_triggered(self):
        # Predictive: triggered when days-of-cover < ALERT_DAYS at recent rate
        return compute_size_forecast(self.variant, self.size)["is_triggered"]


class OrderVerification(models.Model):
    """Tracks orders that need verification — shipped too long without delivery."""
    order = models.OneToOneField(ShippingOrder, on_delete=models.CASCADE, related_name="verification")
    created_at = models.DateTimeField(auto_now_add=True)
    treated = models.BooleanField(default=False)
    treated_at = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return f"Verification {self.order.bordereau_barcode} — {'Traité' if self.treated else 'En attente'}"


class ScanSessionLog(models.Model):
    """Daily scan session log — resets each morning."""
    bordereau_barcode = models.CharField(max_length=50)
    designation = models.CharField(max_length=500, blank=True, default="")
    unit_count = models.IntegerField(default=0)
    is_correct = models.BooleanField(default=True)
    reason = models.CharField(max_length=200, blank=True, default="")
    scanned_at = models.DateTimeField(auto_now_add=True)
    session_date = models.DateField()  # date of the session

    class Meta:
        ordering = ["-scanned_at"]

    def __str__(self):
        return f"{self.bordereau_barcode} — {'OK' if self.is_correct else 'WRONG'} @ {self.scanned_at:%Y-%m-%d %H:%M}"


# ---------------------------------------------------------------------------
# PREDICTIVE STOCK FORECASTING
# ---------------------------------------------------------------------------
# Replaces manual SizeAlert thresholds. A (variant, size) is "low" when the
# remaining stock would run out in fewer than ALERT_DAYS at the recent
# net-consumption rate.
FORECAST_WINDOW_DAYS = 7   # average over last 7 days of activity
ALERT_DAYS           = 10  # raise alert when days_of_cover < 10


def compute_family_size_forecast(family_product_ids, size):
    """Like compute_size_forecast but summed across a whole SKU family for a
    given size. Combines stock + movements of that size across all family
    products (parent + V2/V3). Returns the same dict shape."""
    cutoff = timezone.now() - timezone.timedelta(days=FORECAST_WINDOW_DAYS)
    movements = StockMovement.objects.filter(
        unit__variant__product_id__in=family_product_ids,
        unit__size=size,
        moved_at__gte=cutoff,
    ).values_list("movement_type", flat=True)

    shipped  = sum(1 for m in movements if m == StockMovement.SHIPPED)
    returned = sum(1 for m in movements if m == StockMovement.RETURNED)
    net = max(0, shipped - returned)
    daily_rate = net / float(FORECAST_WINDOW_DAYS)

    current_stock = ProductUnit.objects.filter(
        variant__product_id__in=family_product_ids,
        size=size,
        status__in=(ProductUnit.IN_STOCK, ProductUnit.RETURNED),
    ).count()

    if daily_rate <= 0:
        days_of_cover = None
        is_triggered = current_stock == 0
    else:
        days_of_cover = current_stock / daily_rate
        is_triggered = days_of_cover < ALERT_DAYS

    return {
        "current_stock": current_stock,
        "daily_rate": round(daily_rate, 2),
        "days_of_cover": round(days_of_cover, 1) if days_of_cover is not None else None,
        "is_triggered": is_triggered,
    }


def compute_size_forecast(variant, size):
    """Compute days-of-cover for a (variant, size) pair.

    Net daily rate = (shipped events − returned events) over the last
    FORECAST_WINDOW_DAYS, divided by the window length. We use StockMovement
    rows (single source of truth — every shipment and return writes one).

    Returns dict with:
        current_stock, shipped, returned, daily_rate,
        days_of_cover (None if rate is 0), is_triggered
    """
    cutoff = timezone.now() - timezone.timedelta(days=FORECAST_WINDOW_DAYS)
    movements = StockMovement.objects.filter(
        unit__variant=variant,
        unit__size=size,
        moved_at__gte=cutoff,
    ).values_list("movement_type", flat=True)

    shipped  = sum(1 for m in movements if m == StockMovement.SHIPPED)
    returned = sum(1 for m in movements if m == StockMovement.RETURNED)
    net = max(0, shipped - returned)
    daily_rate = net / float(FORECAST_WINDOW_DAYS)

    current_stock = ProductUnit.objects.filter(
        variant=variant,
        size=size,
        status__in=(ProductUnit.IN_STOCK, ProductUnit.RETURNED),
    ).count()

    if daily_rate <= 0:
        days_of_cover = None
        is_triggered = current_stock == 0  # no demand → only alert on zero
    else:
        days_of_cover = current_stock / daily_rate
        is_triggered = days_of_cover < ALERT_DAYS

    return {
        "current_stock": current_stock,
        "shipped": shipped,
        "returned": returned,
        "daily_rate": round(daily_rate, 2),
        "days_of_cover": round(days_of_cover, 1) if days_of_cover is not None else None,
        "is_triggered": is_triggered,
    }


# ---------------------------------------------------------------------------
# V2 ORDER CREATION — Phase 1: SalesPage + Customer
# Additive only. No existing tables touched.
# ---------------------------------------------------------------------------
class SalesPage(models.Model):
    """A sales channel — e.g. 'Barats.tn'. Offers belong to one or more pages."""
    name = models.CharField(max_length=120, unique=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class Customer(models.Model):
    """Customer identified by phone number. Same phone = same customer."""
    phone = models.CharField(max_length=20, unique=True)
    phone2 = models.CharField(max_length=20, blank=True, default="",
        help_text="Numéro secondaire optionnel (ex: domicile, conjoint). Envoyé à Navex comme tel2.")
    name = models.CharField(max_length=120, blank=True, default="")
    email = models.EmailField(blank=True, default="",
        help_text="Email optionnel donné à la commande (storefront). Sert aux offres/réductions.")
    notes = models.TextField(blank=True, default="")
    # Messenger Page-Scoped ID. Permanent linking key for DM conversations.
    # Kept forever (it is tiny); NOT subject to the 10-day conversation purge.
    # Lets n8n/webhook recognise a returning customer and re-attach a fresh
    # conversation to a new order.
    customer_psid = models.CharField(max_length=64, blank=True, default="", db_index=True,
        help_text="ID Messenger (PSID) du client. Sert à relier les conversations DM.")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.name} ({self.phone})" if self.name else self.phone


class StoreHit(models.Model):
    """Lightweight storefront analytics event (one row per tracked action).
    Powers the live Arrow.tn dashboard: page views, cart, checkout, purchase."""
    PAGEVIEW = "pageview"
    ADD_TO_CART = "add_to_cart"
    CHECKOUT = "checkout"
    PURCHASE = "purchase"
    session = models.CharField(max_length=40, db_index=True)
    event = models.CharField(max_length=20, db_index=True)
    path = models.CharField(max_length=220, blank=True, default="")
    value = models.DecimalField(max_digits=10, decimal_places=3, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        indexes = [
            models.Index(fields=["created_at"]),
            models.Index(fields=["event", "created_at"]),
            models.Index(fields=["session", "created_at"]),
        ]

    def __str__(self):
        return f"{self.event} @ {self.created_at:%H:%M} ({self.session[:6]})"


class Region(models.Model):
    """A Tunisian governorate. Seeded by a data migration with the standard 24."""
    name = models.CharField(max_length=80, unique=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class Delegation(models.Model):
    """A sub-administrative unit (délégation) within a Region (governorate).
    Seeded once via data migration to avoid typos when filling out orders.
    """
    region = models.ForeignKey(Region, on_delete=models.CASCADE, related_name="delegations")
    name = models.CharField(max_length=120)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["region__name", "name"]
        unique_together = ("region", "name")

    def __str__(self):
        return f"{self.region.name} — {self.name}"


class Order(models.Model):
    """A customer order created in our system (v2)."""
    NON_CONFIRMEE   = "non_confirmee"
    CONFIRMEE       = "confirmee"
    INJOIGNABLE     = "injoignable"
    PAS_SERIEUX     = "pas_serieux"
    RAPPELER        = "rappeler_plus_tard"
    EN_COURS        = "en_cours"          # Navex: colis en cours de livraison
    AU_MAGASIN      = "au_magasin"        # Navex: colis revenu au magasin/dépôt
    RETURNING       = "returning"         # En retour: Navex "Retour Expéditeur" or "Rtn client/agence"
    RETURNED        = "returned"          # Retourné (final): set when the return is scanned in v1
    LIVREE          = "livree"            # Navex delivered the colis
    PAYEE           = "payee"             # Payée: v1 ShippingOrder marked PAID (Payer matched/tout)
    ANNULEE         = "annulee"
    SUPPRIME_NAVEX  = "supprime_navex"  # Navex deleted the colis after our push

    STATUS_CHOICES = [
        (NON_CONFIRMEE,  "Non confirmée"),
        (CONFIRMEE,      "Confirmée"),
        (INJOIGNABLE,    "Injoignable"),
        (PAS_SERIEUX,    "Pas sérieux"),
        (RAPPELER,       "Rappeler plus tard"),
        (EN_COURS,       "En cours"),
        (AU_MAGASIN,     "Au magasin"),
        (RETURNING,      "En retour"),
        (RETURNED,       "Retourné"),
        (LIVREE,         "Livrée"),
        (PAYEE,          "Payée"),
        (ANNULEE,        "Annulée"),
        (SUPPRIME_NAVEX, "Supprimé Navex"),
    ]

    # Cancellation reasons (only meaningful when status == ANNULEE)
    CANCEL_CLIENT     = "client"
    CANCEL_CHANGEMENT = "changement"
    CANCEL_RUPTURE    = "rupture_stock"
    CANCEL_REASON_CHOICES = [
        ("",                "—"),
        (CANCEL_CLIENT,     "Client a annulé"),
        (CANCEL_CHANGEMENT, "Annulé pour changement"),
        (CANCEL_RUPTURE,    "Rupture de stock"),
    ]

    SOURCE_WEBFORM = "web_form"
    SOURCE_SHOPIFY = "shopify"
    SOURCE_CONVERTY = "converty"
    SOURCE_MESSENGER = "messenger"
    SOURCE_INSTAGRAM = "instagram"

    SOURCE_CHOICES = [
        (SOURCE_WEBFORM, "Saisie manuelle"),
        (SOURCE_SHOPIFY, "Shopify"),
        (SOURCE_CONVERTY, "Converty"),
        (SOURCE_MESSENGER, "Messenger"),
        (SOURCE_INSTAGRAM, "Instagram"),
    ]

    customer = models.ForeignKey(Customer, on_delete=models.PROTECT, related_name="orders")
    # Per-order recipient name. The same person (identified by phone, on the
    # Customer) may place orders under different names, so the name belongs to
    # the order, not the shared Customer. Falls back to the customer's name when
    # blank (e.g. legacy orders created before this field existed).
    customer_name = models.CharField(max_length=200, blank=True, default="")
    sales_page = models.ForeignKey(SalesPage, on_delete=models.SET_NULL, null=True, blank=True, related_name="orders")
    region = models.ForeignKey(Region, on_delete=models.SET_NULL, null=True, blank=True, related_name="orders")
    ville = models.CharField(max_length=120, blank=True, default="")
    localite = models.CharField(max_length=120, blank=True, default="")
    address = models.TextField(blank=True, default="")

    delivery_fee = models.DecimalField(max_digits=10, decimal_places=3, default=7)
    discount = models.DecimalField(max_digits=10, decimal_places=3, default=0)
    total = models.DecimalField(max_digits=10, decimal_places=3, default=0,
        help_text="Computed: sum(line totals) + delivery_fee − discount")
    # Manually-set total (e.g. office grants a reduction after shipping, agreed
    # by phone with Navex). When set, this IS the order total and recalc_total()
    # will not recompute it — keeps "notre total" matching what Navex collects.
    price_override = models.DecimalField(max_digits=10, decimal_places=3, null=True, blank=True)

    # --- AI capture confidence (photo → product match) ---
    # How sure the auto-capture was about the PRODUCT it picked from the
    # customer's photo, 0-100. NULL = not auto-captured (e.g. every existing/
    # manual order) → the UI shows NO marker, so old orders are unaffected.
    # >=70 with no ambiguity → green ✓ ; >=70 but ambiguous → yellow ⚠️ (see
    # capture_product_note). <70 → the capture leaves the product empty for a
    # human, so this stays NULL there too.
    capture_product_confidence = models.PositiveSmallIntegerField(null=True, blank=True)
    # Short note shown in the ⚠️ popup when the product is filled but ambiguous
    # (e.g. "ensemble ou pull ?"). Empty when there's nothing to flag.
    capture_product_note = models.CharField(max_length=200, blank=True, default="")

    status = models.CharField(max_length=30, choices=STATUS_CHOICES, default=NON_CONFIRMEE)
    cancel_reason = models.CharField(max_length=30, choices=CANCEL_REASON_CHOICES, blank=True, default="",
        help_text="Raison de l'annulation (client / changement / rupture stock)")
    cancelled_at = models.DateTimeField(null=True, blank=True)
    # When the order became "livrée" (set once by the Navex sync on the LIVREE
    # transition, or by the pay flow). Used for delivered-per-day metrics.
    delivered_at = models.DateTimeField(null=True, blank=True)
    notes = models.TextField(blank=True, default="")

    # Filled later by Phase 5 (Navex push) — blank means "not yet pushed"
    bordereau_barcode = models.CharField(max_length=50, blank=True, default="")
    pushed_to_navex_at = models.DateTimeField(null=True, blank=True)
    navex_label_url = models.URLField(max_length=500, blank=True, default="",
        help_text="Print URL returned by Navex after successful push")

    # Phase 7: cached Navex status (synced hourly via cron + on demand)
    navex_last_status = models.CharField(max_length=80, blank=True, default="",
        help_text="Statut Navex tel que retourné par leur API (ex: 'En cours', 'Livré', 'En magasin')")
    navex_last_synced_at = models.DateTimeField(null=True, blank=True)
    navex_last_status_raw = models.TextField(blank=True, default="",
        help_text="Réponse Navex complète au dernier sync (pour debug)")
    navex_motif = models.CharField(max_length=200, blank=True, default="",
        help_text="Motif lié au statut Navex actuel (ex: 'Client non sérieux')")
    navex_pre_etat = models.CharField(max_length=80, blank=True, default="",
        help_text="État précédent côté Navex")
    navex_livreur = models.CharField(max_length=120, blank=True, default="",
        help_text="Nom du livreur / agence Navex")
    navex_livreur_tel = models.CharField(max_length=30, blank=True, default="")

    # SMS notification dedup flags — each customer SMS fires once per order.
    sms_created_sent     = models.BooleanField(default=False)
    sms_injoignable_sent = models.BooleanField(default=False)
    sms_expedie_sent     = models.BooleanField(default=False)
    sms_en_cours_sent    = models.BooleanField(default=False)
    # Track the livreur phone and date of the last "en cours" SMS so we can
    # re-send it on a NEW delivery attempt (different livreur or different day),
    # as long as Navex still reports the colis as "en cours".
    sms_en_cours_last_tel  = models.CharField(max_length=30, blank=True, default="")
    sms_en_cours_last_date = models.DateField(null=True, blank=True)

    source = models.CharField(max_length=20, choices=SOURCE_CHOICES, default=SOURCE_WEBFORM)
    # Converty order _id (MongoDB ObjectId), used to push status changes back
    # to Converty (confirmed / rejected / delivered) and to dedupe webhooks.
    converty_order_id = models.CharField(max_length=64, blank=True, default="", db_index=True)
    # ---- Ad that brought the order (website orders: Converty barats.tn and
    # our own storefront) — Meta ids from the ad link's utm_* (owner 2026-12-14)
    ad_campaign_id = models.CharField(max_length=64, blank=True, default="", db_index=True)
    ad_adset_id = models.CharField(max_length=64, blank=True, default="")
    ad_ad_id = models.CharField(max_length=64, blank=True, default="", db_index=True)
    ad_source = models.CharField(max_length=20, blank=True, default="",
                                 help_text="fb / ig / … (utm_source)")
    ad_utm_raw = models.TextField(blank=True, default="",
                                  help_text="utm_* / attribution reçus, pour vérifier")
    # ---- DM conversation (Messenger) -------------------------------------
    # Snapshot of the customer's chat, used by the team to verify a DM order
    # without leaving the app. Bulky text is PURGED after 10 days by a cron
    # (the customer's PSID lives on Customer and is kept). If the customer
    # messages again, n8n/webhook re-attaches a fresh conversation here.
    conversation_text = models.TextField(blank=True, default="",
        help_text="Conversation Messenger capturée pour vérifier la commande. Supprimée après 10 jours.")
    conversation_updated_at = models.DateTimeField(null=True, blank=True,
        help_text="Date de la dernière capture/mise à jour de la conversation.")
    # Auto-set whenever conversation_text is written: True if the chat contains
    # an angry word/insult (see inventory/angry_words.py). Powers the 😡 Colère
    # filter in the orders list. Keyword-based — no AI cost.
    is_angry = models.BooleanField(default=False, db_index=True,
        help_text="Auto: la conversation contient des mots de colère / insultes.")
    created_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="orders_created")
    # When set, this order was "sent to a product test": it leaves the orders
    # (ajouter commande) list and appears under that test. Reversible.
    sent_to_test = models.ForeignKey(
        "ProductTest", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="test_orders")
    # « 📦 Rupture » (owner 2026-12-20): the ordered size / colour has no stock;
    # the team moved the order out of the list until it is produced again. It
    # comes back to the list by itself when the stock arrives.
    waiting_stock_at = models.DateTimeField(null=True, blank=True, db_index=True)
    waiting_stock_note = models.CharField(max_length=400, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    # Optional "schedule for later" date. Defaults to today on creation.
    # Used to hide orders that should be processed on a future day.
    scheduled_for = models.DateField(null=True, blank=True, db_index=True,
        help_text="Date à laquelle traiter la commande. NULL = pas de planification (= aujourd'hui).")

    # ---- Exchange fields -------------------------------------------------
    # If this order is an exchange of a previously-delivered order, this points
    # to the original Order. The original keeps its status. This new Order's
    # designation contains the NEW products going to the customer.
    exchange_of = models.ForeignKey(
        "self", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="exchanges",
        help_text="Commande livrée d'origine, si celle-ci est un échange.",
    )

    # Money actually collected, mirrored from the linked v1 ShippingOrder when
    # payment is confirmed via "Payer matched" / "Payer tout" (Navex prix).
    # Distinct from `total` (the computed order value) — this reflects what was
    # really collected. NULL until a payment is confirmed.
    amount_collected     = models.DecimalField(max_digits=10, decimal_places=3, null=True, blank=True,
        help_text="Montant réellement encaissé (synchronisé depuis v1 lors du paiement Navex).")

    # Free-text reason captured when a non-confirmée order is set to
    # injoignable / rappeler / pas sérieux — so the reason is known later.
    status_note          = models.CharField(max_length=300, blank=True, default="",
        help_text="Note/raison saisie lors d'un changement de statut (injoignable, rappeler, pas sérieux).")
    # When the note was last written/updated, so the UI can show its time.
    status_note_at       = models.DateTimeField(null=True, blank=True)
    # Full note history: a list of {"text", "at" (dd/mm HH:MM), "by"} entries,
    # oldest first. Each note keeps its own timestamp (status_note above only
    # ever holds the latest one, kept in sync for backward compatibility).
    notes_log            = models.JSONField(default=list, blank=True,
        help_text="Historique des notes : chaque note garde sa propre date.")

    # When Navex processes an exchange, it generates a SECOND barcode for the
    # return colis (the one that will pick up the old products). We store it here.
    navex_return_barcode = models.CharField(max_length=80, blank=True, default="",
        help_text="Barcode du colis de retour (généré par Navex pour les échanges).")

    # Whether the exchange is due to our mistake (0 DT shipping) or
    # the client's change of mind (7 DT shipping fees).
    EXCHANGE_FAULT_NONE  = "none"
    EXCHANGE_FAULT_OURS  = "ours"
    EXCHANGE_FAULT_CLIENT = "client"
    EXCHANGE_FAULT_CHOICES = [
        (EXCHANGE_FAULT_NONE,  "—"),
        (EXCHANGE_FAULT_OURS,  "Notre faute"),
        (EXCHANGE_FAULT_CLIENT, "Faute client"),
    ]
    exchange_fault = models.CharField(
        max_length=10, choices=EXCHANGE_FAULT_CHOICES, default=EXCHANGE_FAULT_NONE,
        help_text="Pour les échanges : qui est en faute. Affecte les frais de livraison.",
    )

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["-created_at"]),
            models.Index(fields=["status", "-created_at"]),
            models.Index(fields=["bordereau_barcode"]),
        ]

    def __str__(self):
        return f"#{self.id} — {self.customer} — {self.get_status_display()}"

    def save(self, *args, **kwargs):
        # Auto-flag angry conversations whenever the conversation text is
        # (re)written — or on a full save (e.g. creation). Keyword-based scan,
        # no AI cost. Works for update_fields saves too: we add "is_angry" to
        # the field list when we change it, so it actually persists.
        uf = kwargs.get("update_fields")
        if uf is None or "conversation_text" in uf:
            from .angry_words import detect_angry
            flag = detect_angry(self.conversation_text or "")
            if flag != self.is_angry:
                self.is_angry = flag
                if uf is not None and "is_angry" not in uf:
                    kwargs["update_fields"] = list(uf) + ["is_angry"]
        super().save(*args, **kwargs)

    @property
    def display_name(self):
        """Per-order name if set, otherwise the customer's name."""
        return (self.customer_name or "").strip() or (self.customer.name if self.customer else "")

    def note_entries(self):
        """Return the notes as a list of {'text','at','by'} dicts, oldest first.
        Falls back to the legacy single status_note field when the log is empty,
        so notes written before notes_log existed still show up."""
        entries = []
        for e in (self.notes_log or []):
            if isinstance(e, dict) and (e.get("text") or "").strip():
                entries.append({"text": e.get("text", ""),
                                "at": e.get("at", ""),
                                "by": e.get("by", "")})
        if not entries and self.status_note:
            at = ""
            if self.status_note_at:
                try:
                    at = self.status_note_at.strftime("%d/%m %H:%M")
                except Exception:
                    at = ""
            entries.append({"text": self.status_note, "at": at, "by": ""})
        return entries

    @property
    def note_entries_json(self):
        """note_entries() as a compact JSON string, for a data- attribute."""
        import json as _json
        return _json.dumps(self.note_entries(), ensure_ascii=False)

    def recalc_total(self):
        """Recompute total from order_offers + standalone lines + delivery − discount.
        Saves.

        EXCEPTION: for exchange orders (exchange_of != NULL), articles are NOT
        re-charged (the customer already paid for them on the original delivered
        order). Total = delivery_fee - discount only.
        """
        from decimal import Decimal
        # If a manual price override is set (office reduction), it IS the total.
        if self.price_override is not None:
            self.total = self.price_override
            self.save(update_fields=["total", "updated_at"])
            return
        if self.exchange_of_id:
            # Exchange: only the delivery fee, no articles re-charged
            self.total = max(
                Decimal("0"),
                (self.delivery_fee or 0) - (self.discount or 0),
            )
        else:
            offers_sum = sum((oo.offer_total for oo in self.order_offers.all()), Decimal("0"))
            # Standalone lines (lines without an OrderOffer parent) — for legacy/direct entry
            standalone_lines_sum = sum(
                (l.line_total for l in self.lines.filter(order_offer__isnull=True)),
                Decimal("0")
            )
            self.total = max(
                Decimal("0"),
                offers_sum + standalone_lines_sum + (self.delivery_fee or 0) - (self.discount or 0),
            )
        self.save(update_fields=["total", "updated_at"])

    @property
    def is_navex_delivered(self):
        """True if Navex shows this order as delivered (paid or otherwise).
        Used to gate the "Create Exchange" feature.
        """
        if not self.bordereau_barcode:
            return False
        s = (self.navex_last_status or "").strip().lower()
        return s in ("livre", "livré", "livrée", "livre paye", "livré payé", "livre payé", "livrer paye")

    @property
    def is_shipping_closed(self):
        """True if at least one linked ShippingOrder is in a 'closed' state
        (= all units scanned and order finalised). Used in /sales-orders/
        to show a green ✓ next to commands that have been fully scanned.
        """
        for so in self.shipping_orders.all():
            if so.status in ShippingOrder.CLOSED_STATUSES:
                return True
        return False

    @property
    def article_summary(self):
        """Text summary for list display: shows the PRODUCTS inside each offer
        with their colour and size (not just the offer name), plus any
        standalone product lines."""
        def _line_label(line, per_qty):
            label = line.product.name
            detail = []
            if line.variant and line.variant.color_label:
                detail.append(line.variant.color_label)
            if line.size:
                detail.append(line.size)
            if detail:
                label += " (" + ", ".join(detail) + ")"
            if per_qty and per_qty > 1:
                label = f"{per_qty}× " + label
            return label

        parts = []
        # Offer lines: list each set's pieces REPEATED once per offer copy, so an
        # order of the same set twice reads exactly like a Barats.tn / Shopify
        # order — "doudoune, tenue, doudoune, tenue" — never a "2×" multiplier.
        # Component qty is stored per bundle or already multiplied by the copy
        # count; only divide when it is a clean multiple of that count.
        for oo in self.order_offers.all():
            q = oo.quantity or 1
            copy_labels = []
            for line in oo.lines.all():
                lq = line.quantity or 1
                per = (lq // q) if (q > 1 and lq >= q and lq % q == 0) else lq
                copy_labels.append(_line_label(line, per))
            for _ in range(q):
                parts.extend(copy_labels)
        # Standalone product lines (not part of any offer)
        for line in self.lines.filter(order_offer__isnull=True):
            parts.append(_line_label(line, line.quantity or 1))

        if not parts:
            return "—"
        # Show every article — no "+N" truncation.
        return ", ".join(parts)

    def relink_loose_offer_lines(self, apply=True):
        """SAFE repair for the front/back product mismatch (e.g. order #22271).

        Symptom: an OrderOffer on this order has NO OrderLines linked to it
        (the pieces' order_offer FK is NULL), so the FRONT article list shows the
        loose product lines while the offer EDITOR — which reads
        order.lines.filter(order_offer=oo) — shows the offer with zero products,
        and colour/size look empty.

        This reattaches the order's standalone lines to the OrderOffer they
        belong to. It is deliberately conservative and can never lose data:
          * only an OrderOffer that currently has ZERO lines is touched (clearly
            broken — never one that already lists its pieces);
          * only an OrderOffer with a real bundle_price (> 0) is filled, so
            folding priced loose lines into it can't zero-out the order's value;
          * only standalone lines whose product is in that offer's own product
            list (OfferProduct) are claimed, one per defined product up to its
            quantity — a genuine EXTRA item stays standalone and untouched;
          * on a LOCKED order (confirmed / pushed to Navex / delivered) it only
            applies when the total would NOT change (pure display fix); otherwise
            it reports the order for manual review instead of altering finances;
          * nothing is created or deleted — only the order_offer link is set.

        Returns a dict {order_id, linked:[line ids], applied:bool,
        skipped_locked:bool, old_total, new_total, detail}. With apply=False it
        reports what WOULD change without saving.
        """
        from decimal import Decimal
        result = {"order_id": self.id, "linked": [], "applied": False,
                  "skipped_locked": False, "old_total": self.total,
                  "new_total": self.total, "detail": "", "review": ""}

        loose = list(self.lines.filter(order_offer__isnull=True))
        empty_offers = [oo for oo in self.order_offers.all() if oo.lines.count() == 0]
        if empty_offers and not result["review"]:
            # Describe why an empty offer can't be auto-repaired, so the tool can
            # surface it for a human instead of hiding it.
            reasons = []
            for oo in empty_offers:
                label = oo.offer_name or (f"#{oo.offer_id}" if oo.offer_id else "?")
                if not oo.offer_id:
                    reasons.append(f"offre «{label}» sans lien offre")
                elif (oo.bundle_price or 0) <= 0:
                    reasons.append(f"offre «{label}» sans prix")
                else:
                    try:
                        n_products = oo.offer.products.count()
                    except Exception:
                        n_products = 0
                    if n_products == 0:
                        reasons.append(f"offre «{label}» sans produits définis")
                    elif not loose:
                        reasons.append(f"offre «{label}» vide et aucune ligne libre")
                    else:
                        reasons.append(f"offre «{label}» vide (lignes libres ne correspondent pas)")
            result["review"] = "; ".join(reasons)
        if not loose:
            return result
        broken_offers = [oo for oo in empty_offers if (oo.bundle_price or 0) > 0]
        if not broken_offers:
            return result

        claimed_ids = set()
        plan = []  # (line, order_offer)
        for oo in broken_offers:
            if not oo.offer_id:
                continue
            try:
                offer_products = list(oo.offer.products.all())  # OfferProduct rows
            except Exception:
                offer_products = []
            if not offer_products:
                continue
            for op in offer_products:
                need = op.quantity or 1
                for line in loose:
                    if line.id in claimed_ids:
                        continue
                    if line.product_id == op.product_id:
                        plan.append((line, oo))
                        claimed_ids.add(line.id)
                        need -= 1
                        if need <= 0:
                            break
        if not plan:
            return result

        result["linked"] = [l.id for l, _ in plan]
        result["detail"] = "; ".join(
            f"ligne #{l.id} ({l.product.name}) → offre «{oo.offer_name or oo.offer_id}»"
            for l, oo in plan
        )

        # Project the total after relinking (claimed loose lines leave the
        # standalone sum; the offer bundle already counts).
        offers_sum = sum((oo.offer_total for oo in self.order_offers.all()), Decimal("0"))
        remaining = [l for l in loose if l.id not in claimed_ids]
        standalone_sum = sum((l.line_total for l in remaining), Decimal("0"))
        if self.price_override is not None:
            projected = self.price_override
        elif self.exchange_of_id:
            projected = max(Decimal("0"), (self.delivery_fee or 0) - (self.discount or 0))
        else:
            projected = max(Decimal("0"),
                            offers_sum + standalone_sum + (self.delivery_fee or 0) - (self.discount or 0))
        result["new_total"] = projected

        LOCKED = {self.CONFIRMEE, self.EN_COURS, self.AU_MAGASIN, self.RETURNING,
                  self.RETURNED, self.LIVREE, self.PAYEE, self.SUPPRIME_NAVEX}
        is_locked = self.status in LOCKED or bool(self.bordereau_barcode)
        if is_locked and projected != self.total:
            result["skipped_locked"] = True
            return result

        if apply:
            for line, oo in plan:
                line.order_offer = oo
                line.save(update_fields=["order_offer"])
            self.recalc_total()
            self.refresh_from_db()
            result["new_total"] = self.total
            result["applied"] = True
        return result


class OrderLine(models.Model):
    """One product line inside an Order. Stores price as snapshot."""
    order    = models.ForeignKey(Order, on_delete=models.CASCADE, related_name="lines")
    product  = models.ForeignKey(Product, on_delete=models.PROTECT)
    variant  = models.ForeignKey(ProductVariant, on_delete=models.PROTECT, null=True, blank=True)
    size     = models.CharField(max_length=10, blank=True, default="")
    quantity = models.PositiveIntegerField(default=1)
    unit_price = models.DecimalField(max_digits=10, decimal_places=3, default=0,
        help_text="Snapshot of the product's sell_price at order creation")

    # Phase-4b: lines can now belong to an OrderOffer instead of (or in addition to)
    # being directly attached to the Order. Nullable for backward compat.
    order_offer = models.ForeignKey(
        "OrderOffer", on_delete=models.CASCADE,
        null=True, blank=True, related_name="lines",
    )

    class Meta:
        ordering = ["id"]

    def __str__(self):
        return f"{self.quantity}× {self.product.name}"

    @property
    def line_total(self):
        from decimal import Decimal
        return (self.unit_price or Decimal("0")) * self.quantity


# ---------------------------------------------------------------------------
# OFFERS — bundles of products with a fixed bundle price.
# An offer can appear on multiple SalesPages (M2M).
# When picked in an order, the worker chooses variant + size per product.
# ---------------------------------------------------------------------------
class Offer(models.Model):
    CATEGORY_CHOICES = [
        ("pull", "Pull"),
        ("pantalon", "Pantalon"),
        ("veste", "Veste"),
        ("hoodie", "Hoodie"),
        ("ensemble", "Ensemble"),
        ("espadrille", "Espadrille"),
        ("claquette", "Claquette"),
        ("sport", "Sport"),
    ]
    SEASON_CHOICES = [
        ("summer", "Été"),
        ("winter", "Hiver"),
    ]
    name = models.CharField(max_length=120, unique=True)
    season = models.CharField(
        max_length=10, choices=SEASON_CHOICES, blank=True, default="",
        help_text="Saison — l'IA cherche d'abord par saison, puis par catégorie.")
    category = models.CharField(
        max_length=20, choices=CATEGORY_CHOICES, blank=True, default="",
        help_text="Type de produit — aide l'IA à retrouver le bon article.")
    bundle_price = models.DecimalField(max_digits=10, decimal_places=3, default=0)
    is_active = models.BooleanField(default=True)
    description = models.TextField(blank=True, default="",
        help_text="Description de l'offre (pour l'IA / Unifunl et l'affichage).")
    image = models.ImageField(upload_to="offers/", blank=True, null=True,
        help_text="Photo représentative de l'offre.")
    sales_pages = models.ManyToManyField(SalesPage, related_name="offers", blank=True)
    # Manual storefront position. NULL = let the automatic order decide (best
    # sellers with the lowest returns first). A number pins the product to that
    # place, set by dragging in the Vitrine editor.
    sort_order = models.PositiveIntegerField(null=True, blank=True, db_index=True)
    # Hide this product from the public storefront without deleting it (it still
    # exists for orders, Converty, etc.). Toggled in the Vitrine editor.
    shop_hidden = models.BooleanField(default=False, db_index=True)
    # « 📝 Descriptions IA » page (owner 2026-12-12): one description PER
    # VERSION of the photos (worn / flat lay / back / detail), written by terra,
    # so a customer's flat-lay photo is matched against the flat-lay look:
    # {"views": {"worn": "...", "flatlay": "..."}, "main_view": "flatlay",
    #  "model": "gpt-6.1-terra", "at": "...", "edited": bool}
    view_descriptions = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return f"{self.name} ({self.bundle_price} DT)"

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        if self.image:
            try:
                _resize_image_in_place(self.image.path, max_size=1200, quality=80)
            except Exception:
                pass

    def price_for_page(self, page):
        """Return the price for this offer on a given SalesPage. Falls back to
        bundle_price when no page-specific override exists."""
        if page is not None:
            pp = self.page_prices.filter(sales_page=page).first()
            if pp is not None and pp.price is not None:
                return pp.price
        return self.bundle_price

    def price_for_page_name(self, page_name):
        if page_name:
            pp = self.page_prices.filter(sales_page__name__iexact=page_name).first()
            if pp is not None and pp.price is not None:
                return pp.price
        return self.bundle_price


class OfferPagePrice(models.Model):
    """Per-page price override for an offer. Lets the same offer have a
    different price depending on which sales page it's sold on."""
    offer = models.ForeignKey(Offer, on_delete=models.CASCADE, related_name="page_prices")
    sales_page = models.ForeignKey(SalesPage, on_delete=models.CASCADE, related_name="offer_prices")
    price = models.DecimalField(max_digits=10, decimal_places=3, default=0)

    class Meta:
        unique_together = (("offer", "sales_page"),)

    def __str__(self):
        return f"{self.offer.name} @ {self.sales_page.name}: {self.price} DT"


class OfferProduct(models.Model):
    """A product that belongs to an offer. Quantity defaults to 1.
    Variant and size are NOT pinned here — picked at order-creation time."""
    offer    = models.ForeignKey(Offer, on_delete=models.CASCADE, related_name="products")
    product  = models.ForeignKey(Product, on_delete=models.PROTECT)
    quantity = models.PositiveIntegerField(default=1)

    class Meta:
        ordering = ["id"]

    def __str__(self):
        return f"{self.quantity}× {self.product.name} (in offer {self.offer.name})"


class OfferImage(models.Model):
    """A photo of the OFFER itself (the set/ensemble), tied to a colour of the
    offer. This is what Unifunl shows a customer who asks about the offer — the
    ensemble worn together, per colour — NOT the individual products' photos."""
    offer = models.ForeignKey(Offer, on_delete=models.CASCADE, related_name="images")
    color_name = models.CharField(max_length=50, blank=True, default="",
        help_text="Code couleur de l'ensemble, ex: WHT")
    color_label = models.CharField(max_length=50, blank=True, default="",
        help_text="Nom de la couleur affiché, ex: Blanc")
    image = models.ImageField(upload_to="offers/")
    sort = models.PositiveIntegerField(default=0)
    # Which VERSION this photo shows — set by terra on the « Descriptions IA »
    # page (editable there). The photo matcher compares a customer's photo with
    # the catalogue photo of the SAME version.
    VIEW_CHOICES = [
        ("worn", "Porté"),
        ("back", "Dos"),
        ("flatlay", "À plat"),
        ("detail", "Détail"),
        ("other", "Autre"),
    ]
    view = models.CharField(max_length=10, choices=VIEW_CHOICES, blank=True,
                            default="")

    class Meta:
        ordering = ["sort", "id"]

    def __str__(self):
        return f"{self.offer.name} — {self.color_label or self.color_name}"

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        if self.image:
            try:
                _resize_image_in_place(self.image.path, max_size=1200, quality=80)
            except Exception:
                pass


class OfferFingerprintImage(models.Model):
    """A photo kept ONLY to recognise this product from a customer's picture
    (perceptual-hash fingerprint). SEPARATE from OfferImage: these are NOT shown
    to customers — they are the bank of the real images that circulate online
    (ad creatives, post screenshots, every colour and angle), so that a customer
    who screenshots one of them is matched for FREE, with no Vision call. Fill it
    generously; more real images = more free matches. Rebuild the hashes after
    adding (Configuration / the fingerprint-bank page) to apply changes."""
    offer = models.ForeignKey(Offer, on_delete=models.CASCADE,
                              related_name="fingerprint_images")
    image = models.ImageField(upload_to="offer_fp/")
    note = models.CharField(max_length=80, blank=True, default="",
                            help_text="Optionnel : d'où vient la photo (ex: pub, story).")
    sort = models.PositiveIntegerField(default=0)
    # Version of the photo (porté / dos / à plat / détail) — added from the
    # « Descriptions IA » page; terra describes it and luna compares a
    # customer's photo with the same version. Never shown on the site.
    view = models.CharField(max_length=10, choices=OfferImage.VIEW_CHOICES,
                            blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["sort", "id"]

    def __str__(self):
        return f"Empreinte {self.offer_id} — {self.note or self.id}"

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        if self.image:
            try:
                _resize_image_in_place(self.image.path, max_size=1200, quality=80)
            except Exception:
                pass


class UnrecognizedPhoto(models.Model):
    """« 📷 Photos non reconnues » (owner 2026-12-12): a customer photo that NO
    model recognised (luna -> terra -> gpt-4o-mini). A COPY is kept (Facebook
    links expire) with what each model saw/answered, so the team can say which
    product it is -> it becomes an AI-only photo of that offer (free exact match
    next time + a better example for luna). Internal only; auto-deleted after
    60 days."""
    PENDING, ASSIGNED, NOT_OURS, NOT_CLOTHING = ("pending", "assigned",
                                                 "not_ours", "not_clothing")
    STATUS_CHOICES = [(PENDING, "À trier"), (ASSIGNED, "Produit trouvé"),
                      (NOT_OURS, "Pas chez nous"), (NOT_CLOTHING, "Pas un vêtement")]
    conversation_id = models.IntegerField(db_index=True)
    sender_name = models.CharField(max_length=200, blank=True, default="")
    platform = models.CharField(max_length=20, blank=True, default="")
    sales_page_id = models.IntegerField(null=True, blank=True)
    image = models.ImageField(upload_to="unrecognized/")
    img_hash = models.CharField(max_length=40, blank=True, default="", db_index=True)
    # WhatsApp message by which Salma showed it to the owner ("" = not shown yet)
    wa_message_id = models.CharField(max_length=200, blank=True, default="", db_index=True)
    customer_view = models.CharField(max_length=10, blank=True, default="")
    seen = models.TextField(blank=True, default="")
    # [{model, mode, seen, guess, score, confident, candidates, no_match}]
    attempts = models.JSONField(default=list, blank=True)
    status = models.CharField(max_length=15, choices=STATUS_CHOICES,
                              default=PENDING, db_index=True)
    offer = models.ForeignKey(Offer, on_delete=models.SET_NULL, null=True,
                              blank=True, related_name="unrecognized_photos")
    # …or a TEST product (owner 2026-12-14): the photo then teaches luna to
    # recognise that test (fingerprint) and is kept (not purged after 60 days).
    product_test = models.ForeignKey("ProductTest", on_delete=models.SET_NULL,
                                     null=True, blank=True,
                                     related_name="unrecognized_photos")
    view = models.CharField(max_length=10, blank=True, default="")
    resolved_by = models.CharField(max_length=120, blank=True, default="")
    resolved_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"Photo non reconnue #{self.pk} — {self.sender_name}"


# ---------------------------------------------------------------------------
# ADS — Meta/Facebook ad campaigns synced from the Google Sheet (n8n fills it).
# Each ad links to ONE offer; an offer can have MANY ads. Spend is synced from
# the sheet; the offer link is set manually in the ads interface.
# ---------------------------------------------------------------------------
class Ad(models.Model):
    # Attribution model. Kept in sync with migrations 0063-0067 (the DB already
    # has all these columns + the AdOfferLink table). Do NOT drop them.
    ATTR_OFFER = "offer"
    ATTR_BARATS = "barats"
    ATTRIBUTION_CHOICES = [
        (ATTR_OFFER, "Offre(s) liée(s)"),
        (ATTR_BARATS, "Carrousel Barats.tn"),
    ]

    # Display name (can change in Ads Manager); campaign_id is the stable key.
    # NOTE: help_text below matches migrations 0042/0063-0067 verbatim so no
    # spurious AlterField is generated. Do not "improve" the wording here.
    campaign_name = models.CharField(max_length=200, db_index=True,
        help_text="Nom de la campagne (affichage ; peut changer).")
    campaign_id = models.CharField(max_length=64, unique=True, null=True, blank=True,
        help_text="ID de campagne Meta (cle stable de synchronisation).")
    attribution = models.CharField(max_length=10, choices=ATTRIBUTION_CHOICES,
        default=ATTR_OFFER,
        help_text="Comment cette pub est attribuée : à des offres précises, ou au pool Barats.tn.")
    spend = models.DecimalField(max_digits=12, decimal_places=2, default=0,
        help_text="Dépense synchronisée depuis le Google Sheet (devise du compte).")
    spend_original = models.DecimalField(max_digits=12, decimal_places=2, default=0,
        help_text="Depense dans la devise d'origine du compte.")
    account_id = models.CharField(max_length=64, blank=True, default="",
        help_text="Compte publicitaire Meta d'ou vient cette pub.")
    currency = models.CharField(max_length=8, blank=True, default="",
        help_text="Devise d'origine du compte (EUR, USD, TND...).")
    archived = models.BooleanField(default=False,
        help_text="Pub annulee/desactivee dans Meta : masquee du dashboard du jour "
                  "et exclue de l'attribution (l'historique passe reste).")
    effective_status = models.CharField(max_length=32, blank=True, default="",
        help_text="Statut Meta de la campagne (ACTIVE, PAUSED, DELETED...), rafraichi a chaque sync.")
    meta_purchases = models.IntegerField(default=0,
        help_text="Achats attribués à cette campagne par Meta (pixel) sur la "
                  "période synchronisée. Sert à répartir les commandes site "
                  "entre campagnes qui vendent la même offre.")
    # Legacy single offer (kept for back-compat); use `links` / `offers` instead.
    offer = models.ForeignKey(Offer, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="ads",
        help_text="(Ancien) Offre unique liée. Utiliser plutôt les liens.")
    offers = models.ManyToManyField(Offer, through="inventory.AdOfferLink",
        related_name="linked_ads", blank=True,
        help_text="1 ou 2 paires (offre, page) liees a cette pub.")
    last_synced_at = models.DateTimeField(null=True, blank=True,
        help_text="Dernière synchronisation de la dépense depuis le Sheet.")
    # Page de vente détectée automatiquement depuis Meta (destination de la pub
    # + la page FB/IG sous laquelle elle tourne). Sert de repli pour l'attribution
    # par page quand la pub n'a AUCUN lien manuel (les liens manuels gagnent, car
    # eux gèrent les pubs qui servent 2 pages).
    auto_sales_page = models.ForeignKey("inventory.SalesPage",
        on_delete=models.SET_NULL, null=True, blank=True,
        related_name="auto_ads",
        help_text="Page détectée automatiquement depuis Meta.")
    page_detected_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-spend"]

    def __str__(self):
        return f"{self.campaign_name} ({self.spend})"


class AdOfferLink(models.Model):
    """Links an Ad to an (offer, sales_page) pair. An ad can have 1-2 links.
    Matches migration 0063 — the DB table already exists."""
    # Migration 0063 created this with a plain AutoField; declare it so the
    # BigAutoField project default doesn't try to widen the column.
    id = models.AutoField(primary_key=True)
    ad = models.ForeignKey(Ad, on_delete=models.CASCADE, related_name="links")
    offer = models.ForeignKey(Offer, on_delete=models.CASCADE, related_name="ad_links")
    sales_page = models.ForeignKey(SalesPage, on_delete=models.CASCADE,
        null=True, blank=True, related_name="ad_links",
        help_text="Page de vente. Vide = toutes pages (rare).")

    class Meta:
        unique_together = (("ad", "offer", "sales_page"),)

    def __str__(self):
        return f"{self.ad_id} → {self.offer_id} ({self.sales_page_id or 'all'})"


# ---------------------------------------------------------------------------
# ORDER OFFERS — when an order picks an offer, this row stores
# the snapshot of the offer + its bundle price. The lines (one per product
# inside the offer with chosen variant/size) link to it via OrderLine.order_offer.
# ---------------------------------------------------------------------------
class OrderOffer(models.Model):
    order        = models.ForeignKey(Order, on_delete=models.CASCADE, related_name="order_offers")
    offer        = models.ForeignKey(Offer, on_delete=models.PROTECT, null=True, blank=True)
    offer_name   = models.CharField(max_length=120, blank=True, default="",
        help_text="Snapshot of offer name in case the offer is renamed/deleted later")
    bundle_price = models.DecimalField(max_digits=10, decimal_places=3, default=0)
    quantity     = models.PositiveIntegerField(default=1,
        help_text="How many copies of this offer in the order")

    class Meta:
        ordering = ["id"]

    def __str__(self):
        return f"{self.quantity}× {self.offer_name or '?'}  in order #{self.order_id}"

    @property
    def offer_total(self):
        from decimal import Decimal
        return (self.bundle_price or Decimal("0")) * self.quantity


# ---------------------------------------------------------------------------
# USER ROLES — non-superuser access scoping
# Each User has one Profile with a role: shipping, office, or messages.
# Superusers bypass roles entirely (see all features).
# ---------------------------------------------------------------------------
class UserProfile(models.Model):
    SHIPPING = "shipping"
    OFFICE   = "office"
    MESSAGES = "messages"
    PRODUCER = "producer"
    # Sees ONLY the products (read-only) + 📍 Suivi commande (owner 2026-12-25)
    PRODUCTS_TRACK = "products_track"
    # Sees ONLY 🧾 Coût de production + the products (owner 2026-12-26)
    FINANCIER = "financier"

    ROLE_CHOICES = [
        (SHIPPING, "Shipping"),
        (OFFICE,   "Office"),
        (MESSAGES, "Messages Team"),
        (PRODUCER, "Producteur (Testing & Production)"),
        (PRODUCTS_TRACK, "Produits + Suivi commande"),
        (FINANCIER, "Financier (Coût de production + Produits)"),
    ]

    # UI theme preferences
    THEME_DARK  = "dark"
    THEME_LIGHT = "light"
    THEME_CHOICES = [
        (THEME_DARK,  "Sombre"),
        (THEME_LIGHT, "Clair"),
    ]

    user = models.OneToOneField(
        "auth.User", on_delete=models.CASCADE, related_name="profile",
    )
    role = models.CharField(max_length=20, choices=ROLE_CHOICES, default=OFFICE)
    theme = models.CharField(max_length=10, choices=THEME_CHOICES, default=THEME_DARK)
    must_change_password = models.BooleanField(
        default=False,
        help_text="Si vrai, l'utilisateur doit définir un nouveau mot de passe "
                  "à sa prochaine connexion (mot de passe temporaire).")

    def __str__(self):
        return f"{self.user.username} — {self.get_role_display()}"


# ---------------------------------------------------------------------------
# AUDIT LOG — records who did what, when.
# Additive only. Every meaningful action writes one row here.
# ---------------------------------------------------------------------------
class ExchangeReturnItem(models.Model):
    """Articles that the customer is returning as part of an Exchange order.

    Each row is one physical ProductUnit (or one variant+size if we don't know
    which specific unit) that is expected to come back from the customer.
    Linked to the EXCHANGE order (not the original delivered order).
    """
    RECEIVED_PENDING = "pending"  # Waiting for the return colis to arrive
    RECEIVED_OK      = "received"  # We got the unit back, it's in stock again
    RECEIVED_MISSING = "missing"   # Customer didn't include it / lost

    STATUS_CHOICES = [
        (RECEIVED_PENDING, "En attente"),
        (RECEIVED_OK,      "Reçu"),
        (RECEIVED_MISSING, "Manquant"),
    ]

    exchange_order = models.ForeignKey(
        "Order", on_delete=models.CASCADE, related_name="return_items",
        help_text="L'Order qui est l'échange (pas la commande originale livrée).",
    )
    # Either point to a specific physical unit (preferred) OR to a variant
    # if we just know "client returns 1 Pull Blueline gris M" without a specific unit
    unit = models.ForeignKey(
        "ProductUnit", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="exchange_returns",
    )
    variant = models.ForeignKey(
        "ProductVariant", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="exchange_returns",
    )
    size = models.CharField(max_length=20, blank=True, default="")
    product_name_snapshot = models.CharField(max_length=200, blank=True, default="",
        help_text="Name at time of return creation, for display.")
    status = models.CharField(
        max_length=20, choices=STATUS_CHOICES, default=RECEIVED_PENDING,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [
            models.Index(fields=["exchange_order", "status"]),
        ]

    def __str__(self):
        return f"Return for Order #{self.exchange_order_id}: {self.product_name_snapshot} ({self.size})"


class AuditLog(models.Model):
    """One row per significant action — login, scan, edit, status change, etc."""
    # Action categories. Add new ones over time.
    LOGIN          = "login"
    LOGOUT         = "logout"
    SCAN_SHIPPING  = "scan_shipping"
    SCAN_RETURN    = "scan_return"
    SCAN_RECEPTION = "scan_reception"
    STATUS_CHANGE  = "status_change"
    EDIT           = "edit"
    CREATE         = "create"
    DELETE         = "delete"
    NAVEX_PUSH     = "navex_push"
    NAVEX_SYNC     = "navex_sync"
    PAYMENT        = "payment"
    OTHER          = "other"

    ACTION_CHOICES = [
        (LOGIN,          "Connexion"),
        (LOGOUT,         "Déconnexion"),
        (SCAN_SHIPPING,  "Scan expédition"),
        (SCAN_RETURN,    "Scan retour"),
        (SCAN_RECEPTION, "Scan réception"),
        (STATUS_CHANGE,  "Changement de statut"),
        (EDIT,           "Modification"),
        (CREATE,         "Création"),
        (DELETE,         "Suppression"),
        (NAVEX_PUSH,     "Push Navex"),
        (NAVEX_SYNC,     "Sync Navex"),
        (PAYMENT,        "Paiement"),
        (OTHER,          "Autre"),
    ]

    # Who did it — nullable so login/logout signals can record even when user FK is unstable.
    # SET_NULL means: if a user is ever deleted, the log row stays but the link goes to NULL.
    # username is also stored as plain text so we never lose attribution.
    user = models.ForeignKey(
        "auth.User", on_delete=models.SET_NULL,
        null=True, blank=True, related_name="audit_logs",
    )
    username = models.CharField(max_length=150, blank=True, default="")

    # What happened
    action = models.CharField(max_length=30, choices=ACTION_CHOICES, default=OTHER)
    description = models.CharField(max_length=500, blank=True, default="")

    # Optional links to the thing affected (all nullable, all SET_NULL on delete)
    target_unit_barcode = models.CharField(max_length=100, blank=True, default="")
    target_order_barcode = models.CharField(max_length=100, blank=True, default="")
    target_model = models.CharField(max_length=80, blank=True, default="")
    target_id = models.CharField(max_length=50, blank=True, default="")

    # Free-form payload for diff / before / after — JSON text
    extra = models.TextField(blank=True, default="")

    # Network info
    ip_address = models.GenericIPAddressField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["-created_at"]),
            models.Index(fields=["user", "-created_at"]),
            models.Index(fields=["action", "-created_at"]),
        ]

    def __str__(self):
        who = self.username or "?"
        return f"{who} — {self.get_action_display()} @ {self.created_at:%Y-%m-%d %H:%M}"


def log_action(user, action, description="", request=None, **kwargs):
    """Helper to write an audit row safely. Never crashes the caller.

    Usage:
        from inventory.models import log_action, AuditLog
        log_action(request.user, AuditLog.SCAN_SHIPPING,
                   description=f"Scanned {barcode} into order {order_bc}",
                   request=request,
                   target_unit_barcode=barcode,
                   target_order_barcode=order_bc)
    """
    try:
        ip = None
        if request is not None:
            ip = request.META.get("HTTP_X_FORWARDED_FOR", "").split(",")[0].strip() or \
                 request.META.get("REMOTE_ADDR") or None
        AuditLog.objects.create(
            user=user if (user and user.is_authenticated) else None,
            username=(user.username if user and user.is_authenticated else "anonymous"),
            action=action,
            description=description[:500],
            ip_address=ip,
            target_unit_barcode=kwargs.get("target_unit_barcode", "")[:100],
            target_order_barcode=kwargs.get("target_order_barcode", "")[:100],
            target_model=kwargs.get("target_model", "")[:80],
            target_id=str(kwargs.get("target_id", ""))[:50],
            extra=kwargs.get("extra", "")[:5000],
        )
    except Exception:
        # Audit failures must never break the user's action.
        pass


class ConvertyConnection(models.Model):
    """Stores the OAuth tokens for the seller's Converty store. There is a
    single active connection (one store). client_id / client_secret come from
    environment variables — only the per-store tokens live here.
    """
    store_id        = models.CharField(max_length=64, blank=True, default="")
    store_name      = models.CharField(max_length=200, blank=True, default="")
    store_currency  = models.CharField(max_length=10, blank=True, default="")
    access_token    = models.TextField(blank=True, default="")
    refresh_token   = models.TextField(blank=True, default="")
    access_token_expires_at = models.DateTimeField(null=True, blank=True)
    is_active       = models.BooleanField(default=True)
    created_at      = models.DateTimeField(auto_now_add=True)
    updated_at      = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Converty: {self.store_name or self.store_id or 'non connecté'}"


class CustomerHistory(models.Model):
    """Historic delivery/return stats per phone number, seeded from Navex
    exports (orders that predate this system). Combined with live in-system
    orders to show a customer's full track record (good vs bad client).

    'annulé' outcomes are intentionally NOT counted here.
    """
    phone              = models.CharField(max_length=20, unique=True, db_index=True)
    historic_total     = models.IntegerField(default=0)   # total historic orders seen
    historic_delivered = models.IntegerField(default=0)   # livré / payé
    historic_returned  = models.IntegerField(default=0)   # real retour (refusal/no-show)
    updated_at         = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.phone}: {self.historic_delivered} livré / {self.historic_returned} retour"


class MessengerConversation(models.Model):
    """An incoming Messenger/Instagram conversation captured via the Meta
    webhook. Stores the raw messages, the ad the chat came from (attribution),
    the Gemini-extracted order data, and a link to the pending Order created
    for human confirmation.

    Lifecycle:
      new        → message(s) received, not yet extracted
      extracted  → Gemini parsed an order; pending Order created
      confirmed  → a human validated it into a real order
      ignored    → not an order / spam / dismissed
    """
    NEW       = "new"
    EXTRACTED = "extracted"
    CONFIRMED = "confirmed"
    IGNORED   = "ignored"
    STATUS_CHOICES = [
        (NEW,       "Nouveau"),
        (EXTRACTED, "Extrait"),
        (CONFIRMED, "Confirmé"),
        (IGNORED,   "Ignoré"),
    ]

    # Meta identifiers
    platform        = models.CharField(max_length=20, default="messenger",
        help_text="messenger / instagram")
    page_id         = models.CharField(max_length=64, blank=True, default="")
    sender_id       = models.CharField(max_length=64, db_index=True,
        help_text="PSID (page-scoped user id) of the customer.")
    sender_name     = models.CharField(max_length=200, blank=True, default="")

    # Conversation content — appended as messages arrive (JSON list of
    # {"from": "user"|"page", "text": "...", "ts": "..."}).
    messages        = models.JSONField(default=list, blank=True)

    # Ad attribution captured from the referral on the first message.
    source_ad_id        = models.CharField(max_length=120, blank=True, default="")
    source_ad_ref       = models.CharField(max_length=200, blank=True, default="")
    source_campaign     = models.CharField(max_length=200, blank=True, default="")
    source_campaign_name = models.CharField(max_length=200, blank=True, default="",
        help_text="Vrai nom de la campagne Meta, resolu depuis l'ad_id du referral.")
    ctwa_clid           = models.CharField(max_length=200, blank=True, default="")
    matched_ad      = models.ForeignKey("Ad", on_delete=models.SET_NULL,
        null=True, blank=True, related_name="conversations")

    # AI-identified product for this chat: resolved ONCE (page→season→category→
    # match, or the ad), stored here, and reused so every reply stays grounded
    # on the same offer instead of re-guessing from the (possibly messy) history.
    # Re-identified only when a NEW photo arrives (identified_sig changes).
    identified_offer = models.CharField(max_length=120, blank=True, default="")
    identified_sig   = models.CharField(max_length=300, blank=True, default="",
        help_text="Signature of the image(s) the offer was identified from.")

    # Gemini extraction result (raw JSON) + the pending order it produced.
    extracted       = models.JSONField(null=True, blank=True)
    pending_order   = models.ForeignKey("Order", on_delete=models.SET_NULL,
        null=True, blank=True, related_name="messenger_conversations")

    auto_replied    = models.BooleanField(default=False,
        help_text="Whether the one-time auto-reply was already sent.")
    gemini_enriched = models.BooleanField(default=False,
        help_text="Whether the deferred Gemini address/product pass has run.")
    status          = models.CharField(max_length=20, choices=STATUS_CHOICES,
        default=NEW, db_index=True)
    # Staff marked this chat « Fait ✓ » on the À répondre wall. We store the
    # COUNT of customer messages at that moment: the chat is hidden from the
    # wall while the current customer-message count is <= this number. A NEW
    # customer message bumps the count higher, so the chat automatically
    # reappears (our own replies / Meta echoes don't change the customer count,
    # so they never un-hide it). 0 = not marked done.
    wall_done_uc    = models.IntegerField(default=0, db_index=True,
        help_text="Customer-message count when staff marked the chat 'Fait' on "
        "the wall; hidden while current count <= this. 0 = not marked.")
    created_at      = models.DateTimeField(auto_now_add=True)
    updated_at      = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-updated_at"]

    def __str__(self):
        return f"{self.platform}:{self.sender_name or self.sender_id} ({self.status})"

    @property
    def last_message_text(self):
        for m in reversed(self.messages or []):
            if m.get("from") == "user" and m.get("text"):
                return m["text"]
        return ""


class DeletedOrder(models.Model):
    """What an order was when it got DELETED (staff « abandonner le brouillon »,
    admin). The order row is gone, but the ads page still counts an order that
    came from an ad (owner 2026-12-20), and we can see what was removed."""
    order_id = models.IntegerField(unique=True)
    order_created_at = models.DateTimeField(db_index=True)
    deleted_at = models.DateTimeField(auto_now_add=True)
    deleted_by = models.CharField(max_length=150, blank=True, default="")
    status = models.CharField(max_length=30, blank=True, default="")
    phone = models.CharField(max_length=30, blank=True, default="")
    page_name = models.CharField(max_length=150, blank=True, default="")
    articles = models.TextField(blank=True, default="")
    total = models.DecimalField(max_digits=12, decimal_places=3, default=0)
    is_exchange = models.BooleanField(default=False)
    ad_campaign_id = models.CharField(max_length=64, blank=True, default="", db_index=True)
    ad_ad_id = models.CharField(max_length=64, blank=True, default="")
    ad_source = models.CharField(max_length=20, blank=True, default="")

    class Meta:
        ordering = ["-deleted_at"]

    def __str__(self):
        return "#%s %s (%s DT)" % (self.order_id, self.articles[:60], self.total)


def remember_deleted_order(order, user=None):
    """Keep a DeletedOrder for an Order about to be deleted. The first call wins
    (the view calls it before removing the lines). Never blocks the deletion."""
    from django.db import transaction
    try:
        with transaction.atomic():
            rec, _ = DeletedOrder.objects.get_or_create(
                order_id=order.pk,
                defaults={
                    "order_created_at": order.created_at,
                    "deleted_by": (getattr(user, "username", "") or "")[:150],
                    "status": order.status or "",
                    "phone": ((order.customer.phone or "") if order.customer_id else "")[:30],
                    "page_name": (order.sales_page.name if order.sales_page_id else "")[:150],
                    "articles": (order.article_summary or "")[:2000],
                    "total": order.total or 0,
                    "is_exchange": bool(order.exchange_of_id),
                    "ad_campaign_id": order.ad_campaign_id or "",
                    "ad_ad_id": order.ad_ad_id or "",
                    "ad_source": order.ad_source or "",
                })
            return rec
    except Exception:
        return None


class Expense(models.Model):
    """A manually-recorded business expense, deducted from the month's net
    profit on the revenue page. Categories mirror the company's cash journal.
    """
    # Top-level categories.
    MAIN_CATEGORIES = [
        ("production", "🧵 Production"),
        ("marketing",  "📣 Marketing & Pub"),
        ("personnel",  "👥 Salaires & Personnel"),
        ("locaux",     "🏠 Loyers & Locaux"),
        ("equipement", "💻 Équipement & Bureau"),
        ("transport",  "🚗 Transport & Véhicules"),
        ("admin",      "📑 Administratif & Taxes"),
        ("charges",    "⚡ Charges (Utilities)"),
        ("divers",     "🍽️ Frais équipe & Divers"),
    ]
    # Sub-categories: (value, label, main).
    SUBCATEGORIES = [
        ("tissu",              "Tissu",                       "production"),
        ("confection",         "Confection / Façon",          "production"),
        ("fourniture_prod",    "Fournitures & Patronnage",    "production"),
        ("sponsoring",         "Sponsoring (pub)",            "marketing"),
        ("marketing_autre",    "Autre marketing (shooting…)", "marketing"),
        ("salaire",            "Salaire",                     "personnel"),
        ("avance",             "Avance",                      "personnel"),
        ("cnss",               "CNSS / charges sociales",     "personnel"),
        ("commerciaux",        "% des commerciaux",           "personnel"),
        ("loyer_pro",          "Loyer bureau / dépôt / garage","locaux"),
        ("loyer_logement",     "Loyer logement",              "locaux"),
        ("amenagement",        "Aménagement / travaux",       "locaux"),
        ("materiel_info",      "Matériel informatique",       "equipement"),
        ("fournitures_bureau", "Fournitures bureau",          "equipement"),
        ("logiciels",          "Logiciels & abonnements",     "equipement"),
        ("investissement",     "Investissement",              "equipement"),
        ("carburant",          "Carburant",                   "transport"),
        ("leasing",            "Leasing véhicule",            "transport"),
        ("entretien_vehicule", "Entretien véhicule",          "transport"),
        ("comptable",          "Comptable / honoraires",      "admin"),
        ("impots",             "Impôts & taxes",              "admin"),
        ("bancaire",           "Frais bancaires",             "admin"),
        ("internet",           "Internet",                    "charges"),
        ("telecom",            "Telecom",                     "charges"),
        ("sonede_steg",        "SONEDE + STEG",               "charges"),
        ("maintenance",        "Entretien & maintenance",     "charges"),
        ("repas",              "Repas / Café",                "divers"),
        ("fullfillment",       "Fulfillment",                 "divers"),
        ("pressing",           "Pressing",                    "divers"),
        ("autre",              "Autre",                       "divers"),
    ]
    CATEGORY_CHOICES = [(k, lbl) for (k, lbl, m) in SUBCATEGORIES]
    SUB_TO_MAIN = {k: m for (k, lbl, m) in SUBCATEGORIES}
    MAIN_LABELS = dict(MAIN_CATEGORIES)

    @classmethod
    def grouped_choices(cls):
        """[(main_key, main_label, [(sub_val, sub_label), ...]), ...] for the form."""
        out = []
        for mk, ml in cls.MAIN_CATEGORIES:
            subs = [(k, lbl) for (k, lbl, m) in cls.SUBCATEGORIES if m == mk]
            out.append((mk, ml, subs))
        return out

    def main_category(self):
        return self.SUB_TO_MAIN.get(self.category, "divers")

    def main_category_label(self):
        return self.MAIN_LABELS.get(self.main_category(), "Divers")

    amount     = models.DecimalField(max_digits=12, decimal_places=3)
    category   = models.CharField(max_length=40, choices=CATEGORY_CHOICES,
                                  db_index=True)
    comment    = models.CharField(max_length=300, blank=True, default="")
    date       = models.DateField(db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-date", "-created_at"]

    def __str__(self):
        return f"{self.date} · {self.category} · {self.amount} TND"


class AppKeyValue(models.Model):
    """Tiny cross-process key/value store for small pieces of app state that
    must be shared across gunicorn workers and the cron (the cache backend here
    is per-process LocMem, so it can't be trusted for that). Updated in place —
    one row per key, so it never grows. Currently used for the Unifunl
    heartbeat (key 'unifunl_last_ok')."""
    key = models.CharField(max_length=100, unique=True)
    value = models.TextField(blank=True, default="")
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.key}={self.value}"


# --- Meta token store (self-managing, encrypted) ----------------------------
import os as _os
import base64 as _b64
import hashlib as _hashlib


def _token_fernet():
    """A Fernet cipher derived from the Django SECRET_KEY, so encrypted tokens
    need no extra env var. Returns None if cryptography isn't installed."""
    try:
        from cryptography.fernet import Fernet
        from django.conf import settings
        raw = (getattr(settings, "SECRET_KEY", "") or "").encode("utf-8")
        key = _b64.urlsafe_b64encode(_hashlib.sha256(raw).digest())
        return Fernet(key)
    except Exception:
        return None


def encrypt_secret(plaintext):
    """Encrypt a secret for storage. Prefixes the scheme so we can decrypt
    correctly later. Falls back to a marked plaintext form if cryptography is
    unavailable, so the app keeps working."""
    if not plaintext:
        return ""
    f = _token_fernet()
    if f is None:
        return "plain:" + plaintext
    return "fernet:" + f.encrypt(plaintext.encode("utf-8")).decode("ascii")


def decrypt_secret(stored):
    """Inverse of encrypt_secret. Handles fernet:, plain:, and legacy raw."""
    if not stored:
        return ""
    if stored.startswith("plain:"):
        return stored[6:]
    if stored.startswith("fernet:"):
        f = _token_fernet()
        if f is None:
            return ""
        try:
            return f.decrypt(stored[7:].encode("ascii")).decode("utf-8")
        except Exception:
            return ""
    return stored  # legacy raw value


# Keys whose values are secrets — stored ENCRYPTED and never shown back in UI.
SETTING_SECRET_KEYS = {
    "META_APP_SECRET", "IG_APP_SECRET", "MESSENGER_APP_SECRET", "FB_APP_SECRET",
    "META_ACCESS_TOKEN", "META_AD_ACCOUNT_TOKENS", "MESSENGER_PAGE_TOKENS",
    "MESSENGER_VERIFY_TOKEN", "UNIFUNL_API_KEY", "UNIFUNL_INBOUND_TOKEN",
    "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "NAVEX_API_TOKEN", "SMS_API_KEY",
    "CONVERTY_CLIENT_SECRET", "SHOPIFY_ADMIN_API_TOKEN", "SHOPIFY_CLIENT_SECRET",
    "SHOPIFY_WEBHOOK_SECRET", "RESEND_API_KEY", "TELEGRAM_BOT_TOKEN",
    "CALLMEBOT_APIKEY", "CRON_TOKEN", "DM_INTAKE_TOKEN", "MESSENGER_POLL_TOKEN",
    "GOOGLE_SA_JSON", "shop_capi_token", "ADS_TELEGRAM_BOT_TOKEN",
    "WHATSAPP_TOKEN", "WHATSAPP_VERIFY_TOKEN", "WALLCHECK_KEY",
}


def get_setting(key, default=""):
    """Read an app config value: the in-app DB store (AppKeyValue 'cfg:<key>')
    FIRST, then the environment variable, then default. Secret keys are stored
    encrypted. Env fallback means behaviour is unchanged until a value is
    explicitly set in the Configuration Center, so this is safe to wire in
    everywhere. Never raises."""
    try:
        row = AppKeyValue.objects.filter(key="cfg:" + key).first()
        if row and row.value:
            v = decrypt_secret(row.value) if key in SETTING_SECRET_KEYS else row.value
            if v:
                return v.strip()
    except Exception:
        pass
    return (_os.environ.get(key, default) or "").strip()


def set_setting(key, value):
    """Persist an app config value in the DB store (encrypting secret keys).
    An empty value clears the stored override (falling back to env/default)."""
    stored = ""
    if value:
        stored = encrypt_secret(value) if key in SETTING_SECRET_KEYS else value
    AppKeyValue.objects.update_or_create(key="cfg:" + key,
                                         defaults={"value": stored})


class MetaToken(models.Model):
    """Self-managing store for Meta (Facebook Page / Instagram) access tokens.

    Tokens live here — encrypted — instead of a hand-edited env var, so they can
    be refreshed automatically before they expire and the app can hold many
    accounts (multi-tenant / sellable). `account_id` is the Facebook Page id or
    the Instagram account id."""
    FACEBOOK = "facebook"
    INSTAGRAM = "instagram"
    PLATFORM_CHOICES = [(FACEBOOK, "Facebook"), (INSTAGRAM, "Instagram")]

    account_id = models.CharField(max_length=64, unique=True)
    platform = models.CharField(max_length=20, choices=PLATFORM_CHOICES,
                                default=FACEBOOK)
    name = models.CharField(max_length=200, blank=True, default="")
    token_encrypted = models.TextField(blank=True, default="")
    expires_at = models.DateTimeField(
        null=True, blank=True,
        help_text="When the token expires (IG ~60 days). Null = long-lived / non-expiring.")
    last_refreshed_at = models.DateTimeField(null=True, blank=True)
    last_checked_at = models.DateTimeField(null=True, blank=True)
    last_error = models.CharField(max_length=300, blank=True, default="")
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def set_token(self, raw):
        self.token_encrypted = encrypt_secret(raw or "")

    def get_token(self):
        return decrypt_secret(self.token_encrypted)

    def __str__(self):
        return f"{self.platform}:{self.account_id} ({self.name})"


class ProductTest(models.Model):
    """A product going through the Testing -> Production workflow.

    Testing:    product being trialled (e.g. with ads) before committing stock.
    Production: passed testing, now a live/stocked product.
    History:    archived — testing finished (kept / dropped), for reference.

    Built step by step; fields will grow as the workflow is defined.
    """
    TESTING = "testing"
    PRODUCTION = "production"
    HISTORY = "history"
    STATUS_CHOICES = [
        (TESTING, "Testing"),
        (PRODUCTION, "Production"),
        (HISTORY, "History"),
    ]

    name = models.CharField(max_length=200)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES,
                              default=TESTING, db_index=True)
    sales_page = models.ForeignKey(
        "SalesPage", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="product_tests", help_text="Page où le produit est testé.")
    facebook_link = models.CharField(
        max_length=500, blank=True, default="",
        help_text="Lien vers la publication Facebook/Instagram du produit.")
    note = models.TextField(blank=True, default="")
    # Visual description auto-generated from the test photos, so the photo-matcher
    # can recognise a test product from a customer's photo (same role as
    # Offer.description / Product.description).
    description = models.TextField(blank=True, default="",
        help_text="Description visuelle (auto-générée des photos) pour la "
                  "reconnaissance IA par photo.")
    # What luna needs to SELL a test product like a normal one (owner
    # 2026-12-14): price, price options, what's included, and the ads that
    # promote it (so a customer from those ads is recognised for sure).
    price = models.DecimalField(max_digits=10, decimal_places=3, null=True,
        blank=True, help_text="Prix de vente (DT), ex: 79.")
    price_options = models.CharField(max_length=300, blank=True, default="",
        help_text="Autres prix / options, ex: « 129 DT avec sneakers ».")
    included = models.CharField(max_length=300, blank=True, default="",
        help_text="Ce qui est inclus, ex: « veste + pantalon ».")
    ad_refs = models.TextField(blank=True, default="",
        help_text="Pubs liées, une par ligne : nom de la campagne, ID de la pub "
                  "ou lien de la publication.")
    created_by = models.ForeignKey(
        "auth.User", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="product_tests")
    # Filled when the test is finished:
    # results = {"<colour label>": {"<size>": qty, ..., "unknown": qty}, ...}
    results = models.JSONField(null=True, blank=True)
    total_orders = models.IntegerField(default=0)
    amount_spent = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    # Running log of spending (ads etc.) added for this product, one entry per
    # "Ajouter dépense": {amount, note, at, at_full, by}. amount_spent is the
    # cached sum of these entries.
    spending_log = models.JSONField(default=list, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    # Production launch (only for products in Production):
    # production_plan = {"<colour>": {"<size>": qty, ...}, ...}
    STAGE_CHOICES = [
        ("en_production", "En Production"),
        ("patronnage", "Patronnage"),
        ("cherche_tissu", "Cherche Tissu"),
        ("echantillon", "Échantillon"),
        ("salle_de_coupe", "Salle de Coupe"),
        ("fil_chaine", "Fil Chaîne"),
        ("broderie", "Broderie"),
        ("matelassage", "Matelassage"),
        ("serigraphie", "Sérigraphie"),
        ("finition", "Finition"),
    ]
    # Label with an emoji, used in the stage dropdown and the timeline.
    STAGE_EMOJI = {
        "en_production": "🟢 En Production",
        "patronnage": "📐 Patronnage",
        "cherche_tissu": "🧵 Cherche Tissu",
        "echantillon": "🧷 Échantillon",
        "salle_de_coupe": "✂️ Salle de Coupe",
        "fil_chaine": "🪢 Fil Chaîne",
        "broderie": "🪡 Broderie",
        "matelassage": "🛏️ Matelassage",
        "serigraphie": "🖨️ Sérigraphie",
        "finition": "✨ Finition",
    }
    # Production priority, settable per product in the Production list.
    PRIORITY_CHOICES = [
        ("high", "Haute"),
        ("medium", "Moyenne"),
        ("low", "Basse"),
    ]
    PRIORITY_META = {
        "high": "🔴 Haute",
        "medium": "🟠 Moyenne",
        "low": "🟢 Basse",
    }
    # Sort weight so high-priority products float to the top of the list.
    PRIORITY_RANK = {"high": 0, "medium": 1, "low": 2}
    priority = models.CharField(
        max_length=10, choices=PRIORITY_CHOICES, default="medium", db_index=True)
    production_started = models.BooleanField(default=False)
    production_stage = models.CharField(
        max_length=30, choices=STAGE_CHOICES, default="en_production")
    production_plan = models.JSONField(null=True, blank=True)
    # Timeline of production stages: a list of {stage, label, at, at_full, by}
    # entries, oldest first — each stage change keeps its own date.
    stage_history = models.JSONField(default=list, blank=True)
    producer = models.ForeignKey(
        "auth.User", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="produced_tests",
        help_text="Employé (rôle Producteur) chargé de la production.")
    production_started_at = models.DateTimeField(null=True, blank=True)
    # 🧾 Coût de production: set by « Valider le coût » (cost per piece written
    # into the catalogue product's buy_price at that moment).
    cost_validated_at = models.DateTimeField(null=True, blank=True)
    cost_validated_pp = models.DecimalField(max_digits=10, decimal_places=3,
                                            null=True, blank=True)
    cost_validated_by = models.CharField(max_length=150, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.name} [{self.status}]"

    def stage_label(self, stage=None):
        """Emoji + label for a stage key (defaults to the current stage)."""
        s = stage or self.production_stage
        return self.STAGE_EMOJI.get(s, dict(self.STAGE_CHOICES).get(s, s))

    def priority_label(self):
        """Emoji + label for the current priority."""
        return self.PRIORITY_META.get(self.priority, "🟠 Moyenne")

    def spending_entries(self):
        """Spending rows (this product's invoice shares), newest first.
        Since 2026-12-26 the costs live in ProductionInvoice / Share; the old
        spending_log JSON is kept untouched as a backup only. "i" = share id."""
        out = []
        for s in (self.invoice_shares.select_related("invoice")
                  .order_by("-invoice__date", "-invoice__created_at", "-id")):
            inv = s.invoice
            bits = [inv.get_category_display()]
            if inv.supplier:
                bits.append(inv.supplier)
            if inv.label:
                bits.append(inv.label)
            shared = inv.shares.count() > 1
            out.append({"i": s.id, "amount": float(s.amount),
                        "label": " · ".join(bits) + (" (partagée)" if shared else ""),
                        "at": inv.date.strftime("%d/%m/%Y") if inv.date else "",
                        "by": inv.added_by, "receipt_url": inv.photo_url(),
                        "shared": shared})
        return out

    def spending_total(self):
        """Production cost = sum of this product's invoice shares (DT)."""
        from django.db.models import Sum
        tot = self.invoice_shares.aggregate(s=Sum("amount"))["s"] or 0
        return round(float(tot), 2)

    def _linked_product_ids(self):
        """Catalogue products created from this test: by the source_test link,
        or (for products added before that link existed) by matching the name.
        The name match skips products already linked to ANOTHER test, so a V2
        production never picks up the V1 product (owner 2026-12-26)."""
        pids = list(self.catalog_products.values_list("id", flat=True))
        if not pids and (self.name or "").strip():
            pids = list(Product.objects
                        .filter(name__iexact=self.name.strip(), archived=False,
                                source_test__isnull=True)
                        .values_list("id", flat=True))
        return pids

    def pieces_count(self):
        """Number of pieces = units actually SCANNED into the linked catalogue
        product(s) in Mes produits. Falls back to the production-plan quantities
        when nothing has been scanned / linked yet."""
        pids = self._linked_product_ids()
        if pids:
            scanned = ProductUnit.objects.filter(variant__product_id__in=pids).count()
            if scanned:
                return scanned
        n = 0
        plan = self.production_plan or {}
        if isinstance(plan, dict):
            for sizes in plan.values():
                if isinstance(sizes, dict):
                    for q in sizes.values():
                        try:
                            n += int(q or 0)
                        except (TypeError, ValueError):
                            pass
        return n

    def pieces_source(self):
        """'scannées' when the piece count comes from scanned units, else 'plan'."""
        pids = self._linked_product_ids()
        if pids and ProductUnit.objects.filter(variant__product_id__in=pids).exists():
            return "scannées"
        return "plan"

    def cost_per_piece(self):
        """Production cost per unit = total spending / pieces (None if unknown)."""
        pcs = self.pieces_count()
        return round(self.spending_total() / pcs, 3) if pcs else None

    def cost_status(self, cpp=None, has_invoices=None):
        """'none' (no invoice) / 'progress' / 'validated' / 'changed'
        (invoices or pieces changed after « Valider le coût »)."""
        if has_invoices is None:
            has_invoices = self.invoice_shares.exists()
        if not has_invoices:
            return "none"
        if self.cost_validated_at is None or self.cost_validated_pp is None:
            return "progress"
        if cpp is None:
            cpp = self.cost_per_piece()
        if cpp is not None and abs(float(self.cost_validated_pp) - cpp) < 0.0005:
            return "validated"
        return "changed"

    def stage_timeline(self):
        """Production stages with the date each was reached, oldest first.
        Falls back to a single seeded entry for products that started
        production before the timeline existed."""
        out = []
        for e in (self.stage_history or []):
            if not isinstance(e, dict) or not e.get("stage"):
                continue
            out.append({
                "stage": e.get("stage"),
                "label": e.get("label") or self.stage_label(e.get("stage")),
                "at": e.get("at", ""),
                "at_full": e.get("at_full", e.get("at", "")),
                "by": e.get("by", ""),
            })
        if not out and self.production_started and self.production_started_at:
            at = self.production_started_at
            out.append({
                "stage": self.production_stage,
                "label": self.stage_label(self.production_stage),
                "at": at.strftime("%d/%m/%Y"),
                "at_full": at.strftime("%d/%m/%Y %H:%M"),
                "by": "",
            })
        return out


class ProductTestVariant(models.Model):
    """A colour variant of a ProductTest — like ProductVariant but lightweight:
    a colour, its available sizes (free text, e.g. "S,M,L,XL"), and a photo.
    No barcode, no stock units."""
    product_test = models.ForeignKey(
        "ProductTest", on_delete=models.CASCADE, related_name="variants")
    color_label = models.CharField(max_length=50, help_text="Couleur, ex: Bleu")
    sizes = models.CharField(
        max_length=120, blank=True, default="",
        help_text="Tailles disponibles, séparées par des virgules, ex: S,M,L,XL")
    image = models.ImageField(upload_to="test_variants/", blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["id"]

    def __str__(self):
        return f"{self.product_test.name} — {self.color_label}"

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        if self.image:
            try:
                _resize_image_in_place(self.image.path, max_size=1200, quality=80)
            except Exception:
                pass

    @property
    def size_list(self):
        return [s.strip() for s in (self.sizes or "").split(",") if s.strip()]


# ---------------------------------------------------------------------------
# 🧾 Coût de production (owner 2026-12-26): the financier enters every invoice
# of a product in production. One invoice can be shared between several
# products — the financier types each product's share. A product's cost per
# piece = sum of its shares ÷ pieces (scanned, else the production plan), and
# « Valider le coût » writes it into the catalogue product's buy_price.
# ---------------------------------------------------------------------------
class ProductionInvoice(models.Model):
    CATEGORY_CHOICES = [
        ("tissu",       "🧵 Tissu"),
        ("facon",       "✂️ Façon / Confection"),
        ("broderie",    "🪡 Broderie"),
        ("serigraphie", "🖨️ Sérigraphie"),
        ("fournitures", "🔘 Fournitures (boutons, fermetures, étiquettes)"),
        ("patronnage",  "📐 Patronnage / Échantillon"),
        ("emballage",   "📦 Emballage"),
        ("transport",   "🚚 Transport"),
        ("autre",       "📎 Autre"),
    ]
    category = models.CharField(max_length=20, choices=CATEGORY_CHOICES,
                                default="autre", db_index=True)
    supplier = models.CharField(max_length=120, blank=True, default="")
    number = models.CharField(max_length=60, blank=True, default="",
                              help_text="N° de la facture")
    date = models.DateField(null=True, blank=True)
    amount = models.DecimalField(max_digits=12, decimal_places=3,
                                 help_text="Total de la facture (DT)")
    quantity = models.DecimalField(max_digits=12, decimal_places=3,
                                   null=True, blank=True)
    unit_price = models.DecimalField(max_digits=12, decimal_places=3,
                                     null=True, blank=True)
    label = models.CharField(max_length=200, blank=True, default="")
    # Storage name of the invoice photo (spending_receipts/...).
    photo = models.CharField(max_length=300, blank=True, default="")
    added_by = models.CharField(max_length=150, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-date", "-created_at"]

    def __str__(self):
        return f"{self.get_category_display()} · {self.supplier} · {self.amount} DT"

    def photo_url(self):
        if not self.photo:
            return ""
        try:
            from django.core.files.storage import default_storage
            return default_storage.url(self.photo)
        except Exception:
            return ""


class ProductionInvoiceShare(models.Model):
    """The part of an invoice that belongs to one product (DT)."""
    invoice = models.ForeignKey(ProductionInvoice, on_delete=models.CASCADE,
                                related_name="shares")
    product_test = models.ForeignKey("ProductTest", on_delete=models.CASCADE,
                                     related_name="invoice_shares")
    amount = models.DecimalField(max_digits=12, decimal_places=3)

    class Meta:
        ordering = ["id"]


# ---------------------------------------------------------------------------
# AI office — virtual "employees" (Claude agents) shown in a 3D office.
# Each employee has a role and an editable job description (sent to Claude as
# its instructions). Every piece of work is an AITask row, so the office can
# show who is working on what and keep the history of finished reports.
# ---------------------------------------------------------------------------
class AIEmployee(models.Model):
    ROLE_FINANCE = "finance"
    ROLE_MARKETING = "marketing"
    ROLE_STOCK = "stock"
    ROLE_CHOICES = [
        (ROLE_FINANCE, "Directeur financier"),
        (ROLE_MARKETING, "Responsable marketing"),
        (ROLE_STOCK, "Responsable stock"),
    ]

    slug            = models.SlugField(max_length=40, unique=True)
    name            = models.CharField(max_length=60)
    role            = models.CharField(max_length=30, choices=ROLE_CHOICES)
    title           = models.CharField(max_length=80, blank=True, default="",
                                       help_text="Job title shown on the name tag.")
    job_description = models.TextField(blank=True, default="",
                                       help_text="Instructions the AI follows (editable by the owner).")
    color           = models.CharField(max_length=9, default="#3dba8a",
                                       help_text="Shirt colour of the 3D character.")
    desk_index      = models.PositiveSmallIntegerField(default=0,
                                                       help_text="Which desk of the office this employee sits at.")
    is_active       = models.BooleanField(default=True)
    created_at      = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["desk_index", "id"]

    def __str__(self):
        return f"{self.name} ({self.get_role_display()})"


class AITask(models.Model):
    QUEUED  = "queued"
    WORKING = "working"
    DONE    = "done"
    FAILED  = "failed"
    STATUS_CHOICES = [
        (QUEUED,  "En attente"),
        (WORKING, "En cours"),
        (DONE,    "Terminé"),
        (FAILED,  "Échec"),
    ]

    employee     = models.ForeignKey(AIEmployee, on_delete=models.CASCADE, related_name="tasks")
    title        = models.CharField(max_length=200)
    instruction  = models.TextField(blank=True, default="",
                                    help_text="Extra question/instruction from the owner, if any.")
    period_from  = models.DateField(null=True, blank=True)
    period_to    = models.DateField(null=True, blank=True)
    status       = models.CharField(max_length=10, choices=STATUS_CHOICES, default=QUEUED, db_index=True)
    # Figures computed by CODE (trustworthy). The AI never produces numbers.
    result_data  = models.JSONField(default=dict, blank=True)
    # The AI's explanation of those figures, for the owner.
    result_text  = models.TextField(blank=True, default="")
    error        = models.TextField(blank=True, default="")
    triggered_by = models.CharField(max_length=20, default="owner",
                                    help_text="owner | cron")
    requested_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL,
                                     null=True, blank=True, related_name="ai_tasks")
    created_at   = models.DateTimeField(auto_now_add=True)
    started_at   = models.DateTimeField(null=True, blank=True)
    finished_at  = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.employee.name}: {self.title} [{self.status}]"


class AIConversation(models.Model):
    """A chat between the owner and one AI employee. The latest one per
    employee is the "current" conversation; "Nouvelle discussion" starts a new
    row. messages = [{"role": "user"|"assistant", "text": str, "at": iso}]."""
    employee   = models.ForeignKey(AIEmployee, on_delete=models.CASCADE, related_name="conversations")
    messages   = models.JSONField(default=list, blank=True)
    # WhatsApp id (216XXXXXXXX) when the chat happens on WhatsApp; "" = Bureau IA.
    wa_id      = models.CharField(max_length=32, blank=True, default="", db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-updated_at"]

    def __str__(self):
        return f"{self.employee.name} — {len(self.messages)} messages"


class DeciderFeedback(models.Model):
    """Operator rating of ONE decider decision on the live wall: was the chosen
    intent + suggested reply correct? Builds a running accuracy score and a
    labelled set of the decider's mistakes to learn from. One row per click
    (latest per conversation wins when scoring)."""
    OK = "ok"
    BAD = "bad"
    VERDICTS = [(OK, "Correct"), (BAD, "Faux")]
    conv_id     = models.BigIntegerField(db_index=True)
    sender_name = models.CharField(max_length=120, blank=True)
    intent      = models.CharField(max_length=40, blank=True)
    suggestion  = models.TextField(blank=True)
    verdict     = models.CharField(max_length=8, choices=VERDICTS)
    note        = models.CharField(max_length=300, blank=True)
    by_user     = models.CharField(max_length=120, blank=True)
    # Learning: the customer's message + the CORRECT intent (set on a ❌), so the
    # AI decider can read past corrections as examples and stop repeating them.
    message        = models.CharField(max_length=400, blank=True)
    correct_intent = models.CharField(max_length=40, blank=True)
    created_at  = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["conv_id", "-created_at"])]

    def __str__(self):
        return f"{self.sender_name or self.conv_id}: {self.intent} → {self.verdict}"


class ProductFact(models.Model):
    """A reusable FACT about a product that luna learned from the TEAM's answer
    to a customer (« les sneakers ne sont pas incluses », « tissu molleton ») —
    or that the owner typed in. luna reads them for that product before
    answering, so the next customer asking the same thing gets the answer
    (owner 2026-12-10). One row per (offer, topic); a newer team answer on the
    same topic replaces the old one."""
    TEAM = "team"
    MANUAL = "manual"
    offer = models.ForeignKey("Offer", on_delete=models.CASCADE,
                              related_name="facts")
    topic = models.CharField(max_length=120)
    question = models.CharField(max_length=300, blank=True, default="")
    answer = models.TextField()
    source = models.CharField(max_length=20, default=TEAM)
    conversation_id = models.IntegerField(null=True, blank=True)
    team_text = models.CharField(max_length=500, blank=True, default="")
    by_user = models.CharField(max_length=120, blank=True, default="")
    active = models.BooleanField(default=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["offer_id", "topic"]

    def __str__(self):
        return f"{self.offer_id} · {self.topic}: {self.answer[:40]}"


class TeamTask(models.Model):
    """A customer message luna handed to the TEAM (not sure, didn't understand,
    unidentified photo, look-alike prices, haggling, delivery to check,
    cancellation…). Shown on /equipe/ with luna's reason, summary and suggested
    reply; the team sends (or edits) the reply or marks it done. One OPEN task
    per conversation at a time; closes by itself when someone answers."""
    OPEN = "open"
    DONE = "done"
    conversation = models.ForeignKey(MessengerConversation, on_delete=models.CASCADE,
                                     related_name="team_tasks")
    sales_page_id = models.IntegerField(null=True, blank=True, db_index=True)
    reason_code = models.CharField(max_length=40, blank=True, default="")
    reason = models.CharField(max_length=300, blank=True, default="")
    summary = models.TextField(blank=True, default="")
    suggestion = models.TextField(blank=True, default="")
    customer_text = models.CharField(max_length=400, blank=True, default="")
    status = models.CharField(max_length=10, default=OPEN, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)
    done_at = models.DateTimeField(null=True, blank=True)
    done_by = models.CharField(max_length=120, blank=True, default="")
    done_action = models.CharField(max_length=20, blank=True, default="")

    class Meta:
        ordering = ["created_at"]

    def __str__(self):
        return f"task conv={self.conversation_id} {self.reason_code} {self.status}"


class ExtractionShadow(models.Model):
    """TEST ONLY — luna (OpenAI) reads the same chat as Claude Haiku when an
    order is extracted from a DM, and both results are stored side by side so
    the owner can compare them on /extraction-compare/ BEFORE luna is allowed
    to create orders. Haiku's result is still the only one that creates/updates
    the order; nothing here touches orders."""
    conversation = models.ForeignKey(MessengerConversation, on_delete=models.SET_NULL,
                                     null=True, blank=True, related_name="extraction_shadows")
    convo_hash   = models.CharField(max_length=32, db_index=True)
    convo_text   = models.TextField(blank=True, default="")
    haiku        = models.JSONField(null=True, blank=True)
    luna         = models.JSONField(null=True, blank=True)
    luna_model   = models.CharField(max_length=60, blank=True, default="")
    luna_ms      = models.IntegerField(default=0)
    luna_error   = models.CharField(max_length=300, blank=True, default="")
    created_at   = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"shadow conv={self.conversation_id} @ {self.created_at:%Y-%m-%d %H:%M}"
