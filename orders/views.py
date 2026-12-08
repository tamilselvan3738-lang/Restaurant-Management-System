import json
from decimal import Decimal
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.http import JsonResponse, Http404
from django.db import transaction
from django.utils import timezone
from django.utils.timesince import timesince
from django.db.models import Sum, Q
from django.core.paginator import Paginator

from django.views.decorators.http import require_POST
from accounts.models import User
from accounts.decorators import role_required
from accounts.tenant_utils import (
    get_current_restaurant,
    is_impersonating_restaurant,
    get_tenant_object_or_404,
    filter_by_tenant,
)
from menu.models import Category, MenuItem
from tables.models import DiningTable, CustomerSession
from .models import Order, OrderItem, OrderCancellationLog, OrderStatusHistory, ExtraFoodOrderLog, ServingTask
from .forms import OrderCreateForm, OrderItemAddForm
from .services import (
    OrderTransitionError,
    is_admin_or_manager,
    transition_order_status,
    transition_item_status,
    serialize_order_live_payload,
)


def _compute_monitor_metrics(base_qs):
    today = timezone.localdate()
    orders_list = list(base_qs.prefetch_related('items'))
    return {
        'total_active': sum(1 for o in orders_list if o.status not in [Order.Status.COMPLETED, Order.Status.CANCELLED, Order.Status.REJECTED, Order.Status.SERVED]),
        'new_kitchen': sum(1 for o in orders_list if o.status in [Order.Status.PENDING, Order.Status.PLACED, Order.Status.RECEIVED]),
        'accepted': sum(1 for o in orders_list if o.status == Order.Status.ACCEPTED),
        'preparing': sum(1 for o in orders_list if o.status in [Order.Status.PREPARING, Order.Status.IN_KITCHEN, Order.Status.ACTIVE]),
        'partially_ready': sum(1 for o in orders_list if o.status == Order.Status.PARTIALLY_READY),
        'ready_for_pickup': sum(1 for o in orders_list if o.status == Order.Status.READY),
        'waiting_serving': sum(1 for o in orders_list if o.status in [Order.Status.READY, Order.Status.PICKUP_ACCEPTED, Order.Status.COLLECTED, Order.Status.PARTIALLY_SERVED]),
        'out_for_serving': sum(1 for o in orders_list if o.status == Order.Status.OUT_FOR_SERVING),
        'served': sum(1 for o in orders_list if o.status in [Order.Status.SERVED, Order.Status.COMPLETED] and o.created_at.date() == today),
        'delayed': sum(1 for o in orders_list if (o.is_delayed or o.is_serving_delayed) and o.status not in [Order.Status.SERVED, Order.Status.COMPLETED, Order.Status.CANCELLED, Order.Status.REJECTED]),
    }


