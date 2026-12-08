from datetime import datetime
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import Restaurant, User
from superadmin.models import RestaurantConfig, SystemSetting


class TenantRestaurantSettingsTests(TestCase):
    def setUp(self):
        self.rest_a = Restaurant.objects.create(
            name="Bistro Alpha",
            code="ALPHA01",
            phone="+911111111111",
            email="alpha@example.com",
        )
        self.rest_b = Restaurant.objects.create(
            name="Bistro Beta",
            code="BETA01",
        )
        self.admin_a = User.objects.create_user(
            username="admin_alpha",
            password="AdminPassword123!",
            role=User.Role.ADMIN,
            restaurant=self.rest_a,
        )
        self.waiter_a = User.objects.create_user(
            username="waiter_alpha",
            password="WaiterPassword123!",
            role=User.Role.WAITER,
            restaurant=self.rest_a,
            pin_code=None,
        )
        self.admin_b = User.objects.create_user(
            username="admin_beta",
            password="AdminPassword123!",
            role=User.Role.ADMIN,
            restaurant=self.rest_b,
        )

    def test_admin_can_view_and_update_tenant_restaurant_settings(self):
        self.client.force_login(self.admin_a)
        url = reverse('dashboard:restaurant_settings')
        get_resp = self.client.get(url)
        self.assertEqual(get_resp.status_code, 200)
        self.assertContains(get_resp, "Bistro Alpha")
        self.assertContains(get_resp, 'id="restGoogleMap"')
        self.assertContains(get_resp, 'id="gmapSearchInput"')
        self.assertContains(get_resp, 'mt{s}.google.com/vt/lyrs=m')

        profile_resp = self.client.get(reverse('accounts:profile'))
        self.assertEqual(profile_resp.status_code, 200)
        self.assertNotContains(profile_resp, 'id="restGoogleMap"')
        self.assertNotContains(profile_resp, 'id="restaurantLocationSection"')

        post_data = {
            'restaurant_name': 'Bistro Alpha Updated',
            'tagline': 'Modern Indian Dining',
            'description': 'Chef tasting menu',
            'phone': '+919999988888',
            'email': 'updated@alpha.com',
            'address': '42 Spice Street',
            'currency': '₹',
            'tax_rate': '0.0500',
            'service_charge_rate': '0.0000',
            'is_open': 'on',
            'status_message': 'Open Now',
            'opening_time': '10:00',
            'closing_time': '22:00',
            'enforce_operating_hours': 'on',
            'holidays_text': '2026-12-25, 2027-01-01',
            'closed_weekdays_select': ['6'],
            'dine_in_enabled': 'on',
            'takeaway_enabled': 'on',
            'delivery_enabled': 'on',
            'default_prep_buffer_minutes': '10',
            'max_active_kitchen_orders': '30',
            'delivery_fee': '40.00',
            'delivery_free_above': '500.00',
            'delivery_min_order': '150.00',
            'delivery_radius_km': '6.5',
            'delivery_eta_minutes': '40',
            'require_delivery_otp': 'on',
            'accepted_payment_methods_select': ['CASH', 'UPI', 'ONLINE'],
            'notification_email_enabled': 'on',
            'location_verification_enabled': 'on',
            'latitude': '12.971599',
            'longitude': '77.594566',
            'geofence_radius_meters': '90',
            'max_gps_accuracy_meters': '120',
            'qr_auth_expiry_minutes': '90',
            'max_verification_attempts': '4',
            'allow_staff_assisted_verification': 'on',
            'qr_domain': 'https://alpha.growwpark.com',
        }
        post_resp = self.client.post(url, post_data, follow=True)
        self.assertEqual(post_resp.status_code, 200)

        self.rest_a.refresh_from_db()
        cfg = RestaurantConfig.get_config(self.rest_a)
        self.assertEqual(self.rest_a.name, 'Bistro Alpha Updated')
        self.assertEqual(cfg.currency, '₹')
        self.assertEqual(cfg.holidays_json, ['2026-12-25', '2027-01-01'])
        self.assertEqual(cfg.closed_weekdays, [6])
        self.assertEqual(cfg.calculate_delivery_charge(Decimal('300.00')), Decimal('40.00'))
        self.assertEqual(cfg.calculate_delivery_charge(Decimal('550.00')), Decimal('0.00'))

        # Verify operating hours / holiday / weekday helper behavior
        holiday_dt = timezone.make_aware(datetime(2026, 12, 25, 13, 0))
        open_ok, reason = cfg.is_currently_open(now=holiday_dt)
        self.assertFalse(open_ok)
        self.assertIn("holiday", reason.lower())

        open_dt = timezone.make_aware(datetime(2026, 12, 24, 13, 0))  # Thursday, inside 10-22
        self.assertTrue(cfg.is_currently_open(now=open_dt)[0])

        # Tenant B's config remains completely untouched
        cfg_b = RestaurantConfig.get_config(self.rest_b)
        self.assertNotEqual(cfg_b.restaurant_name, 'Bistro Alpha Updated')
        self.assertEqual(cfg_b.holidays_json, [])

    def test_waiter_cannot_access_restaurant_settings(self):
        self.client.force_login(self.waiter_a)
        resp = self.client.get(reverse('dashboard:restaurant_settings'))
        self.assertIn(resp.status_code, [302, 403])

    def test_geofence_enabled_requires_lat_lng(self):
        self.client.force_login(self.admin_a)
        resp = self.client.post(reverse('dashboard:restaurant_settings'), {
            'restaurant_name': 'Bistro Alpha',
            'phone': '+911111111111',
            'email': 'alpha@example.com',
            'address': 'Addr',
            'currency': '₹',
            'tax_rate': '0.05',
            'service_charge_rate': '0.00',
            'opening_time': '09:00',
            'closing_time': '23:00',
            'default_prep_buffer_minutes': '5',
            'max_active_kitchen_orders': '40',
            'delivery_fee': '30.00',
            'delivery_free_above': '500.00',
            'delivery_min_order': '100.00',
            'delivery_radius_km': '5.0',
            'delivery_eta_minutes': '30',
            'geofence_radius_meters': '80',
            'max_gps_accuracy_meters': '100',
            'qr_auth_expiry_minutes': '120',
            'max_verification_attempts': '5',
            'location_verification_enabled': 'on',
        })
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Latitude and Longitude are required")

    def test_staff_pin_and_employee_id_generation(self):
        self.waiter_a.set_pin("4829")
        self.waiter_a.save()
        self.waiter_a.refresh_from_db()
        self.assertTrue(self.waiter_a.has_pin)
        self.assertTrue(self.waiter_a.check_pin("4829"))
        self.assertFalse(self.waiter_a.check_pin("0000"))
        self.assertTrue(self.waiter_a.employee_id.startswith("EMP-"))

    def test_system_setting_strong_password_toggle_and_session_timeout(self):
        sys_cfg = SystemSetting.get_settings()
        sys_cfg.enforce_strong_password = True
        sys_cfg.session_timeout_minutes = 15
        sys_cfg.save()

        with self.assertRaises(ValidationError):
            validate_password("weakpass1")

        sys_cfg.enforce_strong_password = False
        sys_cfg.save()
        # Should bypass EnhancedSecurityPasswordValidator custom complexity rules
        validate_password("Moderate99pass")

        # Session timeout enforcement test via middleware
        self.client.force_login(self.admin_a)
        self.client.get(reverse('dashboard:index'))
        session = self.client.session
        session['_last_activity_ts'] = int(timezone.now().timestamp()) - 3600
        session.save()
        expired_resp = self.client.get(reverse('dashboard:restaurant_settings'))
        self.assertEqual(expired_resp.status_code, 302)
        self.assertIn('/accounts/login/', expired_resp.url)
