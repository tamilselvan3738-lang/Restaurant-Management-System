from decimal import Decimal
from django.db import models
from django.utils import timezone
from accounts.models import User

class RestaurantConfig(models.Model):
    restaurant = models.OneToOneField(
        'accounts.Restaurant',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='config',
        help_text="The restaurant tenant this configuration applies to"
    )
    restaurant_name = models.CharField(max_length=150, default='The Grand Bistro')
    tagline = models.CharField(max_length=255, default='Fine Dining & Artisan Kitchen', blank=True)
    description = models.TextField(blank=True, default='', help_text="About the restaurant shown on QR menus")
    phone = models.CharField(max_length=50, default='+1 (555) 019-2834')
    email = models.EmailField(default='contact@grandbistro.com')
    address = models.TextField(default='123 Gourmet Boulevard, Food District')
    currency = models.CharField(max_length=5, default='$')
    tax_rate = models.DecimalField(max_digits=5, decimal_places=4, default=Decimal('0.0825'))
    service_charge_rate = models.DecimalField(max_digits=5, decimal_places=4, default=Decimal('0.05'))

    # Operational Status, Hours & Holidays
    is_open = models.BooleanField(default=True, help_text="Is the restaurant currently open for business?")
    opening_time = models.TimeField(default='09:00:00')
    closing_time = models.TimeField(default='23:00:00')
    enforce_operating_hours = models.BooleanField(default=False, help_text="Enforce business hours on new customer orders")
    holidays_json = models.JSONField(default=list, blank=True, help_text="List of YYYY-MM-DD holiday closure dates")
    closed_weekdays = models.JSONField(default=list, blank=True, help_text="Weekday numbers (0=Mon..6=Sun) when closed")
    maintenance_mode = models.BooleanField(default=False, help_text="Put system into maintenance mode.")
    status_message = models.CharField(max_length=255, blank=True, default='Now Serving Lunch & Dinner')

    # Fulfilment Availability & Capacity Buffers
    dine_in_enabled = models.BooleanField(default=True, help_text="Enable Dine-In Table QR ordering")
    takeaway_enabled = models.BooleanField(default=True, help_text="Enable Parcel / Takeaway Pickup ordering")
    delivery_enabled = models.BooleanField(default=True, help_text="Enable Parcel Delivery ordering")
    default_prep_buffer_minutes = models.PositiveIntegerField(default=5, help_text="Extra preparation buffer minutes")
    max_active_kitchen_orders = models.PositiveIntegerField(default=40, help_text="Max concurrent active kitchen orders")

    # Delivery Configuration
    delivery_fee = models.DecimalField(max_digits=8, decimal_places=2, default=Decimal('30.00'))
    delivery_free_above = models.DecimalField(max_digits=8, decimal_places=2, default=Decimal('500.00'))
    delivery_min_order = models.DecimalField(max_digits=8, decimal_places=2, default=Decimal('100.00'))
    delivery_radius_km = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal('8.00'))
    delivery_eta_minutes = models.PositiveIntegerField(default=35)
    require_delivery_otp = models.BooleanField(default=True)

    # Payments & Notifications
    accepted_payment_methods = models.JSONField(default=list, blank=True, help_text="Enabled payment methods e.g. ['CASH', 'UPI', 'CARD', 'ONLINE']")
    notification_email_enabled = models.BooleanField(default=True)
    notification_sms_enabled = models.BooleanField(default=True)

    # Location & Smart Table QR Security (Phase 7)
    location_verification_enabled = models.BooleanField(default=False, help_text="Require geofence location verification for Table QR access")
    latitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    longitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    geofence_radius_meters = models.PositiveIntegerField(default=80)
    max_gps_accuracy_meters = models.PositiveIntegerField(default=100)
    uncertainty_margin_meters = models.PositiveIntegerField(default=25, help_text="Boundary uncertainty buffer in meters")
    location_verification_timeout_seconds = models.PositiveIntegerField(default=12, help_text="Browser GPS timeout in seconds")
    location_freshness_seconds = models.PositiveIntegerField(default=120, help_text="Maximum age of GPS reading in seconds")
    qr_auth_expiry_minutes = models.PositiveIntegerField(default=120)
    max_verification_attempts = models.PositiveIntegerField(default=5)
    require_fresh_location_on_order = models.BooleanField(default=False, help_text="Require fresh GPS check before order submission")
    allow_staff_assisted_verification = models.BooleanField(default=True)
    allow_nfc_verification = models.BooleanField(default=False)

    # Life-long Permanent Domain for Table QR Codes
    qr_domain = models.CharField(
        max_length=255,
        blank=True,
        default='',
        help_text="Permanent public domain or base URL for table QR codes (e.g. https://growwpark.com or http://192.168.0.4:8000). Table QR stands will encode this URL permanently."
    )

    def is_currently_open(self, now=None):
        """Returns (bool, reason_str) checking manual pause, maintenance, holidays, weekdays, and business hours."""
        if self.maintenance_mode:
            return False, "Restaurant system is temporarily in maintenance mode."
        if not self.is_open:
            return False, self.status_message or "Restaurant is currently closed for ordering."
        now = now or timezone.localtime()
        today_str = now.date().isoformat()
        if isinstance(self.holidays_json, list) and today_str in self.holidays_json:
            return False, "Restaurant is closed today for a scheduled holiday."
        if isinstance(self.closed_weekdays, list) and now.weekday() in self.closed_weekdays:
            return False, "Restaurant is closed on this day of the week."
        if self.enforce_operating_hours and self.opening_time and self.closing_time:
            cur_t = now.time()
            if self.opening_time <= self.closing_time:
                if not (self.opening_time <= cur_t <= self.closing_time):
                    return False, f"Ordering is open between {self.opening_time.strftime('%I:%M %p')} and {self.closing_time.strftime('%I:%M %p')}."
            else:
                if not (cur_t >= self.opening_time or cur_t <= self.closing_time):
                    return False, f"Ordering is open between {self.opening_time.strftime('%I:%M %p')} and {self.closing_time.strftime('%I:%M %p')}."
        return True, ""

    def calculate_delivery_charge(self, subtotal):
        from decimal import Decimal as D
        sub = D(str(subtotal or '0.00'))
        if self.delivery_free_above and self.delivery_free_above > D('0.00') and sub >= self.delivery_free_above:
            return D('0.00')
        return self.delivery_fee or D('0.00')

    class Meta:
        verbose_name = 'Restaurant Configuration'
        verbose_name_plural = 'Restaurant Configurations'

    @classmethod
    def get_config(cls, restaurant=None):
        if restaurant:
            config = cls.objects.filter(restaurant=restaurant).first()
            if not config:
                base = cls.objects.filter(id=1).first()
                config = cls.objects.create(
                    restaurant=restaurant,
                    restaurant_name=restaurant.name,
                    phone=restaurant.phone or (base.phone if base else '+1 (555) 019-2834'),
                    email=restaurant.email or (base.email if base else 'contact@restaurant.com'),
                    address=restaurant.address or (base.address if base else ''),
                    currency=base.currency if base else '$',
                    tax_rate=base.tax_rate if base else Decimal('0.0825'),
                    service_charge_rate=base.service_charge_rate if base else Decimal('0.05'),
                    qr_domain=base.qr_domain if base else '',
                )
            return config
        config, _ = cls.objects.get_or_create(id=1)
        return config

    def __str__(self):
        return f"{self.restaurant_name} ({'Open' if self.is_open else 'Closed'})"