@login_required
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.CASHIER, User.Role.WAITER, User.Role.CHEF, User.Role.KITCHEN])
def order_list(request):
    restaurant = getattr(request, 'restaurant', None) or get_current_restaurant(request)
    is_impersonating = getattr(request, 'is_impersonating', False) or is_impersonating_restaurant(request)

    status_filter = request.GET.get('status', 'active')
    type_filter = request.GET.get('type')
    chef_filter = request.GET.get('chef', '').strip()
    waiter_filter = request.GET.get('waiter', '').strip()
    table_filter = request.GET.get('table', '').strip()
    date_filter = request.GET.get('date', '').strip()
    search_q = request.GET.get('q', '').strip()
    delayed_filter = request.GET.get('delayed', '').strip()

    base_qs = Order.objects.select_related('table', 'session', 'server', 'accepted_by', 'assigned_waiter').prefetch_related('items__menu_item', 'batches', 'serving_tasks')

    if restaurant:
        base_qs = base_qs.filter(restaurant=restaurant)
    elif not request.user.is_superuser or is_impersonating:
        base_qs = base_qs.none()

    if date_filter:
        try:
            base_qs = base_qs.filter(created_at__date=date_filter)
        except Exception:
            pass

    monitor_metrics = _compute_monitor_metrics(base_qs)
    orders = base_qs

    if status_filter == 'active':
        orders = orders.exclude(status__in=[Order.Status.COMPLETED, Order.Status.CANCELLED, Order.Status.REJECTED])
    elif status_filter == 'completed':
        orders = orders.filter(status__in=[Order.Status.COMPLETED, Order.Status.SERVED])
    elif status_filter == 'cancelled':
        orders = orders.filter(status__in=[Order.Status.CANCELLED, Order.Status.REJECTED])
    elif status_filter == 'new_kitchen':
        orders = orders.filter(status__in=[Order.Status.PENDING, Order.Status.PLACED, Order.Status.RECEIVED])
    elif status_filter == 'waiting_serving':
        orders = orders.filter(status__in=[Order.Status.READY, Order.Status.PICKUP_ACCEPTED, Order.Status.COLLECTED, Order.Status.PARTIALLY_SERVED])
    elif status_filter != 'all':
        orders = orders.filter(status=status_filter)

    if type_filter:
        orders = orders.filter(order_type=type_filter)

    if table_filter:
        orders = orders.filter(table__table_number__iexact=table_filter)

    if search_q:
        orders = orders.filter(
            Q(order_number__icontains=search_q) |
            Q(table__table_number__icontains=search_q) |
            Q(customer_name__icontains=search_q)
        )

    if chef_filter == 'unassigned':
        orders = orders.filter(accepted_by__isnull=True)
    elif chef_filter.isdigit():
        orders = orders.filter(accepted_by_id=int(chef_filter))

    if waiter_filter == 'unassigned':
        orders = orders.filter(assigned_waiter__isnull=True)
    elif waiter_filter.isdigit():
        orders = orders.filter(assigned_waiter_id=int(waiter_filter))

    if delayed_filter == '1':
        delayed_ids = [o.id for o in orders if o.is_delayed or o.is_serving_delayed]
        orders = orders.filter(id__in=delayed_ids)

    # Kitchen & waiter staff lists for filtering
    kitchen_staff = User.objects.filter(
        role__in=[User.Role.CHEF, User.Role.KITCHEN],
        is_active=True
    ).order_by('first_name', 'username')
    waiter_staff = User.objects.filter(
        role=User.Role.WAITER,
        is_active=True
    ).order_by('first_name', 'username')
    tables_list = DiningTable.objects.filter(is_active=True).order_by('table_number')
    if restaurant:
        kitchen_staff = kitchen_staff.filter(restaurant=restaurant)
        waiter_staff = waiter_staff.filter(restaurant=restaurant)
        tables_list = tables_list.filter(restaurant=restaurant)

    unassigned_tasks_count = ServingTask.objects.filter(
        restaurant=restaurant,
        status=ServingTask.TaskStatus.WAITING_UNASSIGNED,
    ).count() if restaurant else 0

    paginator = Paginator(orders, 24)
    page_obj = paginator.get_page(request.GET.get('page'))

    return render(request, 'orders/order_list.html', {
        'orders': page_obj,
        'page_obj': page_obj,
        'status_filter': status_filter,
        'type_filter': type_filter,
        'chef_filter': chef_filter,
        'waiter_filter': waiter_filter,
        'table_filter': table_filter,
        'date_filter': date_filter,
        'search_q': search_q,
        'delayed_filter': delayed_filter,
        'kitchen_staff': kitchen_staff,
        'waiter_staff': waiter_staff,
        'tables_list': tables_list,
        'monitor_metrics': monitor_metrics,
        'unassigned_tasks_count': unassigned_tasks_count,
        'order_types': Order.OrderType.choices,
        'order_statuses': Order.Status.choices,
    })


