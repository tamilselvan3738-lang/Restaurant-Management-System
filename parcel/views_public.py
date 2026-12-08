import json
import uuid
from decimal import Decimal

from django.contrib import messages
from django.core.cache import cache
from django.db.models import Prefetch, Q
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from accounts.models import User
from menu.models import Category, MenuItem, MenuItemCustomization, FoodCombo
from orders.models import Order, OrderNotification
from orders.services import OrderTransitionError
from parcel.models import ParcelCartItem, ParcelPickupVerification, ParcelSettings, PickupSlot
from parcel.services import (
    calculate_cart_totals,
    cancel_parcel_order,
    create_parcel_authorization_token,
    create_parcel_order_transaction,
    generate_pickup_verification_qr_png,
    get_or_create_parcel_cart,
    is_parcel_cancellable_by_customer,
    parcel_haversine_distance_meters,
    process_parcel_payment_webhook,
    record_parcel_qr_scan,
    resolve_parcel_qr_token,
    serialize_parcel_live_payload,
    verify_parcel_authorization,
)
from superadmin.models import RestaurantConfig


def _serialize_parcel_cart_items(totals):
    """Serialize calculated parcel cart items for menu templates and JSON API."""
    return [
        {
            'cart_item_id': it['cart_item_id'],
            'menu_item_id': it['menu_item_id'],
            'combo_id': it.get('combo_id'),
            'is_combo': bool(it.get('is_combo')),
            'name': it['name'],
            'quantity': it['quantity'],
            'size_name': it['size_name'],
            'addons': it['addons'],
            'effective_unit_price': str(it['effective_unit_price']),
            'line_total': str(it['line_total']),
            'special_instructions': it['special_instructions'],
        }
        for it in totals.get('items', [])
    ]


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

    if rest_config.location_verification_enabled:
        is_authorized, auth_reason = verify_parcel_authorization(request, restaurant, rest_config)
        if not is_authorized:
            return render(
                request,
                'parcel/location_verify.html',
                {
                    'restaurant': restaurant,
                    'rest_config': rest_config,
                    'qr_cfg': qr_cfg,
                    'qr_token': qr_token,
                    'auth_reason': auth_reason,
                },
            )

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
    )

    if category_slug:
        items_qs = items_qs.filter(category__slug=category_slug)
    if search_q:
        items_qs = items_qs.filter(Q(name__icontains=search_q) | Q(description__icontains=search_q))
    if diet_filter in ['VEG', 'NON_VEG', 'EGG']:
        items_qs = items_qs.filter(diet_type=diet_filter)

    req_mode = request.GET.get('mode', '').strip().upper()
    mode_key = f"parcel_mode_{restaurant.id}"
    if req_mode in ['TAKEAWAY', 'DELIVERY']:
        request.session[mode_key] = req_mode
    order_mode = request.session.get(mode_key, 'TAKEAWAY')
    if order_mode == 'DELIVERY' and not rest_config.delivery_enabled:
        order_mode = 'TAKEAWAY'

    combos = list(
        FoodCombo.objects.filter(restaurant=restaurant, is_available=True)
        .prefetch_related('items__menu_item')
        .order_by('name')
    )

    sess_key = f"parcel_active_tokens_{restaurant.id}"
    recent_tokens = list(request.session.get(sess_key, []))
    active_parcel_orders = []
    if recent_tokens:
        orders_by_tok = {
            o.customer_tracking_token: o
            for o in Order.objects.filter(
                restaurant=restaurant,
                order_type__in=[Order.OrderType.PARCEL_PICKUP, Order.OrderType.DELIVERY],
                customer_tracking_token__in=recent_tokens,
            ).order_by('-created_at')
        }
        for tok in reversed(recent_tokens):
            po = orders_by_tok.get(tok)
            if po and po.status not in [Order.Status.COMPLETED, Order.Status.CANCELLED, Order.Status.REJECTED]:
                po.can_cancel_order = is_parcel_cancellable_by_customer(po, p_settings)
                active_parcel_orders.append(po)

    resp = render(request, 'parcel/customer_menu.html', {
        'restaurant': restaurant,
        'rest_config': rest_config,
        'qr_config': qr_cfg,
        'parcel_settings': p_settings,
        'categories': categories,
        'items': items_qs,
        'combos': combos,
        'active_parcel_orders': active_parcel_orders,
        'order_mode': order_mode,
        'cart_totals': totals,
        'cart_items_json': json.dumps(_serialize_parcel_cart_items(totals)),
        'category_slug': category_slug,
        'search_q': search_q,
        'diet_filter': diet_filter,
        'currency': getattr(rest_config, 'currency', '₹') or '₹',
    })
    resp.set_cookie(f"parcel_cart_{restaurant.id}", cart.cart_token, max_age=86400, httponly=True, samesite='Lax')
    return resp


