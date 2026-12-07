from datetime import timedelta
from decimal import Decimal

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Count, F, Q, Sum
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from accounts.decorators import role_required
from accounts.models import User
from accounts.tenant_utils import get_current_restaurant
from billing.models import Invoice, Payment
from menu.models import MenuItem, MenuItemCustomization
from orders.models import Order
from parcel.models import (
    PackagingItem,
    PackagingUsage,
    ParcelQRConfiguration,
    ParcelQRRevokedToken,
    ParcelQRScanLog,
    ParcelSettings,
    PickupSlot,
)
from parcel.services import (
    PARCEL_ACTIVE_STATUSES,
    generate_parcel_qr_pdf_bytes,
    generate_parcel_qr_png_bytes,
)


def _require_tenant_restaurant(request):
    return getattr(request, 'restaurant', None) or get_current_restaurant(request)


@login_required
@role_required([User.Role.ADMIN, User.Role.MANAGER])
def parcel_admin_dashboard(request):
    restaurant = _require_tenant_restaurant(request)
    if not restaurant:
        messages.error(request, "Select a restaurant tenant to access Parcel Management.")
        return redirect('dashboard:index')

    qr_cfg = ParcelQRConfiguration.get_or_create_for_restaurant(restaurant, user=request.user)
    p_settings = ParcelSettings.get_for_restaurant(restaurant)
    today = timezone.localdate()

    base_orders = Order.objects.filter(restaurant=restaurant, order_type=Order.OrderType.PARCEL_PICKUP)
    active_orders = list(base_orders.filter(status__in=PARCEL_ACTIVE_STATUSES).prefetch_related('items__menu_item'))

    metrics = {
        'active_total': len(active_orders),
        'kitchen_pending': sum(1 for o in active_orders if o.status in [Order.Status.ORDER_PLACED, Order.Status.CONFIRMED, Order.Status.RECEIVED_BY_KITCHEN, Order.Status.RECEIVED, Order.Status.ACCEPTED, Order.Status.PREPARING]),
        'ready_for_packing': sum(1 for o in active_orders if o.status in [Order.Status.READY_FOR_PACKING, Order.Status.PACKING]),
        'ready_for_pickup': sum(1 for o in active_orders if o.status in [Order.Status.PACKED, Order.Status.READY_FOR_PICKUP, Order.Status.PICKUP_VERIFICATION]),
        'completed_today': base_orders.filter(status__in=[Order.Status.HANDED_OVER, Order.Status.COMPLETED], created_at__date=today).count(),
        'delayed_orders': sum(1 for o in active_orders if o.is_delayed),
        'low_stock_packaging': PackagingItem.objects.filter(restaurant=restaurant, is_active=True, available_quantity__lte=F('minimum_stock')).count(),
        'capacity_limit': p_settings.max_concurrent_parcel_orders,
    }

    return render(request, 'parcel/admin_dashboard.html', {
        'restaurant': restaurant,
        'qr_cfg': qr_cfg,
        'parcel_settings': p_settings,
        'metrics': metrics,
        'recent_orders': base_orders.order_by('-created_at')[:12],
    })