class AdminReport(models.Model):
    class ReportType(models.TextChoices):
        INCIDENT = 'INCIDENT', 'Kitchen / Dining Incident'
        EQUIPMENT = 'EQUIPMENT', 'Equipment / POS Hardware Issue'
        STAFF = 'STAFF', 'Staff / Personnel Matter'
        INVENTORY = 'INVENTORY', 'Supply / Inventory Discrepancy'
        FINANCIAL = 'FINANCIAL', 'Billing & Cash Discrepancy'
        GENERAL = 'GENERAL', 'General Report / Observation'

    class Priority(models.TextChoices):
        LOW = 'LOW', 'Low'
        MEDIUM = 'MEDIUM', 'Medium'
        HIGH = 'HIGH', 'High'
        CRITICAL = 'CRITICAL', 'Critical / Urgent'

    class Status(models.TextChoices):
        PENDING = 'PENDING', 'Pending Review'
        IN_REVIEW = 'IN_REVIEW', 'Under Review'
        RESOLVED = 'RESOLVED', 'Resolved'
        DISMISSED = 'DISMISSED', 'Dismissed'

    report_id = models.CharField(max_length=30, unique=True, editable=False)
    submitted_by = models.ForeignKey(User, on_delete=models.CASCADE, related_name='submitted_reports')
    restaurant = models.ForeignKey(
        'accounts.Restaurant',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='admin_reports',
    )
    report_type = models.CharField(max_length=30, choices=ReportType.choices, default=ReportType.GENERAL)
    title = models.CharField(max_length=200)
    description = models.TextField()
    priority = models.CharField(max_length=20, choices=Priority.choices, default=Priority.MEDIUM)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING)
    
    # Super Admin feedback & resolution
    super_admin_notes = models.TextField(blank=True, help_text="Notes/remarks from the Super Admin.")
    reviewed_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='reviewed_reports')
    
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    resolved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']

    def save(self, *args, **kwargs):
        if not self.report_id:
            count = AdminReport.objects.count() + 1
            date_str = timezone.now().strftime('%Y%m%d')
            self.report_id = f"REP-{date_str}-{count:04d}"
        super().save(*args, **kwargs)

    def __str__(self):
        return f"[{self.get_priority_display()}] {self.title} by {self.submitted_by.username}"

    @property
    def priority_badge_class(self):
        badges = {
            self.Priority.LOW: 'info',
            self.Priority.MEDIUM: 'warning',
            self.Priority.HIGH: 'danger',
            self.Priority.CRITICAL: 'dark',
        }
        return badges.get(self.priority, 'secondary')

    @property
    def status_badge_class(self):
        badges = {
            self.Status.PENDING: 'warning',
            self.Status.IN_REVIEW: 'primary',
            self.Status.RESOLVED: 'success',
            self.Status.DISMISSED: 'secondary',
        }
        return badges.get(self.status, 'secondary')