@require_POST
def parcel_verify_location(request, qr_token):
    """Verify customer GPS or Staff PIN before allowing Parcel QR scanning and ordering."""
    qr_cfg, _p_settings, code, err_msg = resolve_parcel_qr_token(qr_token)
    if code != 200:
        return JsonResponse({'status': 'error', 'message': err_msg}, status=code)

    restaurant = qr_cfg.restaurant
    rest_config = RestaurantConfig.get_config(restaurant)
    redirect_url = reverse('parcel:qr_entry', kwargs={'qr_token': qr_token})

    if request.content_type and 'application/json' in request.content_type:
        try:
            payload = json.loads(request.body.decode('utf-8') or '{}')
        except (ValueError, UnicodeDecodeError):
            payload = {}
    else:
        payload = request.POST

    if not rest_config.location_verification_enabled:
        auth_token = create_parcel_authorization_token(request, restaurant, rest_config, method='OPEN')
        resp = JsonResponse({'status': 'success', 'message': 'Location verification not required.', 'redirect_url': redirect_url})
        max_age = max(60, int(rest_config.qr_auth_expiry_minutes or 180) * 60)
        resp.set_cookie(f'rms_parcel_auth_{restaurant.id}', auth_token, max_age=max_age, httponly=True, samesite='Lax')
        return resp

    method = (payload.get('method') or 'gps').strip().lower()

    if method == 'staff':
        if not rest_config.allow_staff_assisted_verification:
            return JsonResponse({'status': 'error', 'message': 'Staff-assisted PIN verification is disabled.'}, status=403)
        staff_pin = (payload.get('staff_pin') or '').strip()
        staff_user = None
        if staff_pin:
            candidates = User.objects.filter(
                restaurant=restaurant,
                is_active=True,
                is_suspended=False,
                role__in=[
                    User.Role.ADMIN,
                    User.Role.MANAGER,
                    User.Role.CHEF,
                    User.Role.KITCHEN,
                    User.Role.PACKING,
                    User.Role.WAITER,
                    User.Role.CASHIER,
                ],
            ).exclude(pin_code__isnull=True).exclude(pin_code='')
            for candidate in candidates:
                if candidate.check_pin(staff_pin):
                    staff_user = candidate
                    break
        if not staff_user:
            return JsonResponse({'status': 'error', 'message': 'Invalid Staff PIN. Please check with restaurant staff.'}, status=403)

        auth_token = create_parcel_authorization_token(request, restaurant, rest_config, method='STAFF_PIN')
        resp = JsonResponse({'status': 'success', 'message': 'Unlocked by staff verification.', 'redirect_url': redirect_url})
        max_age = max(60, int(rest_config.qr_auth_expiry_minutes or 180) * 60)
        resp.set_cookie(f'rms_parcel_auth_{restaurant.id}', auth_token, max_age=max_age, httponly=True, samesite='Lax')
        return resp

    ip_addr = (request.META.get('HTTP_X_FORWARDED_FOR') or request.META.get('REMOTE_ADDR') or 'unknown').split(',')[0].strip()
    rl_key = f'parcel_geo_rl_{restaurant.id}_{ip_addr}'
    attempts = cache.get(rl_key, 0) + 1
    cache.set(rl_key, attempts, 60)
    if attempts > 20:
        return JsonResponse({'status': 'error', 'message': 'Too many location attempts. Please wait a minute and try again.'}, status=429)

    try:
        lat = float(payload.get('latitude'))
        lon = float(payload.get('longitude'))
        accuracy = float(payload.get('accuracy') or 0)
    except (TypeError, ValueError):
        return JsonResponse({'status': 'error', 'message': 'Valid GPS latitude and longitude are required to scan and order.'}, status=400)

    if rest_config.latitude is None or rest_config.longitude is None:
        return JsonResponse(
            {'status': 'error', 'message': 'Restaurant coordinates are not configured yet. Ask staff for Staff PIN unlock.'},
            status=400,
        )

    max_accuracy = float(getattr(rest_config, 'max_gps_accuracy_meters', 250) or 250)
    if accuracy > max_accuracy:
        return JsonResponse(
            {'status': 'error', 'message': f'GPS signal accuracy is too low ({int(round(accuracy))}m). Move to an open area or use Staff PIN.'},
            status=400,
        )

    distance = parcel_haversine_distance_meters(lat, lon, float(rest_config.latitude), float(rest_config.longitude))
    allowed_radius = float(rest_config.geofence_radius_meters or 100)
    if distance > allowed_radius:
        return JsonResponse(
            {
                'status': 'error',
                'out_of_location': True,
                'distance_meters': round(distance, 1),
                'allowed_radius_meters': int(allowed_radius),
                'message': (
                    f'You are out of the restaurant location ({int(round(distance))}m away, '
                    f'allowed radius: {int(allowed_radius)}m), so you cannot scan and order items.'
                ),
            },
            status=403,
        )

    auth_token = create_parcel_authorization_token(request, restaurant, rest_config, method='GPS', distance_meters=distance)
    resp = JsonResponse(
        {
            'status': 'success',
            'distance_meters': round(distance, 1),
            'message': f'Location verified ({int(round(distance))}m away). Opening parcel menu...',
            'redirect_url': redirect_url,
        }
    )
    max_age = max(60, int(rest_config.qr_auth_expiry_minutes or 180) * 60)
    resp.set_cookie(f'rms_parcel_auth_{restaurant.id}', auth_token, max_age=max_age, httponly=True, samesite='Lax')
    return resp


