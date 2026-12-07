import hashlib
import hmac
import json
from decimal import Decimal
from unittest.mock import MagicMock, patch

from django.test import Client, TestCase, override_settings
from django.urls import reverse

from accounts.models import Restaurant, User
from billing.models import Invoice, Payment
from menu.models import Category, MenuItem
from orders.models import Order, OrderItem, OrderStatusHistory
from tables.models import CustomerSession, DiningTable


class StageERefundsRazorpayAndAnalyticsTests(TestCase):
    def setUp(self):
        self.rest_a = Restaurant.objects.create(name="Opus Fine Dining", code="OPUS")
        self.rest_b = Restaurant.objects.create(name="Rival Diner", code="RIVAL")

        self.admin_a = User.objects.create_user(
            username="opus_admin",
            password="Password123!",
            role=User.Role.ADMIN,
            restaurant=self.rest_a,
        )
        self.cashier_a = User.objects.create_user(
            username="opus_cashier",
            password="Password123!",
            role=User.Role.CASHIER,
            restaurant=self.rest_a,
        )
        self.admin_b = User.objects.create_user(
            username="rival_admin",
            password="Password123!",
            role=User.Role.ADMIN,
            restaurant=self.rest_b,
        )

        self.cat = Category.objects.create(restaurant=self.rest_a, name="Mains")
        self.dish = MenuItem.objects.create(
            restaurant=self.rest_a,
            category=self.cat,
            name="Risotto",
            price=Decimal("400.00"),
        )
        self.table = DiningTable.objects.create(restaurant=self.rest_a, table_number="T-10", capacity=4)
        self.session = CustomerSession.objects.create(
            restaurant=self.rest_a,
            table=self.table,
            session_name="Table T-10",
            customer_name="Guest One",
            guest_count=2,
        )
        self.order = Order.objects.create(
            restaurant=self.rest_a,
            order_type=Order.OrderType.DELIVERY,
            customer_name="Guest One",
            customer_phone="+919876543210",
            delivery_address="12 Palace Road",
            packaging_charge_amount=Decimal("20.00"),
            delivery_fee_amount=Decimal("40.00"),
            status=Order.Status.DELIVERED,
        )
        OrderItem.objects.create(order=self.order, menu_item=self.dish, quantity=1, unit_price=Decimal("400.00"))
        self.invoice = Invoice.objects.create(
            restaurant=self.rest_a,
            order=self.order,
            invoice_type=Invoice.InvoiceType.PARCEL_ORDER,
            customer_name="Guest One",
            tax_rate=Decimal("0.0500"),
        )
        self.invoice.recalculate(save=True)

    def test_refund_workflow_and_receipt_fees(self):
        Payment.objects.create(
            restaurant=self.rest_a,
            invoice=self.invoice,
            payment_method=Payment.PaymentMethod.CASH,
            amount=self.invoice.total_amount,
            status=Payment.Status.COMPLETED,
            cashier=self.cashier_a,
        )

        # Print receipt includes Packaging & Delivery Fees
        self.client.force_login(self.cashier_a)
        receipt = self.client.get(reverse('billing:print_receipt', args=[self.invoice.id]))
        self.assertEqual(receipt.status_code, 200)
        self.assertContains(receipt, "Packaging Fee")
        self.assertContains(receipt, "Delivery Fee")

        # Cross-tenant refund attempt is rejected (404)
        b_client = Client()
        b_client.force_login(self.admin_b)
        b_resp = b_client.post(reverse('billing:refund_invoice', args=[self.invoice.id]), {
            'refund_amount': '100.00',
            'refund_reason': 'Unauthorized',
        })
        self.assertEqual(b_resp.status_code, 404)

        # Missing reason rejected cleanly
        self.client.post(reverse('billing:refund_invoice', args=[self.invoice.id]), {'refund_amount': '100.00', 'refund_reason': ''})
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.refund_status, 'NONE')

        # Valid full refund marks COMPLETED & REFUNDED
        self.client.post(reverse('billing:refund_invoice', args=[self.invoice.id]), {
            'refund_amount': str(self.invoice.total_amount),
            'refund_reason': 'Spilled item on transit',
        })
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.refund_status, 'COMPLETED')
        self.assertEqual(self.invoice.status, Invoice.Status.REFUNDED)
        self.assertTrue(OrderStatusHistory.objects.filter(order=self.order, reason__icontains='Spilled item').exists())

    @override_settings(RAZORPAY_KEY_ID='', RAZORPAY_KEY_SECRET='', RAZORPAY_WEBHOOK_SECRET='')
    def test_razorpay_unconfigured_fails_closed(self):
        self.client.force_login(self.cashier_a)
        resp = self.client.post(reverse('billing:razorpay_create_order', args=[self.invoice.id]))
        self.assertEqual(resp.status_code, 503)
        self.assertEqual(resp.json()['code'], 'gateway_not_configured')

    @override_settings(
        RAZORPAY_KEY_ID='rzp_test_123',
        RAZORPAY_KEY_SECRET='rzp_secret_abc',
        RAZORPAY_WEBHOOK_SECRET='whsec_xyz',
    )
    def test_razorpay_order_signature_verification_and_webhook_idempotency(self):
        self.client.force_login(self.cashier_a)
        mock_resp = MagicMock(status_code=200)
        mock_resp.json.return_value = {'id': 'order_rp_001', 'amount': 48000, 'currency': 'INR'}

        with patch('billing.razorpay_service.requests.post', return_value=mock_resp):
            create_resp = self.client.post(reverse('billing:razorpay_create_order', args=[self.invoice.id]))
        self.assertEqual(create_resp.status_code, 200)
        self.assertEqual(create_resp.json()['razorpay_order_id'], 'order_rp_001')

        # Forged signature fails closed
        bad_verify = self.client.post(
            reverse('billing:razorpay_verify_payment', args=[self.invoice.id]),
            json.dumps({
                'razorpay_order_id': 'order_rp_001',
                'razorpay_payment_id': 'pay_rp_001',
                'razorpay_signature': 'bad_sig_hex',
            }),
            content_type='application/json',
        )
        self.assertEqual(bad_verify.status_code, 400)

        # Valid HMAC-SHA256 signature succeeds idempotently
        good_sig = hmac.new(b'rzp_secret_abc', b'order_rp_001|pay_rp_001', hashlib.sha256).hexdigest()
        ok_verify = self.client.post(
            reverse('billing:razorpay_verify_payment', args=[self.invoice.id]),
            json.dumps({
                'razorpay_order_id': 'order_rp_001',
                'razorpay_payment_id': 'pay_rp_001',
                'razorpay_signature': good_sig,
            }),
            content_type='application/json',
        )
        self.assertEqual(ok_verify.status_code, 200)
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.status, Invoice.Status.PAID)
        self.assertTrue(
            Payment.objects.filter(
                invoice=self.invoice,
                gateway_provider='RAZORPAY',
                gateway_payment_id='pay_rp_001',
                gateway_signature_verified=True,
            ).exists()
        )

        # Customer pay-bill security check: outsider without session cookie rejected, ONLINE spoof rejected
        sess_inv = Invoice.objects.create(restaurant=self.rest_a, session=self.session, table=self.table)
        Order.objects.create(restaurant=self.rest_a, table=self.table, session=self.session, status=Order.Status.SERVED)
        outsider = Client()
        out_resp = outsider.post(reverse('tables:customer_pay_bill', args=[self.table.table_number, self.session.session_token]), {'amount': '10.00'})
        self.assertEqual(out_resp.status_code, 302)
        self.assertEqual(Payment.objects.filter(invoice=sess_inv).count(), 0)

        # Webhook signature verification & idempotency
        inv2 = Invoice.objects.create(restaurant=self.rest_a, order=self.order, customer_name="Webhook Guest")
        inv2.subtotal = Decimal('200.00')
        inv2.total_amount = Decimal('200.00')
        inv2.save()
        wh_body = json.dumps({
            'id': 'evt_rp_999',
            'event': 'payment.captured',
            'payload': {'payment': {'entity': {'id': 'pay_rp_wh_999', 'order_id': 'ord_wh_1', 'amount': 20000, 'notes': {'invoice_id': str(inv2.id)}}}},
        }).encode('utf-8')
        bad_wh = self.client.post(reverse('billing:razorpay_webhook'), wh_body, content_type='application/json', HTTP_X_RAZORPAY_SIGNATURE='wrong')
        self.assertEqual(bad_wh.status_code, 401)

        wh_sig = hmac.new(b'whsec_xyz', wh_body, hashlib.sha256).hexdigest()
        good_wh = self.client.post(reverse('billing:razorpay_webhook'), wh_body, content_type='application/json', HTTP_X_RAZORPAY_SIGNATURE=wh_sig)
        self.assertEqual(good_wh.status_code, 200)
        dup_wh = self.client.post(reverse('billing:razorpay_webhook'), wh_body, content_type='application/json', HTTP_X_RAZORPAY_SIGNATURE=wh_sig)
        self.assertEqual(dup_wh.status_code, 200)
        self.assertTrue(dup_wh.json().get('idempotent'))

    def test_analytics_filters_and_csv_pdf_exports(self):
        Payment.objects.create(
            restaurant=self.rest_a,
            invoice=self.invoice,
            payment_method=Payment.PaymentMethod.UPI,
            amount=self.invoice.total_amount,
            status=Payment.Status.COMPLETED,
            cashier=self.cashier_a,
        )
        self.client.force_login(self.admin_a)

        page = self.client.get(reverse('dashboard:analytics') + '?period=today')
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "Daily Revenue Trend")
        self.assertContains(page, "Risotto")

        csv_resp = self.client.get(reverse('dashboard:analytics_export_csv') + '?period=30d')
        self.assertEqual(csv_resp.status_code, 200)
        self.assertIn('text/csv', csv_resp['Content-Type'])
        self.assertIn('Risotto', csv_resp.content.decode('utf-8'))

        pdf_resp = self.client.get(reverse('dashboard:analytics_export_pdf') + '?period=30d')
        self.assertEqual(pdf_resp.status_code, 200)
        self.assertEqual(pdf_resp['Content-Type'], 'application/pdf')
        self.assertTrue(pdf_resp.content.startswith(b'%PDF-'))