@login_required
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.CASHIER, User.Role.WAITER, User.Role.CHEF, User.Role.KITCHEN])
def api_order_monitor_live(request):
    """Live JSON metrics and active order statuses for Admin/Staff Live Order Monitoring."""
    restaurant = getattr(request, 'restaurant', None) or get_current_restaurant(request)
    is_imp = getattr(request, 'is_impersonating', False) or is_impersonating_restaurant(request)
    qs = Order.objects.select_related('table', 'accepted_by', 'assigned_waiter').prefetch_related('items')
    if restaurant:
        qs = qs.filter(restaurant=restaurant)
    elif not request.user.is_superuser or is_imp:
        qs = qs.none()

    metrics = _compute_monitor_metrics(qs)
    unassigned_count = ServingTask.objects.filter(
        restaurant=restaurant,
        status=ServingTask.TaskStatus.WAITING_UNASSIGNED,
    ).count() if restaurant else 0
    return JsonResponse({
        'success': True,
        'metrics': metrics,
        'unassigned_serving_count': unassigned_count,
        'timestamp': timezone.now().strftime('%I:%M %p'),
    })


@login_required
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.CASHIER, User.Role.WAITER, User.Role.CHEF, User.Role.KITCHEN, User.Role.PACKING])
def order_detail(request, order_id):
    order = get_tenant_object_or_404(
        Order.objects.select_related('table', 'session', 'server', 'accepted_by', 'assigned_waiter').prefetch_related('items__menu_item', 'batches', 'serving_tasks'),
        request,
        id=order_id
    )

    # Once opened by staff/admin, clear the unseen notifications
    changed = False
    if order.has_unseen_extra:
        order.has_unseen_extra = False
        changed = True
    if order.has_unseen_cancellation:
        order.has_unseen_cancellation = False
        changed = True
    if changed:
        order.save(update_fields=['has_unseen_extra', 'has_unseen_cancellation'])
    order.cancellation_logs.filter(is_seen=False).update(is_seen=True)
    order.extra_food_logs.filter(is_seen=False).update(is_seen=True, seen_at=timezone.now(), seen_by=request.user)

    status_history = order.status_history.all().select_related('changed_by', 'order_item', 'assigned_chef', 'assigned_waiter')[:40]
    add_item_form = OrderItemAddForm()

    return render(request, 'orders/order_detail.html', {
        'order': order,
        'status_history': status_history,
        'batches': order.batches.prefetch_related('items__menu_item').all(),
        'serving_tasks': order.serving_tasks.select_related('assigned_waiter').all(),
        'add_item_form': add_item_form,
        'can_manual_override': is_admin_or_manager(request.user),
        'order_statuses': Order.Status.choices,
        'live_payload': serialize_order_live_payload(order),
    })


