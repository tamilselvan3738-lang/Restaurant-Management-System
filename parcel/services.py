import hashlib
import hmac
import io
import logging
import os
import re
from datetime import timedelta
from decimal import Decimal

import qrcode
from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.db.models import F
from django.utils import timezone
from PIL import Image, ImageDraw

from accounts.models import User
from billing.models import Invoice, Payment
from kitchen.models import KitchenNotification
from menu.models import MenuItem, MenuItemCustomization, FoodCombo
from orders.models import (
    Order,
    OrderBatch,
    OrderCancellationLog,
    OrderItem,
    OrderNotification,
    OrderStatusHistory,
)
from orders.services import (
    OrderTransitionError,
    UnauthorizedOrderAccess,
    create_order_notification,
    get_actor_role,
    is_admin_or_manager,
)
from parcel.models import (
    DeliveryAssignment,
    DeliveryStatusHistory,
    PackagingItem,
    PackagingUsage,
    ParcelCartItem,
    ParcelCartSession,
    ParcelPackingSession,
    ParcelPickupVerification,
    ParcelQRConfiguration,
    ParcelQRRevokedToken,
    ParcelQRScanLog,
    ParcelSettings,
    PickupSlot,
    _hash_token,
)

# NOTE: By architectural contract (Section 2), parcel/services.py MUST NEVER
# import tables.models or tables.services (zero dining session, seat, table, or waiter touches).

logger = logging.getLogger('parcel')

PARCEL_TERMINAL_STATUSES = {
    Order.Status.COMPLETED,
    Order.Status.CANCELLED,
    Order.Status.REJECTED,
}

PARCEL_ACTIVE_STATUSES = {
    Order.Status.ORDER_PLACED,
    Order.Status.CONFIRMED,
    Order.Status.RECEIVED_BY_KITCHEN,
    Order.Status.RECEIVED,
    Order.Status.ACCEPTED,
    Order.Status.PREPARING,
    Order.Status.PARTIALLY_READY,
    Order.Status.READY_FOR_PACKING,
    Order.Status.PACKING,
    Order.Status.PACKED,
    Order.Status.READY_FOR_PICKUP,
    Order.Status.PICKUP_VERIFICATION,
    Order.Status.HANDED_OVER,
    Order.Status.READY_FOR_DELIVERY,
    Order.Status.ASSIGNED_TO_DELIVERY,
    Order.Status.OUT_FOR_DELIVERY,
}

ALLOWED_PARCEL_TRANSITIONS = {
    Order.Status.PENDING: {
        Order.Status.ORDER_PLACED,
        Order.Status.CONFIRMED,
        Order.Status.RECEIVED_BY_KITCHEN,
        Order.Status.ACCEPTED,
        Order.Status.PREPARING,
        Order.Status.CANCELLED,
        Order.Status.REJECTED,
    },
    Order.Status.ORDER_PLACED: {
        Order.Status.CONFIRMED,
        Order.Status.RECEIVED_BY_KITCHEN,
        Order.Status.ACCEPTED,
        Order.Status.PREPARING,
        Order.Status.CANCELLED,
        Order.Status.REJECTED,
    },
    Order.Status.CONFIRMED: {
        Order.Status.RECEIVED_BY_KITCHEN,
        Order.Status.ACCEPTED,
        Order.Status.PREPARING,
        Order.Status.CANCELLED,
        Order.Status.REJECTED,
    },
    Order.Status.RECEIVED_BY_KITCHEN: {
        Order.Status.ACCEPTED,
        Order.Status.PREPARING,
        Order.Status.CANCELLED,
        Order.Status.REJECTED,
    },
    Order.Status.RECEIVED: {
        Order.Status.ACCEPTED,
        Order.Status.PREPARING,
        Order.Status.CANCELLED,
        Order.Status.REJECTED,
    },
    Order.Status.ACCEPTED: {
        Order.Status.PREPARING,
        Order.Status.PARTIALLY_READY,
        Order.Status.READY_FOR_PACKING,
        Order.Status.CANCELLED,
        Order.Status.REJECTED,
    },
    Order.Status.PREPARING: {
        Order.Status.PARTIALLY_READY,
        Order.Status.READY_FOR_PACKING,
        Order.Status.CANCELLED,
    },
    Order.Status.PARTIALLY_READY: {
        Order.Status.READY_FOR_PACKING,
        Order.Status.CANCELLED,
    },
    Order.Status.READY_FOR_PACKING: {
        Order.Status.PACKING,
        Order.Status.PACKED,
        Order.Status.CANCELLED,
    },
    Order.Status.PACKING: {
        Order.Status.PACKED,
        Order.Status.CANCELLED,
    },
    Order.Status.PACKED: {
        Order.Status.READY_FOR_PICKUP,
        Order.Status.READY_FOR_DELIVERY,
        Order.Status.ASSIGNED_TO_DELIVERY,
        Order.Status.CANCELLED,
    },
    Order.Status.READY_FOR_PICKUP: {
        Order.Status.PICKUP_VERIFICATION,
        Order.Status.HANDED_OVER,
        Order.Status.CANCELLED,
    },
    Order.Status.PICKUP_VERIFICATION: {
        Order.Status.HANDED_OVER,
        Order.Status.READY_FOR_PICKUP,
        Order.Status.CANCELLED,
    },
    Order.Status.HANDED_OVER: {
        Order.Status.COMPLETED,
    },
    Order.Status.READY_FOR_DELIVERY: {
        Order.Status.ASSIGNED_TO_DELIVERY,
        Order.Status.OUT_FOR_DELIVERY,
        Order.Status.CANCELLED,
    },
    Order.Status.ASSIGNED_TO_DELIVERY: {
        Order.Status.OUT_FOR_DELIVERY,
        Order.Status.CANCELLED,
    },
    Order.Status.OUT_FOR_DELIVERY: {
        Order.Status.DELIVERED,
        Order.Status.DELIVERY_FAILED,
        Order.Status.RETURNED,
    },
    Order.Status.DELIVERY_FAILED: {
        Order.Status.ASSIGNED_TO_DELIVERY,
        Order.Status.OUT_FOR_DELIVERY,
        Order.Status.RETURNED,
        Order.Status.CANCELLED,
    },
    Order.Status.DELIVERED: {
        Order.Status.COMPLETED,
    },
}


def resolve_parcel_qr_token(raw_token):
    """Validates an incoming Parcel QR token against active configs and revoked history."""
    clean = (raw_token or '').strip()
    if not clean:
        return None, None, 404, "Parcel QR code is invalid or missing."

    qr_cfg = ParcelQRConfiguration.objects.select_related('restaurant').filter(token=clean).first()
    if not qr_cfg:
        revoked = ParcelQRRevokedToken.objects.filter(token_hash=_hash_token(clean)).exists()
        if revoked:
            return None, None, 410, "This Parcel QR code has been regenerated and deactivated. Please scan the latest Parcel QR stand."
        return None, None, 404, "Parcel QR code was not found."

    restaurant = qr_cfg.restaurant
    if not restaurant or not restaurant.is_operational:
        return qr_cfg, None, 403, "This restaurant is currently unavailable."

    settings_obj = ParcelSettings.get_for_restaurant(restaurant)
    if not qr_cfg.is_active or not settings_obj.is_parcel_qr_enabled or not settings_obj.is_parcel_enabled:
        return qr_cfg, settings_obj, 403, "Parcel QR ordering is currently paused at this restaurant."

    return qr_cfg, settings_obj, 200, ""


def record_parcel_qr_scan(qr_cfg, request=None):
    ParcelQRConfiguration.objects.filter(pk=qr_cfg.pk).update(
        total_scans=F('total_scans') + 1,
        last_scanned_at=timezone.now(),
    )
    sess_key = ''
    ua = ''
    if request:
        try:
            sess_key = (request.session.session_key or '')[:64]
            ua = (request.META.get('HTTP_USER_AGENT', '') or '')[:200]
        except Exception:
            pass
    ParcelQRScanLog.objects.create(
        qr_config=qr_cfg,
        restaurant=qr_cfg.restaurant,
        session_key=sess_key,
        user_agent=ua,
    )


