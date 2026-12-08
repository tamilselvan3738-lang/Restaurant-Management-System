import json
from decimal import Decimal
from django.contrib import messages
from django.contrib.auth import logout, update_session_auth_hash
from django.contrib.auth.forms import PasswordChangeForm
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from accounts.decorators import chef_required
from accounts.forms import UserProfileForm
from accounts.models import Restaurant, User
from accounts.tenant_utils import get_current_restaurant, is_impersonating_restaurant
from kitchen.models import ItemAvailabilityReport, KitchenNotification, KitchenStaffProfile, KitchenStation
from menu.models import MenuItem
from orders.models import Order, OrderCancellationLog, OrderItem, OrderStatusHistory
from orders.services import (
    OrderTransitionError,
    accept_order_atomically,
    mark_order_item_unavailable,
    report_order_preparation_delay,
    transition_item_status,
    transition_order_status,
)


def get_user_restaurant(user, request=None):
    """Resolve the associated restaurant strictly scoped to the user/impersonation context."""
    if request is not None:
        rest = getattr(request, 'restaurant', None) or get_current_restaurant(request)
        if rest:
            return rest
        if getattr(user, 'is_superuser', False) and not getattr(request, 'is_impersonating', False) and not is_impersonating_restaurant(request):
            return None
    if hasattr(user, 'restaurant') and user.restaurant:
        return user.restaurant
    profile = getattr(user, 'kitchen_profile', None)
    if profile and profile.restaurant:
        return profile.restaurant
    return None


def get_chef_profile(user):
    """Retrieve or automatically create default KitchenStaffProfile for the user."""
    profile, _ = KitchenStaffProfile.objects.get_or_create(
        user=user,
        defaults={
            'restaurant': get_user_restaurant(user),
            'designation': KitchenStaffProfile.Designation.CHEF if user.role == User.Role.CHEF else KitchenStaffProfile.Designation.KITCHEN,
            'can_view_all_orders': True,
            'can_accept_orders': True,
            'can_update_status': True,
            'can_mark_ready': True,
            'can_cancel_items': True,
            'can_request_order_cancel': True,
            'can_report_unavailable': True,
            'can_view_kitchen_reports': True,
        }
    )
    return profile


def get_chef_orders_queryset(request):
    """Return orders queryset strictly scoped to the chef's restaurant and assigned station."""
    restaurant = get_user_restaurant(request.user, request=request)
    profile = get_chef_profile(request.user)

    qs = Order.objects.all().select_related('table', 'session', 'server', 'accepted_by', 'assigned_waiter').prefetch_related('items__menu_item', 'batches')

    if restaurant:
        qs = qs.filter(Q(restaurant=restaurant) | Q(restaurant__isnull=True, table__restaurant=restaurant))
    elif not request.user.is_superuser:
        return Order.objects.none()

    # Station scoping if chef is restricted to a specific kitchen station
    if not profile.can_view_all_orders and profile.assigned_station:
        qs = qs.filter(
            Q(items__kitchen_station=profile.assigned_station) |
            Q(items__menu_item__category__name__icontains=profile.assigned_station.name)
        ).distinct()

    return qs