@login_required
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.WAITER, User.Role.CASHIER])
def cancelled_orders(request):
    """
    Dedicated view for cancelled orders and items strictly scoped to active tenant.
    Marks all unseen cancellations as seen so the notification count resets to 0.
    """
    restaurant = getattr(request, 'restaurant', None) or get_current_restaurant(request)
    is_impersonating = getattr(request, 'is_impersonating', False) or is_impersonating_restaurant(request)

    filter_type = request.GET.get('type', 'all')
    search_q = request.GET.get('q', '').strip()

    logs_qs = OrderCancellationLog.objects.select_related(
        'order', 'order__table', 'order__session', 'order__server',
        'order_item', 'order_item__menu_item', 'reviewed_by'
    ).prefetch_related(
        'order__items', 'order__items__menu_item'
    ).order_by('-created_at')

    if restaurant:
        logs_qs = logs_qs.filter(order__restaurant=restaurant)
        OrderCancellationLog.objects.filter(order__restaurant=restaurant, is_seen=False).update(is_seen=True)
        Order.objects.filter(restaurant=restaurant, has_unseen_cancellation=True).update(has_unseen_cancellation=False)
    elif request.user.is_superuser and not is_impersonating:
        OrderCancellationLog.objects.filter(is_seen=False).update(is_seen=True)
        Order.objects.filter(has_unseen_cancellation=True).update(has_unseen_cancellation=False)
    else:
        logs_qs = logs_qs.none()

    if filter_type == 'order':
        logs_qs = logs_qs.filter(cancellation_type=OrderCancellationLog.CancellationType.ORDER)
    elif filter_type == 'item':
        logs_qs = logs_qs.filter(cancellation_type=OrderCancellationLog.CancellationType.ITEM)
    elif filter_type == 'requested':
        logs_qs = logs_qs.filter(status=OrderCancellationLog.LogStatus.REQUESTED)

    if search_q:
        logs_qs = logs_qs.filter(
            Q(order__order_number__icontains=search_q) |
            Q(order__table__table_number__icontains=search_q) |
            Q(order__customer_name__icontains=search_q) |
            Q(item_name__icontains=search_q) |
            Q(reason__icontains=search_q)
        )

    # Key Metrics (strictly for this restaurant)
    if restaurant:
        total_logs = OrderCancellationLog.objects.filter(order__restaurant=restaurant).count()
        total_cancelled_orders = Order.objects.filter(restaurant=restaurant, status=Order.Status.CANCELLED).count()
        total_amount_deducted = OrderCancellationLog.objects.filter(order__restaurant=restaurant).aggregate(total=Sum('amount_deducted'))['total'] or Decimal('0.00')
        pending_review_count = OrderCancellationLog.objects.filter(order__restaurant=restaurant, status=OrderCancellationLog.LogStatus.REQUESTED).count()
    else:
        total_logs = logs_qs.count()
        total_cancelled_orders = Order.objects.filter(status=Order.Status.CANCELLED).count()
        total_amount_deducted = logs_qs.aggregate(total=Sum('amount_deducted'))['total'] or Decimal('0.00')
        pending_review_count = logs_qs.filter(status=OrderCancellationLog.LogStatus.REQUESTED).count()

    paginator = Paginator(logs_qs, 25)
    page_obj = paginator.get_page(request.GET.get('page'))

    context = {
        'cancellations': page_obj,
        'page_obj': page_obj,
        'filter_type': filter_type,
        'search_q': search_q,
        'total_logs': total_logs,
        'total_cancelled_orders': total_cancelled_orders,
        'total_amount_deducted': total_amount_deducted,
        'pending_review_count': pending_review_count,
    }
    return render(request, 'orders/cancelled_orders.html', context)


@login_required
@require_POST
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.CASHIER, User.Role.WAITER])
def api_mark_cancellations_seen(request):
    """AJAX endpoint to mark all cancellation notifications as seen for active tenant."""
    restaurant = getattr(request, 'restaurant', None) or get_current_restaurant(request)
    is_imp = getattr(request, 'is_impersonating', False) or is_impersonating_restaurant(request)
    if restaurant:
        OrderCancellationLog.objects.filter(order__restaurant=restaurant, is_seen=False).update(is_seen=True)
        Order.objects.filter(restaurant=restaurant, has_unseen_cancellation=True).update(has_unseen_cancellation=False)
    elif request.user.is_superuser and not is_imp:
        OrderCancellationLog.objects.filter(is_seen=False).update(is_seen=True)
        Order.objects.filter(has_unseen_cancellation=True).update(has_unseen_cancellation=False)
    return JsonResponse({'success': True, 'count': 0})