@login_required
@role_required([User.Role.ADMIN, User.Role.MANAGER])
def parcel_qr_manage(request):
    restaurant = _require_tenant_restaurant(request)
    if not restaurant:
        return redirect('dashboard:index')

    qr_cfg = ParcelQRConfiguration.get_or_create_for_restaurant(restaurant, user=request.user)
    p_settings = ParcelSettings.get_for_restaurant(restaurant)

    if request.method == 'POST':
        action = request.POST.get('action', '').strip().lower()
        if action == 'activate':
            qr_cfg.is_active = True
            qr_cfg.save(update_fields=['is_active', 'updated_at'])
            messages.success(request, "Parcel QR ordering activated.")
        elif action == 'deactivate':
            qr_cfg.is_active = False
            qr_cfg.save(update_fields=['is_active', 'updated_at'])
            messages.warning(request, "Parcel QR ordering deactivated. Customers scanning this QR will see a paused message.")
        elif action == 'regenerate':
            qr_cfg.regenerate_token(actor=request.user)
            messages.success(request, "New Parcel QR token generated. Previous QR token has been permanently revoked.")
        return redirect('parcel:qr_manage')

    scheme = 'https' if request.is_secure() else 'http'
    host_origin = f"{scheme}://{request.get_host()}"
    public_url = qr_cfg.get_public_url(host=host_origin)

    total_qr_orders = Order.objects.filter(
        restaurant=restaurant,
        order_type=Order.OrderType.PARCEL_PICKUP,
        qr_source='PARCEL_QR',
    ).count()
    recent_scans = ParcelQRScanLog.objects.filter(qr_config=qr_cfg)[:10]
    revoked_count = ParcelQRRevokedToken.objects.filter(restaurant=restaurant).count()

    return render(request, 'parcel/admin_qr_manage.html', {
        'restaurant': restaurant,
        'qr_cfg': qr_cfg,
        'parcel_settings': p_settings,
        'public_url': public_url,
        'total_qr_orders': total_qr_orders,
        'recent_scans': recent_scans,
        'revoked_count': revoked_count,
    })


@login_required
@role_required([User.Role.ADMIN, User.Role.MANAGER])
def parcel_qr_preview_png(request):
    restaurant = _require_tenant_restaurant(request)
    if not restaurant:
        return HttpResponse(status=404)
    qr_cfg = ParcelQRConfiguration.get_or_create_for_restaurant(restaurant, user=request.user)
    scheme = 'https' if request.is_secure() else 'http'
    png_bytes = generate_parcel_qr_png_bytes(qr_cfg, host=f"{scheme}://{request.get_host()}")
    return HttpResponse(png_bytes, content_type='image/png')


@login_required
@role_required([User.Role.ADMIN, User.Role.MANAGER])
def parcel_qr_download_png(request):
    restaurant = _require_tenant_restaurant(request)
    if not restaurant:
        return HttpResponse(status=404)
    qr_cfg = ParcelQRConfiguration.get_or_create_for_restaurant(restaurant, user=request.user)
    scheme = 'https' if request.is_secure() else 'http'
    png_bytes = generate_parcel_qr_png_bytes(qr_cfg, host=f"{scheme}://{request.get_host()}")
    resp = HttpResponse(png_bytes, content_type='image/png')
    resp['Content-Disposition'] = f'attachment; filename="parcel_qr_{restaurant.code or restaurant.id}.png"'
    return resp


@login_required
@role_required([User.Role.ADMIN, User.Role.MANAGER])
def parcel_qr_download_pdf(request):
    restaurant = _require_tenant_restaurant(request)
    if not restaurant:
        return HttpResponse(status=404)
    qr_cfg = ParcelQRConfiguration.get_or_create_for_restaurant(restaurant, user=request.user)
    scheme = 'https' if request.is_secure() else 'http'
    pdf_bytes = generate_parcel_qr_pdf_bytes(qr_cfg, host=f"{scheme}://{request.get_host()}")
    resp = HttpResponse(pdf_bytes, content_type='application/pdf')
    resp['Content-Disposition'] = f'attachment; filename="parcel_qr_stand_{restaurant.code or restaurant.id}.pdf"'
    return resp


