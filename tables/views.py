import json
import datetime
from decimal import Decimal
from django.conf import settings
from django.shortcuts import render, redirect, get_object_or_404
from django.http import JsonResponse, HttpResponse, Http404
from django.contrib.auth.decorators import login_required
from django.views.decorators.http import require_POST, require_http_methods
from django.contrib import messages
from django.utils import timezone
from django.db import transaction
from django.db.models import Q, Sum
from django.core.paginator import Paginator
from accounts.models import User, Restaurant
from accounts.decorators import role_required
from menu.models import Category, MenuItem, FoodCombo, FoodComboItem
from orders.models import Order, OrderItem, OrderStatusHistory, OrderCancellationLog, ServingTask
from billing.models import Invoice, Payment, BillRequest
from .models import (
    DiningTable, Reservation, CustomerSession, SessionCart, SessionCartItem,
    RestaurantSeat, SessionSeatAllocation, SeatAuditLog, GroupMember,
    TableQRRevokedToken, TableAuthorization, TableQRSecurityLog,
    TableTransferLog, TableCombination,
    get_lan_ip, build_table_qr_url
)
from .consumers import broadcast_group_cart_update
from superadmin.models import RestaurantConfig
from .forms import DiningTableForm, ReservationForm
from accounts.tenant_utils import (
    get_current_restaurant,
    is_impersonating_restaurant,
    get_tenant_object_or_404,
    filter_by_tenant,
)
from .services import (
    get_dining_table_or_404,
    get_client_ip,
    haversine_distance_meters,
    log_qr_security_event,
    verify_table_authorization,
    create_table_authorization,
    transfer_session_to_table,
    create_table_combination,
    dissolve_table_combination,
    broadcast_table_occupancy_event,
    LocationVerificationService,
)


def _resolve_table_with_revocation(request, table_number, is_active=True):
    """Wraps get_dining_table_or_404 and renders a branded 410 Gone page if a revoked token was scanned."""
    try:
        table = get_dining_table_or_404(request, table_number, is_active=is_active)
        return table, None
    except Http404:
        revoked = getattr(request, '_revoked_qr_token', None)
        if revoked:
            resp = render(
                request,
                'tables/qr_revoked.html',
                {
                    'revoked': revoked,
                    'table_number': table_number,
                    'restaurant': revoked.restaurant or (revoked.table.restaurant if revoked.table else None),
                },
                status=410,
            )
            return None, resp
        raise


# ============================================================================
# TABLE MANAGEMENT & FLOOR PLAN (ADMIN / MANAGER / STAFF)
# ============================================================================

@login_required
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.CASHIER, User.Role.WAITER])
def floor_plan(request):
    restaurant = getattr(request, 'restaurant', None) or get_current_restaurant(request)
    is_impersonating = getattr(request, 'is_impersonating', False) or is_impersonating_restaurant(request)

    location_filter = request.GET.get('location', '').strip()
    status_filter = request.GET.get('status', 'all').strip().lower()
    area_filter = request.GET.get('area', '').strip()
    search_query = request.GET.get('q', '').strip()

    all_tables_qs = DiningTable.objects.all().prefetch_related(
        'seats',
        'sessions__orders__items',
        'sessions__invoices__payments',
        'combinations',
    ).order_by('table_number')

    if restaurant:
        all_tables_qs = all_tables_qs.filter(restaurant=restaurant)
    elif not request.user.is_superuser or is_impersonating:
        all_tables_qs = all_tables_qs.none()

    all_tables = list(all_tables_qs)
    for t in all_tables:
        if t.is_active:
            t.sync_status()
        active_sess = [s for s in t.sessions.all() if s.status == CustomerSession.Status.ACTIVE]
        t.active_group_count = len(active_sess)
        t.active_order_count = sum(
            1
            for s in active_sess
            for o in s.orders.all()
            if o.status not in [Order.Status.COMPLETED, Order.Status.CANCELLED, Order.Status.REJECTED]
        )

    active_tables_list = [t for t in all_tables if t.is_active]
    total_tables = len(all_tables)
    available_tables = sum(1 for t in active_tables_list if t.status == DiningTable.Status.AVAILABLE)
    occupied_tables = sum(1 for t in active_tables_list if t.status == DiningTable.Status.OCCUPIED)
    partially_occupied = sum(1 for t in active_tables_list if t.status == DiningTable.Status.PARTIALLY_OCCUPIED)
    inactive_tables = sum(1 for t in all_tables if not t.is_active)
    bill_requested_tables = sum(1 for t in active_tables_list if t.status == DiningTable.Status.BILL_REQUESTED)
    reserved_tables = sum(1 for t in active_tables_list if t.status == DiningTable.Status.RESERVED)
    cleaning_tables = sum(1 for t in active_tables_list if t.status == DiningTable.Status.CLEANING)

    total_seats = sum(t.capacity for t in active_tables_list)
    occupied_seats = sum(t.occupied_seats_count for t in active_tables_list)
    available_seats = max(0, total_seats - occupied_seats)

    filtered_tables = all_tables
    if status_filter == 'available':
        filtered_tables = [t for t in filtered_tables if t.is_active and t.status == DiningTable.Status.AVAILABLE]
    elif status_filter == 'partially_occupied':
        filtered_tables = [t for t in filtered_tables if t.is_active and t.status == DiningTable.Status.PARTIALLY_OCCUPIED]
    elif status_filter == 'full':
        filtered_tables = [t for t in filtered_tables if t.is_active and t.status == DiningTable.Status.OCCUPIED]
    elif status_filter == 'inactive':
        filtered_tables = [t for t in filtered_tables if not t.is_active]

    if location_filter:
        filtered_tables = [t for t in filtered_tables if t.location == location_filter]
    if area_filter:
        filtered_tables = [t for t in filtered_tables if (t.dining_area or '').lower() == area_filter.lower()]
    if search_query:
        q_low = search_query.lower()
        filtered_tables = [
            t for t in filtered_tables
            if q_low in (t.table_number or '').lower()
            or q_low in (t.table_name or '').lower()
            or q_low in (t.dining_area or '').lower()
        ]

    dining_areas = sorted({(t.dining_area or 'Main Dining').strip() for t in all_tables if (t.dining_area or '').strip()})

    if restaurant:
        active_sessions_count = CustomerSession.objects.filter(
            restaurant=restaurant,
            status=CustomerSession.Status.ACTIVE,
        ).count()
        active_orders_count = Order.objects.filter(
            restaurant=restaurant,
            order_type=Order.OrderType.DINE_IN,
        ).exclude(status__in=[Order.Status.COMPLETED, Order.Status.CANCELLED, Order.Status.REJECTED]).count()
        active_combinations = TableCombination.objects.filter(restaurant=restaurant, is_active=True).prefetch_related('tables')
    elif request.user.is_superuser and not is_impersonating:
        active_sessions_count = CustomerSession.objects.filter(status=CustomerSession.Status.ACTIVE).count()
        active_orders_count = Order.objects.filter(
            order_type=Order.OrderType.DINE_IN
        ).exclude(status__in=[Order.Status.COMPLETED, Order.Status.CANCELLED, Order.Status.REJECTED]).count()
        active_combinations = TableCombination.objects.filter(is_active=True).prefetch_related('tables')
    else:
        active_sessions_count = 0
        active_orders_count = 0
        active_combinations = TableCombination.objects.none()

    context = {
        'tables': filtered_tables,
        'locations': DiningTable.Location.choices,
        'selected_location': location_filter,
        'status_filter': status_filter,
        'area_filter': area_filter,
        'search_query': search_query,
        'dining_areas': dining_areas,
        'total_tables': total_tables,
        'available_tables': available_tables,
        'occupied_tables': occupied_tables,
        'partially_occupied': partially_occupied,
        'inactive_tables': inactive_tables,
        'bill_requested_tables': bill_requested_tables,
        'reserved_tables': reserved_tables,
        'cleaning_tables': cleaning_tables,
        'total_seats': total_seats,
        'occupied_seats': occupied_seats,
        'available_seats': available_seats,
        'active_sessions_count': active_sessions_count,
        'active_orders_count': active_orders_count,
        'active_combinations': active_combinations,
        'restaurant': restaurant,
    }
    return render(request, 'tables/floor_plan.html', context)


@login_required
@require_POST
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.CASHIER, User.Role.WAITER])
def table_update_status(request, table_id):
    table = get_tenant_object_or_404(DiningTable, request, id=table_id)
    if request.method == 'POST':
        new_status = request.POST.get('status')
        if new_status in dict(DiningTable.Status.choices):
            if new_status == DiningTable.Status.AVAILABLE:
                table.release_and_set_available(performed_by=request.user)
            elif new_status == DiningTable.Status.OCCUPIED:
                table.set_occupied(performed_by=request.user)
            elif new_status == DiningTable.Status.CLEANING:
                table.release_and_set_available(performed_by=request.user)
                table.status = DiningTable.Status.CLEANING
                table.save(update_fields=['status'])
            else:
                table.status = new_status
                table.save(update_fields=['status'])
            messages.success(request, f"Table {table.table_number} status updated to {table.get_status_display()}. All seats set to {table.get_status_display()}.")
    return redirect(request.META.get('HTTP_REFERER', 'tables:floor_plan'))


@login_required
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.CASHIER])
def table_create(request):
    restaurant = getattr(request, 'restaurant', None) or get_current_restaurant(request)
    if request.method == 'POST':
        form = DiningTableForm(request.POST, restaurant=restaurant)
        if form.is_valid():
            table = form.save()
            messages.success(request, f"Table {table.table_number} created successfully.")
            return redirect('tables:floor_plan')
    else:
        form = DiningTableForm(restaurant=restaurant)

    return render(request, 'tables/table_form.html', {'form': form, 'title': 'Add Dining Table'})


@login_required
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.CASHIER])
def table_edit(request, table_id):
    restaurant = getattr(request, 'restaurant', None) or get_current_restaurant(request)
    table = get_tenant_object_or_404(DiningTable, request, id=table_id)
    if request.method == 'POST':
        form = DiningTableForm(request.POST, instance=table, restaurant=restaurant)
        if form.is_valid():
            form.save()
            messages.success(request, f"Table {table.table_number} updated successfully.")
            return redirect('tables:floor_plan')
    else:
        form = DiningTableForm(instance=table, restaurant=restaurant)

    return render(request, 'tables/table_form.html', {'form': form, 'table': table, 'title': f'Edit Table {table.table_number}'})


@login_required
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.CASHIER])
def table_delete(request, table_id):
    table = get_tenant_object_or_404(DiningTable, request, id=table_id)
    if request.method == 'POST':
        table_num = table.table_number
        has_active_sessions = table.sessions.filter(status=CustomerSession.Status.ACTIVE).exists()
        has_active_orders = table.orders.filter(
            status__in=['PENDING', 'ACCEPTED', 'PREPARING', 'READY', 'SERVED']
        ).exists()

        if has_active_sessions or has_active_orders or table.status == DiningTable.Status.OCCUPIED:
            messages.error(
                request,
                f"Cannot delete Table {table_num} because it currently has active guests or orders in progress. Please complete or release the table first."
            )
            return redirect('tables:floor_plan')

        table.delete()
        messages.success(request, f"Table {table_num} has been deleted successfully.")
    return redirect('tables:floor_plan')


@login_required
@require_POST
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.CASHIER])
def table_regenerate_qr(request, table_id):
    table = get_tenant_object_or_404(DiningTable, request, id=table_id)
    table.regenerate_qr_token(performed_by=request.user, reason="Manual QR rotation by staff")
    messages.success(request, f"New QR code and security token generated for Table {table.table_number}. Previous QR code revoked.")
    return redirect(request.META.get('HTTP_REFERER', 'tables:floor_plan'))


@login_required
@require_POST
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.CASHIER])
def table_toggle_qr(request, table_id):
    table = get_tenant_object_or_404(DiningTable, request, id=table_id)
    table.is_qr_active = not table.is_qr_active
    table.save(update_fields=['is_qr_active'])
    state_label = "activated" if table.is_qr_active else "deactivated"
    messages.success(request, f"QR code for Table {table.table_number} has been {state_label}.")
    broadcast_table_occupancy_event(table.restaurant_id, table=table, event_type='qr_status_changed')
    return redirect(request.META.get('HTTP_REFERER', 'tables:floor_plan'))


@login_required
@require_POST
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.CASHIER])
def table_revoke_qr(request, table_id):
    table = get_tenant_object_or_404(DiningTable, request, id=table_id)
    reason = request.POST.get('reason', 'QR Revoked by staff').strip()
    table.revoke_qr_token(performed_by=request.user, reason=reason, deactivate=True)
    messages.warning(request, f"QR token for Table {table.table_number} revoked and QR scanning disabled until reactivated/regenerated.")
    broadcast_table_occupancy_event(table.restaurant_id, table=table, event_type='qr_revoked')
    return redirect(request.META.get('HTTP_REFERER', 'tables:floor_plan'))


@login_required
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.CASHIER])
def table_qr_download(request, table_id):
    import io
    import qrcode
    table = get_tenant_object_or_404(DiningTable, request, id=table_id)
    config = RestaurantConfig.get_config(table.restaurant)
    host = (config.qr_domain or '').strip() or request.get_host()
    url = build_table_qr_url(table, host=host)
    qr = qrcode.QRCode(version=1, error_correction=qrcode.constants.ERROR_CORRECT_M, box_size=12, border=3)
    qr.add_data(url)
    qr.make(fit=True)
    img = qr.make_image(fill_color="#1a1a1a", back_color="#ffffff")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    resp = HttpResponse(buf.getvalue(), content_type="image/png")
    resp['Content-Disposition'] = f'attachment; filename="table_{table.table_number}_qr.png"'
    return resp


@login_required
@require_POST
@role_required([User.Role.ADMIN, User.Role.MANAGER])
def table_qr_bulk_generate(request):
    tables_qs = filter_by_tenant(DiningTable.objects.filter(is_active=True), request)
    count = 0
    for t in tables_qs:
        t.is_qr_active = True
        t.save(update_fields=['is_qr_active'])
        t.generate_and_save_qr(host=request.get_host())
        count += 1
    messages.success(request, f"Generated QR codes for {count} active table(s).")
    return redirect('tables:table_qr_print_all')


@login_required
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.CASHIER, User.Role.WAITER])
def table_detail(request, table_id):
    table = get_tenant_object_or_404(DiningTable, request, id=table_id)
    if table.is_active:
        table.sync_status()
    seats = table.seats.filter(is_active=True).order_by('seat_number')
    active_sessions = table.sessions.filter(
        status__in=[CustomerSession.Status.ACTIVE, CustomerSession.Status.BILL_REQUESTED]
    ).prefetch_related('members', 'orders', 'seat_allocations__seat')
    recent_sessions = table.sessions.exclude(
        status__in=[CustomerSession.Status.ACTIVE, CustomerSession.Status.BILL_REQUESTED]
    ).order_by('-closed_at', '-created_at')[:15]
    transfer_logs = TableTransferLog.objects.filter(
        Q(from_table=table) | Q(to_table=table)
    ).select_related('session', 'from_table', 'to_table', 'transferred_by')[:20]
    seat_logs = SeatAuditLog.objects.filter(seat__table=table).select_related('seat', 'performed_by', 'session')[:25]
    target_tables = DiningTable.objects.filter(
        restaurant=table.restaurant,
        is_active=True,
    ).exclude(id=table.id).order_by('table_number')

    return render(request, 'tables/table_detail.html', {
        'table': table,
        'seats': seats,
        'active_sessions': active_sessions,
        'recent_sessions': recent_sessions,
        'transfer_logs': transfer_logs,
        'seat_logs': seat_logs,
        'target_tables': target_tables,
    })


@login_required
@require_POST
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.CASHIER, User.Role.WAITER])
def table_transfer_view(request, table_id):
    source_table = get_tenant_object_or_404(DiningTable, request, id=table_id)
    session_id = request.POST.get('session_id')
    target_table_id = request.POST.get('target_table_id')
    reason = request.POST.get('reason', '').strip()

    try:
        sess = get_tenant_object_or_404(CustomerSession, request, id=session_id, table=source_table)
        target_table = get_tenant_object_or_404(DiningTable, request, id=target_table_id)
        transfer_session_to_table(sess.id, target_table.id, request.user, reason=reason)
        messages.success(
            request,
            f"Transferred {sess.session_name} from Table {source_table.table_number} to Table {target_table.table_number}."
        )
    except (ValueError, PermissionError) as exc:
        messages.error(request, str(exc))
    return redirect('tables:table_detail', table_id=source_table.id)


@login_required
@role_required([User.Role.ADMIN, User.Role.MANAGER])
def table_combinations_view(request):
    restaurant = getattr(request, 'restaurant', None) or get_current_restaurant(request)
    if request.method == 'POST':
        name = request.POST.get('name', '').strip()
        table_ids = request.POST.getlist('table_ids')
        notes = request.POST.get('notes', '').strip()
        try:
            combo = create_table_combination(restaurant, name, table_ids, request.user, notes=notes)
            messages.success(request, f"Created table combination '{combo.name}' ({combo.combined_capacity} total seats).")
        except ValueError as exc:
            messages.error(request, str(exc))
        return redirect('tables:table_combinations')

    active_combos = filter_by_tenant(
        TableCombination.objects.filter(is_active=True).prefetch_related('tables'),
        request,
    )
    past_combos = filter_by_tenant(
        TableCombination.objects.filter(is_active=False).prefetch_related('tables'),
        request,
    )[:20]
    available_tables = filter_by_tenant(
        DiningTable.objects.filter(is_active=True).order_by('table_number'),
        request,
    )
    return render(request, 'tables/table_combinations.html', {
        'active_combos': active_combos,
        'past_combos': past_combos,
        'available_tables': available_tables,
    })


@login_required
@require_POST
@role_required([User.Role.ADMIN, User.Role.MANAGER])
def table_combination_dissolve(request, combo_id):
    restaurant = getattr(request, 'restaurant', None) or get_current_restaurant(request)
    try:
        combo = dissolve_table_combination(combo_id, restaurant, request.user)
        messages.success(request, f"Split table combination '{combo.name}'.")
    except (ValueError, TableCombination.DoesNotExist) as exc:
        messages.error(request, str(exc))
    return redirect('tables:table_combinations')


@login_required
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.CASHIER, User.Role.WAITER])
def table_occupancy_history(request):
    restaurant = getattr(request, 'restaurant', None) or get_current_restaurant(request)
    transfer_logs = filter_by_tenant(
        TableTransferLog.objects.select_related('session', 'from_table', 'to_table', 'transferred_by'),
        request,
    )[:100]
    closed_sessions = filter_by_tenant(
        CustomerSession.objects.filter(
            status__in=[CustomerSession.Status.COMPLETED, CustomerSession.Status.CANCELLED]
        ).select_related('table').order_by('-closed_at', '-created_at'),
        request,
    )[:100]
    seat_logs_qs = SeatAuditLog.objects.select_related('seat__table', 'performed_by', 'session').order_by('-timestamp')
    if restaurant:
        seat_logs_qs = seat_logs_qs.filter(seat__table__restaurant=restaurant)
    elif not request.user.is_superuser:
        seat_logs_qs = seat_logs_qs.none()

    return render(request, 'tables/occupancy_history.html', {
        'transfer_logs': transfer_logs,
        'closed_sessions': closed_sessions,
        'seat_logs': seat_logs_qs[:100],
    })


@login_required
@require_POST
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.CASHIER, User.Role.WAITER])
def table_release(request, table_id):
    table = get_tenant_object_or_404(DiningTable, request, id=table_id)
    table.release_and_set_available(performed_by=request.user)
    messages.success(request, f"Table {table.table_number} and all its seats are now released and Available.")
    return redirect(request.META.get('HTTP_REFERER', 'tables:floor_plan'))


# ============================================================================
# SEAT-BASED OCCUPANCY MANAGEMENT & AUDIT DASHBOARD
# ============================================================================

@login_required
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.CASHIER, User.Role.WAITER])
def seat_management(request):
    location_filter = request.GET.get('location')
    status_filter = request.GET.get('status')
    table_filter = request.GET.get('table')

    tables_qs = DiningTable.objects.filter(is_active=True).prefetch_related(
        'seats',
        'seats__allocations__session__invoices',
        'seats__allocations__session__orders',
        'sessions'
    ).order_by('table_number')
    tables_qs = filter_by_tenant(tables_qs, request)

    if location_filter:
        tables_qs = tables_qs.filter(location=location_filter)
    if table_filter:
        tables_qs = tables_qs.filter(id=table_filter)

    # Ensure all tables have physical seats initialized
    for t in tables_qs:
        t.sync_seats()

    all_seats = filter_by_tenant(
        RestaurantSeat.objects.filter(is_active=True, table__is_active=True),
        request,
        restaurant_field='table__restaurant'
    )
    total_tables_count = tables_qs.count()
    total_capacity = all_seats.count()
    occupied_seats_count = all_seats.filter(status=RestaurantSeat.Status.OCCUPIED).count()
    available_seats_count = all_seats.filter(status=RestaurantSeat.Status.AVAILABLE).count()
    cleaning_seats_count = all_seats.filter(status=RestaurantSeat.Status.CLEANING).count()
    reserved_seats_count = all_seats.filter(status=RestaurantSeat.Status.RESERVED).count()
    disabled_seats_count = all_seats.filter(status=RestaurantSeat.Status.DISABLED).count()

    tables_data = []
    for table in tables_qs:
        table_seats = table.seats.filter(is_active=True).order_by('seat_number')
        if status_filter:
            matching_seats = [s for s in table_seats if s.status == status_filter]
        else:
            matching_seats = list(table_seats)

        tables_data.append({
            'table': table,
            'seats': table_seats,
            'matching_seats': matching_seats,
            'occupied_count': table.occupied_seats_count,
            'available_count': table.available_seats_count,
            'active_sessions': table.active_sessions(),
        })

    recent_logs = filter_by_tenant(
        SeatAuditLog.objects.select_related('seat__table', 'performed_by', 'session'),
        request,
        restaurant_field='seat__table__restaurant'
    ).order_by('-timestamp')[:15]
    all_active_tables = filter_by_tenant(DiningTable.objects.filter(is_active=True), request).order_by('table_number')

    context = {
        'tables_data': tables_data,
        'all_active_tables': all_active_tables,
        'total_tables_count': total_tables_count,
        'total_capacity': total_capacity,
        'occupied_seats_count': occupied_seats_count,
        'available_seats_count': available_seats_count,
        'cleaning_seats_count': cleaning_seats_count,
        'reserved_seats_count': reserved_seats_count,
        'disabled_seats_count': disabled_seats_count,
        'location_filter': location_filter,
        'status_filter': status_filter,
        'table_filter': table_filter,
        'locations': DiningTable.Location.choices,
        'seat_statuses': RestaurantSeat.Status.choices,
        'recent_logs': recent_logs,
    }
    return render(request, 'tables/seat_management.html', context)