@login_required
@require_POST
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.CASHIER, User.Role.WAITER, User.Role.CHEF, User.Role.KITCHEN])
def order_dismiss_extra_notification(request, order_id):
    """Dismiss extra items notification banner directly from card without navigating."""
    if request.method == 'POST':
        order = get_tenant_object_or_404(Order, request, id=order_id)
        if order.has_unseen_extra:
            order.has_unseen_extra = False
            order.save(update_fields=['has_unseen_extra'])
        order.extra_food_logs.filter(is_seen=False).update(is_seen=True, seen_at=timezone.now(), seen_by=request.user)
        remaining = ExtraFoodOrderLog.objects.filter(order__restaurant=order.restaurant, is_seen=False).count() if order.restaurant else 0
        return JsonResponse({'success': True, 'remaining_count': remaining})
    return JsonResponse({'error': 'Invalid request method'}, status=400)


@login_required
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.WAITER, User.Role.CASHIER])
def extra_food_orders(request):
    """Dedicated view for Extra Food Orders strictly filtered by tenant."""
    restaurant = getattr(request, 'restaurant', None) or get_current_restaurant(request)
    is_impersonating = getattr(request, 'is_impersonating', False) or is_impersonating_restaurant(request)

    filter_type = request.GET.get('filter', 'all')
    search_q = request.GET.get('q', '').strip()

    logs_qs = ExtraFoodOrderLog.objects.select_related(
        'order', 'order__table', 'order__session', 'order_item', 'seen_by'
    ).order_by('-created_at')

    if restaurant:
        logs_qs = logs_qs.filter(order__restaurant=restaurant)
    elif not request.user.is_superuser or is_impersonating:
        logs_qs = logs_qs.none()

    if filter_type == 'unseen':
        logs_qs = logs_qs.filter(is_seen=False)
    elif filter_type == 'seen':
        logs_qs = logs_qs.filter(is_seen=True)

    if search_q:
        logs_qs = logs_qs.filter(
            Q(table_name__icontains=search_q) |
            Q(order__order_number__icontains=search_q) |
            Q(item_name__icontains=search_q) |
            Q(added_by_name__icontains=search_q) |
            Q(session_name__icontains=search_q)
        )

    if restaurant:
        unseen_count = ExtraFoodOrderLog.objects.filter(order__restaurant=restaurant, is_seen=False).count()
        total_count = ExtraFoodOrderLog.objects.filter(order__restaurant=restaurant).count()
        total_amount = ExtraFoodOrderLog.objects.filter(order__restaurant=restaurant).aggregate(total=Sum('total_price'))['total'] or Decimal('0.00')
        active_tables_count = ExtraFoodOrderLog.objects.filter(
            order__restaurant=restaurant,
            order__status__in=[Order.Status.PENDING, Order.Status.ACCEPTED, Order.Status.PREPARING, Order.Status.READY]
        ).values('table_name').distinct().count()
    else:
        unseen_count = logs_qs.filter(is_seen=False).count()
        total_count = logs_qs.count()
        total_amount = logs_qs.aggregate(total=Sum('total_price'))['total'] or Decimal('0.00')
        active_tables_count = logs_qs.filter(
            order__status__in=[Order.Status.PENDING, Order.Status.ACCEPTED, Order.Status.PREPARING, Order.Status.READY]
        ).values('table_name').distinct().count()

    paginator = Paginator(logs_qs, 25)
    page_obj = paginator.get_page(request.GET.get('page'))

    context = {
        'extra_food_logs': page_obj,
        'page_obj': page_obj,
        'filter_type': filter_type,
        'search_q': search_q,
        'unseen_count': unseen_count,
        'total_count': total_count,
        'total_amount': total_amount,
        'active_tables_count': active_tables_count,
    }
    return render(request, 'orders/extra_food_orders.html', context)


