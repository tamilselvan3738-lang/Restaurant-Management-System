import hashlib
import hmac
import json
import os
import threading
import uuid
from decimal import Decimal

from asgiref.sync import async_to_sync
from channels.testing import WebsocketCommunicator
from django.db import close_old_connections
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import Restaurant, User
from billing.models import Invoice, Payment
from kitchen.models import KitchenStaffProfile
from menu.models import Category, MenuItem, MenuItemCustomization
from orders.models import Order, OrderStatusHistory, ServingTask
from orders.services import OrderTransitionError
from parcel.models import (
    PackagingItem,
    PackagingUsage,
    ParcelCartSession,
    ParcelPackingSession,
    ParcelPickupVerification,
    ParcelQRConfiguration,
    ParcelSettings,
)
from parcel.services import (
    cancel_parcel_order,
    complete_parcel_packing,
    create_parcel_order_transaction,
    deduct_packaging_for_order,
    transition_parcel_order_status,
    verify_and_complete_parcel_pickup,
)
from restaurant_management.asgi import application
from tables.models import CustomerSession, DiningTable, RestaurantSeat, ServiceRequest, SessionSeatAllocation


class ParcelQRSystemTests(TestCase):
    """Covers all 22 automated requirements for the independent Parcel QR Ordering System."""

    def setUp(self):
        self.client = Client()
        self.rest_a = Restaurant.objects.create(name="Midnight Kitchen A")
        self.rest_b = Restaurant.objects.create(name="Crimson Cafe B")

        self.admin_a = User.objects.create_user(
            username="parcel_admin_a", password="Password123!", role=User.Role.ADMIN, restaurant=self.rest_a
        )
        self.admin_b = User.objects.create_user(
            username="parcel_admin_b", password="Password123!", role=User.Role.ADMIN, restaurant=self.rest_b
        )
        self.chef_a = User.objects.create_user(
            username="parcel_chef_a", password="Password123!", role=User.Role.CHEF, restaurant=self.rest_a
        )
        KitchenStaffProfile.objects.create(
            user=self.chef_a, restaurant=self.rest_a, can_accept_orders=True, can_reject_orders=True, can_update_status=True, can_mark_ready=True
        )
        self.cashier_a = User.objects.create_user(
            username="parcel_cashier_a", password="Password123!", role=User.Role.CASHIER, restaurant=self.rest_a
        )
        self.waiter_a = User.objects.create_user(
            username="parcel_waiter_a", password="Password123!", role=User.Role.WAITER, restaurant=self.rest_a
        )

        # Dine-In tables that MUST remain completely untouched by parcel orders
        self.table_a1 = DiningTable.objects.create(
            restaurant=self.rest_a, table_number="T-501", capacity=4, status=DiningTable.Status.AVAILABLE
        )
        self.cat_a = Category.objects.create(restaurant=self.rest_a, name="Biryani", display_order=1)
        self.cat_b = Category.objects.create(restaurant=self.rest_b, name="B-Soups", display_order=1)

        self.dish_a = MenuItem.objects.create(
            restaurant=self.rest_a,
            category=self.cat_a,
            name="Royal Parcel Biryani",
            price=Decimal("200.00"),
            diet_type="NON_VEG",
            is_available=True,
            is_available_for_parcel=True,
        )
        self.size_large = MenuItemCustomization.objects.create(
            restaurant=self.rest_a,
            menu_item=self.dish_a,
            option_type=MenuItemCustomization.OptionType.SIZE,
            name="Family Pack",
            price_delta=Decimal("100.00"),
        )
        self.addon_raita = MenuItemCustomization.objects.create(
            restaurant=self.rest_a,
            menu_item=self.dish_a,
            option_type=MenuItemCustomization.OptionType.ADDON,
            name="Extra Raita",
            price_delta=Decimal("30.00"),
        )
        self.dish_unavail = MenuItem.objects.create(
            restaurant=self.rest_a,
            category=self.cat_a,
            name="Saffron Kheer",
            price=Decimal("120.00"),
            is_available=True,
            is_available_for_parcel=False,  # Dine-in ON, Parcel OFF!
        )
        self.dish_b = MenuItem.objects.create(
            restaurant=self.rest_b,
            category=self.cat_b,
            name="B Tomato Soup",
            price=Decimal("90.00"),
            is_available=True,
            is_available_for_parcel=True,
        )

        self.qr_a = ParcelQRConfiguration.get_or_create_for_restaurant(self.rest_a, user=self.admin_a)
        self.qr_b = ParcelQRConfiguration.get_or_create_for_restaurant(self.rest_b, user=self.admin_b)
        self.settings_a = ParcelSettings.get_for_restaurant(self.rest_a)
        self.settings_a.packaging_charge_mode = ParcelSettings.PackagingChargeMode.PER_ORDER
        self.settings_a.packaging_fee = Decimal("20.00")
        self.settings_a.save()

        self.pkg_box = PackagingItem.objects.create(
            restaurant=self.rest_a,
            name="750ml Kraft Box",
            sku="BOX-750",
            available_quantity=10,
            minimum_stock=3,
            purchase_cost=Decimal("5.00"),
            customer_charge=Decimal("10.00"),
        )

    # 1, 2, 3, 5: Parcel QR entry, invalid/revoked/deactivated rejection, zero table prompts
    def test_01_02_03_05_qr_entry_validation_and_no_table_prompts(self):
        resp = self.client.get(reverse('parcel:qr_entry', args=[self.qr_a.token]))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Midnight Kitchen A")
        self.assertContains(resp, "Royal Parcel Biryani")
        self.assertNotContains(resp, "Saffron Kheer")  # Parcel disabled item hidden cleanly
        self.assertNotContains(resp, "B Tomato Soup")  # Other restaurant item hidden
        self.assertNotContains(resp, "Select Your Table")
        # Uses Table QR menu styling/layout without the Dine-In Service assistance option
        self.assertContains(resp, "customer-header")
        self.assertContains(resp, "cat-scroll-track")
        self.assertContains(resp, "dish-card")
        self.assertNotContains(resp, "serviceAssistanceModal")
        self.assertNotContains(resp, "navServiceBtn")

        # Invalid token rejected
        self.assertEqual(self.client.get(reverse('parcel:qr_entry', args=['invalid-token-999'])).status_code, 404)

        # Deactivated QR rejected (403)
        self.qr_a.is_active = False
        self.qr_a.save(update_fields=['is_active'])
        self.assertEqual(self.client.get(reverse('parcel:qr_entry', args=[self.qr_a.token])).status_code, 403)

        # Regenerating revokes old token explicitly (410 Gone)
        old_token = self.qr_a.token
        self.qr_a.is_active = True
        self.qr_a.save(update_fields=['is_active'])
        new_token = self.qr_a.regenerate_token(actor=self.admin_a)
        self.assertEqual(self.client.get(reverse('parcel:qr_entry', args=[old_token])).status_code, 410)
        self.assertEqual(self.client.get(reverse('parcel:qr_entry', args=[new_token])).status_code, 200)

    # 4: Tenant isolation across admin & ops
    def test_04_cross_restaurant_tenant_isolation(self):
        order_a = self._place_sample_parcel_order()
        self.client.login(username="parcel_admin_b", password="Password123!")
        self.assertEqual(self.client.get(reverse('parcel:order_detail', args=[order_a.id])).status_code, 404)
        self.assertEqual(self.client.get(reverse('parcel:packing_detail', args=[order_a.id])).status_code, 404)

    # 6, 7, 8, 9, 10, 11, 12, 13: Pure backend cart calculation, no dine-in side effects, idempotency
    def test_06_to_13_cart_pricing_no_dinein_touch_and_idempotency(self):
        # Attempt to add Parcel-disabled item -> rejected 400
        bad_add = self.client.post(
            reverse('parcel:cart_api', args=[self.qr_a.token]),
            data=json.dumps({'action': 'add', 'menu_item_id': self.dish_unavail.id, 'quantity': 1}),
            content_type='application/json',
        )
        self.assertEqual(bad_add.status_code, 400)

        # Add customized dish: 200 base + 100 size + 30 addon = 330 x 2 = 660.00 subtotal + 20.00 packaging
        add_resp = self.client.post(
            reverse('parcel:cart_api', args=[self.qr_a.token]),
            data=json.dumps({
                'action': 'add',
                'menu_item_id': self.dish_a.id,
                'quantity': 2,
                'size_option_id': self.size_large.id,
                'addon_ids': [self.addon_raita.id],
                'special_instructions': 'Extra hot',
            }),
            content_type='application/json',
        )
        self.assertEqual(add_resp.status_code, 200)
        payload = add_resp.json()
        self.assertEqual(Decimal(payload['subtotal']), Decimal('660.00'))
        self.assertEqual(Decimal(payload['packaging_charge']), Decimal('20.00'))

        # Submit checkout with tamper-injected bogus price fields (ignored by backend) & fixed idempotency key
        idem = str(uuid.uuid4())
        post_data = {
            'customer_name': 'Arjun Nair',
            'customer_phone': '+91 9876543210',
            'payment_method': 'UPI',
            'idempotency_key': idem,
            'subtotal': '1.00',  # attacker tamper attempt
            'total_amount': '1.00',
        }
        r1 = self.client.post(reverse('parcel:checkout', args=[self.qr_a.token]), post_data)
        self.assertEqual(r1.status_code, 302)
        order = Order.objects.get(idempotency_key=idem)
        self.assertEqual(order.subtotal_amount, Decimal('660.00'))
        self.assertEqual(order.packaging_charge_amount, Decimal('20.00'))
        self.assertEqual(order.order_type, Order.OrderType.PARCEL_PICKUP)

        # Duplicate checkout with same idempotency_key does not create a 2nd order
        create_parcel_order_transaction(
            restaurant=self.rest_a,
            parcel_settings=self.settings_a,
            customer_name='Arjun Nair',
            customer_phone='9876543210',
            payment_method='UPI',
            idempotency_key=idem,
            pos_items=[{'menu_item_id': self.dish_a.id, 'quantity': 1}],
        )
        self.assertEqual(Order.objects.filter(idempotency_key=idem).count(), 1)

        # CRITICAL RULE VERIFICATION (Section 2): zero tables/seats/sessions/waiters/serving_tasks created or modified!
        self.table_a1.refresh_from_db()
        self.assertEqual(self.table_a1.status, DiningTable.Status.AVAILABLE)
        self.assertEqual(CustomerSession.objects.count(), 0)
        self.assertEqual(SessionSeatAllocation.objects.count(), 0)
        self.assertEqual(ServiceRequest.objects.count(), 0)
        self.assertEqual(ServingTask.objects.count(), 0)
        self.assertIsNone(order.table)
        self.assertIsNone(order.session)
        self.assertIsNone(order.assigned_waiter)

    def _place_sample_parcel_order(self):
        cart = ParcelCartSession.objects.create(restaurant=self.rest_a, qr_config=self.qr_a)
        order, _ = create_parcel_order_transaction(
            restaurant=self.rest_a,
            parcel_settings=self.settings_a,
            customer_name="Meera Patel",
            customer_phone="9988776655",
            payment_method="CASH",
            idempotency_key=str(uuid.uuid4()),
            pos_items=[{'menu_item_id': self.dish_a.id, 'quantity': 1}],
            qr_source='PARCEL_QR',
        )
        return order

    # 14, 15, 16, 17, 18, 20: Kitchen -> Packing -> Packaging Deduction -> Pickup Code -> Handover & Payment independence
    def test_14_to_20_full_kitchen_packing_pickup_and_payment_independence(self):
        order = self._place_sample_parcel_order()
        self.assertEqual(order.status, Order.Status.RECEIVED_BY_KITCHEN)

        # Customer tracking HTML & JSON endpoints must both render cleanly without error
        track_resp = self.client.get(reverse('parcel:customer_track', args=[order.customer_tracking_token]))
        self.assertEqual(track_resp.status_code, 200)
        self.assertContains(track_resp, order.order_number)
        self.assertContains(track_resp, "Parcel Pickup")
        track_live = self.client.get(reverse('parcel:customer_track_live', args=[order.customer_tracking_token]))
        self.assertEqual(track_live.status_code, 200)

        # Waiter cannot touch parcel orders
        with self.assertRaises(OrderTransitionError):
            transition_parcel_order_status(order.id, Order.Status.ACCEPTED, self.waiter_a)

        # Kitchen accepts & cooks -> marks ready -> transitions to READY_FOR_PACKING (not Waiter READY)
        transition_parcel_order_status(order.id, Order.Status.ACCEPTED, self.chef_a)
        transition_parcel_order_status(order.id, Order.Status.PREPARING, self.chef_a)
        transition_parcel_order_status(order.id, Order.Status.READY_FOR_PACKING, self.chef_a)

        # Kitchen cannot mark PACKED
        with self.assertRaises(OrderTransitionError):
            transition_parcel_order_status(order.id, Order.Status.PACKED, self.chef_a)

        # Mandatory packing checks enforced
        with self.assertRaises(OrderTransitionError):
            complete_parcel_packing(order.id, self.admin_a, checklist_data={'items_verified': False})

        # Complete packing + atomic packaging stock deduction (10 -> 8)
        complete_parcel_packing(
            order.id,
            self.admin_a,
            checklist_data={
                'items_verified': True,
                'quantities_verified': True,
                'containers_verified': True,
                'seal_applied': True,
                'final_inspection_passed': True,
            },
            package_count=2,
            usage_entries=[{'packaging_item_id': self.pkg_box.id, 'quantity': 2}],
            mark_ready_for_pickup=True,
        )
        self.pkg_box.refresh_from_db()
        self.assertEqual(self.pkg_box.available_quantity, 8)
        # Re-running deduction with same order/item is idempotent (still 8!)
        deduct_packaging_for_order(order, self.admin_a, [{'packaging_item_id': self.pkg_box.id, 'quantity': 2}])
        self.pkg_box.refresh_from_db()
        self.assertEqual(self.pkg_box.available_quantity, 8)

        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.READY_FOR_PICKUP)
        verification = ParcelPickupVerification.objects.get(order=order)
        raw_code = verification.get_customer_code()
        self.assertTrue(len(raw_code) >= 8)

        # Waiter cannot verify pickup
        with self.assertRaises(OrderTransitionError):
            verify_and_complete_parcel_pickup(order.id, raw_code, self.waiter_a)

        # Wrong code fails cleanly
        with self.assertRaises(OrderTransitionError):
            verify_and_complete_parcel_pickup(order.id, "BAD-CODE", self.cashier_a)

        # Valid code marks HANDED_OVER (and stays HANDED_OVER because invoice is still UNPAID!)
        verify_and_complete_parcel_pickup(order.id, raw_code, self.cashier_a)
        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.HANDED_OVER)

        # Code cannot be reused!
        with self.assertRaises(OrderTransitionError):
            verify_and_complete_parcel_pickup(order.id, raw_code, self.cashier_a)

        # Now settle payment -> invoice PAID transitions already-handed-over order to COMPLETED cleanly
        inv = order.invoices.first()
        Payment.objects.create(
            restaurant=self.rest_a,
            invoice=inv,
            payment_method=Payment.PaymentMethod.CASH,
            amount=inv.total_amount,
            status=Payment.Status.COMPLETED,
            cashier=self.cashier_a,
        )
        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.COMPLETED)

    # 19: Fail-closed gateway webhook signature & amount verification + replay prevention
    @override_settings(PARCEL_PAYMENT_WEBHOOK_SECRET='super-secret-hmac-key')
    def test_19_secure_webhook_verification_and_idempotency(self):
        order = self._place_sample_parcel_order()
        inv = order.invoices.first()
        body = json.dumps({
            'order_number': order.order_number,
            'amount': str(inv.total_amount),
            'status': 'CAPTURED',
            'payment_id': 'pay_xyz123',
        }).encode('utf-8')
        good_sig = hmac.new(b'super-secret-hmac-key', body, hashlib.sha256).hexdigest()

        # Forged signature fails closed with 401
        bad = self.client.post(
            reverse('parcel:payment_webhook'),
            data=body,
            content_type='application/json',
            HTTP_X_PARCEL_SIGNATURE='forged',
            HTTP_X_WEBHOOK_EVENT_ID='evt-1',
        )
        self.assertEqual(bad.status_code, 401)
        inv.refresh_from_db()
        self.assertEqual(inv.status, Invoice.Status.UNPAID)

        # Valid signature succeeds; order remains RECEIVED_BY_KITCHEN (payment doesn't fake fulfilment!)
        ok = self.client.post(
            reverse('parcel:payment_webhook'),
            data=body,
            content_type='application/json',
            HTTP_X_PARCEL_SIGNATURE=good_sig,
            HTTP_X_WEBHOOK_EVENT_ID='evt-1',
        )
        self.assertEqual(ok.status_code, 200)
        inv.refresh_from_db()
        order.refresh_from_db()
        self.assertEqual(inv.status, Invoice.Status.PAID)
        self.assertEqual(order.status, Order.Status.RECEIVED_BY_KITCHEN)

        # Duplicate webhook event ID is idempotent (only 1 Payment row)
        dup = self.client.post(
            reverse('parcel:payment_webhook'),
            data=body,
            content_type='application/json',
            HTTP_X_PARCEL_SIGNATURE=good_sig,
            HTTP_X_WEBHOOK_EVENT_ID='evt-1',
        )
        self.assertFalse(dup.json()['created'])
        self.assertEqual(Payment.objects.filter(webhook_event_id='evt-1').count(), 1)

    # 21: Cancellation policy, stock restoration only if unused, & zero table release
    def test_21_cancellation_policy_packaging_restore_and_refund_flag(self):
        order = self._place_sample_parcel_order()
        inv = order.invoices.first()
        Payment.objects.create(
            restaurant=self.rest_a, invoice=inv, payment_method='UPI', amount=inv.total_amount, status='COMPLETED', cashier=self.cashier_a
        )
        deduct_packaging_for_order(order, self.admin_a, [{'packaging_item_id': self.pkg_box.id, 'quantity': 3}])
        self.pkg_box.refresh_from_db()
        self.assertEqual(self.pkg_box.available_quantity, 7)

        # Cancelling BEFORE packing restores unused packaging stock (7 -> 10) & flags refund pending
        cancel_parcel_order(order.id, is_customer=True, reason="Customer changed plans")
        self.pkg_box.refresh_from_db()
        inv.refresh_from_db()
        self.assertEqual(self.pkg_box.available_quantity, 10)
        self.assertEqual(inv.refund_status, 'PENDING')
        self.table_a1.refresh_from_db()
        self.assertEqual(self.table_a1.status, DiningTable.Status.AVAILABLE)

    # Admin QR Download PNG & PDF + Reports + POS
    def test_admin_qr_downloads_reports_and_cashier_pos(self):
        self.client.login(username="parcel_admin_a", password="Password123!")
        self.assertEqual(self.client.get(reverse('parcel:qr_download_png')).status_code, 200)
        self.assertEqual(self.client.get(reverse('parcel:qr_download_pdf'))['Content-Type'], 'application/pdf')
        self.assertEqual(self.client.get(reverse('parcel:reports')).status_code, 200)

        # Cashier creates Walk-In Parcel order via POS
        self.client.logout()
        self.client.login(username="parcel_cashier_a", password="Password123!")
        r_pos = self.client.post(
            reverse('parcel:cashier_pos'),
            {
                'customer_name': 'Walk-In Guest',
                'customer_phone': '9112233445',
                'payment_method': 'CASH',
                'mark_paid': 'on',
                'idempotency_key': str(uuid.uuid4()),
                f'qty_{self.dish_a.id}': '2',
            },
        )
        self.assertEqual(r_pos.status_code, 302)
        pos_ord = Order.objects.get(qr_source='CASHIER_POS')
        self.assertEqual(pos_ord.order_type, Order.OrderType.PARCEL_PICKUP)
        self.assertIsNone(pos_ord.table)
        self.assertEqual(pos_ord.invoices.first().status, Invoice.Status.PAID)

    def test_parcel_customer_cancel_allowed_before_cooking_and_removed_after_cooking_starts(self):
        c = Client()
        c.post(
            reverse('parcel:cart_api', args=[self.qr_a.token]),
            data=json.dumps({'action': 'add', 'menu_item_id': self.dish_a.id, 'quantity': 1}),
            content_type='application/json',
        )
        r_chk = c.post(
            reverse('parcel:checkout', args=[self.qr_a.token]),
            {
                'customer_name': 'Cancel Check Guest',
                'customer_phone': '9988776655',
                'payment_method': 'CASH',
                'idempotency_key': str(uuid.uuid4()),
            },
        )
        self.assertEqual(r_chk.status_code, 302)
        order = Order.objects.filter(customer_name='Cancel Check Guest', order_type=Order.OrderType.PARCEL_PICKUP).first()
        self.assertIsNotNone(order)

        track_url = reverse('parcel:customer_track', args=[order.customer_tracking_token])
        track_live_url = reverse('parcel:customer_track_live', args=[order.customer_tracking_token])
        menu_url = reverse('parcel:qr_entry', args=[self.qr_a.token])

        # 1. Placed & Accepted (before cooking started): Cancel option MUST appear on menu and tracking pages
        transition_parcel_order_status(order.id, Order.Status.ACCEPTED, self.chef_a)
        r_track_pre = c.get(track_url)
        self.assertEqual(r_track_pre.status_code, 200)
        self.assertTrue(r_track_pre.context['can_cancel'])
        self.assertNotContains(r_track_pre, 'id="parcelCancelBox" class="mt-3 d-none"')
        self.assertTrue(c.get(track_live_url).json()['can_cancel'])

        r_menu_pre = c.get(menu_url)
        self.assertEqual(r_menu_pre.status_code, 200)
        self.assertContains(r_menu_pre, order.order_number)
        self.assertNotContains(r_menu_pre, 'parcel-mini-cancel-wrap d-none')

        # 2. Admin / Kitchen clicks Start Cooking (PREPARING): Cancel option removed immediately & POST rejected
        transition_parcel_order_status(order.id, Order.Status.PREPARING, self.chef_a)
        r_track_post = c.get(track_url)
        self.assertEqual(r_track_post.status_code, 200)
        self.assertFalse(r_track_post.context['can_cancel'])
        self.assertContains(r_track_post, 'id="parcelCancelBox" class="mt-3 d-none"')
        live_after = c.get(track_live_url).json()
        self.assertFalse(live_after['can_cancel'])
        self.assertTrue(live_after['cooking_started'])

        r_menu_post = c.get(menu_url)
        self.assertContains(r_menu_post, 'parcel-mini-cancel-wrap d-none')

        c.post(reverse('parcel:customer_cancel', args=[order.customer_tracking_token]), {'reason': 'Changed mind'})
        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.PREPARING)

        # 3. Direct cancellation BEFORE Start Cooking works cleanly on Parcel
        order2, _ = create_parcel_order_transaction(
            restaurant=self.rest_a,
            parcel_settings=self.settings_a,
            customer_name="Pre Cook Cancel",
            customer_phone="9876543211",
            payment_method="CASH",
            idempotency_key="pre-cook-cancel-1",
            pos_items=[{'menu_item_id': self.dish_a.id, 'quantity': 1}],
        )
        c.post(reverse('parcel:customer_cancel', args=[order2.customer_tracking_token]), {'reason': 'Wrong pickup time'})
        order2.refresh_from_db()
        self.assertEqual(order2.status, Order.Status.CANCELLED)


