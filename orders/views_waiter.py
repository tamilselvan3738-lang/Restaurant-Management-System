from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from accounts.decorators import role_required
from accounts.models import User
from accounts.tenant_utils import get_current_restaurant, is_impersonating_restaurant
from orders.models import OrderNotification, ServingTask
from orders.services import OrderTransitionError, is_admin_or_manager, transition_serving_task


def _get_scoped_serving_tasks(request):
    restaurant = getattr(request, 'restaurant', None) or get_current_restaurant(request)
    is_imp = getattr(request, 'is_impersonating', False) or is_impersonating_restaurant(request)

    qs = ServingTask.objects.select_related(
        'order',
        'order__accepted_by',
        'batch',
        'table',
        'session',
        'assigned_waiter',
        'confirmed_by_waiter',
    ).prefetch_related('order__items__menu_item').order_by('-created_at')

    if restaurant:
        qs = qs.filter(restaurant=restaurant)
    elif not request.user.is_superuser or is_imp:
        qs = qs.none()

    return qs, restaurant


@login_required
@role_required([User.Role.WAITER, User.Role.ADMIN, User.Role.MANAGER])
def waiter_serving_dashboard(request):
    """
    Waiter Food Serving Queue & Pickup Command Center:
    - New Ready Orders (assigned or unassigned queue)
    - Accepted Pickup Tasks
    - Food Collected from Kitchen
    - Out for Serving
    - Served Today
    - Delayed Tasks (>5 mins since ready)
    """
    tasks_qs, restaurant = _get_scoped_serving_tasks(request)
    is_waiter = request.user.role == User.Role.WAITER
    view_scope = request.GET.get('scope', 'mine' if is_waiter else 'all')
    today = timezone.localdate()

    # Waiters see tasks assigned to them OR unclaimed unassigned tasks (so they can pick up)
    if is_waiter and view_scope == 'mine':
        visible_qs = tasks_qs.filter(
            Q(assigned_waiter=request.user) | Q(assigned_waiter__isnull=True, status=ServingTask.TaskStatus.WAITING_UNASSIGNED)
        )
    else:
        visible_qs = tasks_qs

    all_active = list(visible_qs.exclude(status__in=[ServingTask.TaskStatus.SERVED, ServingTask.TaskStatus.CANCELLED]))

    new_ready_tasks = [
        t for t in all_active
        if t.status in [ServingTask.TaskStatus.READY_FOR_PICKUP, ServingTask.TaskStatus.WAITING_UNASSIGNED]
    ]
    accepted_pickup_tasks = [t for t in all_active if t.status == ServingTask.TaskStatus.PICKUP_ACCEPTED]
    collected_tasks = [t for t in all_active if t.status == ServingTask.TaskStatus.COLLECTED]
    out_for_serving_tasks = [t for t in all_active if t.status == ServingTask.TaskStatus.OUT_FOR_SERVING]
    delayed_tasks = [t for t in all_active if t.is_sla_delayed]
    served_tasks = list(visible_qs.filter(status=ServingTask.TaskStatus.SERVED, served_at__date=today)[:24])

    active_waiters = []
    if is_admin_or_manager(request.user):
        w_qs = User.objects.filter(
            role=User.Role.WAITER,
            is_active=True,
            is_suspended=False,
        ).order_by('first_name', 'username')
        if restaurant:
            w_qs = w_qs.filter(restaurant=restaurant)
        active_waiters = list(w_qs)

    notifications = list(
        OrderNotification.objects.filter(
            restaurant=restaurant,
            target_role=OrderNotification.TargetRole.WAITER,
        ).order_by('-created_at')[:12]
    ) if restaurant else []

    return render(request, 'orders/waiter_serving_dashboard.html', {
        'new_ready_tasks': new_ready_tasks,
        'accepted_pickup_tasks': accepted_pickup_tasks,
        'collected_tasks': collected_tasks,
        'out_for_serving_tasks': out_for_serving_tasks,
        'delayed_tasks': delayed_tasks,
        'served_tasks': served_tasks,
        'active_waiters': active_waiters,
        'notifications': notifications,
        'view_scope': view_scope,
        'is_waiter': is_waiter,
        'restaurant': restaurant,
        'counts': {
            'new_ready': len(new_ready_tasks),
            'accepted': len(accepted_pickup_tasks),
            'collected': len(collected_tasks),
            'out_for_serving': len(out_for_serving_tasks),
            'delayed': len(delayed_tasks),
            'served_today': len(served_tasks),
        },
    })


