from decimal import Decimal
from datetime import datetime
from django import forms
from superadmin.models import RestaurantConfig
from restaurant_management.file_security import validate_image_file


CURRENCY_CHOICES = [
    ('₹', 'Indian Rupee (₹ - INR)'),
    ('$', 'US Dollar ($ - USD)'),
    ('€', 'Euro (€ - EUR)'),
    ('£', 'British Pound (£ - GBP)'),
]

PAYMENT_METHOD_CHOICES = [
    ('CASH', 'Cash at Counter / Table'),
    ('UPI', 'UPI / QR Card'),
    ('CREDIT_CARD', 'Credit Card'),
    ('DEBIT_CARD', 'Debit Card'),
    ('ONLINE', 'Online Payment Gateway'),
]

WEEKDAY_CHOICES = [
    ('0', 'Monday'),
    ('1', 'Tuesday'),
    ('2', 'Wednesday'),
    ('3', 'Thursday'),
    ('4', 'Friday'),
    ('5', 'Saturday'),
    ('6', 'Sunday'),
]


class TenantRestaurantSettingsForm(forms.ModelForm):
    currency = forms.ChoiceField(
        choices=CURRENCY_CHOICES,
        widget=forms.Select(attrs={'class': 'form-select fw-semibold'}),
    )
    restaurant_logo = forms.FileField(
        required=False,
        label="Restaurant Logo",
        widget=forms.FileInput(attrs={
            'class': 'form-control',
            'accept': 'image/png, image/jpeg, image/webp, image/svg+xml',
        }),
    )
    restaurant_logo_icon = forms.CharField(
        max_length=50,
        required=False,
        widget=forms.HiddenInput(),
    )
    holidays_text = forms.CharField(
        required=False,
        label="Holiday Closure Dates (YYYY-MM-DD, comma or newline separated)",
        widget=forms.Textarea(attrs={
            'class': 'form-control font-monospace',
            'rows': 2,
            'placeholder': '2026-12-25, 2027-01-01',
        }),
    )
    closed_weekdays_select = forms.MultipleChoiceField(
        required=False,
        choices=WEEKDAY_CHOICES,
        widget=forms.CheckboxSelectMultiple(attrs={'class': 'form-check-input'}),
        label="Regular Weekly Off Days",
    )
    accepted_payment_methods_select = forms.MultipleChoiceField(
        required=False,
        choices=PAYMENT_METHOD_CHOICES,
        widget=forms.CheckboxSelectMultiple(attrs={'class': 'form-check-input'}),
        label="Accepted Payment Methods",
    )

    class Meta:
        model = RestaurantConfig
        fields = [
            'restaurant_name', 'tagline', 'description', 'phone', 'email', 'address',
            'currency', 'tax_rate', 'service_charge_rate',
            'is_open', 'status_message', 'opening_time', 'closing_time',
            'enforce_operating_hours', 'maintenance_mode',
            'dine_in_enabled', 'takeaway_enabled', 'delivery_enabled',
            'default_prep_buffer_minutes', 'max_active_kitchen_orders',
            'delivery_fee', 'delivery_free_above', 'delivery_min_order',
            'delivery_radius_km', 'delivery_eta_minutes', 'require_delivery_otp',
            'notification_email_enabled', 'notification_sms_enabled',
            'location_verification_enabled', 'latitude', 'longitude',
            'geofence_radius_meters', 'max_gps_accuracy_meters',
            'uncertainty_margin_meters', 'location_verification_timeout_seconds',
            'location_freshness_seconds', 'qr_auth_expiry_minutes',
            'max_verification_attempts', 'require_fresh_location_on_order',
            'allow_staff_assisted_verification', 'allow_nfc_verification',
            'qr_domain',
        ]
        widgets = {
            'restaurant_name': forms.TextInput(attrs={'class': 'form-control'}),
            'tagline': forms.TextInput(attrs={'class': 'form-control'}),
            'description': forms.Textarea(attrs={'class': 'form-control', 'rows': 2}),
            'phone': forms.TextInput(attrs={'class': 'form-control'}),
            'email': forms.EmailInput(attrs={'class': 'form-control'}),
            'address': forms.Textarea(attrs={'class': 'form-control', 'rows': 2}),
            'tax_rate': forms.NumberInput(attrs={'class': 'form-control', 'step': '0.0001', 'min': '0', 'max': '1'}),
            'service_charge_rate': forms.NumberInput(attrs={'class': 'form-control', 'step': '0.0001', 'min': '0', 'max': '1'}),
            'is_open': forms.CheckboxInput(attrs={'class': 'form-check-input'}),
            'status_message': forms.TextInput(attrs={'class': 'form-control'}),
            'opening_time': forms.TimeInput(attrs={'class': 'form-control', 'type': 'time'}),
            'closing_time': forms.TimeInput(attrs={'class': 'form-control', 'type': 'time'}),
            'enforce_operating_hours': forms.CheckboxInput(attrs={'class': 'form-check-input'}),
            'maintenance_mode': forms.CheckboxInput(attrs={'class': 'form-check-input'}),
            'dine_in_enabled': forms.CheckboxInput(attrs={'class': 'form-check-input'}),
            'takeaway_enabled': forms.CheckboxInput(attrs={'class': 'form-check-input'}),
            'delivery_enabled': forms.CheckboxInput(attrs={'class': 'form-check-input'}),
            'default_prep_buffer_minutes': forms.NumberInput(attrs={'class': 'form-control', 'min': '0', 'max': '120'}),
            'max_active_kitchen_orders': forms.NumberInput(attrs={'class': 'form-control', 'min': '1', 'max': '500'}),
            'delivery_fee': forms.NumberInput(attrs={'class': 'form-control', 'step': '0.01', 'min': '0'}),
            'delivery_free_above': forms.NumberInput(attrs={'class': 'form-control', 'step': '0.01', 'min': '0'}),
            'delivery_min_order': forms.NumberInput(attrs={'class': 'form-control', 'step': '0.01', 'min': '0'}),
            'delivery_radius_km': forms.NumberInput(attrs={'class': 'form-control', 'step': '0.1', 'min': '0.5'}),
            'delivery_eta_minutes': forms.NumberInput(attrs={'class': 'form-control', 'min': '5', 'max': '180'}),
            'require_delivery_otp': forms.CheckboxInput(attrs={'class': 'form-check-input'}),
            'notification_email_enabled': forms.CheckboxInput(attrs={'class': 'form-check-input'}),
            'notification_sms_enabled': forms.CheckboxInput(attrs={'class': 'form-check-input'}),
            'location_verification_enabled': forms.CheckboxInput(attrs={'class': 'form-check-input'}),
            'latitude': forms.NumberInput(attrs={'class': 'form-control font-monospace', 'step': '0.000001', 'id': 'id_rest_latitude', 'placeholder': 'e.g. 12.971599'}),
            'longitude': forms.NumberInput(attrs={'class': 'form-control font-monospace', 'step': '0.000001', 'id': 'id_rest_longitude', 'placeholder': 'e.g. 77.594566'}),
            'geofence_radius_meters': forms.NumberInput(attrs={'class': 'form-control', 'min': '10', 'max': '2000'}),
            'max_gps_accuracy_meters': forms.NumberInput(attrs={'class': 'form-control', 'min': '10', 'max': '1000'}),
            'uncertainty_margin_meters': forms.NumberInput(attrs={'class': 'form-control', 'min': '0', 'max': '200'}),
            'location_verification_timeout_seconds': forms.NumberInput(attrs={'class': 'form-control', 'min': '5', 'max': '60'}),
            'location_freshness_seconds': forms.NumberInput(attrs={'class': 'form-control', 'min': '15', 'max': '600'}),
            'qr_auth_expiry_minutes': forms.NumberInput(attrs={'class': 'form-control', 'min': '5', 'max': '1440'}),
            'max_verification_attempts': forms.NumberInput(attrs={'class': 'form-control', 'min': '1', 'max': '25'}),
            'require_fresh_location_on_order': forms.CheckboxInput(attrs={'class': 'form-check-input'}),
            'allow_staff_assisted_verification': forms.CheckboxInput(attrs={'class': 'form-check-input'}),
            'allow_nfc_verification': forms.CheckboxInput(attrs={'class': 'form-check-input'}),
            'qr_domain': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'e.g. https://growwpark.com'}),
        }

    def __init__(self, *args, restaurant=None, **kwargs):
        self.restaurant = restaurant
        super().__init__(*args, **kwargs)
        inst = self.instance
        if inst and inst.pk:
            self.initial['holidays_text'] = ', '.join(inst.holidays_json or [])
            self.initial['closed_weekdays_select'] = [str(d) for d in (inst.closed_weekdays or [])]
            self.initial['accepted_payment_methods_select'] = list(inst.accepted_payment_methods or ['CASH', 'UPI', 'ONLINE'])
        if self.restaurant:
            self.initial['restaurant_logo_icon'] = self.restaurant.logo_icon or 'bi-fire'
        for opt_field in (
            'uncertainty_margin_meters',
            'location_verification_timeout_seconds',
            'location_freshness_seconds',
            'require_fresh_location_on_order',
        ):
            if opt_field in self.fields:
                self.fields[opt_field].required = False

    def clean_restaurant_logo(self):
        pic = self.cleaned_data.get('restaurant_logo')
        if pic:
            validate_image_file(pic, max_size_mb=5)
        return pic

    def clean_holidays_text(self):
        raw = (self.cleaned_data.get('holidays_text') or '').strip()
        if not raw:
            return []
        dates = []
        for token in raw.replace('\n', ',').split(','):
            t = token.strip()
            if not t:
                continue
            try:
                parsed = datetime.strptime(t, '%Y-%m-%d').date().isoformat()
                if parsed not in dates:
                    dates.append(parsed)
            except ValueError:
                raise forms.ValidationError(f"Invalid holiday date '{t}'. Use YYYY-MM-DD format.")
        return dates

    def clean(self):
        cleaned = super().clean()
        if cleaned.get('location_verification_enabled'):
            lat = cleaned.get('latitude')
            lng = cleaned.get('longitude')
            if lat is None or lng is None:
                self.add_error('latitude', "Latitude and Longitude are required when Location Verification is enabled.")
        return cleaned

    def save(self, commit=True):
        cfg = super().save(commit=False)
        cfg.holidays_json = self.cleaned_data.get('holidays_text', [])
        cfg.closed_weekdays = [int(d) for d in self.cleaned_data.get('closed_weekdays_select', [])]
        cfg.accepted_payment_methods = list(self.cleaned_data.get('accepted_payment_methods_select', []))
        if cfg.uncertainty_margin_meters is None:
            cfg.uncertainty_margin_meters = 25
        if cfg.location_verification_timeout_seconds is None:
            cfg.location_verification_timeout_seconds = 12
        if cfg.location_freshness_seconds is None:
            cfg.location_freshness_seconds = 120
        if cfg.require_fresh_location_on_order is None:
            cfg.require_fresh_location_on_order = False
        if commit:
            cfg.save()
        return cfg