# ==========================================
# 1. CHEF DASHBOARD OVERVIEW
# ==========================================
@chef_required
def chef_dashboard(request):
    profile = get_chef_profile(request.user)
    restaurant = get_user_restaurant(request.user, request=request)
    today = timezone.now().date()

    orders_qs = get_chef_orders_queryset(request)

    new_statuses = [
        Order.Status.PENDING, Order.Status.PLACED, Order.Status.RECEIVED,
        Order.Status.ORDER_PLACED, Order.Status.CONFIRMED, Order.Status.RECEIVED_BY_KITCHEN,
    ]
    ready_statuses = [
        Order.Status.READY, Order.Status.READY_FOR_PACKING,
        Order.Status.PICKUP_ACCEPTED, Order.Status.COLLECTED,
        Order.Status.OUT_FOR_SERVING, Order.Status.PARTIALLY_SERVED,
    ]
    done_statuses = [Order.Status.SERVED, Order.Status.HANDED_OVER, Order.Status.COMPLETED]
    cancelled_statuses = [Order.Status.CANCELLED, Order.Status.REJECTED]

    # Summary Cards (Live Counts from database across all 7 Kitchen sections)
    total_orders_today = orders_qs.filter(created_at__date=today).count()
    my_orders_count = orders_qs.filter(accepted_by=request.user).exclude(status__in=done_statuses + cancelled_statuses).count()
    new_orders_count = orders_qs.filter(status__in=new_statuses, accepted_by__isnull=True).count()
    pending_orders_count = new_orders_count
    accepted_orders_count = orders_qs.filter(status=Order.Status.ACCEPTED).count()
    preparing_orders_list = list(orders_qs.filter(status__in=[Order.Status.PREPARING, Order.Status.IN_KITCHEN]).order_by('created_at'))
    preparing_orders_count = len(preparing_orders_list)
    partially_ready_list = list(orders_qs.filter(status=Order.Status.PARTIALLY_READY).order_by('created_at'))
    partially_ready_count = len(partially_ready_list)
    ready_orders_list = list(orders_qs.filter(status__in=ready_statuses).order_by('-updated_at'))
    ready_orders_count = len(ready_orders_list)
    completed_today_count = orders_qs.filter(status__in=done_statuses, created_at__date=today).count()
    cancelled_today_count = orders_qs.filter(status__in=cancelled_statuses, created_at__date=today).count()

    delayed_orders_count = sum(1 for o in (preparing_orders_list + partially_ready_list) if o.is_delayed)

    # All 7 structured kitchen queues
    recent_incoming = orders_qs.filter(status__in=new_statuses, accepted_by__isnull=True).order_by('-created_at')[:10]
    orders_accepted = orders_qs.filter(status=Order.Status.ACCEPTED).order_by('created_at')[:10]
    orders_in_preparation = preparing_orders_list[:10]
    orders_partially_ready = partially_ready_list[:10]
    orders_ready = ready_orders_list[:10]
    orders_completed = orders_qs.filter(status__in=done_statuses).order_by('-updated_at')[:8]
    recent_cancelled = orders_qs.filter(status__in=cancelled_statuses, created_at__date=today).order_by('-updated_at')[:8]

    unread_notifications_count = KitchenNotification.objects.filter(
        Q(restaurant=restaurant) if restaurant else Q(restaurant__isnull=False),
        is_read=False
    ).count()

    context = {
        'profile': profile,
        'restaurant': restaurant,
        'today': today,
        # Summary metrics
        'total_orders_today': total_orders_today,
        'my_orders_count': my_orders_count,
        'new_orders_count': new_orders_count,
        'pending_orders_count': pending_orders_count,
        'accepted_orders_count': accepted_orders_count,
        'preparing_orders_count': preparing_orders_count,
        'partially_ready_count': partially_ready_count,
        'ready_orders_count': ready_orders_count,
        'completed_today_count': completed_today_count,
        'cancelled_today_count': cancelled_today_count,
        'delayed_orders_count': delayed_orders_count,
        # 7 Kitchen Queue Sections
        'recent_incoming': recent_incoming,
        'orders_accepted': orders_accepted,
        'orders_in_preparation': orders_in_preparation,
        'orders_partially_ready': orders_partially_ready,
        'orders_ready': orders_ready,
        'orders_completed': orders_completed,
        'recent_cancelled': recent_cancelled,
        'unread_notifications_count': unread_notifications_count,
    }
    return render(request, 'chef/dashboard.html', context)


# ==========================================
# 2. ORDER MANAGEMENT & STATUS LISTS
# ==========================================
@chef_required
def chef_order_list(request, status_filter=None):
    profile = get_chef_profile(request.user)
    restaurant = get_user_restaurant(request.user, request=request)
    today = timezone.now().date()

    # Base queryset
    qs = get_chef_orders_queryset(request)

    # Determine filter from URL param or GET query
    filter_val = (status_filter or request.GET.get('status', 'active')).lower()
    order_type_filter = request.GET.get('order_type', 'all').lower()
    search_query = request.GET.get('q', '').strip()
    date_filter = request.GET.get('date', '').strip()

    if order_type_filter == 'dinein':
        qs = qs.filter(order_type=Order.OrderType.DINE_IN)
    elif order_type_filter == 'parcel':
        qs = qs.filter(order_type=Order.OrderType.PARCEL_PICKUP)

    # Search filter (order ID, table, customer)
    if search_query:
        qs = qs.filter(
            Q(order_number__icontains=search_query) |
            Q(table__table_number__icontains=search_query) |
            Q(customer_name__icontains=search_query) |
            Q(items__menu_item__name__icontains=search_query)
        ).distinct()

    # Date filter
    if date_filter:
        try:
            qs = qs.filter(created_at__date=date_filter)
        except Exception:
            pass

    new_statuses = [
        Order.Status.PENDING, Order.Status.PLACED, Order.Status.RECEIVED,
        Order.Status.ORDER_PLACED, Order.Status.CONFIRMED, Order.Status.RECEIVED_BY_KITCHEN,
    ]
    ready_statuses = [
        Order.Status.READY, Order.Status.READY_FOR_PACKING,
        Order.Status.PICKUP_ACCEPTED, Order.Status.COLLECTED,
        Order.Status.OUT_FOR_SERVING, Order.Status.PARTIALLY_SERVED,
    ]
    done_statuses = [Order.Status.SERVED, Order.Status.HANDED_OVER, Order.Status.COMPLETED]
    cancelled_statuses = [Order.Status.CANCELLED, Order.Status.REJECTED]

    # Status filter
    if filter_val == 'my_orders':
        qs = qs.filter(accepted_by=request.user).exclude(status__in=done_statuses + cancelled_statuses)
    elif filter_val == 'active':
        qs = qs.exclude(status__in=done_statuses + cancelled_statuses)
    elif filter_val == 'completed':
        qs = qs.filter(status__in=done_statuses)
    elif filter_val == 'cancelled':
        qs = qs.filter(status__in=cancelled_statuses)
    elif filter_val == 'new':
        qs = qs.filter(status__in=new_statuses)
    elif filter_val == 'accepted':
        qs = qs.filter(status=Order.Status.ACCEPTED)
    elif filter_val == 'pending':
        qs = qs.filter(status__in=new_statuses)
    elif filter_val == 'preparing':
        qs = qs.filter(status__in=[Order.Status.PREPARING, Order.Status.IN_KITCHEN])
    elif filter_val == 'partially_ready':
        qs = qs.filter(status=Order.Status.PARTIALLY_READY)
    elif filter_val == 'ready_for_packing':
        qs = qs.filter(status=Order.Status.READY_FOR_PACKING)
    elif filter_val == 'ready':
        qs = qs.filter(status__in=ready_statuses)
    elif filter_val == 'today':
        qs = qs.filter(created_at__date=today)
    elif filter_val == 'delayed':
        delayed_ids = [o.id for o in qs if o.is_delayed or o.is_serving_delayed]
        qs = qs.filter(id__in=delayed_ids)

    qs = qs.order_by('-created_at')

    base_qs = get_chef_orders_queryset(request)
    if date_filter:
        base_qs = base_qs.filter(created_at__date=date_filter)

    counts = {
        'all': base_qs.count(),
        'my_orders': base_qs.filter(accepted_by=request.user).exclude(status__in=done_statuses + cancelled_statuses).count(),
        'active': base_qs.exclude(status__in=done_statuses + cancelled_statuses).count(),
        'new': base_qs.filter(status__in=new_statuses).count(),
        'accepted': base_qs.filter(status=Order.Status.ACCEPTED).count(),
        'preparing': base_qs.filter(status__in=[Order.Status.PREPARING, Order.Status.IN_KITCHEN]).count(),
        'partially_ready': base_qs.filter(status=Order.Status.PARTIALLY_READY).count(),
        'ready_for_packing': base_qs.filter(status=Order.Status.READY_FOR_PACKING).count(),
        'ready': base_qs.filter(status__in=ready_statuses).count(),
        'parcel_active': base_qs.filter(order_type=Order.OrderType.PARCEL_PICKUP).exclude(status__in=done_statuses + cancelled_statuses).count(),
        'completed': base_qs.filter(status__in=done_statuses).count(),
        'cancelled': base_qs.filter(status__in=cancelled_statuses).count(),
        'today': base_qs.filter(created_at__date=today).count(),
        'delayed': sum(1 for o in base_qs if o.is_delayed or o.is_serving_delayed),
    }

    context = {
        'profile': profile,
        'restaurant': restaurant,
        'orders': qs,
        'status_filter': filter_val,
        'order_type_filter': order_type_filter,
        'current_filter': filter_val,
        'counts': counts,
        'search_query': search_query,
        'date_filter': date_filter,
    }
    return render(request, 'chef/order_list.html', context)


