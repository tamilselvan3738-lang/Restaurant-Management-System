import hashlib
import hmac
import json
from decimal import Decimal
from unittest.mock import MagicMock, patch

from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from accounts.mfa import _totp_at, generate_totp_secret
from accounts.models import LoginAuditLog, Restaurant, User
from billing.models import Invoice, Payment
from menu.models import Category, MenuItem
from orders.models import Order, OrderItem
from parcel.models import DeliveryAssignment
from parcel.services import OrderTransitionError, transition_delivery_status
from restaurant_management.file_security import validate_image_file
from superadmin.models import SecurityAuditLog
from tables.models import CustomerSession, DiningTable, GroupMember, TableWaitingQueue


class ComprehensiveSecurityAuditTests(TestCase):
    def setUp(self):
        cache.clear()
        self.rest_a = Restaurant.objects.create(name="Sec Bistro A", status=Restaurant.RestaurantStatus.ACTIVE)
        self.rest_b = Restaurant.objects.create(name="Sec Bistro B", status=Restaurant.RestaurantStatus.ACTIVE)

        self.superadmin = User.objects.create_superuser(
            username='sec_super',
            email='sec_super@growwpark.com',
            password='SuperStrongPassword123!',
            role=User.Role.ADMIN,
        )
        self.admin_a = User.objects.create_user(
            username='sec_admin_a',
            email='admin_a@secbistro.com',
            password='AdminPassword123!',
            role=User.Role.ADMIN,
            restaurant=self.rest_a,
        )
        self.manager_a = User.objects.create_user(
            username='sec_mgr_a',
            email='mgr_a@secbistro.com',
            password='ManagerPassword123!',
            role=User.Role.MANAGER,
            restaurant=self.rest_a,
        )
        self.manager_a2 = User.objects.create_user(
            username='sec_mgr_a2',
            email='mgr_a2@secbistro.com',
            password='ManagerPassword123!',
            role=User.Role.MANAGER,
            restaurant=self.rest_a,
        )
        self.packing_a = User.objects.create_user(
            username='sec_pack_a',
            email='pack_a@secbistro.com',
            password='PackPassword123!',
            role=User.Role.PACKING,
            restaurant=self.rest_a,
        )
        self.delivery_a = User.objects.create_user(
            username='sec_deliv_a',
            email='deliv_a@secbistro.com',
            password='DelivPassword123!',
            role=User.Role.DELIVERY,
            restaurant=self.rest_a,
        )
        self.customer_a = User.objects.create_user(
            username='sec_cust_a',
            email='cust_a@secbistro.com',
            password='CustPassword123!',
            role=User.Role.CUSTOMER,
            restaurant=self.rest_a,
        )
        self.waiter_b = User.objects.create_user(
            username='sec_waiter_b',
            email='waiter_b@secbistrob.com',
            password='WaiterPassword123!',
            role=User.Role.WAITER,
            restaurant=self.rest_b,
        )

        self.cat_a = Category.objects.create(restaurant=self.rest_a, name="Mains")
        self.item_a = MenuItem.objects.create(
            restaurant=self.rest_a,
            category=self.cat_a,
            name="Truffle Pasta",
            price=Decimal('350.00'),
            is_available=True,
        )
        self.table_a = DiningTable.objects.create(
            restaurant=self.rest_a,
            table_number='SEC-1',
            capacity=4,
            status=DiningTable.Status.AVAILABLE,
        )

    def test_pin_rejected_on_web_login_and_xff_spoof_cannot_bypass_lockout(self):
        self.manager_a.set_pin('4321')
        self.manager_a.save()

        client = Client()
        # PIN cannot authenticate on web login
        ok_pin = client.login(username='sec_mgr_a', password='4321')
        self.assertFalse(ok_pin)

        # Spoofing X-Forwarded-For across attempts still hits account lockout
        for i in range(12):
            client.post(
                reverse('accounts:login'),
                {'username': 'sec_mgr_a', 'password': f'WrongPass{i}!'},
                HTTP_X_FORWARDED_FOR=f'203.0.113.{i + 10}',
            )
        locked_resp = client.post(
            reverse('accounts:login'),
            {'username': 'sec_mgr_a', 'password': 'ManagerPassword123!'},
            HTTP_X_FORWARDED_FOR='203.0.113.250',
        )
        self.assertEqual(locked_resp.status_code, 200)
        self.assertContains(locked_resp, 'Too many failed login attempts')
        self.assertTrue(LoginAuditLog.objects.filter(status=LoginAuditLog.Status.LOCKED).exists())

    def test_totp_mfa_login_flow_and_logout_all_devices(self):
        secret = generate_totp_secret()
        self.admin_a.mfa_secret = secret
        self.admin_a.mfa_enabled = True
        self.admin_a.save(update_fields=['mfa_secret', 'mfa_enabled'])

        client = Client()
        resp = client.post(reverse('accounts:login'), {
            'username': 'sec_admin_a',
            'password': 'AdminPassword123!',
        })
        self.assertRedirects(resp, reverse('accounts:mfa_verify'))

        # Wrong TOTP fails
        bad_mfa = client.post(reverse('accounts:mfa_verify'), {'totp_code': '000000'})
        self.assertEqual(bad_mfa.status_code, 200)
        self.assertTrue(LoginAuditLog.objects.filter(user=self.admin_a, status=LoginAuditLog.Status.MFA_FAILED).exists())

        # Valid TOTP succeeds
        import time
        valid_code = _totp_at(secret, int(time.time() // 30))
        ok_mfa = client.post(reverse('accounts:mfa_verify'), {'totp_code': valid_code})
        self.assertEqual(ok_mfa.status_code, 302)

        # Another session on same user gets invalidated by logout_all_devices
        other_client = Client()
        other_client.force_login(self.admin_a)
        self.assertEqual(other_client.get(reverse('accounts:profile')).status_code, 200)

        client.post(reverse('accounts:logout_all_devices'))
        revoked_resp = other_client.get(reverse('accounts:profile'))
        self.assertEqual(revoked_resp.status_code, 302)
        self.assertIn('/accounts/login/', revoked_resp['Location'])

    def test_rbac_manager_hierarchy_suspended_decorator_and_customer_idor(self):
        client = Client()
        # Manager cannot edit another Manager
        client.force_login(self.manager_a)
        resp = client.get(reverse('accounts:staff_edit', args=[self.manager_a2.id]))
        self.assertEqual(resp.status_code, 302)

        # Suspended user blocked by @role_required with 403 JSON on AJAX
        self.manager_a.is_suspended = True
        self.manager_a.save(update_fields=['is_suspended'])
        susp_resp = client.get(
            reverse('accounts:staff_list'),
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(susp_resp.status_code, 403)

        # Customer cannot access internal floor_plan or menu_list
        cust_client = Client()
        cust_client.force_login(self.customer_a)
        self.assertEqual(cust_client.get(reverse('tables:floor_plan')).status_code, 302)
        self.assertEqual(cust_client.get(reverse('menu:list')).status_code, 302)

        # Queue cancel requires matching cookie/session owner
        q_entry = TableWaitingQueue.objects.create(
            restaurant=self.rest_a,
            customer_name="Guest One",
            customer_phone="+919999999999",
            guest_count=2,
        )
        outsider = Client()
        outsider.post(reverse('tables:queue_cancel', args=[q_entry.queue_token]))
        q_entry.refresh_from_db()
        self.assertEqual(q_entry.status, TableWaitingQueue.Status.WAITING)

    def test_superadmin_open_redirect_blocked_and_encrypted_backup_audited(self):
        client = Client()
        client.force_login(self.superadmin)
        resp = client.post(
            reverse('superadmin:admin_toggle_status', args=[self.admin_a.id]),
            {'action': 'suspend', 'reason': 'Audit test', 'next': '//evil.example.com/phish'},
        )
        self.assertRedirects(resp, reverse('superadmin:admin_list'))

        bak_resp = client.post(reverse('superadmin:backup_settings'), {'trigger_backup': '1'})
        self.assertRedirects(bak_resp, reverse('superadmin:backup_settings'))
        self.assertTrue(SecurityAuditLog.objects.filter(action='BACKUP_CREATED').exists())

    def test_svg_upload_blocked_and_csv_formula_neutralized(self):
        svg_file = SimpleUploadedFile('evil.svg', b'<svg onload="alert(1)"></svg>', content_type='image/svg+xml')
        with self.assertRaises(Exception):
            validate_image_file(svg_file)

        # CSV formula injection neutralization
        from dashboard.views import _safe_csv_cell
        self.assertEqual(_safe_csv_cell('=CMD|"/C calc"!A0'), "'=CMD|\"/C calc\"!A0")
        self.assertEqual(_safe_csv_cell('+SUM(1,2)'), "'+SUM(1,2)")
        self.assertEqual(_safe_csv_cell('Normal Dish'), 'Normal Dish')

    @override_settings(RAZORPAY_KEY_ID='rzp_test_sec', RAZORPAY_KEY_SECRET='sec_secret_123')
    def test_payment_discount_refund_and_razorpay_order_binding_hardening(self):
        session = CustomerSession.objects.create(
            restaurant=self.rest_a,
            table=self.table_a,
            session_name="Sec Group",
            guest_count=2,
            status=CustomerSession.Status.ACTIVE,
        )
        member = GroupMember.objects.create(session=session, name="Alice", role=GroupMember.Role.LEADER, can_submit_order=True)
        order = Order.objects.create(restaurant=self.rest_a, table=self.table_a, session=session, status=Order.Status.SERVED)
        OrderItem.objects.create(order=order, menu_item=self.item_a, quantity=1, unit_price=Decimal('350.00'))
        inv = Invoice.objects.create(restaurant=self.rest_a, session=session, table=self.table_a, invoice_type=Invoice.InvoiceType.SESSION_BILL)
        inv.recalculate(save=True)
        self.assertGreater(inv.total_amount, Decimal('0.00'))

        # Customer cannot forge UPI or CASH when Razorpay is configured
        cust = Client()
        cust.cookies[f'rms_session_{self.table_a.id}'] = session.session_token
        cust.cookies[f'rms_member_{self.table_a.id}'] = member.member_token
        cust.post(
            reverse('tables:customer_pay_bill', args=[self.table_a.table_number, session.session_token]),
            {'amount': '100.00', 'payment_method': Payment.PaymentMethod.UPI},
        )
        self.assertEqual(Payment.objects.filter(invoice=inv, status=Payment.Status.COMPLETED).count(), 0)

        # Admin discount capped (cannot exceed gross total or go negative)
        admin_client = Client()
        admin_client.force_login(self.admin_a)
        admin_client.post(
            reverse('billing:apply_discount', args=[inv.id]),
            {'discount_amount': '99999.00', 'discount_notes': 'Too huge'},
        )
        inv.refresh_from_db()
        self.assertEqual(inv.discount_amount, Decimal('0.00'))
        self.assertNotEqual(inv.status, Invoice.Status.PAID)

        # Cross-invoice Razorpay replay rejected (order_rp_other belongs to inv2, not inv)
        inv2 = Invoice.objects.create(restaurant=self.rest_a, order=order, customer_name="Other Inv")
        inv2.subtotal = Decimal('10.00')
        inv2.total_amount = Decimal('10.00')
        inv2.save()
        mock_resp = MagicMock(status_code=200)
        mock_resp.json.return_value = {'id': 'order_rp_other', 'amount': 1000, 'currency': 'INR'}
        with patch('billing.razorpay_service.requests.post', return_value=mock_resp):
            c_resp = admin_client.post(reverse('billing:razorpay_create_order', args=[inv2.id]))
        self.assertEqual(c_resp.status_code, 200)

        replay_sig = hmac.new(b'sec_secret_123', b'order_rp_other|pay_rp_replay', hashlib.sha256).hexdigest()
        replay_resp = admin_client.post(
            reverse('billing:razorpay_verify_payment', args=[inv.id]),
            json.dumps({
                'razorpay_order_id': 'order_rp_other',
                'razorpay_payment_id': 'pay_rp_replay',
                'razorpay_signature': replay_sig,
            }),
            content_type='application/json',
        )
        self.assertEqual(replay_resp.status_code, 400)

        # Duplicate refund blocked
        Payment.objects.create(
            restaurant=self.rest_a,
            invoice=inv,
            payment_method=Payment.PaymentMethod.CASH,
            amount=inv.total_amount,
            status=Payment.Status.COMPLETED,
            cashier=self.admin_a,
        )
        admin_client.post(reverse('billing:refund_invoice', args=[inv.id]), {'refund_reason': 'Customer complaint'})
        inv.refresh_from_db()
        self.assertEqual(inv.status, Invoice.Status.REFUNDED)
        self.assertTrue(SecurityAuditLog.objects.filter(action='INVOICE_REFUND_ISSUED', target_id=str(inv.id)).exists())

        # Second refund rejected
        admin_client.post(reverse('billing:refund_invoice', args=[inv.id]), {'refund_reason': 'Double refund attempt'})
        self.assertEqual(SecurityAuditLog.objects.filter(action='INVOICE_REFUND_ISSUED', target_id=str(inv.id)).count(), 1)

    def test_packing_cannot_collect_payment_and_delivery_otp_locks_after_5_attempts(self):
        parcel_order = Order.objects.create(
            restaurant=self.rest_a,
            order_type=Order.OrderType.PARCEL_PICKUP,
            status=Order.Status.PACKED,
            customer_name="Pickup Guest",
        )
        Invoice.objects.create(restaurant=self.rest_a, order=parcel_order, total_amount=Decimal('200.00'))

        pack_client = Client()
        pack_client.force_login(self.packing_a)
        pack_client.post(reverse('parcel:pickup_verification'), {
            'action': 'collect_payment',
            'order_id': parcel_order.id,
            'payment_method': Payment.PaymentMethod.CASH,
        })
        self.assertEqual(Payment.objects.filter(invoice__order=parcel_order).count(), 0)

        # Delivery OTP locks after 5 wrong guesses
        deliv_order = Order.objects.create(
            restaurant=self.rest_a,
            order_type=Order.OrderType.DELIVERY,
            status=Order.Status.OUT_FOR_DELIVERY,
            customer_name="Delivery Guest",
        )
        assignment = DeliveryAssignment.objects.create(
            restaurant=self.rest_a,
            order=deliv_order,
            delivery_person=self.delivery_a,
            status=DeliveryAssignment.Status.OUT_FOR_DELIVERY,
        )
        real_otp = assignment.generate_otp()
        wrong_otp = '9999' if real_otp != '9999' else '0000'

        for _ in range(5):
            with self.assertRaises(OrderTransitionError):
                transition_delivery_status(deliv_order.id, DeliveryAssignment.Status.DELIVERED, self.delivery_a, otp_code=wrong_otp)

        assignment.refresh_from_db()
        self.assertEqual(assignment.failed_attempts, 5)
        # Even the right OTP is now locked out!
        with self.assertRaises(OrderTransitionError) as ctx:
            transition_delivery_status(deliv_order.id, DeliveryAssignment.Status.DELIVERED, self.delivery_a, otp_code=real_otp)
        self.assertEqual(getattr(ctx.exception, 'code', ''), 'delivery_otp_locked')

    def test_waiter_server_sidebar_and_views_exclude_removed_admin_pages(self):
        waiter = User.objects.create_user(
            username='sec_waiter_a',
            email='waiter_a@secbistro.com',
            password='WaiterPassword123!',
            role=User.Role.WAITER,
            restaurant=self.rest_a,
        )
        client = Client()
        client.force_login(waiter)

        # Waiter retains Service Requests & Food Serving Queue
        serving_resp = client.get(reverse('orders:waiter_serving'))
        self.assertEqual(serving_resp.status_code, 200)
        self.assertNotContains(serving_resp, "Active Orders")
        self.assertNotContains(serving_resp, "Cancelled Orders")
        self.assertNotContains(serving_resp, "Extra Food Orders")
        self.assertNotContains(serving_resp, "Floor Plan &amp; Tables")
        self.assertNotContains(serving_resp, "Seat Occupancy")

        req_resp = client.get(reverse('tables:waiter_requests'))
        self.assertEqual(req_resp.status_code, 200)

        # Removed endpoints must deny Server/Waiter access
        for route_name in (
            'orders:list',
            'orders:cancelled_orders',
            'orders:extra_food_orders',
            'tables:floor_plan',
            'tables:seat_management',
        ):
            blocked = client.get(reverse(route_name))
            self.assertIn(blocked.status_code, [302, 403], f"Expected {route_name} blocked for WAITER, got {blocked.status_code}")
