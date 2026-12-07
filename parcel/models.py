import base64
import hashlib
import hmac
import secrets
from decimal import Decimal

from django.conf import settings
from django.core import signing
from django.db import models
from django.utils import timezone

from accounts.models import Restaurant, User
from menu.models import MenuItem


def _hash_token(raw_value):
    return hashlib.sha256(str(raw_value).encode('utf-8')).hexdigest()


def _encrypt_pickup_code(raw_code):
    return signing.dumps({'c': raw_code}, salt='growwpark-parcel-pickup')


def _decrypt_pickup_code(token):
    if not token:
        return ''
    try:
        data = signing.loads(token, salt='growwpark-parcel-pickup')
        return data.get('c', '')
    except Exception:
        return ''


class ParcelSettings(models.Model):
    """Per-restaurant configuration for the independent Parcel QR Ordering & Pickup workflow."""

    class PackagingChargeMode(models.TextChoices):
        FREE = 'FREE', 'Free Packaging'
        PER_ORDER = 'PER_ORDER', 'Flat Fee Per Order'
        PER_ITEM = 'PER_ITEM', 'Fee Per Food Item'

    restaurant = models.OneToOneField(
        Restaurant,
        on_delete=models.CASCADE,
        related_name='parcel_settings',
    )
    is_parcel_enabled = models.BooleanField(default=True)
    is_parcel_qr_enabled = models.BooleanField(default=True)
    opening_time = models.TimeField(default='09:00:00')
    closing_time = models.TimeField(default='23:30:00')
    enforce_operating_hours = models.BooleanField(default=False)

    min_order_amount = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('0.00'))
    max_order_amount = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('50000.00'))
    prep_buffer_minutes = models.PositiveIntegerField(default=5)
    max_concurrent_parcel_orders = models.PositiveIntegerField(default=40)

    packaging_charge_mode = models.CharField(
        max_length=15,
        choices=PackagingChargeMode.choices,
        default=PackagingChargeMode.PER_ORDER,
    )
    packaging_fee = models.DecimalField(max_digits=8, decimal_places=2, default=Decimal('0.00'))
    pickup_instructions = models.TextField(
        blank=True,
        default='Please present your secure pickup code at the Parcel Counter once your order status reaches Ready for Pickup.',
    )

    accepted_payment_methods = models.JSONField(
        default=list,
        blank=True,
        help_text="Allowed payment methods for parcel orders e.g. ['CASH','UPI','ONLINE']",
    )

    allow_cancel_before_accept = models.BooleanField(default=True)
    allow_cancel_during_prep = models.BooleanField(default=False)
    allow_cancel_before_packing = models.BooleanField(default=False)
    allow_cancel_after_packing = models.BooleanField(default=False)
    allow_cancel_ready_pickup = models.BooleanField(default=False)

    pickup_code_expiry_minutes = models.PositiveIntegerField(default=180)
    enable_scheduled_pickup = models.BooleanField(default=False)
    pickup_slot_duration_minutes = models.PositiveIntegerField(default=30)
    max_orders_per_slot = models.PositiveIntegerField(default=10)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Parcel Settings'
        verbose_name_plural = 'Parcel Settings'

    @classmethod
    def get_for_restaurant(cls, restaurant):
        obj, created = cls.objects.get_or_create(
            restaurant=restaurant,
            defaults={
                'accepted_payment_methods': ['CASH', 'UPI', 'CREDIT_CARD', 'DEBIT_CARD', 'ONLINE'],
            },
        )
        if not obj.accepted_payment_methods:
            obj.accepted_payment_methods = ['CASH', 'UPI', 'CREDIT_CARD', 'DEBIT_CARD', 'ONLINE']
            obj.save(update_fields=['accepted_payment_methods'])
        return obj

    def calculate_packaging_charge(self, total_item_qty):
        if self.packaging_charge_mode == self.PackagingChargeMode.FREE or self.packaging_fee <= Decimal('0.00'):
            return Decimal('0.00')
        if self.packaging_charge_mode == self.PackagingChargeMode.PER_ITEM:
            return round(self.packaging_fee * max(0, int(total_item_qty)), 2)
        return round(self.packaging_fee, 2)

    def __str__(self):
        return f"Parcel Settings • {self.restaurant.name}"