# ==========================================
# 3. ORDER DETAILS & ITEM PROGRESSION
# ==========================================
@chef_required
def chef_order_detail(request, order_id):
    profile = get_chef_profile(request.user)
    restaurant = get_user_restaurant(request.user, request=request)

    order_qs = Order.objects.select_related('table', 'session', 'server').prefetch_related('items__menu_item')
    if restaurant:
        order = get_object_or_404(order_qs, id=order_id, restaurant=restaurant)
    elif request.user.is_superuser:
        order = get_object_or_404(order_qs, id=order_id)
    else:
        raise Http404("Order not found.")

    items = order.items.all().order_by('created_at')
    status_history = order.status_history.all().select_related('changed_by')[:15]
    cancellation_logs = order.cancellation_logs.all().select_related('reviewed_by')

    # Mark unseen extras or cancellations as seen by kitchen
    if order.has_unseen_extra:
        order.has_unseen_extra = False
        order.save(update_fields=['has_unseen_extra'])

    context = {
        'profile': profile,
        'restaurant': restaurant,
        'order': order,
        'items': items,
        'status_history': status_history,
        'cancellation_logs': cancellation_logs,
        # Perm flags
        'can_accept_orders': profile.can_accept_orders,
        'can_update_status': profile.can_update_status,
        'can_mark_ready': profile.can_mark_ready,
        'can_cancel_items': profile.can_cancel_items,
        'can_request_order_cancel': profile.can_request_order_cancel,
    }
    return render(request, 'chef/order_detail.html', context)


# ==========================================
# 4. ORDER STATUS ACTIONS (ACCEPT, UPDATE)
# ==========================================
@chef_required
@require_POST
def chef_accept_order(request, order_id):
    profile = get_chef_profile(request.user)
    if not profile.can_accept_orders and not request.user.is_superuser:
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            return JsonResponse({'success': False, 'error': 'Permission denied: Cannot accept orders.'}, status=403)
        messages.error(request, "You do not have permission to accept orders.")
        return redirect('chef:order_detail', order_id=order_id)

    stage_req = (request.POST.get('stage') or request.POST.get('mode') or '').strip().upper()
    mode = 'accept_only' if stage_req in ('ACCEPTED', 'ACCEPT_ONLY') else 'accept_and_start'
    idempotency_key = request.POST.get('idempotency_key', '').strip() or None
    impersonated = getattr(request, 'restaurant', None) if getattr(request, 'is_impersonating', False) else None

    try:
        order, changed = accept_order_atomically(
            order_id=order_id,
            chef_user=request.user,
            mode=mode,
            idempotency_key=idempotency_key,
            impersonated_restaurant=impersonated,
        )
        staff_name = order.accepted_by_name or request.user.username
        msg = "You have successfully accepted this order." if changed else "You have already accepted this order."
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            return JsonResponse({
                'success': True,
                'changed': changed,
                'message': msg,
                'status': order.status,
                'status_display': order.get_status_display(),
                'accepted_by': staff_name,
                'accepted_at': order.accepted_at.strftime('%I:%M %p') if order.accepted_at else None,
            })
        if changed:
            messages.success(request, msg)
        else:
            messages.info(request, msg)
        return redirect('chef:order_detail', order_id=order_id)
    except OrderTransitionError as exc:
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            return JsonResponse({'success': False, 'error': exc.message, 'code': exc.code}, status=exc.http_status)
        if exc.http_status == 409:
            messages.warning(request, exc.message)
        else:
            messages.error(request, exc.message)
        if exc.http_status == 404:
            return redirect('chef:orders')
        return redirect('chef:order_detail', order_id=order_id)