@require_POST
def parcel_cart_api(request, qr_token):
    """Add, update, remove, or clear parcel cart items with strict backend pricing & tenant isolation."""
    qr_cfg, p_settings, code, err_msg = resolve_parcel_qr_token(qr_token)
    if code != 200:
        return JsonResponse({'success': False, 'error': err_msg}, status=code)

    restaurant = qr_cfg.restaurant
    rest_config = RestaurantConfig.get_config(restaurant)
    if rest_config.location_verification_enabled:
        is_authorized, _ = verify_parcel_authorization(request, restaurant, rest_config)
        if not is_authorized:
            return JsonResponse(
                {
                    'success': False,
                    'out_of_location': True,
                    'error': 'You are out of the restaurant location, so you cannot scan and order items.',
                },
                status=403,
            )

    cart = get_or_create_parcel_cart(request, qr_cfg)
    try:
        data = json.loads(request.body.decode('utf-8')) if request.body and 'json' in (request.content_type or '') else request.POST
    except Exception:
        return JsonResponse({'success': False, 'error': 'Invalid request payload.'}, status=400)

    action = (data.get('action') or 'add').strip().lower()

    if action == 'clear':
        cart.items.all().delete()
    elif action == 'add':
        combo_id = data.get('combo_id')
        qty = max(1, min(50, int(data.get('quantity') or 1)))
        notes = (data.get('special_instructions') or '').strip()[:255]
        if combo_id:
            cb = FoodCombo.objects.filter(id=combo_id, restaurant=qr_cfg.restaurant, is_available=True).first()
            if not cb:
                return JsonResponse({'success': False, 'error': 'Selected food combo is unavailable.'}, status=400)
            matched_cb = ParcelCartItem.objects.filter(cart=cart, combo=cb, special_instructions=notes).first()
            if matched_cb:
                matched_cb.quantity = min(50, matched_cb.quantity + qty)
                matched_cb.save(update_fields=['quantity', 'updated_at'])
            else:
                ParcelCartItem.objects.create(cart=cart, combo=cb, special_instructions=notes, quantity=qty)
        else:
            mi_id = data.get('menu_item_id')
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
    serialized_items = _serialize_parcel_cart_items(totals)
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
    if rest_config.location_verification_enabled:
        is_authorized, auth_reason = verify_parcel_authorization(request, restaurant, rest_config)
        if not is_authorized:
            return render(
                request,
                'parcel/location_verify.html',
                {
                    'restaurant': restaurant,
                    'rest_config': rest_config,
                    'qr_cfg': qr_cfg,
                    'qr_token': qr_token,
                    'auth_reason': auth_reason,
                    'out_of_location_error': 'You are out of the restaurant location, so you cannot scan and order items.',
                },
                status=403,
            )

    cart = get_or_create_parcel_cart(request, qr_cfg)
    totals = calculate_cart_totals(cart, p_settings)

    mode_key = f"parcel_mode_{restaurant.id}"
    req_mode = (request.POST.get('order_mode') or request.GET.get('mode') or '').strip().upper()
    if req_mode in ['TAKEAWAY', 'DELIVERY']:
        request.session[mode_key] = req_mode
    order_mode = request.session.get(mode_key, 'TAKEAWAY')
    if order_mode == 'DELIVERY' and not rest_config.delivery_enabled:
        order_mode = 'TAKEAWAY'

    if not totals['items'] and request.method == 'GET':
        messages.info(request, "Your parcel cart is empty. Add items from the menu first.")
        return redirect('parcel:qr_entry', qr_token=qr_token)

    slots = []
    if p_settings.enable_scheduled_pickup and order_mode != 'DELIVERY':
        today = timezone.localdate()
        slots = list(
            PickupSlot.objects.filter(restaurant=restaurant, slot_date__gte=today, is_active=True)
            .order_by('slot_date', 'start_time')[:16]
        )

    delivery_fee = rest_config.calculate_delivery_charge(totals['subtotal']) if order_mode == 'DELIVERY' else Decimal('0.00')

    if request.method == 'POST':
        customer_name = request.POST.get('customer_name', '').strip()
        customer_phone = request.POST.get('customer_phone', '').strip()
        customer_email = request.POST.get('customer_email', '').strip()
        special_instructions = request.POST.get('special_instructions', '').strip()
        payment_method = request.POST.get('payment_method', 'CASH').strip()
        pickup_slot_id = request.POST.get('pickup_slot_id') or None
        idem_key = request.POST.get('idempotency_key', '').strip() or str(uuid.uuid4())
        target_type = Order.OrderType.DELIVERY if order_mode == 'DELIVERY' else Order.OrderType.PARCEL_PICKUP

        deliv_lat = request.POST.get('delivery_latitude') or None
        deliv_lng = request.POST.get('delivery_longitude') or None
        deliv_dist = request.POST.get('delivery_distance_km') or None

        try:
            from accounts.security_utils import get_trusted_client_ip, check_and_increment_rate_limit
            ip_addr = get_trusted_client_ip(request)
            ok, _ = check_and_increment_rate_limit(f"parcel_checkout_rl:{ip_addr}", limit=15, window_seconds=900)
            if not ok:
                raise OrderTransitionError("Too many checkout attempts. Please wait a few minutes and try again.", code='rate_limited', http_status=429)

            parsed_lat = Decimal(deliv_lat) if deliv_lat else None
            parsed_lng = Decimal(deliv_lng) if deliv_lng else None
            parsed_dist = Decimal(deliv_dist) if deliv_dist else None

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
                order_type=target_type,
                delivery_address=request.POST.get('delivery_address', ''),
                delivery_landmark=request.POST.get('delivery_landmark', ''),
                delivery_pincode=request.POST.get('delivery_pincode', ''),
                delivery_latitude=parsed_lat,
                delivery_longitude=parsed_lng,
                delivery_distance_km=parsed_dist,
            )
            sess_key = f"parcel_active_tokens_{restaurant.id}"
            tokens = [t for t in request.session.get(sess_key, []) if t != order.customer_tracking_token]
            tokens.append(order.customer_tracking_token)
            request.session[sess_key] = tokens[-8:]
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
        except (ValueError, TypeError, InvalidOperation):
            messages.error(request, "Invalid location coordinates or numeric input provided.")
        except Exception:
            messages.error(request, "Unable to complete checkout right now. Please verify your details and try again.")

    idempotency_key = str(uuid.uuid4())
    return render(request, 'parcel/customer_checkout.html', {
        'restaurant': restaurant,
        'rest_config': rest_config,
        'qr_config': qr_cfg,
        'parcel_settings': p_settings,
        'cart_totals': totals,
        'order_mode': order_mode,
        'delivery_fee': delivery_fee,
        'grand_total_with_delivery': totals['grand_total'] + delivery_fee,
        'accepted_methods': p_settings.accepted_payment_methods or ['CASH', 'UPI', 'ONLINE'],
        'pickup_slots': slots,
        'idempotency_key': idempotency_key,
        'currency': getattr(rest_config, 'currency', '₹') or '₹',
    })