class ParcelQRConfiguration(models.Model):
    """Unique, unpredictable per-restaurant Parcel QR configuration supporting revocation & scan analytics."""

    restaurant = models.OneToOneField(
        Restaurant,
        on_delete=models.CASCADE,
        related_name='parcel_qr',
    )
    token = models.CharField(max_length=64, unique=True, db_index=True, editable=False)
    is_active = models.BooleanField(default=True, db_index=True)
    total_scans = models.PositiveIntegerField(default=0)
    last_scanned_at = models.DateTimeField(null=True, blank=True)
    regenerated_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='created_parcel_qrs')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Parcel QR Configuration'
        verbose_name_plural = 'Parcel QR Configurations'

    def save(self, *args, **kwargs):
        if not self.token:
            self.token = secrets.token_urlsafe(24)
        super().save(*args, **kwargs)

    @classmethod
    def get_or_create_for_restaurant(cls, restaurant, user=None):
        obj = cls.objects.filter(restaurant=restaurant).first()
        if not obj:
            obj = cls.objects.create(restaurant=restaurant, created_by=user)
        return obj

    def regenerate_token(self, actor=None):
        if self.token:
            ParcelQRRevokedToken.objects.get_or_create(
                token_hash=_hash_token(self.token),
                defaults={'restaurant': self.restaurant, 'revoked_by': actor},
            )
        self.token = secrets.token_urlsafe(24)
        self.regenerated_at = timezone.now()
        self.save(update_fields=['token', 'regenerated_at', 'updated_at'])
        return self.token

    def get_public_path(self):
        return f"/parcel/{self.token}/"

    def get_public_url(self, host=None):
        from superadmin.models import RestaurantConfig
        config = RestaurantConfig.get_config(self.restaurant)
        base = (host or config.qr_domain or 'http://127.0.0.1:8000').rstrip('/')
        if not base.startswith('http://') and not base.startswith('https://'):
            base = f"https://{base}" if not any(c.isdigit() for c in base[:5]) else f"http://{base}"
        return f"{base}{self.get_public_path()}"

    def __str__(self):
        return f"Parcel QR ({self.restaurant.name} • {'Active' if self.is_active else 'Inactive'})"


class ParcelQRRevokedToken(models.Model):
    """Stores SHA-256 hashes of regenerated/revoked Parcel QR tokens so old QR scans are explicitly rejected."""
    restaurant = models.ForeignKey(Restaurant, on_delete=models.CASCADE, related_name='revoked_parcel_tokens')
    token_hash = models.CharField(max_length=64, unique=True, db_index=True)
    revoked_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    revoked_at = models.DateTimeField(auto_now_add=True)


class ParcelQRScanLog(models.Model):
    qr_config = models.ForeignKey(ParcelQRConfiguration, on_delete=models.CASCADE, related_name='scan_logs')
    restaurant = models.ForeignKey(Restaurant, on_delete=models.CASCADE, related_name='parcel_qr_scans')
    session_key = models.CharField(max_length=64, blank=True, default='')
    user_agent = models.CharField(max_length=200, blank=True, default='')
    scanned_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-scanned_at']


class ParcelCartSession(models.Model):
    """Restaurant-scoped parcel shopping cart completely isolated from table CustomerSession."""
    cart_token = models.CharField(max_length=64, unique=True, db_index=True, editable=False)
    restaurant = models.ForeignKey(Restaurant, on_delete=models.CASCADE, related_name='parcel_carts')
    qr_config = models.ForeignKey(ParcelQRConfiguration, on_delete=models.SET_NULL, null=True, blank=True, related_name='carts')
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def save(self, *args, **kwargs):
        if not self.cart_token:
            self.cart_token = secrets.token_urlsafe(24)
        super().save(*args, **kwargs)


class ParcelCartItem(models.Model):
    cart = models.ForeignKey(ParcelCartSession, on_delete=models.CASCADE, related_name='items')
    menu_item = models.ForeignKey(MenuItem, on_delete=models.CASCADE, null=True, blank=True)
    combo = models.ForeignKey('menu.FoodCombo', on_delete=models.CASCADE, null=True, blank=True)
    size_option_id = models.PositiveIntegerField(null=True, blank=True)
    size_name = models.CharField(max_length=80, blank=True, default='')
    addon_option_ids = models.JSONField(default=list, blank=True)
    special_instructions = models.CharField(max_length=255, blank=True, default='')
    quantity = models.PositiveIntegerField(default=1)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['created_at', 'id']


class PickupSlot(models.Model):
    """Optional scheduled pickup slots enforcing atomic capacity limits."""
    restaurant = models.ForeignKey(Restaurant, on_delete=models.CASCADE, related_name='parcel_pickup_slots')
    slot_date = models.DateField(db_index=True)
    start_time = models.TimeField()
    end_time = models.TimeField()
    max_orders = models.PositiveIntegerField(default=10)
    booked_count = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ['slot_date', 'start_time']
        constraints = [
            models.UniqueConstraint(fields=['restaurant', 'slot_date', 'start_time'], name='unique_parcel_slot_per_rest')
        ]

    @property
    def remaining_capacity(self):
        return max(0, self.max_orders - self.booked_count)

    def __str__(self):
        return f"{self.slot_date} {self.start_time.strftime('%H:%M')}-{self.end_time.strftime('%H:%M')} ({self.booked_count}/{self.max_orders})"


