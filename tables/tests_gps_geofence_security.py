import time
from datetime import timedelta
from decimal import Decimal
from django.test import TestCase, Client
from django.urls import reverse
from django.utils import timezone

from accounts.models import Restaurant, User
from menu.models import Category, MenuItem
from parcel.models import ParcelQRConfiguration, ParcelSettings
from superadmin.models import RestaurantConfig, SecurityAuditLog
from tables.models import (
    DiningTable,
    CustomerSession,
    GroupMember,
    SessionCart,
    SessionCartItem,
    TableAuthorization,
    TableQRSecurityLog,
)
from tables.services import LocationVerificationService


class SmartGPSGeofenceSecurityTests(TestCase):
    """
    25-case automated security & workflow suite for Smart GPS-Based QR Access,
    Restaurant Geofencing, Menu/Cart/Order-Submit Protection, and Multi-Tenant Isolation.
    """

    def setUp(self):
        from django.core.cache import cache
        cache.clear()
        self.rest_a = Restaurant.objects.create(name='Geo Alpha', status=Restaurant.RestaurantStatus.ACTIVE)
        self.rest_b = Restaurant.objects.create(name='Geo Beta', status=Restaurant.RestaurantStatus.ACTIVE)

        self.cfg_a = RestaurantConfig.get_config(self.rest_a)
        self.cfg_a.location_verification_enabled = True
        self.cfg_a.latitude = Decimal('12.754650')
        self.cfg_a.longitude = Decimal('77.797902')
        self.cfg_a.geofence_radius_meters = 80
        self.cfg_a.max_gps_accuracy_meters = 100
        self.cfg_a.uncertainty_margin_meters = 20
        self.cfg_a.location_freshness_seconds = 120
        self.cfg_a.max_verification_attempts = 10
        self.cfg_a.allow_staff_assisted_verification = True
        self.cfg_a.save()

        self.cfg_b = RestaurantConfig.get_config(self.rest_b)
        self.cfg_b.location_verification_enabled = True
        self.cfg_b.latitude = Decimal('13.082680')
        self.cfg_b.longitude = Decimal('80.270718')
        self.cfg_b.geofence_radius_meters = 80
        self.cfg_b.save()

        self.admin_a = User.objects.create_user(
            username='geo_admin_a',
            password='StrongPass!123',
            role=User.Role.ADMIN,
            restaurant=self.rest_a,
            is_staff=True,
        )
        self.waiter_a = User.objects.create_user(
            username='geo_waiter_a',
            password='StrongPass!123',
            role=User.Role.WAITER,
            restaurant=self.rest_a,
        )
        self.waiter_a.set_pin('4829')
        self.waiter_a.save()

        self.table_a1 = DiningTable.objects.create(restaurant=self.rest_a, table_number='Table 1', capacity=4)
        self.table_b1 = DiningTable.objects.create(restaurant=self.rest_b, table_number='Table 1', capacity=4)

        self.cat_a = Category.objects.create(restaurant=self.rest_a, name='Starters')
        self.item_a = MenuItem.objects.create(
            restaurant=self.rest_a,
            category=self.cat_a,
            name='Paneer Tikka',
            price=Decimal('220.00'),
            is_available=True,
            is_available_for_parcel=True,
        )

    def tearDown(self):
        from django.core.cache import cache
        cache.clear()

    def _verify_url(self, table):
        return reverse('tables:table_verify_location', args=[table.table_number]) + f"?token={table.qr_token}"

    def _order_url(self, table):
        return f"/tables/{table.table_number}/order/?token={table.qr_token}"

    def test_01_valid_customer_inside_restaurant_verifies_and_unlocks_menu(self):
        c = Client()
        # Before verification, menu is not unlocked
        gate = c.get(self._order_url(self.table_a1))
        self.assertEqual(gate.status_code, 200)
        self.assertContains(gate, "Confirm You Are at the Restaurant")

        resp = c.post(self._verify_url(self.table_a1), {
            'method': 'gps',
            'latitude': '12.754660',
            'longitude': '77.797910',
            'accuracy': '15',
            'timestamp': int(time.time() * 1000),
        })
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()['status'], 'success')
        self.assertTrue(TableAuthorization.objects.filter(table=self.table_a1, is_active=True).exists())

        menu_resp = c.get(self._order_url(self.table_a1))
        self.assertNotContains(menu_resp, "Confirm You Are at the Restaurant")

    def test_02_customer_outside_restaurant_is_blocked_with_outside_message(self):
        c = Client()
        resp = c.post(self._verify_url(self.table_a1), {
            'method': 'gps',
            'latitude': '12.780000',
            'longitude': '77.820000',
            'accuracy': '15',
        })
        self.assertEqual(resp.status_code, 403)
        data = resp.json()
        self.assertEqual(data['outcome'], LocationVerificationService.OUTSIDE)
        self.assertTrue(data['out_of_location'])
        self.assertIn('out of the restaurant location', data['message'].lower())
        self.assertTrue(TableQRSecurityLog.objects.filter(table=self.table_a1, event_type=TableQRSecurityLog.EventType.GPS_FAIL).exists())

    def test_03_04_device_unavailable_and_permission_denied_logged(self):
        c = Client()
        r1 = c.post(self._verify_url(self.table_a1), {'method': 'gps_error', 'error_type': 'position_unavailable'})
        self.assertEqual(r1.status_code, 200)
        r2 = c.post(self._verify_url(self.table_a1), {'method': 'gps_error', 'error_type': 'permission_denied'})
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(
            TableQRSecurityLog.objects.filter(table=self.table_a1, event_type=TableQRSecurityLog.EventType.PERMISSION_DENIED).count(),
            2,
        )

    def test_05_06_07_poor_accuracy_and_boundary_uncertainty_rejected(self):
        c = Client()
        # Poor accuracy (>100m)
        poor = c.post(self._verify_url(self.table_a1), {
            'method': 'gps',
            'latitude': '12.754650',
            'longitude': '77.797902',
            'accuracy': '180',
        })
        self.assertEqual(poor.status_code, 400)
        self.assertEqual(poor.json()['outcome'], LocationVerificationService.UNCERTAIN)

        # Boundary uncertainty: ~70m away with 80m accuracy -> 70 + 40 = 110 > 80 + 20
        boundary = c.post(self._verify_url(self.table_a1), {
            'method': 'gps',
            'latitude': '12.755280',
            'longitude': '77.797902',
            'accuracy': '80',
        })
        self.assertEqual(boundary.status_code, 400)
        self.assertEqual(boundary.json()['outcome'], LocationVerificationService.UNCERTAIN)

    def test_08_stale_location_reading_rejected(self):
        c = Client()
        stale_ts = int((time.time() - 600) * 1000)
        resp = c.post(self._verify_url(self.table_a1), {
            'method': 'gps',
            'latitude': '12.754650',
            'longitude': '77.797902',
            'accuracy': '10',
            'timestamp': stale_ts,
        })
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json()['outcome'], LocationVerificationService.EXPIRED)

    def test_09_14_15_16_auth_expiry_menu_cart_and_fresh_reverify_before_order(self):
        sess = CustomerSession.objects.create(
            table=self.table_a1, restaurant=self.rest_a, session_name='G1', customer_name='Alice', guest_count=2
        )
        ldr = GroupMember.objects.create(session=sess, name='Alice', role=GroupMember.Role.LEADER, can_submit_order=True)
        cart = SessionCart.objects.create(session=sess)
        SessionCartItem.objects.create(cart=cart, menu_item=self.item_a, quantity=1, added_by=ldr)

        c = Client()
        c.cookies[f'rms_session_{self.table_a1.id}'] = sess.session_token
        c.cookies[f'rms_member_{self.table_a1.id}'] = ldr.member_token

        # Without verification, cart API is blocked (403)
        cart_blocked = c.get(reverse('tables:group_cart_get', args=[self.table_a1.table_number]) + f"?token={self.table_a1.qr_token}")
        self.assertEqual(cart_blocked.status_code, 403)

        # Verify inside restaurant
        ok = c.post(self._verify_url(self.table_a1), {
            'method': 'gps', 'latitude': '12.754655', 'longitude': '77.797905', 'accuracy': '10'
        })
        self.assertEqual(ok.status_code, 200)

        # Now cart API works
        cart_ok = c.get(reverse('tables:group_cart_get', args=[self.table_a1.table_number]) + f"?token={self.table_a1.qr_token}")
        self.assertEqual(cart_ok.status_code, 200)

        # Simulate authorization expiry (customer left & auth expired)
        auth_obj = TableAuthorization.objects.filter(table=self.table_a1, is_active=True).first()
        auth_obj.expires_at = timezone.now() - timedelta(minutes=1)
        auth_obj.save(update_fields=['expires_at'])

        submit_blocked = c.post(
            reverse('tables:group_submit_order', args=[self.table_a1.table_number]) + f"?token={self.table_a1.qr_token}",
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(submit_blocked.status_code, 403)
        # Cart preserved & 0 seats allocated
        self.assertEqual(cart.items.filter(status='ACTIVE').count(), 1)
        self.assertEqual(self.table_a1.occupied_seats_count, 0)

        # Retry verification succeeds & order submits
        c.post(self._verify_url(self.table_a1), {
            'method': 'gps', 'latitude': '12.754655', 'longitude': '77.797905', 'accuracy': '10'
        })
        submit_ok = c.post(
            reverse('tables:group_submit_order', args=[self.table_a1.table_number]) + f"?token={self.table_a1.qr_token}",
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(submit_ok.status_code, 200)
        self.assertEqual(self.table_a1.occupied_seats_count, 2)

    def test_10_11_12_13_invalid_revoked_inactive_table_and_inactive_restaurant(self):
        c = Client()
        self.assertEqual(c.get("/table/INVALID_TOKEN_XYZ/").status_code, 404)

        old_tok = self.table_a1.qr_token
        self.table_a1.regenerate_qr_token(performed_by=self.admin_a)
        self.assertEqual(c.get(f"/table/{old_tok}/").status_code, 410)

        self.table_a1.is_active = False
        self.table_a1.save(update_fields=['is_active'])
        self.assertEqual(c.get(f"/table/{self.table_a1.qr_token}/").status_code, 404)

        self.rest_b.status = Restaurant.RestaurantStatus.INACTIVE
        self.rest_b.save(update_fields=['status'])
        self.assertEqual(c.get(f"/table/{self.table_b1.qr_token}/").status_code, 403)

    def test_17_18_cross_tenant_qr_and_authorization_isolation(self):
        c = Client()
        # Verify Rest A Table 1
        ok_a = c.post(self._verify_url(self.table_a1), {
            'method': 'gps', 'latitude': '12.754650', 'longitude': '77.797902', 'accuracy': '10'
        })
        self.assertEqual(ok_a.status_code, 200)

        # Rest A auth does NOT unlock Rest B Table 1
        gate_b = c.get(self._order_url(self.table_b1))
        self.assertEqual(gate_b.status_code, 200)
        self.assertContains(gate_b, "Confirm You Are at the Restaurant")

    def test_19_staff_assisted_pin_verification_and_audit(self):
        c = Client()
        bad = c.post(self._verify_url(self.table_a1), {'method': 'staff', 'staff_pin': '0000'})
        self.assertEqual(bad.status_code, 403)
        ok = c.post(self._verify_url(self.table_a1), {'method': 'staff', 'staff_pin': '4829'})
        self.assertEqual(ok.status_code, 200)
        self.assertTrue(TableQRSecurityLog.objects.filter(table=self.table_a1, event_type=TableQRSecurityLog.EventType.STAFF_VERIFY).exists())

    def test_20_21_22_parcel_and_general_qr_separation(self):
        ParcelSettings.get_for_restaurant(self.rest_a)
        p_qr = ParcelQRConfiguration.get_or_create_for_restaurant(self.rest_a)
        c = Client()
        # Dedicated Parcel QR opens without GPS verification
        p_resp = c.get(reverse('parcel:qr_entry', args=[p_qr.token]))
        self.assertEqual(p_resp.status_code, 200)

        # General QR opens fulfilment selection & redirects Dine-In to Table QR (which enforces GPS)
        g_resp = c.get(reverse('general_restaurant_qr', args=[self.rest_a.general_qr_token]))
        self.assertEqual(g_resp.status_code, 200)
        dine_redirect = c.post(
            reverse('general_restaurant_qr', args=[self.rest_a.general_qr_token]),
            {'table_number': self.table_a1.table_number},
        )
        self.assertEqual(dine_redirect.status_code, 302)
        self.assertIn(self.table_a1.qr_token, dine_redirect.url)

    def test_23_24_25_security_activity_dashboard_and_settings_audit(self):
        TableQRSecurityLog.objects.create(
            restaurant=self.rest_a,
            table=self.table_a1,
            event_type=TableQRSecurityLog.EventType.GPS_FAIL,
            details="Outside geofence test",
        )
        c = Client()
        c.force_login(self.admin_a)
        dash = c.get(reverse('tables:qr_security_logs') + '?event_type=GPS_FAIL')
        self.assertEqual(dash.status_code, 200)
        self.assertContains(dash, "Outside geofence test")

        # Update location settings -> SecurityAuditLog recorded
        c.post(reverse('dashboard:restaurant_settings'), {
            'restaurant_name': self.rest_a.name,
            'tagline': 'Fine Dining',
            'phone': '9876543210',
            'email': 'a@test.com',
            'address': 'Hosur',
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
            'delivery_radius_km': '8.0',
            'delivery_eta_minutes': '35',
            'location_verification_enabled': 'on',
            'latitude': '12.754650',
            'longitude': '77.797902',
            'geofence_radius_meters': '50',
            'max_gps_accuracy_meters': '100',
            'uncertainty_margin_meters': '20',
            'location_verification_timeout_seconds': '12',
            'location_freshness_seconds': '120',
            'qr_auth_expiry_minutes': '120',
            'max_verification_attempts': '5',
            'accepted_payment_methods_select': ['CASH'],
        })
        self.assertTrue(SecurityAuditLog.objects.filter(restaurant=self.rest_a, action='LOCATION_CONFIG_UPDATED').exists())