@login_required
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.WAITER, User.Role.CASHIER])
def seat_manual_allocate(request, seat_id):
    seat = get_tenant_object_or_404(RestaurantSeat, request, id=seat_id, is_active=True)
    if request.method == 'POST':
        session_id = request.POST.get('session_id')
        guest_name = request.POST.get('guest_name', '').strip()
        reason = request.POST.get('reason', '').strip() or "Manual staff seat assignment"

        with transaction.atomic():
            locked_seat = RestaurantSeat.objects.select_for_update().get(id=seat.id)
            if locked_seat.status == RestaurantSeat.Status.OCCUPIED:
                messages.error(request, f"Table {locked_seat.table.table_number} Seat {locked_seat.seat_number} is already occupied.")
                return redirect(request.META.get('HTTP_REFERER', 'tables:seat_management'))

            target_session = None
            if session_id:
                target_session = get_object_or_404(CustomerSession, id=session_id, table=locked_seat.table)
            else:
                active_count = locked_seat.table.sessions.filter(
                    status__in=[CustomerSession.Status.ACTIVE, CustomerSession.Status.BILL_REQUESTED]
                ).count()
                grp_name = f"Group {chr(65 + (active_count % 26))}"
                target_session = CustomerSession.objects.create(
                    restaurant=locked_seat.table.restaurant,
                    table=locked_seat.table,
                    session_name=grp_name,
                    customer_name=guest_name or f"{grp_name} Walk-in",
                    guest_count=1,
                    status=CustomerSession.Status.ACTIVE
                )
                SessionCart.objects.get_or_create(session=target_session)

            locked_seat.status = RestaurantSeat.Status.OCCUPIED
            locked_seat.save(update_fields=['status', 'updated_at'])

            SessionSeatAllocation.objects.create(
                session=target_session,
                seat=locked_seat,
                status=SessionSeatAllocation.AllocationStatus.ACTIVE
            )

            SeatAuditLog.objects.create(
                seat=locked_seat,
                action="MANUAL_ALLOCATE",
                performed_by=request.user,
                session=target_session,
                previous_status=RestaurantSeat.Status.AVAILABLE,
                new_status=RestaurantSeat.Status.OCCUPIED,
                reason=reason
            )

            locked_seat.table.sync_status()

            messages.success(
                request,
                f"Seat {locked_seat.seat_number} at Table {locked_seat.table.table_number} allocated to {target_session.session_name}."
            )

    return redirect(request.META.get('HTTP_REFERER', 'tables:seat_management'))


@login_required
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.WAITER, User.Role.CASHIER])
def seat_manual_release(request, seat_id):
    seat = get_tenant_object_or_404(RestaurantSeat, request, id=seat_id, is_active=True)
    if request.method == 'POST':
        reason = request.POST.get('reason', '').strip()
        if not reason:
            messages.error(request, "A recorded reason is required to manually release a seat.")
            return redirect(request.META.get('HTTP_REFERER', 'tables:seat_management'))

        with transaction.atomic():
            locked_seat = RestaurantSeat.objects.select_for_update().get(id=seat.id)
            prev_status = locked_seat.status

            alloc = locked_seat.allocations.filter(status='ACTIVE').first()
            session = alloc.session if alloc else None
            if alloc:
                alloc.release(reason=f"Manual staff release: {reason}")

            locked_seat.status = RestaurantSeat.Status.AVAILABLE
            locked_seat.save(update_fields=['status', 'updated_at'])

            SeatAuditLog.objects.create(
                seat=locked_seat,
                action="MANUAL_RELEASE",
                performed_by=request.user,
                session=session,
                previous_status=prev_status,
                new_status=RestaurantSeat.Status.AVAILABLE,
                reason=reason
            )

            locked_seat.table.sync_status()

            messages.success(
                request,
                f"Seat {locked_seat.seat_number} at Table {locked_seat.table.table_number} released to Available."
            )

    return redirect(request.META.get('HTTP_REFERER', 'tables:seat_management'))


@login_required
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.WAITER, User.Role.CASHIER])
def seat_update_status(request, seat_id):
    seat = get_tenant_object_or_404(RestaurantSeat, request, id=seat_id, is_active=True)
    if request.method == 'POST':
        new_status = request.POST.get('status')
        reason = request.POST.get('reason', '').strip() or f"Status changed to {new_status}"

        if new_status in dict(RestaurantSeat.Status.choices):
            prev_status = seat.status
            if prev_status == new_status:
                return redirect(request.META.get('HTTP_REFERER', 'tables:seat_management'))

            with transaction.atomic():
                locked_seat = RestaurantSeat.objects.select_for_update().get(id=seat.id)
                if prev_status == RestaurantSeat.Status.OCCUPIED and new_status != RestaurantSeat.Status.OCCUPIED:
                    alloc = locked_seat.allocations.filter(status='ACTIVE').first()
                    if alloc:
                        alloc.release(reason=f"Seat status updated to {new_status}: {reason}")

                locked_seat.status = new_status
                locked_seat.save(update_fields=['status', 'updated_at'])

                SeatAuditLog.objects.create(
                    seat=locked_seat,
                    action="STATUS_CHANGE",
                    performed_by=request.user,
                    session=locked_seat.current_session(),
                    previous_status=prev_status,
                    new_status=new_status,
                    reason=reason
                )

                locked_seat.table.sync_status()

                messages.success(
                    request,
                    f"Table {locked_seat.table.table_number} Seat {locked_seat.seat_number} marked as {locked_seat.get_status_display()}."
                )

    return redirect(request.META.get('HTTP_REFERER', 'tables:seat_management'))


@login_required
@role_required([User.Role.ADMIN, User.Role.MANAGER])
def table_update_capacity(request, table_id):
    table = get_tenant_object_or_404(DiningTable, request, id=table_id)
    if request.method == 'POST':
        try:
            new_capacity = int(request.POST.get('capacity', 0))
            reason = request.POST.get('reason', '').strip() or "Capacity configuration update"
            if new_capacity < 1:
                messages.error(request, "Table capacity must be at least 1 seat.")
                return redirect(request.META.get('HTTP_REFERER', 'tables:seat_management'))

            occ = table.occupied_seats_count
            if new_capacity < occ:
                messages.error(
                    request,
                    f"Cannot reduce capacity to {new_capacity}. Table {table.table_number} currently has {occ} occupied seats. Please release seats first."
                )
                return redirect(request.META.get('HTTP_REFERER', 'tables:seat_management'))

            old_cap = table.capacity
            table.capacity = new_capacity
            table.save(update_fields=['capacity'])
            table.sync_seats()
            table.sync_status()

            first_seat = table.seats.first()
            if first_seat:
                SeatAuditLog.objects.create(
                    seat=first_seat,
                    action="CAPACITY_CHANGE",
                    performed_by=request.user,
                    previous_status=f"Capacity {old_cap}",
                    new_status=f"Capacity {new_capacity}",
                    reason=reason
                )

            messages.success(request, f"Table {table.table_number} capacity updated from {old_cap} to {new_capacity} seats.")
        except ValueError:
            messages.error(request, "Invalid capacity value.")

    return redirect(request.META.get('HTTP_REFERER', 'tables:seat_management'))


@login_required
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.CASHIER, User.Role.WAITER])
def api_seats_live(request):
    tables = DiningTable.objects.filter(is_active=True).prefetch_related(
        'seats',
        'seats__allocations__session'
    ).order_by('table_number')
    tables = filter_by_tenant(tables, request)

    data = {
        'total_capacity': 0,
        'occupied_count': 0,
        'available_count': 0,
        'cleaning_count': 0,
        'reserved_count': 0,
        'disabled_count': 0,
        'tables': []
    }

    for t in tables:
        seats_list = []
        for s in t.seats.filter(is_active=True).order_by('seat_number'):
            data['total_capacity'] += 1
            if s.status == RestaurantSeat.Status.OCCUPIED:
                data['occupied_count'] += 1
            elif s.status == RestaurantSeat.Status.AVAILABLE:
                data['available_count'] += 1
            elif s.status == RestaurantSeat.Status.CLEANING:
                data['cleaning_count'] += 1
            elif s.status == RestaurantSeat.Status.RESERVED:
                data['reserved_count'] += 1
            elif s.status == RestaurantSeat.Status.DISABLED:
                data['disabled_count'] += 1

            sess = s.current_session()
            seats_list.append({
                'id': s.id,
                'seat_number': s.seat_number,
                'status': s.status,
                'status_display': s.get_status_display(),
                'badge_class': s.badge_class,
                'session_name': sess.session_name if sess else None,
                'customer_name': sess.customer_name if sess else None,
            })

        data['tables'].append({
            'id': t.id,
            'table_number': t.table_number,
            'capacity': t.capacity,
            'status': t.status,
            'status_display': t.get_status_display(),
            'badge_class': t.badge_class,
            'occupied_seats': t.occupied_seats_count,
            'available_seats': t.available_seats_count,
            'seats': seats_list
        })

    return JsonResponse(data)


@login_required
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.CASHIER])
def seat_audit_logs(request):
    table_id = request.GET.get('table')
    action_filter = request.GET.get('action')

    logs_qs = filter_by_tenant(
        SeatAuditLog.objects.select_related('seat__table', 'performed_by', 'session'),
        request,
        restaurant_field='seat__table__restaurant'
    ).order_by('-timestamp')

    if table_id:
        logs_qs = logs_qs.filter(seat__table_id=table_id)
    if action_filter:
        logs_qs = logs_qs.filter(action=action_filter)

    tables = filter_by_tenant(DiningTable.objects.filter(is_active=True), request).order_by('table_number')

    return render(request, 'tables/seat_audit_logs.html', {
        'logs': logs_qs[:100],
        'tables': tables,
        'table_id': table_id,
        'action_filter': action_filter,
    })


# ============================================================================
# CUSTOMER SESSIONS LIST & SEPARATE BILLING DASHBOARD
# ============================================================================

@login_required
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.CASHIER, User.Role.WAITER])
def session_list(request):
    status_filter = request.GET.get('status')
    table_id = request.GET.get('table')

    sessions_qs = filter_by_tenant(
        CustomerSession.objects.select_related('table').prefetch_related('orders__items', 'invoices__payments'),
        request
    )

    if status_filter:
        sessions_qs = sessions_qs.filter(status=status_filter)
    if table_id:
        sessions_qs = sessions_qs.filter(table_id=table_id)

    total_active = filter_by_tenant(
        CustomerSession.objects.filter(status__in=[CustomerSession.Status.ACTIVE, CustomerSession.Status.BILL_REQUESTED]),
        request
    ).count()
    tables = filter_by_tenant(DiningTable.objects.filter(is_active=True), request)

    paginator = Paginator(sessions_qs, 25)
    page_obj = paginator.get_page(request.GET.get('page'))

    context = {
        'sessions': page_obj,
        'page_obj': page_obj,
        'status_filter': status_filter,
        'table_id': table_id,
        'tables': tables,
        'total_active': total_active,
        'statuses': CustomerSession.Status.choices,
    }
    return render(request, 'tables/session_list.html', context)


@login_required
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.CASHIER, User.Role.WAITER])
def session_detail(request, session_id):
    session = get_tenant_object_or_404(
        CustomerSession.objects.select_related('table').prefetch_related('orders__items__menu_item', 'invoices__payments'),
        request,
        id=session_id
    )
    invoice = session.invoices.first()
    if not invoice and session.orders.exists():
        invoice = Invoice.objects.create(
            restaurant=session.restaurant,
            session=session,
            table=session.table,
            invoice_type=Invoice.InvoiceType.SESSION_BILL
        )
        invoice.recalculate(save=True)

    context = {
        'session': session,
        'invoice': invoice,
        'orders': session.orders.all(),
    }
    return render(request, 'tables/session_detail.html', context)


@login_required
@require_POST
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.CASHIER, User.Role.WAITER])
def session_close(request, session_id):
    session = get_tenant_object_or_404(CustomerSession, request, id=session_id)
    session.close_session()
    messages.success(request, f"Session '{session.session_name}' for Table {session.table.table_number} closed.")
    return redirect(request.META.get('HTTP_REFERER', 'tables:session_list'))


# ============================================================================
# RESERVATIONS
# ============================================================================

@login_required
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.CASHIER, User.Role.WAITER])
def reservation_list(request):
    filter_type = request.GET.get('filter', 'today')
    today = timezone.localdate()

    reservations = filter_by_tenant(Reservation.objects.select_related('table'), request)

    if filter_type == 'today':
        reservations = reservations.filter(reservation_date=today)
    elif filter_type == 'upcoming':
        reservations = reservations.filter(reservation_date__gt=today)

    paginator = Paginator(reservations, 25)
    page_obj = paginator.get_page(request.GET.get('page'))

    context = {
        'reservations': page_obj,
        'page_obj': page_obj,
        'filter_type': filter_type,
        'today': today,
    }
    return render(request, 'tables/reservation_list.html', context)


@login_required
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.CASHIER, User.Role.WAITER])
def reservation_create(request):
    restaurant = getattr(request, 'restaurant', None) or get_current_restaurant(request)
    if request.method == 'POST':
        form = ReservationForm(request.POST, restaurant=restaurant)
        if form.is_valid():
            res = form.save()
            if res.reservation_date == timezone.localdate() and res.status == Reservation.Status.CONFIRMED:
                res.table.status = DiningTable.Status.RESERVED
                res.table.save(update_fields=['status'])
            messages.success(request, f"Reservation for {res.customer_name} confirmed on Table {res.table.table_number}.")
            return redirect('tables:reservation_list')
    else:
        table_id = request.GET.get('table')
        initial = {'reservation_date': timezone.localdate()}
        if table_id:
            initial['table'] = table_id
        form = ReservationForm(restaurant=restaurant, initial=initial)

    return render(request, 'tables/reservation_form.html', {'form': form, 'title': 'Create Reservation'})


@login_required
@require_POST
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.CASHIER, User.Role.WAITER])
def reservation_update_status(request, reservation_id):
    res = get_tenant_object_or_404(Reservation, request, id=reservation_id)
    if request.method == 'POST':
        new_status = request.POST.get('status')
        if new_status in dict(Reservation.Status.choices):
            res.status = new_status
            res.save(update_fields=['status'])
            if new_status == Reservation.Status.SEATED:
                res.table.status = DiningTable.Status.OCCUPIED
                res.table.save(update_fields=['status'])
            elif new_status == Reservation.Status.CANCELLED:
                if res.table.status == DiningTable.Status.RESERVED:
                    res.table.status = DiningTable.Status.AVAILABLE
                    res.table.save(update_fields=['status'])
            messages.success(request, f"Reservation for {res.customer_name} is now {res.get_status_display()}.")
    return redirect('tables:reservation_list')


# ============================================================================
# CUSTOMER QR DIGITAL MENU & MULTI-SESSION ORDERING SYSTEM (NO LOGIN REQUIRED)
# ============================================================================

def _get_active_session_and_member(request, table):
    """
    Resolves the current active customer session and specific group member for a table.
    Uses request cookies and session keys.
    """
    session_cookie_key = f'rms_session_{table.id}'
    member_cookie_key = f'rms_member_{table.id}'

    session_token = (
        request.session.get(f'table_{table.id}_session_token') or
        request.COOKIES.get(session_cookie_key) or
        (request.GET.get('session') if request.method == 'GET' else None)
    )

    member_token = (
        request.session.get(f'table_{table.id}_member_token') or
        request.COOKIES.get(member_cookie_key)
    )

    current_session = None
    if session_token:
        current_session = CustomerSession.objects.filter(
            table=table,
            session_token=session_token,
            status__in=[CustomerSession.Status.ACTIVE, CustomerSession.Status.BILL_REQUESTED]
        ).first()

    current_member = None
    if current_session:
        if member_token:
            matched_member = current_session.members.filter(member_token=member_token).first()
            if matched_member:
                if not matched_member.is_active:
                    # Member was deactivated / removed by leader or left the group
                    if f'table_{table.id}_session_token' in request.session:
                        del request.session[f'table_{table.id}_session_token']
                    if f'table_{table.id}_member_token' in request.session:
                        del request.session[f'table_{table.id}_member_token']
                    return None, None
                current_member = matched_member

        # Only auto-create/resolve leader when session has no GroupMembers yet (e.g., direct test setup)
        if not current_member and not current_session.members.exists():
            current_member = current_session.get_or_create_leader()

        # CRITICAL SAFETY: Ensure current_session has an active leader and permissions are properly granted
        if current_member:
            is_creator = bool(
                current_session.customer_name and
                current_member.name and
                current_member.name.strip().lower() == current_session.customer_name.strip().lower()
            )
            is_solo_group = (current_session.active_members.count() <= 1)
            has_no_other_leader = not current_session.members.filter(
                role=GroupMember.Role.LEADER,
                is_active=True
            ).exclude(id=current_member.id).exists()

            if is_creator or is_solo_group or has_no_other_leader or current_member.is_leader:
                if current_member.role != GroupMember.Role.LEADER or not current_member.can_submit_order:
                    current_member.role = GroupMember.Role.LEADER
                    current_member.can_submit_order = True
                    current_member.save(update_fields=['role', 'can_submit_order'])

    return current_session, current_member


def _clear_customer_table_session(request, response, table_id):
    """Completely clears all session cookies and Django session keys for a customer table."""
    for c in [
        f'rms_session_{table_id}',
        f'rms_member_{table_id}',
        f'customer_session_{table_id}',
        f'group_member_{table_id}',
    ]:
        response.delete_cookie(c)
    if hasattr(request, 'session'):
        request.session.pop(f'table_{table_id}_session_token', None)
        request.session.pop(f'table_{table_id}_member_token', None)
    return response


def table_qr_token_entry(request, qr_token):
    """
    Direct token-first QR entry route: /table/<secure-random-token>/
    Resolves restaurant & table strictly from the cryptographic QR token, never table_number alone.
    """
    revoked = TableQRRevokedToken.objects.filter(token=qr_token).select_related('table__restaurant').first()
    if revoked:
        log_qr_security_event(
            restaurant=revoked.restaurant or (revoked.table.restaurant if revoked.table else None),
            table=revoked.table,
            event_type=TableQRSecurityLog.EventType.REVOKED_TOKEN,
            request=request,
            details=f"Blocked scan of revoked QR token {qr_token[:10]}...",
        )
        return render(
            request,
            'tables/qr_revoked.html',
            {
                'revoked': revoked,
                'table_number': revoked.table.table_number if revoked.table else '',
                'restaurant': revoked.restaurant or (revoked.table.restaurant if revoked.table else None),
            },
            status=410,
        )

    table = DiningTable.objects.select_related('restaurant').filter(qr_token=qr_token, is_active=True).first()
    if not table:
        raise Http404("Invalid or inactive table QR code.")
    if not table.is_qr_active:
        return render(request, 'tables/qr_revoked.html', {
            'table_number': table.table_number,
            'restaurant': table.restaurant,
            'revoked': None,
        }, status=410)
    if table.restaurant and not table.restaurant.is_operational:
        return render(request, 'accounts/tenant_suspended.html', {
            'restaurant': table.restaurant,
            'reason': table.restaurant.suspension_reason or "This restaurant is currently unavailable."
        }, status=403)

    return redirect(f"/tables/{table.table_number}/order/?token={table.qr_token}")