@chef_required
@require_POST
def chef_reject_order(request, order_id):
    profile = get_chef_profile(request.user)
    if not profile.can_reject_orders and not request.user.is_strict_admin_or_manager and not request.user.is_superuser:
        messages.error(request, "Permission denied: you are not authorized to reject orders.")
        return redirect('chef:order_detail', order_id=order_id)

    reason = request.POST.get('reason', '').strip()
    if not reason:
        messages.error(request, "Please specify a mandatory reason when rejecting an order.")
        return redirect('chef:order_detail', order_id=order_id)

    impersonated = getattr(request, 'restaurant', None) if getattr(request, 'is_impersonating', False) else None
    try:
        order, _ = transition_order_status(
            order_id=order_id,
            to_status=Order.Status.REJECTED,
            actor=request.user,
            reason=reason,
            impersonated_restaurant=impersonated,
        )
        messages.warning(request, f"Order #{order.order_number} rejected ({reason}).")
    except OrderTransitionError as exc:
        messages.error(request, exc.message)
    return redirect('chef:order_detail', order_id=order_id)


@chef_required
@require_POST
def chef_update_order_status(request, order_id):
    profile = get_chef_profile(request.user)
    if not profile.can_update_status and not request.user.is_superuser:
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            return JsonResponse({'success': False, 'error': 'Permission denied: Cannot update order status.'}, status=403)
        messages.error(request, "Permission denied to update order status.")
        return redirect('chef:order_detail', order_id=order_id)

    new_status = request.POST.get('status', '').strip()
    notes = request.POST.get('notes', '').strip()
    reason = request.POST.get('reason', '').strip()
    idempotency_key = request.POST.get('idempotency_key', '').strip() or None
    impersonated = getattr(request, 'restaurant', None) if getattr(request, 'is_impersonating', False) else None

    try:
        order, _ = transition_order_status(
            order_id=order_id,
            to_status=new_status,
            actor=request.user,
            reason=reason,
            notes=notes,
            idempotency_key=idempotency_key,
            impersonated_restaurant=impersonated,
        )
    except OrderTransitionError as exc:
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            return JsonResponse({'success': False, 'error': exc.message, 'code': exc.code}, status=exc.http_status)
        messages.error(request, exc.message)
        return redirect('chef:order_detail', order_id=order_id)

    if new_status == Order.Status.READY:
        msg = f"Order #{order.order_number} marked as COOK COMPLETE – READY. Waiter & customer notified (expected serving window: 5 minutes)."
    elif new_status == Order.Status.SERVED:
        msg = f"Order #{order.order_number} marked as SERVED."
    else:
        msg = f"Order #{order.order_number} status updated to {order.get_status_display()}."

    if request.headers.get('x-requested-with') == 'XMLHttpRequest':
        return JsonResponse({
            'success': True,
            'message': msg,
            'status': order.status,
            'status_display': order.get_status_display(),
            'ready_at': order.ready_at.strftime('%I:%M %p') if order.ready_at else None,
            'serving_countdown': order.serving_countdown_remaining_seconds,
        })
    messages.success(request, msg)
    return redirect('chef:order_detail', order_id=order_id)


# ==========================================
# 5. INDIVIDUAL ITEM STATUS PROGRESSION & DELAY / UNAVAILABLE
# ==========================================
@chef_required
@require_POST
def chef_update_item_status(request, item_id):
    profile = get_chef_profile(request.user)
    new_status = request.POST.get('status', '').strip()
    idempotency_key = request.POST.get('idempotency_key', '').strip() or None
    impersonated = getattr(request, 'restaurant', None) if getattr(request, 'is_impersonating', False) else None

    if new_status in [OrderItem.ItemStatus.COOKING, OrderItem.ItemStatus.PREPARING] and not profile.can_update_status and not request.user.is_superuser:
        return JsonResponse({'success': False, 'error': 'Permission denied.'}, status=403)
    if new_status == OrderItem.ItemStatus.READY and not profile.can_mark_ready and not request.user.is_superuser:
        return JsonResponse({'success': False, 'error': 'Permission denied.'}, status=403)

    try:
        item, _ = transition_item_status(
            item_id=item_id,
            to_status=new_status,
            actor=request.user,
            idempotency_key=idempotency_key,
            impersonated_restaurant=impersonated,
        )
        item.order.refresh_from_db()
        msg = f"{item.menu_item.name} updated to {item.get_status_display()}."
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            return JsonResponse({
                'success': True,
                'message': msg,
                'item_id': item.id,
                'item_status': item.status,
                'item_status_display': item.get_status_display(),
                'order_status': item.order.status,
                'order_status_display': item.order.get_status_display(),
            })
        messages.success(request, msg)
        return redirect('chef:order_detail', order_id=item.order_id)
    except OrderTransitionError as exc:
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            return JsonResponse({'success': False, 'error': exc.message}, status=exc.http_status)
        messages.error(request, exc.message)
        return redirect('chef:orders')


