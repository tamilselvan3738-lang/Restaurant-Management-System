from decimal import Decimal
from django.db import models
from django.utils import timezone
from accounts.models import User
from menu.models import MenuItem
from tables.models import DiningTable

class Order(models.Model):
    class OrderType(models.TextChoices):
        DINE_IN = 'DINE_IN', 'Dine-In'
        TAKEAWAY = 'TAKEAWAY', 'Takeaway'
        DELIVERY = 'DELIVERY', 'Delivery'
        PARCEL_PICKUP = 'PARCEL_PICKUP', 'Parcel Pickup'

    class Status(models.TextChoices):
        PENDING = 'PENDING', 'Pending'
        PLACED = 'PLACED', 'Order Placed'
        ORDER_PLACED = 'ORDER_PLACED', 'Order Placed'
        CONFIRMED = 'CONFIRMED', 'Confirmed'
        RECEIVED = 'RECEIVED', 'Received by Kitchen'
        RECEIVED_BY_KITCHEN = 'RECEIVED_BY_KITCHEN', 'Received by Kitchen'
        ACCEPTED = 'ACCEPTED', 'Accepted by Chef'
        PREPARING = 'PREPARING', 'Cooking Started'
        PARTIALLY_READY = 'PARTIALLY_READY', 'Partially Ready'
        READY = 'READY', 'Food Ready'
        READY_FOR_PACKING = 'READY_FOR_PACKING', 'Ready for Packing'
        PACKING = 'PACKING', 'Packing in Progress'
        PACKED = 'PACKED', 'Parcel Packed'
        PICKUP_ACCEPTED = 'PICKUP_ACCEPTED', 'Waiter Pickup Accepted'
        COLLECTED = 'COLLECTED', 'Collected from Kitchen'
        OUT_FOR_SERVING = 'OUT_FOR_SERVING', 'Out for Serving'
        PARTIALLY_SERVED = 'PARTIALLY_SERVED', 'Partially Served'
        SERVED = 'SERVED', 'Served'
        READY_FOR_PICKUP = 'READY_FOR_PICKUP', 'Ready for Pickup'
        PICKUP_VERIFICATION = 'PICKUP_VERIFICATION', 'Pickup Verification'
        HANDED_OVER = 'HANDED_OVER', 'Handed Over'
        READY_FOR_DELIVERY = 'READY_FOR_DELIVERY', 'Ready for Delivery'
        ASSIGNED_TO_DELIVERY = 'ASSIGNED_TO_DELIVERY', 'Assigned to Delivery'
        OUT_FOR_DELIVERY = 'OUT_FOR_DELIVERY', 'Out for Delivery'
        DELIVERED = 'DELIVERED', 'Delivered'
        DELIVERY_FAILED = 'DELIVERY_FAILED', 'Delivery Failed'
        RETURNED = 'RETURNED', 'Returned to Restaurant'
        COMPLETED = 'COMPLETED', 'Completed & Paid'
        CANCELLED = 'CANCELLED', 'Cancelled'
        REJECTED = 'REJECTED', 'Rejected'
        # Backwards compatibility
        ACTIVE = 'ACTIVE', 'Active'
        IN_KITCHEN = 'IN_KITCHEN', 'Cooking in Kitchen'

    order_number = models.CharField(max_length=30, unique=True, editable=False)
    restaurant = models.ForeignKey(
        'accounts.Restaurant',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='orders',
        help_text="Restaurant tenant this order belongs to"
    )
    order_type = models.CharField(max_length=20, choices=OrderType.choices, default=OrderType.DINE_IN)
    table = models.ForeignKey(DiningTable, on_delete=models.SET_NULL, null=True, blank=True, related_name='orders')
    session = models.ForeignKey('tables.CustomerSession', on_delete=models.SET_NULL, null=True, blank=True, related_name='orders')
    server = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='orders_taken')
    customer_name = models.CharField(max_length=100, default='Guest')
    customer_phone = models.CharField(max_length=20, blank=True)
    customer_email = models.EmailField(blank=True, default='')
    status = models.CharField(max_length=25, choices=Status.choices, default=Status.PENDING)
    special_instructions = models.TextField(blank=True)
    idempotency_key = models.CharField(max_length=64, blank=True, null=True, unique=True)
    subtotal_amount = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('0.00'))
    tax_amount = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('0.00'))
    service_charge_amount = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('0.00'))
    packaging_charge_amount = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('0.00'))
    delivery_fee_amount = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('0.00'))
    discount_amount = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('0.00'))
    total_amount = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('0.00'))
    delivery_address = models.TextField(blank=True, default='')
    delivery_landmark = models.CharField(max_length=255, blank=True, default='')
    delivery_pincode = models.CharField(max_length=20, blank=True, default='')
    delivery_latitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    delivery_longitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    delivery_distance_km = models.DecimalField(max_digits=6, decimal_places=2, null=True, blank=True)
    qr_source = models.CharField(max_length=30, blank=True, default='')
    customer_tracking_token = models.CharField(max_length=64, unique=True, null=True, blank=True, db_index=True)
    scheduled_pickup_slot = models.ForeignKey('parcel.PickupSlot', on_delete=models.SET_NULL, null=True, blank=True, related_name='orders')
    has_unseen_extra = models.BooleanField(default=False, help_text="True if extra items were added and not yet viewed by staff/admin")
    has_unseen_cancellation = models.BooleanField(default=False, help_text="True if order or item was cancelled and not yet viewed by staff/admin")
    
    # Kitchen Staff Exclusive Assignment & Preparation Lifecycle
    accepted_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='accepted_orders',
        help_text="Kitchen Staff employee who exclusively accepted and owns this order."
    )
    accepted_at = models.DateTimeField(null=True, blank=True, help_text="Timestamp when order was accepted by kitchen staff")
    received_at = models.DateTimeField(null=True, blank=True, help_text="Timestamp when kitchen received the order")
    cooking_started_at = models.DateTimeField(null=True, blank=True, help_text="Timestamp when cooking/preparation began")
    partially_ready_at = models.DateTimeField(null=True, blank=True, help_text="Timestamp when first item became ready while others were cooking")
    ready_at = models.DateTimeField(null=True, blank=True, help_text="Timestamp when food was marked Cook Complete - Ready")
    pickup_accepted_at = models.DateTimeField(null=True, blank=True, help_text="Timestamp when waiter accepted pickup task")
    collected_at = models.DateTimeField(null=True, blank=True, help_text="Timestamp when food was collected from kitchen pass")
    out_for_serving_at = models.DateTimeField(null=True, blank=True, help_text="Timestamp when waiter walked out for serving")
    served_at = models.DateTimeField(null=True, blank=True, help_text="Timestamp when food was physically served to customer")
    ready_for_packing_at = models.DateTimeField(null=True, blank=True)
    packing_started_at = models.DateTimeField(null=True, blank=True)
    packed_at = models.DateTimeField(null=True, blank=True)
    ready_for_pickup_at = models.DateTimeField(null=True, blank=True)
    handed_over_at = models.DateTimeField(null=True, blank=True)
    out_for_delivery_at = models.DateTimeField(null=True, blank=True)
    delivered_at = models.DateTimeField(null=True, blank=True)

    # Waiter Serving Assignment & Preparation Estimation
    assigned_waiter = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='assigned_serving_orders',
        help_text="Waiter currently assigned to pick up and serve this order"
    )
    estimated_prep_minutes = models.PositiveIntegerField(default=15, help_text="Estimated preparation duration in minutes")
    expected_ready_at = models.DateTimeField(null=True, blank=True, help_text="Calculated approximate kitchen ready timestamp")
    is_preparation_delayed = models.BooleanField(default=False, help_text="True if kitchen preparation exceeded estimated time or chef reported delay")
    delay_reason = models.CharField(max_length=255, blank=True, default='')
    delay_reported_at = models.DateTimeField(null=True, blank=True)

    cancelled_at = models.DateTimeField(null=True, blank=True)
    cancellation_reason = models.TextField(blank=True)
    cancellation_requested_by = models.CharField(max_length=100, blank=True)
    rejected_at = models.DateTimeField(null=True, blank=True)
    rejection_reason = models.CharField(max_length=255, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']

    def save(self, *args, **kwargs):
        if not self.order_number:
            date_str = timezone.now().strftime('%Y%m%d')
            prefix = f"ORD-{date_str}-"
            last_order = Order.objects.filter(order_number__startswith=prefix).order_by('-order_number').first()
            if last_order:
                try:
                    last_seq = int(last_order.order_number.split('-')[-1])
                    next_seq = last_seq + 1
                except (ValueError, IndexError):
                    next_seq = Order.objects.filter(created_at__date=timezone.now().date()).count() + 1
            else:
                next_seq = 1

            candidate = f"{prefix}{next_seq:04d}"
            while Order.objects.filter(order_number=candidate).exists():
                next_seq += 1
                candidate = f"{prefix}{next_seq:04d}"
            self.order_number = candidate
        if not self.restaurant:
            if self.table and hasattr(self.table, 'restaurant') and self.table.restaurant:
                self.restaurant = self.table.restaurant
            elif self.session and hasattr(self.session, 'restaurant') and self.session.restaurant:
                self.restaurant = self.session.restaurant
            elif self.server and hasattr(self.server, 'restaurant') and self.server.restaurant:
                self.restaurant = self.server.restaurant
        if self.order_type in [self.OrderType.PARCEL_PICKUP, self.OrderType.DELIVERY] and not self.customer_tracking_token:
            import secrets
            self.customer_tracking_token = secrets.token_urlsafe(24)
        super().save(*args, **kwargs)

    @property
    def is_parcel(self):
        return self.order_type == self.OrderType.PARCEL_PICKUP

    @property
    def is_delivery(self):
        return self.order_type == self.OrderType.DELIVERY

    @property
    def is_off_premise(self):
        return self.order_type in [self.OrderType.PARCEL_PICKUP, self.OrderType.DELIVERY, self.OrderType.TAKEAWAY]

    @property
    def fulfilment_type(self):
        return self.order_type

    def __str__(self):
        session_info = f" • {self.session.session_name}" if self.session else ""
        return f"{self.order_number}{session_info} ({self.get_order_type_display()} - {self.get_status_display()})"

    @property
    def subtotal(self):
        items_sum = sum(item.total_price for item in self.items.exclude(status='CANCELLED'))
        return items_sum if items_sum > Decimal('0.00') else (Decimal('0.00') if self.status == self.Status.CANCELLED else self.subtotal_amount)

    @property
    def total_items(self):
        return sum(item.quantity for item in self.items.exclude(status='CANCELLED'))

    @property
    def active_items(self):
        return self.items.exclude(status='CANCELLED')

    @property
    def cancelled_items(self):
        return self.items.filter(status='CANCELLED')

    @property
    def cancellation_requested_items(self):
        return self.items.filter(status='CANCELLATION_REQUESTED')

    @property
    def has_cancellations(self):
        return self.items.filter(status='CANCELLED').exists()

    @property
    def has_cancellation_requests(self):
        return self.items.filter(status='CANCELLATION_REQUESTED').exists()

    @property
    def has_extra_items(self):
        return any((item.extra_quantity > 0 or item.is_extra) and item.status != 'CANCELLED' for item in self.items.all())

    @property
    def extra_items(self):
        return [item for item in self.items.all() if (item.extra_quantity > 0 or item.is_extra) and item.status != 'CANCELLED']

    @property
    def total_extra_quantity(self):
        return sum(item.extra_quantity for item in self.items.all() if item.status != 'CANCELLED')

    PRE_COOKING_STATUSES = (
        'PENDING',
        'PLACED',
        'ORDER_PLACED',
        'CONFIRMED',
        'RECEIVED',
        'RECEIVED_BY_KITCHEN',
        'ACCEPTED',
    )

    @property
    def is_accepted(self):
        return self.accepted_by is not None

    @property
    def has_cooking_started(self):
        """True once Admin/Kitchen starts cooking (or any later/terminal status)."""
        if self.cooking_started_at is not None:
            return True
        if self.status not in self.PRE_COOKING_STATUSES:
            return True
        return self.items.filter(
            status__in=['COOKING', 'PREPARING', 'READY', 'COLLECTED', 'OUT_FOR_SERVING', 'SERVED']
        ).exists()

    @property
    def can_customer_cancel(self):
        """Customer cancellation is available only while cooking has not started and active items exist."""
        if self.has_cooking_started:
            return False
        return self.items.exclude(status__in=['CANCELLED', 'UNAVAILABLE']).exists()

    @property
    def is_serving_delayed(self):
        """True if food is READY / waiting pickup and has exceeded the 5-minute expected serving window."""
        if self.status in [self.Status.READY, self.Status.PICKUP_ACCEPTED, self.Status.COLLECTED, self.Status.OUT_FOR_SERVING] and self.ready_at:
            return (timezone.now() - self.ready_at).total_seconds() > 300
        return False

    @property
    def serving_delay_minutes(self):
        if self.is_serving_delayed:
            return int(((timezone.now() - self.ready_at).total_seconds() - 300) // 60) + 1
        return 0

    @property
    def serving_countdown_remaining_seconds(self):
        """Seconds remaining in 5-minute expected serving window (300 seconds total)."""
        if self.status == self.Status.READY and self.ready_at:
            elapsed = (timezone.now() - self.ready_at).total_seconds()
            return max(0, 300 - int(elapsed))
        return 0

    @property
    def accepted_by_name(self):
        if self.accepted_by:
            return self.accepted_by.get_full_name() or self.accepted_by.username
        return None

    @property
    def accepted_by_designation(self):
        if self.accepted_by:
            profile = getattr(self.accepted_by, 'kitchen_profile', None)
            if profile:
                return profile.get_designation_display()
            return self.accepted_by.get_role_display()
        return None

    @property
    def accepted_by_employee_id(self):
        if self.accepted_by:
            return self.accepted_by.employee_id or f"STAFF-{self.accepted_by.id:04d}"
        return None

    @property
    def is_delayed(self):
        if self.is_preparation_delayed:
            return True
        if self.status in [self.Status.PREPARING, self.Status.PARTIALLY_READY] and self.created_at:
            if self.expected_ready_at and timezone.now() > self.expected_ready_at:
                return True
            elapsed = (timezone.now() - (self.cooking_started_at or self.created_at)).total_seconds() / 60
            threshold = max(self.estimated_prep_minutes or 15, 15)
            return elapsed > threshold or any(it.is_delayed for it in self.items.all())
        return False

    @property
    def assigned_waiter_name(self):
        if self.assigned_waiter:
            return self.assigned_waiter.get_full_name() or self.assigned_waiter.username
        return None

    @property
    def estimated_remaining_minutes(self):
        if self.status in [self.Status.READY, self.Status.PICKUP_ACCEPTED, self.Status.COLLECTED, self.Status.OUT_FOR_SERVING, self.Status.PARTIALLY_SERVED, self.Status.SERVED, self.Status.COMPLETED, self.Status.CANCELLED, self.Status.REJECTED]:
            return 0
        if self.expected_ready_at:
            diff_sec = (self.expected_ready_at - timezone.now()).total_seconds()
            return max(0, int((diff_sec + 59) // 60))
        return self.estimated_prep_minutes or 15

    @property
    def customer_stage_index(self):
        """Maps full lifecycle status onto the 8-stage customer live timeline."""
        if self.status in [self.Status.CANCELLED, self.Status.REJECTED]:
            return -1
        stage_map = {
            self.Status.PENDING: 1,
            self.Status.PLACED: 1,
            self.Status.RECEIVED: 2,
            self.Status.ACCEPTED: 3,
            self.Status.PREPARING: 4,
            self.Status.IN_KITCHEN: 4,
            self.Status.ACTIVE: 4,
            self.Status.PARTIALLY_READY: 5,
            self.Status.READY: 5,
            self.Status.PICKUP_ACCEPTED: 6,
            self.Status.COLLECTED: 6,
            self.Status.OUT_FOR_SERVING: 7,
            self.Status.PARTIALLY_SERVED: 7,
            self.Status.SERVED: 8,
            self.Status.COMPLETED: 8,
        }
        return stage_map.get(self.status, 1)

    @property
    def badge_class(self):
        badges = {
            self.Status.PENDING: 'warning',
            self.Status.PLACED: 'warning',
            self.Status.ORDER_PLACED: 'warning',
            self.Status.CONFIRMED: 'info',
            self.Status.RECEIVED: 'info',
            self.Status.RECEIVED_BY_KITCHEN: 'info',
            self.Status.ACCEPTED: 'info',
            self.Status.PREPARING: 'primary',
            self.Status.PARTIALLY_READY: 'warning',
            self.Status.READY: 'success',
            self.Status.READY_FOR_PACKING: 'info',
            self.Status.PACKING: 'primary',
            self.Status.PACKED: 'success',
            self.Status.READY_FOR_PICKUP: 'success',
            self.Status.PICKUP_VERIFICATION: 'warning',
            self.Status.HANDED_OVER: 'success',
            self.Status.PICKUP_ACCEPTED: 'info',
            self.Status.COLLECTED: 'info',
            self.Status.OUT_FOR_SERVING: 'primary',
            self.Status.PARTIALLY_SERVED: 'warning',
            self.Status.SERVED: 'success',
            self.Status.COMPLETED: 'success',
            self.Status.CANCELLED: 'danger',
            self.Status.REJECTED: 'danger',
            self.Status.ACTIVE: 'primary',
            'IN_KITCHEN': 'primary',
        }
        return badges.get(self.status, 'primary')

    def calculate_totals(self, tax_rate=Decimal('0.0825'), service_rate=Decimal('0.05'), save=True):
        if self.status == self.Status.CANCELLED and not self.items.exclude(status__in=['CANCELLED', 'UNAVAILABLE']).exists():
            self.subtotal_amount = Decimal('0.00')
            self.tax_amount = Decimal('0.00')
            self.service_charge_amount = Decimal('0.00')
            self.packaging_charge_amount = Decimal('0.00')
            self.delivery_fee_amount = Decimal('0.00')
            self.total_amount = Decimal('0.00')
        else:
            self.subtotal_amount = sum(item.total_price for item in self.items.exclude(status__in=['CANCELLED', 'UNAVAILABLE']))
            self.tax_amount = round(self.subtotal_amount * tax_rate, 2)
            if self.is_off_premise:
                self.service_charge_amount = Decimal('0.00')
                self.total_amount = max(
                    Decimal('0.00'),
                    self.subtotal_amount + self.tax_amount + self.packaging_charge_amount + self.delivery_fee_amount - self.discount_amount
                )
            else:
                self.service_charge_amount = round(self.subtotal_amount * service_rate, 2)
                self.total_amount = max(
                    Decimal('0.00'),
                    self.subtotal_amount + self.tax_amount + self.service_charge_amount - self.discount_amount
                )
        if save and self.pk:
            self.save(update_fields=['subtotal_amount', 'tax_amount', 'service_charge_amount', 'packaging_charge_amount', 'total_amount'])
        return self.total_amount


class OrderBatch(models.Model):
    """Independent preparation and serving batch within a customer order session."""
    class BatchType(models.TextChoices):
        INITIAL = 'INITIAL', 'Initial Order Batch'
        ADDITIONAL = 'ADDITIONAL', 'Additional Order Batch'

    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name='batches')
    restaurant = models.ForeignKey(
        'accounts.Restaurant',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='order_batches'
    )
    session = models.ForeignKey(
        'tables.CustomerSession',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='order_batches'
    )
    batch_number = models.PositiveIntegerField(default=1)
    batch_type = models.CharField(max_length=20, choices=BatchType.choices, default=BatchType.INITIAL)
    status = models.CharField(max_length=25, choices=Order.Status.choices, default=Order.Status.RECEIVED)
    submitted_by_name = models.CharField(max_length=100, blank=True, default='Guest')
    special_instructions = models.TextField(blank=True, default='')

    accepted_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='accepted_batches')
    assigned_waiter = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='assigned_waiter_batches')

    received_at = models.DateTimeField(null=True, blank=True)
    accepted_at = models.DateTimeField(null=True, blank=True)
    cooking_started_at = models.DateTimeField(null=True, blank=True)
    ready_at = models.DateTimeField(null=True, blank=True)
    pickup_accepted_at = models.DateTimeField(null=True, blank=True)
    collected_at = models.DateTimeField(null=True, blank=True)
    out_for_serving_at = models.DateTimeField(null=True, blank=True)
    served_at = models.DateTimeField(null=True, blank=True)

    estimated_prep_minutes = models.PositiveIntegerField(default=15)
    expected_ready_at = models.DateTimeField(null=True, blank=True)
    is_delayed = models.BooleanField(default=False)
    delay_reason = models.CharField(max_length=255, blank=True, default='')

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['batch_number', 'created_at']
        constraints = [
            models.UniqueConstraint(fields=['order', 'batch_number'], name='unique_batch_per_order')
        ]

    def __str__(self):
        return f"{self.order.order_number} • Batch #{self.batch_number} ({self.get_status_display()})"


class OrderItem(models.Model):
    class ItemStatus(models.TextChoices):
        PENDING = 'PENDING', 'Pending'
        ACCEPTED = 'ACCEPTED', 'Accepted'
        PREPARING = 'PREPARING', 'Preparing'
        COOKING = 'COOKING', 'Cooking'
        READY = 'READY', 'Ready'
        COLLECTED = 'COLLECTED', 'Collected'
        OUT_FOR_SERVING = 'OUT_FOR_SERVING', 'Out for Serving'
        SERVED = 'SERVED', 'Served'
        CANCELLATION_REQUESTED = 'CANCELLATION_REQUESTED', 'Cancellation Requested'
        CANCELLED = 'CANCELLED', 'Cancelled'
        UNAVAILABLE = 'UNAVAILABLE', 'Unavailable'

    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name='items')
    batch = models.ForeignKey(OrderBatch, on_delete=models.SET_NULL, null=True, blank=True, related_name='items')
    batch_number = models.PositiveIntegerField(default=1)
    menu_item = models.ForeignKey(MenuItem, on_delete=models.CASCADE)
    quantity = models.PositiveIntegerField(default=1)
    initial_quantity = models.PositiveIntegerField(default=0, help_text="Quantity in initial order placement")
    extra_quantity = models.PositiveIntegerField(default=0, help_text="Quantity added as extra in subsequent additions")
    is_extra = models.BooleanField(default=False, help_text="True if this item was added as extra")
    unit_price = models.DecimalField(max_digits=8, decimal_places=2)
    size_name = models.CharField(max_length=80, blank=True, default='')
    addons_json = models.JSONField(default=list, blank=True)
    addons_unit_total = models.DecimalField(max_digits=8, decimal_places=2, default=Decimal('0.00'))
    special_notes = models.CharField(max_length=255, blank=True)
    status = models.CharField(max_length=25, choices=ItemStatus.choices, default=ItemStatus.PENDING)
    cancelled_at = models.DateTimeField(null=True, blank=True)
    cancellation_reason = models.CharField(max_length=255, blank=True)
    cancelled_by = models.CharField(max_length=100, blank=True)
    cooking_started_at = models.DateTimeField(null=True, blank=True, help_text="Time preparation began")
    accepted_at = models.DateTimeField(null=True, blank=True)
    ready_at = models.DateTimeField(null=True, blank=True, help_text="Time preparation completed")
    collected_at = models.DateTimeField(null=True, blank=True)
    out_for_serving_at = models.DateTimeField(null=True, blank=True)
    served_at = models.DateTimeField(null=True, blank=True)
    kitchen_station = models.ForeignKey('kitchen.KitchenStation', on_delete=models.SET_NULL, null=True, blank=True, related_name='order_items')
    assigned_cook = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='assigned_order_items')
    assigned_waiter = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='assigned_serving_items')
    unavailable_reason = models.CharField(max_length=255, blank=True, default='')
    combo = models.ForeignKey('menu.FoodCombo', on_delete=models.SET_NULL, null=True, blank=True, related_name='ordered_items')
    combo_name = models.CharField(max_length=150, blank=True, help_text="Snapshot of combo name when ordered")
    is_combo_component = models.BooleanField(default=False, help_text="True if this dish is part of a combo")
    is_combo_header = models.BooleanField(default=False, help_text="True if this line item represents the combo pricing header")
    added_by_member = models.ForeignKey('tables.GroupMember', on_delete=models.SET_NULL, null=True, blank=True, related_name='ordered_items')
    added_by_name = models.CharField(max_length=100, blank=True, help_text="Name of group member who ordered this item")
    ingredients_deducted = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at']

    def __str__(self):
        return f"{self.quantity}x {self.menu_item.name} for {self.order.order_number}"

    @property
    def total_price(self):
        if self.status in [self.ItemStatus.CANCELLED, self.ItemStatus.UNAVAILABLE]:
            return Decimal('0.00')
        return self.quantity * (self.unit_price + (self.addons_unit_total or Decimal('0.00')))

    @property
    def original_total_price(self):
        return self.quantity * (self.unit_price + (self.addons_unit_total or Decimal('0.00')))

    @property
    def is_cancelled(self):
        return self.status in [self.ItemStatus.CANCELLED, self.ItemStatus.UNAVAILABLE]

    @property
    def is_cancellation_requested(self):
        return self.status == self.ItemStatus.CANCELLATION_REQUESTED

    @property
    def can_cancel_direct(self):
        if self.status not in [self.ItemStatus.PENDING, self.ItemStatus.ACCEPTED]:
            return False
        return not self.order.has_cooking_started

    @property
    def can_request_cancel(self):
        return False

    @property
    def extra_total_price(self):
        if self.status == self.ItemStatus.CANCELLED:
            return Decimal('0.00')
        return self.extra_quantity * self.unit_price

    @property
    def initial_total_price(self):
        if self.status == self.ItemStatus.CANCELLED:
            return Decimal('0.00')
        return self.initial_quantity * self.unit_price

    @property
    def is_delayed(self):
        if self.status in [self.ItemStatus.COOKING, self.ItemStatus.PREPARING]:
            start = self.cooking_started_at or self.created_at
            if start:
                prep_time = getattr(self.menu_item, 'preparation_time', 20) or 20
                return (timezone.now() - start).total_seconds() / 60 > prep_time
        return False

    @property
    def elapsed_cooking_minutes(self):
        if self.cooking_started_at:
            end = self.ready_at or timezone.now()
            return int((end - self.cooking_started_at).total_seconds() // 60)
        return 0

    @property
    def badge_class(self):
        badges = {
            self.ItemStatus.PENDING: 'secondary',
            self.ItemStatus.ACCEPTED: 'info',
            self.ItemStatus.PREPARING: 'warning',
            self.ItemStatus.COOKING: 'warning',
            self.ItemStatus.READY: 'success',
            self.ItemStatus.COLLECTED: 'info',
            self.ItemStatus.OUT_FOR_SERVING: 'primary',
            self.ItemStatus.SERVED: 'success',
            self.ItemStatus.CANCELLATION_REQUESTED: 'danger',
            self.ItemStatus.CANCELLED: 'danger',
            self.ItemStatus.UNAVAILABLE: 'danger',
        }
        return badges.get(self.status, 'secondary')


class OrderCancellationLog(models.Model):
    class CancellationType(models.TextChoices):
        ITEM = 'ITEM', 'Single Item'
        ORDER = 'ORDER', 'Entire Order'

    class LogStatus(models.TextChoices):
        CANCELLED = 'CANCELLED', 'Cancelled'
        REQUESTED = 'REQUESTED', 'Requested (Pending Staff Approval)'
        REJECTED = 'REJECTED', 'Rejected by Staff'
        APPROVED = 'APPROVED', 'Approved by Staff'

    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name='cancellation_logs')
    restaurant = models.ForeignKey(
        'accounts.Restaurant',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='cancellation_logs',
        help_text="Restaurant tenant this cancellation log belongs to"
    )
    order_item = models.ForeignKey(OrderItem, on_delete=models.SET_NULL, null=True, blank=True, related_name='cancellation_logs')
    cancellation_type = models.CharField(max_length=20, choices=CancellationType.choices, default=CancellationType.ITEM)
    item_name = models.CharField(max_length=150, blank=True)
    quantity = models.PositiveIntegerField(default=1)
    amount_deducted = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('0.00'))
    reason = models.CharField(max_length=255, blank=True)
    requested_by = models.CharField(max_length=100, default='Customer')
    status = models.CharField(max_length=25, choices=LogStatus.choices, default=LogStatus.CANCELLED)
    is_seen = models.BooleanField(default=False, help_text="True if staff/admin has viewed this cancellation notification")
    reviewed_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='reviewed_cancellations')
    review_notes = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    resolved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.get_cancellation_type_display()} Cancellation for {self.order.order_number} ({self.get_status_display()})"

    def save(self, *args, **kwargs):
        if not self.restaurant and self.order and hasattr(self.order, 'restaurant') and self.order.restaurant:
            self.restaurant = self.order.restaurant
        super().save(*args, **kwargs)