@login_required
@role_required([User.Role.ADMIN, User.Role.MANAGER])
def parcel_settings_view(request):
    restaurant = _require_tenant_restaurant(request)
    if not restaurant:
        return redirect('dashboard:index')

    p_settings = ParcelSettings.get_for_restaurant(restaurant)
    if request.method == 'POST':
        action = request.POST.get('action', 'save_settings')
        if action == 'save_settings':
            p_settings.is_parcel_enabled = request.POST.get('is_parcel_enabled') == 'on'
            p_settings.is_parcel_qr_enabled = request.POST.get('is_parcel_qr_enabled') == 'on'
            p_settings.enforce_operating_hours = request.POST.get('enforce_operating_hours') == 'on'
            if request.POST.get('opening_time'):
                p_settings.opening_time = request.POST.get('opening_time')
            if request.POST.get('closing_time'):
                p_settings.closing_time = request.POST.get('closing_time')
            p_settings.min_order_amount = Decimal(request.POST.get('min_order_amount') or '0')
            p_settings.max_order_amount = Decimal(request.POST.get('max_order_amount') or '50000')
            p_settings.prep_buffer_minutes = max(0, int(request.POST.get('prep_buffer_minutes') or 5))
            p_settings.max_concurrent_parcel_orders = max(1, int(request.POST.get('max_concurrent_parcel_orders') or 40))
            p_settings.packaging_charge_mode = request.POST.get('packaging_charge_mode', p_settings.packaging_charge_mode)
            p_settings.packaging_fee = Decimal(request.POST.get('packaging_fee') or '0')
            p_settings.pickup_instructions = request.POST.get('pickup_instructions', '').strip()
            p_settings.pickup_code_expiry_minutes = max(15, int(request.POST.get('pickup_code_expiry_minutes') or 180))
            p_settings.enable_scheduled_pickup = request.POST.get('enable_scheduled_pickup') == 'on'
            p_settings.pickup_slot_duration_minutes = max(10, int(request.POST.get('pickup_slot_duration_minutes') or 30))
            p_settings.max_orders_per_slot = max(1, int(request.POST.get('max_orders_per_slot') or 10))
            p_settings.allow_cancel_before_accept = request.POST.get('allow_cancel_before_accept') == 'on'
            p_settings.allow_cancel_during_prep = request.POST.get('allow_cancel_during_prep') == 'on'
            p_settings.allow_cancel_before_packing = request.POST.get('allow_cancel_before_packing') == 'on'
            p_settings.allow_cancel_after_packing = request.POST.get('allow_cancel_after_packing') == 'on'
            p_settings.allow_cancel_ready_pickup = request.POST.get('allow_cancel_ready_pickup') == 'on'
            methods = request.POST.getlist('accepted_payment_methods')
            p_settings.accepted_payment_methods = methods or ['CASH']
            p_settings.save()
            messages.success(request, "Parcel Settings saved.")
        elif action == 'toggle_parcel_item':
            mi = get_object_or_404(MenuItem, id=request.POST.get('menu_item_id'), restaurant=restaurant)
            mi.is_available_for_parcel = not mi.is_available_for_parcel
            mi.save(update_fields=['is_available_for_parcel', 'updated_at'])
            messages.success(request, f"{mi.name} parcel availability set to {'Enabled' if mi.is_available_for_parcel else 'Disabled'}.")
        elif action == 'add_customization':
            mi = get_object_or_404(MenuItem, id=request.POST.get('menu_item_id'), restaurant=restaurant)
            MenuItemCustomization.objects.create(
                restaurant=restaurant,
                menu_item=mi,
                option_type=request.POST.get('option_type', MenuItemCustomization.OptionType.ADDON),
                name=request.POST.get('name', '').strip()[:80],
                price_delta=Decimal(request.POST.get('price_delta') or '0'),
            )
            messages.success(request, f"Added option for {mi.name}.")
        elif action == 'create_slot':
            PickupSlot.objects.create(
                restaurant=restaurant,
                slot_date=request.POST.get('slot_date'),
                start_time=request.POST.get('start_time'),
                end_time=request.POST.get('end_time'),
                max_orders=max(1, int(request.POST.get('max_orders') or p_settings.max_orders_per_slot)),
            )
            messages.success(request, "Scheduled pickup slot created.")
        return redirect('parcel:settings')

    menu_items = MenuItem.objects.filter(restaurant=restaurant).select_related('category').prefetch_related('customizations')
    slots = PickupSlot.objects.filter(restaurant=restaurant, slot_date__gte=timezone.localdate()).order_by('slot_date', 'start_time')
    return render(request, 'parcel/admin_settings.html', {
        'restaurant': restaurant,
        'parcel_settings': p_settings,
        'menu_items': menu_items,
        'slots': slots,
        'all_payment_methods': ['CASH', 'UPI', 'CREDIT_CARD', 'DEBIT_CARD', 'ONLINE'],
    })


