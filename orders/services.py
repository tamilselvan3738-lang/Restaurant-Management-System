import logging
from datetime import timedelta
from decimal import Decimal

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.db import IntegrityError, transaction
from django.db.models import Avg, F, Q
from django.utils import timezone

from accounts.models import User
from kitchen.models import ItemAvailabilityReport, KitchenNotification
from orders.models import (
    Order,
    OrderBatch,
    OrderCancellationLog,
    OrderItem,
    OrderNotification,
    OrderStatusHistory,
    ServingTask,
)
from tables.services import get_assigned_waiter_for_table

logger = logging.getLogger(__name__)


class OrderTransitionError(Exception):
    def __init__(self, message, code='invalid_transition', http_status=400):
        super().__init__(message)
        self.message = message
        self.code = code
        self.http_status = http_status


class UnauthorizedOrderAccess(OrderTransitionError):
    def __init__(self, message="You are not authorized to access or update this order."):
        super().__init__(message, code='unauthorized', http_status=403)


ALLOWED_ORDER_TRANSITIONS = {
    Order.Status.PENDING: {
        Order.Status.PLACED,
        Order.Status.RECEIVED,
        Order.Status.ACCEPTED,
        Order.Status.PREPARING,
        Order.Status.REJECTED,
        Order.Status.CANCELLED,
    },
    Order.Status.PLACED: {
        Order.Status.RECEIVED,
        Order.Status.ACCEPTED,
        Order.Status.PREPARING,
        Order.Status.REJECTED,
        Order.Status.CANCELLED,
    },
    Order.Status.RECEIVED: {
        Order.Status.ACCEPTED,
        Order.Status.PREPARING,
        Order.Status.REJECTED,
        Order.Status.CANCELLED,
    },
    Order.Status.ACCEPTED: {
        Order.Status.PREPARING,
        Order.Status.PARTIALLY_READY,
        Order.Status.READY,
        Order.Status.REJECTED,
        Order.Status.CANCELLED,
    },
    Order.Status.PREPARING: {
        Order.Status.PARTIALLY_READY,
        Order.Status.READY,
        Order.Status.CANCELLED,
    },
    Order.Status.IN_KITCHEN: {
        Order.Status.PARTIALLY_READY,
        Order.Status.READY,
        Order.Status.CANCELLED,
    },
    Order.Status.ACTIVE: {
        Order.Status.PARTIALLY_READY,
        Order.Status.READY,
        Order.Status.CANCELLED,
    },
    Order.Status.PARTIALLY_READY: {
        Order.Status.PREPARING,
        Order.Status.READY,
        Order.Status.PICKUP_ACCEPTED,
        Order.Status.COLLECTED,
        Order.Status.OUT_FOR_SERVING,
        Order.Status.PARTIALLY_SERVED,
        Order.Status.CANCELLED,
    },
    Order.Status.READY: {
        Order.Status.PICKUP_ACCEPTED,
        Order.Status.COLLECTED,
        Order.Status.OUT_FOR_SERVING,
        Order.Status.PARTIALLY_SERVED,
        Order.Status.SERVED,
        Order.Status.CANCELLED,
    },
    Order.Status.PICKUP_ACCEPTED: {
        Order.Status.COLLECTED,
        Order.Status.OUT_FOR_SERVING,
        Order.Status.CANCELLED,
    },
    Order.Status.COLLECTED: {
        Order.Status.OUT_FOR_SERVING,
        Order.Status.PARTIALLY_SERVED,
        Order.Status.SERVED,
    },
    Order.Status.OUT_FOR_SERVING: {
        Order.Status.PARTIALLY_SERVED,
        Order.Status.SERVED,
    },
    Order.Status.PARTIALLY_SERVED: {
        Order.Status.PARTIALLY_READY,
        Order.Status.READY,
        Order.Status.PICKUP_ACCEPTED,
        Order.Status.COLLECTED,
        Order.Status.OUT_FOR_SERVING,
        Order.Status.SERVED,
    },
    Order.Status.SERVED: {
        Order.Status.COMPLETED,
    },
    Order.Status.COMPLETED: set(),
    Order.Status.CANCELLED: set(),
    Order.Status.REJECTED: set(),
}

ACTIVE_KITCHEN_STATUSES = [
    Order.Status.PENDING,
    Order.Status.PLACED,
    Order.Status.RECEIVED,
    Order.Status.ACCEPTED,
    Order.Status.PREPARING,
    Order.Status.IN_KITCHEN,
    Order.Status.PARTIALLY_READY,
]

TERMINAL_ORDER_STATUSES = {
    Order.Status.SERVED,
    Order.Status.COMPLETED,
    Order.Status.CANCELLED,
    Order.Status.REJECTED,
}


def get_actor_role(actor):
    if not actor:
        return 'SYSTEM'
    if getattr(actor, 'is_superuser', False):
        return 'SUPERADMIN'
    return getattr(actor, 'role', '') or 'STAFF'


def is_admin_or_manager(actor):
    if not actor or not getattr(actor, 'is_authenticated', False):
        return False
    return bool(actor.is_superuser or getattr(actor, 'role', None) in [User.Role.ADMIN, User.Role.MANAGER])


def verify_order_tenant_access(order, actor, impersonated_restaurant=None):
    """Strict backend tenant isolation guard."""
    if not actor or not getattr(actor, 'is_authenticated', False):
        raise UnauthorizedOrderAccess("Authentication required.")

    if actor.is_superuser and not impersonated_restaurant:
        return

    actor_rest = impersonated_restaurant or getattr(actor, 'restaurant', None)
    if not actor_rest and hasattr(actor, 'kitchen_profile') and actor.kitchen_profile:
        actor_rest = actor.kitchen_profile.restaurant

    order_rest = order.restaurant or (order.table.restaurant if order.table else None) or (order.session.restaurant if order.session else None)
    if not actor_rest and not actor.is_superuser:
        raise UnauthorizedOrderAccess("Permission denied: Your account is not linked to an active restaurant.")
    if actor_rest and (not order_rest or actor_rest.id != order_rest.id):
        raise UnauthorizedOrderAccess("Permission denied: Cross-restaurant order access is strictly prohibited.")


