import json
import uuid
from decimal import Decimal

from django.contrib import messages
from django.db.models import Prefetch, Q
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from menu.models import Category, MenuItem, MenuItemCustomization
from orders.models import Order, OrderNotification
from orders.services import OrderTransitionError
from parcel.models import ParcelCartItem, ParcelPickupVerification, PickupSlot
from parcel.services import (
    calculate_cart_totals,
    cancel_parcel_order,
    create_parcel_order_transaction,
    get_or_create_parcel_cart,
    process_parcel_payment_webhook,
    record_parcel_qr_scan,
    resolve_parcel_qr_token,
    serialize_parcel_live_payload,
)
from superadmin.models import RestaurantConfig


def parcel_qr_entry(request, qr_token):
    """
    Direct Parcel QR Menu page.
    Never displays Dine-In table selection, dining session setup, seat allocation, or waiter controls.
    """
    qr_cfg, p_settings, code, err_msg = resolve_parcel_qr_token(qr_token)
    if code != 200:
        return render(
            request,
            'parcel/qr_unavailable.html',
            {'error_message': err_msg, 'status_code': code, 'restaurant': qr_cfg.restaurant if qr_cfg else None},
            status=code,
        )

    record_parcel_qr_scan(qr_cfg, request=request)
    restaurant = qr_cfg.restaurant
    rest_config = RestaurantConfig.get_config(restaurant)
    cart = get_or_create_parcel_cart(request, qr_cfg)
    totals = calculate_cart_totals(cart, p_settings)

    category_slug = request.GET.get('category', '').strip()
    search_q = request.GET.get('q', '').strip()
    diet_filter = request.GET.get('diet', '').strip().upper()

    categories = Category.objects.filter(
        restaurant=restaurant,
        is_active=True,
    ).order_by('display_order', 'name')

    items_qs = MenuItem.objects.filter(
        restaurant=restaurant,
        is_available=True,
        is_available_for_parcel=True,
        category__is_active=True,
    ).select_related('category').prefetch_related(
        Prefetch('customizations', queryset=MenuItemCustomization.objects.filter(is_active=True)),
        'dietary_tags',
    )

    if category_slug:
        items_qs = items_qs.filter(category__slug=category_slug)
    if search_q:
        items_qs = items_qs.filter(Q(name__icontains=search_q) | Q(description__icontains=search_q))
    if diet_filter in ['VEG', 'NON_VEG', 'EGG']:
        items_qs = items_qs.filter(diet_type=diet_filter)

    resp = render(request, 'parcel/customer_menu.html', {
        'restaurant': restaurant,
        'rest_config': rest_config,
        'qr_config': qr_cfg,
        'parcel_settings': p_settings,
        'categories': categories,
        'items': items_qs,
        'cart_totals': totals,
        'category_slug': category_slug,
        'search_q': search_q,
        'diet_filter': diet_filter,
        'currency': getattr(rest_config, 'currency', '₹') or '₹',
    })
    resp.set_cookie(f"parcel_cart_{restaurant.id}", cart.cart_token, max_age=86400, httponly=True, samesite='Lax')
    return resp