def customer_table_order(request, table_number):
    """
    Public customer-facing digital menu loaded when dining guests scan the table QR code.
    Supports Smart Table QR Location Verification, Group Ordering and Shared Cart:
      - Blocks revoked QR tokens with 410 Gone.
      - Enforces Smart Location Verification if enabled for the restaurant.
      - If no active session or guest requests switch/join, displays the Group Selection screen.
      - If active session, loads the shared digital menu with real-time cart.
    """
    table, revoked_resp = _resolve_table_with_revocation(request, table_number, is_active=True)
    if revoked_resp is not None:
        return revoked_resp

    if not table.is_qr_active:
        return render(request, 'tables/qr_revoked.html', {
            'table_number': table.table_number,
            'restaurant': table.restaurant,
            'revoked': None,
        }, status=410)

    if table.restaurant and not table.restaurant.is_operational:
        return render(request, 'accounts/tenant_suspended.html', {
            'restaurant': table.restaurant,
            'reason': table.restaurant.suspension_reason or f"Restaurant is currently {table.restaurant.get_status_display().lower()}."
        }, status=403)

    config = RestaurantConfig.get_config(table.restaurant)

    # Record initial table QR scan audit once per session per table token
    scan_token = request.GET.get('token')
    if scan_token and scan_token == table.qr_token and hasattr(request, 'session'):
        scan_key = f'_qr_scan_logged_{table.id}_{scan_token[:8]}'
        if not request.session.get(scan_key):
            log_qr_security_event(
                restaurant=table.restaurant,
                table=table,
                event_type=TableQRSecurityLog.EventType.SCAN,
                request=request,
                details=f"Valid table QR scanned for {table.table_number}",
            )
            request.session[scan_key] = True

    # Smart Table QR Location Verification gate (when enabled on tenant config)
    is_loc_ok, _, _ = verify_table_authorization(request, table, config)
    if not is_loc_ok:
        return render(request, 'tables/table_location_verify.html', {
            'table': table,
            'restaurant': table.restaurant,
            'config': config,
            'qr_token': scan_token or '',
            'max_attempts': config.max_verification_attempts,
        })

    table.sync_seats()

    current_session, current_member = _get_active_session_and_member(request, table)
    session_cookie_key = f'rms_session_{table.id}'
    member_cookie_key = f'rms_member_{table.id}'

    # 1. Handle POST Actions (Create Group, Join Group, Place Order)
    if request.method == 'POST':
        action = request.POST.get('action')

        if action in ['start_session', 'create_group', 'create_split_groups', 'place_order']:
            if not config.dine_in_enabled:
                err_msg = "Dine-in ordering is currently disabled by the restaurant."
                if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                    return JsonResponse({'status': 'error', 'message': err_msg}, status=403)
                messages.error(request, err_msg)
                return redirect('tables:customer_order', table_number=table.table_number)
            open_ok, open_reason = config.is_currently_open()
            if not open_ok:
                if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                    return JsonResponse({'status': 'error', 'message': open_reason}, status=403)
                messages.error(request, open_reason)
                return redirect('tables:customer_order', table_number=table.table_number)

        # Action A: CREATE A NEW SHARED GROUP OR 1-PERSON SESSION
        if action in ['start_session', 'create_group']:
            try:
                guest_count = max(1, int(request.POST.get('guest_count') or request.POST.get('party_size', 1)))
            except (ValueError, TypeError):
                guest_count = 1

            with transaction.atomic():
                locked_table = DiningTable.objects.select_for_update().get(id=table.id)
                occupied_guests = locked_table.total_active_guests()
                remaining_seats = max(0, locked_table.capacity - occupied_guests)
                if guest_count > locked_table.capacity:
                    err_msg = (
                        f"Party size ({guest_count}) exceeds table capacity ({locked_table.capacity}) at {locked_table.display_name} "
                        f"({remaining_seats} of {locked_table.capacity} seats available)."
                    )
                elif guest_count > remaining_seats:
                    err_msg = (
                        f"Party size ({guest_count}) exceeds remaining seats at {locked_table.display_name} "
                        f"({remaining_seats} of {locked_table.capacity} seats available)."
                    )
                else:
                    err_msg = None
                if err_msg:
                    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                        return JsonResponse({'status': 'error', 'message': err_msg}, status=400)
                    messages.error(request, err_msg)
                    return redirect('tables:customer_order', table_number=locked_table.table_number)

                existing_count = locked_table.sessions.filter(
                    status=CustomerSession.Status.ACTIVE
                ).count()

                if guest_count == 1:
                    default_group_name = f"Table {locked_table.table_number}"
                    custom_name = request.POST.get('session_name', '').strip()
                    group_name = custom_name if custom_name else default_group_name
                    customer_name = request.POST.get('customer_name', '').strip() or "Guest"
                else:
                    default_group_name = f"Group {chr(65 + (existing_count % 26))}"
                    custom_name = request.POST.get('session_name', '').strip()
                    group_name = custom_name if custom_name else default_group_name
                    customer_name = request.POST.get('customer_name', '').strip() or f"{group_name} Leader"

                customer_phone = request.POST.get('customer_phone', '').strip()
                special_requests = request.POST.get('special_requests', '').strip()

                new_session = CustomerSession.objects.create(
                    restaurant=locked_table.restaurant,
                    table=locked_table,
                    session_name=group_name,
                    customer_name=customer_name,
                    customer_phone=customer_phone,
                    guest_count=guest_count,
                    special_requests=special_requests,
                    status=CustomerSession.Status.ACTIVE
                )
                # Create Group Leader
                leader = GroupMember.objects.create(
                    session=new_session,
                    name=customer_name,
                    role=GroupMember.Role.LEADER,
                    can_submit_order=True,
                    is_active=True
                )
                # Create Shared Cart
                SessionCart.objects.get_or_create(session=new_session)

            request.session[f'table_{table.id}_session_token'] = new_session.session_token
            request.session[f'table_{table.id}_member_token'] = leader.member_token

            if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                resp = JsonResponse({
                    'status': 'success',
                    'message': f"Created {new_session.session_name}!",
                    'group': {
                        'id': new_session.id,
                        'session_name': new_session.session_name,
                        'customer_name': new_session.customer_name,
                        'guest_count': new_session.guest_count,
                        'join_code': new_session.join_code,
                        'session_token': new_session.session_token,
                    },
                    'redirect_url': f"/tables/{table.table_number}/order/"
                })
                resp.set_cookie(session_cookie_key, new_session.session_token, max_age=86400)
                resp.set_cookie(member_cookie_key, leader.member_token, max_age=86400)
                return resp

            if guest_count == 1:
                messages.success(request, f"Welcome to Table {table.table_number}! You can now start ordering.")
            else:
                messages.success(
                    request,
                    f"Your shared dining group is ready! Share invitation code #{new_session.join_code} with your friends."
                )
            resp = redirect('tables:customer_order', table_number=table.table_number)
            resp.set_cookie(session_cookie_key, new_session.session_token, max_age=86400)
            resp.set_cookie(member_cookie_key, leader.member_token, max_age=86400)
            return resp

        # Action A2: CREATE MULTIPLE SEPARATE GROUPS (SPLIT DINING)
        elif action == 'create_split_groups':
            try:
                party_size = max(1, int(request.POST.get('party_size', 1)))
            except (ValueError, TypeError):
                party_size = 1

            groups_raw = request.POST.get('groups_data') or request.POST.get('groups')
            groups_list = []
            if groups_raw:
                if isinstance(groups_raw, str):
                    try:
                        groups_list = json.loads(groups_raw)
                    except Exception:
                        groups_list = []
                elif isinstance(groups_raw, list):
                    groups_list = groups_raw

            if not groups_list:
                half = max(1, party_size // 2)
                groups_list = [
                    {'name': 'Group A', 'guest_count': half, 'leader_name': request.POST.get('customer_name', '').strip() or 'Leader A'},
                    {'name': 'Group B', 'guest_count': party_size - half, 'leader_name': 'Leader B'},
                ]

            total_allocated = sum(int(g.get('guest_count', 1)) for g in groups_list)
            if total_allocated != party_size:
                err_msg = f"Allocated members ({total_allocated}) must match confirmed party size ({party_size})."
                if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                    return JsonResponse({'status': 'error', 'message': err_msg}, status=400)
                messages.error(request, err_msg)
                return redirect('tables:customer_order', table_number=table.table_number)

            created_groups = []
            with transaction.atomic():
                locked_table = DiningTable.objects.select_for_update().get(id=table.id)
                if party_size > locked_table.capacity:
                    err_msg = f"Total party size ({party_size}) exceeds table capacity ({locked_table.capacity})."
                    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                        return JsonResponse({'status': 'error', 'message': err_msg}, status=400)
                    messages.error(request, err_msg)
                    return redirect('tables:customer_order', table_number=table.table_number)

                remaining_seats = max(0, locked_table.capacity - locked_table.total_active_guests())
                if party_size > remaining_seats:
                    err_msg = f"Requested party size ({party_size}) exceeds available seats ({remaining_seats})."
                    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                        return JsonResponse({'status': 'error', 'message': err_msg}, status=400)
                    messages.error(request, err_msg)
                    return redirect('tables:customer_order', table_number=table.table_number)

                for idx, g_info in enumerate(groups_list):
                    g_name = g_info.get('name', '').strip() or f"Group {chr(65 + idx)}"
                    g_count = max(1, int(g_info.get('guest_count', 1)))
                    l_name = g_info.get('leader_name', '').strip() or f"{g_name} Leader"

                    sess = CustomerSession.objects.create(
                        table=locked_table,
                        restaurant=locked_table.restaurant,
                        session_name=g_name,
                        customer_name=l_name,
                        guest_count=g_count,
                        status=CustomerSession.Status.ACTIVE
                    )
                    ldr = GroupMember.objects.create(
                        session=sess,
                        name=l_name,
                        role=GroupMember.Role.LEADER,
                        can_submit_order=True,
                        is_active=True
                    )
                    SessionCart.objects.get_or_create(session=sess)

                    created_groups.append({
                        'id': sess.id,
                        'session_name': sess.session_name,
                        'customer_name': sess.customer_name,
                        'guest_count': sess.guest_count,
                        'join_code': sess.join_code,
                        'session_token': sess.session_token,
                        'is_mine': (idx == 0)
                    })

            # Bind current client to Group A (index 0)
            primary_group = created_groups[0]
            primary_session = CustomerSession.objects.get(id=primary_group['id'])
            primary_leader = primary_session.leader

            request.session[f'table_{table.id}_session_token'] = primary_session.session_token
            request.session[f'table_{table.id}_member_token'] = primary_leader.member_token

            if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                resp = JsonResponse({
                    'status': 'success',
                    'message': f"Created {len(created_groups)} separate groups at Table {table.table_number}.",
                    'groups': created_groups,
                    'redirect_url': f"/tables/{table.table_number}/order/"
                })
                resp.set_cookie(session_cookie_key, primary_session.session_token, max_age=86400)
                resp.set_cookie(member_cookie_key, primary_leader.member_token, max_age=86400)
                return resp

            messages.success(request, f"Created {len(created_groups)} groups. You are leading {primary_session.session_name} (Code: {primary_session.join_code}).")
            resp = redirect('tables:customer_order', table_number=table.table_number)
            resp.set_cookie(session_cookie_key, primary_session.session_token, max_age=86400)
            resp.set_cookie(member_cookie_key, primary_leader.member_token, max_age=86400)
            return resp

        # Action B: JOIN AN EXISTING GROUP (SPLIT TABLE JOINING)
        elif action in ['join_session', 'join_group']:
            join_code = request.POST.get('join_code', '').strip().upper()
            session_id = request.POST.get('session_id')
            display_name = request.POST.get('customer_name', '').strip()

            # Smart check: if user entered a 6-digit invitation code in the name box
            candidate_code = join_code
            if not candidate_code and display_name.isdigit() and len(display_name) == 6:
                candidate_code = display_name
                display_name = ''

            target_session = None
            if candidate_code:
                # 1. Look for matching code at this table
                target_session = CustomerSession.objects.filter(
                    table=table,
                    join_code=candidate_code
                ).order_by('-created_at').first()

                if not target_session:
                    # 2. Check if code exists globally at another restaurant or table
                    other_sess = CustomerSession.objects.filter(join_code=candidate_code).select_related('table').order_by('-created_at').first()
                    if other_sess:
                        if other_sess.table.restaurant_id != table.restaurant_id:
                            err_msg = "Invalid invitation code. Please check the code and try again."
                        else:
                            err_msg = f"This invitation code belongs to Table {other_sess.table.table_number}, not Table {table.table_number}."
                    else:
                        err_msg = "Invalid invitation code. Please check the code and try again."

                    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                        return JsonResponse({'status': 'error', 'message': err_msg}, status=400)
                    messages.error(request, err_msg)
                    return redirect('tables:customer_order', table_number=table.table_number)

            elif session_id and candidate_code:
                target_session = CustomerSession.objects.filter(
                    table=table,
                    id=session_id,
                    join_code=candidate_code,
                ).first()

            if not target_session:
                err_msg = "Invalid invitation code. Please check the code and try again."
                if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                    return JsonResponse({'status': 'error', 'message': err_msg}, status=400)
                messages.error(request, err_msg)
                return redirect('tables:customer_order', table_number=table.table_number)

            # Check if group is completed / cancelled / bill requested
            if target_session.status in [
                CustomerSession.Status.BILL_REQUESTED,
                CustomerSession.Status.COMPLETED,
                CustomerSession.Status.CANCELLED,
            ]:
                err_msg = "This group is no longer accepting members."
                if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                    return JsonResponse({'status': 'error', 'message': err_msg}, status=400)
                messages.error(request, err_msg)
                return redirect('tables:customer_order', table_number=table.table_number)

            active_cnt = target_session.members.filter(is_active=True).count()

            # Check if this user/device already has an active member token for this session
            current_member_token = request.session.get(f'table_{table.id}_member_token') or request.COOKIES.get(member_cookie_key)
            is_already_in_group = False
            existing_member = None
            if current_member_token:
                existing_member = target_session.members.filter(
                    member_token=current_member_token,
                    is_active=True
                ).first()
                if existing_member:
                    is_already_in_group = True

            # If display_name is not provided, default to Member N
            if not display_name:
                display_name = f"Member {active_cnt + 1}"

            # Strict group member capacity check:
            # If a leader creates a group for 3 members, only 3 members can join (including the leader)
            if not is_already_in_group and target_session.guest_count and active_cnt >= target_session.guest_count:
                err_msg = f"{target_session.session_name} is full (maximum {target_session.guest_count} members allowed)."
                if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                    return JsonResponse({'status': 'error', 'message': err_msg}, status=400)
                messages.error(request, err_msg)
                return redirect('tables:customer_order', table_number=table.table_number)

            has_active_leader = target_session.members.filter(
                role=GroupMember.Role.LEADER,
                is_active=True
            ).exists()
            is_first_member = (active_cnt == 0)

            should_be_leader = (not has_active_leader) or is_first_member

            if existing_member:
                new_member = existing_member
                if should_be_leader and (new_member.role != GroupMember.Role.LEADER or not new_member.can_submit_order):
                    new_member.role = GroupMember.Role.LEADER
                    new_member.can_submit_order = True
                    new_member.save(update_fields=['role', 'can_submit_order'])
            else:
                new_member = GroupMember.objects.create(
                    session=target_session,
                    name=display_name,
                    role=GroupMember.Role.LEADER if should_be_leader else GroupMember.Role.MEMBER,
                    can_submit_order=should_be_leader,
                    is_active=True
                )

            # Migrate active cart items from previous session if customer is switching/joining
            prev_session_token = request.session.get(f'table_{table.id}_session_token') or request.COOKIES.get(session_cookie_key)
            if prev_session_token and prev_session_token != target_session.session_token:
                prev_sess = CustomerSession.objects.filter(session_token=prev_session_token).first()
                if prev_sess and hasattr(prev_sess, 'cart'):
                    target_cart, _ = SessionCart.objects.get_or_create(session=target_session)
                    prev_sess.cart.items.filter(status=SessionCartItem.Status.ACTIVE).update(
                        cart=target_cart,
                        added_by=new_member,
                        added_by_name=new_member.name
                    )

            request.session[f'table_{table.id}_session_token'] = target_session.session_token
            request.session[f'table_{table.id}_member_token'] = new_member.member_token

            broadcast_group_cart_update(
                target_session.session_token,
                event_type='cart_updated',
                data={'member_name': display_name, 'action': 'joined'}
            )

            success_msg = "Successfully joined your group! You can now order food with your group members."

            if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                resp = JsonResponse({
                    'status': 'success',
                    'message': success_msg,
                    'group': {
                        'id': target_session.id,
                        'session_name': target_session.session_name,
                        'customer_name': target_session.customer_name,
                        'join_code': target_session.join_code,
                    },
                    'redirect_url': f"/tables/{table.table_number}/order/"
                })
                resp.set_cookie(session_cookie_key, target_session.session_token, max_age=86400)
                resp.set_cookie(member_cookie_key, new_member.member_token, max_age=86400)
                return resp

            messages.success(request, success_msg)
            resp = redirect('tables:customer_order', table_number=table.table_number)
            resp.set_cookie(session_cookie_key, target_session.session_token, max_age=86400)
            resp.set_cookie(member_cookie_key, new_member.member_token, max_age=86400)
            return resp

        # Action B2: REMOVE MEMBER FROM GROUP (LEADER ONLY)
        elif action == 'remove_member':
            if not current_session or not current_member:
                return JsonResponse({'status': 'error', 'message': 'No active session or member found.'}, status=403)
            if not current_member.is_leader:
                return JsonResponse({'status': 'error', 'message': 'Only the Group Leader can remove members.'}, status=403)

            target_member_id = request.POST.get('member_id')
            target_member = current_session.members.filter(id=target_member_id, is_active=True).first()
            if not target_member:
                return JsonResponse({'status': 'error', 'message': 'Member not found or already inactive.'}, status=404)
            if target_member.id == current_member.id or target_member.is_leader:
                return JsonResponse({'status': 'error', 'message': 'The Group Leader cannot be removed.'}, status=400)

            target_member.is_active = False
            target_member.save(update_fields=['is_active'])

            # Remove unsubmitted cart items added by this member from the shared cart
            SessionCartItem.objects.filter(
                cart__session=current_session,
                added_by=target_member,
                status=SessionCartItem.Status.ACTIVE
            ).delete()

            broadcast_group_cart_update(
                current_session.session_token,
                event_type='member_removed',
                data={
                    'member_id': target_member.id,
                    'member_token': target_member.member_token,
                    'member_name': target_member.name,
                    'removed_by': current_member.name,
                    'active_count': current_session.active_members.count(),
                }
            )
            broadcast_group_cart_update(
                current_session.session_token,
                event_type='cart_updated',
                data={'member_name': target_member.name, 'action': 'removed'}
            )

            if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                return JsonResponse({
                    'status': 'success',
                    'message': f"{target_member.name} has been removed from {current_session.session_name}.",
                    'member_id': target_member.id,
                    'member_name': target_member.name,
                    'member_count': current_session.active_members.count(),
                    'guest_count': current_session.guest_count
                })

            messages.success(request, f"{target_member.name} has been removed from {current_session.session_name}.")
            return redirect('tables:customer_order', table_number=table.table_number)

        # Action C: DIRECT ORDER SUBMISSION (Form POST Fallback)
        elif request.POST.get('cart_data') or action == 'submit_order':
            if not current_session:
                try:
                    g_cnt = max(1, int(request.POST.get('guest_count', 1)))
                except (ValueError, TypeError):
                    g_cnt = 1
                c_name = request.POST.get('customer_name', '').strip() or f"Guest"
                c_phone = request.POST.get('customer_phone', '').strip()
                s_notes = request.POST.get('special_instructions', '').strip()

                current_session = CustomerSession.objects.create(
                    table=table,
                    session_name="Group A",
                    customer_name=c_name,
                    customer_phone=c_phone,
                    guest_count=g_cnt,
                    special_requests=s_notes,
                    status=CustomerSession.Status.ACTIVE
                )
                current_member = GroupMember.objects.create(
                    session=current_session,
                    name=c_name,
                    role=GroupMember.Role.LEADER,
                    can_submit_order=True,
                    is_active=True
                )
                request.session[f'table_{table.id}_session_token'] = current_session.session_token
                request.session[f'table_{table.id}_member_token'] = current_member.member_token

            has_prior_orders = current_session.orders.exclude(status=Order.Status.CANCELLED).exists()
            if not current_member.can_submit and not has_prior_orders:
                messages.error(request, f"Only the Group Leader ({current_session.leader.name if current_session.leader else 'Leader'}) can send the initial order to the kitchen.")
                return redirect('tables:customer_order', table_number=table.table_number)

            idempotency_key = request.POST.get('idempotency_key', '').strip() or None
            if idempotency_key:
                existing_order = Order.objects.filter(idempotency_key=idempotency_key).first()
                if existing_order:
                    messages.info(request, f"Order #{existing_order.order_number} already placed.")
                    return redirect('tables:customer_shop', table_number=table.table_number)

            cart, _ = SessionCart.objects.get_or_create(session=current_session)

            # Support legacy or direct cart_data JSON payload in form submission
            cart_data_raw = request.POST.get('cart_data')
            if cart_data_raw:
                try:
                    parsed_items = json.loads(cart_data_raw)
                    if isinstance(parsed_items, list):
                        for p_item in parsed_items:
                            is_combo = bool(p_item.get('is_combo') or p_item.get('combo_id'))
                            qty = max(1, int(p_item.get('quantity', 1)))
                            notes = p_item.get('notes') or p_item.get('special_notes', '')
                            if is_combo:
                                c_id = p_item.get('combo_id')
                                combo_obj = FoodCombo.objects.filter(id=c_id, is_available=True).first()
                                if combo_obj:
                                    SessionCartItem.objects.create(
                                        cart=cart,
                                        combo=combo_obj,
                                        combo_name=combo_obj.name,
                                        is_combo=True,
                                        quantity=qty,
                                        unit_price_snapshot=combo_obj.price,
                                        special_notes=notes,
                                        added_by=current_member,
                                        added_by_name=current_member.name if current_member else 'Guest',
                                        status=SessionCartItem.Status.ACTIVE
                                    )
                            else:
                                m_id = p_item.get('item_id') or p_item.get('menu_item_id')
                                m_obj = MenuItem.objects.filter(id=m_id, is_available=True).first()
                                if m_obj:
                                    SessionCartItem.objects.create(
                                        cart=cart,
                                        menu_item=m_obj,
                                        quantity=qty,
                                        unit_price_snapshot=m_obj.price,
                                        special_notes=notes,
                                        added_by=current_member,
                                        added_by_name=current_member.name if current_member else 'Guest',
                                        status=SessionCartItem.Status.ACTIVE
                                    )
                except Exception:
                    pass

            active_cart_items = list(cart.items.filter(status=SessionCartItem.Status.ACTIVE).select_related('menu_item', 'added_by', 'combo'))

            if not active_cart_items:
                messages.error(request, "Your cart is empty. Please add items to place your order.")
                return redirect('tables:customer_order', table_number=table.table_number)

            special_instructions = request.POST.get('special_instructions', '').strip()

            with transaction.atomic():
                locked_table = DiningTable.objects.select_for_update().get(id=table.id)
                locked_table.sync_seats()

                loc_ok, _, _ = verify_table_authorization(request, locked_table, config, customer_session=current_session)
                if not loc_ok:
                    messages.error(request, "Please verify your location inside the restaurant before placing your order.")
                    return redirect('tables:customer_order', table_number=table.table_number)

                # Allocate seats if not already allocated for this session
                if not current_session.seat_allocations.filter(status='ACTIVE').exists():
                    avail_seats = list(locked_table.seats.select_for_update().filter(
                        is_active=True,
                        status=RestaurantSeat.Status.AVAILABLE
                    ).order_by('seat_number'))
                    req_seats = max(current_session.guest_count, current_session.active_members.count(), 1)
                    if len(avail_seats) == 0:
                        messages.error(request, f"Table {table.table_number} is currently full (0 seats available). Please wait for seats to free up or join the waiting list.")
                        return redirect('tables:customer_order', table_number=table.table_number)
                    elif len(avail_seats) < req_seats:
                        messages.error(request, f"Table {table.table_number} only has {len(avail_seats)} seat(s) available, but you requested {req_seats}.")
                        return redirect('tables:customer_order', table_number=table.table_number)

                    to_alloc = avail_seats[:req_seats]
                    for s in to_alloc:
                        s.status = RestaurantSeat.Status.OCCUPIED
                        s.save(update_fields=['status', 'updated_at'])
                        SessionSeatAllocation.objects.create(
                            session=current_session,
                            seat=s,
                            status=SessionSeatAllocation.AllocationStatus.ACTIVE
                        )
                        SeatAuditLog.objects.create(
                            session=current_session,
                            seat=s,
                            action='ALLOCATE',
                            reason='Order placed'
                        )
                    locked_table.sync_status()

                # Check if existing active order can be updated with a new batch
                existing_pending_order = current_session.orders.exclude(
                    status__in=[Order.Status.COMPLETED, Order.Status.CANCELLED, Order.Status.REJECTED]
                ).order_by('created_at').first()

                from orders.models import OrderBatch
                from django.db.models import Max

                if existing_pending_order and request.POST.get('cart_data'):
                    order = existing_pending_order
                    has_prior = True
                    order.has_unseen_extra = True
                    if special_instructions:
                        order.special_instructions = f"{order.special_instructions}\nExtra: {special_instructions}".strip()
                    order.save()
                    next_batch_num = (order.batches.aggregate(m=Max('batch_number'))['m'] or 1) + 1
                    batch = OrderBatch.objects.create(
                        order=order,
                        restaurant=order.restaurant or locked_table.restaurant,
                        session=current_session,
                        batch_number=next_batch_num,
                        batch_type=OrderBatch.BatchType.ADDITIONAL,
                        status=Order.Status.RECEIVED,
                        submitted_by_name=current_member.name if current_member else 'Guest',
                        special_instructions=special_instructions,
                        received_at=timezone.now(),
                    )

                    for ci in active_cart_items:
                        owner_name = ci.added_by_name or (ci.added_by.name if ci.added_by else 'Guest')
                        oi = None
                        if ci.is_combo and ci.combo:
                            first_dish = ci.combo.items.first()
                            fallback_menu_item = first_dish.menu_item if first_dish else MenuItem.objects.first()
                            oi = OrderItem.objects.create(
                                order=order,
                                batch=batch,
                                batch_number=batch.batch_number,
                                menu_item=fallback_menu_item,
                                combo=ci.combo,
                                combo_name=ci.combo_name or ci.combo.name,
                                is_combo_header=True,
                                quantity=ci.quantity,
                                initial_quantity=0,
                                extra_quantity=ci.quantity,
                                is_extra=True,
                                unit_price=ci.unit_price,
                                special_notes=ci.special_notes,
                                added_by_member=ci.added_by,
                                added_by_name=owner_name,
                                status=OrderItem.ItemStatus.PENDING
                            )
                            for c_item in ci.combo.items.all():
                                OrderItem.objects.create(
                                    order=order,
                                    batch=batch,
                                    batch_number=batch.batch_number,
                                    menu_item=c_item.menu_item,
                                    combo=ci.combo,
                                    combo_name=ci.combo_name or ci.combo.name,
                                    is_combo_component=True,
                                    quantity=c_item.quantity * ci.quantity,
                                    initial_quantity=0,
                                    extra_quantity=c_item.quantity * ci.quantity,
                                    is_extra=True,
                                    unit_price=Decimal('0.00'),
                                    special_notes=ci.special_notes,
                                    added_by_member=ci.added_by,
                                    added_by_name=owner_name,
                                    status=OrderItem.ItemStatus.PENDING
                                )
                        else:
                            existing_oi = order.items.filter(menu_item=ci.menu_item, status=OrderItem.ItemStatus.PENDING, is_combo_component=False, is_combo_header=False).first()
                            if existing_oi:
                                if ci.quantity > existing_oi.quantity:
                                    delta = ci.quantity - existing_oi.quantity
                                    existing_oi.extra_quantity += delta
                                    existing_oi.quantity = ci.quantity
                                    existing_oi.is_extra = True
                                    existing_oi.save()
                                    oi = existing_oi
                            else:
                                oi = OrderItem.objects.create(
                                    order=order,
                                    batch=batch,
                                    batch_number=batch.batch_number,
                                    menu_item=ci.menu_item,
                                    quantity=ci.quantity,
                                    initial_quantity=0,
                                    extra_quantity=ci.quantity,
                                    is_extra=True,
                                    unit_price=ci.menu_item.price,
                                    special_notes=ci.special_notes,
                                    added_by_member=ci.added_by,
                                    added_by_name=owner_name,
                                    status=OrderItem.ItemStatus.PENDING
                                )

                        from orders.models import ExtraFoodOrderLog
                        item_title = ci.combo_name or ci.combo.name if (ci.is_combo and ci.combo) else ci.menu_item.name
                        unit_p = ci.unit_price if (ci.is_combo and ci.combo) else ci.menu_item.price
                        qty_added = (ci.quantity - (existing_oi.quantity - (ci.quantity - existing_oi.quantity))) if (not ci.is_combo and 'existing_oi' in locals() and existing_oi) else ci.quantity
                        if qty_added <= 0:
                            qty_added = ci.quantity
                        ExtraFoodOrderLog.objects.create(
                            order=order,
                            order_item=oi,
                            table=locked_table,
                            table_name=locked_table.table_number,
                            session_name=current_session.session_name if current_session else '',
                            item_name=item_title,
                            quantity=qty_added,
                            unit_price=unit_p,
                            total_price=unit_p * qty_added,
                            added_by_name=owner_name,
                            special_notes=ci.special_notes,
                            is_seen=False
                        )
                        ci.status = SessionCartItem.Status.SUBMITTED
                        ci.save(update_fields=['status', 'updated_at'])

                    order.calculate_totals(save=True)
                else:
                    has_prior = current_session.orders.exclude(status=Order.Status.CANCELLED).exists()
                    order = Order.objects.create(
                        order_type=Order.OrderType.DINE_IN,
                        table=locked_table,
                        restaurant=locked_table.restaurant,
                        session=current_session,
                        customer_name=current_session.customer_name,
                        customer_phone=current_session.customer_phone,
                        status=Order.Status.PLACED,
                        idempotency_key=idempotency_key,
                        special_instructions=special_instructions,
                        has_unseen_extra=has_prior
                    )
                    batch = OrderBatch.objects.create(
                        order=order,
                        restaurant=order.restaurant or locked_table.restaurant,
                        session=current_session,
                        batch_number=1,
                        batch_type=OrderBatch.BatchType.INITIAL,
                        status=Order.Status.RECEIVED,
                        submitted_by_name=current_member.name if current_member else 'Guest',
                        special_instructions=special_instructions,
                        received_at=timezone.now(),
                    )

                    for ci in active_cart_items:
                        owner_name = ci.added_by_name or (ci.added_by.name if ci.added_by else 'Guest')
                        if ci.is_combo and ci.combo:
                            first_dish = ci.combo.items.first()
                            fallback_menu_item = first_dish.menu_item if first_dish else MenuItem.objects.first()
                            OrderItem.objects.create(
                                order=order,
                                batch=batch,
                                batch_number=batch.batch_number,
                                menu_item=fallback_menu_item,
                                combo=ci.combo,
                                combo_name=ci.combo_name or ci.combo.name,
                                is_combo_header=True,
                                quantity=ci.quantity,
                                initial_quantity=0 if has_prior else ci.quantity,
                                extra_quantity=ci.quantity if has_prior else 0,
                                is_extra=has_prior,
                                unit_price=ci.unit_price,
                                special_notes=ci.special_notes,
                                added_by_member=ci.added_by,
                                added_by_name=owner_name,
                                status=OrderItem.ItemStatus.PENDING
                            )
                            for c_item in ci.combo.items.all():
                                OrderItem.objects.create(
                                    order=order,
                                    batch=batch,
                                    batch_number=batch.batch_number,
                                    menu_item=c_item.menu_item,
                                    combo=ci.combo,
                                    combo_name=ci.combo_name or ci.combo.name,
                                    is_combo_component=True,
                                    quantity=c_item.quantity * ci.quantity,
                                    initial_quantity=0 if has_prior else (c_item.quantity * ci.quantity),
                                    extra_quantity=(c_item.quantity * ci.quantity) if has_prior else 0,
                                    is_extra=has_prior,
                                    unit_price=Decimal('0.00'),
                                    special_notes=ci.special_notes,
                                    added_by_member=ci.added_by,
                                    added_by_name=owner_name,
                                    status=OrderItem.ItemStatus.PENDING
                                )
                        else:
                            OrderItem.objects.create(
                                order=order,
                                batch=batch,
                                batch_number=batch.batch_number,
                                menu_item=ci.menu_item,
                                quantity=ci.quantity,
                                initial_quantity=0 if has_prior else ci.quantity,
                                extra_quantity=ci.quantity if has_prior else 0,
                                is_extra=has_prior,
                                unit_price=ci.menu_item.price,
                                special_notes=ci.special_notes,
                                added_by_member=ci.added_by,
                                added_by_name=owner_name,
                                status=OrderItem.ItemStatus.PENDING
                            )
                        ci.status = SessionCartItem.Status.SUBMITTED
                        ci.save(update_fields=['status', 'updated_at'])

                    order.calculate_totals(save=True)

                invoice, _ = Invoice.objects.get_or_create(
                    session=current_session,
                    defaults={'table': locked_table, 'invoice_type': Invoice.InvoiceType.SESSION_BILL}
                )
                invoice.recalculate(save=True)

                from orders.services import register_new_order_submission
                register_new_order_submission(order, batch=batch, actor_name=current_member.name if current_member else 'Guest')

            broadcast_table_occupancy_event(locked_table.restaurant_id, table=locked_table, event_type='seat_allocated')

            broadcast_group_cart_update(
                current_session.session_token,
                event_type='order_submitted',
                data={
                    'order_id': order.id,
                    'order_number': order.order_number,
                    'tracking_url': f"/tables/{table.table_number}/order/{order.id}/status/",
                }
            )

            messages.success(request, f"Group Order #{order.order_number} sent to the kitchen!")
            return redirect('tables:customer_shop', table_number=table.table_number)

    # 2. Check if customer needs to select or create a group
    want_switch = request.GET.get('switch') == '1' or request.GET.get('join') == '1'
    if current_session and current_session.status in [CustomerSession.Status.BILL_REQUESTED, CustomerSession.Status.COMPLETED, CustomerSession.Status.CANCELLED] and not want_switch:
        resp = redirect(f"/tables/{table.table_number}/thank-you/?bill_requested=1")
        return _clear_customer_table_session(request, resp, table.id)

    if not current_session or want_switch:
        # Auto-complete stale sessions older than 6 hours
        stale_cutoff = timezone.now() - datetime.timedelta(hours=6)
        table.sessions.filter(
            status=CustomerSession.Status.ACTIVE,
            created_at__lt=stale_cutoff
        ).update(status=CustomerSession.Status.COMPLETED)

        active_sessions = table.sessions.filter(
            status=CustomerSession.Status.ACTIVE
        ).prefetch_related('members').order_by('-created_at')

        target_restaurant = table.restaurant
        if target_restaurant:
            categories = Category.objects.filter(restaurant=target_restaurant, is_active=True).order_by('display_order', 'name')
            items = MenuItem.objects.filter(restaurant=target_restaurant, is_available=True, category__is_active=True).select_related('category')
        else:
            categories = Category.objects.filter(is_active=True).order_by('display_order', 'name')
            items = MenuItem.objects.filter(is_available=True, category__is_active=True).select_related('category')
        restaurant_logo_url = target_restaurant.logo_url if target_restaurant else (settings.STATIC_URL + 'images/default_restaurant_logo.svg')
        if not restaurant_logo_url:
            restaurant_logo_url = settings.STATIC_URL + 'images/default_restaurant_logo.svg'

        restaurant_name = target_restaurant.name if target_restaurant else (getattr(settings, 'RESTAURANT_NAME', 'The Grand Bistro'))

        context = {
            'table': table,
            'active_sessions': active_sessions,
            'active_sessions_count': active_sessions.count(),
            'available_seats_count': table.available_seats_count,
            'occupied_seats_count': table.occupied_seats_count,
            'seats': table.seats.filter(is_active=True).order_by('seat_number'),
            'categories': categories,
            'items': items,
            'restaurant_name': restaurant_name,
            'restaurant_logo_url': restaurant_logo_url,
        }
        if request.GET.get('removed') == '1':
            messages.warning(request, "You have been removed from the dining group by the group leader.")

        resp = render(request, 'tables/session_select.html', context)
        if not current_session:
            resp.delete_cookie(session_cookie_key)
            resp.delete_cookie(member_cookie_key)
        return resp

    # 3. GET Request: Customer has active group session -> Render Menu with Shared Cart
    selected_category = request.GET.get('category', '')
    target_restaurant = table.restaurant
    if target_restaurant:
        categories = Category.objects.filter(restaurant=target_restaurant, is_active=True).order_by('display_order', 'name')
        items = MenuItem.objects.filter(restaurant=target_restaurant, is_available=True, category__is_active=True).select_related('category')
        combos = FoodCombo.objects.filter(restaurant=target_restaurant, is_available=True).prefetch_related('items__menu_item')
    else:
        categories = Category.objects.filter(is_active=True).order_by('display_order', 'name')
        items = MenuItem.objects.filter(is_available=True, category__is_active=True).select_related('category')
        combos = FoodCombo.objects.filter(is_available=True).prefetch_related('items__menu_item')

    cart, _ = SessionCart.objects.get_or_create(session=current_session)
    active_cart_items = cart.items.filter(status=SessionCartItem.Status.ACTIVE).select_related('menu_item', 'added_by', 'combo').order_by('added_at')

    cart_items_list = []
    cart_subtotal = Decimal('0.00')
    for ci in active_cart_items:
        it_total = ci.total_price
        cart_subtotal += it_total
        cart_items_list.append({
            'id': ci.id,
            'menu_item_id': ci.menu_item_id,
            'is_combo': ci.is_combo,
            'combo_id': ci.combo_id,
            'name': (ci.combo_name or (ci.combo.name if ci.combo else 'Combo')) if ci.is_combo else (ci.menu_item.name if ci.menu_item else 'Item'),
            'image_url': (ci.combo.image_url if ci.combo else '') if ci.is_combo else (ci.menu_item.image_url if ci.menu_item else ''),
            'quantity': ci.quantity,
            'unit_price': str(ci.unit_price),
            'total_price': str(it_total),
            'special_notes': ci.special_notes,
            'added_by_id': ci.added_by_id,
            'added_by_name': ci.added_by_name or (ci.added_by.name if ci.added_by else 'Guest'),
            'is_my_item': (current_member and ci.added_by_id == current_member.id),
            'can_edit': (current_member and (ci.added_by_id == current_member.id or current_member.is_leader)),
        })

    tax_rate = Decimal('0.0825')
    service_rate = Decimal('0.05')
    cart_tax = round(cart_subtotal * tax_rate, 2)
    cart_service = round(cart_subtotal * service_rate, 2)
    cart_grand_total = cart_subtotal + cart_tax + cart_service

    session_orders = current_session.orders.exclude(status=Order.Status.CANCELLED).order_by('-created_at')
    active_order = session_orders.exclude(status=Order.Status.COMPLETED).first()
    has_prior_orders = session_orders.exists()

    page_title = f"Menu - Table {table.table_number} • {current_session.session_name} | {getattr(settings, 'RESTAURANT_NAME', 'Restaurant POS')}"

    context = {
        'table': table,
        'current_session': current_session,
        'current_member': current_member,
        'active_members': current_session.active_members,
        'member_count': current_session.active_members.count(),
        'is_leader': current_member.is_leader if current_member else False,
        'can_submit_order': (current_member.can_submit or has_prior_orders) if current_member else False,
        'categories': categories,
        'combos': combos,
        'items': items,
        'selected_category': selected_category,
        'session_orders': session_orders,
        'active_order': active_order,
        'has_prior_orders': has_prior_orders,
        'cart_items_json': json.dumps(cart_items_list),
        'cart_subtotal': cart_subtotal,
        'cart_grand_total': cart_grand_total,
        'cart_items_count': sum(it['quantity'] for it in cart_items_list),
        'session_invoice': current_session.invoices.first(),
        'page_title': page_title,
    }

    resp = render(request, 'tables/customer_order.html', context)
    resp.set_cookie(session_cookie_key, current_session.session_token, max_age=86400)
    if current_member:
        resp.set_cookie(member_cookie_key, current_member.member_token, max_age=86400)
    return resp


# ============================================================================
# REAL-TIME SHARED CART & GROUP MANAGEMENT JSON API ENDPOINTS
# ============================================================================

def api_group_cart_get(request, table_number):
    """Returns current active items in the shared cart and member roster."""
    table = get_dining_table_or_404(request, table_number, is_active=True)
    current_session, current_member = _get_active_session_and_member(request, table)

    if not current_session or not current_member:
        return JsonResponse({'status': 'error', 'message': 'No active group session found.'}, status=403)

    config = RestaurantConfig.get_config(table.restaurant)
    loc_ok, _, _ = verify_table_authorization(request, table, config, customer_session=current_session)
    if not loc_ok:
        return JsonResponse({
            'status': 'error',
            'location_required': True,
            'message': 'Location verification required to access Dine-In cart.',
        }, status=403)

    cart, _ = SessionCart.objects.get_or_create(session=current_session)
    active_items = cart.items.filter(status=SessionCartItem.Status.ACTIVE).select_related('menu_item', 'added_by', 'combo').order_by('added_at')

    items_data = []
    subtotal = Decimal('0.00')

    for item in active_items:
        it_total = item.total_price
        subtotal += it_total
        is_my_item = (item.added_by_id == current_member.id)
        can_edit = is_my_item or current_member.is_leader
        added_name = item.added_by_name or (item.added_by.name if item.added_by else 'Guest')

        items_data.append({
            'id': item.id,
            'menu_item_id': item.menu_item_id,
            'is_combo': item.is_combo,
            'combo_id': item.combo_id,
            'name': (item.combo_name or (item.combo.name if item.combo else 'Combo')) if item.is_combo else (item.menu_item.name if item.menu_item else 'Item'),
            'image_url': (item.combo.image_url if item.combo else '') if item.is_combo else (item.menu_item.image_url if item.menu_item else ''),
            'quantity': item.quantity,
            'unit_price': str(item.unit_price),
            'total_price': str(it_total),
            'special_notes': item.special_notes,
            'added_by_id': item.added_by_id,
            'added_by_name': added_name,
            'is_my_item': is_my_item,
            'can_edit': can_edit,
        })

    tax_rate = Decimal('0.0825')
    service_rate = Decimal('0.05')
    tax_amount = round(subtotal * tax_rate, 2)
    service_amount = round(subtotal * service_rate, 2)
    grand_total = subtotal + tax_amount + service_amount

    has_prior_orders = current_session.orders.exclude(status=Order.Status.CANCELLED).exists()
    can_submit_for_member = current_member.can_submit or has_prior_orders

    members_data = [
        {
            'id': m.id,
            'name': m.name,
            'role': m.role,
            'role_display': m.get_role_display(),
            'is_leader': m.is_leader,
            'is_me': (m.id == current_member.id),
            'can_submit': m.can_submit or has_prior_orders,
            'joined_at': m.joined_at.strftime('%I:%M %p'),
        }
        for m in current_session.active_members
    ]

    return JsonResponse({
        'status': 'success',
        'group_name': current_session.session_name,
        'join_code': current_session.join_code,
        'table_number': table.table_number,
        'has_prior_orders': has_prior_orders,
        'items': items_data,
        'total_items': sum(it['quantity'] for it in items_data),
        'subtotal': str(subtotal),
        'tax_amount': str(tax_amount),
        'service_charge_amount': str(service_amount),
        'grand_total': str(grand_total),
        'members': members_data,
        'member_count': len(members_data),
        'current_member': {
            'id': current_member.id,
            'name': current_member.name,
            'role': current_member.role,
            'is_leader': current_member.is_leader,
            'can_submit': can_submit_for_member,
        }
    })


def api_group_cart_add(request, table_number):
    """Adds or increments an item in the shared cart. Attributed to current_member."""
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Method not allowed.'}, status=405)

    table = get_dining_table_or_404(request, table_number, is_active=True)
    config = RestaurantConfig.get_config(table.restaurant)
    loc_ok, _, _ = verify_table_authorization(request, table, config)
    if not loc_ok:
        return JsonResponse({
            'status': 'error',
            'out_of_location': True,
            'message': 'You are out of the restaurant location, so you cannot scan and order items.',
        }, status=403)
    current_session, current_member = _get_active_session_and_member(request, table)

    if not current_session or not current_member:
        return JsonResponse({'status': 'error', 'message': 'No active group session found.'}, status=403)

    try:
        data = json.loads(request.body) if request.body else request.POST
    except Exception:
        data = request.POST

    try:
        quantity = min(50, max(1, int(data.get('quantity', 1))))
    except (ValueError, TypeError):
        quantity = 1
    special_notes = (data.get('special_notes') or data.get('notes') or '').strip()

    is_combo = bool(data.get('is_combo') or data.get('combo_id'))
    combo_id = data.get('combo_id')
    menu_item_id = data.get('menu_item_id') or data.get('item_id')

    cart, _ = SessionCart.objects.get_or_create(session=current_session)

    if is_combo or combo_id:
        combo_qs = FoodCombo.objects.filter(id=combo_id, is_available=True)
        if table.restaurant:
            combo_qs = combo_qs.filter(Q(restaurant=table.restaurant) | Q(restaurant__isnull=True))
        combo = get_object_or_404(combo_qs)
        with transaction.atomic():
            cart_item = cart.items.select_for_update().filter(
                combo=combo,
                is_combo=True,
                added_by=current_member,
                special_notes=special_notes,
                status=SessionCartItem.Status.ACTIVE
            ).first()

            if cart_item:
                cart_item.quantity += quantity
                cart_item.unit_price_snapshot = combo.price
                cart_item.save(update_fields=['quantity', 'unit_price_snapshot', 'updated_at'])
            else:
                cart_item = cart.items.create(
                    combo=combo,
                    combo_name=combo.name,
                    is_combo=True,
                    added_by=current_member,
                    added_by_name=current_member.name,
                    quantity=quantity,
                    unit_price_snapshot=combo.price,
                    special_notes=special_notes,
                    status=SessionCartItem.Status.ACTIVE
                )

        broadcast_group_cart_update(
            current_session.session_token,
            event_type='cart_updated',
            data={'item_name': combo.name, 'added_by': current_member.name, 'action': 'add'}
        )

        return JsonResponse({
            'status': 'success',
            'message': f"Added {quantity}x {combo.name} combo to shared cart.",
            'item_id': cart_item.id
        })

    item_qs = MenuItem.objects.filter(id=menu_item_id, is_available=True)
    if table.restaurant:
        item_qs = item_qs.filter(Q(restaurant=table.restaurant) | Q(restaurant__isnull=True))
    menu_item = get_object_or_404(item_qs)

    with transaction.atomic():
        cart_item = cart.items.select_for_update().filter(
            menu_item=menu_item,
            is_combo=False,
            added_by=current_member,
            special_notes=special_notes,
            status=SessionCartItem.Status.ACTIVE
        ).first()

        if cart_item:
            cart_item.quantity += quantity
            cart_item.unit_price_snapshot = menu_item.price
            cart_item.save(update_fields=['quantity', 'unit_price_snapshot', 'updated_at'])
        else:
            cart_item = cart.items.create(
                menu_item=menu_item,
                is_combo=False,
                added_by=current_member,
                added_by_name=current_member.name,
                quantity=quantity,
                unit_price_snapshot=menu_item.price,
                special_notes=special_notes,
                status=SessionCartItem.Status.ACTIVE
            )

    broadcast_group_cart_update(
        current_session.session_token,
        event_type='cart_updated',
        data={'item_name': menu_item.name, 'added_by': current_member.name, 'action': 'add'}
    )

    return JsonResponse({
        'status': 'success',
        'message': f"Added {quantity}x {menu_item.name} to shared cart.",
        'item_id': cart_item.id
    })


def api_group_cart_reduce(request, table_number):
    """Decrements or removes an item (menu dish or food combo) in the shared cart. Attributed to current_member."""
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Method not allowed.'}, status=405)

    table = get_dining_table_or_404(request, table_number, is_active=True)
    current_session, current_member = _get_active_session_and_member(request, table)

    if not current_session or not current_member:
        return JsonResponse({'status': 'error', 'message': 'No active group session found.'}, status=403)

    config = RestaurantConfig.get_config(table.restaurant)
    loc_ok, _, _ = verify_table_authorization(request, table, config, customer_session=current_session)
    if not loc_ok:
        return JsonResponse({
            'status': 'error',
            'location_required': True,
            'message': 'Location verification required to modify Dine-In cart.',
        }, status=403)

    try:
        data = json.loads(request.body) if request.body else request.POST
    except Exception:
        data = request.POST

    combo_id = data.get('combo_id')
    menu_item_id = data.get('menu_item_id') or data.get('item_id')

    cart = get_object_or_404(SessionCart, session=current_session)

    with transaction.atomic():
        if combo_id:
            cart_item = cart.items.select_for_update().filter(
                combo_id=combo_id,
                is_combo=True,
                added_by=current_member,
                status=SessionCartItem.Status.ACTIVE
            ).last()
        else:
            cart_item = cart.items.select_for_update().filter(
                menu_item_id=menu_item_id,
                is_combo=False,
                added_by=current_member,
                status=SessionCartItem.Status.ACTIVE
            ).last()

        if not cart_item:
            return JsonResponse({'status': 'error', 'message': 'Item not found in your cart.'}, status=404)

        item_name = cart_item.combo_name if cart_item.is_combo else (cart_item.menu_item.name if cart_item.menu_item else 'Item')

        if cart_item.quantity > 1:
            cart_item.quantity -= 1
            cart_item.save(update_fields=['quantity', 'updated_at'])
            action_desc = 'reduced'
        else:
            cart_item.delete()
            action_desc = 'removed'

    broadcast_group_cart_update(
        current_session.session_token,
        event_type='cart_updated',
        data={'item_name': item_name, 'action': action_desc}
    )

    return JsonResponse({
        'status': 'success',
        'message': f"{item_name} {action_desc} in shared cart."
    })


def api_group_cart_update(request, table_number, item_id):
    """Updates quantity or notes of a shared cart item. Enforces ownership permissions."""
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Method not allowed.'}, status=405)

    table = get_dining_table_or_404(request, table_number, is_active=True)
    current_session, current_member = _get_active_session_and_member(request, table)

    if not current_session or not current_member:
        return JsonResponse({'status': 'error', 'message': 'No active group session found.'}, status=403)

    config = RestaurantConfig.get_config(table.restaurant)
    loc_ok, _, _ = verify_table_authorization(request, table, config, customer_session=current_session)
    if not loc_ok:
        return JsonResponse({
            'status': 'error',
            'location_required': True,
            'message': 'Location verification required to update Dine-In cart.',
        }, status=403)

    cart = get_object_or_404(SessionCart, session=current_session)
    cart_item = get_object_or_404(SessionCartItem, id=item_id, cart=cart, status=SessionCartItem.Status.ACTIVE)

    # Permission check: A regular member cannot edit another member's item
    if cart_item.added_by_id and cart_item.added_by_id != current_member.id and not current_member.is_leader:
        return JsonResponse({
            'status': 'error',
            'message': f"Permission denied: This item was added by {cart_item.added_by_name}. You can only edit your own dishes."
        }, status=403)

    try:
        data = json.loads(request.body) if request.body else request.POST
    except Exception:
        data = request.POST

    try:
        new_qty = int(data.get('quantity', cart_item.quantity))
    except (ValueError, TypeError):
        new_qty = cart_item.quantity

    if new_qty <= 0:
        cart_item.delete()
        action_desc = 'deleted'
    else:
        cart_item.quantity = new_qty
        if 'special_notes' in data:
            cart_item.special_notes = data.get('special_notes', '').strip()
        cart_item.save(update_fields=['quantity', 'special_notes', 'updated_at'])
        action_desc = 'updated'

    broadcast_group_cart_update(
        current_session.session_token,
        event_type='cart_updated',
        data={'item_id': item_id, 'action': action_desc}
    )

    return JsonResponse({'status': 'success', 'message': f'Item {action_desc} successfully.'})


def api_group_cart_remove(request, table_number, item_id):
    """Removes an item from the shared cart. Enforces ownership permissions."""
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Method not allowed.'}, status=405)

    table = get_dining_table_or_404(request, table_number, is_active=True)
    current_session, current_member = _get_active_session_and_member(request, table)

    if not current_session or not current_member:
        return JsonResponse({'status': 'error', 'message': 'No active group session found.'}, status=403)

    config = RestaurantConfig.get_config(table.restaurant)
    loc_ok, _, _ = verify_table_authorization(request, table, config, customer_session=current_session)
    if not loc_ok:
        return JsonResponse({
            'status': 'error',
            'location_required': True,
            'message': 'Location verification required to remove items from Dine-In cart.',
        }, status=403)

    cart = get_object_or_404(SessionCart, session=current_session)
    cart_item = get_object_or_404(SessionCartItem, id=item_id, cart=cart, status=SessionCartItem.Status.ACTIVE)

    # Permission check: A regular member cannot remove another member's item
    if cart_item.added_by_id and cart_item.added_by_id != current_member.id and not current_member.is_leader:
        return JsonResponse({
            'status': 'error',
            'message': f"Permission denied: This item was added by {cart_item.added_by_name}. You can only remove your own dishes."
        }, status=403)

    cart_item.delete()

    broadcast_group_cart_update(
        current_session.session_token,
        event_type='cart_updated',
        data={'item_id': item_id, 'action': 'removed'}
    )

    return JsonResponse({'status': 'success', 'message': 'Item removed from shared cart.'})


def api_group_submit_order(request, table_number):
    """Submits the shared cart to the kitchen. Exclusive to Group Leader / authorized member."""
    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'Method not allowed.'}, status=405)

    table = get_dining_table_or_404(request, table_number, is_active=True)
    current_session, current_member = _get_active_session_and_member(request, table)

    if not current_session or not current_member:
        return JsonResponse({'status': 'error', 'message': 'No active group session found.'}, status=403)

    has_prior_orders = current_session.orders.exclude(status=Order.Status.CANCELLED).exists()
    # Permission check: Leader can submit anytime. When adding extra food (has_prior_orders=True), members don't need leader permission - just add it!
    if not current_member.can_submit and not has_prior_orders:
        leader_name = current_session.leader.name if current_session.leader else "Leader"
        return JsonResponse({
            'status': 'error',
            'message': f"Only the Group Leader ({leader_name}) has permission to send the initial group order to the kitchen."
        }, status=403)

    try:
        data = json.loads(request.body) if request.body else request.POST
    except Exception:
        data = request.POST

    idempotency_key = data.get('idempotency_key', '').strip() or None
    special_instructions = data.get('special_instructions', '').strip()

    if idempotency_key:
        existing = Order.objects.filter(session=current_session, idempotency_key=idempotency_key).first()
        if existing:
            return JsonResponse({
                'status': 'success',
                'order_number': existing.order_number,
                'redirect_url': f"/tables/{table.table_number}/shop/",
                'message': f"Order #{existing.order_number} already submitted."
            })

    cart = get_object_or_404(SessionCart, session=current_session)

    with transaction.atomic():
        locked_table = DiningTable.objects.select_for_update().get(id=table.id)
        locked_table.sync_seats()

        config = RestaurantConfig.get_config(locked_table.restaurant)
        if not config.dine_in_enabled or not config.is_currently_open():
            return JsonResponse({'status': 'error', 'message': 'Dine-in ordering is currently unavailable or restaurant is closed.'}, status=403)
        loc_ok, loc_reason, auth_obj = verify_table_authorization(request, locked_table, config, customer_session=current_session)
        if not loc_ok:
            return JsonResponse({
                'status': 'error',
                'out_of_location': True,
                'location_required': True,
                'message': 'You are out of the restaurant location, so you cannot scan and order items.',
            }, status=403)
        if getattr(config, 'require_fresh_location_on_order', False) and auth_obj and auth_obj.verified_method == TableAuthorization.Method.GPS:
            fresh_sec = int(getattr(config, 'location_freshness_seconds', 120) or 120)
            if (timezone.now() - auth_obj.created_at).total_seconds() > fresh_sec:
                return JsonResponse({
                    'status': 'error',
                    'location_required': True,
                    'fresh_verification_required': True,
                    'message': 'Please re-verify your current location inside the restaurant before sending your order.',
                }, status=403)

        active_cart_items = list(
            cart.items.select_for_update()
            .filter(status=SessionCartItem.Status.ACTIVE)
            .select_related('menu_item', 'added_by', 'combo')
        )
        if not active_cart_items:
            return JsonResponse({'status': 'error', 'message': 'Cannot send empty order. Please add dishes to cart.'}, status=400)

        # Seat allocation on order submission if not already allocated
        has_seats = current_session.seat_allocations.filter(status='ACTIVE').exists()
        if not has_seats:
            available_seats = list(locked_table.seats.select_for_update().filter(
                is_active=True,
                status=RestaurantSeat.Status.AVAILABLE
            ).order_by('seat_number'))

            alloc_count = max(current_session.guest_count, current_session.active_members.count(), 1)
            if len(available_seats) < alloc_count:
                return JsonResponse({
                    'status': 'error',
                    'message': f"Only {len(available_seats)} seat(s) remain available at {locked_table.display_name}, cannot seat {alloc_count} guest(s)."
                }, status=400)
            to_allocate = available_seats[:alloc_count]

            for seat in to_allocate:
                seat.status = RestaurantSeat.Status.OCCUPIED
                seat.save(update_fields=['status', 'updated_at'])

                SessionSeatAllocation.objects.create(
                    session=current_session,
                    seat=seat,
                    status=SessionSeatAllocation.AllocationStatus.ACTIVE
                )

                SeatAuditLog.objects.create(
                    seat=seat,
                    action="ALLOCATE",
                    session=current_session,
                    previous_status=RestaurantSeat.Status.AVAILABLE,
                    new_status=RestaurantSeat.Status.OCCUPIED,
                    reason=f"Group order submitted for {current_session.session_name} ({current_member.name})"
                )

            locked_table.sync_status()

        existing_order = current_session.orders.exclude(
            status__in=[Order.Status.COMPLETED, Order.Status.CANCELLED, Order.Status.REJECTED]
        ).order_by('created_at').first()

        from orders.models import OrderBatch
        from django.db.models import Max

        if existing_order:
            order = existing_order
            has_prior = True
            order.has_unseen_extra = True
            if special_instructions:
                if order.special_instructions:
                    order.special_instructions = f"{order.special_instructions}\nExtra: {special_instructions}".strip()
                else:
                    order.special_instructions = special_instructions
            if order.status in [Order.Status.READY, Order.Status.SERVED, Order.Status.COLLECTED, Order.Status.OUT_FOR_SERVING, Order.Status.PICKUP_ACCEPTED]:
                order.status = Order.Status.PARTIALLY_SERVED if order.status == Order.Status.SERVED else Order.Status.PARTIALLY_READY
            order.save()
            next_batch_num = (order.batches.aggregate(m=Max('batch_number'))['m'] or 1) + 1
            batch = OrderBatch.objects.create(
                order=order,
                restaurant=order.restaurant or locked_table.restaurant,
                session=current_session,
                batch_number=next_batch_num,
                batch_type=OrderBatch.BatchType.ADDITIONAL,
                status=Order.Status.RECEIVED,
                submitted_by_name=current_member.name,
                special_instructions=special_instructions,
                received_at=timezone.now(),
            )
        else:
            has_prior = False
            order = Order.objects.create(
                order_type=Order.OrderType.DINE_IN,
                table=locked_table,
                restaurant=locked_table.restaurant,
                session=current_session,
                customer_name=current_session.customer_name,
                customer_phone=current_session.customer_phone,
                status=Order.Status.PLACED,
                idempotency_key=idempotency_key,
                special_instructions=special_instructions,
                has_unseen_extra=False
            )
            batch = OrderBatch.objects.create(
                order=order,
                restaurant=order.restaurant or locked_table.restaurant,
                session=current_session,
                batch_number=1,
                batch_type=OrderBatch.BatchType.INITIAL,
                status=Order.Status.RECEIVED,
                submitted_by_name=current_member.name,
                special_instructions=special_instructions,
                received_at=timezone.now(),
            )

        for ci in active_cart_items:
            owner_name = ci.added_by_name or (ci.added_by.name if ci.added_by else 'Guest')
            oi = None
            if ci.is_combo and ci.combo:
                first_dish = ci.combo.items.first()
                fallback_menu_item = first_dish.menu_item if first_dish else MenuItem.objects.first()
                oi = OrderItem.objects.create(
                    order=order,
                    batch=batch,
                    batch_number=batch.batch_number,
                    menu_item=fallback_menu_item,
                    combo=ci.combo,
                    combo_name=ci.combo_name or ci.combo.name,
                    is_combo_header=True,
                    quantity=ci.quantity,
                    initial_quantity=0 if has_prior else ci.quantity,
                    extra_quantity=ci.quantity if has_prior else 0,
                    is_extra=has_prior,
                    unit_price=ci.unit_price,
                    special_notes=ci.special_notes,
                    added_by_member=ci.added_by,
                    added_by_name=owner_name,
                    status=OrderItem.ItemStatus.PENDING
                )
                for c_item in ci.combo.items.all():
                    OrderItem.objects.create(
                        order=order,
                        batch=batch,
                        batch_number=batch.batch_number,
                        menu_item=c_item.menu_item,
                        combo=ci.combo,
                        combo_name=ci.combo_name or ci.combo.name,
                        is_combo_component=True,
                        quantity=c_item.quantity * ci.quantity,
                        initial_quantity=0 if has_prior else (c_item.quantity * ci.quantity),
                        extra_quantity=(c_item.quantity * ci.quantity) if has_prior else 0,
                        is_extra=has_prior,
                        unit_price=Decimal('0.00'),
                        special_notes=ci.special_notes,
                        added_by_member=ci.added_by,
                        added_by_name=owner_name,
                        status=OrderItem.ItemStatus.PENDING
                    )
            else:
                oi = OrderItem.objects.create(
                    order=order,
                    batch=batch,
                    batch_number=batch.batch_number,
                    menu_item=ci.menu_item,
                    quantity=ci.quantity,
                    initial_quantity=0 if has_prior else ci.quantity,
                    extra_quantity=ci.quantity if has_prior else 0,
                    is_extra=has_prior,
                    unit_price=ci.menu_item.price,
                    special_notes=ci.special_notes,
                    added_by_member=ci.added_by,
                    added_by_name=owner_name,
                    status=OrderItem.ItemStatus.PENDING
                )

            if has_prior:
                from orders.models import ExtraFoodOrderLog
                item_title = ci.combo_name or ci.combo.name if (ci.is_combo and ci.combo) else ci.menu_item.name
                unit_p = ci.unit_price if (ci.is_combo and ci.combo) else ci.menu_item.price
                ExtraFoodOrderLog.objects.create(
                    order=order,
                    order_item=oi,
                    table=locked_table,
                    table_name=locked_table.table_number,
                    session_name=current_session.session_name,
                    item_name=item_title,
                    quantity=ci.quantity,
                    unit_price=unit_p,
                    total_price=unit_p * ci.quantity,
                    added_by_name=owner_name,
                    special_notes=ci.special_notes,
                    is_seen=False
                )

            ci.status = SessionCartItem.Status.SUBMITTED
            ci.save(update_fields=['status', 'updated_at'])

        order.calculate_totals(save=True)

        history_note = (
            f"Extra food added by {current_member.name} ({current_session.session_name}) - Order #{order.order_number}"
            if has_prior else
            f"Group order #{order.order_number} submitted by {current_member.name} ({current_session.session_name})"
        )
        OrderStatusHistory.objects.create(
            order=order,
            from_status=order.status,
            to_status=order.status,
            notes=history_note
        )

        invoice, _ = Invoice.objects.get_or_create(
            session=current_session,
            defaults={
                'table': locked_table,
                'invoice_type': Invoice.InvoiceType.SESSION_BILL,
                'customer_name': current_session.customer_name,
                'customer_phone': current_session.customer_phone,
            }
        )
        invoice.recalculate(save=True)

        from orders.services import register_new_order_submission
        register_new_order_submission(order, batch=batch, actor_name=current_member.name)

    broadcast_table_occupancy_event(locked_table.restaurant_id, table=locked_table, event_type='seat_allocated')

    broadcast_group_cart_update(
        current_session.session_token,
        event_type='order_submitted',
        data={
            'order_id': order.id,
            'order_number': order.order_number,
            'tracking_url': f"/tables/{table.table_number}/order/{order.id}/status/",
            'redirect_url': f"/tables/{table.table_number}/shop/",
        }
    )

    return JsonResponse({
        'status': 'success',
        'order_id': order.id,
        'order_number': order.order_number,
        'tracking_url': f"/tables/{table.table_number}/order/{order.id}/status/",
        'redirect_url': f"/tables/{table.table_number}/shop/",
        'message': f"Order #{order.order_number} sent to kitchen!"
    })