def generate_parcel_qr_png_bytes(qr_config, host=None):
    """Generates a printable high-contrast Parcel QR PNG with restaurant header card."""
    target_url = qr_config.get_public_url(host=host)
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_H,
        box_size=12,
        border=3,
    )
    qr.add_data(target_url)
    qr.make(fit=True)
    qr_img = qr.make_image(fill_color="#191520", back_color="#F6F0E8").convert("RGB")

    width = max(720, qr_img.width + 160)
    height = qr_img.height + 260
    canvas = Image.new("RGB", (width, height), "#211B2B")
    draw = ImageDraw.Draw(canvas)

    # Subtle copper border frame
    draw.rounded_rectangle([18, 18, width - 18, height - 18], radius=24, outline="#B77B60", width=4, fill="#292331")
    rest_title = (qr_config.restaurant.name if qr_config.restaurant else "GROWWPARK").upper()[:32]
    draw.text((width // 2, 58), rest_title, fill="#F6F0E8", anchor="mm")
    draw.text((width // 2, 92), "SCAN FOR PARCEL / TAKEAWAY ORDERING", fill="#B77B60", anchor="mm")

    qr_x = (width - qr_img.width) // 2
    qr_y = 128
    canvas.paste(qr_img, (qr_x, qr_y))

    draw.text((width // 2, qr_y + qr_img.height + 42), "NO TABLE NEEDED • ORDER & TRACK PICKUP LIVE", fill="#A5B5A2", anchor="mm")

    buf = io.BytesIO()
    canvas.save(buf, format="PNG")
    return buf.getvalue()


def generate_parcel_qr_pdf_bytes(qr_config, host=None):
    """Generates a print-ready single-page PDF containing the Parcel QR stand."""
    png_bytes = generate_parcel_qr_png_bytes(qr_config, host=host)
    img = Image.open(io.BytesIO(png_bytes)).convert("RGB")
    buf = io.BytesIO()
    img.save(buf, format="PDF", resolution=150.0)
    return buf.getvalue()


def get_or_create_parcel_cart(request, qr_config):
    """Returns a strictly tenant-isolated ParcelCartSession stored in the user session/cookie."""
    cookie_key = f"parcel_cart_{qr_config.restaurant_id}"
    cart_token = (
        request.session.get(cookie_key)
        or request.COOKIES.get(cookie_key)
    )
    cart = None
    if cart_token:
        cart = ParcelCartSession.objects.filter(
            cart_token=cart_token,
            restaurant=qr_config.restaurant,
            is_active=True,
        ).first()
    if not cart:
        cart = ParcelCartSession.objects.create(
            restaurant=qr_config.restaurant,
            qr_config=qr_config,
            is_active=True,
        )
    request.session[cookie_key] = cart.cart_token
    return cart


def calculate_cart_totals(cart, parcel_settings, discount_amount=Decimal('0.00')):
    """
    Recomputes cart prices strictly on the backend from authoritative MenuItem & MenuItemCustomization DB rows.
    """
    from superadmin.models import RestaurantConfig
    config = RestaurantConfig.get_config(cart.restaurant)
    tax_rate = getattr(config, 'tax_rate', Decimal('0.0825')) or Decimal('0.0825')

    cart_items = list(
        cart.items.select_related('menu_item', 'menu_item__category', 'combo').all()
    )
    line_items = []
    unavailable_items = []
    subtotal = Decimal('0.00')
    total_qty = 0

    for ci in cart_items:
        if ci.combo_id and not ci.menu_item_id:
            cb = ci.combo
            if not cb or cb.restaurant_id != cart.restaurant_id or not cb.is_available:
                if cb:
                    unavailable_items.append(cb.name)
                continue
            unit_price = cb.price
            line_total = round(unit_price * ci.quantity, 2)
            subtotal += line_total
            total_qty += ci.quantity
            line_items.append({
                'cart_item_id': ci.id,
                'menu_item': None,
                'menu_item_id': None,
                'combo': cb,
                'combo_id': cb.id,
                'is_combo': True,
                'name': cb.name,
                'quantity': ci.quantity,
                'base_unit_price': unit_price,
                'size_name': 'Combo',
                'addons': [],
                'addons_unit_total': Decimal('0.00'),
                'effective_unit_price': unit_price,
                'line_total': line_total,
                'special_instructions': ci.special_instructions,
            })
            continue

        mi = ci.menu_item
        if not mi:
            continue
        is_valid = (
            mi.restaurant_id == cart.restaurant_id
            and mi.is_available
            and mi.is_available_for_parcel
            and (mi.category.is_active if mi.category else True)
        )
        if not is_valid:
            unavailable_items.append(mi.name)
            continue

        unit_price = mi.price
        size_name = ''
        if ci.size_option_id:
            sz = MenuItemCustomization.objects.filter(
                id=ci.size_option_id,
                menu_item=mi,
                option_type=MenuItemCustomization.OptionType.SIZE,
                is_active=True,
            ).first()
            if sz:
                size_name = sz.name
                unit_price = max(Decimal('0.00'), mi.price + sz.price_delta)

        addons_list = []
        addons_unit = Decimal('0.00')
        if ci.addon_option_ids:
            addon_objs = MenuItemCustomization.objects.filter(
                id__in=ci.addon_option_ids,
                menu_item=mi,
                option_type=MenuItemCustomization.OptionType.ADDON,
                is_active=True,
            )
            for ad in addon_objs:
                addons_list.append({'id': ad.id, 'name': ad.name, 'price': str(ad.price_delta)})
                addons_unit += ad.price_delta

        effective_unit = unit_price + addons_unit
        line_total = round(effective_unit * ci.quantity, 2)
        subtotal += line_total
        total_qty += ci.quantity
        line_items.append({
            'cart_item_id': ci.id,
            'menu_item': mi,
            'menu_item_id': mi.id,
            'combo': None,
            'combo_id': None,
            'is_combo': False,
            'name': mi.name,
            'quantity': ci.quantity,
            'base_unit_price': unit_price,
            'size_name': size_name,
            'addons': addons_list,
            'addons_unit_total': addons_unit,
            'effective_unit_price': effective_unit,
            'line_total': line_total,
            'special_instructions': ci.special_instructions,
        })

    packaging_charge = parcel_settings.calculate_packaging_charge(total_qty) if total_qty > 0 else Decimal('0.00')
    tax_amount = round(subtotal * tax_rate, 2)
    disc = min(subtotal, max(Decimal('0.00'), Decimal(discount_amount or 0)))
    grand_total = max(Decimal('0.00'), subtotal + tax_amount + packaging_charge - disc)

    return {
        'items': line_items,
        'unavailable_items': unavailable_items,
        'total_quantity': total_qty,
        'subtotal': subtotal,
        'tax_rate': tax_rate,
        'tax_amount': tax_amount,
        'packaging_charge': packaging_charge,
        'discount_amount': disc,
        'grand_total': grand_total,
    }


def validate_parcel_checkout_constraints(restaurant, parcel_settings, subtotal, pickup_slot=None):
    if not parcel_settings.is_parcel_enabled:
        raise OrderTransitionError("Parcel ordering is currently disabled by this restaurant.", code='parcel_disabled', http_status=403)

    if parcel_settings.enforce_operating_hours:
        now_t = timezone.localtime().time()
        open_t = parcel_settings.opening_time
        close_t = parcel_settings.closing_time
        if open_t <= close_t:
            in_window = open_t <= now_t <= close_t
        else:
            in_window = now_t >= open_t or now_t <= close_t
        if not in_window:
            raise OrderTransitionError(
                f"Parcel ordering is available between {open_t.strftime('%I:%M %p')} and {close_t.strftime('%I:%M %p')}.",
                code='outside_hours',
                http_status=400,
            )

    if subtotal < parcel_settings.min_order_amount:
        raise OrderTransitionError(
            f"Minimum parcel order amount is {parcel_settings.min_order_amount}.",
            code='below_minimum',
            http_status=400,
        )
    if parcel_settings.max_order_amount > Decimal('0.00') and subtotal > parcel_settings.max_order_amount:
        raise OrderTransitionError(
            f"Maximum parcel order amount is {parcel_settings.max_order_amount}.",
            code='above_maximum',
            http_status=400,
        )

    active_parcel_count = Order.objects.filter(
        restaurant=restaurant,
        order_type=Order.OrderType.PARCEL_PICKUP,
        status__in=PARCEL_ACTIVE_STATUSES,
    ).count()
    if active_parcel_count >= parcel_settings.max_concurrent_parcel_orders:
        KitchenNotification.objects.create(
            restaurant=restaurant,
            notification_type=KitchenNotification.NotificationType.CAPACITY_REACHED,
            title="Parcel Capacity Reached",
            message=f"Active parcel orders reached maximum concurrency ({parcel_settings.max_concurrent_parcel_orders}).",
        )
        raise OrderTransitionError(
            "Kitchen parcel capacity is currently full. Please check back in a few minutes or pick a later pickup slot.",
            code='capacity_full',
            http_status=429,
        )

    if pickup_slot is not None:
        if pickup_slot.restaurant_id != restaurant.id or not pickup_slot.is_active:
            raise OrderTransitionError("Selected pickup slot is invalid.", code='invalid_slot', http_status=400)
        if pickup_slot.booked_count >= pickup_slot.max_orders:
            raise OrderTransitionError("Selected pickup slot is full. Please choose another time slot.", code='slot_full', http_status=400)


def validate_mobile_number(raw_phone):
    digits = re.sub(r'[^\d]', '', (raw_phone or '').strip())
    if len(digits) < 7 or len(digits) > 15:
        raise OrderTransitionError("Please enter a valid 7 to 15 digit mobile number.", code='invalid_phone', http_status=400)
    return (raw_phone or '').strip()[:20]


def estimate_parcel_prep_minutes(order, parcel_settings=None):
    active_items = [
        it for it in order.items.select_related('menu_item').all()
        if it.status not in [OrderItem.ItemStatus.CANCELLED, OrderItem.ItemStatus.UNAVAILABLE]
    ]
    base = max((it.menu_item.preparation_time or 15 for it in active_items), default=15)
    total_qty = sum(it.quantity for it in active_items)
    qty_factor = min(10, max(0, (total_qty - 2) // 2))
    ahead_count = Order.objects.filter(
        restaurant=order.restaurant,
        status__in=[Order.Status.RECEIVED_BY_KITCHEN, Order.Status.RECEIVED, Order.Status.ACCEPTED, Order.Status.PREPARING],
    ).exclude(id=order.id).count()
    buffer_m = parcel_settings.prep_buffer_minutes if parcel_settings else 5
    est = max(5, min(90, int(base + qty_factor + min(15, ahead_count * 2) + buffer_m)))
    order.estimated_prep_minutes = est
    order.expected_ready_at = timezone.now() + timedelta(minutes=est)
    order.save(update_fields=['estimated_prep_minutes', 'expected_ready_at', 'updated_at'])
    return est


def build_parcel_timeline_steps(order):
    """9-stage Parcel Customer Journey timeline derived strictly from persisted timestamps."""
    stage_map = {
        Order.Status.ORDER_PLACED: 1,
        Order.Status.CONFIRMED: 2,
        Order.Status.RECEIVED_BY_KITCHEN: 2,
        Order.Status.RECEIVED: 2,
        Order.Status.ACCEPTED: 3,
        Order.Status.PREPARING: 4,
        Order.Status.PARTIALLY_READY: 4,
        Order.Status.READY_FOR_PACKING: 5,
        Order.Status.PACKING: 5,
        Order.Status.PACKED: 6,
        Order.Status.READY_FOR_PICKUP: 7,
        Order.Status.PICKUP_VERIFICATION: 7,
        Order.Status.HANDED_OVER: 8,
        Order.Status.COMPLETED: 9,
    }
    if order.status in [Order.Status.CANCELLED, Order.Status.REJECTED]:
        return []
    curr_idx = stage_map.get(order.status, 2)
    steps = [
        (1, 'ORDER_PLACED', 'Order Placed', order.created_at),
        (2, 'CONFIRMED', 'Confirmed', order.received_at or order.created_at),
        (3, 'ACCEPTED', 'Kitchen Accepted', order.accepted_at),
        (4, 'PREPARING', 'Preparing', order.cooking_started_at),
        (5, 'READY_FOR_PACKING', 'Ready for Packing', order.ready_for_packing_at or order.ready_at),
        (6, 'PACKED', 'Packed', order.packed_at),
        (7, 'READY_FOR_PICKUP', 'Ready for Pickup', order.ready_for_pickup_at),
        (8, 'HANDED_OVER', 'Handed Over', order.handed_over_at),
        (9, 'COMPLETED', 'Completed', order.handed_over_at if order.status == Order.Status.COMPLETED else None),
    ]
    out = []
    for idx, key, label, ts in steps:
        completed = idx < curr_idx or (idx == 9 and curr_idx == 9)
        current = idx == curr_idx and curr_idx != 9
        out.append({
            'step': idx,
            'key': key,
            'label': label,
            'completed': completed,
            'current': current,
            'timestamp': ts.strftime('%I:%M %p') if ts else None,
        })
    return out


def is_parcel_cancellable_by_customer(order, parcel_settings=None):
    """
    Customer self-cancellation for Parcel orders is available ONLY until Admin/Kitchen starts cooking.
    Once status enters PREPARING ('Cooking Started') or any subsequent stage, cancellation is removed.
    """
    if not order:
        return False
    if order.has_cooking_started:
        return False
    if parcel_settings is None and order.restaurant:
        parcel_settings = ParcelSettings.get_for_restaurant(order.restaurant)
    return bool(parcel_settings.allow_cancel_before_accept) if parcel_settings else True


def serialize_parcel_live_payload(order):
    order.refresh_from_db()
    invoice = order.invoices.first()
    verification = getattr(order, 'pickup_verification', None)
    pickup_code = ''
    if verification and not verification.is_used and order.status in [
        Order.Status.READY_FOR_PICKUP,
        Order.Status.PICKUP_VERIFICATION,
    ]:
        pickup_code = verification.get_customer_code()

    items_data = []
    for it in order.items.select_related('menu_item', 'combo').filter(is_combo_component=False).order_by('created_at'):
        item_name = it.combo_name or (it.combo.name if it.combo else '') if it.is_combo_header else (it.menu_item.name if it.menu_item else 'Item')
        items_data.append({
            'id': it.id,
            'name': item_name,
            'quantity': it.quantity,
            'size_name': it.size_name,
            'addons': it.addons_json,
            'unit_price': str(it.unit_price),
            'line_total': str(it.total_price),
            'status': it.status,
            'status_display': it.get_status_display(),
            'is_cancelled': it.is_cancelled,
            'special_notes': it.special_notes,
        })

    deliv = getattr(order, 'delivery_assignment', None)
    delivery_otp = deliv.get_customer_otp() if (deliv and order.order_type == Order.OrderType.DELIVERY and deliv.status in [DeliveryAssignment.Status.ASSIGNED, DeliveryAssignment.Status.COLLECTED, DeliveryAssignment.Status.OUT_FOR_DELIVERY, DeliveryAssignment.Status.ARRIVED]) else ''

    return {
        'order_id': order.id,
        'order_number': order.order_number,
        'order_type': order.order_type,
        'status': order.status,
        'status_display': order.get_status_display(),
        'badge_class': order.badge_class,
        'cooking_started': order.has_cooking_started,
        'can_cancel': is_parcel_cancellable_by_customer(order),
        'estimated_prep_minutes': order.estimated_prep_minutes,
        'estimated_remaining_minutes': order.estimated_remaining_minutes,
        'expected_ready_at': order.expected_ready_at.strftime('%I:%M %p') if order.expected_ready_at else None,
        'is_delayed': order.is_preparation_delayed,
        'delay_reason': order.delay_reason,
        'rejection_reason': order.rejection_reason,
        'cancellation_reason': order.cancellation_reason,
        'pickup_code': pickup_code,
        'pickup_code_expires_at': verification.expires_at.strftime('%I:%M %p') if verification and pickup_code else None,
        'delivery_otp': delivery_otp,
        'delivery_fee': str(order.delivery_fee_amount),
        'delivery_address': order.delivery_address,
        'delivery_partner': (deliv.delivery_person.get_full_name() or deliv.delivery_person.username) if (deliv and deliv.delivery_person) else None,
        'payment_status': invoice.status if invoice else 'UNPAID',
        'payment_status_display': invoice.get_status_display() if invoice else 'Unpaid',
        'total_amount': str(order.total_amount),
        'packaging_charge': str(order.packaging_charge_amount),
        'timeline': build_parcel_timeline_steps(order),
        'items': items_data,
    }


def broadcast_parcel_event(order, event_type='parcel_status_updated'):
    try:
        channel_layer = get_channel_layer()
        if not channel_layer:
            return
        payload = serialize_parcel_live_payload(order)
        if order.customer_tracking_token:
            async_to_sync(channel_layer.group_send)(
                f"parcel_track_{order.customer_tracking_token}",
                {
                    'type': 'parcel_tracking_message',
                    'event_type': event_type,
                    'data': payload,
                },
            )
        if order.restaurant_id:
            async_to_sync(channel_layer.group_send)(
                f"order_track_staff_{order.restaurant_id}",
                {
                    'type': 'order_tracking_message',
                    'event_type': event_type,
                    'data': payload,
                },
            )
    except Exception as exc:
        logger.warning(f"Parcel WS broadcast skipped: {exc}")


def create_parcel_order_transaction(
    restaurant,
    parcel_settings,
    customer_name,
    customer_phone,
    payment_method,
    idempotency_key,
    cart=None,
    pos_items=None,
    customer_email='',
    special_instructions='',
    pickup_slot_id=None,
    qr_source='PARCEL_QR',
    actor=None,
    discount_amount=Decimal('0.00'),
    mark_counter_paid=False,
    order_type=Order.OrderType.PARCEL_PICKUP,
    delivery_address='',
    delivery_landmark='',
    delivery_pincode='',
    delivery_latitude=None,
    delivery_longitude=None,
    delivery_distance_km=None,
):
    """
    Strictly isolated transactional creation of a PARCEL_PICKUP or DELIVERY order.
    Never creates dining sessions, allocates seats, occupies tables, or assigns waiters.
    """
    clean_name = (customer_name or '').strip()
    if not clean_name:
        raise OrderTransitionError("Customer name is required for parcel orders.", code='missing_name', http_status=400)
    clean_phone = validate_mobile_number(customer_phone)

    target_order_type = order_type if order_type in [Order.OrderType.PARCEL_PICKUP, Order.OrderType.DELIVERY] else Order.OrderType.PARCEL_PICKUP

    if idempotency_key:
        existing = Order.objects.filter(idempotency_key=idempotency_key).first()
        if existing:
            return existing, False

    accepted_methods = parcel_settings.accepted_payment_methods or ['CASH', 'UPI', 'CREDIT_CARD', 'DEBIT_CARD', 'ONLINE']
    if payment_method not in accepted_methods:
        raise OrderTransitionError(
            f"Payment method {payment_method} is not enabled for parcel orders at this restaurant.",
            code='invalid_payment_method',
            http_status=400,
        )

    with transaction.atomic():
        pickup_slot = None
        if pickup_slot_id:
            pickup_slot = PickupSlot.objects.select_for_update().filter(
                id=pickup_slot_id,
                restaurant=restaurant,
            ).first()

        if cart is not None:
            totals = calculate_cart_totals(cart, parcel_settings, discount_amount=discount_amount)
            if totals['unavailable_items']:
                raise OrderTransitionError(
                    f"Unavailable items removed/blocked: {', '.join(totals['unavailable_items'])}. Please review your cart.",
                    code='items_unavailable',
                    http_status=400,
                )
            resolved_items = totals['items']
        elif pos_items:
            from superadmin.models import RestaurantConfig
            config = RestaurantConfig.get_config(restaurant)
            tax_rate = getattr(config, 'tax_rate', Decimal('0.0825')) or Decimal('0.0825')
            resolved_items = []
            subtotal = Decimal('0.00')
            total_qty = 0
            for raw_it in pos_items:
                mi = MenuItem.objects.filter(
                    id=raw_it['menu_item_id'],
                    restaurant=restaurant,
                    is_available=True,
                    is_available_for_parcel=True,
                ).first()
                if not mi:
                    raise OrderTransitionError("One or more selected menu items are unavailable for parcel.", code='item_unavailable', http_status=400)
                qty = max(1, int(raw_it.get('quantity', 1)))
                line_total = round(mi.price * qty, 2)
                subtotal += line_total
                total_qty += qty
                resolved_items.append({
                    'menu_item': mi,
                    'quantity': qty,
                    'base_unit_price': mi.price,
                    'size_name': raw_it.get('size_name', ''),
                    'addons': [],
                    'addons_unit_total': Decimal('0.00'),
                    'special_instructions': raw_it.get('special_instructions', ''),
                })
            packaging_charge = parcel_settings.calculate_packaging_charge(total_qty)
            tax_amount = round(subtotal * tax_rate, 2)
            disc = min(subtotal, max(Decimal('0.00'), Decimal(discount_amount or 0)))
            totals = {
                'subtotal': subtotal,
                'tax_rate': tax_rate,
                'tax_amount': tax_amount,
                'packaging_charge': packaging_charge,
                'discount_amount': disc,
                'grand_total': max(Decimal('0.00'), subtotal + tax_amount + packaging_charge - disc),
            }
        else:
            raise OrderTransitionError("Cannot place an empty parcel order.", code='empty_cart', http_status=400)

        if not resolved_items:
            raise OrderTransitionError("Cannot place an empty parcel order.", code='empty_cart', http_status=400)

        validate_parcel_checkout_constraints(restaurant, parcel_settings, totals['subtotal'], pickup_slot=pickup_slot)

        from superadmin.models import RestaurantConfig
        rest_cfg = RestaurantConfig.get_config(restaurant)
        delivery_fee = Decimal('0.00')
        resolved_dist_km = None
        clean_addr = (delivery_address or '').strip()
        if target_order_type == Order.OrderType.DELIVERY:
            if not rest_cfg.delivery_enabled:
                raise OrderTransitionError("Home delivery is currently disabled by this restaurant.", code='delivery_disabled', http_status=403)
            if not clean_addr:
                raise OrderTransitionError("Full delivery street address is required for home delivery.", code='address_required', http_status=400)
            if rest_cfg.delivery_min_order and totals['subtotal'] < rest_cfg.delivery_min_order:
                raise OrderTransitionError(
                    f"Minimum order amount for delivery is {rest_cfg.delivery_min_order}.",
                    code='below_delivery_min',
                    http_status=400,
                )
            if delivery_latitude is not None and delivery_longitude is not None and rest_cfg.latitude is not None and rest_cfg.longitude is not None:
                import math
                phi1, phi2 = math.radians(float(delivery_latitude)), math.radians(float(rest_cfg.latitude))
                d_phi = math.radians(float(rest_cfg.latitude) - float(delivery_latitude))
                d_lam = math.radians(float(rest_cfg.longitude) - float(delivery_longitude))
                a = math.sin(d_phi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(d_lam / 2) ** 2
                km = (6371000.0 * 2.0 * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))) / 1000.0
                resolved_dist_km = Decimal(f"{km:.2f}")
            elif delivery_distance_km is not None:
                resolved_dist_km = Decimal(str(delivery_distance_km))

            if resolved_dist_km is not None and rest_cfg.delivery_radius_km and resolved_dist_km > rest_cfg.delivery_radius_km:
                raise OrderTransitionError(
                    f"Delivery address ({resolved_dist_km} km) is outside our delivery radius ({rest_cfg.delivery_radius_km} km).",
                    code='outside_delivery_radius',
                    http_status=400,
                )
            delivery_fee = rest_cfg.calculate_delivery_charge(totals['subtotal'])

        if pickup_slot:
            PickupSlot.objects.filter(pk=pickup_slot.pk).update(booked_count=F('booked_count') + 1)

        now = timezone.now()
        try:
            order = Order.objects.create(
                restaurant=restaurant,
                order_type=target_order_type,
                table=None,
                session=None,
                server=actor if actor and getattr(actor, 'is_authenticated', False) else None,
                assigned_waiter=None,
                customer_name=clean_name[:100],
                customer_phone=clean_phone,
                customer_email=(customer_email or '').strip()[:254],
                special_instructions=(special_instructions or '').strip(),
                status=Order.Status.RECEIVED_BY_KITCHEN,
                received_at=now,
                idempotency_key=idempotency_key,
                subtotal_amount=totals['subtotal'],
                tax_amount=totals['tax_amount'],
                service_charge_amount=Decimal('0.00'),
                packaging_charge_amount=totals['packaging_charge'],
                delivery_fee_amount=delivery_fee,
                discount_amount=totals['discount_amount'],
                total_amount=totals['grand_total'] + delivery_fee,
                delivery_address=clean_addr,
                delivery_landmark=(delivery_landmark or '').strip()[:255],
                delivery_pincode=(delivery_pincode or '').strip()[:20],
                delivery_latitude=delivery_latitude,
                delivery_longitude=delivery_longitude,
                delivery_distance_km=resolved_dist_km,
                qr_source=qr_source,
                scheduled_pickup_slot=pickup_slot,
            )
        except IntegrityError:
            if idempotency_key:
                existing = Order.objects.filter(idempotency_key=idempotency_key).first()
                if existing:
                    return existing, False
            raise

        batch = OrderBatch.objects.create(
            restaurant=restaurant,
            order=order,
            session=None,
            batch_number=1,
            batch_type=OrderBatch.BatchType.INITIAL,
            status=Order.Status.RECEIVED_BY_KITCHEN,
            submitted_by_name=clean_name[:100],
            special_instructions=(special_instructions or '').strip(),
            received_at=now,
        )

        for entry in resolved_items:
            if entry.get('is_combo') and entry.get('combo'):
                cb = entry['combo']
                first_item = cb.items.select_related('menu_item').first()
                if not first_item:
                    continue
                OrderItem.objects.create(
                    order=order,
                    batch=batch,
                    batch_number=1,
                    menu_item=first_item.menu_item,
                    combo=cb,
                    combo_name=cb.name,
                    is_combo_header=True,
                    quantity=entry['quantity'],
                    initial_quantity=entry['quantity'],
                    unit_price=entry['base_unit_price'],
                    special_notes=(entry['special_instructions'] or '')[:255],
                    status=OrderItem.ItemStatus.PENDING,
                )
                for c_item in cb.items.select_related('menu_item').all():
                    OrderItem.objects.create(
                        order=order,
                        batch=batch,
                        batch_number=1,
                        menu_item=c_item.menu_item,
                        combo=cb,
                        combo_name=cb.name,
                        is_combo_component=True,
                        quantity=c_item.quantity * entry['quantity'],
                        initial_quantity=c_item.quantity * entry['quantity'],
                        unit_price=Decimal('0.00'),
                        status=OrderItem.ItemStatus.PENDING,
                    )
            else:
                OrderItem.objects.create(
                    order=order,
                    batch=batch,
                    batch_number=1,
                    menu_item=entry['menu_item'],
                    quantity=entry['quantity'],
                    initial_quantity=entry['quantity'],
                    unit_price=entry['base_unit_price'],
                    size_name=entry['size_name'][:80],
                    addons_json=entry['addons'],
                    addons_unit_total=entry['addons_unit_total'],
                    special_notes=(entry['special_instructions'] or '')[:255],
                    status=OrderItem.ItemStatus.PENDING,
                )

        invoice = Invoice.objects.create(
            restaurant=restaurant,
            session=None,
            table=None,
            order=order,
            invoice_type=Invoice.InvoiceType.PARCEL_ORDER,
            customer_name=order.customer_name,
            customer_phone=order.customer_phone,
            tax_rate=totals['tax_rate'],
            service_charge_rate=Decimal('0.00'),
            packaging_charge_amount=totals['packaging_charge'],
            delivery_fee_amount=delivery_fee,
            discount_amount=totals['discount_amount'],
        )
        invoice.recalculate(save=True)

        # If Cashier created & settled on the spot, record verified staff payment without completing fulfilment
        if mark_counter_paid and actor and getattr(actor, 'role', None) in [User.Role.CASHIER, User.Role.ADMIN, User.Role.MANAGER]:
            Payment.objects.create(
                restaurant=restaurant,
                invoice=invoice,
                payment_method=payment_method,
                amount=invoice.total_amount,
                status=Payment.Status.COMPLETED,
                cashier=actor,
                paid_by_name=order.customer_name,
                notes=f"POS Parcel Payment ({payment_method})",
            )

        actor_role = get_actor_role(actor) if actor and getattr(actor, 'is_authenticated', False) else 'CUSTOMER'
        actor_user = actor if actor and getattr(actor, 'is_authenticated', False) else None

        OrderStatusHistory.objects.create(
            order=order,
            batch=batch,
            restaurant=restaurant,
            from_status=Order.Status.ORDER_PLACED,
            to_status=Order.Status.CONFIRMED,
            changed_by=actor_user,
            actor_role=actor_role,
            notes=f"Parcel order placed via {qr_source} ({payment_method}).",
        )
        OrderStatusHistory.objects.create(
            order=order,
            batch=batch,
            restaurant=restaurant,
            from_status=Order.Status.CONFIRMED,
            to_status=Order.Status.RECEIVED_BY_KITCHEN,
            changed_by=actor_user,
            actor_role='SYSTEM',
            notes="Parcel order dispatched directly to Kitchen Queue (no table/waiter allocation).",
        )

        ParcelPackingSession.objects.create(
            restaurant=restaurant,
            order=order,
        )

        estimate_parcel_prep_minutes(order, parcel_settings=parcel_settings)

        if cart is not None:
            cart.items.all().delete()
            cart.is_active = False
            cart.save(update_fields=['is_active', 'updated_at'])

        KitchenNotification.objects.create(
            restaurant=restaurant,
            notification_type=KitchenNotification.NotificationType.PARCEL_ORDER,
            title=f"New Parcel Order: #{order.order_number}",
            message=f"PARCEL PICKUP for {order.customer_name} ({order.total_items} item(s)). Est ~{order.estimated_prep_minutes}m.",
            related_order=order,
        )
        create_order_notification(
            order=order,
            batch=batch,
            target_role=OrderNotification.TargetRole.CUSTOMER,
            event_type='PARCEL_CONFIRMED',
            title=f"Parcel Order #{order.order_number} Confirmed",
            message=f"Sent to kitchen! Estimated preparation ~{order.estimated_prep_minutes} mins.",
            dedup_key=f"parcel-cust-conf-{order.id}",
        )
        create_order_notification(
            order=order,
            batch=batch,
            target_role=OrderNotification.TargetRole.ADMIN,
            event_type='PARCEL_ORDER_CREATED',
            title=f"New Parcel Order #{order.order_number}",
            message=f"Customer {order.customer_name} placed a parcel order (₹{order.total_amount}).",
            dedup_key=f"parcel-admin-new-{order.id}",
        )

    broadcast_parcel_event(order, event_type='parcel_order_created')
    return order, True


def verify_parcel_tenant(order, actor):
    if not actor or not actor.is_authenticated:
        raise UnauthorizedOrderAccess("Authentication required.")
    if actor.is_superuser:
        return
    if actor.role == User.Role.WAITER:
        raise UnauthorizedOrderAccess("Waiters cannot access or manage parcel orders.")
    if actor.restaurant_id and order.restaurant_id and actor.restaurant_id != order.restaurant_id:
        raise UnauthorizedOrderAccess("Tenant access denied for this parcel order.")


def transition_parcel_order_status(
    order_id,
    to_status,
    actor,
    reason='',
    notes='',
    is_manual_override=False,
    idempotency_key=None,
):
    if idempotency_key:
        prior = OrderStatusHistory.objects.filter(idempotency_key=idempotency_key).first()
        if prior:
            return Order.objects.get(id=order_id), False

    with transaction.atomic():
        order = Order.objects.select_for_update().filter(
            id=order_id,
            order_type__in=[Order.OrderType.PARCEL_PICKUP, Order.OrderType.DELIVERY],
        ).first()
        if not order:
            raise OrderTransitionError("Parcel or Delivery order not found.", code='not_found', http_status=404)

        verify_parcel_tenant(order, actor)
        prev_status = order.status
        if prev_status == to_status:
            return order, False

        actor_role = get_actor_role(actor)

        if is_manual_override:
            if not is_admin_or_manager(actor) and not actor.is_superuser:
                raise UnauthorizedOrderAccess("Only Restaurant Admin or Manager can apply manual parcel overrides.")
            if not (reason or '').strip():
                raise OrderTransitionError("A mandatory reason must be recorded for manual overrides.", code='reason_required', http_status=400)
        else:
            allowed = ALLOWED_PARCEL_TRANSITIONS.get(prev_status, set())
            if to_status not in allowed:
                raise OrderTransitionError(
                    f"Invalid parcel status transition from {prev_status} to {to_status}.",
                    code='invalid_transition',
                    http_status=400,
                )

            if actor_role in [User.Role.KITCHEN, User.Role.CHEF]:
                if to_status in {
                    Order.Status.PACKED,
                    Order.Status.READY_FOR_PICKUP,
                    Order.Status.PICKUP_VERIFICATION,
                    Order.Status.HANDED_OVER,
                    Order.Status.COMPLETED,
                }:
                    raise UnauthorizedOrderAccess("Kitchen role cannot mark parcel packed or handed over; Packing/Pickup staff must confirm.")

        now = timezone.now()
        order.status = to_status

        if to_status == Order.Status.ACCEPTED:
            order.accepted_by = order.accepted_by or actor
            order.accepted_at = order.accepted_at or now
            order.items.filter(status=OrderItem.ItemStatus.PENDING).update(status=OrderItem.ItemStatus.ACCEPTED, accepted_at=now, assigned_cook=order.accepted_by)
        elif to_status == Order.Status.PREPARING:
            order.accepted_by = order.accepted_by or actor
            order.accepted_at = order.accepted_at or now
            order.cooking_started_at = order.cooking_started_at or now
            order.items.filter(status__in=[OrderItem.ItemStatus.PENDING, OrderItem.ItemStatus.ACCEPTED]).update(
                status=OrderItem.ItemStatus.COOKING,
                cooking_started_at=now,
                assigned_cook=order.accepted_by,
            )
        elif to_status == Order.Status.READY_FOR_PACKING:
            order.ready_at = order.ready_at or now
            order.ready_for_packing_at = order.ready_for_packing_at or now
            order.items.exclude(status__in=[OrderItem.ItemStatus.CANCELLED, OrderItem.ItemStatus.UNAVAILABLE]).update(
                status=OrderItem.ItemStatus.READY,
                ready_at=now,
            )
        elif to_status == Order.Status.PACKING:
            order.packing_started_at = order.packing_started_at or now
        elif to_status == Order.Status.PACKED:
            order.packed_at = order.packed_at or now
        elif to_status == Order.Status.READY_FOR_PICKUP:
            order.ready_for_pickup_at = order.ready_for_pickup_at or now
            p_settings = ParcelSettings.get_for_restaurant(order.restaurant)
            ParcelPickupVerification.generate_for_order(order, expiry_minutes=p_settings.pickup_code_expiry_minutes)
        elif to_status == Order.Status.HANDED_OVER:
            order.handed_over_at = order.handed_over_at or now
        elif to_status == Order.Status.REJECTED:
            if not (reason or '').strip():
                raise OrderTransitionError("Please specify a rejection reason.", code='reason_required', http_status=400)
            order.rejected_at = now
            order.rejection_reason = reason.strip()[:255]
        elif to_status == Order.Status.CANCELLED:
            order.cancelled_at = now
            if reason:
                order.cancellation_reason = reason.strip()

        order.save()

        if to_status in [
            Order.Status.ACCEPTED,
            Order.Status.PREPARING,
            Order.Status.READY_FOR_PACKING,
            Order.Status.PACKING,
            Order.Status.PACKED,
            Order.Status.READY_FOR_PICKUP,
            Order.Status.READY_FOR_DELIVERY,
            Order.Status.HANDED_OVER,
            Order.Status.DELIVERED,
            Order.Status.COMPLETED,
        ]:
            from menu.services import deduct_ingredients_for_order
            deduct_ingredients_for_order(order)

        OrderStatusHistory.objects.create(
            order=order,
            restaurant=order.restaurant,
            from_status=prev_status,
            to_status=to_status,
            changed_by=actor,
            actor_role=actor_role,
            assigned_chef=order.accepted_by,
            is_manual_override=is_manual_override,
            reason=(reason or '').strip(),
            notes=(notes or '').strip() or f"Parcel status transitioned: {prev_status} -> {to_status}",
            idempotency_key=idempotency_key,
        )

        # Role notifications
        if to_status == Order.Status.READY_FOR_PACKING:
            KitchenNotification.objects.create(
                restaurant=order.restaurant,
                notification_type=KitchenNotification.NotificationType.READY_FOR_PACKING,
                title=f"Parcel Ready for Packing: #{order.order_number}",
                message=f"All dishes cooked for {order.customer_name}. Ready at packing counter.",
                related_order=order,
            )
            create_order_notification(
                order=order,
                target_role=OrderNotification.TargetRole.PACKING,
                event_type='READY_FOR_PACKING',
                title=f"Ready to Pack: #{order.order_number}",
                message=f"Kitchen completed {order.total_items} item(s) for parcel packing.",
                dedup_key=f"parcel-pack-ready-{order.id}",
            )
            create_order_notification(
                order=order,
                target_role=OrderNotification.TargetRole.CUSTOMER,
                event_type='READY_FOR_PACKING',
                title=f"Food Cooked & Sent for Packing (#{order.order_number})",
                message="Our kitchen finished preparing your parcel items and sent them for hygienic sealing.",
                dedup_key=f"parcel-cust-packready-{order.id}",
            )
        elif to_status == Order.Status.READY_FOR_PICKUP:
            create_order_notification(
                order=order,
                target_role=OrderNotification.TargetRole.CUSTOMER,
                event_type='READY_FOR_PICKUP',
                title=f"Parcel Ready for Pickup! (#{order.order_number})",
                message="Your parcel is sealed and ready at the pickup counter. Present your pickup code on arrival.",
                dedup_key=f"parcel-cust-pickupready-{order.id}",
            )
        elif to_status in [Order.Status.ACCEPTED, Order.Status.PREPARING, Order.Status.PACKED, Order.Status.HANDED_OVER, Order.Status.COMPLETED, Order.Status.CANCELLED, Order.Status.REJECTED]:
            create_order_notification(
                order=order,
                target_role=OrderNotification.TargetRole.CUSTOMER,
                event_type=f"PARCEL_{to_status}",
                title=f"Parcel #{order.order_number}: {order.get_status_display()}",
                message=reason.strip() if reason and to_status in [Order.Status.CANCELLED, Order.Status.REJECTED] else f"Your parcel status is now {order.get_status_display()}.",
                dedup_key=f"parcel-cust-{to_status}-{order.id}",
            )

    broadcast_parcel_event(order, event_type=f"parcel_{to_status.lower()}")
    return order, True


def deduct_packaging_for_order(order, actor, usage_entries):
    """
    Atomically and idempotently deducts PackagingItem inventory for an order.
    Prevents double deduction and blocks stock negative balances.
    """
    if not usage_entries:
        return []
    verify_parcel_tenant(order, actor)
    recorded = []
    with transaction.atomic():
        for entry in usage_entries:
            pkg_id = int(entry['packaging_item_id'])
            qty = max(1, int(entry.get('quantity', 1)))
            idem_key = f"pkg-{order.id}-{pkg_id}"
            existing = PackagingUsage.objects.filter(deduction_idempotency_key=idem_key).first()
            if existing:
                recorded.append(existing)
                continue

            pkg = PackagingItem.objects.select_for_update().filter(
                id=pkg_id,
                restaurant=order.restaurant,
                is_active=True,
            ).first()
            if not pkg:
                raise OrderTransitionError("Packaging inventory item not found.", code='pkg_not_found', http_status=404)
            if pkg.available_quantity < qty:
                raise OrderTransitionError(
                    f"Insufficient packaging stock for {pkg.name} (available: {pkg.available_quantity}, needed: {qty}).",
                    code='insufficient_packaging',
                    http_status=400,
                )
            PackagingItem.objects.filter(pk=pkg.pk).update(available_quantity=F('available_quantity') - qty)
            pkg.refresh_from_db()
            usage = PackagingUsage.objects.create(
                restaurant=order.restaurant,
                order=order,
                packaging_item=pkg,
                quantity_used=qty,
                unit_cost_snapshot=pkg.purchase_cost,
                unit_charge_snapshot=pkg.customer_charge,
                deduction_idempotency_key=idem_key,
                recorded_by=actor,
            )
            recorded.append(usage)
            if pkg.is_low_stock:
                KitchenNotification.objects.create(
                    restaurant=order.restaurant,
                    notification_type=KitchenNotification.NotificationType.GENERAL,
                    title=f"Low Packaging Stock: {pkg.name}",
                    message=f"Only {pkg.available_quantity} {pkg.unit} left (min threshold {pkg.minimum_stock}).",
                    related_order=order,
                )
    return recorded


def complete_parcel_packing(
    order_id,
    actor,
    checklist_data,
    package_count=1,
    usage_entries=None,
    mark_ready_for_pickup=True,
    override_reason='',
    notes='',
):
    if actor.role not in [User.Role.ADMIN, User.Role.MANAGER, User.Role.KITCHEN, User.Role.CHEF, User.Role.CASHIER, User.Role.PACKING] and not actor.is_superuser:
        raise UnauthorizedOrderAccess("Not authorized to complete parcel packing.")

    if actor.role in [User.Role.KITCHEN, User.Role.CHEF]:
        profile = getattr(actor, 'kitchen_profile', None)
        if profile and not profile.can_pack_orders:
            raise UnauthorizedOrderAccess("Kitchen profile lacks packing permission.")

    with transaction.atomic():
        order = Order.objects.select_for_update().filter(
            id=order_id,
            order_type__in=[Order.OrderType.PARCEL_PICKUP, Order.OrderType.DELIVERY],
        ).first()
        if not order:
            raise OrderTransitionError("Parcel order not found.", code='not_found', http_status=404)
        verify_parcel_tenant(order, actor)

        if order.status not in [Order.Status.READY_FOR_PACKING, Order.Status.PACKING]:
            raise OrderTransitionError("Order must be Ready for Packing or Packing before completing.", code='invalid_stage', http_status=400)

        packing_sess, _ = ParcelPackingSession.objects.select_for_update().get_or_create(
            order=order,
            defaults={'restaurant': order.restaurant},
        )
        for field in [
            'items_verified', 'quantities_verified', 'customizations_verified',
            'sauces_verified', 'containers_verified', 'accessories_added',
            'instructions_verified', 'seal_applied', 'final_inspection_passed',
        ]:
            if field in checklist_data:
                setattr(packing_sess, field, bool(checklist_data[field]))
        packing_sess.package_count = max(1, int(package_count or 1))
        packing_sess.notes = (notes or '').strip()
        packing_sess.packed_by = actor
        packing_sess.packing_started_at = packing_sess.packing_started_at or timezone.now()

        if not packing_sess.required_checks_complete:
            if (is_admin_or_manager(actor) or actor.is_superuser) and (override_reason or '').strip():
                packing_sess.override_reason = override_reason.strip()[:255]
            else:
                raise OrderTransitionError(
                    "Please complete required packing checks (items, quantities, containers, seal, and final inspection) before marking PACKED.",
                    code='packing_checks_incomplete',
                    http_status=400,
                )

        if usage_entries:
            deduct_packaging_for_order(order, actor, usage_entries)

        packing_sess.packed_at = timezone.now()
        packing_sess.save()

    transition_parcel_order_status(order_id, Order.Status.PACKED, actor, notes=notes or "Parcel packed & sealed.")
    if mark_ready_for_pickup:
        curr_ord = Order.objects.get(id=order_id)
        if curr_ord.order_type == Order.OrderType.DELIVERY:
            transition_parcel_order_status(order_id, Order.Status.READY_FOR_DELIVERY, actor, notes="Order packed and ready for delivery dispatch.")
            assignment, _ = DeliveryAssignment.objects.get_or_create(
                order=curr_ord,
                defaults={'restaurant': curr_ord.restaurant, 'status': DeliveryAssignment.Status.ASSIGNED},
            )
            if not assignment.delivery_otp_hash:
                assignment.generate_otp()
        else:
            transition_parcel_order_status(order_id, Order.Status.READY_FOR_PICKUP, actor, notes="Moved to pickup counter; customer pickup code active.")
    return Order.objects.get(id=order_id)


def regenerate_pickup_code(order_id, actor):
    """Issues a fresh single-use pickup code when an existing code expired or customer lost it."""
    if actor.role not in [User.Role.CASHIER, User.Role.ADMIN, User.Role.MANAGER, User.Role.PACKING] and not actor.is_superuser:
        raise UnauthorizedOrderAccess("Not authorized to regenerate pickup codes.")
    with transaction.atomic():
        order = Order.objects.select_for_update().filter(
            id=order_id,
            order_type__in=[Order.OrderType.PARCEL_PICKUP, Order.OrderType.DELIVERY],
        ).first()
        if not order:
            raise OrderTransitionError("Parcel order not found.", code='not_found', http_status=404)
        verify_parcel_tenant(order, actor)
        p_settings = ParcelSettings.get_for_restaurant(order.restaurant)
        verification, new_code = ParcelPickupVerification.generate_for_order(order, expiry_minutes=p_settings.pickup_code_expiry_minutes)
        verification.failed_attempts = 0
        verification.save(update_fields=['failed_attempts'])
        OrderStatusHistory.objects.create(
            order=order,
            restaurant=order.restaurant,
            from_status=order.status,
            to_status=order.status,
            changed_by=actor,
            actor_role=get_actor_role(actor),
            notes="Pickup verification code regenerated by staff.",
        )
    broadcast_parcel_event(order, event_type='pickup_code_regenerated')
    return order, new_code


def generate_pickup_verification_qr_png(order):
    """Generates PNG QR bytes containing order number & active pickup code for rapid counter scan."""
    ver = getattr(order, 'pickup_verification', None)
    code = ver.get_customer_code() if (ver and not ver.is_used) else ''
    payload = f"{order.order_number}|{code}" if code else order.order_number
    qr = qrcode.QRCode(version=1, error_correction=qrcode.constants.ERROR_CORRECT_M, box_size=8, border=2)
    qr.add_data(payload)
    qr.make(fit=True)
    img = qr.make_image(fill_color="#191520", back_color="#F6F0E8")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def assign_delivery_partner(order_id, delivery_user_id, actor):
    """Assigns or reassigns a DELIVERY staff member to a delivery order."""
    if actor.role not in [User.Role.ADMIN, User.Role.MANAGER, User.Role.CASHIER, User.Role.PACKING] and not actor.is_superuser:
        raise UnauthorizedOrderAccess("Not authorized to assign delivery staff.")

    with transaction.atomic():
        order = Order.objects.select_for_update().filter(id=order_id, order_type=Order.OrderType.DELIVERY).first()
        if not order:
            raise OrderTransitionError("Delivery order not found.", code='not_found', http_status=404)
        verify_parcel_tenant(order, actor)

        rider = User.objects.filter(
            id=delivery_user_id,
            restaurant=order.restaurant,
            role=User.Role.DELIVERY,
            is_active=True,
            is_suspended=False,
        ).first()
        if not rider:
            raise OrderTransitionError("Selected delivery partner is invalid or inactive for this restaurant.", code='invalid_rider', http_status=400)

        now = timezone.now()
        assignment, created = DeliveryAssignment.objects.select_for_update().get_or_create(
            order=order,
            defaults={
                'restaurant': order.restaurant,
                'delivery_person': rider,
                'assigned_by': actor,
                'status': DeliveryAssignment.Status.ASSIGNED,
                'assigned_at': now,
            },
        )
        prev_status = assignment.status
        if not created:
            assignment.delivery_person = rider
            assignment.assigned_by = actor
            assignment.assigned_at = now
            if assignment.status in [DeliveryAssignment.Status.FAILED, DeliveryAssignment.Status.RETURNED]:
                assignment.status = DeliveryAssignment.Status.ASSIGNED
            assignment.save()
        if not assignment.delivery_otp_hash:
            assignment.generate_otp()

        DeliveryStatusHistory.objects.create(
            assignment=assignment,
            from_status=prev_status if not created else '',
            to_status=assignment.status,
            changed_by=actor,
            notes=f"Assigned to delivery partner {rider.get_full_name() or rider.username}.",
        )
        if order.status in [Order.Status.PACKED, Order.Status.READY_FOR_DELIVERY, Order.Status.DELIVERY_FAILED]:
            order.status = Order.Status.ASSIGNED_TO_DELIVERY
            order.save(update_fields=['status', 'updated_at'])

    broadcast_parcel_event(order, event_type='delivery_assigned')
    return order, assignment


def transition_delivery_status(order_id, to_status, actor, otp_code='', reason='', proof_notes=''):
    """Transitions a DeliveryAssignment through COLLECTED -> OUT_FOR_DELIVERY -> DELIVERED / FAILED / RETURNED."""
    if actor.role not in [User.Role.DELIVERY, User.Role.ADMIN, User.Role.MANAGER] and not actor.is_superuser:
        raise UnauthorizedOrderAccess("Not authorized to update delivery status.")

    class _InvalidDeliveryOTP(Exception):
        def __init__(self, assignment_id):
            self.assignment_id = assignment_id

    try:
        with transaction.atomic():
            order = Order.objects.select_for_update().filter(id=order_id, order_type=Order.OrderType.DELIVERY).first()
            if not order:
                raise OrderTransitionError("Delivery order not found.", code='not_found', http_status=404)
            verify_parcel_tenant(order, actor)

            assignment = DeliveryAssignment.objects.select_for_update().filter(order=order).first()
            if not assignment:
                raise OrderTransitionError("Delivery assignment not found.", code='no_assignment', http_status=400)
            if actor.role == User.Role.DELIVERY and assignment.delivery_person_id != actor.id:
                raise UnauthorizedOrderAccess("You may only update deliveries assigned to you.")

            from superadmin.models import RestaurantConfig
            rest_cfg = RestaurantConfig.get_config(order.restaurant)
            prev_assign_status = assignment.status
            prev_order_status = order.status
            now = timezone.now()

            if to_status == DeliveryAssignment.Status.COLLECTED:
                assignment.status = DeliveryAssignment.Status.COLLECTED
                assignment.collected_at = now
            elif to_status == DeliveryAssignment.Status.OUT_FOR_DELIVERY:
                assignment.status = DeliveryAssignment.Status.OUT_FOR_DELIVERY
                assignment.collected_at = assignment.collected_at or now
                assignment.dispatched_at = now
                order.status = Order.Status.OUT_FOR_DELIVERY
                order.out_for_delivery_at = now
            elif to_status == DeliveryAssignment.Status.DELIVERED:
                if rest_cfg.require_delivery_otp and assignment.delivery_otp_hash:
                    if assignment.failed_attempts >= 5:
                        raise OrderTransitionError(
                            "Maximum delivery OTP attempts exceeded. Please ask a manager to verify delivery.",
                            code='delivery_otp_locked',
                            http_status=429,
                        )
                    if not assignment.verify_otp(otp_code):
                        raise _InvalidDeliveryOTP(assignment.id)
                assignment.status = DeliveryAssignment.Status.DELIVERED
                assignment.otp_verified_at = now
                assignment.delivered_at = now
                assignment.proof_notes = (proof_notes or '').strip()
                order.delivered_at = now
                order.handed_over_at = order.handed_over_at or now
                inv = order.invoices.first()
                order.status = Order.Status.COMPLETED if (inv and inv.status == Invoice.Status.PAID) else Order.Status.DELIVERED
            elif to_status == DeliveryAssignment.Status.FAILED:
                if not (reason or '').strip():
                    raise OrderTransitionError("A reason is required when marking delivery failed.", code='reason_required', http_status=400)
                assignment.status = DeliveryAssignment.Status.FAILED
                assignment.failed_at = now
                assignment.failure_reason = reason.strip()[:255]
                order.status = Order.Status.DELIVERY_FAILED
            elif to_status == DeliveryAssignment.Status.RETURNED:
                if not (reason or '').strip():
                    raise OrderTransitionError("A reason is required when returning order to restaurant.", code='reason_required', http_status=400)
                assignment.status = DeliveryAssignment.Status.RETURNED
                assignment.returned_at = now
                assignment.return_reason = reason.strip()[:255]
                order.status = Order.Status.RETURNED
            else:
                raise OrderTransitionError(f"Unsupported delivery transition '{to_status}'.", code='invalid_status', http_status=400)

            assignment.save()
            order.save()

            DeliveryStatusHistory.objects.create(
                assignment=assignment,
                from_status=prev_assign_status,
                to_status=assignment.status,
                changed_by=actor,
                notes=(reason or proof_notes or f"Delivery transitioned to {assignment.status}")[:255],
            )
            OrderStatusHistory.objects.create(
                order=order,
                restaurant=order.restaurant,
                from_status=prev_order_status,
                to_status=order.status,
                changed_by=actor,
                actor_role=get_actor_role(actor),
                reason=(reason or '').strip(),
                notes=(proof_notes or reason or f"Delivery status: {assignment.status}")[:255],
            )
    except _InvalidDeliveryOTP as exc:
        DeliveryAssignment.objects.filter(id=exc.assignment_id).update(
            failed_attempts=F('failed_attempts') + 1,
            updated_at=timezone.now(),
        )
        raise OrderTransitionError("Invalid customer delivery OTP code.", code='invalid_delivery_otp', http_status=400)
    broadcast_parcel_event(order, event_type=f"delivery_{to_status.lower()}")
    return order, assignment


def verify_and_complete_parcel_pickup(order_id, raw_code, actor, override_reason=''):
    if actor.role not in [User.Role.CASHIER, User.Role.ADMIN, User.Role.MANAGER] and not actor.is_superuser:
        raise UnauthorizedOrderAccess("Only authorized Cashier, Manager, or Admin may verify physical parcel handover.")

    clean_code = (raw_code or '').strip().upper()
    rl_key = f"parcel_pickup_fail_{actor.id}_{order_id}"
    fail_count = cache.get(rl_key, 0)
    if fail_count >= 5 and not ((is_admin_or_manager(actor) or actor.is_superuser) and (override_reason or '').strip()):
        raise OrderTransitionError("Too many failed pickup verification attempts. Please wait 5 minutes or request Admin override.", code='rate_limited', http_status=429)

    from django.db import OperationalError as DjangoOperationalError
    import time as _time

    order = None
    for attempt in range(4):
        try:
            with transaction.atomic():
                order = Order.objects.select_for_update().filter(id=order_id, order_type=Order.OrderType.PARCEL_PICKUP).first()
                if not order:
                    raise OrderTransitionError("Parcel order not found.", code='not_found', http_status=404)
                verify_parcel_tenant(order, actor)

                if order.status not in [Order.Status.READY_FOR_PICKUP, Order.Status.PICKUP_VERIFICATION]:
                    raise OrderTransitionError(
                        f"Order #{order.order_number} is {order.get_status_display()} and not ready for handover.",
                        code='not_ready_pickup',
                        http_status=400,
                    )

                verification = ParcelPickupVerification.objects.select_for_update().filter(order=order).first()
                if not verification:
                    raise OrderTransitionError("Pickup verification code has not been generated for this order.", code='no_pickup_code', http_status=400)

                if verification.is_used:
                    raise OrderTransitionError("This pickup code has already been redeemed and invalidated.", code='code_already_used', http_status=409)

                is_override = False
                if (is_admin_or_manager(actor) or actor.is_superuser) and (override_reason or '').strip():
                    is_override = True
                    verification.override_reason = override_reason.strip()[:255]
                else:
                    if timezone.now() > verification.expires_at:
                        KitchenNotification.objects.create(
                            restaurant=order.restaurant,
                            notification_type=KitchenNotification.NotificationType.PICKUP_FAILED,
                            title=f"Expired Pickup Code Attempt: #{order.order_number}",
                            message=f"Expired pickup code attempt by staff @{actor.username}.",
                            related_order=order,
                        )
                        raise OrderTransitionError("This pickup code has expired. Generate a fresh code or use an Admin override with reason.", code='code_expired', http_status=400)

                    expected_hash = ParcelPickupVerification.hash_code(clean_code)
                    if not clean_code or not hmac.compare_digest(verification.code_hash, expected_hash):
                        verification.failed_attempts += 1
                        verification.last_attempt_at = timezone.now()
                        verification.save(update_fields=['failed_attempts', 'last_attempt_at'])
                        cache.set(rl_key, fail_count + 1, 300)
                        if verification.failed_attempts >= 3:
                            KitchenNotification.objects.create(
                                restaurant=order.restaurant,
                                notification_type=KitchenNotification.NotificationType.PICKUP_FAILED,
                                title=f"Pickup Verification Alert: #{order.order_number}",
                                message=f"Multiple invalid pickup code attempts recorded ({verification.failed_attempts}).",
                                related_order=order,
                            )
                        raise OrderTransitionError("Invalid pickup verification code.", code='invalid_pickup_code', http_status=400)

                now = timezone.now()
                updated_rows = ParcelPickupVerification.objects.filter(
                    pk=verification.pk,
                    is_used=False,
                ).update(
                    is_used=True,
                    used_at=now,
                    verified_by=actor,
                    handed_over_by=actor,
                    handed_over_at=now,
                    override_reason=verification.override_reason,
                )
                if updated_rows != 1:
                    raise OrderTransitionError("This pickup code has already been redeemed and invalidated.", code='code_already_used', http_status=409)
                cache.delete(rl_key)

                order, _ = transition_parcel_order_status(
                    order_id,
                    Order.Status.HANDED_OVER,
                    actor,
                    reason=override_reason.strip() if is_override else '',
                    notes="Physical parcel handover verified via single-use pickup code." if not is_override else f"Admin pickup override handover: {override_reason}",
                    is_manual_override=is_override,
                )

                inv = order.invoices.first()
                if inv and inv.status == Invoice.Status.PAID:
                    order, _ = transition_parcel_order_status(
                        order_id,
                        Order.Status.COMPLETED,
                        actor,
                        notes="Handover verified and invoice settled in full.",
                    )
            break
        except DjangoOperationalError:
            if attempt >= 3:
                raise
            _time.sleep(0.03 * (attempt + 1))

    return order


def cancel_parcel_order(order_id, actor=None, reason='', is_customer=False, admin_override=False):
    with transaction.atomic():
        order = Order.objects.select_for_update().filter(
            id=order_id,
            order_type__in=[Order.OrderType.PARCEL_PICKUP, Order.OrderType.DELIVERY],
        ).first()
        if not order:
            raise OrderTransitionError("Parcel or Delivery order not found.", code='not_found', http_status=404)

        if not is_customer:
            verify_parcel_tenant(order, actor)

        if order.status in [Order.Status.COMPLETED, Order.Status.CANCELLED, Order.Status.REJECTED, Order.Status.HANDED_OVER]:
            raise OrderTransitionError(f"Order is already {order.get_status_display()} and cannot be cancelled.", code='already_final', http_status=400)

        p_settings = ParcelSettings.get_for_restaurant(order.restaurant)
        if not admin_override:
            if is_customer:
                if not is_parcel_cancellable_by_customer(order, p_settings):
                    raise OrderTransitionError(
                        "Cooking has already started for this parcel order, so cancellation is no longer available.",
                        code='cooking_started',
                        http_status=400,
                    )
            else:
                stage = order.status
                allowed_stage = (
                    (stage in [Order.Status.ORDER_PLACED, Order.Status.CONFIRMED, Order.Status.RECEIVED_BY_KITCHEN, Order.Status.PENDING] and p_settings.allow_cancel_before_accept)
                    or (stage in [Order.Status.ACCEPTED, Order.Status.PREPARING, Order.Status.PARTIALLY_READY] and p_settings.allow_cancel_during_prep)
                    or (stage in [Order.Status.READY_FOR_PACKING, Order.Status.PACKING] and p_settings.allow_cancel_before_packing)
                    or (stage == Order.Status.PACKED and p_settings.allow_cancel_after_packing)
                    or (stage in [Order.Status.READY_FOR_PICKUP, Order.Status.PICKUP_VERIFICATION] and p_settings.allow_cancel_ready_pickup)
                )
                if not allowed_stage:
                    raise OrderTransitionError(
                        f"Cancellation is not permitted in stage {order.get_status_display()} per restaurant policy.",
                        code='policy_blocked',
                        http_status=400,
                    )

        if admin_override and (not actor or not (is_admin_or_manager(actor) or actor.is_superuser)):
            raise UnauthorizedOrderAccess("Only Admin or Manager can override parcel cancellation policy.")

        clean_reason = (reason or '').strip() or "Cancelled by customer"
        if admin_override and not (reason or '').strip():
            raise OrderTransitionError("Mandatory reason required for admin cancellation override.", code='reason_required', http_status=400)

        prev_status = order.status
        was_packed = prev_status in [
            Order.Status.PACKED, Order.Status.READY_FOR_PICKUP, Order.Status.PICKUP_VERIFICATION,
            Order.Status.READY_FOR_DELIVERY, Order.Status.ASSIGNED_TO_DELIVERY,
        ]
        cancelled_subtotal = order.subtotal_amount

        now = timezone.now()
        order.status = Order.Status.CANCELLED
        order.cancelled_at = now
        order.cancellation_reason = clean_reason
        order.has_unseen_cancellation = True
        order.items.exclude(status__in=[OrderItem.ItemStatus.SERVED]).update(
            status=OrderItem.ItemStatus.CANCELLED,
            cancelled_at=now,
            cancellation_reason=clean_reason[:255],
        )
        order.calculate_totals(save=False)
        order.save()

        # Restore packaging inventory ONLY if not physically packed/consumed yet
        if not was_packed:
            for usage in order.packaging_usages.filter(restored_at__isnull=True):
                PackagingItem.objects.filter(pk=usage.packaging_item_id).update(
                    available_quantity=F('available_quantity') + usage.quantity_used
                )
                usage.restored_at = now
                usage.save(update_fields=['restored_at'])

        # Release pickup slot capacity if booked (no table/seat ever touched!)
        if order.scheduled_pickup_slot_id:
            PickupSlot.objects.filter(pk=order.scheduled_pickup_slot_id, booked_count__gt=0).update(
                booked_count=F('booked_count') - 1
            )

        # Update invoice / mark refund pending if paid
        for inv in order.invoices.all():
            inv.recalculate(save=True)

        OrderCancellationLog.objects.create(
            restaurant=order.restaurant,
            order=order,
            cancellation_type=OrderCancellationLog.CancellationType.ORDER,
            quantity=order.items.count(),
            amount_deducted=cancelled_subtotal,
            reason=clean_reason[:255],
            requested_by="Customer" if is_customer else (actor.get_full_name() or actor.username),
            status=OrderCancellationLog.LogStatus.CANCELLED,
            reviewed_by=actor if actor and not is_customer else None,
            resolved_at=now,
        )

        OrderStatusHistory.objects.create(
            order=order,
            restaurant=order.restaurant,
            from_status=prev_status,
            to_status=Order.Status.CANCELLED,
            changed_by=actor if actor and not is_customer else None,
            actor_role='CUSTOMER' if is_customer else get_actor_role(actor),
            is_manual_override=admin_override,
            reason=clean_reason,
            notes=f"Parcel cancelled ({clean_reason}). Packaging {'kept consumed' if was_packed else 'restored if unused'}.",
        )

    broadcast_parcel_event(order, event_type='parcel_cancelled')
    return order


def process_parcel_payment_webhook(payload_bytes, signature_header, event_id, gateway_provider='WEBHOOK'):
    """
    Fail-closed server-side webhook processor for online payments.
    Verifies HMAC-SHA256 signature against PARCEL_PAYMENT_WEBHOOK_SECRET,
    validates amount/currency/order ref, and enforces idempotent webhook_event_id.
    """
    from django.conf import settings as django_settings
    import json

    secret = os.environ.get('PARCEL_PAYMENT_WEBHOOK_SECRET') or getattr(django_settings, 'PARCEL_PAYMENT_WEBHOOK_SECRET', '')
    if not secret:
        raise OrderTransitionError("Online payment webhook secret is not configured on the server.", code='webhook_unconfigured', http_status=503)

    expected_sig = hmac.new(secret.encode('utf-8'), payload_bytes, hashlib.sha256).hexdigest()
    if not signature_header or not hmac.compare_digest(str(signature_header).strip(), expected_sig):
        raise OrderTransitionError("Invalid payment webhook signature.", code='invalid_signature', http_status=401)

    if event_id and Payment.objects.filter(webhook_event_id=event_id).exists():
        return Payment.objects.get(webhook_event_id=event_id), False

    try:
        data = json.loads(payload_bytes.decode('utf-8'))
        order_number = data.get('order_number')
        amount = Decimal(str(data.get('amount', '0')))
    except Exception:
        raise OrderTransitionError("Malformed payment webhook payload.", code='invalid_payload', http_status=400)

    status = str(data.get('status', '')).upper()
    gateway_payment_id = str(data.get('payment_id', '')).strip()

    order = Order.objects.filter(
        order_number=order_number,
        order_type__in=[Order.OrderType.PARCEL_PICKUP, Order.OrderType.DELIVERY],
    ).first()
    if not order:
        raise OrderTransitionError("Referenced parcel order not found.", code='order_not_found', http_status=404)
    if status not in ['CAPTURED', 'PAID', 'SUCCEEDED', 'COMPLETED']:
        raise OrderTransitionError(f"Non-settled gateway payment status: {status}.", code='payment_not_settled', http_status=400)

    with transaction.atomic():
        if event_id and Payment.objects.filter(webhook_event_id=event_id).exists():
            return Payment.objects.get(webhook_event_id=event_id), False
        if gateway_payment_id and Payment.objects.filter(gateway_payment_id=gateway_payment_id).exists():
            return Payment.objects.get(gateway_payment_id=gateway_payment_id), False

        invoice = Invoice.objects.select_for_update().filter(order=order).first()
        if not invoice:
            raise OrderTransitionError("Invoice missing for parcel order.", code='invoice_missing', http_status=404)
        if amount <= Decimal('0.00') or amount > invoice.balance_due:
            raise OrderTransitionError("Gateway payment amount mismatch.", code='amount_mismatch', http_status=400)

        payment = Payment.objects.create(
            restaurant=order.restaurant,
            invoice=invoice,
            payment_method=Payment.PaymentMethod.ONLINE,
            amount=amount,
            transaction_reference=gateway_payment_id[:100],
            gateway_provider=gateway_provider[:30],
            gateway_order_id=str(data.get('gateway_order_id', ''))[:120],
            gateway_payment_id=gateway_payment_id[:120],
            gateway_signature_verified=True,
            webhook_event_id=event_id[:120] if event_id else None,
            status=Payment.Status.COMPLETED,
            paid_by_name=order.customer_name,
            notes="Server-verified gateway webhook settlement",
        )
    broadcast_parcel_event(order, event_type='parcel_payment_verified')
    return payment, True


# ==============================================================================
# PARCEL QR LOCATION GEOFENCE VERIFICATION
# ==============================================================================

_PARCEL_AUTH_SALT = 'growwpark-parcel-location-auth'


def parcel_haversine_distance_meters(lat1, lon1, lat2, lon2):
    """Calculate great-circle distance between two lat/lon coordinates in meters."""
    import math
    r_earth = 6371000.0
    phi1 = math.radians(float(lat1))
    phi2 = math.radians(float(lat2))
    d_phi = math.radians(float(lat2) - float(lat1))
    d_lam = math.radians(float(lon2) - float(lon1))
    a = (math.sin(d_phi / 2.0) ** 2) + math.cos(phi1) * math.cos(phi2) * (math.sin(d_lam / 2.0) ** 2)
    c = 2.0 * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))
    return r_earth * c


def verify_parcel_authorization(request, restaurant, rest_config):
    """
    Verify customer location authorization for Parcel QR ordering when
    RestaurantConfig.location_verification_enabled is active.
    Returns (is_authorized: bool, reason: str).
    """
    if not rest_config or not getattr(rest_config, 'location_verification_enabled', False):
        return True, ''
    if getattr(rest_config, 'latitude', None) is None or getattr(rest_config, 'longitude', None) is None:
        return True, ''

    user = getattr(request, 'user', None)
    if user and getattr(user, 'is_authenticated', False):
        if user.is_superuser or (user.role != User.Role.CUSTOMER and user.restaurant_id == restaurant.id):
            return True, 'staff_session'

    from django.core import signing
    token = (
        request.COOKIES.get(f'rms_parcel_auth_{restaurant.id}')
        or (request.session.get(f'rms_parcel_auth_{restaurant.id}') if hasattr(request, 'session') else None)
    )
    if token:
        max_age = max(300, int(getattr(rest_config, 'qr_auth_expiry_minutes', 120) or 120) * 60)
        try:
            payload = signing.loads(token, salt=_PARCEL_AUTH_SALT, max_age=max_age)
            if isinstance(payload, dict) and payload.get('rid') == restaurant.id:
                return True, payload.get('method', 'GPS')
        except Exception:
            pass

    return False, 'location_verification_required'


def create_parcel_authorization_token(request, restaurant, rest_config, method='GPS', distance_meters=None):
    """Issue a signed, time-limited location authorization token for Parcel QR ordering."""
    from django.core import signing
    token = signing.dumps(
        {
            'rid': restaurant.id,
            'method': method,
            'dist': round(float(distance_meters), 1) if distance_meters is not None else None,
        },
        salt=_PARCEL_AUTH_SALT,
    )
    if hasattr(request, 'session'):
        request.session[f'rms_parcel_auth_{restaurant.id}'] = token
    return token