@require_POST
def parcel_cart_api(request, qr_token):
    """Add, update, remove, or clear parcel cart items with strict backend pricing & tenant isolation."""
    qr_cfg, p_settings, code, err_msg = resolve_parcel_qr_token(qr_token)
    if code != 200:
        return JsonResponse({'success': False, 'error': err_msg}, status=code)

    cart = get_or_create_parcel_cart(request, qr_cfg)
    try:
        data = json.loads(request.body.decode('utf-8')) if request.body and 'json' in (request.content_type or '') else request.POST
    except Exception:
        return JsonResponse({'success': False, 'error': 'Invalid request payload.'}, status=400)

    action = (data.get('action') or 'add').strip().lower()

    if action == 'clear':
        cart.items.all().delete()
    elif action == 'add':
        mi_id = data.get('menu_item_id')
        qty = max(1, min(50, int(data.get('quantity') or 1)))
        mi = MenuItem.objects.filter(
            id=mi_id,
            restaurant=qr_cfg.restaurant,
            is_available=True,
            is_available_for_parcel=True,
            category__is_active=True,
        ).first()
        if not mi:
            return JsonResponse({'success': False, 'error': 'This food item is unavailable for parcel ordering.'}, status=400)

        size_id = data.get('size_option_id') or None
        size_name = ''
        if size_id:
            sz = MenuItemCustomization.objects.filter(
                id=size_id,
                menu_item=mi,
                option_type=MenuItemCustomization.OptionType.SIZE,
                is_active=True,
            ).first()
            if not sz:
                return JsonResponse({'success': False, 'error': 'Invalid size selection.'}, status=400)
            size_id = sz.id
            size_name = sz.name

        raw_addons = data.get('addon_ids') or []
        if isinstance(raw_addons, str):
            raw_addons = [int(x) for x in raw_addons.split(',') if x.strip().isdigit()]
        else:
            raw_addons = [int(x) for x in raw_addons if str(x).isdigit()]
        valid_addons = sorted(
            MenuItemCustomization.objects.filter(
                id__in=raw_addons,
                menu_item=mi,
                option_type=MenuItemCustomization.OptionType.ADDON,
                is_active=True,
            ).values_list('id', flat=True)
        )
        notes = (data.get('special_instructions') or '').strip()[:255]

        existing = ParcelCartItem.objects.filter(
            cart=cart,
            menu_item=mi,
            size_option_id=size_id,
            special_instructions=notes,
        ).all()
        matched = None
        for ex in existing:
            if sorted(ex.addon_option_ids or []) == valid_addons:
                matched = ex
                break

        if matched:
            matched.quantity = min(50, matched.quantity + qty)
            matched.save(update_fields=['quantity', 'updated_at'])
        else:
            ParcelCartItem.objects.create(
                cart=cart,
                menu_item=mi,
                size_option_id=size_id,
                size_name=size_name,
                addon_option_ids=valid_addons,
                special_instructions=notes,
                quantity=qty,
            )
    elif action == 'update_qty':
        ci_id = data.get('cart_item_id')
        qty = int(data.get('quantity') or 0)
        ci = ParcelCartItem.objects.filter(id=ci_id, cart=cart).first()
        if not ci:
            return JsonResponse({'success': False, 'error': 'Cart item not found.'}, status=404)
        if qty <= 0:
            ci.delete()
        else:
            ci.quantity = min(50, qty)
            ci.save(update_fields=['quantity', 'updated_at'])
    elif action == 'remove':
        ci_id = data.get('cart_item_id')
        ParcelCartItem.objects.filter(id=ci_id, cart=cart).delete()

    totals = calculate_cart_totals(cart, p_settings)
    serialized_items = [
        {
            'cart_item_id': it['cart_item_id'],
            'menu_item_id': it['menu_item_id'],
            'name': it['name'],
            'quantity': it['quantity'],
            'size_name': it['size_name'],
            'addons': it['addons'],
            'effective_unit_price': str(it['effective_unit_price']),
            'line_total': str(it['line_total']),
            'special_instructions': it['special_instructions'],
        }
        for it in totals['items']
    ]
    resp = JsonResponse({
        'success': True,
        'total_quantity': totals['total_quantity'],
        'subtotal': str(totals['subtotal']),
        'packaging_charge': str(totals['packaging_charge']),
        'tax_amount': str(totals['tax_amount']),
        'grand_total': str(totals['grand_total']),
        'items': serialized_items,
    })
    resp.set_cookie(f"parcel_cart_{qr_cfg.restaurant_id}", cart.cart_token, max_age=86400, httponly=True, samesite='Lax')
    return resp