@login_required
@require_POST
@role_required([User.Role.WAITER, User.Role.ADMIN, User.Role.MANAGER])
def waiter_serving_task_action(request, task_id):
    action = request.POST.get('action', '').strip()
    confirm_group_name = request.POST.get('confirm_group_name', '').strip()
    notes = request.POST.get('notes', '').strip()
    new_waiter_id = request.POST.get('new_waiter_id')
    idempotency_key = request.POST.get('idempotency_key', '').strip() or None
    impersonated = getattr(request, 'restaurant', None) if getattr(request, 'is_impersonating', False) else None

    try:
        task, changed = transition_serving_task(
            task_id=task_id,
            action=action,
            actor=request.user,
            confirm_group_name=confirm_group_name,
            notes=notes,
            new_waiter_id=new_waiter_id,
            idempotency_key=idempotency_key,
            impersonated_restaurant=impersonated,
        )
        action_labels = {
            'accept_pickup': f"Pickup accepted for {task.order.order_number}.",
            'collect': f"Marked food collected from kitchen for {task.order.order_number}.",
            'out_for_serving': f"Marked {task.order.order_number} as out for serving.",
            'serve': f"Confirmed served to {task.confirmed_group_name or 'customer'} for {task.order.order_number}.",
            'reassign': f"Handed over serving task {task.task_number}.",
        }
        msg = action_labels.get(action, f"Task {task.task_number} updated.")
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            return JsonResponse({
                'success': True,
                'changed': changed,
                'message': msg,
                'task_id': task.id,
                'task_status': task.status,
                'task_status_display': task.get_status_display(),
                'order_status': task.order.status,
            })
        messages.success(request, msg)
    except OrderTransitionError as exc:
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            return JsonResponse({'success': False, 'error': exc.message, 'code': exc.code}, status=exc.http_status)
        messages.error(request, exc.message)

    return redirect('orders:waiter_serving')


@login_required
@role_required([User.Role.WAITER, User.Role.ADMIN, User.Role.MANAGER])
def waiter_serving_poll_api(request):
    tasks_qs, restaurant = _get_scoped_serving_tasks(request)
    is_waiter = request.user.role == User.Role.WAITER
    if is_waiter:
        tasks_qs = tasks_qs.filter(
            Q(assigned_waiter=request.user) | Q(assigned_waiter__isnull=True, status=ServingTask.TaskStatus.WAITING_UNASSIGNED)
        )

    active = list(tasks_qs.exclude(status__in=[ServingTask.TaskStatus.SERVED, ServingTask.TaskStatus.CANCELLED]))
    payload = []
    for t in active[:40]:
        payload.append({
            'id': t.id,
            'task_number': t.task_number,
            'order_id': t.order_id,
            'order_number': t.order.order_number,
            'batch_number': t.batch.batch_number if t.batch else 1,
            'table': t.table.table_number if t.table else 'Takeaway',
            'session_name': t.session.session_name if t.session else (t.order.customer_name or 'Guest'),
            'status': t.status,
            'status_display': t.get_status_display(),
            'items_summary': t.items_summary,
            'assigned_waiter': t.assigned_waiter.get_full_name() or t.assigned_waiter.username if t.assigned_waiter else 'Unassigned',
            'is_delayed': t.is_sla_delayed,
            'created_at': t.created_at.strftime('%I:%M %p'),
        })
    return JsonResponse({
        'success': True,
        'ready_count': sum(1 for t in active if t.status in [ServingTask.TaskStatus.READY_FOR_PICKUP, ServingTask.TaskStatus.WAITING_UNASSIGNED]),
        'unassigned_count': sum(1 for t in active if t.status == ServingTask.TaskStatus.WAITING_UNASSIGNED),
        'active_count': len(active),
        'tasks': payload,
    })
