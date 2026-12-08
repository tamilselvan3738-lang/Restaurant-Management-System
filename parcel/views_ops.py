import uuid
from decimal import Decimal

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from accounts.decorators import role_required
from accounts.models import User
from accounts.tenant_utils import get_current_restaurant
from billing.models import Invoice, Payment
from menu.models import MenuItem
from orders.models import Order
from orders.services import OrderTransitionError, is_admin_or_manager
from parcel.models import DeliveryAssignment, PackagingItem, ParcelPackingSession, ParcelPickupVerification, ParcelSettings
from parcel.services import (
    PARCEL_ACTIVE_STATUSES,
    assign_delivery_partner,
    cancel_parcel_order,
    complete_parcel_packing,
    create_parcel_order_transaction,
    regenerate_pickup_code,
    transition_delivery_status,
    transition_parcel_order_status,
    verify_and_complete_parcel_pickup,
)


def _get_tenant_restaurant(request):
    return getattr(request, 'restaurant', None) or get_current_restaurant(request)


@login_required
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.CASHIER, User.Role.PACKING])
def parcel_orders_list(request):
    restaurant = _get_tenant_restaurant(request)
    if not restaurant:
        return redirect('dashboard:index')

    stage = request.GET.get('stage', 'active')
    q = request.GET.get('q', '').strip()

    qs = Order.objects.filter(
        restaurant=restaurant,
        order_type__in=[Order.OrderType.PARCEL_PICKUP, Order.OrderType.DELIVERY],
    ).select_related('accepted_by', 'packing_session__packed_by', 'pickup_verification', 'delivery_assignment__delivery_person').prefetch_related('items__menu_item', 'invoices')

    if stage == 'active':
        qs = qs.filter(status__in=PARCEL_ACTIVE_STATUSES)
    elif stage == 'kitchen':
        qs = qs.filter(status__in=[Order.Status.ORDER_PLACED, Order.Status.CONFIRMED, Order.Status.RECEIVED_BY_KITCHEN, Order.Status.RECEIVED, Order.Status.ACCEPTED, Order.Status.PREPARING])
    elif stage == 'ready_for_packing':
        qs = qs.filter(status=Order.Status.READY_FOR_PACKING)
    elif stage == 'packing':
        qs = qs.filter(status=Order.Status.PACKING)
    elif stage == 'ready_for_pickup':
        qs = qs.filter(status__in=[Order.Status.PACKED, Order.Status.READY_FOR_PICKUP, Order.Status.PICKUP_VERIFICATION, Order.Status.READY_FOR_DELIVERY, Order.Status.ASSIGNED_TO_DELIVERY, Order.Status.OUT_FOR_DELIVERY])
    elif stage == 'completed':
        qs = qs.filter(status__in=[Order.Status.HANDED_OVER, Order.Status.DELIVERED, Order.Status.COMPLETED])
    elif stage == 'cancelled':
        qs = qs.filter(status__in=[Order.Status.CANCELLED, Order.Status.REJECTED])

    if q:
        qs = qs.filter(Q(order_number__icontains=q) | Q(customer_name__icontains=q) | Q(customer_phone__icontains=q))

    paginator = Paginator(qs.order_by('-created_at'), 24)
    page_obj = paginator.get_page(request.GET.get('page'))

    return render(request, 'parcel/ops_orders_list.html', {
        'restaurant': restaurant,
        'orders': page_obj,
        'page_obj': page_obj,
        'stage': stage,
        'q': q,
    })