@chef_required
@require_POST
def chef_report_delay(request, order_id):
    reason = request.POST.get('reason', '').strip() or 'High kitchen demand'
    extra_mins = request.POST.get('additional_minutes', '10')
    impersonated = getattr(request, 'restaurant', None) if getattr(request, 'is_impersonating', False) else None
    try:
        order = report_order_preparation_delay(
            order_id=order_id,
            actor=request.user,
            reason=reason,
            additional_minutes=extra_mins,
            impersonated_restaurant=impersonated,
        )
        msg = f"Preparation delay notice recorded for #{order.order_number}. Customer and Admin notified."
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            return JsonResponse({'success': True, 'message': msg, 'expected_ready_at': order.expected_ready_at.strftime('%I:%M %p') if order.expected_ready_at else None})
        messages.info(request, msg)
    except OrderTransitionError as exc:
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            return JsonResponse({'success': False, 'error': exc.message}, status=exc.http_status)
        messages.error(request, exc.message)
    return redirect('chef:order_detail', order_id=order_id)


@chef_required
@require_POST
def chef_mark_item_unavailable(request, item_id):
    reason = request.POST.get('reason', '').strip() or 'Ingredient depleted'
    impersonated = getattr(request, 'restaurant', None) if getattr(request, 'is_impersonating', False) else None
    try:
        item = mark_order_item_unavailable(
            item_id=item_id,
            actor=request.user,
            reason=reason,
            impersonated_restaurant=impersonated,
        )
        msg = f"{item.menu_item.name} marked unavailable. Customer and Admin alerted and bill recalculated."
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            return JsonResponse({'success': True, 'message': msg, 'order_status': item.order.status})
        messages.warning(request, msg)
        return redirect('chef:order_detail', order_id=item.order_id)
    except OrderTransitionError as exc:
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            return JsonResponse({'success': False, 'error': exc.message}, status=exc.http_status)
        messages.error(request, exc.message)
        return redirect('chef:orders')


# ==========================================
# 6. INDIVIDUAL FOOD ITEM CANCELLATION
# ==========================================
@chef_required
@require_POST
def chef_cancel_item(request, item_id):
    profile = get_chef_profile(request.user)
    if not profile.can_cancel_items and not request.user.is_superuser:
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            return JsonResponse({'success': False, 'error': 'Permission denied: Cannot cancel food items.'}, status=403)
        messages.error(request, "Permission denied to cancel food items.")
        return redirect('chef:dashboard')

    restaurant = get_user_restaurant(request.user, request=request)
    item_filter = {'id': item_id}
    if restaurant:
        item_filter['order__restaurant'] = restaurant
    elif not request.user.is_superuser:
        raise Http404("Tenant context required.")
    item = get_object_or_404(OrderItem.objects.select_related('order', 'menu_item'), **item_filter)
    order = item.order
    reason_code = request.POST.get('reason_code', 'Other')
    custom_notes = request.POST.get('reason_notes', '').strip()
    full_reason = f"{reason_code}: {custom_notes}" if custom_notes else reason_code

    if item.status == OrderItem.ItemStatus.CANCELLED:
        err = "This item has already been cancelled."
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            return JsonResponse({'success': False, 'error': err}, status=400)
        messages.warning(request, err)
        return redirect('chef:order_detail', order_id=order.id)

    # If item is already READY or SERVED, require manager authorization
    if item.status in [OrderItem.ItemStatus.READY, OrderItem.ItemStatus.SERVED] and not profile.can_approve_order_cancel:
        err = "Cannot cancel an already completed item without manager authorization."
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            return JsonResponse({'success': False, 'error': err}, status=403)
        messages.error(request, err)
        return redirect('chef:order_detail', order_id=order.id)

    now = timezone.now()
    deducted_amount = item.total_price

    with transaction.atomic():
        # Update item
        item.status = OrderItem.ItemStatus.CANCELLED
        item.cancelled_at = now
        item.cancellation_reason = full_reason
        item.cancelled_by = request.user.get_full_name() or request.user.username
        item.save()

        # Create cancellation log
        OrderCancellationLog.objects.create(
            order=order,
            order_item=item,
            cancellation_type=OrderCancellationLog.CancellationType.ITEM,
            item_name=item.menu_item.name,
            quantity=item.quantity,
            amount_deducted=deducted_amount,
            reason=full_reason,
            requested_by=f"Chef {request.user.get_full_name() or request.user.username}",
            status=OrderCancellationLog.LogStatus.CANCELLED,
            reviewed_by=request.user,
            resolved_at=now,
        )

        # If this item was part of a combo, adjust the combo header price proportionally
        if item.is_combo_component and item.combo:
            header = order.items.filter(combo=item.combo, is_combo_header=True).first()
            if header and item.combo.individual_total_price > Decimal('0.00'):
                item_val = item.quantity * item.menu_item.price
                proportional_deduction = round((item_val / item.combo.individual_total_price) * item.combo.price, 2)
                header.unit_price = max(Decimal('0.00'), header.unit_price - proportional_deduction)
                header.save(update_fields=['unit_price'])
                deducted_amount = proportional_deduction

        # Recalculate bill totals according to billing policy
        order.calculate_totals()

        # Update session invoice if attached
        if order.session:
            for inv in order.session.invoices.all():
                inv.recalculate(save=True)

        # Check if all items in the order are now cancelled
        if not order.items.exclude(status=OrderItem.ItemStatus.CANCELLED).exists():
            order.status = Order.Status.CANCELLED
            order.cancelled_at = now
            order.cancellation_reason = f"All items cancelled in kitchen: {full_reason}"
            order.save(update_fields=['status', 'cancelled_at', 'cancellation_reason', 'updated_at'])

        # Notify Admin / Floor Staff
        KitchenNotification.objects.create(
            restaurant=order.restaurant or get_user_restaurant(request.user, request=request),
            notification_type=KitchenNotification.NotificationType.ORDER_CANCELLED,
            title=f"Item Cancelled: {item.menu_item.name}",
            message=f"Kitchen cancelled {item.quantity}x {item.menu_item.name} for {order.order_number}. Reason: {full_reason}",
            related_order=order,
        )

    msg = f"Successfully cancelled {item.quantity}x {item.menu_item.name}. Bill recalculated."
    if request.headers.get('x-requested-with') == 'XMLHttpRequest':
        return JsonResponse({
            'success': True,
            'message': msg,
            'item_id': item.id,
            'deducted_amount': str(deducted_amount),
            'new_order_total': str(order.total_amount),
            'order_status': order.status,
            'order_status_display': order.get_status_display(),
        })
    messages.success(request, msg)
    return redirect('chef:order_detail', order_id=order.id)