def estimate_order_preparation_time(order, batch=None, save=True):
    """
    Calculates realistic approximate kitchen preparation duration (minutes) using:
    - Ordered menu item preparation times
    - Pending item quantities
    - Active restaurant kitchen workload (concurrent active orders)
    - Historical actual kitchen preparation times for the restaurant
    """
    now = timezone.now()
    items_qs = batch.items.all() if batch else order.items.all()
    active_items = [
        it for it in items_qs.select_related('menu_item')
        if it.status not in [OrderItem.ItemStatus.CANCELLED, OrderItem.ItemStatus.UNAVAILABLE, OrderItem.ItemStatus.SERVED]
        and not it.is_combo_header
    ]
    if not active_items:
        est = 15
    else:
        item_times = []
        total_qty = 0
        for it in active_items:
            prep = getattr(it.menu_item, 'preparation_time', None) or 15
            item_times.append(prep)
            total_qty += max(1, it.quantity)
        base_prep = max(item_times) if item_times else 15
        qty_factor = min(8, max(0, (total_qty - 2) // 2))

        restaurant = order.restaurant or (order.table.restaurant if order.table else None)
        workload_qs = Order.objects.filter(status__in=ACTIVE_KITCHEN_STATUSES).exclude(id=order.id)
        if restaurant:
            workload_qs = workload_qs.filter(restaurant=restaurant)
        active_orders_ahead = workload_qs.count()
        workload_penalty = min(15, int(round(active_orders_ahead * 2)))

        est = base_prep + qty_factor + workload_penalty

        # Blend with historical average preparation duration when >= 5 recent completed/ready samples exist
        if restaurant:
            hist_qs = Order.objects.filter(
                restaurant=restaurant,
                cooking_started_at__isnull=False,
                ready_at__isnull=False,
            ).order_by('-ready_at')[:20]
            durations = [
                max(3, int((h.ready_at - h.cooking_started_at).total_seconds() / 60))
                for h in hist_qs
                if h.ready_at >= h.cooking_started_at
            ]
            if len(durations) >= 5:
                hist_avg = sum(durations) / len(durations)
                est = int(round((est * 0.7) + (hist_avg * 0.3)))

        est = max(5, min(90, int(est)))

    anchor = (batch.cooking_started_at if batch else order.cooking_started_at) or (batch.created_at if batch else order.created_at) or now
    expected_ready = anchor + timedelta(minutes=est)

    if save:
        if batch:
            batch.estimated_prep_minutes = est
            batch.expected_ready_at = expected_ready
            batch.save(update_fields=['estimated_prep_minutes', 'expected_ready_at', 'updated_at'])
        order.estimated_prep_minutes = est
        order.expected_ready_at = expected_ready
        if order.pk:
            order.save(update_fields=['estimated_prep_minutes', 'expected_ready_at', 'updated_at'])
    return est, expected_ready


def create_order_notification(
    order,
    target_role,
    event_type,
    title,
    message,
    dedup_key=None,
    batch=None,
    recipient_user=None,
    payload=None,
):
    """Persists an idempotent notification row so reconnected clients never miss or duplicate events."""
    restaurant = order.restaurant or (order.table.restaurant if order.table else None)
    if dedup_key:
        existing = OrderNotification.objects.filter(dedup_key=dedup_key).first()
        if existing:
            return existing, False
    try:
        with transaction.atomic():
            notif = OrderNotification.objects.create(
                restaurant=restaurant,
                order=order,
                batch=batch,
                session=order.session,
                recipient_user=recipient_user,
                target_role=target_role,
                event_type=event_type,
                title=title[:160],
                message=message,
                payload=payload or {},
                dedup_key=dedup_key,
            )
        return notif, True
    except IntegrityError:
        if dedup_key:
            return OrderNotification.objects.filter(dedup_key=dedup_key).first(), False
        raise


def build_customer_timeline_steps(order):
    """Builds accurate 8-stage timeline exclusively from persisted timestamps and status."""
    stage_idx = order.customer_stage_index
    if stage_idx == -1:
        return []

    steps = [
        {'step': 1, 'key': 'PLACED', 'label': 'Order Placed', 'time': order.created_at},
        {'step': 2, 'key': 'RECEIVED', 'label': 'Received by Kitchen', 'time': order.received_at or order.created_at},
        {'step': 3, 'key': 'ACCEPTED', 'label': 'Accepted by Chef', 'time': order.accepted_at},
        {'step': 4, 'key': 'PREPARING', 'label': 'Cooking Started', 'time': order.cooking_started_at},
        {'step': 5, 'key': 'READY', 'label': 'Food Ready', 'time': order.ready_at or order.partially_ready_at},
        {'step': 6, 'key': 'PICKUP_ACCEPTED', 'label': 'Waiter Pickup', 'time': order.collected_at or order.pickup_accepted_at},
        {'step': 7, 'key': 'OUT_FOR_SERVING', 'label': 'Out for Serving', 'time': order.out_for_serving_at},
        {'step': 8, 'key': 'SERVED', 'label': 'Served', 'time': order.served_at},
    ]
    result = []
    for s in steps:
        completed = s['step'] < stage_idx or (s['step'] == 8 and stage_idx == 8)
        current = s['step'] == stage_idx and stage_idx != 8
        result.append({
            'step': s['step'],
            'key': s['key'],
            'label': s['label'],
            'completed': completed,
            'current': current,
            'timestamp': s['time'].strftime('%I:%M %p') if s['time'] else None,
        })
    return result


def serialize_order_live_payload(order):
    """Canonical tracking payload shared by WebSockets and customer/staff polling APIs."""
    order.refresh_from_db()
    items = list(order.items.select_related('menu_item', 'batch', 'assigned_waiter').all().order_by('batch_number', 'created_at'))
    batches = list(order.batches.all().order_by('batch_number'))

    stage_idx = order.customer_stage_index
    legacy_stage = 1
    if stage_idx == -1:
        legacy_stage = -1
    elif stage_idx == 8:
        legacy_stage = 5
    elif stage_idx in (5, 6, 7):
        legacy_stage = 4
    elif stage_idx == 4:
        legacy_stage = 3
    elif stage_idx in (2, 3):
        legacy_stage = 2

    status_messages = {
        Order.Status.PENDING: "Your order has been placed and received by the kitchen.",
        Order.Status.PLACED: "Your order has been placed.",
        Order.Status.RECEIVED: "Your order has been received by the kitchen.",
        Order.Status.ACCEPTED: "Your order has been accepted by our chef.",
        Order.Status.PREPARING: "Your food is currently being cooked in the kitchen.",
        Order.Status.PARTIALLY_READY: "Part of your order is ready; remaining dishes are finishing up.",
        Order.Status.READY: "Your order is ready! Our waiter will pick it up shortly.",
        Order.Status.PICKUP_ACCEPTED: "A waiter has accepted pickup for your order.",
        Order.Status.COLLECTED: "Your waiter has collected your food from the kitchen.",
        Order.Status.OUT_FOR_SERVING: "Your food is on the way to your table!",
        Order.Status.PARTIALLY_SERVED: "Some dishes have been served; remaining items are arriving soon.",
        Order.Status.SERVED: "Your food has been served. Enjoy your meal!",
        Order.Status.COMPLETED: "Order completed. Thank you for dining with us!",
        Order.Status.CANCELLED: "This order has been cancelled.",
        Order.Status.REJECTED: "This order could not be fulfilled by the kitchen.",
    }
    msg = status_messages.get(order.status, "Order status updated.")
    if order.status == Order.Status.READY:
        msg = "Your order is ready! Our staff will serve your food within 5 minutes."

    is_delayed = order.is_delayed or order.is_serving_delayed

    cooking_started = order.has_cooking_started
    can_cancel = order.can_customer_cancel

    items_data = []
    for it in items:
        if it.is_combo_component:
            continue
        items_data.append({
            'id': it.id,
            'name': (it.combo_name or 'Combo') if it.is_combo_header else it.menu_item.name,
            'quantity': it.quantity,
            'status': it.status,
            'status_display': it.get_status_display(),
            'batch_number': it.batch_number,
            'is_extra': it.is_extra,
            'is_cancelled': it.is_cancelled,
            'can_cancel': (not cooking_started and it.status in [OrderItem.ItemStatus.PENDING, OrderItem.ItemStatus.ACCEPTED]),
            'unavailable_reason': it.unavailable_reason,
            'special_notes': it.special_notes,
        })

    batches_data = []
    for b in batches:
        batches_data.append({
            'id': b.id,
            'batch_number': b.batch_number,
            'batch_type': b.batch_type,
            'status': b.status,
            'status_display': b.get_status_display(),
            'submitted_by': b.submitted_by_name,
            'estimated_prep_minutes': b.estimated_prep_minutes,
            'expected_ready_at': b.expected_ready_at.strftime('%I:%M %p') if b.expected_ready_at else None,
            'is_delayed': b.is_delayed,
            'created_at': b.created_at.strftime('%I:%M %p'),
        })

    stage_title = "Start Cooking" if order.status == Order.Status.PREPARING else order.get_status_display()
    return {
        'order_id': order.id,
        'order_number': order.order_number,
        'table_number': order.table.table_number if order.table else None,
        'status': order.status,
        'status_display': stage_title,
        'stage_title': stage_title,
        'step_index': stage_idx,
        'step_stage': legacy_stage,
        'stage': legacy_stage,
        'status_message': msg,
        'timeline': build_customer_timeline_steps(order),
        'estimated_prep_minutes': order.estimated_prep_minutes,
        'estimated_remaining_minutes': order.estimated_remaining_minutes,
        'expected_ready_at': order.expected_ready_at.strftime('%I:%M %p') if order.expected_ready_at else None,
        'is_delayed': is_delayed,
        'is_preparation_delayed': order.is_preparation_delayed,
        'delay_reason': order.delay_reason,
        'is_accepted': order.is_accepted,
        'cooking_started': cooking_started,
        'can_cancel': can_cancel,
        'accepted_by_name': order.accepted_by_name,
        'chef_name': order.accepted_by_name,
        'assigned_waiter_name': order.assigned_waiter_name,
        'accepted_at': order.accepted_at.strftime('%I:%M %p') if order.accepted_at else None,
        'cooking_started_at': order.cooking_started_at.strftime('%I:%M %p') if order.cooking_started_at else None,
        'ready_at': order.ready_at.strftime('%I:%M %p') if order.ready_at else None,
        'pickup_accepted_at': order.pickup_accepted_at.strftime('%I:%M %p') if order.pickup_accepted_at else None,
        'collected_at': order.collected_at.strftime('%I:%M %p') if order.collected_at else None,
        'out_for_serving_at': order.out_for_serving_at.strftime('%I:%M %p') if order.out_for_serving_at else None,
        'served_at': order.served_at.strftime('%I:%M %p') if order.served_at else None,
        'updated_at': order.updated_at.strftime('%I:%M %p') if order.updated_at else None,
        'is_ready': order.status in [Order.Status.READY, Order.Status.PARTIALLY_READY],
        'is_serving_delayed': order.is_serving_delayed,
        'serving_countdown_seconds': order.serving_countdown_remaining_seconds,
        'countdown_seconds': order.serving_countdown_remaining_seconds,
        'items': items_data,
        'batches': batches_data,
    }


def broadcast_order_tracking_event(order, event_type='order_status_updated', extra=None):
    """
    Authorized tenant- and session-isolated Django Channels WebSocket broadcast.
    Never broadcasts sensitive data globally.
    """
    try:
        channel_layer = get_channel_layer()
        if not channel_layer:
            return

        payload = serialize_order_live_payload(order)
        if extra:
            payload.update(extra)

        # 1. Customer session private channel + existing group cart channel
        if order.session and order.session.session_token:
            tok = order.session.session_token
            for grp in (f"order_track_session_{tok}", f"group_cart_{tok}"):
                async_to_sync(channel_layer.group_send)(
                    grp,
                    {
                        'type': 'order_tracking_message' if grp.startswith('order_track_') else 'cart_message',
                        'event_type': event_type,
                        'data': payload,
                    }
                )

        # 2. Restaurant staff room (Kitchen, Waiters, Admin/Manager, Cashier)
        rest_id = order.restaurant_id or (order.table.restaurant_id if order.table else None)
        if rest_id:
            async_to_sync(channel_layer.group_send)(
                f"order_track_staff_{rest_id}",
                {
                    'type': 'order_tracking_message',
                    'event_type': event_type,
                    'data': payload,
                }
            )
    except Exception as exc:
        logger.warning(f"Order tracking WebSocket broadcast skipped for Order #{order.id}: {exc}")


def register_new_order_submission(order, batch=None, actor_name='Customer'):
    """
    Called immediately after customer submits an order or new batch.
    Sets RECEIVED status, calculates initial preparation estimate, logs history,
    and dispatches persistent alerts + WebSocket broadcast to kitchen.
    """
    now = timezone.now()
    if order.status in [Order.Status.PENDING, Order.Status.PLACED]:
        prev_status = order.status
        order.received_at = order.received_at or now
        # Keep existing PENDING for compatibility or mark RECEIVED; wait — RECEIVED is step 2 in kitchen
        # We transition PLACED -> RECEIVED automatically when kitchen receives order
        order.status = Order.Status.RECEIVED
        order.save(update_fields=['status', 'received_at', 'updated_at'])

        OrderStatusHistory.objects.create(
            order=order,
            batch=batch,
            restaurant=order.restaurant,
            from_status=prev_status,
            to_status=Order.Status.RECEIVED,
            actor_role='SYSTEM',
            notes=f"Order placed by {actor_name} and received by kitchen queue.",
            idempotency_key=f"order-recv-{order.id}-b{batch.batch_number if batch else 1}",
        )

    if batch:
        batch.received_at = batch.received_at or now
        batch.status = Order.Status.RECEIVED
        batch.save(update_fields=['received_at', 'status', 'updated_at'])
        if batch.batch_number > 1:
            recalculate_order_and_batch_status(
                order,
                note=f"Extra food batch #{batch.batch_number} submitted by {actor_name}.",
                emit_notifications=False,
            )

    estimate_order_preparation_time(order, batch=batch, save=True)

    table_label = order.table.table_number if order.table else order.get_order_type_display()
    KitchenNotification.objects.create(
        restaurant=order.restaurant,
        notification_type=KitchenNotification.NotificationType.EXTRA_ITEMS if (batch and batch.batch_number > 1) else KitchenNotification.NotificationType.NEW_ORDER,
        title=f"{'Extra Batch' if (batch and batch.batch_number > 1) else 'New Order'}: #{order.order_number}",
        message=f"Table {table_label} submitted {batch.items.count() if batch else order.items.count()} item(s). Est. prep ~{order.estimated_prep_minutes} mins.",
        related_order=order,
    )

    create_order_notification(
        order=order,
        batch=batch,
        target_role=OrderNotification.TargetRole.KITCHEN,
        event_type='ORDER_RECEIVED',
        title=f"New Kitchen Order #{order.order_number}",
        message=f"Table {table_label} order received in kitchen queue.",
        dedup_key=f"notif-kds-recv-{order.id}-b{batch.batch_number if batch else 1}",
    )
    create_order_notification(
        order=order,
        batch=batch,
        target_role=OrderNotification.TargetRole.CUSTOMER,
        event_type='ORDER_RECEIVED',
        title=f"Order #{order.order_number} Sent to Kitchen",
        message=f"Your order for Table {table_label} was received by the kitchen. Estimated prep ~{order.estimated_prep_minutes} mins.",
        dedup_key=f"notif-cust-recv-{order.id}-b{batch.batch_number if batch else 1}",
    )
    broadcast_order_tracking_event(order, event_type='order_received')


def create_or_update_serving_task_for_order(order, batch=None):
    """
    Creates or updates a ServingTask when kitchen marks an order/batch or items READY.
    Routes to assigned active on-duty available waiter via section/table assignments.
    If no waiter is available, places in WAITING_UNASSIGNED and alerts Admin.
    """
    with transaction.atomic():
        locked_order = Order.objects.select_for_update().get(id=order.id)
        ready_items = list(
            locked_order.items.filter(
                status=OrderItem.ItemStatus.READY,
                is_combo_component=False,
            ).select_related('menu_item')
        )
        if batch:
            batch_ready = [it for it in ready_items if it.batch_id == batch.id]
            if batch_ready:
                ready_items = batch_ready

        summary_parts = [f"{it.quantity}x {(it.combo_name if it.is_combo_header else it.menu_item.name)}" for it in ready_items]
        items_summary = ", ".join(summary_parts) or f"Order #{locked_order.order_number}"
        item_ids = [it.id for it in ready_items]

        existing_task = ServingTask.objects.select_for_update().filter(
            order=locked_order,
            batch=batch,
            status__in=[
                ServingTask.TaskStatus.WAITING_UNASSIGNED,
                ServingTask.TaskStatus.READY_FOR_PICKUP,
                ServingTask.TaskStatus.PICKUP_ACCEPTED,
                ServingTask.TaskStatus.COLLECTED,
                ServingTask.TaskStatus.OUT_FOR_SERVING,
            ],
        ).first()

        if existing_task:
            existing_task.ready_item_ids = sorted(set(existing_task.ready_item_ids or []) | set(item_ids))
            existing_task.items_summary = items_summary
            existing_task.save(update_fields=['ready_item_ids', 'items_summary', 'updated_at'])
            return existing_task

        assigned_waiter = get_assigned_waiter_for_table(locked_order.table, restaurant=locked_order.restaurant)
        task_status = ServingTask.TaskStatus.READY_FOR_PICKUP if assigned_waiter else ServingTask.TaskStatus.WAITING_UNASSIGNED

        task = ServingTask.objects.create(
            restaurant=locked_order.restaurant,
            order=locked_order,
            batch=batch,
            table=locked_order.table,
            session=locked_order.session,
            assigned_waiter=assigned_waiter,
            status=task_status,
            items_summary=items_summary,
            ready_item_ids=item_ids,
            unassigned_alert_sent=not bool(assigned_waiter),
        )

        if assigned_waiter:
            locked_order.assigned_waiter = assigned_waiter
            locked_order.save(update_fields=['assigned_waiter', 'updated_at'])
            if batch:
                batch.assigned_waiter = assigned_waiter
                batch.save(update_fields=['assigned_waiter', 'updated_at'])
            waiter_name = assigned_waiter.get_full_name() or assigned_waiter.username
            create_order_notification(
                order=locked_order,
                batch=batch,
                recipient_user=assigned_waiter,
                target_role=OrderNotification.TargetRole.WAITER,
                event_type='READY_FOR_PICKUP',
                title=f"Pickup Ready: #{locked_order.order_number} (Table {locked_order.table.table_number if locked_order.table else 'N/A'})",
                message=f"Ready items ({items_summary}) assigned to {waiter_name} for kitchen pickup.",
                dedup_key=f"notif-waiter-ready-{task.id}",
            )
        else:
            KitchenNotification.objects.create(
                restaurant=locked_order.restaurant,
                notification_type=KitchenNotification.NotificationType.SERVING_UNASSIGNED,
                title=f"Unassigned Serving Task: #{locked_order.order_number}",
                message=f"Food is READY for Table {locked_order.table.table_number if locked_order.table else 'Takeaway'}, but no active on-duty available waiter was found.",
                related_order=locked_order,
            )
            create_order_notification(
                order=locked_order,
                batch=batch,
                target_role=OrderNotification.TargetRole.ADMIN,
                event_type='SERVING_UNASSIGNED',
                title=f"Action Required: Unassigned Ready Order #{locked_order.order_number}",
                message=f"No on-duty waiter available for Table {locked_order.table.table_number if locked_order.table else 'Takeaway'}. Placed in Unassigned Queue.",
                dedup_key=f"notif-admin-unassigned-{task.id}",
            )

        return task


def recalculate_order_and_batch_status(order, actor=None, note="", emit_notifications=True):
    """
    Aggregates individual OrderItem statuses into accurate Batch and overall Order statuses.
    Enforces Phase 3: PARTIALLY_READY, PARTIALLY_SERVED, and SERVED only after all active items are SERVED.
    """
    now = timezone.now()
    with transaction.atomic():
        locked_order = Order.objects.select_for_update().get(id=order.id)
        if locked_order.status in [Order.Status.CANCELLED, Order.Status.REJECTED, Order.Status.COMPLETED]:
            return locked_order.status

        def derive_status_from_items(items_list, fallback_status):
            active = [it for it in items_list if it.status not in [OrderItem.ItemStatus.CANCELLED, OrderItem.ItemStatus.UNAVAILABLE]]
            if not active:
                return Order.Status.CANCELLED
            statuses = [it.status for it in active]
            if all(s == OrderItem.ItemStatus.SERVED for s in statuses):
                return Order.Status.SERVED
            if any(s == OrderItem.ItemStatus.SERVED for s in statuses):
                return Order.Status.PARTIALLY_SERVED
            if any(s == OrderItem.ItemStatus.OUT_FOR_SERVING for s in statuses):
                return Order.Status.OUT_FOR_SERVING
            if all(s == OrderItem.ItemStatus.COLLECTED for s in statuses):
                return Order.Status.COLLECTED
            if any(s == OrderItem.ItemStatus.COLLECTED for s in statuses) and any(s == OrderItem.ItemStatus.READY for s in statuses):
                return Order.Status.PICKUP_ACCEPTED if locked_order.pickup_accepted_at else Order.Status.READY
            if all(s == OrderItem.ItemStatus.READY for s in statuses):
                return Order.Status.READY
            if any(s in [OrderItem.ItemStatus.READY, OrderItem.ItemStatus.COLLECTED, OrderItem.ItemStatus.OUT_FOR_SERVING, OrderItem.ItemStatus.SERVED] for s in statuses):
                return Order.Status.PARTIALLY_READY
            if any(s in [OrderItem.ItemStatus.PREPARING, OrderItem.ItemStatus.COOKING] for s in statuses):
                return Order.Status.PREPARING
            if any(s == OrderItem.ItemStatus.ACCEPTED for s in statuses):
                return Order.Status.ACCEPTED
            return fallback_status

        # Update batches independently
        for batch in locked_order.batches.all():
            batch_items = list(batch.items.filter(is_combo_component=False))
            if batch_items:
                new_b_status = derive_status_from_items(batch_items, batch.status)
                if new_b_status != batch.status:
                    batch.status = new_b_status
                    if new_b_status == Order.Status.READY and not batch.ready_at:
                        batch.ready_at = now
                    elif new_b_status == Order.Status.SERVED and not batch.served_at:
                        batch.served_at = now
                    batch.save()

        # Update overall order status across all non-component items
        all_items = list(locked_order.items.filter(is_combo_component=False))
        if not all_items:
            all_items = list(locked_order.items.all())
        if not all_items:
            return locked_order.status

        prev_status = locked_order.status
        derived = derive_status_from_items(all_items, prev_status)

        if derived == Order.Status.READY and locked_order.is_parcel:
            derived = Order.Status.READY_FOR_PACKING

        if derived != prev_status:
            locked_order.status = derived
            if derived == Order.Status.PREPARING and not locked_order.cooking_started_at:
                locked_order.cooking_started_at = now
            elif derived == Order.Status.PARTIALLY_READY and not locked_order.partially_ready_at:
                locked_order.partially_ready_at = now
            elif derived == Order.Status.READY_FOR_PACKING and not locked_order.ready_for_packing_at:
                locked_order.ready_for_packing_at = now
                locked_order.ready_at = locked_order.ready_at or now
            elif derived == Order.Status.READY and not locked_order.ready_at:
                locked_order.ready_at = now
            elif derived == Order.Status.SERVED and not locked_order.served_at:
                locked_order.served_at = now
            elif derived == Order.Status.CANCELLED and not locked_order.cancelled_at:
                locked_order.cancelled_at = now
            locked_order.save()

            OrderStatusHistory.objects.create(
                order=locked_order,
                restaurant=locked_order.restaurant,
                from_status=prev_status,
                to_status=derived,
                changed_by=actor if actor and getattr(actor, 'is_authenticated', False) else None,
                actor_role=get_actor_role(actor),
                assigned_chef=locked_order.accepted_by,
                assigned_waiter=None if locked_order.is_parcel else locked_order.assigned_waiter,
                notes=note or f"Order status derived from item progress: {prev_status} -> {derived}",
            )

        if locked_order.is_parcel:
            if derived == Order.Status.READY_FOR_PACKING:
                KitchenNotification.objects.create(
                    restaurant=locked_order.restaurant,
                    notification_type=KitchenNotification.NotificationType.READY_FOR_PACKING,
                    title=f"Parcel Ready for Packing: #{locked_order.order_number}",
                    message=f"All dishes cooked for {locked_order.customer_name}. Ready at packing counter.",
                    related_order=locked_order,
                )
                create_order_notification(
                    order=locked_order,
                    target_role=OrderNotification.TargetRole.PACKING,
                    event_type='READY_FOR_PACKING',
                    title=f"Ready to Pack: #{locked_order.order_number}",
                    message=f"Kitchen completed {locked_order.total_items} item(s) for parcel packing.",
                    dedup_key=f"parcel-pack-ready-{locked_order.id}",
                )
            if emit_notifications and derived != prev_status:
                from parcel.services import broadcast_parcel_event
                broadcast_parcel_event(locked_order, event_type=f"parcel_{derived.lower()}")
        else:
            if derived in [Order.Status.READY, Order.Status.PARTIALLY_READY]:
                create_or_update_serving_task_for_order(locked_order)

            if emit_notifications and derived != prev_status:
                create_order_notification(
                    order=locked_order,
                    target_role=OrderNotification.TargetRole.CUSTOMER,
                    event_type=f"ORDER_{derived}",
                    title=f"Order #{locked_order.order_number}: {locked_order.get_status_display()}",
                    message=f"Your order status updated to {locked_order.get_status_display()}.",
                    dedup_key=f"notif-cust-state-{locked_order.id}-{derived}-{len(all_items)}",
                )
                broadcast_order_tracking_event(locked_order, event_type=f"order_{derived.lower()}")

    return locked_order.status


def accept_order_atomically(order_id, chef_user, mode='accept_and_start', idempotency_key=None, impersonated_restaurant=None):
    """
    Atomically assigns exclusive kitchen ownership of an order to the first chef who accepts it.
    Prevents two chefs from accepting the same order concurrently via select_for_update().
    """
    if mode not in ('accept_only', 'accept_and_start'):
        mode = 'accept_and_start'

    with transaction.atomic():
        order = Order.objects.select_for_update().filter(id=order_id).first()
        if not order:
            raise OrderTransitionError("Order not found.", code='not_found', http_status=404)

        verify_order_tenant_access(order, chef_user, impersonated_restaurant=impersonated_restaurant)

        if order.is_parcel:
            from parcel.services import transition_parcel_order_status
            target_parcel_status = Order.Status.ACCEPTED if mode == 'accept_only' else Order.Status.PREPARING
            return transition_parcel_order_status(
                order_id=order_id,
                to_status=target_parcel_status,
                actor=chef_user,
                notes=f"Accepted by kitchen staff ({mode}).",
                idempotency_key=idempotency_key,
            )

        if order.status in [Order.Status.CANCELLED, Order.Status.REJECTED]:
            raise OrderTransitionError("Cancelled or rejected orders cannot be accepted.", code='cancelled', http_status=400)

        if idempotency_key and OrderStatusHistory.objects.filter(idempotency_key=idempotency_key).exists():
            return order, False

        if order.accepted_by is not None:
            if order.accepted_by_id == chef_user.id:
                return order, False
            other_name = order.accepted_by.get_full_name() or order.accepted_by.username
            raise OrderTransitionError(
                f"This order has already been accepted by another kitchen staff member ({other_name}).",
                code='already_accepted',
                http_status=409,
            )

        now = timezone.now()
        prev_status = order.status
        staff_name = chef_user.get_full_name() or chef_user.username
        staff_id = chef_user.employee_id or f"STAFF-{chef_user.id:04d}"

        order.accepted_by = chef_user
        order.accepted_at = now
        if not order.received_at:
            order.received_at = order.created_at or now

        if mode == 'accept_only':
            order.status = Order.Status.ACCEPTED
            order.save(update_fields=['accepted_by', 'accepted_at', 'received_at', 'status', 'updated_at'])

            order.items.filter(status=OrderItem.ItemStatus.PENDING).update(
                status=OrderItem.ItemStatus.ACCEPTED,
                accepted_at=now,
                assigned_cook=chef_user,
            )
            order.batches.filter(
                status__in=[
                    Order.Status.PENDING, Order.Status.PLACED, Order.Status.ORDER_PLACED,
                    Order.Status.CONFIRMED, Order.Status.RECEIVED, Order.Status.RECEIVED_BY_KITCHEN,
                ]
            ).update(
                status=Order.Status.ACCEPTED,
                accepted_by=chef_user,
                accepted_at=now,
            )

            OrderStatusHistory.objects.create(
                order=order,
                restaurant=order.restaurant,
                from_status=prev_status,
                to_status=Order.Status.ACCEPTED,
                changed_by=chef_user,
                actor_role=get_actor_role(chef_user),
                assigned_chef=chef_user,
                notes=f"Order accepted by {staff_name} (ID: {staff_id}).",
                idempotency_key=idempotency_key,
            )
            create_order_notification(
                order=order,
                target_role=OrderNotification.TargetRole.CUSTOMER,
                event_type='CHEF_ACCEPTED',
                title=f"Chef Accepted Order #{order.order_number}",
                message="Our kitchen team has accepted your order and queued it for preparation.",
                dedup_key=f"notif-cust-accept-{order.id}",
            )
        else:
            order.cooking_started_at = now
            order.status = Order.Status.PREPARING
            order.save(update_fields=['accepted_by', 'accepted_at', 'received_at', 'cooking_started_at', 'status', 'updated_at'])

            order.items.filter(status__in=[OrderItem.ItemStatus.PENDING, OrderItem.ItemStatus.ACCEPTED]).update(
                status=OrderItem.ItemStatus.COOKING,
                accepted_at=now,
                cooking_started_at=now,
                assigned_cook=chef_user,
            )
            order.batches.filter(
                status__in=[
                    Order.Status.PENDING, Order.Status.PLACED, Order.Status.ORDER_PLACED,
                    Order.Status.CONFIRMED, Order.Status.RECEIVED, Order.Status.RECEIVED_BY_KITCHEN,
                    Order.Status.ACCEPTED,
                ]
            ).update(
                status=Order.Status.PREPARING,
                accepted_by=chef_user,
                accepted_at=now,
                cooking_started_at=now,
            )

            OrderStatusHistory.objects.create(
                order=order,
                restaurant=order.restaurant,
                from_status=prev_status,
                to_status=Order.Status.PREPARING,
                changed_by=chef_user,
                actor_role=get_actor_role(chef_user),
                assigned_chef=chef_user,
                notes=f"Order accepted by {staff_name} (ID: {staff_id}, Designation: {order.accepted_by_designation}). Cooking started.",
                idempotency_key=idempotency_key,
            )
            create_order_notification(
                order=order,
                target_role=OrderNotification.TargetRole.CUSTOMER,
                event_type='COOKING_STARTED',
                title=f"Cooking Started for Order #{order.order_number}",
                message="Your dishes are now being freshly prepared by our chef.",
                dedup_key=f"notif-cust-cook-{order.id}",
            )

        estimate_order_preparation_time(order, save=True)
        from menu.services import deduct_ingredients_for_order
        deduct_ingredients_for_order(order)
        KitchenNotification.objects.create(
            restaurant=order.restaurant,
            notification_type=KitchenNotification.NotificationType.GENERAL,
            title=f"Order #{order.order_number} Accepted",
            message=f"Order #{order.order_number} (Table {order.table.table_number if order.table else 'Takeaway'}) accepted by {staff_name}.",
            related_order=order,
        )
        if order.is_parcel:
            from parcel.services import broadcast_parcel_event
            broadcast_parcel_event(order, event_type='parcel_accepted' if mode == 'accept_only' else 'parcel_preparing')
        else:
            broadcast_order_tracking_event(order, event_type='order_accepted' if mode == 'accept_only' else 'cooking_started')
        return order, True


def transition_order_status(
    order_id,
    to_status,
    actor,
    reason='',
    notes='',
    is_manual_override=False,
    idempotency_key=None,
    impersonated_restaurant=None,
):
    """
    Central validated state-transition gatekeeper for Orders.
    Rejects invalid transitions, enforces tenant/role/waiter-collection rules,
    and requires mandatory reason on emergency Admin manual overrides.
    """
    with transaction.atomic():
        order = Order.objects.select_for_update().filter(id=order_id).first()
        if not order:
            raise OrderTransitionError("Order not found.", code='not_found', http_status=404)

    if order.is_parcel:
        from parcel.services import transition_parcel_order_status
        mapped = Order.Status.READY_FOR_PACKING if to_status == Order.Status.READY else to_status
        return transition_parcel_order_status(
            order_id=order_id,
            to_status=mapped,
            actor=actor,
            reason=reason,
            notes=notes,
            is_manual_override=is_manual_override,
            idempotency_key=idempotency_key,
        )

    with transaction.atomic():
        order = Order.objects.select_for_update().filter(id=order_id).first()
        if not order:
            raise OrderTransitionError("Order not found.", code='not_found', http_status=404)

        verify_order_tenant_access(order, actor, impersonated_restaurant=impersonated_restaurant)

        if to_status not in dict(Order.Status.choices):
            raise OrderTransitionError(f"Unsupported order status: {to_status}", code='invalid_status', http_status=400)

        if idempotency_key and OrderStatusHistory.objects.filter(idempotency_key=idempotency_key).exists():
            return order, False

        prev_status = order.status
        if prev_status == to_status:
            return order, False

        actor_role = get_actor_role(actor)
        admin_override_allowed = is_admin_or_manager(actor)

        if is_manual_override:
            if not admin_override_allowed:
                raise UnauthorizedOrderAccess("Only Restaurant Admin or Manager can perform manual status overrides.")
            if not (reason or '').strip():
                raise OrderTransitionError("A mandatory reason is required for emergency status overrides.", code='reason_required', http_status=400)
        else:
            allowed_next = ALLOWED_ORDER_TRANSITIONS.get(prev_status, set())
            if to_status not in allowed_next:
                raise OrderTransitionError(
                    f"Invalid status transition from {order.get_status_display()} to {to_status}.",
                    code='invalid_transition',
                    http_status=400,
                )

            # Role-level authorization checks
            if actor_role in [User.Role.CHEF, User.Role.KITCHEN]:
                if order.accepted_by and order.accepted_by_id != actor.id:
                    raise UnauthorizedOrderAccess(
                        f"Permission denied: Only the assigned kitchen staff member ({order.accepted_by_name}) or an administrator can update this order."
                    )
                if to_status in [Order.Status.PICKUP_ACCEPTED, Order.Status.COLLECTED, Order.Status.OUT_FOR_SERVING, Order.Status.SERVED]:
                    raise UnauthorizedOrderAccess("Kitchen staff cannot mark orders collected or served; waiter must confirm serving.")
            elif actor_role == User.Role.WAITER:
                if to_status == Order.Status.SERVED and prev_status not in [Order.Status.COLLECTED, Order.Status.OUT_FOR_SERVING, Order.Status.PARTIALLY_SERVED]:
                    raise OrderTransitionError(
                        "A waiter cannot mark food as served before it has been collected from the kitchen.",
                        code='must_collect_first',
                        http_status=400,
                    )

        now = timezone.now()
        order.status = to_status

        if to_status == Order.Status.RECEIVED:
            order.received_at = order.received_at or now
        elif to_status == Order.Status.ACCEPTED:
            order.accepted_by = order.accepted_by or actor
            order.accepted_at = order.accepted_at or now
            order.items.filter(status=OrderItem.ItemStatus.PENDING).update(
                status=OrderItem.ItemStatus.ACCEPTED,
                accepted_at=now,
                assigned_cook=order.accepted_by,
            )
            order.batches.filter(status__in=[Order.Status.PENDING, Order.Status.PLACED, Order.Status.RECEIVED]).update(
                status=Order.Status.ACCEPTED,
                accepted_by=order.accepted_by,
                accepted_at=now,
            )
        elif to_status == Order.Status.PREPARING:
            if not order.cooking_started_at:
                order.cooking_started_at = now
            if not order.accepted_by and actor:
                order.accepted_by = actor
                order.accepted_at = order.accepted_at or now
            order.items.filter(status__in=[OrderItem.ItemStatus.PENDING, OrderItem.ItemStatus.ACCEPTED]).update(
                status=OrderItem.ItemStatus.COOKING,
                cooking_started_at=now,
                assigned_cook=order.accepted_by,
            )
            order.batches.filter(status__in=[Order.Status.PENDING, Order.Status.PLACED, Order.Status.RECEIVED, Order.Status.ACCEPTED]).update(
                status=Order.Status.PREPARING,
                accepted_by=order.accepted_by,
                accepted_at=order.accepted_at or now,
                cooking_started_at=now,
            )
        elif to_status == Order.Status.READY:
            order.ready_at = order.ready_at or now
            order.items.exclude(status__in=[OrderItem.ItemStatus.CANCELLED, OrderItem.ItemStatus.UNAVAILABLE, OrderItem.ItemStatus.SERVED]).update(
                status=OrderItem.ItemStatus.READY,
                ready_at=now,
            )
            order.batches.exclude(status__in=[Order.Status.CANCELLED, Order.Status.REJECTED, Order.Status.SERVED]).update(
                status=Order.Status.READY,
                ready_at=now,
            )
        elif to_status == Order.Status.PICKUP_ACCEPTED:
            order.pickup_accepted_at = order.pickup_accepted_at or now
            if actor_role == User.Role.WAITER:
                order.assigned_waiter = order.assigned_waiter or actor
        elif to_status == Order.Status.COLLECTED:
            order.collected_at = order.collected_at or now
            order.items.filter(status=OrderItem.ItemStatus.READY).update(
                status=OrderItem.ItemStatus.COLLECTED,
                collected_at=now,
                assigned_waiter=order.assigned_waiter or actor,
            )
        elif to_status == Order.Status.OUT_FOR_SERVING:
            order.out_for_serving_at = order.out_for_serving_at or now
            order.items.filter(status__in=[OrderItem.ItemStatus.READY, OrderItem.ItemStatus.COLLECTED]).update(
                status=OrderItem.ItemStatus.OUT_FOR_SERVING,
                out_for_serving_at=now,
                assigned_waiter=order.assigned_waiter or actor,
            )
        elif to_status == Order.Status.SERVED:
            order.served_at = order.served_at or now
            order.items.exclude(status__in=[OrderItem.ItemStatus.CANCELLED, OrderItem.ItemStatus.UNAVAILABLE]).update(
                status=OrderItem.ItemStatus.SERVED,
                served_at=now,
            )
            order.batches.exclude(status__in=[Order.Status.CANCELLED, Order.Status.REJECTED]).update(
                status=Order.Status.SERVED,
                served_at=now,
            )
            order.serving_tasks.exclude(status__in=[ServingTask.TaskStatus.CANCELLED, ServingTask.TaskStatus.SERVED]).update(
                status=ServingTask.TaskStatus.SERVED,
                served_at=now,
                confirmed_by_waiter=order.assigned_waiter or actor,
            )
        elif to_status in [Order.Status.CANCELLED, Order.Status.REJECTED]:
            if to_status == Order.Status.CANCELLED:
                order.cancelled_at = now
                if reason:
                    order.cancellation_reason = reason
            else:
                order.rejected_at = now
                order.rejection_reason = reason
            order.items.exclude(status__in=[OrderItem.ItemStatus.SERVED, OrderItem.ItemStatus.CANCELLED]).update(
                status=OrderItem.ItemStatus.CANCELLED,
                cancelled_at=now,
                cancellation_reason=reason or 'Order cancelled/rejected',
            )
            order.serving_tasks.exclude(status=ServingTask.TaskStatus.SERVED).update(
                status=ServingTask.TaskStatus.CANCELLED,
                cancelled_at=now,
            )

        order.save()
        if to_status in [Order.Status.ACCEPTED, Order.Status.PREPARING]:
            estimate_order_preparation_time(order, save=True)
            from menu.services import deduct_ingredients_for_order
            deduct_ingredients_for_order(order)
        if to_status == Order.Status.READY:
            create_or_update_serving_task_for_order(order)
            staff_name = order.accepted_by_name or (actor.get_full_name() or actor.username)
            KitchenNotification.objects.create(
                restaurant=order.restaurant,
                notification_type=KitchenNotification.NotificationType.PRIORITY_ORDER,
                title=f"Order #{order.order_number} Ready for Serving!",
                message=f"Order #{order.order_number} (Table {order.table.table_number if order.table else 'Takeaway'}) prepared by {staff_name} is COOK COMPLETE. Ready for pickup and serving within 5 minutes.",
                related_order=order,
            )

        actor_name = (actor.get_full_name() or actor.username) if actor else 'System'
        note_text = notes or reason or f"Order status updated to {to_status} by {actor_name}."
        if is_manual_override:
            note_text = f"[ADMIN OVERRIDE] Reason: {reason}. {note_text}".strip()

        OrderStatusHistory.objects.create(
            order=order,
            restaurant=order.restaurant,
            from_status=prev_status,
            to_status=to_status,
            changed_by=actor,
            actor_role=actor_role,
            assigned_chef=order.accepted_by,
            assigned_waiter=order.assigned_waiter,
            is_manual_override=is_manual_override,
            reason=reason,
            notes=note_text,
            idempotency_key=idempotency_key,
        )

        create_order_notification(
            order=order,
            target_role=OrderNotification.TargetRole.CUSTOMER,
            event_type=f"ORDER_{to_status}",
            title=f"Order #{order.order_number}: {order.get_status_display()}",
            message=f"Your order status changed from {prev_status} to {order.get_status_display()}.",
            dedup_key=f"notif-cust-tr-{order.id}-{to_status}-{int(now.timestamp())}",
        )
        broadcast_order_tracking_event(order, event_type=f"order_{to_status.lower()}")
        return order, True


def transition_item_status(item_id, to_status, actor, reason='', idempotency_key=None, impersonated_restaurant=None):
    """Transitions a single OrderItem cleanly and recalculates parent Batch & Order statuses."""
    now = timezone.now()
    with transaction.atomic():
        item = OrderItem.objects.select_for_update(of=('self',)).select_related('order', 'menu_item', 'batch').filter(id=item_id).first()
        if not item:
            raise OrderTransitionError("Order item not found.", code='not_found', http_status=404)

        order = Order.objects.select_for_update().get(id=item.order_id)
        verify_order_tenant_access(order, actor, impersonated_restaurant=impersonated_restaurant)

        if order.status in [Order.Status.CANCELLED, Order.Status.REJECTED, Order.Status.COMPLETED]:
            raise OrderTransitionError("Cannot modify items on a closed/cancelled order.", code='closed_order', http_status=400)

        if idempotency_key and OrderStatusHistory.objects.filter(idempotency_key=idempotency_key).exists():
            return item, False

        actor_role = get_actor_role(actor)
        if actor_role in [User.Role.CHEF, User.Role.KITCHEN] and order.accepted_by and order.accepted_by_id != actor.id:
            raise UnauthorizedOrderAccess(f"Only assigned chef ({order.accepted_by_name}) or Admin can update this item.")

        prev_item_status = item.status
        if prev_item_status == to_status:
            return item, False

        if to_status in [OrderItem.ItemStatus.COOKING, OrderItem.ItemStatus.PREPARING]:
            item.status = OrderItem.ItemStatus.COOKING
            item.cooking_started_at = item.cooking_started_at or now
            item.assigned_cook = item.assigned_cook or actor
            if not order.accepted_by and actor:
                order.accepted_by = actor
                order.accepted_at = order.accepted_at or now
            if not order.cooking_started_at:
                order.cooking_started_at = now
            order.save(update_fields=['accepted_by', 'accepted_at', 'cooking_started_at', 'updated_at'])
        elif to_status == OrderItem.ItemStatus.READY:
            item.status = OrderItem.ItemStatus.READY
            item.ready_at = now
            KitchenNotification.objects.create(
                restaurant=order.restaurant,
                notification_type=KitchenNotification.NotificationType.ITEM_READY,
                title=f"Item Ready: {item.menu_item.name}",
                message=f"{item.quantity}x {item.menu_item.name} for {order.order_number} is ready (Table {order.table.table_number if order.table else 'Takeaway'}).",
                related_order=order,
            )
            create_order_notification(
                order=order,
                batch=item.batch,
                target_role=OrderNotification.TargetRole.CUSTOMER,
                event_type='ITEM_READY',
                title=f"Dish Ready: {item.menu_item.name}",
                message=f"{item.quantity}x {item.menu_item.name} is freshly prepared and ready at the pass.",
                dedup_key=f"notif-cust-item-ready-{item.id}",
            )
        elif to_status == OrderItem.ItemStatus.COLLECTED:
            item.status = OrderItem.ItemStatus.COLLECTED
            item.collected_at = now
            item.assigned_waiter = item.assigned_waiter or actor
        elif to_status == OrderItem.ItemStatus.OUT_FOR_SERVING:
            item.status = OrderItem.ItemStatus.OUT_FOR_SERVING
            item.out_for_serving_at = now
            item.assigned_waiter = item.assigned_waiter or actor
        elif to_status == OrderItem.ItemStatus.SERVED:
            item.status = OrderItem.ItemStatus.SERVED
            item.served_at = now
        elif to_status in [OrderItem.ItemStatus.CANCELLED, OrderItem.ItemStatus.UNAVAILABLE]:
            item.status = to_status
            item.cancelled_at = now
            item.unavailable_reason = reason if to_status == OrderItem.ItemStatus.UNAVAILABLE else ''
            item.cancellation_reason = reason
            item.cancelled_by = actor.get_full_name() or actor.username if actor else 'Staff'
        else:
            raise OrderTransitionError(f"Invalid item status: {to_status}", code='invalid_status', http_status=400)

        item.save()
        OrderStatusHistory.objects.create(
            order=order,
            order_item=item,
            batch=item.batch,
            restaurant=order.restaurant,
            from_status=prev_item_status,
            to_status=item.status,
            changed_by=actor,
            actor_role=actor_role,
            assigned_chef=order.accepted_by,
            assigned_waiter=item.assigned_waiter or order.assigned_waiter,
            reason=reason,
            notes=f"{item.quantity}x {item.menu_item.name}: {prev_item_status} -> {item.status}" + (f" ({reason})" if reason else ""),
            idempotency_key=idempotency_key,
        )

    recalculate_order_and_batch_status(order, actor=actor, note=f"Updated {item.menu_item.name} to {item.get_status_display()}.")
    return item, True


def transition_serving_task(task_id, action, actor, confirm_group_name='', notes='', new_waiter_id=None, idempotency_key=None, impersonated_restaurant=None):
    """
    Executes validated waiter pickup/collection/serving actions on a ServingTask:
      - accept_pickup: READY_FOR_PICKUP / WAITING_UNASSIGNED -> PICKUP_ACCEPTED
      - collect: PICKUP_ACCEPTED -> COLLECTED
      - out_for_serving: COLLECTED -> OUT_FOR_SERVING
      - serve: OUT_FOR_SERVING / COLLECTED -> SERVED (strictly blocked before COLLECTED!)
      - reassign (Admin/Manager only with reason): swaps assigned_waiter cleanly with audit history.
    """
    with transaction.atomic():
        task = ServingTask.objects.select_for_update(of=('self',)).select_related('order', 'batch', 'table', 'session').filter(id=task_id).first()
        if not task:
            raise OrderTransitionError("Serving task not found.", code='not_found', http_status=404)

        order = Order.objects.select_for_update().get(id=task.order_id)
        verify_order_tenant_access(order, actor, impersonated_restaurant=impersonated_restaurant)

        if idempotency_key and OrderStatusHistory.objects.filter(idempotency_key=idempotency_key).exists():
            return task, False

        actor_role = get_actor_role(actor)
        is_admin = is_admin_or_manager(actor)
        if actor_role not in [User.Role.WAITER] and not is_admin:
            raise UnauthorizedOrderAccess("Only authorized waiters or restaurant administrators may handle serving tasks.")

        now = timezone.now()
        prev_task_status = task.status
        prev_order_status = order.status
        actor_name = actor.get_full_name() or actor.username

        if action == 'reassign':
            if not is_admin:
                raise UnauthorizedOrderAccess("Only an administrator or manager can hand over an accepted serving task.")
            if not (notes or '').strip():
                raise OrderTransitionError("Please provide a handover reason.", code='reason_required', http_status=400)
            new_waiter = User.objects.filter(
                id=new_waiter_id,
                role=User.Role.WAITER,
                is_active=True,
                is_suspended=False,
                restaurant=order.restaurant,
            ).first()
            if not new_waiter:
                raise OrderTransitionError("Selected waiter must be an active waiter of this restaurant.", code='invalid_waiter', http_status=400)
            old_w = task.assigned_waiter.get_full_name() or task.assigned_waiter.username if task.assigned_waiter else 'Unassigned'
            task.assigned_waiter = new_waiter
            if task.status == ServingTask.TaskStatus.WAITING_UNASSIGNED:
                task.status = ServingTask.TaskStatus.READY_FOR_PICKUP
            task.handover_notes = notes
            task.save(update_fields=['assigned_waiter', 'status', 'handover_notes', 'updated_at'])
            order.assigned_waiter = new_waiter
            order.save(update_fields=['assigned_waiter', 'updated_at'])
            OrderStatusHistory.objects.create(
                order=order,
                batch=task.batch,
                restaurant=order.restaurant,
                from_status=prev_order_status,
                to_status=order.status,
                changed_by=actor,
                actor_role=actor_role,
                assigned_waiter=new_waiter,
                is_manual_override=True,
                reason=notes,
                notes=f"Serving task {task.task_number} handed over from {old_w} to {new_waiter.get_full_name() or new_waiter.username}: {notes}",
                idempotency_key=idempotency_key,
            )
            broadcast_order_tracking_event(order, event_type='waiter_reassigned')
            return task, True

        # Ensure assigned waiter matches (unless unclaimed or admin)
        if task.assigned_waiter and task.assigned_waiter_id != actor.id and not is_admin:
            other_w = task.assigned_waiter.get_full_name() or task.assigned_waiter.username
            raise OrderTransitionError(
                f"This serving task is already assigned to {other_w}. Ask Admin for a handover if needed.",
                code='assigned_other_waiter',
                http_status=409,
            )

        if action == 'accept_pickup':
            if task.status not in [ServingTask.TaskStatus.WAITING_UNASSIGNED, ServingTask.TaskStatus.READY_FOR_PICKUP]:
                if task.status == ServingTask.TaskStatus.PICKUP_ACCEPTED and task.assigned_waiter_id == actor.id:
                    return task, False
                raise OrderTransitionError(f"Pickup already accepted or closed (current: {task.get_status_display()}).", code='already_claimed', http_status=409)

            task.assigned_waiter = task.assigned_waiter or actor
            task.status = ServingTask.TaskStatus.PICKUP_ACCEPTED
            task.accepted_at = now
            task.save(update_fields=['assigned_waiter', 'status', 'accepted_at', 'updated_at'])

            order.assigned_waiter = task.assigned_waiter
            order.pickup_accepted_at = order.pickup_accepted_at or now
            if order.status in [Order.Status.READY, Order.Status.PARTIALLY_READY]:
                order.status = Order.Status.PICKUP_ACCEPTED
            order.save(update_fields=['assigned_waiter', 'pickup_accepted_at', 'status', 'updated_at'])

            if task.batch:
                task.batch.assigned_waiter = task.assigned_waiter
                task.batch.pickup_accepted_at = task.batch.pickup_accepted_at or now
                if task.batch.status == Order.Status.READY:
                    task.batch.status = Order.Status.PICKUP_ACCEPTED
                task.batch.save(update_fields=['assigned_waiter', 'pickup_accepted_at', 'status', 'updated_at'])

            OrderStatusHistory.objects.create(
                order=order,
                batch=task.batch,
                restaurant=order.restaurant,
                from_status=prev_order_status,
                to_status=order.status,
                changed_by=actor,
                actor_role=actor_role,
                assigned_waiter=task.assigned_waiter,
                notes=f"Waiter {actor_name} accepted pickup ({task.task_number}).",
                idempotency_key=idempotency_key,
            )
            create_order_notification(
                order=order,
                batch=task.batch,
                target_role=OrderNotification.TargetRole.CUSTOMER,
                event_type='PICKUP_ACCEPTED',
                title=f"Waiter Assigned for Order #{order.order_number}",
                message="A server has accepted pickup for your food from the kitchen.",
                dedup_key=f"notif-cust-pickup-{task.id}",
            )

        elif action == 'collect':
            if task.status != ServingTask.TaskStatus.PICKUP_ACCEPTED:
                raise OrderTransitionError("Waiter must accept pickup before collecting food from the kitchen.", code='invalid_transition', http_status=400)

            task.status = ServingTask.TaskStatus.COLLECTED
            task.collected_at = now
            task.save(update_fields=['status', 'collected_at', 'updated_at'])

            if task.ready_item_ids:
                order.items.filter(id__in=task.ready_item_ids, status=OrderItem.ItemStatus.READY).update(
                    status=OrderItem.ItemStatus.COLLECTED,
                    collected_at=now,
                    assigned_waiter=task.assigned_waiter or actor,
                )
            else:
                order.items.filter(status=OrderItem.ItemStatus.READY).update(
                    status=OrderItem.ItemStatus.COLLECTED,
                    collected_at=now,
                    assigned_waiter=task.assigned_waiter or actor,
                )

            order.collected_at = order.collected_at or now
            order.status = Order.Status.COLLECTED if not order.items.exclude(status__in=[OrderItem.ItemStatus.CANCELLED, OrderItem.ItemStatus.UNAVAILABLE, OrderItem.ItemStatus.COLLECTED, OrderItem.ItemStatus.SERVED]).exists() else Order.Status.PARTIALLY_READY
            order.save(update_fields=['collected_at', 'status', 'updated_at'])

            if task.batch:
                task.batch.collected_at = now
                task.batch.status = Order.Status.COLLECTED
                task.batch.save(update_fields=['collected_at', 'status', 'updated_at'])

            OrderStatusHistory.objects.create(
                order=order,
                batch=task.batch,
                restaurant=order.restaurant,
                from_status=prev_order_status,
                to_status=order.status,
                changed_by=actor,
                actor_role=actor_role,
                assigned_waiter=task.assigned_waiter or actor,
                notes=f"Food collected from kitchen pass by {actor_name} ({task.task_number}).",
                idempotency_key=idempotency_key,
            )
            create_order_notification(
                order=order,
                batch=task.batch,
                target_role=OrderNotification.TargetRole.CUSTOMER,
                event_type='FOOD_COLLECTED',
                title=f"Food Collected for Order #{order.order_number}",
                message="Your freshly prepared dishes have been collected from the kitchen.",
                dedup_key=f"notif-cust-collect-{task.id}",
            )

        elif action == 'out_for_serving':
            if task.status != ServingTask.TaskStatus.COLLECTED:
                raise OrderTransitionError("Waiter must mark food as collected from kitchen before walking out for serving.", code='invalid_transition', http_status=400)

            task.status = ServingTask.TaskStatus.OUT_FOR_SERVING
            task.out_for_serving_at = now
            task.save(update_fields=['status', 'out_for_serving_at', 'updated_at'])

            target_qs = order.items.filter(id__in=task.ready_item_ids) if task.ready_item_ids else order.items.all()
            target_qs.filter(status__in=[OrderItem.ItemStatus.COLLECTED, OrderItem.ItemStatus.READY]).update(
                status=OrderItem.ItemStatus.OUT_FOR_SERVING,
                out_for_serving_at=now,
                assigned_waiter=task.assigned_waiter or actor,
            )

            order.out_for_serving_at = order.out_for_serving_at or now
            order.status = Order.Status.OUT_FOR_SERVING
            order.save(update_fields=['out_for_serving_at', 'status', 'updated_at'])

            if task.batch:
                task.batch.out_for_serving_at = now
                task.batch.status = Order.Status.OUT_FOR_SERVING
                task.batch.save(update_fields=['out_for_serving_at', 'status', 'updated_at'])

            OrderStatusHistory.objects.create(
                order=order,
                batch=task.batch,
                restaurant=order.restaurant,
                from_status=prev_order_status,
                to_status=Order.Status.OUT_FOR_SERVING,
                changed_by=actor,
                actor_role=actor_role,
                assigned_waiter=task.assigned_waiter or actor,
                notes=f"Waiter {actor_name} is out for serving to Table {order.table.table_number if order.table else 'Takeaway'}.",
                idempotency_key=idempotency_key,
            )
            create_order_notification(
                order=order,
                batch=task.batch,
                target_role=OrderNotification.TargetRole.CUSTOMER,
                event_type='OUT_FOR_SERVING',
                title=f"Order #{order.order_number} Is On Its Way!",
                message="Your server is walking your meal out to your table right now.",
                dedup_key=f"notif-cust-out-{task.id}",
            )

        elif action == 'serve':
            if task.status not in [ServingTask.TaskStatus.COLLECTED, ServingTask.TaskStatus.OUT_FOR_SERVING]:
                raise OrderTransitionError(
                    "Waiter must collect the food from the kitchen before marking it as served.",
                    code='must_collect_first',
                    http_status=400,
                )

            expected_group = order.session.session_name if order.session else (order.customer_name or 'Guest')
            confirmed_group = (confirm_group_name or '').strip() or expected_group

            task.status = ServingTask.TaskStatus.SERVED
            task.served_at = now
            task.confirmed_by_waiter = actor
            task.confirmed_group_name = confirmed_group[:120]
            task.save(update_fields=['status', 'served_at', 'confirmed_by_waiter', 'confirmed_group_name', 'updated_at'])

            target_qs = order.items.filter(id__in=task.ready_item_ids) if task.ready_item_ids else order.items.all()
            target_qs.exclude(status__in=[OrderItem.ItemStatus.CANCELLED, OrderItem.ItemStatus.UNAVAILABLE]).update(
                status=OrderItem.ItemStatus.SERVED,
                served_at=now,
                assigned_waiter=task.assigned_waiter or actor,
            )
            # Also sync combo component items if header items were in ready_item_ids
            if task.ready_item_ids:
                combo_ids = list(order.items.filter(id__in=task.ready_item_ids, combo__isnull=False).values_list('combo_id', flat=True))
                if combo_ids:
                    order.items.filter(combo_id__in=combo_ids, is_combo_component=True).exclude(
                        status__in=[OrderItem.ItemStatus.CANCELLED, OrderItem.ItemStatus.UNAVAILABLE]
                    ).update(status=OrderItem.ItemStatus.SERVED, served_at=now)

            OrderStatusHistory.objects.create(
                order=order,
                batch=task.batch,
                restaurant=order.restaurant,
                from_status=prev_order_status,
                to_status=Order.Status.SERVED,
                changed_by=actor,
                actor_role=actor_role,
                assigned_waiter=task.assigned_waiter or actor,
                notes=f"Delivered and confirmed for {confirmed_group} by waiter {actor_name} ({task.task_number}).",
                idempotency_key=idempotency_key,
            )

        else:
            raise OrderTransitionError(f"Unknown serving task action: {action}", code='unknown_action', http_status=400)

    if action == 'serve':
        recalculate_order_and_batch_status(order, actor=actor, note=f"Waiter {actor_name} confirmed delivery for {task.confirmed_group_name}.")
        order.refresh_from_db()
        create_order_notification(
            order=order,
            batch=task.batch,
            target_role=OrderNotification.TargetRole.CUSTOMER,
            event_type='ORDER_SERVED',
            title=f"Order #{order.order_number} Served!",
            message="Your meal has been delivered to your table. Enjoy!",
            dedup_key=f"notif-cust-served-{task.id}",
        )
    broadcast_order_tracking_event(order, event_type=f"serving_{action}")
    return task, True


def report_order_preparation_delay(order_id, actor, reason, additional_minutes=10, impersonated_restaurant=None):
    """Chef/Kitchen reports preparation delay; extends ETA and notifies Customer and Admin."""
    with transaction.atomic():
        order = Order.objects.select_for_update().filter(id=order_id).first()
        if not order:
            raise OrderTransitionError("Order not found.", code='not_found', http_status=404)
        verify_order_tenant_access(order, actor, impersonated_restaurant=impersonated_restaurant)

        now = timezone.now()
        clean_reason = (reason or '').strip() or "High kitchen volume"
        add_mins = max(5, min(45, int(additional_minutes or 10)))

        order.is_preparation_delayed = True
        order.delay_reason = clean_reason[:255]
        order.delay_reported_at = now
        base_eta = order.expected_ready_at if (order.expected_ready_at and order.expected_ready_at > now) else now
        order.expected_ready_at = base_eta + timedelta(minutes=add_mins)
        order.estimated_prep_minutes = max(order.estimated_prep_minutes or 15, int((order.expected_ready_at - order.created_at).total_seconds() / 60))
        order.save(update_fields=['is_preparation_delayed', 'delay_reason', 'delay_reported_at', 'expected_ready_at', 'estimated_prep_minutes', 'updated_at'])

        OrderStatusHistory.objects.create(
            order=order,
            restaurant=order.restaurant,
            from_status=order.status,
            to_status=order.status,
            changed_by=actor,
            actor_role=get_actor_role(actor),
            assigned_chef=order.accepted_by,
            reason=clean_reason,
            notes=f"Preparation delay reported (+{add_mins} mins): {clean_reason}",
        )

        KitchenNotification.objects.create(
            restaurant=order.restaurant,
            notification_type=KitchenNotification.NotificationType.DELAYED_ORDER,
            title=f"Delay Alert: Order #{order.order_number}",
            message=f"Table {order.table.table_number if order.table else 'Takeaway'} delayed (+{add_mins}m): {clean_reason}",
            related_order=order,
        )
        create_order_notification(
            order=order,
            target_role=OrderNotification.TargetRole.ADMIN,
            event_type='ORDER_DELAYED',
            title=f"Kitchen Delay: #{order.order_number}",
            message=f"Chef reported +{add_mins}m delay: {clean_reason}",
        )
        create_order_notification(
            order=order,
            target_role=OrderNotification.TargetRole.CUSTOMER,
            event_type='ORDER_DELAYED',
            title=f"Order #{order.order_number} Update",
            message=f"Your order is taking a bit longer than estimated (~{add_mins} extra mins): {clean_reason}",
        )
        if order.is_parcel:
            from parcel.services import broadcast_parcel_event
            broadcast_parcel_event(order, event_type='parcel_order_delayed')
        else:
            broadcast_order_tracking_event(order, event_type='order_delayed')
        return order


def mark_order_item_unavailable(item_id, actor, reason, impersonated_restaurant=None):
    """
    Marks a specific ordered dish unavailable during prep:
    - Records reason on OrderItem, ItemAvailabilityReport, and OrderCancellationLog
    - Recalculates order & session invoices without silently deleting the item
    - Notifies Customer and alerts Admin
    """
    with transaction.atomic():
        item = OrderItem.objects.select_for_update(of=('self',)).select_related('order', 'menu_item', 'batch').filter(id=item_id).first()
        if not item:
            raise OrderTransitionError("Order item not found.", code='not_found', http_status=404)
        order = Order.objects.select_for_update().get(id=item.order_id)
        verify_order_tenant_access(order, actor, impersonated_restaurant=impersonated_restaurant)

        clean_reason = (reason or '').strip() or "Ingredient depleted during service"
        now = timezone.now()
        deducted = item.total_price
        prev_status = item.status

        item.status = OrderItem.ItemStatus.UNAVAILABLE
        item.unavailable_reason = clean_reason[:255]
        item.cancellation_reason = clean_reason[:255]
        item.cancelled_at = now
        item.cancelled_by = actor.get_full_name() or actor.username
        item.save()

        if item.is_combo_component and item.combo:
            header = order.items.filter(combo=item.combo, is_combo_header=True).first()
            if header and item.combo.individual_total_price > Decimal('0.00'):
                item_val = item.quantity * item.menu_item.price
                prop = round((item_val / item.combo.individual_total_price) * item.combo.price, 2)
                header.unit_price = max(Decimal('0.00'), header.unit_price - prop)
                header.save(update_fields=['unit_price'])
                deducted = prop

        order.has_unseen_cancellation = True
        order.save(update_fields=['has_unseen_cancellation', 'updated_at'])
        order.calculate_totals(save=True)

        if order.session:
            for inv in order.session.invoices.all():
                inv.recalculate(save=True)

        OrderCancellationLog.objects.create(
            restaurant=order.restaurant,
            order=order,
            order_item=item,
            cancellation_type=OrderCancellationLog.CancellationType.ITEM,
            item_name=item.menu_item.name,
            quantity=item.quantity,
            amount_deducted=deducted,
            reason=f"Unavailable: {clean_reason}",
            requested_by=f"Kitchen ({actor.get_full_name() or actor.username})",
            status=OrderCancellationLog.LogStatus.CANCELLED,
            reviewed_by=actor,
            resolved_at=now,
        )

        ItemAvailabilityReport.objects.create(
            restaurant=order.restaurant,
            menu_item=item.menu_item,
            reported_by=actor,
            reason=clean_reason,
            status=ItemAvailabilityReport.ReportStatus.PENDING,
        )

        OrderStatusHistory.objects.create(
            order=order,
            order_item=item,
            batch=item.batch,
            restaurant=order.restaurant,
            from_status=prev_status,
            to_status=OrderItem.ItemStatus.UNAVAILABLE,
            changed_by=actor,
            actor_role=get_actor_role(actor),
            reason=clean_reason,
            notes=f"{item.menu_item.name} marked unavailable ({clean_reason}). Bill adjusted by {deducted}.",
        )

        KitchenNotification.objects.create(
            restaurant=order.restaurant,
            notification_type=KitchenNotification.NotificationType.ITEM_UNAVAILABLE,
            title=f"Unavailable Item in #{order.order_number}: {item.menu_item.name}",
            message=f"{item.quantity}x {item.menu_item.name} unavailable: {clean_reason}. Customer & Admin notified.",
            related_order=order,
        )
        create_order_notification(
            order=order,
            batch=item.batch,
            target_role=OrderNotification.TargetRole.ADMIN,
            event_type='ITEM_UNAVAILABLE',
            title=f"Item Unavailable: {item.menu_item.name} (#{order.order_number})",
            message=f"{clean_reason}. Bill automatically reduced by {deducted}.",
            dedup_key=f"notif-admin-unavail-{item.id}",
        )
        create_order_notification(
            order=order,
            batch=item.batch,
            target_role=OrderNotification.TargetRole.CUSTOMER,
            event_type='ITEM_UNAVAILABLE',
            title=f"{item.menu_item.name} Unavailable",
            message=f"Sorry, {item.menu_item.name} is unavailable ({clean_reason}) and was removed from your bill. Any remaining items continue normally.",
            dedup_key=f"notif-cust-unavail-{item.id}",
        )

    recalculate_order_and_batch_status(order, actor=actor, note=f"{item.menu_item.name} unavailable; remaining items updated.")
    broadcast_order_tracking_event(order, event_type='item_unavailable')
    return item