@login_required
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.CASHIER, User.Role.KITCHEN, User.Role.CHEF, User.Role.PACKING])
def parcel_order_detail(request, order_id):
    restaurant = _get_tenant_restaurant(request)
    order = get_object_or_404(
        Order.objects.select_related('restaurant', 'accepted_by', 'packing_session', 'pickup_verification', 'delivery_assignment__delivery_person').prefetch_related('items__menu_item', 'status_history__changed_by', 'invoices__payments'),
        id=order_id,
        order_type__in=[Order.OrderType.PARCEL_PICKUP, Order.OrderType.DELIVERY],
        **({'restaurant': restaurant} if restaurant and not request.user.is_superuser else {}),
    )
    invoice = order.invoices.first()
    delivery_staff = User.objects.filter(
        restaurant=order.restaurant,
        role=User.Role.DELIVERY,
        is_active=True,
        is_suspended=False,
    ).order_by('first_name', 'username') if order.restaurant else User.objects.none()
    return render(request, 'parcel/ops_order_detail.html', {
        'order': order,
        'invoice': invoice,
        'delivery_staff': delivery_staff,
        'delivery_assignment': getattr(order, 'delivery_assignment', None),
        'status_history': order.status_history.all()[:40],
        'can_override': is_admin_or_manager(request.user) or request.user.is_superuser,
        'parcel_statuses': [
            (s.value, s.label) for s in Order.Status
            if s.value not in ['PENDING', 'PLACED', 'RECEIVED', 'PICKUP_ACCEPTED', 'COLLECTED', 'OUT_FOR_SERVING', 'PARTIALLY_SERVED', 'SERVED', 'ACTIVE', 'IN_KITCHEN']
        ],
    })


@login_required
@role_required([User.Role.ADMIN, User.Role.MANAGER])
@require_POST
def parcel_manual_override(request, order_id):
    to_status = request.POST.get('status', '').strip()
    reason = request.POST.get('reason', '').strip()
    action_type = request.POST.get('override_action', 'status')
    try:
        if action_type == 'cancel':
            cancel_parcel_order(order_id, actor=request.user, reason=reason, is_customer=False, admin_override=True)
            messages.success(request, "Admin cancellation override recorded.")
        else:
            order, _ = transition_parcel_order_status(order_id, to_status, request.user, reason=reason, is_manual_override=True)
            messages.success(request, f"Admin override applied: {order.order_number} -> {order.get_status_display()}.")
    except OrderTransitionError as exc:
        messages.error(request, exc.message)
    return redirect('parcel:order_detail', order_id=order_id)


@login_required
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.KITCHEN, User.Role.CHEF, User.Role.CASHIER, User.Role.PACKING])
def parcel_packing_dashboard(request):
    restaurant = _get_tenant_restaurant(request)
    if not restaurant:
        return redirect('dashboard:index')

    base = Order.objects.filter(restaurant=restaurant, order_type__in=[Order.OrderType.PARCEL_PICKUP, Order.OrderType.DELIVERY]).select_related('packing_session').prefetch_related('items__menu_item')
    awaiting_packing = list(base.filter(status=Order.Status.READY_FOR_PACKING).order_by('ready_for_packing_at', 'created_at'))
    packing_in_progress = list(base.filter(status=Order.Status.PACKING).order_by('packing_started_at'))
    packed_orders = list(base.filter(status=Order.Status.PACKED).order_by('-packed_at')[:20])
    ready_pickup = list(base.filter(status=Order.Status.READY_FOR_PICKUP).order_by('-ready_for_pickup_at')[:20])
    delayed_orders = [o for o in (awaiting_packing + packing_in_progress) if o.is_delayed]

    return render(request, 'parcel/ops_packing_dashboard.html', {
        'restaurant': restaurant,
        'awaiting_packing': awaiting_packing,
        'packing_in_progress': packing_in_progress,
        'packed_orders': packed_orders,
        'ready_pickup': ready_pickup,
        'delayed_orders': delayed_orders,
        'counts': {
            'awaiting': len(awaiting_packing),
            'packing': len(packing_in_progress),
            'packed': len(packed_orders),
            'ready_pickup': len(ready_pickup),
            'delayed': len(delayed_orders),
        },
    })