def api_group_cart_sync(request, table_number):
    """Lightweight real-time polling fallback endpoint."""
    table = get_dining_table_or_404(request, table_number, is_active=True)
    current_session, current_member = _get_active_session_and_member(request, table)

    if not current_session or not current_member:
        return JsonResponse({
            'status': 'removed',
            'message': 'You are no longer in an active dining group.',
            'redirect_url': f"/tables/{table.table_number}/order/?switch=1&removed=1"
        }, status=200)

    if current_session.status in [CustomerSession.Status.BILL_REQUESTED, CustomerSession.Status.COMPLETED, CustomerSession.Status.CANCELLED]:
        return JsonResponse({
            'status': 'bill_requested',
            'bill_requested': True,
            'message': 'Welcome back! Your bill will arrive at your table within 5 mins. After collecting your bill, go and pay your amount to cashiers.',
            'redirect_url': f"/tables/{table.table_number}/thank-you/?bill_requested=1"
        }, status=200)

    config = RestaurantConfig.get_config(table.restaurant)
    loc_ok, _, _ = verify_table_authorization(request, table, config, customer_session=current_session)
    if not loc_ok:
        return JsonResponse({
            'status': 'location_required',
            'location_required': True,
            'message': 'Location verification required.',
        }, status=403)

    cart, _ = SessionCart.objects.get_or_create(session=current_session)
    active_items = cart.items.filter(status=SessionCartItem.Status.ACTIVE).select_related('menu_item', 'combo', 'added_by').order_by('added_at')

    items_data = []
    subtotal = Decimal('0.00')

    for item in active_items:
        subtotal += item.total_price
        item_name = (
            item.combo_name or (item.combo.name if item.combo else 'Combo Meal')
            if item.is_combo
            else (item.menu_item.name if item.menu_item else 'Item')
        )
        items_data.append({
            'id': item.id,
            'menu_item_id': item.menu_item_id,
            'combo_id': item.combo_id,
            'is_combo': item.is_combo,
            'name': item_name,
            'quantity': item.quantity,
            'unit_price': str(item.unit_price),
            'total_price': str(item.total_price),
            'special_notes': item.special_notes,
            'added_by_name': item.added_by_name or (item.added_by.name if item.added_by else 'Guest'),
            'is_my_item': (item.added_by_id == current_member.id),
            'can_edit': (item.added_by_id == current_member.id) or current_member.is_leader,
        })

    from superadmin.models import RestaurantConfig
    rest_cfg = RestaurantConfig.get_config(table.restaurant)
    tax_rate = rest_cfg.tax_rate if rest_cfg else Decimal('0.0825')
    service_rate = rest_cfg.service_charge_rate if rest_cfg else Decimal('0.05')
    tax_amount = round(subtotal * tax_rate, 2)
    service_amount = round(subtotal * service_rate, 2)
    grand_total = subtotal + tax_amount + service_amount

    has_active_orders = current_session.orders.exclude(status=Order.Status.CANCELLED).exists()
    return JsonResponse({
        'status': 'success',
        'session_token': current_session.session_token,
        'group_name': current_session.session_name,
        'join_code': current_session.join_code,
        'items': items_data,
        'total_items': sum(it['quantity'] for it in items_data),
        'subtotal': str(subtotal),
        'grand_total': str(grand_total),
        'member_count': current_session.active_members.count(),
        'is_leader': current_member.is_leader,
        'can_submit': current_member.can_submit or has_active_orders,
        'has_active_orders': has_active_orders,
    })