class PackagingItem(models.Model):
    """Per-restaurant packaging consumables inventory (containers, lids, bags, stickers, cutlery)."""

    class Unit(models.TextChoices):
        PCS = 'pcs', 'Pieces (pcs)'
        PACK = 'pack', 'Packs (pack)'
        ROLL = 'roll', 'Rolls (roll)'
        BOX = 'box', 'Boxes (box)'

    restaurant = models.ForeignKey(Restaurant, on_delete=models.CASCADE, related_name='packaging_items')
    name = models.CharField(max_length=120)
    sku = models.CharField(max_length=40)
    unit = models.CharField(max_length=12, choices=Unit.choices, default=Unit.PCS)
    available_quantity = models.PositiveIntegerField(default=0)
    minimum_stock = models.PositiveIntegerField(default=20)
    purchase_cost = models.DecimalField(max_digits=8, decimal_places=2, default=Decimal('0.00'))
    customer_charge = models.DecimalField(max_digits=8, decimal_places=2, default=Decimal('0.00'))
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name']
        constraints = [
            models.UniqueConstraint(fields=['restaurant', 'sku'], name='unique_packaging_sku_per_restaurant')
        ]

    @property
    def is_low_stock(self):
        return self.available_quantity <= self.minimum_stock

    def __str__(self):
        return f"{self.name} ({self.sku}) - {self.available_quantity} {self.unit}"


class PackagingUsage(models.Model):
    """Idempotent audit log of packaging stock deducted per parcel order, preserving cost/charge snapshots."""
    restaurant = models.ForeignKey(Restaurant, on_delete=models.CASCADE, related_name='packaging_usages')
    order = models.ForeignKey('orders.Order', on_delete=models.CASCADE, related_name='packaging_usages')
    packaging_item = models.ForeignKey(PackagingItem, on_delete=models.PROTECT, related_name='usages')
    quantity_used = models.PositiveIntegerField(default=1)
    unit_cost_snapshot = models.DecimalField(max_digits=8, decimal_places=2, default=Decimal('0.00'))
    unit_charge_snapshot = models.DecimalField(max_digits=8, decimal_places=2, default=Decimal('0.00'))
    deduction_idempotency_key = models.CharField(max_length=96, unique=True)
    recorded_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    deducted_at = models.DateTimeField(auto_now_add=True)
    restored_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-deducted_at']


class ParcelPackingSession(models.Model):
    """Checklist verification and seal workflow before marking a parcel order PACKED / READY_FOR_PICKUP."""
    restaurant = models.ForeignKey(Restaurant, on_delete=models.CASCADE, related_name='parcel_packing_sessions')
    order = models.OneToOneField('orders.Order', on_delete=models.CASCADE, related_name='packing_session')
    assigned_packer = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='assigned_packings')
    packed_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='completed_packings')

    items_verified = models.BooleanField(default=False)
    quantities_verified = models.BooleanField(default=False)
    customizations_verified = models.BooleanField(default=False)
    sauces_verified = models.BooleanField(default=False)
    containers_verified = models.BooleanField(default=False)
    accessories_added = models.BooleanField(default=False)
    instructions_verified = models.BooleanField(default=False)
    seal_applied = models.BooleanField(default=False)
    final_inspection_passed = models.BooleanField(default=False)

    package_count = models.PositiveIntegerField(default=1)
    notes = models.TextField(blank=True, default='')
    override_reason = models.CharField(max_length=255, blank=True, default='')
    label_printed_at = models.DateTimeField(null=True, blank=True)
    packing_started_at = models.DateTimeField(null=True, blank=True)
    packed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    @property
    def required_checks_complete(self):
        return all([
            self.items_verified,
            self.quantities_verified,
            self.containers_verified,
            self.seal_applied,
            self.final_inspection_passed,
        ])