def parcel_checkout(request, qr_token):
    """Dedicated Parcel Checkout screen (Customer Name + Mobile + Payment Method -> Place Parcel Order)."""
    qr_cfg, p_settings, code, err_msg = resolve_parcel_qr_token(qr_token)
    if code != 200:
        return render(request, 'parcel/qr_unavailable.html', {'error_message': err_msg, 'status_code': code}, status=code)

    restaurant = qr_cfg.restaurant
    rest_config = RestaurantConfig.get_config(restaurant)
    cart = get_or_create_parcel_cart(request, qr_cfg)
    totals = calculate_cart_totals(cart, p_settings)

    if not totals['items'] and request.method == 'GET':
        messages.info(request, "Your parcel cart is empty. Add items from the menu first.")
        return redirect('parcel:qr_entry', qr_token=qr_token)

    slots = []
    if p_settings.enable_scheduled_pickup:
        today = timezone.localdate()
        slots = list(
            PickupSlot.objects.filter(restaurant=restaurant, slot_date__gte=today, is_active=True)
            .order_by('slot_date', 'start_time')[:16]
        )

    if request.method == 'POST':
        customer_name = request.POST.get('customer_name', '').strip()
        customer_phone = request.POST.get('customer_phone', '').strip()
        customer_email = request.POST.get('customer_email', '').strip()
        special_instructions = request.POST.get('special_instructions', '').strip()
        payment_method = request.POST.get('payment_method', 'CASH').strip()
        pickup_slot_id = request.POST.get('pickup_slot_id') or None
        idem_key = request.POST.get('idempotency_key', '').strip() or str(uuid.uuid4())

        try:
            order, created = create_parcel_order_transaction(
                restaurant=restaurant,
                parcel_settings=p_settings,
                customer_name=customer_name,
                customer_phone=customer_phone,
                payment_method=payment_method,
                idempotency_key=idem_key,
                cart=cart,
                customer_email=customer_email,
                special_instructions=special_instructions,
                pickup_slot_id=pickup_slot_id,
                qr_source='PARCEL_QR',
            )
            resp = redirect('parcel:customer_track', tracking_token=order.customer_tracking_token)
            resp.set_cookie(
                f"parcel_track_{order.id}",
                order.customer_tracking_token,
                max_age=86400 * 3,
                httponly=True,
                samesite='Lax',
            )
            return resp
        except OrderTransitionError as exc:
            messages.error(request, exc.message)

    idempotency_key = str(uuid.uuid4())
    return render(request, 'parcel/customer_checkout.html', {
        'restaurant': restaurant,
        'rest_config': rest_config,
        'qr_config': qr_cfg,
        'parcel_settings': p_settings,
        'cart_totals': totals,
        'accepted_methods': p_settings.accepted_payment_methods or ['CASH', 'UPI', 'ONLINE'],
        'pickup_slots': slots,
        'idempotency_key': idempotency_key,
        'currency': getattr(rest_config, 'currency', '₹') or '₹',
    })