@login_required
@require_POST
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.CASHIER, User.Role.WAITER, User.Role.CHEF, User.Role.KITCHEN])
def api_mark_single_extra_food_seen(request, log_id):
    """Marks a single extra food notification as seen (or toggles), scoped to tenant."""
    if request.method == 'POST':
        log = get_tenant_object_or_404(ExtraFoodOrderLog, request, id=log_id)
        action = request.POST.get('action') or request.GET.get('action')

        if action == 'unseen':
            log.is_seen = False
            log.seen_at = None
            log.seen_by = None
            log.save(update_fields=['is_seen', 'seen_at', 'seen_by'])
            log.order.has_unseen_extra = True
            log.order.save(update_fields=['has_unseen_extra'])
        elif action == 'toggle':
            log.is_seen = not log.is_seen
            if log.is_seen:
                log.seen_at = timezone.now()
                log.seen_by = request.user
            else:
                log.seen_at = None
                log.seen_by = None
            log.save(update_fields=['is_seen', 'seen_at', 'seen_by'])
            has_unseen = log.order.extra_food_logs.filter(is_seen=False).exists()
            log.order.has_unseen_extra = has_unseen
            log.order.save(update_fields=['has_unseen_extra'])
        else:
            if not log.is_seen:
                log.is_seen = True
                log.seen_at = timezone.now()
                log.seen_by = request.user
                log.save(update_fields=['is_seen', 'seen_at', 'seen_by'])
                if not log.order.extra_food_logs.filter(is_seen=False).exists():
                    log.order.has_unseen_extra = False
                    log.order.save(update_fields=['has_unseen_extra'])

        restaurant = getattr(request, 'restaurant', None) or get_current_restaurant(request)
        if restaurant:
            remaining = ExtraFoodOrderLog.objects.filter(order__restaurant=restaurant, is_seen=False).count()
        else:
            remaining = ExtraFoodOrderLog.objects.filter(is_seen=False).count()

        return JsonResponse({
            'success': True,
            'is_seen': log.is_seen,
            'remaining_count': remaining
        })
    return JsonResponse({'error': 'POST required'}, status=400)


@login_required
@require_POST
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.CASHIER, User.Role.WAITER, User.Role.CHEF, User.Role.KITCHEN])
def api_mark_extra_food_seen(request):
    """Marks all unseen extra food notifications as seen for active tenant."""
    restaurant = getattr(request, 'restaurant', None) or get_current_restaurant(request)
    is_imp = getattr(request, 'is_impersonating', False) or is_impersonating_restaurant(request)
    if restaurant:
        ExtraFoodOrderLog.objects.filter(order__restaurant=restaurant, is_seen=False).update(
            is_seen=True,
            seen_at=timezone.now(),
            seen_by=request.user
        )
        Order.objects.filter(restaurant=restaurant, has_unseen_extra=True).update(has_unseen_extra=False)
    elif request.user.is_superuser and not is_imp:
        ExtraFoodOrderLog.objects.filter(is_seen=False).update(
            is_seen=True,
            seen_at=timezone.now(),
            seen_by=request.user
        )
        Order.objects.filter(has_unseen_extra=True).update(has_unseen_extra=False)
    return JsonResponse({'success': True, 'remaining_count': 0})


@login_required
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.CASHIER, User.Role.WAITER, User.Role.CHEF, User.Role.KITCHEN])
def api_poll_extra_food(request):
    """Real-time polling endpoint returning unseen extra food count for active tenant."""
    restaurant = getattr(request, 'restaurant', None) or get_current_restaurant(request)
    is_imp = getattr(request, 'is_impersonating', False) or is_impersonating_restaurant(request)
    unseen_qs = ExtraFoodOrderLog.objects.filter(is_seen=False).select_related('order', 'table').order_by('-created_at')
    if restaurant:
        unseen_qs = unseen_qs.filter(order__restaurant=restaurant)
    elif not request.user.is_superuser or is_imp:
        unseen_qs = unseen_qs.none()

    count = unseen_qs.count()
    latest_data = None
    if count > 0:
        latest = unseen_qs.first()
        latest_data = {
            'id': latest.id,
            'table_name': latest.table_name or (latest.table.table_number if latest.table else 'N/A'),
            'item_name': latest.item_name,
            'quantity': latest.quantity,
            'added_by_name': latest.added_by_name,
            'order_number': latest.order.order_number,
            'order_id': latest.order.id,
            'time_ago': timesince(latest.created_at) + ' ago',
        }
    return JsonResponse({
        'unseen_count': count,
        'latest': latest_data
    })