def api_group_members(request, table_number):
    """Returns active group member roster."""
    table = get_dining_table_or_404(request, table_number, is_active=True)
    current_session, current_member = _get_active_session_and_member(request, table)

    if not current_session or not current_member:
        return JsonResponse({'status': 'error', 'message': 'No active group.'}, status=403)

    has_active_orders = current_session.orders.exclude(status=Order.Status.CANCELLED).exists()
    members_data = [
        {
            'id': m.id,
            'name': m.name,
            'role': m.role,
            'role_display': m.get_role_display(),
            'is_leader': m.is_leader,
            'is_me': (m.id == current_member.id),
            'can_submit': m.can_submit or has_active_orders,
            'joined_at': m.joined_at.strftime('%I:%M %p'),
        }
        for m in current_session.active_members
    ]
    return JsonResponse({
        'status': 'success',
        'members': members_data,
        'member_count': len(members_data),
        'guest_count': current_session.guest_count,
        'join_code': current_session.join_code,
        'group_name': current_session.session_name,
        'is_leader': current_member.is_leader
    })


@require_POST
def api_group_member_remove(request, table_number, member_id):
    """Allows the group leader to remove a non-leader member from the active dining group."""
    table = get_dining_table_or_404(request, table_number, is_active=True)
    current_session, current_member = _get_active_session_and_member(request, table)

    if not current_session or not current_member:
        return JsonResponse({'status': 'error', 'message': 'No active session or member found.'}, status=403)

    if not current_member.is_leader:
        return JsonResponse({'status': 'error', 'message': 'Only the Group Leader can remove members.'}, status=403)

    target_member = current_session.members.filter(id=member_id, is_active=True).first()
    if not target_member:
        return JsonResponse({'status': 'error', 'message': 'Member not found or already inactive.'}, status=404)

    if target_member.id == current_member.id or target_member.is_leader:
        return JsonResponse({'status': 'error', 'message': 'The Group Leader cannot be removed.'}, status=400)

    target_member.is_active = False
    target_member.save(update_fields=['is_active'])

    # Remove unsubmitted cart items from shared cart
    SessionCartItem.objects.filter(
        cart__session=current_session,
        added_by=target_member,
        status=SessionCartItem.Status.ACTIVE
    ).delete()

    broadcast_group_cart_update(
        current_session.session_token,
        event_type='member_removed',
        data={
            'member_id': target_member.id,
            'member_token': target_member.member_token,
            'member_name': target_member.name,
            'removed_by': current_member.name,
            'active_count': current_session.active_members.count(),
        }
    )
    broadcast_group_cart_update(
        current_session.session_token,
        event_type='cart_updated',
        data={'member_name': target_member.name, 'action': 'removed'}
    )

    return JsonResponse({
        'status': 'success',
        'message': f"{target_member.name} has been removed from {current_session.session_name}.",
        'member_id': target_member.id,
        'member_name': target_member.name,
        'member_count': current_session.active_members.count(),
        'guest_count': current_session.guest_count
    })