class OrderStatusHistory(models.Model):
    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name='status_history')
    order_item = models.ForeignKey(OrderItem, on_delete=models.SET_NULL, null=True, blank=True, related_name='status_history')
    batch = models.ForeignKey(OrderBatch, on_delete=models.SET_NULL, null=True, blank=True, related_name='status_history')
    restaurant = models.ForeignKey('accounts.Restaurant', on_delete=models.CASCADE, null=True, blank=True, related_name='order_status_history')
    from_status = models.CharField(max_length=30)
    to_status = models.CharField(max_length=30)
    changed_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    actor_role = models.CharField(max_length=30, blank=True, default='')
    assigned_chef = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='chef_history_events')
    assigned_waiter = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='waiter_history_events')
    is_manual_override = models.BooleanField(default=False)
    reason = models.TextField(blank=True, default='')
    notes = models.TextField(blank=True)
    idempotency_key = models.CharField(max_length=96, null=True, blank=True, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def save(self, *args, **kwargs):
        if not self.restaurant and self.order and self.order.restaurant:
            self.restaurant = self.order.restaurant
        if self.changed_by and not self.actor_role:
            self.actor_role = 'SUPERADMIN' if self.changed_by.is_superuser else getattr(self.changed_by, 'role', '')
        super().save(*args, **kwargs)

    def __str__(self):
        return f"Order #{self.order_id}: {self.from_status} -> {self.to_status}"


class ServingTask(models.Model):
    """Waiter pickup and table-delivery workflow task created automatically when kitchen marks food ready."""
    class TaskStatus(models.TextChoices):
        WAITING_UNASSIGNED = 'WAITING_UNASSIGNED', 'Waiting (Unassigned Queue)'
        READY_FOR_PICKUP = 'READY_FOR_PICKUP', 'Ready for Pickup'
        PICKUP_ACCEPTED = 'PICKUP_ACCEPTED', 'Pickup Accepted'
        COLLECTED = 'COLLECTED', 'Collected from Kitchen'
        OUT_FOR_SERVING = 'OUT_FOR_SERVING', 'Out for Serving'
        SERVED = 'SERVED', 'Served'
        CANCELLED = 'CANCELLED', 'Cancelled'

    task_number = models.CharField(max_length=32, unique=True, editable=False)
    restaurant = models.ForeignKey('accounts.Restaurant', on_delete=models.CASCADE, null=True, blank=True, related_name='serving_tasks')
    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name='serving_tasks')
    batch = models.ForeignKey(OrderBatch, on_delete=models.SET_NULL, null=True, blank=True, related_name='serving_tasks')
    table = models.ForeignKey(DiningTable, on_delete=models.SET_NULL, null=True, blank=True, related_name='serving_tasks')
    session = models.ForeignKey('tables.CustomerSession', on_delete=models.SET_NULL, null=True, blank=True, related_name='serving_tasks')
    assigned_waiter = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='serving_tasks')
    status = models.CharField(max_length=25, choices=TaskStatus.choices, default=TaskStatus.READY_FOR_PICKUP)
    items_summary = models.TextField(blank=True, default='')
    ready_item_ids = models.JSONField(default=list, blank=True)

    accepted_at = models.DateTimeField(null=True, blank=True)
    collected_at = models.DateTimeField(null=True, blank=True)
    out_for_serving_at = models.DateTimeField(null=True, blank=True)
    served_at = models.DateTimeField(null=True, blank=True)
    cancelled_at = models.DateTimeField(null=True, blank=True)

    confirmed_by_waiter = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='confirmed_serving_tasks')
    confirmed_group_name = models.CharField(max_length=120, blank=True, default='')
    handover_notes = models.CharField(max_length=255, blank=True, default='')
    is_delayed = models.BooleanField(default=False)
    unassigned_alert_sent = models.BooleanField(default=False)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']

    def save(self, *args, **kwargs):
        if not self.task_number:
            date_str = timezone.now().strftime('%Y%m%d')
            prefix = f"SRV-{date_str}-"
            last = ServingTask.objects.filter(task_number__startswith=prefix).order_by('-task_number').first()
            seq = 1
            if last:
                try:
                    seq = int(last.task_number.split('-')[-1]) + 1
                except (ValueError, IndexError):
                    seq = ServingTask.objects.count() + 1
            candidate = f"{prefix}{seq:04d}"
            while ServingTask.objects.filter(task_number=candidate).exists():
                seq += 1
                candidate = f"{prefix}{seq:04d}"
            self.task_number = candidate
        if not self.restaurant and self.order and self.order.restaurant:
            self.restaurant = self.order.restaurant
        super().save(*args, **kwargs)

    @property
    def is_sla_delayed(self):
        if self.status in [self.TaskStatus.SERVED, self.TaskStatus.CANCELLED]:
            return bool(self.is_delayed)
        return (timezone.now() - self.created_at).total_seconds() > 300

    def __str__(self):
        return f"{self.task_number} ({self.order.order_number} -> {self.get_status_display()})"