@login_required
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.KITCHEN, User.Role.CHEF, User.Role.CASHIER])
def parcel_packaging_inventory(request):
    restaurant = _require_tenant_restaurant(request)
    if not restaurant:
        return redirect('dashboard:index')

    if request.method == 'POST':
        action = request.POST.get('action', '')
        if action == 'create' and request.user.role in [User.Role.ADMIN, User.Role.MANAGER]:
            PackagingItem.objects.create(
                restaurant=restaurant,
                name=request.POST.get('name', '').strip(),
                sku=request.POST.get('sku', '').strip().upper(),
                unit=request.POST.get('unit', PackagingItem.Unit.PCS),
                available_quantity=max(0, int(request.POST.get('available_quantity') or 0)),
                minimum_stock=max(0, int(request.POST.get('minimum_stock') or 20)),
                purchase_cost=Decimal(request.POST.get('purchase_cost') or '0'),
                customer_charge=Decimal(request.POST.get('customer_charge') or '0'),
            )
            messages.success(request, "Packaging inventory item added.")
        elif action == 'restock':
            item = get_object_or_404(PackagingItem, id=request.POST.get('item_id'), restaurant=restaurant)
            add_qty = max(1, int(request.POST.get('add_quantity') or 1))
            PackagingItem.objects.filter(pk=item.pk).update(available_quantity=F('available_quantity') + add_qty)
            messages.success(request, f"Restocked +{add_qty} {item.unit} for {item.name}.")
        elif action == 'toggle_active' and request.user.role in [User.Role.ADMIN, User.Role.MANAGER]:
            item = get_object_or_404(PackagingItem, id=request.POST.get('item_id'), restaurant=restaurant)
            item.is_active = not item.is_active
            item.save(update_fields=['is_active', 'updated_at'])
        return redirect('parcel:packaging_inventory')

    items = PackagingItem.objects.filter(restaurant=restaurant).order_by('name')
    low_stock_items = [i for i in items if i.is_active and i.is_low_stock]
    recent_usages = PackagingUsage.objects.filter(restaurant=restaurant).select_related('order', 'packaging_item', 'recorded_by')[:25]

    return render(request, 'parcel/packaging_inventory.html', {
        'restaurant': restaurant,
        'items': items,
        'low_stock_items': low_stock_items,
        'recent_usages': recent_usages,
        'units': PackagingItem.Unit.choices,
    })