def parcel_customer_track(request, tracking_token):
    """Customer Real-Time Parcel & Delivery Order Tracking Screen (authorized strictly by unguessable tracking_token)."""
    order = get_object_or_404(
        Order.objects.select_related('restaurant', 'accepted_by', 'scheduled_pickup_slot', 'delivery_assignment__delivery_person').prefetch_related('items__menu_item', 'invoices'),
        order_type__in=[Order.OrderType.PARCEL_PICKUP, Order.OrderType.DELIVERY],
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

    can_cancel = is_parcel_cancellable_by_customer(order, p_settings)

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
    order = Order.objects.select_related('restaurant', 'delivery_assignment__delivery_person').filter(
        order_type__in=[Order.OrderType.PARCEL_PICKUP, Order.OrderType.DELIVERY],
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
        order_type__in=[Order.OrderType.PARCEL_PICKUP, Order.OrderType.DELIVERY],
        customer_tracking_token=tracking_token,
    )
    reason = request.POST.get('reason', 'Cancelled by customer').strip() or 'Cancelled by customer'
    try:
        cancel_parcel_order(order.id, reason=reason, is_customer=True)
        messages.success(request, f"Parcel Order #{order.order_number} has been cancelled.")
    except OrderTransitionError as exc:
        messages.error(request, exc.message)
    next_url = request.POST.get('next', '').strip()
    if next_url.startswith('/') and not next_url.startswith('//'):
        return redirect(next_url)
    return redirect('parcel:customer_track', tracking_token=tracking_token)


def parcel_customer_pickup_qr(request, tracking_token):
    """Serves a crisp PNG Pickup Verification QR code for ready parcel orders."""
    order = get_object_or_404(
        Order.objects.select_related('pickup_verification'),
        order_type=Order.OrderType.PARCEL_PICKUP,
        customer_tracking_token=tracking_token,
    )
    return HttpResponse(generate_pickup_verification_qr_png(order), content_type='image/png')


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