class ParcelConcurrencyAndWebSocketTests(TransactionTestCase):
    """Concurrency & WebSocket authorization tests for Parcel Pickup, Stock Deduction, & Tracking."""

    def setUp(self):
        self.rest = Restaurant.objects.create(name="Concurrent Bistro")
        self.admin = User.objects.create_user(username="c_admin", password="Password123!", role=User.Role.ADMIN, restaurant=self.rest)
        self.cashier = User.objects.create_user(username="c_cashier", password="Password123!", role=User.Role.CASHIER, restaurant=self.rest)
        self.cat = Category.objects.create(restaurant=self.rest, name="Combos")
        self.dish = MenuItem.objects.create(restaurant=self.rest, category=self.cat, name="Parcel Meal", price=Decimal("100.00"))
        self.settings = ParcelSettings.get_for_restaurant(self.rest)
        self.pkg = PackagingItem.objects.create(restaurant=self.rest, name="Meal Bag", sku="BAG-1", available_quantity=5)

    def test_ws_parcel_tracking_rejects_bad_token_and_accepts_valid(self):
        order, _ = create_parcel_order_transaction(
            restaurant=self.rest,
            parcel_settings=self.settings,
            customer_name="WS Customer",
            customer_phone="9000011111",
            payment_method="CASH",
            idempotency_key="ws-parcel-1",
            pos_items=[{'menu_item_id': self.dish.id, 'quantity': 1}],
        )

        async def run():
            comm_ok = WebsocketCommunicator(
                application,
                f"/ws/parcel/tracking/{order.customer_tracking_token}/",
                headers=[(b"origin", b"http://localhost")],
            )
            ok, _ = await comm_ok.connect()
            self.assertTrue(ok)
            await comm_ok.disconnect()

            comm_bad = WebsocketCommunicator(
                application,
                "/ws/parcel/tracking/fake-tracking-token/",
                headers=[(b"origin", b"http://localhost")],
            )
            bad, _ = await comm_bad.connect()
            self.assertFalse(bad)

        async_to_sync(run)()

    def test_concurrent_pickup_and_idempotent_deduction(self):
        order, _ = create_parcel_order_transaction(
            restaurant=self.rest,
            parcel_settings=self.settings,
            customer_name="Race Customer",
            customer_phone="9000022222",
            payment_method="CASH",
            idempotency_key="race-parcel-1",
            pos_items=[{'menu_item_id': self.dish.id, 'quantity': 1}],
        )
        deduct_packaging_for_order(order, self.admin, [{'packaging_item_id': self.pkg.id, 'quantity': 2}])
        self.pkg.refresh_from_db()
        self.assertEqual(self.pkg.available_quantity, 3)

        transition_parcel_order_status(order.id, Order.Status.ACCEPTED, self.admin)
        transition_parcel_order_status(order.id, Order.Status.PREPARING, self.admin)
        transition_parcel_order_status(order.id, Order.Status.READY_FOR_PACKING, self.admin)
        complete_parcel_packing(
            order.id,
            self.admin,
            checklist_data={
                'items_verified': True,
                'quantities_verified': True,
                'containers_verified': True,
                'seal_applied': True,
                'final_inspection_passed': True,
            },
            mark_ready_for_pickup=True,
        )
        code = ParcelPickupVerification.objects.get(order=order).get_customer_code()
        results = []

        def attempt_pickup():
            try:
                close_old_connections()
                verify_and_complete_parcel_pickup(order.id, code, self.cashier)
                results.append('ok')
            except OrderTransitionError as exc:
                results.append(exc.code)
            except Exception as exc:
                results.append(f"{type(exc).__name__}:{exc}")
            finally:
                close_old_connections()

        t1 = threading.Thread(target=attempt_pickup)
        t2 = threading.Thread(target=attempt_pickup)
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        self.assertEqual(results.count('ok'), 1, f"Concurrent pickup results: {results}")
        self.assertEqual(len(results), 2)