@require_POST
def customer_leave_group(request, table_number):
    """Allows a member to leave their current group."""
    table = get_dining_table_or_404(request, table_number, is_active=True)
    current_session, current_member = _get_active_session_and_member(request, table)

    if current_member:
        current_member.is_active = False
        current_member.save(update_fields=['is_active'])

        if current_session:
            broadcast_group_cart_update(
                current_session.session_token,
                event_type='member_updated',
                data={'member_name': current_member.name, 'action': 'left'}
            )

    resp = redirect(f"/tables/{table.table_number}/order/?switch=1")
    resp.delete_cookie(f'rms_session_{table.id}')
    resp.delete_cookie(f'rms_member_{table.id}')
    if f'table_{table.id}_session_token' in request.session:
        del request.session[f'table_{table.id}_session_token']
    if f'table_{table.id}_member_token' in request.session:
        del request.session[f'table_{table.id}_member_token']
    return resp


def customer_leave_session(request, table_number):
    """Allows guest to exit their current session to start fresh or join another group."""
    table = get_dining_table_or_404(request, table_number, is_active=None)
    session_cookie_key = f'rms_session_{table.id}'
    member_cookie_key = f'rms_member_{table.id}'

    if f'table_{table.id}_session_token' in request.session:
        del request.session[f'table_{table.id}_session_token']
    if f'table_{table.id}_member_token' in request.session:
        del request.session[f'table_{table.id}_member_token']

    messages.info(request, "You have left the session. You can now start a new bill or join another.")
    resp = redirect(f"/tables/{table.table_number}/order/?switch=1")
    resp.delete_cookie(session_cookie_key)
    resp.delete_cookie(member_cookie_key)
    return resp



def customer_request_bill(request, table_number, session_token):
    """
    Step 1 & 2: Customer clicks Request for Bill on mobile ordering page.
    1. Identify active session, table, and customer group.
    2. Recalculate invoice / outstanding bill amount.
    3. Check for existing active bill request (prevent duplicate requests).
    4. Create a BillRequest record in the database.
    5. Show confirmation message to customer:
       'Your bill request has been sent successfully. Our staff will assist you shortly.'
    """
    table = get_dining_table_or_404(request, table_number, is_active=None)
    session = get_object_or_404(CustomerSession, table=table, session_token=session_token)

    if session.status in [CustomerSession.Status.COMPLETED, CustomerSession.Status.CANCELLED]:
        messages.info(request, "This customer session is already completed or closed.")
        return redirect('tables:customer_order', table_number=table.table_number)

    # Determine restaurant tenant from table, session, or server
    from accounts.models import Restaurant
    first_ord = session.orders.exclude(status=Order.Status.CANCELLED).first()
    restaurant = (
        getattr(table, 'restaurant', None)
        or getattr(session, 'restaurant', None)
        or (first_ord.server.restaurant if (first_ord and first_ord.server and first_ord.server.restaurant) else None)
        or Restaurant.objects.filter(status=Restaurant.RestaurantStatus.ACTIVE).first()
    )
    if restaurant:
        if getattr(table, 'restaurant', None) is None:
            table.restaurant = restaurant
            table.save(update_fields=['restaurant'])
        if getattr(session, 'restaurant', None) is None:
            session.restaurant = restaurant
            session.save(update_fields=['restaurant'])

    # Ensure invoice is up to date and linked to restaurant
    invoice, _ = Invoice.objects.get_or_create(
        session=session,
        defaults={
            'table': table,
            'restaurant': restaurant,
            'invoice_type': Invoice.InvoiceType.SESSION_BILL
        }
    )
    if not invoice.restaurant and restaurant:
        invoice.restaurant = restaurant
    invoice.recalculate(save=True)

    from billing.models import BillRequest

    # Step 2: Prevent duplicate bill requests
    active_req = BillRequest.objects.filter(
        session=session,
        status__in=[
            BillRequest.Status.PENDING,
            BillRequest.Status.ACCEPTED,
            BillRequest.Status.BILL_GENERATED,
            BillRequest.Status.PAYMENT_PENDING,
            BillRequest.Status.PARTIALLY_PAID,
        ]
    ).first()

    if active_req:
        session.status = CustomerSession.Status.BILL_REQUESTED
        session.save(update_fields=['status'])
        session.release_seats(reason="Customer requested bill")
        table.sync_status()
        if active_req.status == BillRequest.Status.ACCEPTED:
            staff_name = active_req.accepted_by.get_full_name() or active_req.accepted_by.username if active_req.accepted_by else "Staff"
            messages.info(request, f"Your bill request has already been accepted by {staff_name}. Staff will assist you shortly.")
        elif active_req.status == BillRequest.Status.PENDING:
            messages.info(request, f"Your bill request ({active_req.request_number}) has already been sent. Our staff will assist you shortly.")
        else:
            messages.info(request, f"Your bill request ({active_req.request_number}) status is {active_req.get_status_display()}.")
    else:
        # Create unique BillRequest
        bill_req = BillRequest.objects.create(
            restaurant=restaurant,
            table=table,
            session=session,
            invoice=invoice,
            total_amount=invoice.total_amount,
            paid_amount=invoice.total_paid,
            balance_due=invoice.balance_due,
            status=BillRequest.Status.PENDING,
        )
        session.status = CustomerSession.Status.BILL_REQUESTED
        session.save(update_fields=['status'])
        session.release_seats(reason="Customer requested bill")
        table.sync_status()

        messages.success(request, "Welcome back! Your bill will arrive at your table within 5 mins. After collecting your bill, go and pay your amount to cashiers.")

    redirect_dest = f'/tables/{table.table_number}/thank-you/?bill_requested=1'

    broadcast_group_cart_update(
        session.session_token,
        event_type='bill_requested',
        data={
            'redirect_url': redirect_dest,
            'message': 'Welcome back! Your bill will arrive at your table within 5 mins. After collecting your bill, go and pay your amount to cashiers.'
        }
    )

    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        resp = JsonResponse({
            'status': 'success',
            'message': 'Welcome back! Your bill will arrive at your table within 5 mins. After collecting your bill, go and pay your amount to cashiers.',
            'redirect_url': redirect_dest
        })
    else:
        resp = redirect(redirect_dest)

    return _clear_customer_table_session(request, resp, table.id)


def customer_pay_bill(request, table_number, session_token):
    """Customer group bill & split share portal; authenticates active session/staff and verifies online signatures."""
    table = get_dining_table_or_404(request, table_number, is_active=None)
    session = get_object_or_404(CustomerSession, table=table, session_token=session_token)
    current_session, current_member = _get_active_session_and_member(request, table)

    # Ensure caller is an active session participant, holds matching cookie/session token, or is tenant staff
    user = getattr(request, 'user', None)
    is_staff = bool(user and getattr(user, 'is_authenticated', False) and (user.is_superuser or (user.role != User.Role.CUSTOMER and user.restaurant_id == table.restaurant_id)))
    has_session_token = bool(
        (current_session and current_session.id == session.id)
        or request.COOKIES.get(f'rms_session_{table.id}') == session_token
        or (hasattr(request, 'session') and request.session.get(f'table_{table.id}_session_token') == session_token)
    )
    if not is_staff and not has_session_token:
        return JsonResponse({'error': 'Unauthorized session access.'}, status=403) if request.headers.get('X-Requested-With') == 'XMLHttpRequest' else redirect('tables:customer_order', table_number=table.table_number)

    invoice, _ = Invoice.objects.get_or_create(
        session=session,
        defaults={
            'restaurant': table.restaurant or session.restaurant,
            'table': table,
            'invoice_type': Invoice.InvoiceType.SESSION_BILL,
        }
    )
    if not invoice.restaurant and (table.restaurant or session.restaurant):
        invoice.restaurant = table.restaurant or session.restaurant
        invoice.save(update_fields=['restaurant'])
    invoice.recalculate(save=True)

    member_name = current_member.name if current_member else (request.GET.get('member_name') or session.customer_name or 'Guest')
    my_items = []
    my_subtotal = Decimal('0.00')
    session_orders = session.orders.exclude(status=Order.Status.CANCELLED).prefetch_related('items__menu_item')
    for ord_obj in session_orders:
        for it in ord_obj.items.exclude(status=OrderItem.ItemStatus.CANCELLED):
            if (current_member and it.added_by_member_id == current_member.id) or it.added_by_name == member_name:
                my_items.append(it)
                my_subtotal += it.total_price

    ratio = (my_subtotal / session.subtotal) if session.subtotal > Decimal('0.00') else Decimal('0.00')
    my_tax = round(invoice.tax_amount * ratio, 2)
    my_service = round(invoice.service_charge_amount * ratio, 2)
    my_share_total = my_subtotal + my_tax + my_service
    my_paid = invoice.payments.filter(
        status=Payment.Status.COMPLETED
    ).filter(
        Q(allocated_member=current_member) | Q(paid_by_name=member_name)
    ).aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
    my_balance_due = max(Decimal('0.00'), my_share_total - my_paid)

    active_member_count = max(1, session.active_members.count() if session.active_members.exists() else session.guest_count)
    equal_share = round(invoice.total_amount / Decimal(active_member_count), 2)
    equal_balance_due = max(Decimal('0.00'), equal_share - my_paid)

    if request.method == 'POST':
        if invoice.status == Invoice.Status.MERGED or invoice.consolidated_bill_id:
            messages.error(request, "This bill has been merged into a consolidated invoice. Please ask the cashier for assistance.")
            return redirect('tables:customer_shop', table_number=table.table_number)

        payment_method = request.POST.get('payment_method', Payment.PaymentMethod.UPI)
        split_type = request.POST.get('split_type', 'FULL')
        if payment_method not in Payment.PaymentMethod.values:
            messages.error(request, "Invalid payment method.")
            return redirect('tables:customer_pay_bill', table_number=table.table_number, session_token=session.session_token)

        is_staff_actor = bool(
            request.user.is_authenticated and (
                request.user.is_superuser or (
                    getattr(request.user, 'role', None) != User.Role.CUSTOMER
                    and (invoice.restaurant_id or table.restaurant_id)
                    and getattr(request.user, 'restaurant_id', None) == (invoice.restaurant_id or table.restaurant_id)
                )
            )
        )
        if payment_method == Payment.PaymentMethod.CASH and not is_staff_actor:
            messages.error(request, "Cash and counter card payments must be recorded by restaurant staff.")
            return redirect('tables:customer_pay_bill', table_number=table.table_number, session_token=session.session_token)

        # Fail-closed check for gateway payments
        from billing.razorpay_service import verify_razorpay_payment_signature, is_razorpay_configured
        rp_order_id = (request.POST.get('razorpay_order_id') or '').strip()
        rp_payment_id = (request.POST.get('razorpay_payment_id') or '').strip()
        rp_signature = (request.POST.get('razorpay_signature') or '').strip()
        requires_gateway_sig = (
            payment_method == Payment.PaymentMethod.ONLINE
            or bool(rp_payment_id or rp_signature)
            or (is_razorpay_configured() and not is_staff_actor)
        )
        sig_verified = False

        if requires_gateway_sig:
            if not verify_razorpay_payment_signature(rp_order_id, rp_payment_id, rp_signature):
                messages.error(request, "Online payment could not be verified. Please complete gateway checkout or pay at the cashier counter.")
                return redirect('tables:customer_pay_bill', table_number=table.table_number, session_token=session.session_token)
            sig_verified = True
            tx_ref = rp_payment_id
        else:
            tx_ref = request.POST.get('tx_ref', f"ONLINE-{uuid_str()[:8].upper()}")

        with transaction.atomic():
            locked_invoice = Invoice.objects.select_for_update().get(id=invoice.id)
            if locked_invoice.status == Invoice.Status.MERGED or locked_invoice.consolidated_bill_id:
                messages.error(request, "This bill has been merged into a consolidated invoice.")
                return redirect('tables:customer_shop', table_number=table.table_number)
            if locked_invoice.balance_due <= Decimal('0.00'):
                messages.info(request, "This bill is already fully settled.")
                return redirect('tables:customer_pay_bill', table_number=table.table_number, session_token=session.session_token)
            if rp_payment_id and Payment.objects.filter(gateway_payment_id=rp_payment_id).exists():
                messages.info(request, "This payment reference was already recorded.")
                return redirect('tables:customer_pay_bill', table_number=table.table_number, session_token=session.session_token)

            try:
                amount = Decimal(request.POST.get('amount', str(locked_invoice.balance_due)))
            except Exception:
                amount = locked_invoice.balance_due
            amount = min(max(Decimal('0.01'), amount), locked_invoice.balance_due)

            Payment.objects.create(
                restaurant=locked_invoice.restaurant or table.restaurant or session.restaurant,
                invoice=locked_invoice,
                payment_method=payment_method,
                amount=amount,
                tendered_amount=amount,
                change_returned=Decimal('0.00'),
                transaction_reference=tx_ref,
                gateway_provider='RAZORPAY' if sig_verified else '',
                gateway_order_id=rp_order_id[:120],
                gateway_payment_id=rp_payment_id[:120],
                gateway_signature_verified=sig_verified,
                status=Payment.Status.COMPLETED,
                paid_by_name=member_name,
                split_type=split_type,
                allocated_member=current_member
            )
            locked_invoice.recalculate(save=True)
            invoice = locked_invoice

        broadcast_group_cart_update(
            session.session_token,
            event_type='payment_received',
            data={
                'paid_by': member_name,
                'amount': str(amount),
                'split_type': split_type,
                'balance_due': str(invoice.balance_due),
                'is_paid': (invoice.status == Invoice.Status.PAID)
            }
        )

        # Payment does NOT release the table automatically (per requirement 18)
        if invoice.status == Invoice.Status.PAID:
            messages.success(request, f"Payment of ₹{amount} received from {member_name}! Group bill is paid in full.")
        else:
            messages.success(request, f"Payment of ₹{amount} received from {member_name} ({split_type.replace('_', ' ').title()}). Remaining balance due: ₹{invoice.balance_due}")

        return redirect('tables:customer_shop', table_number=table.table_number)

    return render(request, 'tables/customer_payment.html', {
        'table': table,
        'session': session,
        'invoice': invoice,
        'current_member': current_member,
        'member_name': member_name,
        'my_items': my_items,
        'my_subtotal': my_subtotal,
        'my_share_total': my_share_total,
        'my_paid': my_paid,
        'my_balance_due': my_balance_due,
        'active_member_count': active_member_count,
        'equal_share': equal_share,
        'equal_balance_due': equal_balance_due,
    })


def customer_shop(request, table_number):
    """
    Dedicated Customer Shop Page for mobile QR ordering.
    Displays submitted items attributed to group members, kitchen status, bill, and split options.
    """
    table, revoked_resp = _resolve_table_with_revocation(request, table_number, is_active=True)
    if revoked_resp is not None:
        return revoked_resp
    current_session, current_member = _get_active_session_and_member(request, table)
    session_cookie_key = f'rms_session_{table.id}'
    member_cookie_key = f'rms_member_{table.id}'

    if not current_session or not current_member:
        messages.warning(request, "You have been removed from the dining group by the group leader.")
        token_param = f"&token={table.qr_token}" if getattr(table, 'qr_token', None) else ""
        resp = redirect(f"/tables/{table.table_number}/order/?switch=1&removed=1{token_param}")
        return _clear_customer_table_session(request, resp, table.id)

    if current_session.status in [CustomerSession.Status.BILL_REQUESTED, CustomerSession.Status.COMPLETED, CustomerSession.Status.CANCELLED]:
        resp = redirect(f"/tables/{table.table_number}/thank-you/?bill_requested=1")
        return _clear_customer_table_session(request, resp, table.id)

    config = RestaurantConfig.get_config(table.restaurant)
    loc_ok, _, _ = verify_table_authorization(request, table, config, customer_session=current_session)
    if not loc_ok:
        token_param = f"?token={table.qr_token}" if getattr(table, 'qr_token', None) else ""
        return redirect(f"/tables/{table.table_number}/order/{token_param}")

    # 1. Fetch orders strictly belonging to this customer session
    session_orders = current_session.orders.select_related('accepted_by', 'table').prefetch_related('items__menu_item', 'items__added_by_member').order_by('created_at')

    initial_order = session_orders.first()
    additional_orders = list(session_orders)[1:] if session_orders.count() > 1 else []

    # 2. Consolidated active items summary
    consolidated_items = []
    item_map = {}
    for ord_obj in session_orders:
        for it in ord_obj.items.all():
            if it.status != OrderItem.ItemStatus.CANCELLED:
                key = (it.menu_item_id, it.added_by_name or '')
                if key not in item_map:
                    item_map[key] = {
                        'menu_item': it.menu_item,
                        'total_quantity': 0,
                        'unit_price': it.unit_price,
                        'total_price': Decimal('0.00'),
                        'order_numbers': set(),
                        'statuses': [],
                        'added_by_name': it.added_by_name or 'Group Member',
                    }
                item_map[key]['total_quantity'] += it.quantity
                item_map[key]['total_price'] += it.total_price
                item_map[key]['order_numbers'].add(ord_obj.order_number)
                item_map[key]['statuses'].append(it.get_status_display())

    for key, data in item_map.items():
        data['orders_ref'] = ", ".join(sorted(data['order_numbers']))
        data['status_summary'] = ", ".join(sorted(set(data['statuses'])))
        consolidated_items.append(data)

    # 3. Overall tracking progress
    active_order = session_orders.exclude(status__in=[Order.Status.COMPLETED, Order.Status.CANCELLED]).last()
    if not active_order and session_orders.exists():
        active_order = session_orders.last()

    overall_step = 1
    chef_name = None
    is_ready = False
    serving_countdown = 0

    if active_order:
        if active_order.status in [Order.Status.SERVED, Order.Status.COMPLETED]:
            overall_step = 5
        elif active_order.status == Order.Status.READY:
            overall_step = 4
            is_ready = True
            serving_countdown = active_order.serving_countdown_remaining_seconds
        elif active_order.status in [Order.Status.PREPARING, 'IN_KITCHEN'] or active_order.cooking_started_at is not None:
            overall_step = 3
        elif active_order.status == Order.Status.ACCEPTED or active_order.accepted_by is not None:
            overall_step = 2
            chef_name = active_order.accepted_by_name

    # 4. Invoice & Billing
    invoice, _ = Invoice.objects.get_or_create(
        session=current_session,
        defaults={
            'table': table,
            'invoice_type': Invoice.InvoiceType.SESSION_BILL,
            'customer_name': current_session.customer_name,
            'customer_phone': current_session.customer_phone,
        }
    )
    invoice.recalculate(save=True)

    # Calculate personal share for this member
    member_name = current_member.name if current_member else (current_session.customer_name or 'Guest')
    my_subtotal = Decimal('0.00')
    for ord_obj in session_orders:
        for it in ord_obj.items.exclude(status=OrderItem.ItemStatus.CANCELLED):
            if (current_member and it.added_by_member_id == current_member.id) or it.added_by_name == member_name:
                my_subtotal += it.total_price

    ratio = (my_subtotal / current_session.subtotal) if current_session.subtotal > Decimal('0.00') else Decimal('0.00')
    my_tax = round(invoice.tax_amount * ratio, 2)
    my_service = round(invoice.service_charge_amount * ratio, 2)
    my_share_total = my_subtotal + my_tax + my_service
    my_paid = invoice.payments.filter(
        status=Payment.Status.COMPLETED
    ).filter(
        Q(allocated_member=current_member) | Q(paid_by_name=member_name)
    ).aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
    my_balance_due = max(Decimal('0.00'), my_share_total - my_paid)

    active_member_count = max(1, current_session.active_members.count() if current_session.active_members.exists() else current_session.guest_count)
    equal_share_total = round(invoice.total_amount / Decimal(active_member_count), 2)
    equal_balance_due = max(Decimal('0.00'), equal_share_total - my_paid)

    restaurant_name = getattr(settings, 'RESTAURANT_NAME', 'Restaurant POS')
    page_title = f"Shop • Table {table.table_number} ({current_session.session_name}) | {restaurant_name}"

    context = {
        'table': table,
        'current_session': current_session,
        'current_member': current_member,
        'active_members': current_session.active_members,
        'member_count': active_member_count,
        'session_orders': session_orders,
        'initial_order': initial_order,
        'additional_orders': additional_orders,
        'consolidated_items': consolidated_items,
        'active_order': active_order,
        'overall_step': overall_step,
        'chef_name': chef_name,
        'is_ready': is_ready,
        'serving_countdown': serving_countdown,
        'invoice': invoice,
        'my_subtotal': my_subtotal,
        'my_share_total': my_share_total,
        'my_paid': my_paid,
        'my_balance_due': my_balance_due,
        'equal_share_total': equal_share_total,
        'equal_balance_due': equal_balance_due,
        'bill_request': BillRequest.objects.filter(session=current_session).order_by('-requested_at').first(),
        'page_title': page_title,
        'RESTAURANT_NAME': restaurant_name,
    }

    resp = render(request, 'tables/customer_shop.html', context)
    resp.set_cookie(session_cookie_key, current_session.session_token, max_age=86400)
    if current_member:
        resp.set_cookie(member_cookie_key, current_member.member_token, max_age=86400)
    return resp