class OrderNotification(models.Model):
    """Persistent, idempotent role-scoped real-time notification record for order tracking."""
    class TargetRole(models.TextChoices):
        CUSTOMER = 'CUSTOMER', 'Customer'
        CHEF = 'CHEF', 'Chef'
        KITCHEN = 'KITCHEN', 'Kitchen'
        PACKING = 'PACKING', 'Packing Staff'
        WAITER = 'WAITER', 'Waiter'
        ADMIN = 'ADMIN', 'Admin'
        CASHIER = 'CASHIER', 'Cashier'

    restaurant = models.ForeignKey('accounts.Restaurant', on_delete=models.CASCADE, null=True, blank=True, related_name='order_notifications')
    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name='notifications')
    batch = models.ForeignKey(OrderBatch, on_delete=models.SET_NULL, null=True, blank=True, related_name='notifications')
    session = models.ForeignKey('tables.CustomerSession', on_delete=models.SET_NULL, null=True, blank=True, related_name='order_notifications')
    recipient_user = models.ForeignKey(User, on_delete=models.CASCADE, null=True, blank=True, related_name='order_notifications')
    target_role = models.CharField(max_length=20, choices=TargetRole.choices, default=TargetRole.CUSTOMER)
    event_type = models.CharField(max_length=40, db_index=True)
    title = models.CharField(max_length=160)
    message = models.TextField()
    payload = models.JSONField(default=dict, blank=True)
    dedup_key = models.CharField(max_length=120, null=True, blank=True, unique=True)
    is_read = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"[{self.target_role}] {self.event_type}: {self.title}"


class ExtraFoodOrderLog(models.Model):
    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name='extra_food_logs')
    order_item = models.ForeignKey(OrderItem, on_delete=models.SET_NULL, null=True, blank=True, related_name='extra_food_logs')
    table = models.ForeignKey('tables.DiningTable', on_delete=models.SET_NULL, null=True, blank=True, related_name='extra_food_logs')
    table_name = models.CharField(max_length=50, blank=True, help_text="Table identifier (e.g. T-01)")
    session_name = models.CharField(max_length=100, blank=True)
    item_name = models.CharField(max_length=150)
    quantity = models.PositiveIntegerField(default=1)
    unit_price = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('0.00'))
    total_price = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('0.00'))
    added_by_name = models.CharField(max_length=100, default='Customer')
    special_notes = models.CharField(max_length=255, blank=True)
    is_seen = models.BooleanField(default=False, help_text="True if staff/admin has viewed this extra food notification")
    seen_at = models.DateTimeField(null=True, blank=True)
    seen_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='seen_extra_foods')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"Extra {self.quantity}x {self.item_name} for Table {self.table_name or 'N/A'}"