class SystemSetting(models.Model):
    session_timeout_minutes = models.PositiveIntegerField(default=60)
    enforce_strong_password = models.BooleanField(default=True)
    max_login_attempts = models.PositiveIntegerField(default=5)
    enable_audit_logging = models.BooleanField(default=True)
    auto_backup_enabled = models.BooleanField(default=True)
    backup_frequency_days = models.PositiveIntegerField(default=1)
    last_backup_date = models.DateTimeField(null=True, blank=True)

    @classmethod
    def get_settings(cls):
        settings_obj, _ = cls.objects.get_or_create(id=1)
        return settings_obj

    def __str__(self):
        return "System Settings"


class AccountStatusAuditLog(models.Model):
    class Action(models.TextChoices):
        CASCADE_DEACTIVATE = 'CASCADE_DEACTIVATE', 'Cascade Deactivation'
        ADMIN_DEACTIVATE = 'ADMIN_DEACTIVATE', 'Admin Deactivation (Cascade)'
        ADMIN_REACTIVATE = 'ADMIN_REACTIVATE', 'Admin Reactivation'
        ADMIN_SUSPEND = 'ADMIN_SUSPEND', 'Admin Suspension'
        ADMIN_UNSUSPEND = 'ADMIN_UNSUSPEND', 'Admin Unsuspension'
        EMPLOYEE_BULK_DEACTIVATE = 'EMPLOYEE_BULK_DEACTIVATE', 'Employee Bulk Deactivation'
        EMPLOYEE_REACTIVATE = 'EMPLOYEE_REACTIVATE', 'Individual Employee Reactivation'
        EMPLOYEE_DEACTIVATE = 'EMPLOYEE_DEACTIVATE', 'Individual Employee Deactivation'

    target_user = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name='status_audit_logs'
    )
    restaurant = models.ForeignKey(
        'accounts.Restaurant', on_delete=models.CASCADE, null=True, blank=True, related_name='status_audit_logs'
    )
    action = models.CharField(max_length=40, choices=Action.choices)
    performed_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name='performed_status_audits'
    )
    affected_count = models.PositiveIntegerField(default=0, help_text="Number of employees affected")
    affected_employee_ids = models.JSONField(
        default=list, blank=True, help_text="IDs of employees who were active and bulk-deactivated in cascade"
    )
    reason = models.TextField(blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'Account Status Audit Log'
        verbose_name_plural = 'Account Status Audit Logs'

    def __str__(self):
        return f"[{self.get_action_display()}] on {self.target_user.username} by {self.performed_by} at {self.created_at}"


class SecurityAuditLog(models.Model):
    """Centralized audit trail for security, RBAC, administrative, backup, and financial operations."""
    actor = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='security_audit_logs',
    )
    restaurant = models.ForeignKey(
        'accounts.Restaurant',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='security_audit_logs',
    )
    action = models.CharField(max_length=80, db_index=True)
    target_type = models.CharField(max_length=80, blank=True, default='')
    target_id = models.CharField(max_length=80, blank=True, default='')
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    details = models.TextField(blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['action', 'created_at']),
            models.Index(fields=['restaurant', 'created_at']),
        ]

    @classmethod
    def log_event(cls, request, action, target_type='', target_id='', restaurant=None, details=''):
        try:
            if not SystemSetting.get_settings().enable_audit_logging:
                return None
            from accounts.security_utils import get_trusted_client_ip
            ip_addr = get_trusted_client_ip(request) if request else None
            if ip_addr == 'unknown':
                ip_addr = None
            actor = getattr(request, 'user', None) if request else None
            if actor and not getattr(actor, 'is_authenticated', False):
                actor = None
            resolved_rest = restaurant or getattr(request, 'restaurant', None) or (getattr(actor, 'restaurant', None) if actor else None)
            return cls.objects.create(
                actor=actor,
                restaurant=resolved_rest,
                action=str(action)[:80],
                target_type=str(target_type)[:80],
                target_id=str(target_id)[:80],
                ip_address=ip_addr,
                details=str(details)[:1000],
            )
        except Exception:
            return None

    def __str__(self):
        return f"[{self.action}] {self.target_type}:{self.target_id} by {self.actor_id}"