class ParcelPickupVerification(models.Model):
    """Single-use, expiry-enforced, rate-limited pickup code verification for Parcel orders."""
    restaurant = models.ForeignKey(Restaurant, on_delete=models.CASCADE, related_name='parcel_pickups')
    order = models.OneToOneField('orders.Order', on_delete=models.CASCADE, related_name='pickup_verification')
    code_hash = models.CharField(max_length=64, db_index=True)
    encrypted_code = models.TextField(blank=True, default='')
    expires_at = models.DateTimeField()
    is_used = models.BooleanField(default=False, db_index=True)
    used_at = models.DateTimeField(null=True, blank=True)

    failed_attempts = models.PositiveIntegerField(default=0)
    last_attempt_at = models.DateTimeField(null=True, blank=True)

    verified_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='verified_pickups')
    handed_over_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='handed_over_pickups')
    handed_over_at = models.DateTimeField(null=True, blank=True)
    override_reason = models.CharField(max_length=255, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)

    @classmethod
    def hash_code(cls, raw_code):
        clean = str(raw_code or '').strip().upper()
        secret = (getattr(settings, 'SECRET_KEY', 'growwpark') or 'growwpark').encode('utf-8')
        return hmac.new(secret, clean.encode('utf-8'), hashlib.sha256).hexdigest()

    @classmethod
    def generate_for_order(cls, order, expiry_minutes=180):
        alphabet = '23456789ABCDEFGHJKLMNPQRSTUVWXYZ'
        code = ''.join(secrets.choice(alphabet) for _ in range(8))
        formatted = f"{code[:4]}-{code[4:]}"
        expires = timezone.now() + timezone.timedelta(minutes=max(15, int(expiry_minutes or 180)))
        existing = cls.objects.filter(order=order).first()
        if existing and not existing.is_used:
            existing.code_hash = cls.hash_code(formatted)
            existing.encrypted_code = _encrypt_pickup_code(formatted)
            existing.expires_at = expires
            existing.save(update_fields=['code_hash', 'encrypted_code', 'expires_at'])
            return existing, formatted
        obj = cls.objects.create(
            restaurant=order.restaurant,
            order=order,
            code_hash=cls.hash_code(formatted),
            encrypted_code=_encrypt_pickup_code(formatted),
            expires_at=expires,
        )
        return obj, formatted

    def get_customer_code(self):
        return _decrypt_pickup_code(self.encrypted_code)


class DeliveryAssignment(models.Model):
    """Tracks assignment, OTP handover verification, failed attempts, and return workflow for Home Delivery orders."""
    class Status(models.TextChoices):
        ASSIGNED = 'ASSIGNED', 'Assigned to Delivery Partner'
        COLLECTED = 'COLLECTED', 'Collected from Restaurant'
        OUT_FOR_DELIVERY = 'OUT_FOR_DELIVERY', 'Out for Delivery'
        ARRIVED = 'ARRIVED', 'Arrived at Customer Location'
        DELIVERED = 'DELIVERED', 'Delivered to Customer'
        FAILED = 'FAILED', 'Delivery Attempt Failed'
        RETURNED = 'RETURNED', 'Returned to Restaurant'

    restaurant = models.ForeignKey(Restaurant, on_delete=models.CASCADE, related_name='delivery_assignments')
    order = models.OneToOneField('orders.Order', on_delete=models.CASCADE, related_name='delivery_assignment')
    delivery_person = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='delivery_assignments')
    assigned_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='assigned_deliveries')
    status = models.CharField(max_length=25, choices=Status.choices, default=Status.ASSIGNED, db_index=True)

    delivery_otp_hash = models.CharField(max_length=64, blank=True, default='')
    delivery_otp_encrypted = models.TextField(blank=True, default='')
    otp_verified_at = models.DateTimeField(null=True, blank=True)
    failed_attempts = models.PositiveIntegerField(default=0)

    failure_reason = models.CharField(max_length=255, blank=True, default='')
    return_reason = models.CharField(max_length=255, blank=True, default='')
    proof_notes = models.TextField(blank=True, default='')

    assigned_at = models.DateTimeField(null=True, blank=True)
    collected_at = models.DateTimeField(null=True, blank=True)
    dispatched_at = models.DateTimeField(null=True, blank=True)
    delivered_at = models.DateTimeField(null=True, blank=True)
    failed_at = models.DateTimeField(null=True, blank=True)
    returned_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']

    def generate_otp(self):
        code = ''.join(secrets.choice('0123456789') for _ in range(4))
        self.delivery_otp_hash = ParcelPickupVerification.hash_code(code)
        self.delivery_otp_encrypted = _encrypt_pickup_code(code)
        self.save(update_fields=['delivery_otp_hash', 'delivery_otp_encrypted', 'updated_at'])
        return code

    def get_customer_otp(self):
        return _decrypt_pickup_code(self.delivery_otp_encrypted)

    def verify_otp(self, raw_code):
        clean = str(raw_code or '').strip()
        if not self.delivery_otp_hash:
            return True
        return hmac.compare_digest(self.delivery_otp_hash, ParcelPickupVerification.hash_code(clean))


class DeliveryStatusHistory(models.Model):
    assignment = models.ForeignKey(DeliveryAssignment, on_delete=models.CASCADE, related_name='history')
    from_status = models.CharField(max_length=25, blank=True, default='')
    to_status = models.CharField(max_length=25)
    changed_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    notes = models.CharField(max_length=255, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at']