@login_required
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.KITCHEN, User.Role.CHEF, User.Role.CASHIER, User.Role.PACKING])
def parcel_packing_detail(request, order_id):
    restaurant = _get_tenant_restaurant(request)
    order = get_object_or_404(
        Order.objects.select_related('restaurant', 'packing_session').prefetch_related('items__menu_item', 'packaging_usages__packaging_item'),
        id=order_id,
        order_type__in=[Order.OrderType.PARCEL_PICKUP, Order.OrderType.DELIVERY],
        **({'restaurant': restaurant} if restaurant and not request.user.is_superuser else {}),
    )
    packing_sess, _ = ParcelPackingSession.objects.get_or_create(order=order, defaults={'restaurant': order.restaurant})
    packaging_items = PackagingItem.objects.filter(restaurant=order.restaurant, is_active=True).order_by('name')

    if request.method == 'POST':
        action = request.POST.get('action', '')
        try:
            if action == 'start_packing':
                transition_parcel_order_status(order.id, Order.Status.PACKING, request.user, notes="Packing started.")
                messages.info(request, f"Packing started for #{order.order_number}.")
            elif action in ['mark_packed', 'mark_ready_for_pickup']:
                checklist = {
                    'items_verified': request.POST.get('items_verified') == 'on',
                    'quantities_verified': request.POST.get('quantities_verified') == 'on',
                    'customizations_verified': request.POST.get('customizations_verified') == 'on',
                    'sauces_verified': request.POST.get('sauces_verified') == 'on',
                    'containers_verified': request.POST.get('containers_verified') == 'on',
                    'accessories_added': request.POST.get('accessories_added') == 'on',
                    'instructions_verified': request.POST.get('instructions_verified') == 'on',
                    'seal_applied': request.POST.get('seal_applied') == 'on',
                    'final_inspection_passed': request.POST.get('final_inspection_passed') == 'on',
                }
                usage_entries = []
                for pi in packaging_items:
                    raw_q = request.POST.get(f'pkg_qty_{pi.id}', '').strip()
                    if raw_q.isdigit() and int(raw_q) > 0:
                        usage_entries.append({'packaging_item_id': pi.id, 'quantity': int(raw_q)})

                complete_parcel_packing(
                    order_id=order.id,
                    actor=request.user,
                    checklist_data=checklist,
                    package_count=request.POST.get('package_count') or 1,
                    usage_entries=usage_entries,
                    mark_ready_for_pickup=(action == 'mark_ready_for_pickup'),
                    override_reason=request.POST.get('override_reason', ''),
                    notes=request.POST.get('notes', ''),
                )
                messages.success(request, f"Parcel #{order.order_number} packed cleanly!")
                return redirect('parcel:packing_dashboard')
            elif action == 'ready_pickup_only':
                transition_parcel_order_status(order.id, Order.Status.READY_FOR_PICKUP, request.user, notes="Placed at pickup counter.")
                messages.success(request, f"Parcel #{order.order_number} is now READY FOR PICKUP.")
                return redirect('parcel:packing_dashboard')
        except OrderTransitionError as exc:
            messages.error(request, exc.message)
        return redirect('parcel:packing_detail', order_id=order.id)

    return render(request, 'parcel/ops_packing_detail.html', {
        'order': order,
        'packing_sess': packing_sess,
        'packaging_items': packaging_items,
        'can_override': is_admin_or_manager(request.user) or request.user.is_superuser,
    })


@login_required
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.KITCHEN, User.Role.CHEF, User.Role.CASHIER, User.Role.PACKING])
def parcel_packing_label(request, order_id):
    restaurant = _get_tenant_restaurant(request)
    order = get_object_or_404(
        Order.objects.select_related('restaurant', 'packing_session').prefetch_related('items__menu_item'),
        id=order_id,
        order_type__in=[Order.OrderType.PARCEL_PICKUP, Order.OrderType.DELIVERY],
        **({'restaurant': restaurant} if restaurant and not request.user.is_superuser else {}),
    )
    if hasattr(order, 'packing_session'):
        order.packing_session.label_printed_at = timezone.now()
        order.packing_session.save(update_fields=['label_printed_at'])
    return render(request, 'parcel/packing_label.html', {'order': order})