@login_required
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.CASHIER, User.Role.WAITER])
def order_pos(request):
    return redirect('tables:floor_plan')


@login_required
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.CASHIER, User.Role.WAITER])
def order_pos_submit(request):
    return redirect('tables:floor_plan')


@login_required
@require_POST
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.CASHIER, User.Role.WAITER, User.Role.CHEF, User.Role.KITCHEN])
def order_update_status(request, order_id):
    order = get_tenant_object_or_404(Order, request, id=order_id)
    if request.method == 'POST':
        new_status = request.POST.get('status')
        reason = request.POST.get('reason', '').strip()
        notes = request.POST.get('notes', '').strip()
        is_override = request.POST.get('is_manual_override') == '1'
        idempotency_key = request.POST.get('idempotency_key', '').strip() or None
        impersonated = getattr(request, 'restaurant', None) if getattr(request, 'is_impersonating', False) else None

        try:
            order, changed = transition_order_status(
                order_id=order.id,
                to_status=new_status,
                actor=request.user,
                reason=reason,
                notes=notes,
                is_manual_override=is_override,
                idempotency_key=idempotency_key,
                impersonated_restaurant=impersonated,
            )
            if new_status in [Order.Status.COMPLETED, Order.Status.CANCELLED] and order.table:
                other_active_groups = order.table.sessions.filter(
                    status__in=[CustomerSession.Status.ACTIVE, CustomerSession.Status.BILL_REQUESTED]
                )
                if order.session_id:
                    other_active_groups = other_active_groups.exclude(id=order.session_id)
                if not other_active_groups.exists():
                    order.table.status = DiningTable.Status.CLEANING
                    order.table.save(update_fields=['status'])
                else:
                    order.table.sync_status()

            msg = f"Order #{order.order_number} marked as {order.get_status_display()}."
            if new_status == Order.Status.SERVED:
                msg = f"Order #{order.order_number} marked as SERVED to customer."
            messages.success(request, msg)

            if request.headers.get('x-requested-with') == 'XMLHttpRequest':
                return JsonResponse({
                    'success': True,
                    'changed': changed,
                    'message': msg,
                    'status': order.status,
                    'status_display': order.get_status_display(),
                })
        except OrderTransitionError as exc:
            if request.headers.get('x-requested-with') == 'XMLHttpRequest':
                return JsonResponse({'success': False, 'error': exc.message, 'code': exc.code}, status=exc.http_status)
            messages.error(request, exc.message)

    return redirect(request.META.get('HTTP_REFERER', 'orders:list'))


@login_required
@require_POST
@role_required([User.Role.ADMIN, User.Role.MANAGER])
def order_manual_override(request, order_id):
    """Audited emergency Admin status override requiring mandatory reason."""
    order = get_tenant_object_or_404(Order, request, id=order_id)
    new_status = request.POST.get('status', '').strip()
    reason = request.POST.get('reason', '').strip()
    impersonated = getattr(request, 'restaurant', None) if getattr(request, 'is_impersonating', False) else None

    try:
        order, _ = transition_order_status(
            order_id=order.id,
            to_status=new_status,
            actor=request.user,
            reason=reason,
            notes=f"Emergency status override to {new_status}",
            is_manual_override=True,
            impersonated_restaurant=impersonated,
        )
        msg = f"Emergency status override applied: {order.order_number} -> {order.get_status_display()}."
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            return JsonResponse({'success': True, 'message': msg, 'status': order.status})
        messages.success(request, msg)
    except OrderTransitionError as exc:
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            return JsonResponse({'success': False, 'error': exc.message}, status=exc.http_status)
        messages.error(request, exc.message)

    return redirect('orders:detail', order_id=order.id)