@login_required
@role_required([User.Role.ADMIN, User.Role.MANAGER])
def parcel_reports(request):
    restaurant = _require_tenant_restaurant(request)
    if not restaurant:
        return redirect('dashboard:index')

    period = request.GET.get('period', 'today')
    status_filter = request.GET.get('status', '')
    method_filter = request.GET.get('payment_method', '')
    employee_filter = request.GET.get('employee', '')
    start_str = request.GET.get('start_date', '')
    end_str = request.GET.get('end_date', '')

    today = timezone.localdate()
    qs = Order.objects.filter(restaurant=restaurant, order_type=Order.OrderType.PARCEL_PICKUP)

    if period == 'today':
        qs = qs.filter(created_at__date=today)
    elif period == 'yesterday':
        qs = qs.filter(created_at__date=today - timedelta(days=1))
    elif period == 'week':
        qs = qs.filter(created_at__date__gte=today - timedelta(days=7))
    elif period == 'month':
        qs = qs.filter(created_at__date__gte=today - timedelta(days=30))
    elif period == 'custom' and start_str and end_str:
        qs = qs.filter(created_at__date__gte=start_str, created_at__date__lte=end_str)

    if status_filter:
        qs = qs.filter(status=status_filter)
    if employee_filter.isdigit():
        qs = qs.filter(
            Q(accepted_by_id=int(employee_filter))
            | Q(packing_session__packed_by_id=int(employee_filter))
            | Q(pickup_verification__handed_over_by_id=int(employee_filter))
        ).distinct()

    orders_list = list(qs.select_related('accepted_by', 'packing_session__packed_by', 'pickup_verification__handed_over_by'))
    order_ids = [o.id for o in orders_list]

    payments_qs = Payment.objects.filter(restaurant=restaurant, invoice__order_id__in=order_ids, status=Payment.Status.COMPLETED)
    if method_filter:
        payments_qs = payments_qs.filter(payment_method=method_filter)

    completed_orders = [o for o in orders_list if o.status in [Order.Status.COMPLETED, Order.Status.HANDED_OVER]]
    cancelled_orders = [o for o in orders_list if o.status == Order.Status.CANCELLED]
    rejected_orders = [o for o in orders_list if o.status == Order.Status.REJECTED]
    pending_orders = [o for o in orders_list if o.status in PARCEL_ACTIVE_STATUSES]

    prep_mins = [
        max(0, (o.ready_for_packing_at - (o.cooking_started_at or o.created_at)).total_seconds() / 60)
        for o in orders_list if o.ready_for_packing_at
    ]
    pack_mins = [
        max(0, (o.packed_at - (o.packing_started_at or o.ready_for_packing_at)).total_seconds() / 60)
        for o in orders_list if o.packed_at and (o.packing_started_at or o.ready_for_packing_at)
    ]
    pickup_wait_mins = [
        max(0, (o.handed_over_at - o.ready_for_pickup_at).total_seconds() / 60)
        for o in orders_list if o.handed_over_at and o.ready_for_pickup_at
    ]

    pkg_usages = PackagingUsage.objects.filter(order_id__in=order_ids, restored_at__isnull=True)
    pkg_cost = sum(u.unit_cost_snapshot * u.quantity_used for u in pkg_usages)
    pkg_rev = sum(o.packaging_charge_amount for o in orders_list if o.status not in [Order.Status.CANCELLED, Order.Status.REJECTED])

    sales_by_method = {
        'total_sales': payments_qs.aggregate(t=Sum('amount'))['t'] or Decimal('0.00'),
        'cash_sales': payments_qs.filter(payment_method='CASH').aggregate(t=Sum('amount'))['t'] or Decimal('0.00'),
        'upi_sales': payments_qs.filter(payment_method='UPI').aggregate(t=Sum('amount'))['t'] or Decimal('0.00'),
        'online_sales': payments_qs.filter(payment_method__in=['ONLINE', 'CREDIT_CARD', 'DEBIT_CARD']).aggregate(t=Sum('amount'))['t'] or Decimal('0.00'),
    }

    report = {
        'total_orders': len(orders_list),
        'completed_orders': len(completed_orders),
        'cancelled_orders': len(cancelled_orders),
        'rejected_orders': len(rejected_orders),
        'pending_orders': len(pending_orders),
        'delayed_orders': sum(1 for o in orders_list if o.is_delayed),
        'packaging_revenue': pkg_rev,
        'packaging_cost': pkg_cost,
        'avg_prep_minutes': round(sum(prep_mins) / len(prep_mins), 1) if prep_mins else 0,
        'avg_pack_minutes': round(sum(pack_mins) / len(pack_mins), 1) if pack_mins else 0,
        'avg_pickup_wait_minutes': round(sum(pickup_wait_mins) / len(pickup_wait_mins), 1) if pickup_wait_mins else 0,
        **sales_by_method,
    }

    employees = User.objects.filter(restaurant=restaurant, role__in=[User.Role.CHEF, User.Role.KITCHEN, User.Role.CASHIER, User.Role.MANAGER, User.Role.ADMIN])
    return render(request, 'parcel/admin_reports.html', {
        'restaurant': restaurant,
        'report': report,
        'orders': orders_list[:50],
        'period': period,
        'status_filter': status_filter,
        'method_filter': method_filter,
        'employee_filter': employee_filter,
        'start_date': start_str,
        'end_date': end_str,
        'employees': employees,
        'order_statuses': Order.Status.choices,
    })
