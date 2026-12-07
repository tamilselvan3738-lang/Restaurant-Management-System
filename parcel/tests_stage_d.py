from datetime import date, timedelta
from decimal import Decimal
import json

from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import Restaurant, User
from kitchen.models import KitchenNotification
from menu.models import (
    Category,
    FoodCombo,
    FoodComboItem,
    Ingredient,
    MenuItem,
    MenuItemCustomization,
    MenuItemIngredient,
)
from orders.models import Order, OrderCancellationLog
from orders.services import accept_order_atomically
from parcel.models import (
    DeliveryAssignment,
    ParcelPickupVerification,
    ParcelQRConfiguration,
    ParcelSettings,
    PickupSlot,
)
from parcel.services import (
    cancel_parcel_order,
    complete_parcel_packing,
    create_parcel_order_transaction,
    regenerate_pickup_code,
    transition_parcel_order_status,
)
from superadmin.models import RestaurantConfig


class StageDMenuRecipesParcelAndDeliveryTests(TestCase):
    def setUp(self):
        self.rest = Restaurant.objects.create(name="Saffron House", code="SAFFRON")
        self.rest_b = Restaurant.objects.create(name="Other House", code="OTHER")

        self.admin = User.objects.create_user(
            username="saf_admin",
            password="Password123!",
            role=User.Role.ADMIN,
            restaurant=self.rest,
        )
        self.chef = User.objects.create_user(
            username="saf_chef",
            password="Password123!",
            role=User.Role.CHEF,
            restaurant=self.rest,
        )
        self.packer = User.objects.create_user(
            username="saf_packer",
            password="Password123!",
            role=User.Role.PACKING,
            restaurant=self.rest,
        )
        self.rider = User.objects.create_user(
            username="saf_rider",
            password="Password123!",
            role=User.Role.DELIVERY,
            restaurant=self.rest,
        )
        self.other_rider = User.objects.create_user(
            username="other_rider",
            password="Password123!",
            role=User.Role.DELIVERY,
            restaurant=self.rest_b,
        )

        self.cat = Category.objects.create(restaurant=self.rest, name="Mains")
        self.dish = MenuItem.objects.create(
            restaurant=self.rest,
            category=self.cat,
            name="Paneer Butter Masala",
            price=Decimal("250.00"),
            is_available=True,
            is_available_for_parcel=True,
        )
        self.rice = MenuItem.objects.create(
            restaurant=self.rest,
            category=self.cat,
            name="Jeera Rice",
            price=Decimal("120.00"),
            is_available=True,
            is_available_for_parcel=True,
        )
        self.naan = MenuItem.objects.create(
            restaurant=self.rest,
            category=self.cat,
            name="Butter Naan",
            price=Decimal("50.00"),
            is_available=True,
            is_available_for_parcel=True,
        )

        self.ing = Ingredient.objects.create(
            restaurant=self.rest,
            name="Paneer Block",
            unit="kg",
            current_stock=Decimal("2.00"),
            low_stock_threshold=Decimal("1.00"),
        )

        self.qr_cfg = ParcelQRConfiguration.get_or_create_for_restaurant(self.rest, user=self.admin)
        self.p_settings = ParcelSettings.get_for_restaurant(self.rest)
        self.rest_cfg = RestaurantConfig.get_config(self.rest)
        self.rest_cfg.delivery_enabled = True
        self.rest_cfg.delivery_fee = Decimal("40.00")
        self.rest_cfg.delivery_free_above = Decimal("500.00")
        self.rest_cfg.delivery_min_order = Decimal("100.00")
        self.rest_cfg.delivery_radius_km = Decimal("8.00")
        self.rest_cfg.require_delivery_otp = True
        self.rest_cfg.save()

    def test_customization_crud_recipe_linking_and_auto_stock_deduction(self):
        self.client.force_login(self.admin)

        # Add customization
        resp_cust = self.client.post(reverse('menu:item_customizations', args=[self.dish.id]), {
            'action': 'add',
            'option_type': 'SIZE',
            'name': 'Family Bowl',
            'price_delta': '120.00',
        })
        self.assertEqual(resp_cust.status_code, 302)
        opt = MenuItemCustomization.objects.get(menu_item=self.dish, name='Family Bowl')

        # Link recipe ingredient (0.75 kg per dish)
        resp_rec = self.client.post(reverse('menu:item_recipes', args=[self.dish.id]), {
            'action': 'add',
            'ingredient_id': self.ing.id,
            'quantity_required': '0.75',
        })
        self.assertEqual(resp_rec.status_code, 302)
        self.assertTrue(MenuItemIngredient.objects.filter(menu_item=self.dish, ingredient=self.ing).exists())

        # Create parcel order with 2x Paneer Butter Masala -> expects 1.50 kg deducted (2.00 -> 0.50 <= threshold 1.00!)
        order, _ = create_parcel_order_transaction(
            restaurant=self.rest,
            parcel_settings=self.p_settings,
            customer_name="Recipe Tester",
            customer_phone="+919876543210",
            payment_method="CASH",
            idempotency_key="recipe-test-1",
            pos_items=[{'menu_item_id': self.dish.id, 'quantity': 2}],
        )
        transition_parcel_order_status(order.id, Order.Status.ACCEPTED, self.chef)

        self.ing.refresh_from_db()
        self.assertEqual(self.ing.current_stock, Decimal("0.50"))
        self.assertTrue(KitchenNotification.objects.filter(restaurant=self.rest, title__icontains="Low Ingredient Stock").exists())

        # Second transition to PREPARING is idempotent (must NOT double deduct)
        transition_parcel_order_status(order.id, Order.Status.PREPARING, self.chef)
        self.ing.refresh_from_db()
        self.assertEqual(self.ing.current_stock, Decimal("0.50"))

        # Toggle & delete customization cleanly
        self.client.post(reverse('menu:item_customizations', args=[self.dish.id]), {'action': 'toggle', 'option_id': opt.id})
        opt.refresh_from_db()
        self.assertFalse(opt.is_active)

    def test_parcel_combo_checkout_pickup_qr_regenerate_and_cancel_totals(self):
        combo = FoodCombo.objects.create(restaurant=self.rest, name="Royal Meal Box", price=Decimal("320.00"), is_available=True)
        FoodComboItem.objects.create(combo=combo, menu_item=self.dish, quantity=1)
        FoodComboItem.objects.create(combo=combo, menu_item=self.rice, quantity=1)
        FoodComboItem.objects.create(combo=combo, menu_item=self.naan, quantity=2)

        menu_resp = self.client.get(reverse('parcel:qr_entry', args=[self.qr_cfg.token]))
        self.assertEqual(menu_resp.status_code, 200)
        self.assertContains(menu_resp, "Royal Meal Box")

        # Add combo to parcel cart via API
        add_resp = self.client.post(
            reverse('parcel:cart_api', args=[self.qr_cfg.token]),
            json.dumps({'action': 'add', 'combo_id': combo.id, 'quantity': 1}),
            content_type='application/json',
        )
        self.assertEqual(add_resp.status_code, 200)
        self.assertEqual(add_resp.json()['subtotal'], '320.00')

        # Checkout creates takeaway order with combo header + component items
        co_resp = self.client.post(reverse('parcel:checkout', args=[self.qr_cfg.token]), {
            'customer_name': 'Combo Guest',
            'customer_phone': '+919988776655',
            'payment_method': 'CASH',
            'idempotency_key': 'combo-parcel-1',
        })
        self.assertEqual(co_resp.status_code, 302)
        order = Order.objects.get(idempotency_key='combo-parcel-1')
        self.assertTrue(order.items.filter(is_combo_header=True, combo=combo).exists())
        self.assertEqual(order.items.filter(is_combo_component=True, combo=combo).count(), 3)

        # Progress through kitchen & packing -> Ready for Pickup
        transition_parcel_order_status(order.id, Order.Status.ACCEPTED, self.chef)
        transition_parcel_order_status(order.id, Order.Status.READY_FOR_PACKING, self.chef)
        complete_parcel_packing(
            order.id,
            self.packer,
            {'items_verified': True, 'quantities_verified': True, 'containers_verified': True, 'seal_applied': True, 'final_inspection_passed': True},
        )
        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.READY_FOR_PICKUP)

        # Pickup QR PNG endpoint serves valid image
        qr_resp = self.client.get(reverse('parcel:customer_pickup_qr', args=[order.customer_tracking_token]))
        self.assertEqual(qr_resp.status_code, 200)
        self.assertEqual(qr_resp['Content-Type'], 'image/png')

        # Expired code regeneration
        ver = ParcelPickupVerification.objects.get(order=order)
        old_hash = ver.code_hash
        ver.expires_at = timezone.now() - timedelta(minutes=10)
        ver.save(update_fields=['expires_at'])
        _, new_code = regenerate_pickup_code(order.id, self.packer)
        ver.refresh_from_db()
        self.assertNotEqual(ver.code_hash, old_hash)
        self.assertGreater(ver.expires_at, timezone.now())

        # Cancellation records accurate deducted subtotal & zeroes total
        order2, _ = create_parcel_order_transaction(
            restaurant=self.rest,
            parcel_settings=self.p_settings,
            customer_name="Cancel Totals Guest",
            customer_phone="+919911223344",
            payment_method="CASH",
            idempotency_key="cancel-totals-1",
            pos_items=[{'menu_item_id': self.dish.id, 'quantity': 1}],
        )
        cancel_parcel_order(order2.id, is_customer=True, reason="Wrong address")
        order2.refresh_from_db()
        self.assertEqual(order2.total_amount, Decimal('0.00'))
        clog = OrderCancellationLog.objects.filter(order=order2).first()
        self.assertEqual(clog.amount_deducted, Decimal('250.00'))

    def test_pickup_slot_validation_and_bulk_generation(self):
        self.client.force_login(self.admin)
        yesterday = (date.today() - timedelta(days=1)).isoformat()
        tomorrow = (date.today() + timedelta(days=1)).isoformat()

        # Past date slot rejected
        self.client.post(reverse('parcel:settings'), {
            'action': 'create_slot',
            'slot_date': yesterday,
            'start_time': '12:00',
            'end_time': '12:30',
            'max_orders': '5',
        })
        self.assertEqual(PickupSlot.objects.filter(restaurant=self.rest).count(), 0)

        # Bulk generate tomorrow 12:00-14:00 (4 slots of 30m)
        self.client.post(reverse('parcel:settings'), {
            'action': 'bulk_generate_slots',
            'slot_date': tomorrow,
            'window_start': '12:00',
            'window_end': '14:00',
            'interval_minutes': '30',
            'max_orders': '8',
        })
        self.assertEqual(PickupSlot.objects.filter(restaurant=self.rest, slot_date=tomorrow).count(), 4)

    def test_complete_home_delivery_assignment_otp_and_failure_workflow(self):
        # Customer adds 250 item (< 500 free threshold -> +40 delivery fee) and places DELIVERY order
        self.client.post(
            reverse('parcel:cart_api', args=[self.qr_cfg.token]),
            json.dumps({'action': 'add', 'menu_item_id': self.dish.id, 'quantity': 1}),
            content_type='application/json',
        )
        co_resp = self.client.post(reverse('parcel:checkout', args=[self.qr_cfg.token]), {
            'order_mode': 'DELIVERY',
            'customer_name': 'Priya Nair',
            'customer_phone': '+919800112233',
            'delivery_address': '42 MG Road, Indiranagar',
            'delivery_landmark': 'Metro Gate 2',
            'delivery_pincode': '560038',
            'payment_method': 'CASH',
            'idempotency_key': 'deliv-test-1',
        })
        self.assertEqual(co_resp.status_code, 302)
        order = Order.objects.get(idempotency_key='deliv-test-1')
        self.assertEqual(order.order_type, Order.OrderType.DELIVERY)
        self.assertEqual(order.delivery_fee_amount, Decimal('40.00'))

        # Progress through kitchen & packing -> auto transitions to READY_FOR_DELIVERY + creates OTP
        transition_parcel_order_status(order.id, Order.Status.ACCEPTED, self.chef)
        transition_parcel_order_status(order.id, Order.Status.READY_FOR_PACKING, self.chef)
        complete_parcel_packing(
            order.id,
            self.packer,
            {'items_verified': True, 'quantities_verified': True, 'containers_verified': True, 'seal_applied': True, 'final_inspection_passed': True},
        )
        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.READY_FOR_DELIVERY)
        assignment = DeliveryAssignment.objects.get(order=order)
        otp = assignment.get_customer_otp()
        self.assertEqual(len(otp), 4)

        # Admin assigns rider
        self.client.force_login(self.admin)
        self.client.post(reverse('parcel:assign_delivery', args=[order.id]), {'delivery_person_id': self.rider.id})
        assignment.refresh_from_db()
        self.assertEqual(assignment.delivery_person, self.rider)

        # Cross-tenant / unassigned rider blocked
        other_client = Client()
        other_client.force_login(self.other_rider)
        bad_upd = other_client.post(reverse('parcel:delivery_update_status', args=[order.id]), {'status': 'OUT_FOR_DELIVERY'}, follow=True)
        self.assertContains(bad_upd, "Tenant access denied")

        # Assigned rider logs in and runs delivery flow
        rider_client = Client()
        rider_client.force_login(self.rider)
        dash = rider_client.get(reverse('parcel:delivery_dashboard'))
        self.assertEqual(dash.status_code, 200)
        self.assertContains(dash, order.order_number)

        rider_client.post(reverse('parcel:delivery_update_status', args=[order.id]), {'status': 'OUT_FOR_DELIVERY'})
        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.OUT_FOR_DELIVERY)

        # Wrong OTP rejected
        bad_otp = rider_client.post(reverse('parcel:delivery_update_status', args=[order.id]), {'status': 'DELIVERED', 'otp_code': '9999'}, follow=True)
        self.assertContains(bad_otp, "Invalid customer delivery OTP")

        # Valid OTP completes delivery
        rider_client.post(reverse('parcel:delivery_update_status', args=[order.id]), {'status': 'DELIVERED', 'otp_code': otp, 'proof_notes': 'Handed at lobby'})
        order.refresh_from_db()
        assignment.refresh_from_db()
        self.assertEqual(assignment.status, DeliveryAssignment.Status.DELIVERED)
        self.assertEqual(order.status, Order.Status.DELIVERED)