# ==========================================
# 7. ENTIRE ORDER CANCELLATION REQUEST
# ==========================================
@chef_required
@require_POST
def chef_request_order_cancel(request, order_id):
    profile = get_chef_profile(request.user)
    if not profile.can_request_order_cancel and not request.user.is_superuser:
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            return JsonResponse({'success': False, 'error': 'Permission denied: Cannot request order cancellation.'}, status=403)
        messages.error(request, "Permission denied to request order cancellation.")
        return redirect('chef:order_detail', order_id=order_id)

    restaurant = get_user_restaurant(request.user, request=request)
    order_filter = {'id': order_id}
    if restaurant:
        order_filter['restaurant'] = restaurant
    elif not request.user.is_superuser:
        raise Http404("Tenant context required.")
    order = get_object_or_404(Order, **order_filter)
    reason = request.POST.get('reason', '').strip()
    if not reason:
        reason = "Kitchen unable to fulfill order."

    now = timezone.now()

    # If Chef has direct manager approval authority
    if profile.can_approve_order_cancel or request.user.is_superuser:
        with transaction.atomic():
            # Cancel all active items
            for item in order.items.exclude(status=OrderItem.ItemStatus.CANCELLED):
                item.status = OrderItem.ItemStatus.CANCELLED
                item.cancelled_at = now
                item.cancellation_reason = reason
                item.cancelled_by = request.user.get_full_name() or request.user.username
                item.save()

            order.status = Order.Status.CANCELLED
            order.cancelled_at = now
            order.cancellation_reason = reason
            order.cancellation_requested_by = f"Chef {request.user.get_full_name() or request.user.username}"
            order.save()
            order.calculate_totals()

            # Log
            OrderCancellationLog.objects.create(
                order=order,
                cancellation_type=OrderCancellationLog.CancellationType.ORDER,
                item_name="Entire Order",
                quantity=order.total_items,
                amount_deducted=order.total_amount,
                reason=reason,
                requested_by=f"Chef {request.user.get_full_name() or request.user.username}",
                status=OrderCancellationLog.LogStatus.APPROVED,
                reviewed_by=request.user,
                resolved_at=now,
            )

            # Notification
            KitchenNotification.objects.create(
                restaurant=order.restaurant or get_user_restaurant(request.user, request=request),
                notification_type=KitchenNotification.NotificationType.ORDER_CANCELLED,
                title=f"Order Cancelled: {order.order_number}",
                message=f"Entire order {order.order_number} cancelled by Chef {request.user.get_full_name()}. Reason: {reason}",
                related_order=order,
            )

        msg = f"Entire order {order.order_number} has been cancelled directly."
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            return JsonResponse({'success': True, 'message': msg, 'status': 'CANCELLED'})
        messages.success(request, msg)
        return redirect('chef:order_detail', order_id=order.id)

    # Standard flow: submit request to Restaurant Admin for review
    with transaction.atomic():
        order.has_unseen_cancellation = True
        order.save(update_fields=['has_unseen_cancellation'])

        OrderCancellationLog.objects.create(
            order=order,
            cancellation_type=OrderCancellationLog.CancellationType.ORDER,
            item_name="Entire Order",
            quantity=order.total_items,
            amount_deducted=order.total_amount,
            reason=reason,
            requested_by=f"Chef {request.user.get_full_name() or request.user.username}",
            status=OrderCancellationLog.LogStatus.REQUESTED,
        )

        KitchenNotification.objects.create(
            restaurant=get_user_restaurant(request.user),
            notification_type=KitchenNotification.NotificationType.CANCELLATION_REQUEST,
            title=f"Order Cancellation Requested: {order.order_number}",
            message=f"Kitchen requested cancellation of order {order.order_number} (Table {order.table.table_number if order.table else '-'}). Reason: {reason}",
            related_order=order,
        )

    msg = f"Cancellation request submitted to Restaurant Admin for order {order.order_number}."
    if request.headers.get('x-requested-with') == 'XMLHttpRequest':
        return JsonResponse({'success': True, 'message': msg, 'status': 'REQUESTED'})
    messages.info(request, msg)
    return redirect('chef:order_detail', order_id=order.id)