def api_customer_shop_live(request, table_number):
    """
    Real-time polling endpoint for the customer Shop & Order Tracking page.
    Returns full 8-stage progress, batches, ETA/delay notice, and items.
    """
    from orders.services import serialize_order_live_payload

    table = get_dining_table_or_404(request, table_number, is_active=True)
    current_session, current_member = _get_active_session_and_member(request, table)

    if not current_session or not current_member:
        return JsonResponse({
            'success': False,
            'removed': True,
            'redirect_url': f"/tables/{table.table_number}/order/?switch=1&removed=1"
        }, status=200)

    if current_session.status in [CustomerSession.Status.BILL_REQUESTED, CustomerSession.Status.COMPLETED, CustomerSession.Status.CANCELLED]:
        return JsonResponse({
            'success': True,
            'bill_requested': True,
            'message': 'Welcome back! Your bill will arrive at your table within 5 mins. After collecting your bill, go and pay your amount to cashiers.',
            'redirect_url': f"/tables/{table.table_number}/thank-you/?bill_requested=1"
        }, status=200)

    session_orders = current_session.orders.select_related('accepted_by', 'assigned_waiter').prefetch_related('items__menu_item', 'batches').order_by('created_at')

    active_order = session_orders.exclude(status__in=[Order.Status.COMPLETED, Order.Status.CANCELLED, Order.Status.REJECTED]).last()
    if not active_order and session_orders.exists():
        active_order = session_orders.last()

    active_payload = serialize_order_live_payload(active_order) if active_order else {}
    overall_step = active_payload.get('stage', 1)
    chef_name = active_payload.get('chef_name')
    is_ready = active_payload.get('is_ready', False)
    serving_countdown = active_payload.get('serving_countdown_seconds', 0)
    status_message = active_payload.get('status_message', "Your order has been sent to the kitchen.")

    orders_data = []
    total_active_items = 0

    for ord_obj in session_orders:
        items_data = []
        for it in ord_obj.items.select_related('menu_item').all():
            if not it.is_cancelled:
                total_active_items += it.quantity
            items_data.append({
                'id': it.id,
                'name': (it.combo_name or 'Food Combo') if it.is_combo_header else it.menu_item.name,
                'is_combo_header': it.is_combo_header,
                'is_combo_component': it.is_combo_component,
                'quantity': it.quantity,
                'batch_number': it.batch_number,
                'unit_price': str(it.unit_price),
                'total_price': str(it.total_price),
                'status': it.status,
                'status_display': it.get_status_display(),
                'is_cancelled': it.is_cancelled,
                'can_cancel': (not ord_obj.has_cooking_started and it.status in [OrderItem.ItemStatus.PENDING, OrderItem.ItemStatus.ACCEPTED]),
                'special_notes': it.special_notes,
            })
        orders_data.append({
            'id': ord_obj.id,
            'order_number': ord_obj.order_number,
            'status': ord_obj.status,
            'status_display': ord_obj.get_status_display(),
            'badge_class': ord_obj.badge_class,
            'step_index': ord_obj.customer_stage_index,
            'tracking_url': f"/tables/{table.table_number}/order/{ord_obj.id}/status/",
            'total_amount': str(ord_obj.total_amount),
            'items_count': ord_obj.total_items,
            'created_at': ord_obj.created_at.strftime('%I:%M %p'),
            'cooking_started': ord_obj.has_cooking_started,
            'can_cancel': ord_obj.can_customer_cancel,
            'items': items_data,
            'batches': serialize_order_live_payload(ord_obj).get('batches', []),
        })

    invoice = current_session.invoices.first()
    subtotal = current_session.subtotal
    total = invoice.total_amount if invoice else current_session.total_amount
    balance_due = invoice.balance_due if invoice else current_session.balance_due

    from billing.models import BillRequest
    active_bill_req = BillRequest.objects.filter(session=current_session).order_by('-requested_at').first()
    bill_req_data = None
    if active_bill_req:
        bill_req_data = {
            'id': active_bill_req.id,
            'request_number': active_bill_req.request_number,
            'status': active_bill_req.status,
            'status_display': active_bill_req.get_status_display(),
            'accepted_by': active_bill_req.accepted_by.get_full_name() or active_bill_req.accepted_by.username if active_bill_req.accepted_by else None,
            'total_amount': str(active_bill_req.total_amount),
            'badge_class': active_bill_req.badge_class,
        }

    return JsonResponse({
        'success': True,
        'overall_step': overall_step,
        'active_order_id': active_order.id if active_order else None,
        'active_tracking_url': f"/tables/{table.table_number}/order/{active_order.id}/status/" if active_order else None,
        'active_timeline': active_payload.get('timeline', []),
        'estimated_prep_minutes': active_payload.get('estimated_prep_minutes'),
        'is_delayed': active_payload.get('is_delayed', False),
        'status_message': status_message,
        'chef_name': chef_name,
        'is_ready': is_ready,
        'serving_countdown': serving_countdown,
        'total_active_items': total_active_items,
        'orders_count': session_orders.count(),
        'subtotal': str(subtotal),
        'total_amount': str(total),
        'balance_due': str(balance_due),
        'bill_request': bill_req_data,
        'orders': orders_data,
    })


def _get_cancel_redirect(request, table, order):
    """Helper to redirect customer back to Shop or Status page based on origin."""
    if request.POST.get('from') == 'shop' or 'shop' in request.META.get('HTTP_REFERER', ''):
        return redirect('tables:customer_shop', table_number=table.table_number)
    return redirect('tables:customer_order_status', table_number=table.table_number, order_id=order.id)


def uuid_str():
    import uuid
    return uuid.uuid4().hex


def _verify_order_session_access(request, table, order):
    """Strictly validates that a guest belongs to the session owning this order."""
    session = order.session
    user = getattr(request, 'user', None)
    if user and getattr(user, 'is_authenticated', False):
        if user.is_superuser:
            return True, session.session_token if session else None
        if getattr(user, 'role', None) != User.Role.CUSTOMER and table.restaurant_id and getattr(user, 'restaurant_id', None) == table.restaurant_id:
            return True, session.session_token if session else None
    if not session:
        return False, None
    session_cookie_key = f'rms_session_{table.id}'
    client_token = (
        request.GET.get('session') or
        request.POST.get('session_token') or
        request.session.get(f'table_{table.id}_session_token') or
        request.COOKIES.get(session_cookie_key)
    )
    if client_token and client_token == session.session_token:
        return True, client_token
    return False, client_token


def customer_order_status(request, table_number, order_id):
    """Live 8-stage order tracking page for customer watching their meal progress."""
    from orders.models import OrderNotification
    from orders.services import serialize_order_live_payload

    table = get_dining_table_or_404(request, table_number, is_active=None)
    order = get_object_or_404(
        Order.objects.select_related('restaurant', 'table', 'session', 'accepted_by', 'assigned_waiter').prefetch_related('items__menu_item', 'batches'),
        id=order_id,
        table=table,
    )
    session = order.session
    allowed, _ = _verify_order_session_access(request, table, order)
    if not allowed:
        messages.error(request, "You are not authorized to view another group's order.")
        return redirect(f"/tables/{table.table_number}/order/")

    session_cookie_key = f'rms_session_{table.id}'
    invoice = session.invoices.first() if session else order.invoices.first()
    all_items = order.items.select_related('menu_item', 'batch').filter(is_combo_component=False)
    active_items = [it for it in all_items if not it.is_cancelled]
    cancelled_items = [it for it in all_items if it.is_cancelled]
    batches = order.batches.prefetch_related('items__menu_item').all().order_by('batch_number')

    can_cancel_order = order.can_customer_cancel

    can_close_session = False
    if session:
        if session.is_paid or not session.has_active_orders or (order.status == Order.Status.CANCELLED and not session.has_active_orders):
            can_close_session = True

    live_payload = serialize_order_live_payload(order)
    notifications = list(
        OrderNotification.objects.filter(
            order=order,
            target_role=OrderNotification.TargetRole.CUSTOMER,
        ).order_by('-created_at')[:12]
    )
    target_restaurant = order.restaurant or table.restaurant
    restaurant_logo_url = target_restaurant.logo_url if target_restaurant else None

    context = {
        'table': table,
        'order': order,
        'session': session,
        'invoice': invoice,
        'items': all_items,
        'active_items': active_items,
        'cancelled_items': cancelled_items,
        'batches': batches,
        'live_payload': live_payload,
        'timeline_steps': live_payload.get('timeline', []),
        'notifications': notifications,
        'restaurant_name': target_restaurant.name if target_restaurant else 'The Grand Bistro',
        'restaurant_logo_url': restaurant_logo_url,
        'can_cancel_order': can_cancel_order,
        'can_close_session': can_close_session,
        'ws_tracking_path': f"/ws/tracking/order/{table.table_number}/{session.session_token}/" if session else '',
    }
    resp = render(request, 'tables/customer_order_status.html', context)
    if session and not request.COOKIES.get(session_cookie_key):
        resp.set_cookie(session_cookie_key, session.session_token, max_age=86400)
    return resp


def api_customer_order_live(request, table_number, order_id):
    """
    Real-time authorized JSON endpoint polled by customer live tracking screen (fallback & reconnect sync).
    Returns full 8-stage timeline, item/batch states, ETA, delay notices, and persisted customer alerts.
    """
    from orders.models import OrderNotification
    from orders.services import serialize_order_live_payload

    table = get_dining_table_or_404(request, table_number, is_active=None)
    order = get_object_or_404(Order.objects.select_related('accepted_by', 'assigned_waiter', 'table', 'session'), id=order_id, table=table)

    allowed, _ = _verify_order_session_access(request, table, order)
    if not allowed:
        return JsonResponse({'error': 'Unauthorized session access'}, status=403)

    if order.session and order.session.status in [CustomerSession.Status.BILL_REQUESTED, CustomerSession.Status.COMPLETED, CustomerSession.Status.CANCELLED]:
        return JsonResponse({
            'order_id': order.id,
            'status': order.status,
            'bill_requested': True,
            'redirect_url': f"/tables/{table.table_number}/thank-you/?bill_requested=1"
        })

    payload = serialize_order_live_payload(order)
    notifs = OrderNotification.objects.filter(
        order=order,
        target_role=OrderNotification.TargetRole.CUSTOMER,
    ).order_by('-created_at')[:12]
    payload['notifications'] = [
        {
            'id': n.id,
            'event_type': n.event_type,
            'title': n.title,
            'message': n.message,
            'time': n.created_at.strftime('%I:%M %p'),
        }
        for n in notifs
    ]
    return JsonResponse(payload)


@require_POST
def customer_cancel_item(request, table_number, order_id, item_id):
    """
    Cancel an individual food item from the customer mobile interface.
    - If preparation has not started (PENDING): cancel immediately & remove charge from bill.
    - If preparation started (COOKING): request staff confirmation.
    - Preserves audit trail & logs in OrderCancellationLog.
    - Does NOT release table seats.
    """
    table = get_dining_table_or_404(request, table_number, is_active=True)
    order = get_object_or_404(Order, id=order_id, table=table)

    allowed, _ = _verify_order_session_access(request, table, order)
    if not allowed:
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            return JsonResponse({'success': False, 'message': 'Unauthorized session access.'}, status=403)
        messages.error(request, "Unauthorized session access.")
        return redirect('tables:customer_order_status', table_number=table.table_number, order_id=order.id)

    item = get_object_or_404(OrderItem, id=item_id, order=order)
    reason = request.POST.get('reason', 'Cancelled by customer').strip() or 'Cancelled by customer'

    if item.status == OrderItem.ItemStatus.CANCELLED:
        msg = f"{item.menu_item.name} is already cancelled."
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            return JsonResponse({'success': False, 'message': msg})
        messages.warning(request, msg)
        return redirect('tables:customer_order_status', table_number=table.table_number, order_id=order.id)

    with transaction.atomic():
        order = Order.objects.select_for_update().get(id=order.id)
        item = OrderItem.objects.select_for_update().get(id=item.id, order=order)
        if not order.has_cooking_started and item.status in [OrderItem.ItemStatus.PENDING, OrderItem.ItemStatus.ACCEPTED]:
            item.status = OrderItem.ItemStatus.CANCELLED
            item.cancelled_at = timezone.now()
            item.cancellation_reason = reason
            item.cancelled_by = f"Customer ({order.session.session_name if order.session else 'Guest'})"
            item.save()

            order.calculate_totals(save=True)
            order.has_unseen_cancellation = True

            if not order.items.exclude(status__in=[OrderItem.ItemStatus.CANCELLED, OrderItem.ItemStatus.UNAVAILABLE]).exists():
                order.status = Order.Status.CANCELLED
                order.cancelled_at = timezone.now()
                order.cancellation_reason = f"All items cancelled: {reason}"
                order.cancellation_requested_by = 'Customer'
                order.save(update_fields=['status', 'cancelled_at', 'cancellation_reason', 'cancellation_requested_by', 'has_unseen_cancellation'])
            else:
                order.save(update_fields=['has_unseen_cancellation'])

            # Automatically update the bill
            if order.session:
                for inv in order.session.invoices.all():
                    inv.recalculate(save=True)
            elif order.invoices.exists():
                for inv in order.invoices.all():
                    inv.recalculate(save=True)

            OrderCancellationLog.objects.create(
                order=order,
                order_item=item,
                cancellation_type=OrderCancellationLog.CancellationType.ITEM,
                item_name=item.menu_item.name,
                quantity=item.quantity,
                amount_deducted=item.original_total_price,
                reason=reason,
                requested_by=f"Customer ({order.session.session_name if order.session else 'Guest'})",
                status=OrderCancellationLog.LogStatus.CANCELLED
            )

            OrderStatusHistory.objects.create(
                order=order,
                order_item=item,
                batch=item.batch,
                restaurant=order.restaurant,
                from_status=order.status,
                to_status=order.status,
                actor_role='CUSTOMER',
                reason=reason,
                notes=f"Customer cancelled {item.quantity}x {item.menu_item.name}. Reason: {reason}"
            )
            from orders.services import recalculate_order_and_batch_status, broadcast_order_tracking_event
            recalculate_order_and_batch_status(order, note=f"Customer cancelled {item.menu_item.name}.")
            broadcast_order_tracking_event(order, event_type='item_cancelled')

            success_msg = f"{item.quantity}x {item.menu_item.name} has been cancelled and removed from your bill."
            if request.headers.get('x-requested-with') == 'XMLHttpRequest':
                return JsonResponse({
                    'success': True,
                    'message': success_msg,
                    'item_id': item.id,
                    'item_status': item.status,
                    'order_subtotal': str(order.subtotal),
                    'order_total': str(order.total_amount),
                    'session_total': str(order.session.total_amount) if order.session else str(order.total_amount),
                    'order_status': order.status
                })
            messages.success(request, success_msg)

        else:
            err_msg = (
                f"Cooking has already started for Order #{order.order_number}. Items can no longer be cancelled."
                if order.has_cooking_started or item.status in [OrderItem.ItemStatus.COOKING, OrderItem.ItemStatus.PREPARING]
                else f"{item.menu_item.name} is {item.get_status_display()} and cannot be cancelled online. Please speak to your server."
            )
            if request.headers.get('x-requested-with') == 'XMLHttpRequest':
                return JsonResponse({'success': False, 'message': err_msg}, status=400)
            messages.error(request, err_msg)

    return _get_cancel_redirect(request, table, order)


@require_POST
def customer_cancel_order(request, table_number, order_id):
    """
    Cancel entire order for this customer group.
    - Cancels all eligible pending items immediately.
    - If items are cooking, marks cancellation requested for kitchen confirmation.
    - Does NOT cancel other groups' orders or bills at the same table.
    - Does NOT release seats automatically; customer must choose Leave Table when ready.
    """
    table = get_dining_table_or_404(request, table_number, is_active=True)
    order = get_object_or_404(Order, id=order_id, table=table)

    allowed, _ = _verify_order_session_access(request, table, order)
    if not allowed:
        messages.error(request, "Unauthorized session access.")
        return redirect('tables:customer_order_status', table_number=table.table_number, order_id=order.id)

    if order.status in [Order.Status.COMPLETED, Order.Status.CANCELLED, Order.Status.REJECTED]:
        messages.warning(request, f"Order #{order.order_number} is already {order.get_status_display()}.")
        return redirect('tables:customer_order_status', table_number=table.table_number, order_id=order.id)

    if order.has_cooking_started:
        err_msg = f"Cooking has already started for Order #{order.order_number}. Cancellation is no longer available."
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            return JsonResponse({'success': False, 'message': err_msg}, status=400)
        messages.error(request, err_msg)
        return _get_cancel_redirect(request, table, order)

    reason = request.POST.get('reason', 'Cancelled entire order by customer').strip() or 'Cancelled entire order by customer'
    prev_order_status = order.status

    with transaction.atomic():
        order = Order.objects.select_for_update().get(id=order.id)
        has_cooking = False
        cancelled_count = 0
        total_deducted = Decimal('0.00')

        for item in order.items.select_for_update().exclude(status__in=[OrderItem.ItemStatus.CANCELLED, OrderItem.ItemStatus.UNAVAILABLE]):
            if item.status in [OrderItem.ItemStatus.PENDING, OrderItem.ItemStatus.ACCEPTED]:
                item.status = OrderItem.ItemStatus.CANCELLED
                item.cancelled_at = timezone.now()
                item.cancellation_reason = reason
                item.cancelled_by = f"Customer ({order.session.session_name if order.session else 'Guest'})"
                item.save()
                total_deducted += item.original_total_price
                cancelled_count += 1
            elif item.status in [OrderItem.ItemStatus.COOKING, OrderItem.ItemStatus.PREPARING]:
                item.status = OrderItem.ItemStatus.CANCELLATION_REQUESTED
                item.cancellation_reason = reason
                item.cancelled_by = f"Customer ({order.session.session_name if order.session else 'Guest'})"
                item.save(update_fields=['status', 'cancellation_reason', 'cancelled_by'])
                has_cooking = True

        if not has_cooking:
            order.status = Order.Status.CANCELLED
            order.cancelled_at = timezone.now()
            order.cancellation_reason = reason
            order.cancellation_requested_by = f"Customer ({order.session.session_name if order.session else 'Guest'})"
            order.has_unseen_cancellation = True
            order.calculate_totals(save=False)
            order.save()
            order.batches.all().update(status=Order.Status.CANCELLED)
            ServingTask.objects.filter(order=order).exclude(
                status__in=[ServingTask.TaskStatus.SERVED, ServingTask.TaskStatus.CANCELLED]
            ).update(status=ServingTask.TaskStatus.CANCELLED, cancelled_at=timezone.now())

            if order.session:
                for inv in order.session.invoices.all():
                    inv.recalculate(save=True)
            elif order.invoices.exists():
                for inv in order.invoices.all():
                    inv.recalculate(save=True)

            OrderCancellationLog.objects.create(
                restaurant=order.restaurant or table.restaurant,
                order=order,
                cancellation_type=OrderCancellationLog.CancellationType.ORDER,
                quantity=cancelled_count,
                amount_deducted=total_deducted,
                reason=reason,
                requested_by=f"Customer ({order.session.session_name if order.session else 'Guest'})",
                status=OrderCancellationLog.LogStatus.CANCELLED
            )

            OrderStatusHistory.objects.create(
                order=order,
                restaurant=order.restaurant or table.restaurant,
                from_status=prev_order_status,
                to_status=Order.Status.CANCELLED,
                actor_role='CUSTOMER',
                reason=reason,
                notes=f"Customer cancelled entire order. Reason: {reason}"
            )
            from orders.services import broadcast_order_tracking_event
            broadcast_order_tracking_event(order, event_type='order_cancelled')

            messages.success(request, f"Order #{order.order_number} has been cancelled. Your bill has been updated.")
        else:
            order.cancellation_reason = reason
            order.has_unseen_cancellation = True
            order.save(update_fields=['cancellation_reason', 'has_unseen_cancellation'])

            OrderCancellationLog.objects.create(
                order=order,
                cancellation_type=OrderCancellationLog.CancellationType.ORDER,
                quantity=cancelled_count,
                amount_deducted=total_deducted,
                reason=reason,
                requested_by=f"Customer ({order.session.session_name if order.session else 'Guest'})",
                status=OrderCancellationLog.LogStatus.REQUESTED
            )

            messages.info(request, f"Cancellation requested for Order #{order.order_number}. Items currently cooking require kitchen staff confirmation.")

    return _get_cancel_redirect(request, table, order)


