from decimal import Decimal
from django.db import IntegrityError
from django.test import TestCase, Client
from django.urls import reverse
from asgiref.sync import async_to_sync
from channels.testing import WebsocketCommunicator

from accounts.models import Restaurant, User
from menu.models import Category, MenuItem
from orders.models import Order
from billing.models import Invoice, Payment
from parcel.services import create_parcel_order_transaction
from restaurant_management.asgi import application
from superadmin.models import RestaurantConfig
from tables.models import (
    DiningTable,
    RestaurantSeat,
    CustomerSession,
    GroupMember,
    SessionCart,
    SessionCartItem,
    SessionSeatAllocation,
    TableTransferLog,
    TableCombination,
)
from tables.services import (
    transfer_session_to_table,
    create_table_combination,
    dissolve_table_combination,
)


class IndependentMultiTenantTableSystemTests(TestCase):
    """
    Comprehensive 20-test suite verifying strict multi-tenant independence,
    atomic seat allocation, QR token isolation, table transfer/combination,
    WebSocket tenant scoping, and tenant deactivation.
    """

    def setUp(self):
        self.superadmin = User.objects.create_superuser(
            username='superadmin_mt',
            email='super@growwpark.test',
            password='StrongPass!123',
        )

        self.rest_a = Restaurant.objects.create(
            name='Restaurant Alpha',
            status=Restaurant.RestaurantStatus.ACTIVE,
        )
        self.rest_b = Restaurant.objects.create(
            name='Restaurant Beta',
            status=Restaurant.RestaurantStatus.ACTIVE,
        )
        RestaurantConfig.get_config(self.rest_a)
        RestaurantConfig.get_config(self.rest_b)

        self.admin_a = User.objects.create_user(
            username='admin_alpha',
            email='admin_a@growwpark.test',
            password='StrongPass!123',
            role=User.Role.ADMIN,
            restaurant=self.rest_a,
            is_staff=True,
        )
        self.admin_b = User.objects.create_user(
            username='admin_beta',
            email='admin_b@growwpark.test',
            password='StrongPass!123',
            role=User.Role.ADMIN,
            restaurant=self.rest_b,
            is_staff=True,
        )

        # Restaurant A: 3 tables (Table 1..3)
        self.tables_a = [
            DiningTable.objects.create(
                restaurant=self.rest_a,
                table_number=f'Table {i}',
                capacity=4,
            )
            for i in range(1, 4)
        ]
        # Restaurant B: 5 tables (Table 1..5)
        self.tables_b = [
            DiningTable.objects.create(
                restaurant=self.rest_b,
                table_number=f'Table {i}',
                capacity=4,
            )
            for i in range(1, 6)
        ]

        self.cat_a = Category.objects.create(restaurant=self.rest_a, name='Mains A')
        self.item_a = MenuItem.objects.create(
            restaurant=self.rest_a,
            category=self.cat_a,
            name='Alpha Burger',
            price=Decimal('250.00'),
            is_available=True,
            is_available_for_parcel=True,
        )

        self.cat_b = Category.objects.create(restaurant=self.rest_b, name='Mains B')
        self.item_b = MenuItem.objects.create(
            restaurant=self.rest_b,
            category=self.cat_b,
            name='Beta Pasta',
            price=Decimal('300.00'),
            is_available=True,
            is_available_for_parcel=True,
        )

    def _create_group_session(self, table, guest_count=2, name='Group A', leader='Guest'):
        sess = CustomerSession.objects.create(
            table=table,
            restaurant=table.restaurant,
            session_name=name,
            customer_name=leader,
            guest_count=guest_count,
            status=CustomerSession.Status.ACTIVE,
        )
        ldr = GroupMember.objects.create(
            session=sess,
            name=leader,
            role=GroupMember.Role.LEADER,
            can_submit_order=True,
            is_active=True,
        )
        cart = SessionCart.objects.create(session=sess)
        return sess, ldr, cart

    def _submit_group_order(self, table, sess, ldr, menu_item, qty=1):
        cart, _ = SessionCart.objects.get_or_create(session=sess)
        SessionCartItem.objects.create(cart=cart, menu_item=menu_item, quantity=qty, added_by=ldr)
        c = Client()
        c.cookies[f'rms_session_{table.id}'] = sess.session_token
        c.cookies[f'rms_member_{table.id}'] = ldr.member_token
        return c.post(
            reverse('tables:group_submit_order', args=[table.table_number]) + f"?token={table.qr_token}",
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )

    # TEST 1
    def test_01_both_restaurants_create_independent_table_1(self):
        self.assertEqual(DiningTable.objects.filter(restaurant=self.rest_a).count(), 3)
        self.assertEqual(DiningTable.objects.filter(restaurant=self.rest_b).count(), 5)
        t_a1 = self.tables_a[0]
        t_b1 = self.tables_b[0]
        self.assertEqual(t_a1.table_number, 'Table 1')
        self.assertEqual(t_b1.table_number, 'Table 1')
        self.assertNotEqual(t_a1.id, t_b1.id)
        self.assertNotEqual(t_a1.qr_token, t_b1.qr_token)
        # Same-restaurant normalized duplicate blocked
        with self.assertRaises(IntegrityError):
            DiningTable.objects.create(restaurant=self.rest_a, table_number='table 1', capacity=4)

    # TEST 2
    def test_02_occupying_rest_a_table_1_leaves_rest_b_table_1_available(self):
        t_a1 = self.tables_a[0]
        t_b1 = self.tables_b[0]
        sess_a, ldr_a, _ = self._create_group_session(t_a1, guest_count=2, name='Alpha Party')
        resp = self._submit_group_order(t_a1, sess_a, ldr_a, self.item_a, qty=1)
        self.assertEqual(resp.status_code, 200)

        t_a1.refresh_from_db()
        t_b1.refresh_from_db()
        self.assertEqual(t_a1.occupied_seats_count, 2)
        self.assertEqual(t_a1.status, DiningTable.Status.PARTIALLY_OCCUPIED)
        self.assertEqual(t_b1.occupied_seats_count, 0)
        self.assertEqual(t_b1.status, DiningTable.Status.AVAILABLE)

    # TEST 3 & TEST 4
    def test_03_04_cross_tenant_table_access_by_id_is_blocked(self):
        t_a1 = self.tables_a[0]
        t_b1 = self.tables_b[0]

        c_a = Client()
        c_a.force_login(self.admin_a)
        self.assertEqual(c_a.get(reverse('tables:table_detail', args=[t_b1.id])).status_code, 404)
        self.assertEqual(c_a.get(reverse('tables:table_edit', args=[t_b1.id])).status_code, 404)
        self.assertEqual(c_a.post(reverse('tables:table_delete', args=[t_b1.id])).status_code, 404)

        c_b = Client()
        c_b.force_login(self.admin_b)
        self.assertEqual(c_b.get(reverse('tables:table_detail', args=[t_a1.id])).status_code, 404)
        self.assertEqual(c_b.get(reverse('tables:table_edit', args=[t_a1.id])).status_code, 404)

    # TEST 5 & TEST 6
    def test_05_06_admin_dashboards_show_only_own_tables(self):
        c_a = Client()
        c_a.force_login(self.admin_a)
        resp_a = c_a.get(reverse('tables:floor_plan'))
        self.assertEqual(resp_a.status_code, 200)
        self.assertEqual(resp_a.context['total_tables'], 3)
        self.assertTrue(all(t.restaurant_id == self.rest_a.id for t in resp_a.context['tables']))

        c_b = Client()
        c_b.force_login(self.admin_b)
        resp_b = c_b.get(reverse('tables:floor_plan'))
        self.assertEqual(resp_b.status_code, 200)
        self.assertEqual(resp_b.context['total_tables'], 5)
        self.assertTrue(all(t.restaurant_id == self.rest_b.id for t in resp_b.context['tables']))

    # TEST 7 & TEST 8
    def test_07_08_capacity_4_accepts_two_groups_of_2_and_rejects_third(self):
        t_a1 = self.tables_a[0]
        s1, l1, _ = self._create_group_session(t_a1, guest_count=2, name='Group A', leader='Alice')
        s2, l2, _ = self._create_group_session(t_a1, guest_count=2, name='Group B', leader='Bob')

        self.assertEqual(self._submit_group_order(t_a1, s1, l1, self.item_a).status_code, 200)
        self.assertEqual(self._submit_group_order(t_a1, s2, l2, self.item_a).status_code, 200)

        t_a1.refresh_from_db()
        self.assertEqual(t_a1.occupied_seats_count, 4)
        self.assertEqual(t_a1.available_seats_count, 0)
        self.assertEqual(t_a1.status, DiningTable.Status.OCCUPIED)

        # Third group of 1 must be rejected
        s3, l3, _ = self._create_group_session(t_a1, guest_count=1, name='Group C', leader='Charlie')
        resp_3 = self._submit_group_order(t_a1, s3, l3, self.item_a)
        self.assertEqual(resp_3.status_code, 400)
        self.assertEqual(s3.seat_allocations.filter(status='ACTIVE').count(), 0)

    # TEST 9
    def test_09_failed_order_submission_does_not_allocate_seats(self):
        t_a1 = self.tables_a[0]
        sess, ldr, _ = self._create_group_session(t_a1, guest_count=2, name='Empty Cart Group')
        c = Client()
        c.cookies[f'rms_session_{t_a1.id}'] = sess.session_token
        c.cookies[f'rms_member_{t_a1.id}'] = ldr.member_token
        # Empty cart -> fails with 400
        resp = c.post(
            reverse('tables:group_submit_order', args=[t_a1.table_number]) + f"?token={t_a1.qr_token}",
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(t_a1.occupied_seats_count, 0)
        self.assertEqual(sess.seat_allocations.filter(status='ACTIVE').count(), 0)

    # TEST 10
    def test_10_additional_food_in_same_session_does_not_double_allocate_seats(self):
        t_a1 = self.tables_a[0]
        sess, ldr, _ = self._create_group_session(t_a1, guest_count=2, name='Repeat Order Group')
        self.assertEqual(self._submit_group_order(t_a1, sess, ldr, self.item_a, qty=1).status_code, 200)
        self.assertEqual(t_a1.occupied_seats_count, 2)

        # Second order in same session
        self.assertEqual(self._submit_group_order(t_a1, sess, ldr, self.item_a, qty=2).status_code, 200)
        t_a1.refresh_from_db()
        self.assertEqual(t_a1.occupied_seats_count, 2)
        self.assertEqual(sess.seat_allocations.filter(status='ACTIVE').count(), 2)

    # TEST 11
    def test_11_payment_does_not_automatically_release_seats(self):
        t_a1 = self.tables_a[0]
        sess, ldr, _ = self._create_group_session(t_a1, guest_count=2, name='Pay Stay Group')
        self.assertEqual(self._submit_group_order(t_a1, sess, ldr, self.item_a, qty=1).status_code, 200)
        invoice = sess.invoices.first()
        self.assertIsNotNone(invoice)

        # Staff records full payment
        c_a = Client()
        c_a.force_login(self.admin_a)
        resp = c_a.post(
            reverse('billing:process_payment', args=[invoice.id]),
            {'amount': str(invoice.total_amount), 'payment_method': 'CASH', 'tendered_amount': str(invoice.total_amount)},
        )
        self.assertEqual(resp.status_code, 302)
        invoice.refresh_from_db()
        self.assertEqual(invoice.status, Invoice.Status.PAID)

        # Seats remain occupied until explicit departure/session closure
        t_a1.refresh_from_db()
        self.assertEqual(t_a1.occupied_seats_count, 2)

    # TEST 12
    def test_12_closing_one_group_releases_only_that_groups_seats(self):
        t_a1 = self.tables_a[0]
        s1, l1, _ = self._create_group_session(t_a1, guest_count=2, name='Group A')
        s2, l2, _ = self._create_group_session(t_a1, guest_count=2, name='Group B')
        self._submit_group_order(t_a1, s1, l1, self.item_a)
        self._submit_group_order(t_a1, s2, l2, self.item_a)

        s1.close_session(reason="Group A departed")
        t_a1.refresh_from_db()
        self.assertEqual(s1.seat_allocations.filter(status='ACTIVE').count(), 0)
        self.assertEqual(s2.seat_allocations.filter(status='ACTIVE').count(), 2)
        self.assertEqual(t_a1.occupied_seats_count, 2)
        self.assertEqual(t_a1.status, DiningTable.Status.PARTIALLY_OCCUPIED)

    # TEST 13
    def test_13_regenerated_qr_invalidates_previous_token(self):
        t_a1 = self.tables_a[0]
        old_token = t_a1.qr_token
        t_a1.regenerate_qr_token(performed_by=self.admin_a)
        self.assertNotEqual(t_a1.qr_token, old_token)

        c = Client()
        self.assertEqual(c.get(f"/table/{old_token}/").status_code, 410)
        self.assertEqual(c.get(f"/tables/{t_a1.table_number}/order/?token={old_token}").status_code, 410)
        self.assertEqual(c.get(f"/table/{t_a1.qr_token}/").status_code, 302)

    # TEST 14
    def test_14_parcel_orders_do_not_affect_table_occupancy(self):
        from parcel.models import ParcelSettings
        t_a1 = self.tables_a[0]
        self.assertEqual(t_a1.occupied_seats_count, 0)
        parcel_settings, _ = ParcelSettings.objects.get_or_create(restaurant=self.rest_a)
        order, _ = create_parcel_order_transaction(
            restaurant=self.rest_a,
            parcel_settings=parcel_settings,
            customer_name='Parcel Customer',
            customer_phone='9999999999',
            payment_method='CASH',
            idempotency_key='mt-parcel-test-14',
            pos_items=[{'menu_item_id': self.item_a.id, 'quantity': 2}],
            order_type=Order.OrderType.PARCEL_PICKUP,
        )
        self.assertIsNone(order.table)
        t_a1.refresh_from_db()
        self.assertEqual(t_a1.occupied_seats_count, 0)
        self.assertEqual(t_a1.status, DiningTable.Status.AVAILABLE)

    # TEST 15
    def test_15_db_constraint_prevents_double_booking_same_seat(self):
        t_a1 = self.tables_a[0]
        seat_1 = t_a1.seats.get(seat_number=1)
        s1, _, _ = self._create_group_session(t_a1, guest_count=1, name='G1')
        s2, _, _ = self._create_group_session(t_a1, guest_count=1, name='G2')

        SessionSeatAllocation.objects.create(session=s1, seat=seat_1, status=SessionSeatAllocation.AllocationStatus.ACTIVE)
        with self.assertRaises(IntegrityError):
            SessionSeatAllocation.objects.create(session=s2, seat=seat_1, status=SessionSeatAllocation.AllocationStatus.ACTIVE)

    # TEST 16
    def test_16_realtime_occupancy_websocket_isolated_per_restaurant(self):
        async def _check():
            # Admin A connects to Restaurant A occupancy WS -> allowed
            comm_a = WebsocketCommunicator(application, f"/ws/tables/occupancy/{self.rest_a.id}/")
            comm_a.scope['user'] = self.admin_a
            connected_a, _ = await comm_a.connect()
            self.assertTrue(connected_a)
            await comm_a.disconnect()

            # Admin A tries to connect to Restaurant B occupancy WS -> rejected
            comm_cross = WebsocketCommunicator(application, f"/ws/tables/occupancy/{self.rest_b.id}/")
            comm_cross.scope['user'] = self.admin_a
            connected_cross, _ = await comm_cross.connect()
            self.assertFalse(connected_cross)

        async_to_sync(_check)()

    # TEST 17
    def test_17_deactivating_restaurant_a_does_not_affect_restaurant_b(self):
        emp_inactive = User.objects.create_user(
            username='emp_inactive_a',
            password='StrongPass!123',
            role=User.Role.WAITER,
            restaurant=self.rest_a,
            is_active=False,
        )
        c_sa = Client()
        c_sa.force_login(self.superadmin)
        resp = c_sa.post(reverse('superadmin:restaurant_toggle_status', args=[self.rest_a.id]), {'action': 'deactivate'})
        self.assertEqual(resp.status_code, 302)
        self.rest_a.refresh_from_db()
        self.assertEqual(self.rest_a.status, Restaurant.RestaurantStatus.INACTIVE)

        # Restaurant A QR blocked (403); Restaurant B QR still works (200)
        pub = Client()
        self.assertEqual(pub.get(f"/tables/{self.tables_a[0].table_number}/order/?token={self.tables_a[0].qr_token}").status_code, 403)
        self.assertEqual(pub.get(f"/tables/{self.tables_b[0].table_number}/order/?token={self.tables_b[0].qr_token}").status_code, 200)

        # Reactivate Restaurant A -> independently deactivated employee stays inactive
        c_sa.post(reverse('superadmin:restaurant_toggle_status', args=[self.rest_a.id]), {'action': 'activate'})
        emp_inactive.refresh_from_db()
        self.assertFalse(emp_inactive.is_active)

    # TEST 18
    def test_18_table_transfer_restricted_to_same_restaurant(self):
        t_a1 = self.tables_a[0]
        t_a2 = self.tables_a[1]
        t_b1 = self.tables_b[0]
        sess, ldr, _ = self._create_group_session(t_a1, guest_count=2, name='Transfer Group')
        self._submit_group_order(t_a1, sess, ldr, self.item_a)

        # Cross-tenant transfer fails
        with self.assertRaises(PermissionError):
            transfer_session_to_table(sess.id, t_b1.id, self.admin_a, reason="Cross-tenant attempt")

        # Same-restaurant transfer succeeds atomically
        log = transfer_session_to_table(sess.id, t_a2.id, self.admin_a, reason="Guest requested window seat")
        self.assertEqual(log.from_table_id, t_a1.id)
        self.assertEqual(log.to_table_id, t_a2.id)
        t_a1.refresh_from_db()
        t_a2.refresh_from_db()
        self.assertEqual(t_a1.occupied_seats_count, 0)
        self.assertEqual(t_a2.occupied_seats_count, 2)

    # TEST 19
    def test_19_historical_orders_and_bills_remain_after_table_deactivation(self):
        t_a1 = self.tables_a[0]
        sess, ldr, _ = self._create_group_session(t_a1, guest_count=2, name='History Group')
        self._submit_group_order(t_a1, sess, ldr, self.item_a)
        order_id = sess.orders.first().id
        invoice_id = sess.invoices.first().id
        sess.close_session()

        t_a1.is_active = False
        t_a1.save(update_fields=['is_active'])
        self.assertTrue(Order.objects.filter(id=order_id).exists())
        self.assertTrue(Invoice.objects.filter(id=invoice_id).exists())

    # TEST 20
    def test_20_table_combination_and_qr_management_workflows(self):
        t_a1 = self.tables_a[0]
        t_a2 = self.tables_a[1]
        combo = create_table_combination(self.rest_a, 'Banquet A', [t_a1.id, t_a2.id], self.admin_a)
        self.assertEqual(combo.combined_capacity, 8)
        dissolve_table_combination(combo.id, self.rest_a, self.admin_a)
        combo.refresh_from_db()
        self.assertFalse(combo.is_active)

        c_a = Client()
        c_a.force_login(self.admin_a)
        dl = c_a.get(reverse('tables:table_qr_download', args=[t_a1.id]))
        self.assertEqual(dl.status_code, 200)
        self.assertEqual(dl['Content-Type'], 'image/png')
