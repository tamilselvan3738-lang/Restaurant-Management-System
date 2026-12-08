import json
from datetime import timedelta
from decimal import Decimal

from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import Restaurant, User
from kitchen.views import kitchen_update_order_status
from menu.models import Category, MenuItem
from orders.models import Order, OrderItem, ServingTask
from parcel.models import ParcelQRConfiguration, ParcelSettings
from superadmin.models import RestaurantConfig
from tables.models import (
    CustomerSession,
    DiningTable,
    GroupMember,
    RestaurantSeat,
    SessionCart,
    SessionCartItem,
    TableAuthorization,
    TableQRRevokedToken,
    TableQRSecurityLog,
    TableWaitingQueue,
)
from tables.services import haversine_distance_meters


class StageCQRSecurityAndDineInTests(TestCase):
    def setUp(self):
        self.rest_a = Restaurant.objects.create(name="Cedar Grill", code="CEDAR")
        self.rest_b = Restaurant.objects.create(name="Maple Lounge", code="MAPLE")

        self.admin_a = User.objects.create_user(
            username="cedar_admin",
            password="AdminPassword123!",
            role=User.Role.ADMIN,
            restaurant=self.rest_a,
        )
        self.waiter_a = User.objects.create_user(
            username="cedar_waiter",
            password="WaiterPassword123!",
            role=User.Role.WAITER,
            restaurant=self.rest_a,
        )
        self.waiter_a.set_pin("7391")
        self.waiter_a.save()

        self.table_a1 = DiningTable.objects.create(
            restaurant=self.rest_a,
            table_number="T-1",
            capacity=4,
            nfc_tag_uid="NFC-CEDAR-T1",
            is_active=True,
        )
        self.table_b1 = DiningTable.objects.create(
            restaurant=self.rest_b,
            table_number="T-9",
            capacity=4,
            is_active=True,
        )
        self.cat_a = Category.objects.create(restaurant=self.rest_a, name="Starters")
        self.dish_a = MenuItem.objects.create(
            restaurant=self.rest_a,
            category=self.cat_a,
            name="Smoked Paneer",
            price=Decimal("220.00"),
            is_available=True,
        )

    def test_general_restaurant_qr_shows_enabled_services_and_blocks_disabled(self):
        cfg = RestaurantConfig.get_config(self.rest_a)
        cfg.takeaway_enabled = True
        cfg.delivery_enabled = False
        cfg.dine_in_enabled = True
        cfg.save()

        ParcelQRConfiguration.get_or_create_for_restaurant(self.rest_a)
        ParcelSettings.get_for_restaurant(self.rest_a)

        url = reverse('general_restaurant_qr', args=[self.rest_a.general_qr_token])
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Cedar Grill")
        self.assertContains(resp, "Dine-In at Restaurant")
        self.assertContains(resp, "Parcel / Self-Pickup")
        self.assertNotContains(resp, "Order Delivery")

        # Quick Dine-In jump via table selector
        post_resp = self.client.post(url, {'table_number': 'T-1'})
        self.assertEqual(post_resp.status_code, 302)
        self.assertIn('/tables/T-1/order/', post_resp.url)

    def test_revoked_table_qr_token_returns_410_and_logs_event(self):
        old_token = self.table_a1.qr_token
        self.table_a1.regenerate_qr_token(performed_by=self.admin_a, reason="Lost sticker")
        self.assertTrue(TableQRRevokedToken.objects.filter(table=self.table_a1, token=old_token).exists())

        revoked_resp = self.client.get(f"/tables/T-1/order/?token={old_token}")
        self.assertEqual(revoked_resp.status_code, 410)
        self.assertContains(revoked_resp, "QR Code Has Been Replaced", status_code=410)
        self.assertTrue(
            TableQRSecurityLog.objects.filter(
                table=self.table_a1,
                event_type=TableQRSecurityLog.EventType.REVOKED_TOKEN,
            ).exists()
        )

        # Fresh token works
        ok_resp = self.client.get(f"/tables/T-1/order/?token={self.table_a1.qr_token}")
        self.assertEqual(ok_resp.status_code, 200)

    def test_smart_location_verification_gps_accuracy_rate_limit_staff_pin_and_nfc(self):
        cfg = RestaurantConfig.get_config(self.rest_a)
        cfg.location_verification_enabled = True
        cfg.latitude = Decimal('12.971599')
        cfg.longitude = Decimal('77.594566')
        cfg.geofence_radius_meters = 80
        cfg.max_gps_accuracy_meters = 100
        cfg.max_verification_attempts = 2
        cfg.allow_staff_assisted_verification = True
        cfg.allow_nfc_verification = True
        cfg.save()

        order_url = f"/tables/T-1/order/?token={self.table_a1.qr_token}"
        verify_url = reverse('tables:table_verify_location', args=[self.table_a1.table_number])

        # Unverified customer sees location gate prompt instead of group creation
        gate_resp = self.client.get(order_url)
        self.assertEqual(gate_resp.status_code, 200)
        self.assertContains(gate_resp, "Confirm You Are at the Restaurant")

        # 1. Poor accuracy GPS is rejected
        bad_acc = self.client.post(verify_url, {'method': 'gps', 'latitude': '12.9716', 'longitude': '77.5945', 'accuracy': '250'})
        self.assertEqual(bad_acc.status_code, 400)

        # 2. Far-away coordinates rejected (> 80m) with clear out-of-location message
        far_resp = self.client.post(verify_url, {'method': 'gps', 'latitude': '12.990000', 'longitude': '77.610000', 'accuracy': '20'})
        self.assertEqual(far_resp.status_code, 403)
        far_data = far_resp.json()
        self.assertTrue(far_data.get('out_of_location'))
        self.assertIn("out of the restaurant location", far_data.get('message', '').lower())
        self.assertGreater(haversine_distance_meters(12.971599, 77.594566, 12.99, 77.61), 1000)

        # Unverified client is also blocked from adding to table cart or placing orders
        blocked_client = Client()
        blocked_cart = blocked_client.post(
            reverse('tables:group_cart_add', args=[self.table_a1.table_number]),
            {'item_id': self.dish_a.id, 'quantity': 1},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(blocked_cart.status_code, 403)
        self.assertTrue(blocked_cart.json().get('out_of_location'))
        self.assertIn("out of the restaurant location", blocked_cart.json().get('message', '').lower())

        s_unverified = CustomerSession.objects.create(
            restaurant=self.rest_a,
            table=self.table_a1,
            session_name="Outside Group",
            customer_name="Outside Guest",
            guest_count=1,
            status=CustomerSession.Status.ACTIVE,
        )
        m_unverified = GroupMember.objects.create(
            session=s_unverified, name="Outside Guest", role=GroupMember.Role.LEADER, can_submit_order=True
        )
        SessionCart.objects.create(session=s_unverified)
        blocked_client.cookies[f'rms_session_{self.table_a1.id}'] = s_unverified.session_token
        blocked_client.cookies[f'rms_member_{self.table_a1.id}'] = m_unverified.member_token
        blocked_place = blocked_client.post(
            reverse('tables:group_submit_order', args=[self.table_a1.table_number]),
            {},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(blocked_place.status_code, 403)
        self.assertTrue(blocked_place.json().get('out_of_location'))
        s_unverified.delete()

        # 3. Third attempt hits rate limit (max_verification_attempts=2)
        limit_resp = self.client.post(verify_url, {'method': 'gps', 'latitude': '12.971600', 'longitude': '77.594570', 'accuracy': '15'})
        self.assertEqual(limit_resp.status_code, 429)
        self.assertTrue(TableQRSecurityLog.objects.filter(table=self.table_a1, event_type=TableQRSecurityLog.EventType.RATE_LIMIT).exists())

        # 4. Staff PIN verification unlocks table
        staff_resp = self.client.post(verify_url, {'method': 'staff', 'staff_pin': '7391'})
        self.assertEqual(staff_resp.status_code, 200)
        self.assertIn(f'rms_table_auth_{self.table_a1.id}', staff_resp.cookies)

        # Now table ordering menu loads normally
        menu_resp = self.client.get(order_url)
        self.assertEqual(menu_resp.status_code, 200)
        self.assertNotContains(menu_resp, "Confirm You Are at the Restaurant")

        # 5. Fresh client verifies via valid close GPS coordinates
        gps_client = Client()
        ok_gps = gps_client.post(verify_url, {'method': 'gps', 'latitude': '12.971610', 'longitude': '77.594580', 'accuracy': '12'})
        self.assertEqual(ok_gps.status_code, 200)
        self.assertIn(f'rms_table_auth_{self.table_a1.id}', ok_gps.cookies)

        # 6. Fresh client verifies via NFC tag UID
        nfc_client = Client()
        bad_nfc = nfc_client.post(verify_url, {'method': 'nfc', 'nfc_uid': 'WRONG-UID'})
        self.assertEqual(bad_nfc.status_code, 403)
        ok_nfc = nfc_client.post(verify_url, {'method': 'nfc', 'nfc_uid': 'NFC-CEDAR-T1'})
        self.assertEqual(ok_nfc.status_code, 200)

    def test_dine_in_seat_capacity_and_cancellation_hardening(self):
        # First group occupies 3 of 4 seats
        CustomerSession.objects.create(
            restaurant=self.rest_a,
            table=self.table_a1,
            session_name="Group A",
            customer_name="Alice",
            guest_count=3,
            status=CustomerSession.Status.ACTIVE,
        )
        # Attempt to create second group with 2 guests must fail (3 + 2 > 4)
        resp = self.client.post(
            f"/tables/T-1/order/?token={self.table_a1.qr_token}",
            {'action': 'create_group', 'guest_count': '2', 'customer_name': 'Bob'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("exceeds remaining seats", resp.json()['message'])

        # Test api_group_submit_order insufficient seats
        s2 = CustomerSession.objects.create(
            restaurant=self.rest_a,
            table=self.table_a1,
            session_name="Group Over",
            customer_name="Charlie",
            guest_count=3,
            status=CustomerSession.Status.ACTIVE,
        )
        m2 = GroupMember.objects.create(session=s2, name="Charlie", role=GroupMember.Role.LEADER, can_submit_order=True)
        cart2 = SessionCart.objects.create(session=s2)
        SessionCartItem.objects.create(cart=cart2, menu_item=self.dish_a, quantity=1)
        # Occupy 2 physical seats so only 2 remain while s2 needs 3
        self.table_a1.sync_seats()
        self.table_a1.seats.filter(seat_number__in=[1, 2]).update(status=RestaurantSeat.Status.OCCUPIED)

        c2 = Client()
        c2.cookies[f'rms_session_{self.table_a1.id}'] = s2.session_token
        c2.cookies[f'rms_member_{self.table_a1.id}'] = m2.member_token
        submit_resp = c2.post(reverse('tables:group_submit_order', args=[self.table_a1.table_number]))
        self.assertEqual(submit_resp.status_code, 400)

        # Customer cancelling entire order also cancels open ServingTasks
        ord1 = Order.objects.create(
            restaurant=self.rest_a,
            table=self.table_a1,
            session=s2,
            order_type=Order.OrderType.DINE_IN,
            status=Order.Status.PLACED,
        )
        OrderItem.objects.create(order=ord1, menu_item=self.dish_a, quantity=1, unit_price=self.dish_a.price, status=OrderItem.ItemStatus.PENDING)
        task = ServingTask.objects.create(restaurant=self.rest_a, order=ord1, table=self.table_a1, session=s2, status=ServingTask.TaskStatus.READY_FOR_PICKUP)
        cancel_resp = c2.post(reverse('tables:customer_cancel_order', args=[self.table_a1.table_number, ord1.id]), {'reason': 'Changed mind'})
        self.assertEqual(cancel_resp.status_code, 302)
        task.refresh_from_db()
        self.assertEqual(task.status, ServingTask.TaskStatus.CANCELLED)

    def test_public_queue_strict_tenant_scoping_and_security_logs_permissions(self):
        TableWaitingQueue.objects.create(restaurant=self.rest_a, customer_name="A Guest", customer_phone="9000000001", guest_count=2)
        TableWaitingQueue.objects.create(restaurant=self.rest_b, customer_name="B Guest", customer_phone="9000000002", guest_count=2)

        q_resp = self.client.get(reverse('tables:queue_public') + "?restaurant_code=CEDAR")
        self.assertEqual(q_resp.status_code, 200)
        self.assertEqual(q_resp.context['total_tables'], 1)
        self.assertEqual(q_resp.context['waiting_groups_count'], 1)

        # Waiter cannot view admin QR security logs
        self.client.force_login(self.waiter_a)
        self.assertIn(self.client.get(reverse('tables:qr_security_logs')).status_code, [302, 403])

        # Admin can view QR security logs
        self.client.force_login(self.admin_a)
        logs_resp = self.client.get(reverse('tables:qr_security_logs'))
        self.assertEqual(logs_resp.status_code, 200)
        self.assertContains(logs_resp, "General Restaurant QR")

    def test_parcel_qr_location_verification_blocks_out_of_location_scans_and_orders(self):
        cfg = RestaurantConfig.get_config(self.rest_a)
        cfg.location_verification_enabled = True
        cfg.latitude = Decimal("12.971599")
        cfg.longitude = Decimal("77.594566")
        cfg.geofence_radius_meters = 80
        cfg.allow_staff_assisted_verification = True
        cfg.save()

        ParcelSettings.get_for_restaurant(self.rest_a)
        parcel_qr = ParcelQRConfiguration.get_or_create_for_restaurant(self.rest_a, user=self.admin_a)
        self.dish_a.is_available_for_parcel = True
        self.dish_a.save(update_fields=['is_available_for_parcel'])

        entry_url = reverse('parcel:qr_entry', args=[parcel_qr.token])
        verify_url = reverse('parcel:verify_location', args=[parcel_qr.token])
        cart_url = reverse('parcel:cart_api', args=[parcel_qr.token])
        checkout_url = reverse('parcel:checkout', args=[parcel_qr.token])

        # 1. Unverified scan lands on Parcel location verification gate
        gate_resp = self.client.get(entry_url)
        self.assertEqual(gate_resp.status_code, 200)
        self.assertContains(gate_resp, "Confirm You Are at the Restaurant")

        # 2. Cart & checkout are blocked while out of location / unverified
        cart_block = self.client.post(
            cart_url,
            data=json.dumps({'action': 'add', 'menu_item_id': self.dish_a.id, 'quantity': 1}),
            content_type='application/json',
        )
        self.assertEqual(cart_block.status_code, 403)
        self.assertTrue(cart_block.json().get('out_of_location'))
        self.assertIn("out of the restaurant location", cart_block.json().get('error', '').lower())

        checkout_block = self.client.get(checkout_url)
        self.assertEqual(checkout_block.status_code, 403)
        self.assertContains(checkout_block, "out of the restaurant location", status_code=403)

        # 3. Far-away GPS check fails with 403 and out_of_location flag
        far_resp = self.client.post(verify_url, {'method': 'gps', 'latitude': '12.990000', 'longitude': '77.610000', 'accuracy': '20'})
        self.assertEqual(far_resp.status_code, 403)
        far_data = far_resp.json()
        self.assertTrue(far_data.get('out_of_location'))
        self.assertIn("out of the restaurant location", far_data.get('message', '').lower())

        # 4. In-range GPS check unlocks Parcel QR menu & cart ordering
        ok_resp = self.client.post(verify_url, {'method': 'gps', 'latitude': '12.971610', 'longitude': '77.594580', 'accuracy': '12'})
        self.assertEqual(ok_resp.status_code, 200)
        self.assertIn(f'rms_parcel_auth_{self.rest_a.id}', ok_resp.cookies)

        menu_resp = self.client.get(entry_url)
        self.assertEqual(menu_resp.status_code, 200)
        self.assertContains(menu_resp, self.dish_a.name)

        add_resp = self.client.post(
            cart_url,
            data=json.dumps({'action': 'add', 'menu_item_id': self.dish_a.id, 'quantity': 1}),
            content_type='application/json',
        )
        self.assertEqual(add_resp.status_code, 200)
        self.assertTrue(add_resp.json().get('success'))

        # 5. Staff PIN fallback unlocks Parcel QR too
        staff_client = Client()
        staff_resp = staff_client.post(verify_url, {'method': 'staff', 'staff_pin': '7391'})
        self.assertEqual(staff_resp.status_code, 200)
        self.assertIn(f'rms_parcel_auth_{self.rest_a.id}', staff_resp.cookies)