@login_required
@role_required([User.Role.CASHIER, User.Role.ADMIN, User.Role.MANAGER, User.Role.PACKING])
def parcel_pickup_verification(request):
    restaurant = _get_tenant_restaurant(request)
    if not restaurant:
        return redirect('dashboard:index')

    matched_order = None
    lookup_q = (request.GET.get('q') or request.POST.get('lookup_q') or '').strip()

    if lookup_q:
        code_hash = ParcelPickupVerification.hash_code(lookup_q)
        matched_order = Order.objects.filter(
            restaurant=restaurant,
            order_type=Order.OrderType.PARCEL_PICKUP,
        ).filter(
            Q(order_number__iexact=lookup_q)
            | Q(pickup_verification__code_hash=code_hash)
        ).select_related('pickup_verification', 'packing_session').prefetch_related('items__menu_item', 'invoices').first()

    if request.method == 'POST':
        action = request.POST.get('action', '')
        order_id = request.POST.get('order_id')
        try:
            if action == 'verify_handover' and order_id:
                raw_code = request.POST.get('pickup_code', '').strip()
                override_reason = request.POST.get('override_reason', '').strip()
                order = verify_and_complete_parcel_pickup(order_id, raw_code, request.user, override_reason=override_reason)
                messages.success(request, f"Physical handover confirmed for Parcel #{order.order_number} ({order.get_status_display()}).")
                return redirect('parcel:pickup_verification')
            elif action == 'regenerate_code' and order_id:
                order, new_code = regenerate_pickup_code(order_id, request.user)
                messages.success(request, f"Fresh pickup verification code issued for Parcel #{order.order_number}: {new_code}")
                return redirect(f"{request.path}?q={order.order_number}")
            elif action == 'collect_payment' and order_id:
                if not request.user.is_superuser and request.user.role not in [User.Role.CASHIER, User.Role.ADMIN, User.Role.MANAGER]:
                    raise OrderTransitionError("Only Cashier, Manager, or Admin staff may collect parcel payments.", code='forbidden', http_status=403)
                pm_method = request.POST.get('payment_method', Payment.PaymentMethod.CASH)
                if pm_method not in Payment.PaymentMethod.values:
                    raise OrderTransitionError("Invalid payment method selected.", code='invalid_payment_method', http_status=400)
                with transaction.atomic():
                    order = get_object_or_404(Order, id=order_id, restaurant=restaurant, order_type=Order.OrderType.PARCEL_PICKUP)
                    inv = Invoice.objects.select_for_update().filter(order=order).first()
                    if inv and inv.balance_due > Decimal('0.00'):
                        Payment.objects.create(
                            restaurant=restaurant,
                            invoice=inv,
                            payment_method=pm_method,
                            amount=inv.balance_due,
                            status=Payment.Status.COMPLETED,
                            cashier=request.user,
                            paid_by_name=order.customer_name,
                            notes="Parcel counter settlement",
                        )
                        messages.success(request, f"Payment collected for Parcel #{order.order_number}.")
                        return redirect(f"{request.path}?q={order.order_number}")
        except OrderTransitionError as exc:
            messages.error(request, exc.message)

    ready_queue = Order.objects.filter(
        restaurant=restaurant,
        order_type=Order.OrderType.PARCEL_PICKUP,
        status__in=[Order.Status.READY_FOR_PICKUP, Order.Status.PICKUP_VERIFICATION, Order.Status.HANDED_OVER],
    ).select_related('pickup_verification').prefetch_related('invoices').order_by('-ready_for_pickup_at')[:24]

    return render(request, 'parcel/ops_pickup_verification.html', {
        'restaurant': restaurant,
        'matched_order': matched_order,
        'lookup_q': lookup_q,
        'ready_queue': ready_queue,
        'can_override': is_admin_or_manager(request.user) or request.user.is_superuser,
    })


@login_required
@role_required([User.Role.CASHIER, User.Role.ADMIN, User.Role.MANAGER])
def parcel_cashier_pos(request):
    """Unified Cashier POS entry point for walk-in parcel orders using the exact same parcel engine."""
    restaurant = _get_tenant_restaurant(request)
    if not restaurant:
        return redirect('dashboard:index')

    p_settings = ParcelSettings.get_for_restaurant(restaurant)
    menu_items = MenuItem.objects.filter(
        restaurant=restaurant,
        is_available=True,
        is_available_for_parcel=True,
    ).select_related('category').order_by('category__display_order', 'name')

    if request.method == 'POST':
        customer_name = request.POST.get('customer_name', '').strip()
        customer_phone = request.POST.get('customer_phone', '').strip()
        special_instructions = request.POST.get('special_instructions', '').strip()
        payment_method = request.POST.get('payment_method', 'CASH')
        mark_paid = request.POST.get('mark_paid') == 'on'
        discount_raw = Decimal(request.POST.get('discount_amount') or '0')
        if discount_raw > 0 and not getattr(request.user, 'can_manage_discounts', True):
            discount_raw = Decimal('0.00')
        idem_key = request.POST.get('idempotency_key', '').strip() or str(uuid.uuid4())

        pos_items = []
        for mi in menu_items:
            raw_qty = request.POST.get(f'qty_{mi.id}', '').strip()
            if raw_qty.isdigit() and int(raw_qty) > 0:
                pos_items.append({'menu_item_id': mi.id, 'quantity': int(raw_qty)})

        try:
            order, _ = create_parcel_order_transaction(
                restaurant=restaurant,
                parcel_settings=p_settings,
                customer_name=customer_name,
                customer_phone=customer_phone,
                payment_method=payment_method,
                idempotency_key=idem_key,
                pos_items=pos_items,
                special_instructions=special_instructions,
                qr_source='CASHIER_POS',
                actor=request.user,
                discount_amount=discount_raw,
                mark_counter_paid=mark_paid,
            )
            messages.success(request, f"Walk-in Parcel #{order.order_number} sent to Kitchen Queue!")
            return redirect('parcel:order_detail', order_id=order.id)
        except OrderTransitionError as exc:
            messages.error(request, exc.message)

    return render(request, 'parcel/ops_cashier_pos.html', {
        'restaurant': restaurant,
        'parcel_settings': p_settings,
        'menu_items': menu_items,
        'accepted_methods': p_settings.accepted_payment_methods or ['CASH', 'UPI', 'CREDIT_CARD', 'DEBIT_CARD'],
        'idempotency_key': str(uuid.uuid4()),
    })


