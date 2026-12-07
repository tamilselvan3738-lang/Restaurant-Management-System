import hashlib
import hmac
import json
import os
from decimal import Decimal
import requests
from django.conf import settings


class RazorpayError(Exception):
    def __init__(self, message, code='razorpay_error', http_status=400):
        self.message = message
        self.code = code
        self.http_status = http_status
        super().__init__(message)


CURRENCY_SYMBOL_TO_ISO = {
    '₹': 'INR',
    'INR': 'INR',
    '$': 'USD',
    'USD': 'USD',
    '€': 'EUR',
    'EUR': 'EUR',
    '£': 'GBP',
    'GBP': 'GBP',
}


def get_razorpay_credentials():
    key_id = (os.environ.get('RAZORPAY_KEY_ID') or getattr(settings, 'RAZORPAY_KEY_ID', '') or '').strip()
    key_secret = (os.environ.get('RAZORPAY_KEY_SECRET') or getattr(settings, 'RAZORPAY_KEY_SECRET', '') or '').strip()
    webhook_secret = (os.environ.get('RAZORPAY_WEBHOOK_SECRET') or getattr(settings, 'RAZORPAY_WEBHOOK_SECRET', '') or '').strip()
    return key_id, key_secret, webhook_secret


def is_razorpay_configured():
    key_id, key_secret, _ = get_razorpay_credentials()
    return bool(key_id and key_secret)


def create_razorpay_order(invoice, amount=None, currency_symbol='₹'):
    """Creates an order via the Razorpay Orders API and returns the JSON payload."""
    key_id, key_secret, _ = get_razorpay_credentials()
    if not key_id or not key_secret:
        raise RazorpayError(
            "Online payment gateway (RAZORPAY_KEY_ID / RAZORPAY_KEY_SECRET) is not configured on this server.",
            code='gateway_not_configured',
            http_status=503,
        )

    due = Decimal(str(amount if amount is not None else invoice.balance_due))
    if due <= Decimal('0.00'):
        raise RazorpayError("Invoice balance due must be greater than zero.", code='nothing_due', http_status=400)

    amount_subunits = int(round(due * Decimal('100')))
    iso_currency = CURRENCY_SYMBOL_TO_ISO.get((currency_symbol or '₹').strip(), 'INR')

    payload = {
        'amount': amount_subunits,
        'currency': iso_currency,
        'receipt': invoice.invoice_number[:40],
        'notes': {
            'invoice_id': str(invoice.id),
            'invoice_number': invoice.invoice_number,
            'restaurant_id': str(invoice.restaurant_id or ''),
        },
    }
    try:
        resp = requests.post(
            'https://api.razorpay.com/v1/orders',
            auth=(key_id, key_secret),
            json=payload,
            timeout=10,
        )
    except requests.RequestException as exc:
        raise RazorpayError(f"Payment gateway network error: {exc}", code='gateway_network_error', http_status=502)

    if resp.status_code not in (200, 201):
        raise RazorpayError(f"Razorpay rejected order creation ({resp.status_code}).", code='gateway_rejected', http_status=502)

    data = resp.json()
    return {
        'key_id': key_id,
        'razorpay_order_id': data.get('id'),
        'amount_subunits': data.get('amount', amount_subunits),
        'currency': data.get('currency', iso_currency),
        'invoice_number': invoice.invoice_number,
    }


def verify_razorpay_payment_signature(razorpay_order_id, razorpay_payment_id, razorpay_signature):
    """Constant-time HMAC-SHA256 verification per Razorpay specification."""
    _, key_secret, _ = get_razorpay_credentials()
    if not key_secret:
        return False
    if not razorpay_order_id or not razorpay_payment_id or not razorpay_signature:
        return False
    msg = f"{razorpay_order_id}|{razorpay_payment_id}".encode('utf-8')
    expected = hmac.new(key_secret.encode('utf-8'), msg, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, str(razorpay_signature).strip())


def verify_razorpay_webhook_signature(payload_bytes, signature_header):
    """Verifies incoming X-Razorpay-Signature webhook header against RAZORPAY_WEBHOOK_SECRET."""
    _, _, webhook_secret = get_razorpay_credentials()
    if not webhook_secret or not signature_header:
        return False
    expected = hmac.new(webhook_secret.encode('utf-8'), payload_bytes, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, str(signature_header).strip())