@login_required
@require_POST
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.CASHIER, User.Role.CHEF, User.Role.KITCHEN])
def order_item_update_status(request, item_id):
    item = get_tenant_object_or_404(OrderItem, request, id=item_id)
    if request.method == 'POST':
        new_status = request.POST.get('status')
        reason = request.POST.get('reason', '').strip()
        impersonated = getattr(request, 'restaurant', None) if getattr(request, 'is_impersonating', False) else None
        prev_status = item.status
        try:
            item, _ = transition_item_status(
                item_id=item.id,
                to_status=new_status,
                actor=request.user,
                reason=reason,
                impersonated_restaurant=impersonated,
            )
            if new_status == OrderItem.ItemStatus.CANCELLED and prev_status != OrderItem.ItemStatus.CANCELLED:
                if item.is_combo_component and item.combo:
                    header = item.order.items.filter(combo=item.combo, is_combo_header=True).first()
                    if header and item.combo.individual_total_price > Decimal('0.00'):
                        item_val = item.quantity * item.menu_item.price
                        proportional_deduction = round((item_val / item.combo.individual_total_price) * item.combo.price, 2)
                        header.unit_price = max(Decimal('0.00'), header.unit_price - proportional_deduction)
                        header.save(update_fields=['unit_price'])
                item.order.calculate_totals(save=True)
                if item.order.session:
                    for inv in item.order.session.invoices.all():
                        inv.recalculate(save=True)
            messages.success(request, f"{item.menu_item.name} status updated to {item.get_status_display()}.")
        except OrderTransitionError as exc:
            messages.error(request, exc.message)

    return redirect(request.META.get('HTTP_REFERER', 'orders:kitchen_display'))


@login_required
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.CHEF, User.Role.KITCHEN, User.Role.CASHIER])
def kitchen_display(request):
    """Live Kitchen Display System (KDS) showing active orders strictly for active tenant."""
    restaurant = getattr(request, 'restaurant', None) or get_current_restaurant(request)
    is_imp = getattr(request, 'is_impersonating', False) or is_impersonating_restaurant(request)
    active_orders = Order.objects.filter(
        status__in=[
            Order.Status.PENDING,
            Order.Status.PLACED,
            Order.Status.ORDER_PLACED,
            Order.Status.CONFIRMED,
            Order.Status.RECEIVED,
            Order.Status.RECEIVED_BY_KITCHEN,
            Order.Status.ACCEPTED,
            Order.Status.IN_KITCHEN,
            Order.Status.PREPARING,
            Order.Status.PARTIALLY_READY,
        ]
    ).prefetch_related('items__menu_item').order_by('created_at')

    if restaurant:
        active_orders = active_orders.filter(restaurant=restaurant)
    elif not request.user.is_superuser or is_imp:
        active_orders = active_orders.none()

    return render(request, 'orders/kitchen_display.html', {
        'orders': active_orders,
    })


@login_required
@require_POST
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.CASHIER, User.Role.WAITER])
def order_add_item(request, order_id):
    order = get_tenant_object_or_404(Order, request, id=order_id)
    form = OrderItemAddForm(request.POST)
    if form.is_valid():
        order_item = form.save(commit=False)
        # Verify menu item belongs to same tenant
        if order.restaurant_id and order_item.menu_item.restaurant_id not in (None, order.restaurant_id):
            messages.error(request, "Invalid menu item for this restaurant.")
            return redirect('orders:detail', order_id=order.id)
        order_item.order = order
        order_item.unit_price = order_item.menu_item.price
        order_item.save()
        order.calculate_totals(save=True)
        if order.session:
            for inv in order.session.invoices.all():
                inv.recalculate(save=True)
        messages.success(request, f"Added {order_item.quantity}x {order_item.menu_item.name} to order.")
    return redirect('orders:detail', order_id=order.id)