# ==========================================
# 8. CANCELLATION REQUESTS & LOGS (REDIRECTED)
# ==========================================
@chef_required
def chef_cancellations(request):
    return redirect('chef:orders_cancelled')


# ==========================================
# 9. KITCHEN NOTIFICATIONS
# ==========================================
@chef_required
def chef_notifications(request):
    profile = get_chef_profile(request.user)
    restaurant = get_user_restaurant(request.user, request=request)

    if restaurant:
        notifications_qs = KitchenNotification.objects.filter(
            restaurant=restaurant
        ).select_related('related_order').order_by('-created_at')
    elif request.user.is_superuser:
        notifications_qs = KitchenNotification.objects.select_related('related_order').order_by('-created_at')
    else:
        notifications_qs = KitchenNotification.objects.none()

    unread_count = notifications_qs.filter(is_read=False).count()

    paginator = Paginator(notifications_qs, 30)
    notifications_page = paginator.get_page(request.GET.get('page'))

    context = {
        'profile': profile,
        'restaurant': restaurant,
        'notifications': notifications_page,
        'unread_count': unread_count,
    }
    return render(request, 'chef/notifications.html', context)


@chef_required
@require_POST
def chef_mark_notification_read(request, notif_id):
    restaurant = get_user_restaurant(request.user, request=request)
    notif_filter = {'id': notif_id}
    if restaurant:
        notif_filter['restaurant'] = restaurant
    elif not request.user.is_superuser:
        raise Http404("Tenant context required.")
    notif = get_object_or_404(KitchenNotification, **notif_filter)
    notif.is_read = True
    notif.save(update_fields=['is_read'])
    if request.headers.get('x-requested-with') == 'XMLHttpRequest':
        return JsonResponse({'success': True})
    return redirect('chef:notifications')


@chef_required
@require_POST
def chef_mark_all_read(request):
    restaurant = get_user_restaurant(request.user, request=request)
    if restaurant:
        KitchenNotification.objects.filter(restaurant=restaurant, is_read=False).update(is_read=True)
    elif request.user.is_superuser:
        KitchenNotification.objects.filter(is_read=False).update(is_read=True)
    if request.headers.get('x-requested-with') == 'XMLHttpRequest':
        return JsonResponse({'success': True})
    messages.success(request, "All notifications marked as read.")
    return redirect('chef:notifications')


# ==========================================
# 10. REPORT UNAVAILABLE FOOD ITEMS (86 ITEM)
# ==========================================
@chef_required
def chef_report_unavailable(request):
    profile = get_chef_profile(request.user)
    restaurant = get_user_restaurant(request.user, request=request)

    if request.method == 'POST':
        if not profile.can_report_unavailable and not request.user.is_superuser:
            messages.error(request, "Permission denied to report unavailable items.")
            return redirect('chef:dashboard')

        item_id = request.POST.get('menu_item_id')
        reason = request.POST.get('reason', '').strip()

        if not item_id or not reason:
            messages.error(request, "Please select an item and provide a reason.")
        else:
            item_filter = {'id': item_id}
            if restaurant:
                item_filter['restaurant'] = restaurant
            elif not request.user.is_superuser:
                raise Http404("Tenant context required.")
            menu_item = get_object_or_404(MenuItem, **item_filter)
            report = ItemAvailabilityReport.objects.create(
                restaurant=restaurant or menu_item.restaurant,
                menu_item=menu_item,
                reported_by=request.user,
                reason=reason,
                status=ItemAvailabilityReport.ReportStatus.PENDING
            )

            # Notify Admin
            KitchenNotification.objects.create(
                restaurant=restaurant or menu_item.restaurant,
                notification_type=KitchenNotification.NotificationType.ITEM_UNAVAILABLE,
                title=f"Item Shortage Report: {menu_item.name}",
                message=f"Kitchen reported {menu_item.name} as unavailable: '{reason}'. Awaiting admin approval to take off digital menu.",
            )

            messages.success(request, f"Report for '{menu_item.name}' submitted to Restaurant Admin.")
            return redirect('chef:report_unavailable')

    if restaurant:
        menu_items = MenuItem.objects.filter(restaurant=restaurant, is_available=True).order_by('category__name', 'name')
        past_reports = ItemAvailabilityReport.objects.filter(restaurant=restaurant).select_related('menu_item', 'reported_by', 'reviewed_by').order_by('-created_at')[:20]
    elif request.user.is_superuser:
        menu_items = MenuItem.objects.filter(is_available=True).order_by('category__name', 'name')
        past_reports = ItemAvailabilityReport.objects.select_related('menu_item', 'reported_by', 'reviewed_by').order_by('-created_at')[:20]
    else:
        menu_items = MenuItem.objects.none()
        past_reports = ItemAvailabilityReport.objects.none()

    context = {
        'profile': profile,
        'restaurant': restaurant,
        'menu_items': menu_items,
        'past_reports': past_reports,
    }
    return render(request, 'chef/report_unavailable.html', context)