@require_POST
def customer_close_session(request, table_number):
    """
    Leave Table & Close Session option:
    - Atomically releases the customer group's occupied seats.
    - Leaves other groups' seats and sessions at the table intact.
    - Clears customer browser session cookie.
    """
    table = get_dining_table_or_404(request, table_number, is_active=True)
    session_cookie_key = f'rms_session_{table.id}'
    session_token = (
        request.POST.get('session_token') or
        request.session.get(f'table_{table.id}_session_token') or
        request.COOKIES.get(session_cookie_key)
    )

    if not session_token:
        messages.info(request, "No active table session found.")
        return redirect('tables:customer_order', table_number=table.table_number)

    session = CustomerSession.objects.filter(
        table=table,
        session_token=session_token,
        status__in=[CustomerSession.Status.ACTIVE, CustomerSession.Status.BILL_REQUESTED]
    ).first()

    if not session:
        messages.info(request, "Your table session is already closed.")
        return redirect('tables:customer_thank_you', table_number=table.table_number)

    # Block closing whenever an unpaid balance exists
    if session.balance_due > Decimal('0.00'):
        messages.warning(request, f"Please settle your remaining bill of ₹{session.balance_due:.2f} before closing your session, or request your server for assistance.")
        return redirect('tables:customer_pay_bill', table_number=table.table_number, session_token=session.session_token)

    with transaction.atomic():
        seats = session.allocated_seats()
        seat_names = ", ".join(f"Seat {s.seat_number}" for s in seats) or "Seats"
        session.close_session(reason=f"Customer departure from Table {table.table_number}")

        if f'table_{table.id}_session_token' in request.session:
            del request.session[f'table_{table.id}_session_token']

    resp = redirect('tables:customer_thank_you', table_number=table.table_number)
    resp.delete_cookie(session_cookie_key)
    messages.success(request, f"Your session has ended and {seat_names} at Table {table.table_number} have been released. Thank you!")
    return resp


def customer_thank_you(request, table_number):
    """Customer departure confirmation page."""
    table = get_dining_table_or_404(request, table_number, is_active=None)
    is_bill_requested = (request.GET.get('bill_requested') == '1')

    target_restaurant = table.restaurant or Restaurant.objects.first()
    restaurant_logo_url = target_restaurant.logo_url if target_restaurant else (settings.STATIC_URL + 'images/default_restaurant_logo.svg')
    if not restaurant_logo_url:
        restaurant_logo_url = settings.STATIC_URL + 'images/default_restaurant_logo.svg'

    restaurant_name = target_restaurant.name if target_restaurant else (getattr(settings, 'RESTAURANT_NAME', 'The Grand Bistro'))

    active_bill_req = None
    if is_bill_requested:
        from billing.models import BillRequest
        active_bill_req = BillRequest.objects.filter(table=table).order_by('-requested_at').first()

    context = {
        'table': table,
        'bill_requested': is_bill_requested,
        'active_bill_request': active_bill_req,
        'restaurant_name': restaurant_name,
        'restaurant_logo_url': restaurant_logo_url,
    }
    resp = render(request, 'tables/customer_thank_you.html', context)
    return _clear_customer_table_session(request, resp, table.id)


# ============================================================================
# ADMIN QR CODE VIEW & PRINT MANAGEMENT
# ============================================================================

@login_required
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.CASHIER])
def table_qr_card(request, table_id):
    table = get_tenant_object_or_404(DiningTable, request, id=table_id)
    config = RestaurantConfig.get_config(table.restaurant)
    persistent_domain = (config.qr_domain or '').strip()
    raw_host = request.get_host()
    lan_ip = get_lan_ip()

    # Handle POST actions (Saving permanent domain or regenerating QR)
    if request.method == 'POST':
        action = request.POST.get('action')
        if action == 'save_permanent_domain':
            new_domain = request.POST.get('qr_domain', '').strip()
            config.qr_domain = new_domain
            config.save(update_fields=['qr_domain'])

            # Automatically re-generate and save server QR images only for this restaurant's active tables
            tables_to_refresh = DiningTable.objects.filter(restaurant=table.restaurant, is_active=True) if table.restaurant else DiningTable.objects.filter(id=table.id)
            for t in tables_to_refresh:
                t.generate_and_save_qr()

            if new_domain:
                messages.success(
                    request,
                    f"Permanent QR Domain successfully saved: '{new_domain}'. All table QR stands now encode this URL permanently!"
                )
            else:
                messages.info(
                    request,
                    f"Permanent QR domain cleared. Tables now automatically use local Wi-Fi IP ({lan_ip}:8000)."
                )
            return redirect('tables:table_qr_card', table_id=table.id)

        elif action == 'regenerate_qr':
            table.regenerate_qr_token(performed_by=request.user, reason="Manual QR regeneration from QR Card")
            messages.success(request, f"Table {table.table_number} QR code regenerated with a new secure token. Previous QR revoked.")
            return redirect('tables:table_qr_card', table_id=table.id)

    # Check for temporary preview host via GET param ?host=...
    custom_preview_host = request.GET.get('host', '').strip()

    if custom_preview_host:
        active_host = custom_preview_host
    elif persistent_domain:
        active_host = persistent_domain
    elif raw_host.startswith('127.0.0.1') or raw_host.startswith('localhost'):
        port = raw_host.split(':')[-1] if ':' in raw_host else str(request.get_port())
        active_host = f"{lan_ip}:{port}" if port and port not in ('80', '443') else f"{lan_ip}:8000"
    else:
        active_host = raw_host

    order_url = build_table_qr_url(table, host=active_host)
    qr_base64 = table.get_qr_base64(host=active_host)

    is_persistent = bool(persistent_domain)
    is_loopback = raw_host.startswith('127.0.0.1') or raw_host.startswith('localhost')

    context = {
        'table': table,
        'qr_base64': qr_base64,
        'order_url': order_url,
        'active_host': active_host,
        'persistent_domain': persistent_domain,
        'is_persistent': is_persistent,
        'lan_ip': lan_ip,
        'raw_host': raw_host,
        'is_loopback': is_loopback,
    }
    return render(request, 'tables/table_qr_card.html', context)


@login_required
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.CASHIER])
def table_qr_print_all(request):
    restaurant = get_current_restaurant(request)
    tables = filter_by_tenant(DiningTable.objects.filter(is_active=True), request).order_by('table_number')
    config = RestaurantConfig.get_config(restaurant)
    persistent_domain = (config.qr_domain or '').strip()
    raw_host = request.get_host()
    lan_ip = get_lan_ip()
    custom_host = request.GET.get('host', '').strip()

    if custom_host:
        active_host = custom_host
    elif persistent_domain:
        active_host = persistent_domain
    elif raw_host.startswith('127.0.0.1') or raw_host.startswith('localhost'):
        port = raw_host.split(':')[-1] if ':' in raw_host else str(request.get_port())
        active_host = f"{lan_ip}:{port}" if port and port not in ('80', '443') else f"{lan_ip}:8000"
    else:
        active_host = raw_host

    table_data = []
    for t in tables:
        order_url = build_table_qr_url(t, host=active_host)
        table_data.append({
            'table': t,
            'qr_base64': t.get_qr_base64(host=active_host),
            'order_url': order_url,
        })

    return render(request, 'tables/table_qr_print_all.html', {
        'tables_data': table_data,
        'active_host': active_host,
        'persistent_domain': persistent_domain,
        'is_persistent': bool(persistent_domain),
        'restaurant': restaurant,
        'general_qr_base64': restaurant.get_general_qr_base64(host=active_host) if restaurant else None,
        'general_qr_url': restaurant.get_general_qr_url(host=active_host) if restaurant else None,
    })


# ============================================================================
# GENERAL RESTAURANT QR & SMART TABLE LOCATION VERIFICATION ENDPOINTS
# ============================================================================

def general_restaurant_qr_landing(request, token):
    """
    Universal Restaurant QR entry point (/r/<token>/).
    Lets guests pick Dine-In (enter table / join waitlist), Parcel Takeaway, or Home Delivery.
    Respects tenant fulfilment toggles and operational status.
    """
    restaurant = get_object_or_404(Restaurant, general_qr_token=token)
    if restaurant.status == Restaurant.RestaurantStatus.SUSPENDED:
        return render(request, 'accounts/tenant_suspended.html', {
            'restaurant': restaurant,
            'reason': restaurant.suspension_reason or "Account suspended by Super Administrator."
        }, status=403)
    if restaurant.status != Restaurant.RestaurantStatus.ACTIVE:
        return render(request, 'accounts/tenant_suspended.html', {
            'restaurant': restaurant,
            'reason': "This restaurant is currently inactive."
        }, status=403)

    config = RestaurantConfig.get_config(restaurant)
    open_ok, open_reason = config.is_currently_open()

    from parcel.models import ParcelQRConfiguration, ParcelSettings
    parcel_qr = ParcelQRConfiguration.get_or_create_for_restaurant(restaurant)
    parcel_settings = ParcelSettings.get_for_restaurant(restaurant)
    parcel_active = bool(parcel_qr.is_active and parcel_settings.is_parcel_enabled and parcel_settings.is_parcel_qr_enabled)

    if request.method == 'POST':
        table_num = (request.POST.get('table_number') or '').strip()
        if table_num:
            table_obj = DiningTable.objects.filter(
                restaurant=restaurant,
                table_number__iexact=table_num,
                is_active=True,
            ).first()
            if table_obj:
                url = f"/tables/{table_obj.table_number}/order/"
                if table_obj.qr_token:
                    url += f"?token={table_obj.qr_token}"
                return redirect(url)
            messages.error(request, f"Active table '{table_num}' was not found at {restaurant.name}.")

    return render(request, 'tables/general_qr_landing.html', {
        'restaurant': restaurant,
        'config': config,
        'is_open': open_ok,
        'open_reason': open_reason,
        'parcel_qr': parcel_qr if parcel_active else None,
        'takeaway_enabled': config.takeaway_enabled and parcel_active,
        'delivery_enabled': config.delivery_enabled and parcel_active,
        'dine_in_enabled': config.dine_in_enabled,
        'active_tables': DiningTable.objects.filter(restaurant=restaurant, is_active=True).order_by('table_number'),
    })


@require_POST
def table_verify_location(request, table_number):
    """
    Handles GPS geofence check, Staff PIN-assisted verification, or NFC tag tap verification
    when RestaurantConfig.location_verification_enabled is True.
    """
    table, revoked_resp = _resolve_table_with_revocation(request, table_number, is_active=True)
    if revoked_resp is not None:
        return JsonResponse({'status': 'error', 'message': 'This table QR token has been revoked.'}, status=410)

    config = RestaurantConfig.get_config(table.restaurant)

    try:
        data = json.loads(request.body) if request.body else request.POST
    except Exception:
        data = request.POST

    method = (data.get('method') or 'gps').strip().lower()

    # Check sliding window verification attempt rate limit across ALL methods (cache + session)
    from django.core.cache import cache as dj_cache
    max_attempts = int(config.max_verification_attempts or 5)
    window_cutoff_ts = (timezone.now() - datetime.timedelta(minutes=15)).timestamp()
    sess_key = f'_qr_fail_ts_{table.id}'
    fail_timestamps = [
        ts for ts in (request.session.get(sess_key, []) if hasattr(request, 'session') else [])
        if ts >= window_cutoff_ts
    ]
    from accounts.security_utils import get_trusted_client_ip
    client_ip = get_trusted_client_ip(request)
    ip_rl_key = f"qr_verify_fail:{table.id}:{client_ip}"
    ip_fail_count = int(dj_cache.get(ip_rl_key, 0))
    staff_rl_key = f"qr_staff_pin_fail:{table.id}:{client_ip}"
    staff_fail_count = int(dj_cache.get(staff_rl_key, 0))

    if method == 'staff':
        if staff_fail_count >= 5:
            log_qr_security_event(
                restaurant=table.restaurant,
                table=table,
                event_type=TableQRSecurityLog.EventType.RATE_LIMIT,
                request=request,
                details="Exceeded 5 failed staff PIN verification attempts in 15m.",
            )
            return JsonResponse({
                'status': 'error',
                'message': 'Too many invalid staff PIN attempts. Please wait 15 minutes and try again.',
            }, status=429)
    elif len(fail_timestamps) >= max_attempts or ip_fail_count >= (max_attempts * 2):
        log_qr_security_event(
            restaurant=table.restaurant,
            table=table,
            event_type=TableQRSecurityLog.EventType.RATE_LIMIT,
            request=request,
            details=f"Exceeded {max_attempts} verification attempts in 15m.",
        )
        return JsonResponse({
            'status': 'error',
            'message': 'Too many failed verification checks. Please ask a staff member to verify your table.',
        }, status=429)

    def _record_session_fail():
        if hasattr(request, 'session'):
            fail_timestamps.append(timezone.now().timestamp())
            request.session[sess_key] = fail_timestamps
        try:
            dj_cache.add(ip_rl_key, 0, timeout=900)
            dj_cache.incr(ip_rl_key)
        except Exception:
            dj_cache.set(ip_rl_key, ip_fail_count + 1, timeout=900)

    auth_obj = None
    msg = ''

    if method == 'staff':
        if not config.allow_staff_assisted_verification:
            return JsonResponse({'status': 'error', 'message': 'Staff-assisted verification is disabled.'}, status=403)
        pin = (data.get('staff_pin') or data.get('pin') or '').strip()
        if not pin:
            return JsonResponse({'status': 'error', 'message': 'Please enter a staff verification PIN.'}, status=400)
        staff_qs = User.objects.filter(
            restaurant=table.restaurant,
            is_active=True,
            is_suspended=False,
        ).exclude(role=User.Role.CUSTOMER)
        matched_staff = None
        for st in staff_qs:
            if st.check_pin(pin):
                matched_staff = st
                break
        if not matched_staff:
            try:
                dj_cache.add(staff_rl_key, 0, timeout=900)
                dj_cache.incr(staff_rl_key)
            except Exception:
                dj_cache.set(staff_rl_key, staff_fail_count + 1, timeout=900)
            log_qr_security_event(
                restaurant=table.restaurant,
                table=table,
                event_type=TableQRSecurityLog.EventType.GPS_FAIL,
                request=request,
                details="Invalid staff PIN attempt for table verification.",
            )
            return JsonResponse({'status': 'error', 'message': 'Invalid staff verification PIN.'}, status=403)

        auth_obj = create_table_authorization(
            request=request,
            table=table,
            config=config,
            method=TableAuthorization.Method.STAFF,
            verified_by=matched_staff,
        )
        log_qr_security_event(
            restaurant=table.restaurant,
            table=table,
            event_type=TableQRSecurityLog.EventType.STAFF_VERIFY,
            request=request,
            details=f"Verified by staff {matched_staff.username}",
        )
        msg = f"Table verified by staff ({matched_staff.get_full_name() or matched_staff.username})."

    elif method == 'nfc':
        if not config.allow_nfc_verification:
            return JsonResponse({'status': 'error', 'message': 'NFC verification is not enabled.'}, status=403)
        nfc_uid = (data.get('nfc_uid') or '').strip()
        if not nfc_uid or not table.nfc_tag_uid or nfc_uid.lower() != table.nfc_tag_uid.strip().lower():
            _record_session_fail()
            return JsonResponse({'status': 'error', 'message': 'NFC tag does not match this table.'}, status=403)
        auth_obj = create_table_authorization(
            request=request,
            table=table,
            config=config,
            method=TableAuthorization.Method.NFC,
        )
        log_qr_security_event(
            restaurant=table.restaurant,
            table=table,
            event_type=TableQRSecurityLog.EventType.NFC_VERIFY,
            request=request,
            details=f"NFC UID verified for table {table.table_number}",
        )
        msg = "Table NFC tag verified."

    elif method == 'gps_error':
        err_kind = (data.get('error_type') or 'permission_denied').strip().lower()
        log_qr_security_event(
            restaurant=table.restaurant,
            table=table,
            event_type=TableQRSecurityLog.EventType.PERMISSION_DENIED,
            request=request,
            details=f"Customer browser location error: {err_kind}",
        )
        return JsonResponse({'status': 'logged', 'outcome': err_kind.upper()}, status=200)

    else:
        eval_res = LocationVerificationService.evaluate_gps(
            table=table,
            config=config,
            latitude=data.get('latitude'),
            longitude=data.get('longitude'),
            accuracy=data.get('accuracy'),
            reading_timestamp_ms=data.get('timestamp'),
        )
        outcome = eval_res['outcome']
        if outcome != LocationVerificationService.VERIFIED:
            if outcome != LocationVerificationService.INVALID:
                _record_session_fail()
            ev_type = (
                TableQRSecurityLog.EventType.GPS_UNCERTAIN
                if outcome == LocationVerificationService.UNCERTAIN
                else (
                    TableQRSecurityLog.EventType.EXPIRED_AUTH
                    if outcome == LocationVerificationService.EXPIRED
                    else TableQRSecurityLog.EventType.GPS_FAIL
                )
            )
            log_qr_security_event(
                restaurant=table.restaurant,
                table=table,
                event_type=ev_type,
                request=request,
                distance_meters=eval_res.get('distance'),
                accuracy_meters=eval_res.get('accuracy'),
                details=f"Location check outcome={outcome}",
            )
            payload = {
                'status': 'error',
                'outcome': outcome,
                'message': eval_res['message'],
            }
            if eval_res.get('out_of_location'):
                payload['out_of_location'] = True
            return JsonResponse(payload, status=eval_res['http_status'])

        guest_lat = eval_res['latitude']
        guest_lng = eval_res['longitude']
        accuracy = eval_res['accuracy']
        distance = eval_res['distance']
        active_sess, _ = _get_active_session_and_member(request, table)
        auth_obj = create_table_authorization(
            request=request,
            table=table,
            config=config,
            method=TableAuthorization.Method.GPS,
            latitude=Decimal(f"{guest_lat:.6f}"),
            longitude=Decimal(f"{guest_lng:.6f}"),
            accuracy_meters=accuracy,
            distance_meters=distance,
            customer_session=active_sess,
        )
        log_qr_security_event(
            restaurant=table.restaurant,
            table=table,
            event_type=TableQRSecurityLog.EventType.GPS_PASS,
            request=request,
            distance_meters=distance,
            accuracy_meters=accuracy,
            details=f"GPS verified ({distance:.1f}m from restaurant)",
        )
        msg = eval_res['message']

    next_url = f"/tables/{table.table_number}/order/"
    if table.qr_token:
        next_url += f"?token={table.qr_token}"

    resp = JsonResponse({'status': 'success', 'message': msg, 'redirect_url': next_url})
    max_age_sec = max(300, int(getattr(config, 'qr_auth_expiry_minutes', 120) or 120) * 60)
    resp.set_cookie(f'rms_table_auth_{table.id}', auth_obj.auth_token, max_age=max_age_sec, httponly=True, samesite='Lax')
    return resp


@login_required
@role_required([User.Role.ADMIN, User.Role.MANAGER])
def table_qr_security_logs(request):
    """Admin dashboard for monitoring Smart Table QR verification logs, revoked tokens, and General Restaurant QR."""
    restaurant = getattr(request, 'restaurant', None) or get_current_restaurant(request)
    logs_qs = TableQRSecurityLog.objects.select_related('table', 'restaurant').order_by('-created_at')
    logs_qs = filter_by_tenant(logs_qs, request)

    event_filter = request.GET.get('event_type', '').strip()
    date_from = request.GET.get('date_from', '').strip()
    date_to = request.GET.get('date_to', '').strip()
    if event_filter:
        logs_qs = logs_qs.filter(event_type=event_filter)
    if date_from:
        logs_qs = logs_qs.filter(created_at__date__gte=date_from)
    if date_to:
        logs_qs = logs_qs.filter(created_at__date__lte=date_to)

    paginator = Paginator(logs_qs, 25)
    logs_page = paginator.get_page(request.GET.get('page'))

    auths_qs = TableAuthorization.objects.select_related('table', 'verified_by').filter(is_active=True).order_by('-created_at')
    auths_qs = filter_by_tenant(auths_qs, request)[:50]

    revoked_qs = TableQRRevokedToken.objects.select_related('table', 'revoked_by').order_by('-revoked_at')
    revoked_qs = filter_by_tenant(revoked_qs, request)[:50]

    config = RestaurantConfig.get_config(restaurant) if restaurant else RestaurantConfig.get_config()
    host = (config.qr_domain or '').strip() or request.get_host()

    if request.method == 'POST' and request.POST.get('action') == 'regenerate_general_qr' and restaurant:
        restaurant.regenerate_general_qr_token()
        messages.success(request, "General Restaurant QR token regenerated successfully.")
        return redirect('tables:qr_security_logs')

    return render(request, 'tables/qr_security_logs.html', {
        'restaurant': restaurant,
        'config': config,
        'logs': logs_page,
        'event_choices': TableQRSecurityLog.EventType.choices,
        'event_filter': event_filter,
        'date_from': date_from,
        'date_to': date_to,
        'authorizations': auths_qs,
        'revoked_tokens': revoked_qs,
        'general_qr_url': restaurant.get_general_qr_url(host=host) if restaurant else None,
        'general_qr_base64': restaurant.get_general_qr_base64(host=host) if restaurant else None,
    })