def parcel_customer_track(request, tracking_token):
    """Customer Real-Time Parcel Order Tracking Screen (authorized strictly by unguessable tracking_token)."""
    order = get_object_or_404(
        Order.objects.select_related('restaurant', 'accepted_by', 'scheduled_pickup_slot').prefetch_related('items__menu_item', 'invoices'),
        order_type=Order.OrderType.PARCEL_PICKUP,
        customer_tracking_token=tracking_token,
    )
    restaurant = order.restaurant
    rest_config = RestaurantConfig.get_config(restaurant) if restaurant else None
    p_settings = ParcelSettings.get_for_restaurant(restaurant) if restaurant else None
    payload = serialize_parcel_live_payload(order)
    notifications = list(
        OrderNotification.objects.filter(order=order, target_role=OrderNotification.TargetRole.CUSTOMER)
        .order_by('-created_at')[:12]
    )
    qr_cfg = getattr(restaurant, 'parcel_qr', None) if restaurant else None

    can_cancel = False
    if p_settings and order.status not in [Order.Status.COMPLETED, Order.Status.CANCELLED, Order.Status.REJECTED, Order.Status.HANDED_OVER]:
        st = order.status
        can_cancel = (
            (st in [Order.Status.ORDER_PLACED, Order.Status.CONFIRMED, Order.Status.RECEIVED_BY_KITCHEN, Order.Status.PENDING] and p_settings.allow_cancel_before_accept)
            or (st in [Order.Status.ACCEPTED, Order.Status.PREPARING, Order.Status.PARTIALLY_READY] and p_settings.allow_cancel_during_prep)
            or (st in [Order.Status.READY_FOR_PACKING, Order.Status.PACKING] and p_settings.allow_cancel_before_packing)
            or (st == Order.Status.PACKED and p_settings.allow_cancel_after_packing)
            or (st in [Order.Status.READY_FOR_PICKUP, Order.Status.PICKUP_VERIFICATION] and p_settings.allow_cancel_ready_pickup)
        )

    return render(request, 'parcel/customer_tracking.html', {
        'order': order,
        'restaurant': restaurant,
        'rest_config': rest_config,
        'parcel_settings': p_settings,
        'live_payload': payload,
        'timeline_steps': payload['timeline'],
        'notifications': notifications,
        'qr_config': qr_cfg,
        'can_cancel': can_cancel,
        'invoice': order.invoices.first(),
        'currency': getattr(rest_config, 'currency', '₹') or '₹',
        'ws_path': f"/ws/parcel/tracking/{order.customer_tracking_token}/",
    })


def parcel_customer_track_live(request, tracking_token):
    order = Order.objects.select_related('restaurant').filter(
        order_type=Order.OrderType.PARCEL_PICKUP,
        customer_tracking_token=tracking_token,
    ).first()
    if not order:
        return JsonResponse({'error': 'Unauthorized or unknown tracking token'}, status=404)

    payload = serialize_parcel_live_payload(order)
    notifs = OrderNotification.objects.filter(
        order=order,
        target_role=OrderNotification.TargetRole.CUSTOMER,
    ).order_by('-created_at')[:12]
    payload['notifications'] = [
        {'id': n.id, 'title': n.title, 'message': n.message, 'time': n.created_at.strftime('%I:%M %p')}
        for n in notifs
    ]
    return JsonResponse(payload)


@require_POST
def parcel_customer_cancel(request, tracking_token):
    order = get_object_or_404(
        Order,
        order_type=Order.OrderType.PARCEL_PICKUP,
        customer_tracking_token=tracking_token,
    )
    reason = request.POST.get('reason', 'Cancelled by customer').strip() or 'Cancelled by customer'
    try:
        cancel_parcel_order(order.id, reason=reason, is_customer=True)
        messages.success(request, f"Parcel Order #{order.order_number} has been cancelled.")
    except OrderTransitionError as exc:
        messages.error(request, exc.message)
    return redirect('parcel:customer_track', tracking_token=tracking_token)


@csrf_exempt
@require_POST
def parcel_payment_webhook(request):
    """Fail-closed payment gateway webhook endpoint (HMAC-SHA256 + idempotency key)."""
    sig = request.META.get('HTTP_X_PARCEL_SIGNATURE', '')
    event_id = request.META.get('HTTP_X_WEBHOOK_EVENT_ID', '') or request.POST.get('event_id', '')
    provider = request.META.get('HTTP_X_PAYMENT_PROVIDER', 'GATEWAY')
    try:
        payment, created = process_parcel_payment_webhook(
            payload_bytes=request.body,
            signature_header=sig,
            event_id=event_id,
            gateway_provider=provider,
        )
        return JsonResponse({'success': True, 'created': created, 'payment_id': payment.id})
    except OrderTransitionError as exc:
        return JsonResponse({'success': False, 'error': exc.message, 'code': exc.code}, status=exc.http_status)