@login_required
@require_POST
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.CASHIER, User.Role.PACKING])
def parcel_assign_delivery(request, order_id):
    rider_id = request.POST.get('delivery_person_id')
    try:
        order, assignment = assign_delivery_partner(order_id, rider_id, request.user)
        messages.success(
            request,
            f"Delivery Order #{order.order_number} assigned to {assignment.delivery_person.get_full_name() or assignment.delivery_person.username}.",
        )
    except OrderTransitionError as exc:
        messages.error(request, exc.message)
    return redirect('parcel:order_detail', order_id=order_id)


@login_required
@role_required([User.Role.DELIVERY, User.Role.ADMIN, User.Role.MANAGER])
def delivery_dashboard(request):
    restaurant = _get_tenant_restaurant(request)
    if not restaurant:
        return redirect('dashboard:index')

    base_qs = Order.objects.filter(
        restaurant=restaurant,
        order_type=Order.OrderType.DELIVERY,
    ).select_related('delivery_assignment__delivery_person', 'accepted_by').prefetch_related('items__menu_item', 'invoices')

    if request.user.role == User.Role.DELIVERY:
        assigned_qs = base_qs.filter(delivery_assignment__delivery_person=request.user)
    else:
        assigned_qs = base_qs

    active_deliveries = list(assigned_qs.filter(
        status__in=[
            Order.Status.READY_FOR_DELIVERY,
            Order.Status.ASSIGNED_TO_DELIVERY,
            Order.Status.OUT_FOR_DELIVERY,
            Order.Status.DELIVERY_FAILED,
        ]
    ).order_by('-created_at'))
    completed_deliveries = list(assigned_qs.filter(
        status__in=[Order.Status.DELIVERED, Order.Status.COMPLETED, Order.Status.RETURNED]
    ).order_by('-updated_at')[:20])

    return render(request, 'parcel/delivery_dashboard.html', {
        'restaurant': restaurant,
        'active_deliveries': active_deliveries,
        'completed_deliveries': completed_deliveries,
        'delivery_staff': User.objects.filter(restaurant=restaurant, role=User.Role.DELIVERY, is_active=True, is_suspended=False),
    })


@login_required
@require_POST
@role_required([User.Role.DELIVERY, User.Role.ADMIN, User.Role.MANAGER])
def delivery_update_status(request, order_id):
    to_status = request.POST.get('status', '').strip()
    otp_code = request.POST.get('otp_code', '').strip()
    reason = request.POST.get('reason', '').strip()
    proof_notes = request.POST.get('proof_notes', '').strip()
    try:
        order, _ = transition_delivery_status(
            order_id=order_id,
            to_status=to_status,
            actor=request.user,
            otp_code=otp_code,
            reason=reason,
            proof_notes=proof_notes,
        )
        messages.success(request, f"Delivery Order #{order.order_number} updated to {order.get_status_display()}.")
    except OrderTransitionError as exc:
        messages.error(request, exc.message)
    return redirect('parcel:delivery_dashboard')