# ==========================================
# 11. MY PROFILE & PASSWORD CHANGE
# ==========================================
@chef_required
def chef_profile(request):
    profile = get_chef_profile(request.user)
    restaurant = get_user_restaurant(request.user)
    profile_form = UserProfileForm(instance=request.user)
    password_form = PasswordChangeForm(request.user)

    if request.method == 'POST':
        action = request.POST.get('action')

        if action == 'update_profile':
            profile_form = UserProfileForm(request.POST, request.FILES, instance=request.user)
            if profile_form.is_valid():
                profile_form.save()
                messages.success(request, "Your personal information has been updated successfully.")
                return redirect('chef:profile')
            else:
                for error_list in profile_form.errors.values():
                    for err in error_list:
                        messages.error(request, err)

        elif action == 'change_password':
            password_form = PasswordChangeForm(request.user, request.POST)
            if password_form.is_valid():
                user = password_form.save()
                update_session_auth_hash(request, user)
                messages.success(request, "Password changed successfully.")
                return redirect('chef:profile')
            else:
                for error in password_form.errors.values():
                    messages.error(request, error)

    context = {
        'profile': profile,
        'restaurant': restaurant,
        'profile_form': profile_form,
        'password_form': password_form,
    }
    return render(request, 'chef/profile.html', context)


# ==========================================
# 12. LOGOUT
# ==========================================
@chef_required
def chef_logout(request):
    logout(request)
    messages.info(request, "You have been logged out of the Kitchen portal.")
    return redirect('accounts:login')


# ==========================================
# 13. LIVE POLLING API FOR CHEF SCREENS
# ==========================================
@chef_required
def chef_api_live(request):
    """
    Lightweight JSON endpoint polled by the kitchen dashboard.
    Returns counts across all 7 sections, audio alerts for new orders, and active queue metrics.
    """
    orders_qs = get_chef_orders_queryset(request)
    restaurant = get_user_restaurant(request.user, request=request)
    one_minute_ago = timezone.now() - timezone.timedelta(seconds=45)

    new_statuses = [
        Order.Status.PENDING, Order.Status.PLACED, Order.Status.RECEIVED,
        Order.Status.ORDER_PLACED, Order.Status.CONFIRMED, Order.Status.RECEIVED_BY_KITCHEN,
    ]
    ready_statuses = [
        Order.Status.READY, Order.Status.READY_FOR_PACKING,
        Order.Status.PICKUP_ACCEPTED, Order.Status.COLLECTED,
        Order.Status.OUT_FOR_SERVING, Order.Status.PARTIALLY_SERVED,
    ]
    done_statuses = [Order.Status.SERVED, Order.Status.HANDED_OVER, Order.Status.COMPLETED]
    cancelled_statuses = [Order.Status.CANCELLED, Order.Status.REJECTED]

    has_brand_new_incoming = orders_qs.filter(
        status__in=new_statuses,
        accepted_by__isnull=True,
        created_at__gte=one_minute_ago
    ).exists()

    my_orders_count = orders_qs.filter(accepted_by=request.user).exclude(status__in=done_statuses + cancelled_statuses).count()
    new_count = orders_qs.filter(status__in=new_statuses, accepted_by__isnull=True).count()
    accepted_count = orders_qs.filter(status=Order.Status.ACCEPTED).count()
    preparing_count = orders_qs.filter(status__in=[Order.Status.PREPARING, Order.Status.IN_KITCHEN]).count()
    partially_ready_count = orders_qs.filter(status=Order.Status.PARTIALLY_READY).count()
    ready_count = orders_qs.filter(status__in=ready_statuses).count()
    delayed_serving_count = sum(1 for o in orders_qs if o.is_serving_delayed)

    unread_notifications = KitchenNotification.objects.filter(
        Q(restaurant=restaurant) if restaurant else Q(restaurant__isnull=False),
        is_read=False
    ).count()

    data = {
        'status': 'ok',
        'has_new_incoming': has_brand_new_incoming,
        'counts': {
            'my_orders': my_orders_count,
            'new': new_count,
            'accepted': accepted_count,
            'preparing': preparing_count,
            'partially_ready': partially_ready_count,
            'ready': ready_count,
            'delayed_serving': delayed_serving_count,
            'unread_notifications': unread_notifications,
        },
        'timestamp': timezone.now().strftime('%H:%M:%S'),
    }
    return JsonResponse(data)
