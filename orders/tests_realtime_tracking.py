from decimal import Decimal
from unittest.mock import patch

from asgiref.sync import async_to_sync
from channels.testing import WebsocketCommunicator
from django.test import Client, TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import Restaurant, User
from billing.models import Invoice, Payment
from kitchen.models import KitchenNotification, KitchenStaffProfile, KitchenStation
from menu.models import Category, MenuItem
from orders.models import (
    Order,
    OrderBatch,
    OrderItem,
    OrderNotification,
    OrderStatusHistory,
    ServingTask,
)
from orders.services import (
    OrderTransitionError,
    accept_order_atomically,
    estimate_order_preparation_time,
    mark_order_item_unavailable,
    register_new_order_submission,
    report_order_preparation_delay,
    transition_item_status,
    transition_order_status,
    transition_serving_task,
)
from restaurant_management.asgi import application
from tables.models import CustomerSession, DiningTable, WaiterTableAssignment


class RealTimeOrderTrackingTests(TestCase):
    """Comprehensive verification of the complete Growwpark Real-Time Order Tracking System."""

    def setUp(self):
        self.client = Client()
        self.restaurant_a = Restaurant.objects.create(name="Atelier Bistro A")
        self.restaurant_b = Restaurant.objects.create(name="Rival Cafe B")

        self.admin_a = User.objects.create_user(
            username="admin_a",
            password="Password123!",
            role=User.Role.ADMIN,
            restaurant=self.restaurant_a,
            first_name="Elena",
            last_name="Vance",
        )
        self.admin_b = User.objects.create_user(
            username="admin_b",
            password="Password123!",
            role=User.Role.ADMIN,
            restaurant=self.restaurant_b,
        )

        self.chef_a = User.objects.create_user(
            username="chef_a",
            password="Password123!",
            role=User.Role.CHEF,
            restaurant=self.restaurant_a,
            first_name="Marcus",
            last_name="Chef",
            availability_status=User.AvailabilityStatus.AVAILABLE,
        )
        self.chef_b = User.objects.create_user(
            username="chef_b",
            password="Password123!",
            role=User.Role.CHEF,
            restaurant=self.restaurant_b,
            first_name="Other",
            last_name="Chef",
        )

        self.station_a = KitchenStation.objects.create(
            restaurant=self.restaurant_a,
            name="Hot Pass",
            is_active=True,
        )
        self.chef_profile_a = KitchenStaffProfile.objects.create(
            user=self.chef_a,
            restaurant=self.restaurant_a,
            designation=KitchenStaffProfile.Designation.CHEF,
            assigned_station=self.station_a,
            can_view_all_orders=True,
            can_accept_orders=True,
            can_update_status=True,
            can_mark_ready=True,
            can_cancel_items=True,
            can_request_order_cancel=True,
            can_report_unavailable=True,
        )
        KitchenStaffProfile.objects.create(
            user=self.chef_b,
            restaurant=self.restaurant_b,
            designation=KitchenStaffProfile.Designation.CHEF,
            can_view_all_orders=True,
            can_accept_orders=True,
            can_update_status=True,
            can_mark_ready=True,
        )

        self.waiter_a = User.objects.create_user(
            username="waiter_a",
            password="Password123!",
            role=User.Role.WAITER,
            restaurant=self.restaurant_a,
            first_name="Liam",
            last_name="Server",
            availability_status=User.AvailabilityStatus.AVAILABLE,
        )
        self.waiter_backup = User.objects.create_user(
            username="waiter_backup",
            password="Password123!",
            role=User.Role.WAITER,
            restaurant=self.restaurant_a,
            first_name="Aria",
            last_name="Runner",
            availability_status=User.AvailabilityStatus.AVAILABLE,
        )
        self.waiter_b = User.objects.create_user(
            username="waiter_b",
            password="Password123!",
            role=User.Role.WAITER,
            restaurant=self.restaurant_b,
        )
        self.cashier_a = User.objects.create_user(
            username="cashier_a",
            password="Password123!",
            role=User.Role.CASHIER,
            restaurant=self.restaurant_a,
        )

        self.table_a1 = DiningTable.objects.create(
            restaurant=self.restaurant_a,
            table_number="T-101",
            capacity=4,
            status=DiningTable.Status.OCCUPIED,
        )
        self.table_a2 = DiningTable.objects.create(
            restaurant=self.restaurant_a,
            table_number="T-102",
            capacity=4,
            status=DiningTable.Status.AVAILABLE,
        )
        self.table_b1 = DiningTable.objects.create(
            restaurant=self.restaurant_b,
            table_number="T-201",
            capacity=4,
        )

        WaiterTableAssignment.objects.create(
            waiter=self.waiter_a,
            table=self.table_a1,
            restaurant=self.restaurant_a,
            is_active=True,
        )

        self.cat_a = Category.objects.create(
            restaurant=self.restaurant_a,
            name="Signatures",
            display_order=1,
        )
        self.cat_b = Category.objects.create(
            restaurant=self.restaurant_b,
            name="B-Signatures",
            display_order=1,
        )
        self.dish_1 = MenuItem.objects.create(
            restaurant=self.restaurant_a,
            name="Truffle Risotto",
            category=self.cat_a,
            price=Decimal("24.00"),
            preparation_time=18,
            is_available=True,
        )
        self.dish_2 = MenuItem.objects.create(
            restaurant=self.restaurant_a,
            name="Artisan Espresso",
            category=self.cat_a,
            price=Decimal("6.00"),
            preparation_time=5,
            is_available=True,
        )
        self.dish_b = MenuItem.objects.create(
            restaurant=self.restaurant_b,
            name="Rival Soup",
            category=self.cat_b,
            price=Decimal("10.00"),
            preparation_time=10,
            is_available=True,
        )

        self.session_a1 = CustomerSession.objects.create(
            restaurant=self.restaurant_a,
            table=self.table_a1,
            session_name="Group Alpha",
            customer_name="Alice",
            guest_count=2,
        )
        self.session_a2 = CustomerSession.objects.create(
            restaurant=self.restaurant_a,
            table=self.table_a1,
            session_name="Group Beta",
            customer_name="Bob",
            guest_count=2,
        )
        self.session_b1 = CustomerSession.objects.create(
            restaurant=self.restaurant_b,
            table=self.table_b1,
            session_name="Group B",
            customer_name="Charlie",
            guest_count=2,
        )

        self.order_a = self._make_order(
            restaurant=self.restaurant_a,
            table=self.table_a1,
            session=self.session_a1,
            customer_name="Alice",
            items=[(self.dish_1, 1), (self.dish_2, 2)],
        )
        self.order_b = self._make_order(
            restaurant=self.restaurant_b,
            table=self.table_b1,
            session=self.session_b1,
            customer_name="Charlie",
            items=[(self.dish_b, 1)],
        )

    def _make_order(self, restaurant, table, session, customer_name, items):
        order = Order.objects.create(
            restaurant=restaurant,
            order_type=Order.OrderType.DINE_IN,
            table=table,
            session=session,
            customer_name=customer_name,
            status=Order.Status.PLACED,
        )
        batch = OrderBatch.objects.create(
            restaurant=restaurant,
            order=order,
            batch_number=1,
            batch_type=OrderBatch.BatchType.INITIAL,
            submitted_by_name=customer_name,
            status=Order.Status.PLACED,
        )
        for menu_item, qty in items:
            OrderItem.objects.create(
                order=order,
                batch=batch,
                batch_number=1,
                menu_item=menu_item,
                quantity=qty,
                unit_price=menu_item.price,
                status=OrderItem.ItemStatus.PENDING,
            )
        order.calculate_totals(save=True)
        register_new_order_submission(order, batch=batch, actor_name=customer_name)
        return Order.objects.get(id=order.id)

    # 1. Customer QR order initial status -> PLACED -> RECEIVED
    def test_01_initial_submission_sets_received_and_eta_and_batch(self):
        self.assertEqual(self.order_a.status, Order.Status.RECEIVED)
        self.assertIsNotNone(self.order_a.received_at)
        self.assertGreaterEqual(self.order_a.estimated_prep_minutes, 15)
        self.assertEqual(self.order_a.batches.count(), 1)
        self.assertTrue(
            OrderStatusHistory.objects.filter(order=self.order_a, to_status=Order.Status.RECEIVED).exists()
        )
        self.assertTrue(
            OrderNotification.objects.filter(
                order=self.order_a,
                target_role=OrderNotification.TargetRole.CUSTOMER,
                event_type='ORDER_RECEIVED',
            ).exists()
        )

    # 2 & 3. Chef accepts -> ACCEPTED; Start Cooking -> PREPARING; valid sequential progression
    def test_02_03_chef_accepts_and_starts_cooking(self):
        self.client.login(username="chef_a", password="Password123!")
        resp = self.client.post(
            reverse('chef:order_accept', args=[self.order_a.id]),
            {'stage': 'ACCEPTED'},
        )
        self.assertEqual(resp.status_code, 302)
        self.order_a.refresh_from_db()
        self.assertEqual(self.order_a.status, Order.Status.ACCEPTED)
        self.assertEqual(self.order_a.accepted_by, self.chef_a)
        self.assertIsNotNone(self.order_a.accepted_at)

        resp2 = self.client.post(
            reverse('chef:order_status', args=[self.order_a.id]),
            {'status': Order.Status.PREPARING},
        )
        self.assertEqual(resp2.status_code, 302)
        self.order_a.refresh_from_db()
        self.assertEqual(self.order_a.status, Order.Status.PREPARING)
        self.assertIsNotNone(self.order_a.cooking_started_at)
        self.assertTrue(
            OrderStatusHistory.objects.filter(order=self.order_a, to_status=Order.Status.PREPARING).exists()
        )

    # 4. Two chefs racing to accept same order (atomic concurrency control)
    def test_04_two_chefs_atomic_acceptance_prevents_double_claim(self):
        chef_a2 = User.objects.create_user(
            username="chef_a2",
            password="Password123!",
            role=User.Role.CHEF,
            restaurant=self.restaurant_a,
        )
        order, changed = accept_order_atomically(self.order_a.id, self.chef_a, mode='accept_only')
        self.assertTrue(changed)
        self.assertEqual(order.accepted_by, self.chef_a)

        with self.assertRaises(OrderTransitionError) as ctx:
            accept_order_atomically(self.order_a.id, chef_a2, mode='accept_only')
        self.assertEqual(ctx.exception.http_status, 409)

    # 5. Item-level PARTIALLY_READY recalculation when 1 of 2 items marked READY
    def test_05_partial_ready_recalculation_when_one_item_ready(self):
        accept_order_atomically(self.order_a.id, self.chef_a, mode='accept_and_start')
        it1, it2 = list(self.order_a.items.order_by('id'))
        transition_item_status(it2.id, OrderItem.ItemStatus.READY, self.chef_a)

        self.order_a.refresh_from_db()
        self.assertEqual(self.order_a.status, Order.Status.PARTIALLY_READY)
        self.assertIsNotNone(self.order_a.partially_ready_at)

    # 6. All items marked READY -> Order READY + auto ServingTask created and assigned
    def test_06_all_items_ready_transitions_order_and_assigns_waiter_task(self):
        accept_order_atomically(self.order_a.id, self.chef_a, mode='accept_and_start')
        for item in self.order_a.items.all():
            transition_item_status(item.id, OrderItem.ItemStatus.READY, self.chef_a)

        self.order_a.refresh_from_db()
        self.assertEqual(self.order_a.status, Order.Status.READY)
        self.assertEqual(self.order_a.assigned_waiter, self.waiter_a)

        task = ServingTask.objects.get(order=self.order_a)
        self.assertEqual(task.status, ServingTask.TaskStatus.READY_FOR_PICKUP)
        self.assertEqual(task.assigned_waiter, self.waiter_a)

    # 7 & 8. Unassigned waiter scenario & Waiter full progression COLLECTED -> OUT_FOR_SERVING -> SERVED
    def test_07_08_unassigned_fallback_and_waiter_serving_lifecycle(self):
        # Create order on table_a2 with NO WaiterTableAssignment and NO waiter if deactivated
        self.waiter_a.is_on_duty = False
        self.waiter_a.availability_status = User.AvailabilityStatus.OFF_DUTY
        self.waiter_a.save(update_fields=['is_on_duty', 'availability_status'])
        self.waiter_backup.is_on_duty = False
        self.waiter_backup.availability_status = User.AvailabilityStatus.OFF_DUTY
        self.waiter_backup.save(update_fields=['is_on_duty', 'availability_status'])

        sess_unassigned = CustomerSession.objects.create(
            restaurant=self.restaurant_a,
            table=self.table_a2,
            session_name="Solo Guest",
            customer_name="Dana",
        )
        ord_unassigned = self._make_order(
            restaurant=self.restaurant_a,
            table=self.table_a2,
            session=sess_unassigned,
            customer_name="Dana",
            items=[(self.dish_2, 1)],
        )
        accept_order_atomically(ord_unassigned.id, self.chef_a, mode='accept_and_start')
        transition_order_status(ord_unassigned.id, Order.Status.READY, self.chef_a)
        task = ServingTask.objects.get(order=ord_unassigned)
        self.assertEqual(
            task.status,
            ServingTask.TaskStatus.WAITING_UNASSIGNED,
            f"Got {task.status} assigned={task.assigned_waiter} all_waiters={list(User.objects.filter(restaurant=self.restaurant_a, role=User.Role.WAITER).values_list('username', 'availability_status', 'is_on_duty'))}",
        )
        self.assertTrue(
            OrderNotification.objects.filter(
                order=ord_unassigned,
                target_role=OrderNotification.TargetRole.ADMIN,
                event_type='SERVING_UNASSIGNED',
            ).exists()
        )

        # Waiter comes back online, claims & progresses task through all steps
        self.waiter_backup.is_on_duty = True
        self.waiter_backup.availability_status = User.AvailabilityStatus.AVAILABLE
        self.waiter_backup.save(update_fields=['is_on_duty', 'availability_status'])
        transition_serving_task(task.id, 'accept_pickup', self.waiter_backup)
        transition_serving_task(task.id, 'collect', self.waiter_backup)
        transition_serving_task(task.id, 'out_for_serving', self.waiter_backup)
        transition_serving_task(
            task.id,
            'serve',
            self.waiter_backup,
            confirm_group_name='Solo Guest',
        )
        ord_unassigned.refresh_from_db()
        task.refresh_from_db()
        self.assertEqual(task.status, ServingTask.TaskStatus.SERVED)
        self.assertEqual(ord_unassigned.status, Order.Status.SERVED)
        self.assertIsNotNone(ord_unassigned.collected_at)
        self.assertIsNotNone(ord_unassigned.out_for_serving_at)
        self.assertIsNotNone(ord_unassigned.served_at)

    # 9. Invalid transition rejection + Waiter cannot serve BEFORE collected
    def test_09_invalid_transitions_and_serve_before_collect_rejected(self):
        # Cannot jump PLACED/RECEIVED straight to SERVED
        with self.assertRaises(OrderTransitionError):
            transition_order_status(self.order_a.id, Order.Status.SERVED, self.admin_a)

        accept_order_atomically(self.order_a.id, self.chef_a, mode='accept_and_start')
        transition_order_status(self.order_a.id, Order.Status.READY, self.chef_a)
        task = ServingTask.objects.get(order=self.order_a)

        # Waiter cannot serve directly from READY_FOR_PICKUP without collect + out_for_serving
        with self.assertRaises(OrderTransitionError):
            transition_serving_task(task.id, 'serve', self.waiter_a)

    # 10. Multi-batch extra food ordering preserves single session Order and tracks batches independently
    def test_10_extra_food_batch_tracks_independently_under_single_order(self):
        accept_order_atomically(self.order_a.id, self.chef_a, mode='accept_and_start')
        for item in self.order_a.items.all():
            transition_item_status(item.id, OrderItem.ItemStatus.READY, self.chef_a)
        task1 = ServingTask.objects.get(order=self.order_a)
        transition_serving_task(task1.id, 'accept_pickup', self.waiter_a)
        transition_serving_task(task1.id, 'collect', self.waiter_a)
        transition_serving_task(task1.id, 'out_for_serving', self.waiter_a)
        transition_serving_task(task1.id, 'serve', self.waiter_a, confirm_group_name='Group Alpha')

        # Add extra batch 2
        batch2 = OrderBatch.objects.create(
            restaurant=self.restaurant_a,
            order=self.order_a,
            batch_number=2,
            batch_type=OrderBatch.BatchType.ADDITIONAL,
            submitted_by_name="Alice",
            status=Order.Status.PLACED,
        )
        OrderItem.objects.create(
            order=self.order_a,
            batch=batch2,
            batch_number=2,
            is_extra=True,
            menu_item=self.dish_2,
            quantity=1,
            unit_price=self.dish_2.price,
            status=OrderItem.ItemStatus.PENDING,
        )
        self.order_a.calculate_totals(save=True)
        register_new_order_submission(self.order_a, batch=batch2, actor_name="Alice")

        self.order_a.refresh_from_db()
        batch2.refresh_from_db()
        self.assertEqual(Order.objects.filter(session=self.session_a1).count(), 1)
        self.assertEqual(self.order_a.batches.count(), 2)
        self.assertEqual(batch2.status, Order.Status.RECEIVED)
        # Combined order status drops from SERVED back to PARTIALLY_SERVED until batch 2 catches up
        self.assertEqual(self.order_a.status, Order.Status.PARTIALLY_SERVED)

    # 11. Preparation delay reporting updates ETA & notifies customer + admin
    def test_11_preparation_delay_report_updates_eta_and_notifies(self):
        accept_order_atomically(self.order_a.id, self.chef_a, mode='accept_and_start')
        old_eta = self.order_a.estimated_prep_minutes
        order = report_order_preparation_delay(
            self.order_a.id,
            self.chef_a,
            reason="Wood oven recharging",
            additional_minutes=12,
        )
        self.assertTrue(order.is_preparation_delayed)
        self.assertEqual(order.delay_reason, "Wood oven recharging")
        self.assertEqual(order.estimated_prep_minutes, old_eta + 12)
        self.assertTrue(
            OrderNotification.objects.filter(
                order=order,
                target_role=OrderNotification.TargetRole.CUSTOMER,
                event_type='ORDER_DELAYED',
            ).exists()
        )
        self.assertTrue(
            OrderNotification.objects.filter(
                order=order,
                target_role=OrderNotification.TargetRole.ADMIN,
                event_type='ORDER_DELAYED',
            ).exists()
        )

    # 12 & 13. Item unavailable marks item UNAVAILABLE, recalculates order & invoice totals cleanly
    def test_12_13_unavailable_item_recalculates_order_and_invoice_without_deleting_item(self):
        invoice = Invoice.objects.create(
            restaurant=self.restaurant_a,
            session=self.session_a1,
            order=self.order_a,
            customer_name="Alice",
        )
        invoice.recalculate(save=True)
        initial_total = invoice.total_amount

        accept_order_atomically(self.order_a.id, self.chef_a, mode='accept_and_start')
        expensive_item = self.order_a.items.get(menu_item=self.dish_1)
        mark_order_item_unavailable(expensive_item.id, self.chef_a, reason="Truffle ran out")

        expensive_item.refresh_from_db()
        self.order_a.refresh_from_db()
        invoice.refresh_from_db()
        self.assertEqual(expensive_item.status, OrderItem.ItemStatus.UNAVAILABLE)
        self.assertEqual(self.order_a.items.count(), 2)  # Item record preserved for audit!
        self.assertLess(self.order_a.total_amount, initial_total)
        self.assertEqual(invoice.subtotal, self.order_a.subtotal)

    # 14. Customer cancellation allowed before cooking start, removed & blocked once Start Cooking is clicked
    def test_14_customer_item_cancellation_and_order_totals(self):
        sess_url = reverse('tables:customer_order_status', args=[self.table_a1.table_number, self.order_a.id])
        shop_url = reverse('tables:customer_shop', args=[self.table_a1.table_number])
        # Set customer cookie to authorize session A1
        self.client.cookies[f'rms_session_{self.table_a1.id}'] = self.session_a1.session_token
        it2 = self.order_a.items.get(menu_item=self.dish_2)

        # Before cooking start -> Cancel options are visible on order & shop pages
        page_before = self.client.get(sess_url)
        self.assertEqual(page_before.status_code, 200)
        self.assertTrue(page_before.context['can_cancel_order'])
        shop_before = self.client.get(shop_url)
        self.assertEqual(shop_before.status_code, 200)
        self.assertNotContains(shop_before, 'id="shopOrderCancelWrap-%d" class="d-none"' % self.order_a.id)

        resp = self.client.post(
            reverse('tables:customer_cancel_item', args=[self.table_a1.table_number, self.order_a.id, it2.id]),
            {'reason': 'Changed mind'},
        )
        self.assertIn(resp.status_code, [200, 302])
        it2.refresh_from_db()
        self.assertEqual(it2.status, OrderItem.ItemStatus.CANCELLED)

        # Now Admin/Kitchen clicks Start Cooking -> Cancel options are removed in UI, JSON, & blocked on backend
        accept_order_atomically(self.order_a.id, self.chef_a, mode='accept_and_start')
        page_after = self.client.get(sess_url)
        self.assertEqual(page_after.status_code, 200)
        self.assertFalse(page_after.context['can_cancel_order'])
        self.assertContains(page_after, 'id="cancelEntireOrderWrap" class="d-none"')
        self.assertNotContains(page_after, 'onclick="openCancelItemModal(')

        live_json = self.client.get(reverse('tables:customer_order_status_live', args=[self.table_a1.table_number, self.order_a.id])).json()
        self.assertFalse(live_json['can_cancel'])
        self.assertTrue(live_json['cooking_started'])

        shop_live = self.client.get(reverse('tables:customer_shop_live', args=[self.table_a1.table_number])).json()
        self.assertFalse(shop_live['orders'][0]['can_cancel'])

        it1 = self.order_a.items.get(menu_item=self.dish_1)
        resp_block_item = self.client.post(
            reverse('tables:customer_cancel_item', args=[self.table_a1.table_number, self.order_a.id, it1.id]),
            {'reason': 'Too long'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(resp_block_item.status_code, 400)
        it1.refresh_from_db()
        self.assertEqual(it1.status, OrderItem.ItemStatus.COOKING)

        resp_block_order = self.client.post(
            reverse('tables:customer_cancel_order', args=[self.table_a1.table_number, self.order_a.id]),
            {'reason': 'Too long'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(resp_block_order.status_code, 400)
        self.order_a.refresh_from_db()
        self.assertEqual(self.order_a.status, Order.Status.PREPARING)

    # 15 & 16. Cross-tenant & cross-customer-session isolation
    def test_15_16_tenant_and_customer_session_isolation(self):
        # Rival restaurant B chef cannot access or accept restaurant A's order
        self.client.login(username="chef_b", password="Password123!")
        resp_ajax = self.client.post(
            reverse('chef:order_accept', args=[self.order_a.id]),
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertIn(resp_ajax.status_code, [403, 404])
        resp = self.client.post(reverse('chef:order_accept', args=[self.order_a.id]))
        self.assertEqual(resp.status_code, 302)
        self.order_a.refresh_from_db()
        self.assertIsNone(self.order_a.accepted_by)

        # Missing session cookie cannot access Group Alpha's tracking API
        c_anon = Client()
        resp_missing = c_anon.get(
            reverse('tables:customer_order_status_live', args=[self.table_a1.table_number, self.order_a.id])
        )
        self.assertEqual(resp_missing.status_code, 403)

        # Group Beta's cookie on same table cannot view Group Alpha's live order status!
        c_beta = Client()
        c_beta.cookies[f'rms_session_{self.table_a1.id}'] = self.session_a2.session_token
        resp_beta = c_beta.get(
            reverse('tables:customer_order_status_live', args=[self.table_a1.table_number, self.order_a.id])
        )
        self.assertEqual(resp_beta.status_code, 403)

    # 17. Role permission enforcement
    def test_17_role_permission_enforcement(self):
        # Chef cannot access waiter serving dashboard
        self.client.login(username="chef_a", password="Password123!")
        resp = self.client.get(reverse('orders:waiter_serving'))
        self.assertIn(resp.status_code, [302, 403])

        # Waiter cannot execute emergency manual override
        self.client.logout()
        self.client.login(username="waiter_a", password="Password123!")
        resp_ovr = self.client.post(
            reverse('orders:manual_override', args=[self.order_a.id]),
            {'status': Order.Status.SERVED, 'reason': 'Attempted bypass'},
        )
        self.assertIn(resp_ovr.status_code, [302, 403])
        self.order_a.refresh_from_db()
        self.assertEqual(self.order_a.status, Order.Status.RECEIVED)

    # 18. Emergency manual override requires reason and audits permanently
    def test_18_admin_manual_override_requires_reason_and_audits(self):
        self.client.login(username="admin_a", password="Password123!")
        # Missing reason fails cleanly with 400 JSON
        resp_bad = self.client.post(
            reverse('orders:manual_override', args=[self.order_a.id]),
            {'status': Order.Status.SERVED, 'reason': ''},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(resp_bad.status_code, 400)

        # Valid override succeeds and records permanent audit entry
        resp_ok = self.client.post(
            reverse('orders:manual_override', args=[self.order_a.id]),
            {'status': Order.Status.SERVED, 'reason': 'Kitchen POS outage verified served'},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(resp_ok.status_code, 200)
        self.order_a.refresh_from_db()
        self.assertEqual(self.order_a.status, Order.Status.SERVED)
        hist = OrderStatusHistory.objects.filter(
            order=self.order_a,
            to_status=Order.Status.SERVED,
            is_manual_override=True,
        ).first()
        self.assertIsNotNone(hist)
        self.assertIn("Kitchen POS outage", hist.reason)

    # 19. Idempotency & duplicate webhook/action prevention
    def test_19_idempotency_key_prevents_duplicate_transitions_and_notifications(self):
        key = "idem-accept-123"
        accept_order_atomically(self.order_a.id, self.chef_a, mode='accept_only')
        o1, changed1 = transition_order_status(
            self.order_a.id,
            Order.Status.PREPARING,
            self.chef_a,
            idempotency_key=key,
        )
        o2, changed2 = transition_order_status(
            self.order_a.id,
            Order.Status.PREPARING,
            self.chef_a,
            idempotency_key=key,
        )
        self.assertTrue(changed1)
        self.assertFalse(changed2)
        self.assertEqual(
            OrderStatusHistory.objects.filter(order=self.order_a, idempotency_key=key).count(),
            1,
        )

    # 20. Payment completion does NOT fake SERVED food status
    def test_20_payment_does_not_auto_mark_preparing_order_served(self):
        accept_order_atomically(self.order_a.id, self.chef_a, mode='accept_and_start')
        inv = Invoice.objects.create(
            restaurant=self.restaurant_a,
            session=self.session_a1,
            order=self.order_a,
            customer_name="Alice",
        )
        inv.recalculate(save=True)
        Payment.objects.create(
            restaurant=self.restaurant_a,
            invoice=inv,
            amount=inv.total_amount,
            payment_method=Payment.PaymentMethod.CREDIT_CARD,
            status=Payment.Status.COMPLETED,
            cashier=self.cashier_a,
        )
        self.order_a.refresh_from_db()
        self.assertEqual(self.order_a.status, Order.Status.PREPARING)
        self.assertIsNone(self.order_a.served_at)

    # 21. Realistic Prep Time Estimation scales with item prep time & kitchen load
    def test_21_prep_time_estimation_scales_with_dishes_and_workload(self):
        est_single, _ = estimate_order_preparation_time(self.order_a, save=False)
        self.assertGreaterEqual(est_single, 18)

        # Add two more busy kitchen orders -> estimated prep increases
        for idx in range(2):
            extra_sess = CustomerSession.objects.create(
                restaurant=self.restaurant_a,
                table=self.table_a2,
                session_name=f"Rush {idx}",
                customer_name="Rush Guest",
            )
            extra_ord = Order.objects.create(
                restaurant=self.restaurant_a,
                order_type=Order.OrderType.DINE_IN,
                table=self.table_a2,
                session=extra_sess,
                status=Order.Status.PREPARING,
            )
            OrderItem.objects.create(order=extra_ord, menu_item=self.dish_1, quantity=2, unit_price=self.dish_1.price)

        est_busy, _ = estimate_order_preparation_time(self.order_a, save=False)
        self.assertGreater(est_busy, est_single)

    # 22. Polling APIs & Admin Live Monitor views return expected structure & UI
    def test_22_polling_endpoints_and_ui_pages_render_cleanly(self):
        # Customer live status page + polling JSON
        c_cust = Client()
        c_cust.cookies[f'rms_session_{self.table_a1.id}'] = self.session_a1.session_token
        r_page = c_cust.get(reverse('tables:customer_order_status', args=[self.table_a1.table_number, self.order_a.id]))
        self.assertEqual(r_page.status_code, 200)
        self.assertContains(r_page, "Live Food Order Tracking")
        self.assertNotContains(r_page, 'http-equiv="refresh"')

        r_json = c_cust.get(reverse('tables:customer_order_status_live', args=[self.table_a1.table_number, self.order_a.id]))
        self.assertEqual(r_json.status_code, 200)
        data = r_json.json()
        self.assertEqual(len(data['timeline']), 8)
        self.assertIn('estimated_prep_minutes', data)
        self.assertIn('batches', data)

        # Staff views (Admin + Waiter + Chef)
        self.client.login(username="admin_a", password="Password123!")
        self.assertEqual(self.client.get(reverse('orders:list')).status_code, 200)
        self.assertEqual(self.client.get(reverse('orders:monitor_live_api')).status_code, 200)
        self.assertEqual(self.client.get(reverse('orders:detail', args=[self.order_a.id])).status_code, 200)
        self.assertEqual(self.client.get(reverse('orders:waiter_serving')).status_code, 200)
        self.assertEqual(self.client.get(reverse('orders:waiter_serving_poll')).status_code, 200)


class RealTimeWebSocketTests(TransactionTestCase):
    """Verify authorized ASGI WebSocket consumers reject unauthorized connections and connect cleanly."""

    def setUp(self):
        self.restaurant = Restaurant.objects.create(name="WS Bistro")
        self.table = DiningTable.objects.create(restaurant=self.restaurant, table_number="T-77", capacity=4)
        self.session = CustomerSession.objects.create(
            restaurant=self.restaurant,
            table=self.table,
            session_name="WS Group",
            customer_name="WS Guest",
        )
        self.waiter = User.objects.create_user(
            username="ws_waiter",
            password="Password123!",
            role=User.Role.WAITER,
            restaurant=self.restaurant,
        )
        self.customer_user = User.objects.create_user(
            username="ws_nonstaff",
            password="Password123!",
            role=User.Role.CUSTOMER,
            restaurant=self.restaurant,
        )

    def test_ws_customer_tracking_auth_and_isolation(self):
        async def run():
            # Valid table + session_token connects
            comm_ok = WebsocketCommunicator(
                application,
                f"/ws/tracking/order/{self.table.table_number}/{self.session.session_token}/",
                headers=[(b"origin", b"http://localhost")],
            )
            connected, _ = await comm_ok.connect()
            self.assertTrue(connected)
            await comm_ok.disconnect()

            # Invalid session_token is rejected (close code 4403)
            comm_bad = WebsocketCommunicator(
                application,
                f"/ws/tracking/order/{self.table.table_number}/wrongtoken999/",
                headers=[(b"origin", b"http://localhost")],
            )
            connected_bad, code = await comm_bad.connect()
            self.assertFalse(connected_bad)

        async_to_sync(run)()

    def test_ws_staff_tracking_requires_authorized_staff_for_tenant(self):
        async def run():
            # Anonymous refused
            comm_anon = WebsocketCommunicator(
                application,
                f"/ws/tracking/staff/{self.restaurant.id}/",
                headers=[(b"origin", b"http://localhost")],
            )
            ok_anon, _ = await comm_anon.connect()
            self.assertFalse(ok_anon)

            # Customer role refused
            comm_cust = WebsocketCommunicator(
                application,
                f"/ws/tracking/staff/{self.restaurant.id}/",
                headers=[(b"origin", b"http://localhost")],
            )
            comm_cust.scope['user'] = self.customer_user
            ok_cust, _ = await comm_cust.connect()
            self.assertFalse(ok_cust)

            # Valid Waiter for same restaurant allowed
            comm_staff = WebsocketCommunicator(
                application,
                f"/ws/tracking/staff/{self.restaurant.id}/",
                headers=[(b"origin", b"http://localhost")],
            )
            comm_staff.scope['user'] = self.waiter
            ok_staff, _ = await comm_staff.connect()
            self.assertTrue(ok_staff)
            await comm_staff.disconnect()

        async_to_sync(run)()
