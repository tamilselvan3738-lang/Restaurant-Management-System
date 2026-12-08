import csv
import io
import json
from decimal import Decimal
from datetime import datetime, timedelta
from django.shortcuts import render, redirect, get_object_or_404
from django.http import JsonResponse, Http404, HttpResponse
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.utils import timezone
from django.db.models import Sum, Avg, Count, Max, Q, F
from django.db.models.functions import TruncDate
from accounts.models import User, Restaurant
from orders.models import Order, OrderItem, ExtraFoodOrderLog
from tables.models import DiningTable, Reservation, CustomerSession
from menu.models import MenuItem, Ingredient, Category
from billing.models import Invoice, Payment, BillRequest
from .models import CustomerReview
from accounts.decorators import role_required
from accounts.tenant_utils import get_current_restaurant, is_impersonating_restaurant, get_tenant_object_or_404, filter_by_tenant


@login_required
def index(request):
    user = request.user

    # Role-based redirection
    if user.role in [User.Role.CHEF, User.Role.KITCHEN] and not user.is_superuser:
        return redirect('chef:dashboard')
    if user.role == User.Role.PACKING and not user.is_superuser:
        return redirect('parcel:packing_dashboard')
    if user.role == User.Role.DELIVERY and not user.is_superuser:
        return redirect('parcel:delivery_dashboard')
    if user.role == User.Role.CASHIER and not user.is_superuser:
        return redirect('dashboard:cashier')
    if user.role == User.Role.WAITER and not user.is_superuser:
        return redirect('tables:waiter_requests')
    if user.role == User.Role.CUSTOMER and not user.is_superuser:
        return redirect('accounts:profile')

    restaurant = getattr(request, 'restaurant', None) or get_current_restaurant(request)
    is_impersonating = getattr(request, 'is_impersonating', False) or is_impersonating_restaurant(request)

    # Scoped base querysets
    if restaurant:
        orders_base = Order.objects.filter(restaurant=restaurant)
        invoices_base = Invoice.objects.filter(restaurant=restaurant)
        tables_base = DiningTable.objects.filter(restaurant=restaurant, is_active=True)
        sessions_base = CustomerSession.objects.filter(restaurant=restaurant)
        users_base = User.objects.filter(restaurant=restaurant)
        ingredients_base = Ingredient.objects.filter(restaurant=restaurant)
        menu_items_base = MenuItem.objects.filter(restaurant=restaurant)
        reservations_base = Reservation.objects.filter(restaurant=restaurant)
    elif user.is_superuser and not is_impersonating:
        orders_base = Order.objects.all()
        invoices_base = Invoice.objects.all()
        tables_base = DiningTable.objects.filter(is_active=True)
        sessions_base = CustomerSession.objects.all()
        users_base = User.objects.all()
        ingredients_base = Ingredient.objects.all()
        menu_items_base = MenuItem.objects.all()
        reservations_base = Reservation.objects.all()
    else:
        orders_base = Order.objects.none()
        invoices_base = Invoice.objects.none()
        tables_base = DiningTable.objects.none()
        sessions_base = CustomerSession.objects.none()
        users_base = User.objects.none()
        ingredients_base = Ingredient.objects.none()
        menu_items_base = MenuItem.objects.none()
        reservations_base = Reservation.objects.none()

    today = timezone.localdate()

    # 1. Total orders
    total_orders = orders_base.count()

    # 2. Today's orders
    today_orders = orders_base.filter(created_at__date=today).count()

    # 3. Active orders
    active_orders = orders_base.exclude(status__in=[Order.Status.COMPLETED, Order.Status.CANCELLED, Order.Status.SERVED]).count()
    pending_orders = orders_base.filter(status__in=[Order.Status.PENDING, 'PLACED']).count()
    preparing_orders = orders_base.filter(status__in=[Order.Status.PREPARING, 'IN_KITCHEN']).count()
    completed_orders = orders_base.filter(status=Order.Status.COMPLETED).count()
    cancelled_orders = orders_base.filter(status=Order.Status.CANCELLED).count()

    # 4. Revenue
    today_invoices = invoices_base.filter(paid_at__date=today, status=Invoice.Status.PAID)
    today_revenue = today_invoices.aggregate(total=Sum('total_amount'))['total'] or Decimal('0.00')

    monthly_invoices = invoices_base.filter(paid_at__year=today.year, paid_at__month=today.month, status=Invoice.Status.PAID)
    monthly_revenue = monthly_invoices.aggregate(total=Sum('total_amount'))['total'] or today_revenue

    # 5. Customers
    unique_cust_names = set(orders_base.exclude(customer_name__in=['', 'Guest']).values_list('customer_name', flat=True))
    registered_customers = users_base.filter(role=User.Role.CUSTOMER).count()
    total_customers = max(len(unique_cust_names) + registered_customers, 1 if total_orders > 0 else 0)

    # 6. Tables & Sessions
    active_tables = tables_base.filter(status__in=[DiningTable.Status.OCCUPIED, DiningTable.Status.PARTIALLY_OCCUPIED, DiningTable.Status.BILL_REQUESTED]).count()
    available_tables = tables_base.filter(status=DiningTable.Status.AVAILABLE).count()
    active_sessions_count = sessions_base.filter(status__in=[CustomerSession.Status.ACTIVE, CustomerSession.Status.BILL_REQUESTED]).count()

    unpaid_bills_count = invoices_base.exclude(status=Invoice.Status.PAID).count()
    paid_bills_count = invoices_base.filter(status=Invoice.Status.PAID).count()

    # 7. Employees (strictly for this restaurant)
    total_employees = users_base.exclude(role__in=[User.Role.ADMIN, User.Role.CUSTOMER]).exclude(is_superuser=True).count()

    # 8. Low-stock products
    low_stock_ingredients = [item for item in ingredients_base if item.is_low_stock]
    unavailable_menu_items = menu_items_base.filter(is_available=False).count()
    low_stock_products = len(low_stock_ingredients) + unavailable_menu_items

    # 9. Average order value (AOV)
    paid_invoices = invoices_base.filter(status=Invoice.Status.PAID)
    avg_from_invoices = paid_invoices.aggregate(avg=Avg('total_amount'))['avg']
    if avg_from_invoices:
        average_order_value = round(avg_from_invoices, 2)
    elif completed_orders > 0 and today_revenue > 0:
        average_order_value = round(today_revenue / completed_orders, 2)
    elif total_orders > 0 and today_revenue > 0:
        average_order_value = round(today_revenue / total_orders, 2)
    else:
        average_order_value = Decimal('0.00')

    # Supplemental contextual data
    total_tables = tables_base.count()
    table_occupancy_rate = round((active_tables / total_tables * 100), 1) if total_tables > 0 else 0
    today_reservations = reservations_base.filter(reservation_date=today)
    recent_orders = orders_base.select_related('table', 'session', 'server').order_by('-created_at')[:8]
    tables_summary = tables_base.order_by('table_number')

    context = {
        'today': today,
        'total_orders': total_orders,
        'today_orders': today_orders,
        'active_orders': active_orders,
        'pending_orders': pending_orders,
        'preparing_orders': preparing_orders,
        'completed_orders': completed_orders,
        'cancelled_orders': cancelled_orders,
        'today_revenue': today_revenue,
        'monthly_revenue': monthly_revenue,
        'total_customers': total_customers,
        'active_tables': active_tables,
        'available_tables': available_tables,
        'active_sessions_count': active_sessions_count,
        'unpaid_bills_count': unpaid_bills_count,
        'paid_bills_count': paid_bills_count,
        'total_employees': total_employees,
        'low_stock_products': low_stock_products,
        'average_order_value': average_order_value,
        'total_tables': total_tables,
        'table_occupancy_rate': table_occupancy_rate,
        'today_reservations': today_reservations,
        'recent_orders': recent_orders,
        'tables_summary': tables_summary,
    }

    if user.is_superuser and not is_impersonating:
        # Multi-Tenant & Super Admin metrics: Total & status of created admins
        all_admins = User.objects.filter(
            role__in=[User.Role.ADMIN, User.Role.MANAGER],
            is_superuser=False
        ).select_related('restaurant').order_by('-date_joined')

        total_admins = all_admins.count()
        active_admins = all_admins.filter(is_active=True, is_suspended=False).count()
        inactive_admins = all_admins.filter(is_active=False).count()
        suspended_admins = all_admins.filter(is_suspended=True).count()
        admins_created_today = all_admins.filter(date_joined__date=today).count()
        admins_created_this_month = all_admins.filter(date_joined__year=today.year, date_joined__month=today.month).count()

        total_restaurants = Restaurant.objects.count()
        active_restaurants = Restaurant.objects.filter(status=Restaurant.RestaurantStatus.ACTIVE).count()
        suspended_restaurants = Restaurant.objects.filter(status=Restaurant.RestaurantStatus.SUSPENDED).count()

        recent_admins = list(all_admins[:10])
        for a in recent_admins:
            emp_q = Q(created_by=a)
            if a.restaurant:
                emp_q |= Q(restaurant=a.restaurant)
            a.total_employees_count = User.objects.filter(emp_q).exclude(pk=a.pk).exclude(is_superuser=True).distinct().count()
        recent_restaurants = Restaurant.objects.order_by('-created_at')[:6]

        total_employees = User.objects.exclude(
            role__in=[User.Role.ADMIN, User.Role.CUSTOMER]
        ).exclude(is_superuser=True).count()

        total_platform_orders = Order.objects.count()
        total_platform_revenue = Payment.objects.filter(status='COMPLETED').aggregate(total=Sum('amount'))['total'] or Decimal('0.00')

        context.update({
            'is_superuser_dashboard': True,
            'total_admins': total_admins,
            'active_admins': active_admins,
            'inactive_admins': inactive_admins,
            'suspended_admins': suspended_admins,
            'admins_created_today': admins_created_today,
            'admins_created_this_month': admins_created_this_month,
            'total_restaurants': total_restaurants,
            'active_restaurants': active_restaurants,
            'suspended_restaurants': suspended_restaurants,
            'recent_admins': recent_admins,
            'recent_restaurants': recent_restaurants,
            'total_employees': total_employees,
            'total_platform_orders': total_platform_orders,
            'total_platform_revenue': total_platform_revenue,
        })

    return render(request, 'dashboard/index.html', context)


@login_required
@role_required([User.Role.ADMIN, User.Role.MANAGER])
def customers_view(request):
    """Customer Directory & Management View with Calendar & Payment Method Filtering strictly scoped by tenant."""
    if not request.user.is_superuser and not getattr(request.user, 'can_view_financials', True):
        messages.warning(request, "Access restricted: Your account does not have permission to access Guests & Hospitality.")
        return redirect('dashboard:index')

    restaurant = getattr(request, 'restaurant', None) or get_current_restaurant(request)
    is_impersonating = getattr(request, 'is_impersonating', False) or is_impersonating_restaurant(request)

    search_query = request.GET.get('q', '').strip()
    date_str = request.GET.get('date', '').strip()
    payment_method = request.GET.get('payment_method', 'ALL').strip().upper()

    selected_date = None
    if date_str:
        try:
            selected_date = datetime.strptime(date_str, '%Y-%m-%d').date()
        except ValueError:
            date_str = ''

    today_date = timezone.localdate().strftime('%Y-%m-%d')
    yesterday_date = (timezone.localdate() - timedelta(days=1)).strftime('%Y-%m-%d')

    # 1. Fetch Invoices strictly scoped by tenant
    if restaurant:
        invoices_qs = Invoice.objects.filter(restaurant=restaurant)
    elif request.user.is_superuser and not is_impersonating:
        invoices_qs = Invoice.objects.all()
    else:
        invoices_qs = Invoice.objects.none()

    invoices_qs = invoices_qs.select_related(
        'table', 'session', 'session__table', 'order', 'order__table'
    ).prefetch_related(
        'payments',
        'session__orders__items__menu_item',
        'order__items__menu_item'
    ).order_by('-created_at')

    # 2. Fetch Standalone Orders (orders not linked to an invoice directly or through a session)
    if restaurant:
        orders_qs = Order.objects.filter(
            restaurant=restaurant,
            invoices__isnull=True,
            session__invoices__isnull=True
        )
    elif request.user.is_superuser and not is_impersonating:
        orders_qs = Order.objects.filter(
            invoices__isnull=True,
            session__invoices__isnull=True
        )
    else:
        orders_qs = Order.objects.none()

    orders_qs = orders_qs.select_related('table', 'session').prefetch_related('items__menu_item').order_by('-created_at')

    transactions = []

    # Process all invoices
    for inv in invoices_qs:
        # Determine payment method
        completed_payments = [p for p in inv.payments.all() if p.status == Payment.Status.COMPLETED]
        if completed_payments:
            latest_pay = sorted(completed_payments, key=lambda p: p.payment_date or inv.created_at, reverse=True)[0]
            raw_pm = (latest_pay.payment_method or '').upper()
            if raw_pm in ['UPI', 'ONLINE', 'QR', 'CARD', 'CREDIT_CARD', 'DEBIT_CARD']:
                pay_method = 'UPI'
            elif raw_pm == 'CASH':
                pay_method = 'CASH'
            else:
                pay_method = raw_pm
        elif inv.status == Invoice.Status.PAID:
            pay_method = 'CASH'
        else:
            pay_method = 'PENDING'

        # Payment method filter
        if payment_method in ['CASH', 'UPI'] and pay_method != payment_method:
            continue

        # Visit timestamp and date filtering
        visit_time = inv.paid_at or inv.created_at
        visit_date = timezone.localtime(visit_time).date() if timezone.is_aware(visit_time) else visit_time.date()

        if selected_date and visit_date != selected_date:
            continue

        # Table identification
        table_obj = inv.table or (inv.session.table if inv.session else None) or (inv.order.table if inv.order else None)
        if table_obj:
            table_number = table_obj.display_name
        elif inv.order and inv.order.order_type == Order.OrderType.TAKEAWAY:
            table_number = "Takeaway"
        else:
            table_number = "Dine-In"

        # Customer display name resolution
        c_name = ""
        if inv.customer_name and inv.customer_name.strip().lower() not in ['', 'guest']:
            c_name = inv.customer_name.strip()
        elif inv.order and inv.order.customer_name and inv.order.customer_name.strip().lower() not in ['', 'guest']:
            c_name = inv.order.customer_name.strip()
        elif inv.session and inv.session.customer_name and inv.session.customer_name.strip().lower() not in ['', 'guest']:
            c_name = inv.session.customer_name.strip()
        else:
            for p in completed_payments:
                if p.paid_by_name and p.paid_by_name.strip().lower() not in ['', 'guest']:
                    c_name = p.paid_by_name.strip()
                    break

        is_guest = False
        if not c_name:
            is_guest = True
            if inv.session and inv.session.session_name and inv.session.session_name.strip().lower() not in ['', 'guest']:
                c_name = f"{inv.session.session_name} ({table_number})"
            else:
                c_name = f"Guest ({table_number})"

        c_phone = inv.customer_phone or (inv.session.customer_phone if inv.session else '') or (inv.order.customer_phone if inv.order else '')
        if not c_phone:
            c_phone = "Not provided"

        # Dishes ordered aggregation
        items_map = {}
        if inv.session:
            for ord_obj in inv.session.orders.exclude(status=Order.Status.CANCELLED):
                for item in ord_obj.items.exclude(status='CANCELLED'):
                    item_name = item.menu_item.name if item.menu_item else (item.combo_name or "Menu Item")
                    if item_name not in items_map:
                        items_map[item_name] = {'name': item_name, 'quantity': 0, 'total_price': Decimal('0.00')}
                    items_map[item_name]['quantity'] += item.quantity
                    items_map[item_name]['total_price'] += item.total_price

        if inv.order:
            for item in inv.order.items.exclude(status='CANCELLED'):
                item_name = item.menu_item.name if item.menu_item else (item.combo_name or "Menu Item")
                if item_name not in items_map:
                    items_map[item_name] = {'name': item_name, 'quantity': 0, 'total_price': Decimal('0.00')}
                items_map[item_name]['quantity'] += item.quantity
                items_map[item_name]['total_price'] += item.total_price

        if not items_map and inv.session and hasattr(inv.session, 'cart'):
            for ci in inv.session.cart.items.all():
                item_name = ci.menu_item.name if ci.menu_item else (ci.combo_name or "Menu Item")
                price = (ci.unit_price_snapshot or Decimal('0.00')) * ci.quantity
                if item_name not in items_map:
                    items_map[item_name] = {'name': item_name, 'quantity': 0, 'total_price': Decimal('0.00')}
                items_map[item_name]['quantity'] += ci.quantity
                items_map[item_name]['total_price'] += price

        items_list = list(items_map.values())
        items_count = sum(it['quantity'] for it in items_list)
        order_num = inv.invoice_number

        # Text search matching
        if search_query:
            sq = search_query.lower()
            match = (
                sq in c_name.lower() or
                sq in c_phone.lower() or
                sq in table_number.lower() or
                sq in order_num.lower() or
                any(sq in it['name'].lower() for it in items_list)
            )
            if not match:
                continue

        transactions.append({
            'source': 'invoice',
            'id': inv.id,
            'name': c_name,
            'phone': c_phone,
            'is_guest': is_guest,
            'visit_time': visit_time,
            'order_number': order_num,
            'payment_method': pay_method,
            'table_number': table_number,
            'total_amount': inv.total_amount,
            'items_count': items_count,
            'items': items_list,
        })

    # Process standalone orders
    for ord_obj in orders_qs:
        pay_method = 'CASH' if ord_obj.status == Order.Status.COMPLETED else 'PENDING'

        if payment_method in ['CASH', 'UPI'] and pay_method != payment_method:
            continue

        visit_time = ord_obj.created_at
        visit_date = timezone.localtime(visit_time).date() if timezone.is_aware(visit_time) else visit_time.date()

        if selected_date and visit_date != selected_date:
            continue

        table_number = ord_obj.table.display_name if ord_obj.table else ("Takeaway" if ord_obj.order_type == Order.OrderType.TAKEAWAY else "Dine-In")

        c_name = ord_obj.customer_name.strip()
        is_guest = False
        if not c_name or c_name.lower() == 'guest':
            is_guest = True
            if ord_obj.session and ord_obj.session.session_name and ord_obj.session.session_name.strip().lower() not in ['', 'guest']:
                c_name = f"{ord_obj.session.session_name} ({table_number})"
            else:
                c_name = f"Guest ({table_number})"

        c_phone = ord_obj.customer_phone or "Not provided"

        items_map = {}
        for item in ord_obj.items.exclude(status='CANCELLED'):
            item_name = item.menu_item.name if item.menu_item else (item.combo_name or "Menu Item")
            if item_name not in items_map:
                items_map[item_name] = {'name': item_name, 'quantity': 0, 'total_price': Decimal('0.00')}
            items_map[item_name]['quantity'] += item.quantity
            items_map[item_name]['total_price'] += item.total_price

        items_list = list(items_map.values())
        items_count = sum(it['quantity'] for it in items_list)
        order_num = ord_obj.order_number

        if search_query:
            sq = search_query.lower()
            match = (
                sq in c_name.lower() or
                sq in c_phone.lower() or
                sq in table_number.lower() or
                sq in order_num.lower() or
                any(sq in it['name'].lower() for it in items_list)
            )
            if not match:
                continue

        transactions.append({
            'source': 'order',
            'id': ord_obj.id,
            'name': c_name,
            'phone': c_phone,
            'is_guest': is_guest,
            'visit_time': visit_time,
            'order_number': order_num,
            'payment_method': pay_method,
            'table_number': table_number,
            'total_amount': ord_obj.total_amount,
            'items_count': items_count,
            'items': items_list,
        })

    # Sort all transactions newest first
    transactions.sort(key=lambda x: x['visit_time'] or timezone.now(), reverse=True)

    total_filtered_orders_count = len(transactions)
    total_filtered_revenue = sum((t['total_amount'] for t in transactions), Decimal('0.00'))

    # Grouping customer cards
    grouped_customers = {}

    for t in transactions:
        if t['is_guest']:
            key = f"guest_{t['source']}_{t['id']}"
        elif t['phone'] != 'Not provided':
            key = f"cust_phone_{t['phone']}"
        else:
            key = f"cust_name_{t['name'].lower()}"

        if key not in grouped_customers:
            grouped_customers[key] = {
                'name': t['name'],
                'phone': t['phone'],
                'last_visit': t['visit_time'],
                'total_spent': Decimal('0.00'),
                'order_count': 0,
                'latest_order': {
                    'order_number': t['order_number'],
                    'payment_method': t['payment_method'],
                    'table_number': t['table_number'],
                    'total_amount': t['total_amount'],
                    'items_count': t['items_count'],
                    'items': t['items'],
                },
                'all_orders': [],
            }

        grouped_customers[key]['total_spent'] += t['total_amount']
        grouped_customers[key]['order_count'] += 1
        grouped_customers[key]['all_orders'].append(t)

    customer_data = []
    for c in grouped_customers.values():
        count = c['order_count']
        spent = c['total_spent']

        if count >= 10 or spent > Decimal('500.00'):
            tier = 'VIP Platinum'
            tier_badge = 'primary'
        elif count >= 5 or spent > Decimal('200.00'):
            tier = 'Regular Gold'
            tier_badge = 'success'
        else:
            tier = 'New Guest'
            tier_badge = 'secondary'

        c['tier'] = tier
        c['tier_badge'] = tier_badge
        c['orders_count'] = count
        c['badge_class'] = tier_badge
        customer_data.append(c)

    avg_spend = round(total_filtered_revenue / total_filtered_orders_count, 2) if total_filtered_orders_count > 0 else Decimal('0.00')

    context = {
        'customers': customer_data,
        'total_customers_count': len(customer_data),
        'total_filtered_orders_count': total_filtered_orders_count,
        'total_filtered_revenue': total_filtered_revenue,
        'avg_spend': avg_spend,
        'search_query': search_query,
        'selected_date': date_str,
        'date_str': date_str,
        'selected_payment_method': payment_method,
        'payment_method': payment_method,
        'today_date': today_date,
        'yesterday_date': yesterday_date,
    }
    return render(request, 'dashboard/customers.html', context)


def _build_analytics_context(request):
    restaurant = getattr(request, 'restaurant', None) or get_current_restaurant(request)
    is_impersonating = getattr(request, 'is_impersonating', False) or is_impersonating_restaurant(request)
    today = timezone.localdate()

    period = request.GET.get('period', '30d')
    start_str = request.GET.get('start_date', '').strip()
    end_str = request.GET.get('end_date', '').strip()

    if period == 'today':
        start_date, end_date = today, today
    elif period == '7d':
        start_date, end_date = today - timedelta(days=6), today
    elif period == 'month':
        start_date, end_date = today.replace(day=1), today
    elif period == 'custom' and start_str and end_str:
        try:
            start_date = datetime.strptime(start_str, '%Y-%m-%d').date()
            end_date = datetime.strptime(end_str, '%Y-%m-%d').date()
            if end_date < start_date:
                start_date, end_date = end_date, start_date
        except ValueError:
            period = '30d'
            start_date, end_date = today - timedelta(days=29), today
    else:
        period = '30d'
        start_date, end_date = today - timedelta(days=29), today

    if restaurant:
        inv_base = Invoice.objects.filter(restaurant=restaurant)
        orders_base = Order.objects.filter(restaurant=restaurant)
        cat_base = Category.objects.filter(restaurant=restaurant)
        items_base = OrderItem.objects.filter(order__restaurant=restaurant)
        pay_base = Payment.objects.filter(restaurant=restaurant, status=Payment.Status.COMPLETED)
    elif request.user.is_superuser and not is_impersonating:
        inv_base = Invoice.objects.all()
        orders_base = Order.objects.all()
        cat_base = Category.objects.all()
        items_base = OrderItem.objects.all()
        pay_base = Payment.objects.filter(status=Payment.Status.COMPLETED)
    else:
        inv_base = Invoice.objects.none()
        orders_base = Order.objects.none()
        cat_base = Category.objects.none()
        items_base = OrderItem.objects.none()
        pay_base = Payment.objects.none()

    today_invoices = inv_base.filter(paid_at__date=today, status=Invoice.Status.PAID)
    today_revenue = today_invoices.aggregate(total=Sum('total_amount'))['total'] or Decimal('0.00')

    monthly_invoices = inv_base.filter(paid_at__year=today.year, paid_at__month=today.month, status=Invoice.Status.PAID)
    monthly_revenue = monthly_invoices.aggregate(total=Sum('total_amount'))['total'] or today_revenue

    all_paid_invoices = inv_base.filter(status=Invoice.Status.PAID)
    total_lifetime_revenue = all_paid_invoices.aggregate(total=Sum('total_amount'))['total'] or monthly_revenue
    avg_order_value = all_paid_invoices.aggregate(avg=Avg('total_amount'))['avg'] or Decimal('0.00')

    period_orders = orders_base.filter(created_at__date__gte=start_date, created_at__date__lte=end_date)
    period_paid = inv_base.filter(status=Invoice.Status.PAID, created_at__date__gte=start_date, created_at__date__lte=end_date)
    period_revenue = period_paid.aggregate(total=Sum('total_amount'))['total'] or Decimal('0.00')
    tax_collected = period_paid.aggregate(total=Sum('tax_amount'))['total'] or Decimal('0.00')
    service_charge_collected = period_paid.aggregate(total=Sum('service_charge_amount'))['total'] or Decimal('0.00')
    packaging_fees = period_paid.aggregate(total=Sum('packaging_charge_amount'))['total'] or Decimal('0.00')
    delivery_fees = period_paid.aggregate(total=Sum('delivery_fee_amount'))['total'] or Decimal('0.00')
    discounts_given = inv_base.filter(created_at__date__gte=start_date, created_at__date__lte=end_date).aggregate(total=Sum('discount_amount'))['total'] or Decimal('0.00')
    refunds_issued = inv_base.filter(refund_status='COMPLETED', created_at__date__gte=start_date, created_at__date__lte=end_date).aggregate(total=Sum('refund_amount'))['total'] or Decimal('0.00')

    # Payment method distribution within range
    period_payments = pay_base.filter(payment_date__date__gte=start_date, payment_date__date__lte=end_date)
    payment_breakdown = list(
        period_payments.values('payment_method').annotate(total=Sum('amount'), tx_count=Count('id')).order_by('-total')
    )

    # Daily revenue trend across selected range
    daily_rows = (
        period_paid.annotate(day=TruncDate('created_at'))
        .values('day')
        .annotate(day_total=Sum('total_amount'))
        .order_by('day')
    )
    daily_map = {r['day']: float(r['day_total'] or 0) for r in daily_rows if r['day']}
    span_days = min(31, (end_date - start_date).days + 1)
    trend_labels = []
    trend_values = []
    for offset in range(span_days):
        d = end_date - timedelta(days=span_days - 1 - offset)
        trend_labels.append(d.strftime('%b %d'))
        trend_values.append(round(daily_map.get(d, 0.0), 2))

    top_dishes = list(
        items_base.filter(order__created_at__date__gte=start_date, order__created_at__date__lte=end_date)
        .exclude(status__in=['CANCELLED', 'UNAVAILABLE'])
        .values('menu_item__name', 'menu_item__price')
        .annotate(total_qty=Sum('quantity'), total_sales=Sum(F('quantity') * F('unit_price')))
        .order_by('-total_qty')[:8]
    )

    categories_stats = cat_base.annotate(items_count=Count('items'))

    dine_in_count = period_orders.filter(order_type=Order.OrderType.DINE_IN).count()
    takeaway_count = period_orders.filter(order_type__in=[Order.OrderType.TAKEAWAY, Order.OrderType.PARCEL_PICKUP]).count()
    delivery_count = period_orders.filter(order_type=Order.OrderType.DELIVERY).count()

    # Staff & Delivery Metrics
    staff_perf = list(
        period_orders.filter(accepted_by__isnull=False)
        .values('accepted_by__username', 'accepted_by__first_name', 'accepted_by__last_name', 'accepted_by__role')
        .annotate(orders_handled=Count('id'), revenue_handled=Sum('total_amount'))
        .order_by('-orders_handled')[:6]
    )
    delivery_delivered = period_orders.filter(order_type=Order.OrderType.DELIVERY, status__in=[Order.Status.DELIVERED, Order.Status.COMPLETED]).count()
    delivery_failed = period_orders.filter(order_type=Order.OrderType.DELIVERY, status__in=[Order.Status.DELIVERY_FAILED, Order.Status.RETURNED]).count()

    return {
        'restaurant': restaurant,
        'today': today,
        'period': period,
        'start_date': start_date,
        'end_date': end_date,
        'today_revenue': today_revenue,
        'monthly_revenue': monthly_revenue,
        'period_revenue': period_revenue,
        'total_lifetime_revenue': total_lifetime_revenue,
        'avg_order_value': round(avg_order_value, 2),
        'tax_collected': tax_collected,
        'service_charge_collected': service_charge_collected,
        'packaging_fees': packaging_fees,
        'delivery_fees': delivery_fees,
        'discounts_given': discounts_given,
        'refunds_issued': refunds_issued,
        'payment_breakdown': payment_breakdown,
        'trend_labels_json': json.dumps(trend_labels),
        'trend_values_json': json.dumps(trend_values),
        'top_dishes': top_dishes,
        'categories_stats': categories_stats,
        'dine_in_count': dine_in_count,
        'takeaway_count': takeaway_count,
        'delivery_count': delivery_count,
        'total_orders': period_orders.count(),
        'staff_performance': staff_perf,
        'delivery_delivered': delivery_delivered,
        'delivery_failed': delivery_failed,
    }


@login_required
@role_required([User.Role.ADMIN, User.Role.MANAGER])
def analytics_view(request):
    """Sales & Analytics Executive Report strictly scoped by tenant and date filter."""
    if not request.user.is_superuser and not getattr(request.user, 'can_view_financials', True):
        messages.warning(request, "Access restricted: Your account does not have permission to access Analytics & System Reports.")
        return redirect('dashboard:index')
    return render(request, 'dashboard/analytics.html', _build_analytics_context(request))


def _safe_csv_cell(val):
    s = '' if val is None else str(val)
    if s and s[0] in ('=', '+', '-', '@', '\t', '\r'):
        return "'" + s
    return s


@login_required
@role_required([User.Role.ADMIN, User.Role.MANAGER])
def analytics_export_csv(request):
    if not request.user.is_superuser and not getattr(request.user, 'can_view_financials', True):
        return HttpResponse(status=403)
    ctx = _build_analytics_context(request)
    buf = io.StringIO()
    writer = csv.writer(buf)
    rest_name = _safe_csv_cell(ctx['restaurant'].name if ctx['restaurant'] else 'Platform Summary')
    writer.writerow(['Growwpark Analytics Report', rest_name, f"{ctx['start_date']} to {ctx['end_date']}"])
    writer.writerow([])
    writer.writerow(['Metric', 'Value'])
    writer.writerow(['Period Revenue', f"{ctx['period_revenue']:.2f}"])
    writer.writerow(['Today Revenue', f"{ctx['today_revenue']:.2f}"])
    writer.writerow(['Monthly Revenue', f"{ctx['monthly_revenue']:.2f}"])
    writer.writerow(['Average Order Value', f"{ctx['avg_order_value']:.2f}"])
    writer.writerow(['Tax Collected', f"{ctx['tax_collected']:.2f}"])
    writer.writerow(['Service Charges', f"{ctx['service_charge_collected']:.2f}"])
    writer.writerow(['Packaging Fees', f"{ctx['packaging_fees']:.2f}"])
    writer.writerow(['Delivery Fees', f"{ctx['delivery_fees']:.2f}"])
    writer.writerow(['Discounts Given', f"{ctx['discounts_given']:.2f}"])
    writer.writerow(['Refunds Issued', f"{ctx['refunds_issued']:.2f}"])
    writer.writerow(['Dine-In Orders', ctx['dine_in_count']])
    writer.writerow(['Takeaway / Parcel Orders', ctx['takeaway_count']])
    writer.writerow(['Delivery Orders', ctx['delivery_count']])
    writer.writerow([])
    writer.writerow(['Top Selling Dish', 'Unit Price', 'Qty Sold', 'Gross Sales'])
    for d in ctx['top_dishes']:
        writer.writerow([_safe_csv_cell(d['menu_item__name']), d['menu_item__price'], d['total_qty'], d['total_sales']])

    resp = HttpResponse(buf.getvalue(), content_type='text/csv; charset=utf-8')
    resp['Content-Disposition'] = f'attachment; filename="analytics_{ctx["start_date"]}_{ctx["end_date"]}.csv"'
    return resp


@login_required
@role_required([User.Role.ADMIN, User.Role.MANAGER])
def analytics_export_pdf(request):
    if not request.user.is_superuser and not getattr(request.user, 'can_view_financials', True):
        return HttpResponse(status=403)
    from PIL import Image, ImageDraw
    ctx = _build_analytics_context(request)
    rest_name = ctx['restaurant'].name if ctx['restaurant'] else 'Growwpark Platform'

    img = Image.new('RGB', (1240, 1754), '#FFFFFF')
    draw = ImageDraw.Draw(img)
    y = 60
    draw.text((60, y), f"GROWWPARK ANALYTICS REPORT - {rest_name.upper()}", fill='#191520')
    y += 36
    draw.text((60, y), f"Date Range: {ctx['start_date']} to {ctx['end_date']} | Generated: {ctx['today']}", fill='#49404F')
    y += 50

    rows = [
        ("Period Revenue", f"{ctx['period_revenue']:.2f}"),
        ("Today's Revenue", f"{ctx['today_revenue']:.2f}"),
        ("Monthly Revenue", f"{ctx['monthly_revenue']:.2f}"),
        ("Average Order Value", f"{ctx['avg_order_value']:.2f}"),
        ("Total Orders Placed", str(ctx['total_orders'])),
        ("Dine-In / Parcel / Delivery", f"{ctx['dine_in_count']} / {ctx['takeaway_count']} / {ctx['delivery_count']}"),
        ("Tax Collected", f"{ctx['tax_collected']:.2f}"),
        ("Service Charge Collected", f"{ctx['service_charge_collected']:.2f}"),
        ("Packaging & Delivery Fees", f"{ctx['packaging_fees'] + ctx['delivery_fees']:.2f}"),
        ("Discounts Given", f"{ctx['discounts_given']:.2f}"),
        ("Refunds Completed", f"{ctx['refunds_issued']:.2f}"),
    ]
    for label, val in rows:
        draw.text((60, y), f"{label}:", fill='#211B2B')
        draw.text((520, y), val, fill='#24534E')
        y += 32

    y += 30
    draw.text((60, y), "TOP SELLING DISHES", fill='#B77B60')
    y += 30
    for d in ctx['top_dishes'][:10]:
        draw.text((60, y), f"- {d['menu_item__name']} (Qty: {d['total_qty']}) -> Gross: {d['total_sales']}", fill='#191520')
        y += 28

    pdf_buf = io.BytesIO()
    img.save(pdf_buf, format='PDF', resolution=150.0)
    resp = HttpResponse(pdf_buf.getvalue(), content_type='application/pdf')
    resp['Content-Disposition'] = f'attachment; filename="analytics_{ctx["start_date"]}_{ctx["end_date"]}.pdf"'
    return resp


@login_required
@role_required([User.Role.ADMIN, User.Role.MANAGER])
def reviews_view(request):
    """Customer Reviews & Feedback Ratings View strictly scoped by tenant."""

    restaurant = getattr(request, 'restaurant', None) or get_current_restaurant(request)
    is_impersonating = getattr(request, 'is_impersonating', False) or is_impersonating_restaurant(request)

    if restaurant:
        reviews = CustomerReview.objects.filter(restaurant=restaurant).order_by('-created_at')
    elif request.user.is_superuser and not is_impersonating:
        reviews = CustomerReview.objects.all().order_by('-created_at')
    else:
        reviews = CustomerReview.objects.none()

    total_reviews = reviews.count()
    avg_rating = reviews.aggregate(avg=Avg('rating'))['avg'] or 5.0
    avg_food = reviews.aggregate(avg=Avg('food_rating'))['avg'] or 5.0
    avg_service = reviews.aggregate(avg=Avg('service_rating'))['avg'] or 5.0
    avg_ambiance = reviews.aggregate(avg=Avg('ambiance_rating'))['avg'] or 5.0

    star_5 = reviews.filter(rating=5).count()
    star_4 = reviews.filter(rating=4).count()
    star_3 = reviews.filter(rating=3).count()
    star_2 = reviews.filter(rating=2).count()
    star_1 = reviews.filter(rating=1).count()

    context = {
        'reviews': reviews,
        'total_reviews': total_reviews,
        'avg_rating': round(avg_rating, 1),
        'avg_food': round(avg_food, 1),
        'avg_service': round(avg_service, 1),
        'avg_ambiance': round(avg_ambiance, 1),
        'star_5': star_5,
        'star_4': star_4,
        'star_3': star_3,
        'star_2': star_2,
        'star_1': star_1,
    }
    return render(request, 'dashboard/reviews.html', context)


@login_required
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.CASHIER, User.Role.WAITER, User.Role.CHEF, User.Role.KITCHEN, User.Role.PACKING, User.Role.DELIVERY])
def notifications_view(request):
    """Real-Time Notifications & Activity Log strictly filtered by restaurant tenant."""
    restaurant = getattr(request, 'restaurant', None) or get_current_restaurant(request)
    is_impersonating = getattr(request, 'is_impersonating', False) or is_impersonating_restaurant(request)

    if restaurant:
        orders_qs = Order.objects.filter(restaurant=restaurant).select_related('table', 'session').order_by('-created_at')
        payments_qs = Payment.objects.filter(restaurant=restaurant).select_related('invoice__session', 'invoice__table').order_by('-payment_date')
        sessions_qs = CustomerSession.objects.filter(restaurant=restaurant).select_related('table').order_by('-created_at')
        bill_reqs_qs = BillRequest.objects.filter(restaurant=restaurant).select_related('table', 'session', 'accepted_by').order_by('-requested_at')
        extra_food_qs = ExtraFoodOrderLog.objects.filter(order__restaurant=restaurant).select_related('order', 'table').order_by('-created_at')
    elif request.user.is_superuser and not is_impersonating:
        orders_qs = Order.objects.select_related('table', 'session').order_by('-created_at')
        payments_qs = Payment.objects.select_related('invoice__session', 'invoice__table').order_by('-payment_date')
        sessions_qs = CustomerSession.objects.select_related('table').order_by('-created_at')
        bill_reqs_qs = BillRequest.objects.select_related('table', 'session', 'accepted_by').order_by('-requested_at')
        extra_food_qs = ExtraFoodOrderLog.objects.select_related('order', 'table').order_by('-created_at')
    else:
        orders_qs = Order.objects.none()
        payments_qs = Payment.objects.none()
        sessions_qs = CustomerSession.objects.none()
        bill_reqs_qs = BillRequest.objects.none()
        extra_food_qs = ExtraFoodOrderLog.objects.none()

    recent_orders = orders_qs[:15]
    recent_payments = payments_qs[:15]
    recent_sessions = sessions_qs[:15]
    recent_bill_reqs = bill_reqs_qs[:15]
    recent_extra_food = extra_food_qs[:15]

    from superadmin.models import RestaurantConfig
    curr_sym = RestaurantConfig.get_config(restaurant).currency if restaurant else '$'

    events = []
    for br in recent_bill_reqs:
        table_num = br.table.table_number if br.table else 'N/A'
        cust_name = br.session.session_name if br.session else 'Customer'
        events.append({
            'type': 'bill_req',
            'icon': 'bi-bell-fill',
            'color': 'warning',
            'title': f"Bill Requested: Table {table_num}",
            'desc': f"{cust_name} at Table {table_num} requested their bill of {curr_sym}{br.total_amount} [Status: {br.get_status_display()}]",
            'time': br.requested_at,
            'link': f"/billing/requests/{br.id}/",
        })

    for ef in recent_extra_food:
        table_str = ef.table_name or (ef.table.table_number if ef.table else 'N/A')
        events.append({
            'type': 'extra_food',
            'icon': 'bi-fire',
            'color': 'warning',
            'title': f"Extra Food Ordered: Table {table_str}",
            'desc': f"{ef.added_by_name} added extra {ef.quantity}x {ef.item_name} for Table {table_str} ({curr_sym}{ef.total_price})",
            'time': ef.created_at,
            'link': f"/orders/{ef.order_id}/",
        })

    for o in recent_orders:
        table_str = f"Table {o.table.table_number}" if o.table else o.get_order_type_display()
        events.append({
            'type': 'order',
            'icon': 'bi-bag-check-fill',
            'color': 'primary',
            'title': f"Order {o.order_number} ({table_str})",
            'desc': f"{o.customer_name} placed order for {curr_sym}{o.total_amount} [{o.get_status_display()}]",
            'time': o.created_at,
            'link': f"/orders/{o.id}/",
        })

    for p in recent_payments:
        inv = p.invoice
        table_str = f"Table {inv.table.table_number}" if inv and inv.table else "Direct POS"
        events.append({
            'type': 'payment',
            'icon': 'bi-cash-coin',
            'color': 'success',
            'title': f"Payment Received: {curr_sym}{p.amount}",
            'desc': f"Settled via {p.get_payment_method_display()} for {table_str}",
            'time': p.payment_date,
            'link': f"/billing/{p.invoice_id}/",
        })

    for s in recent_sessions:
        table_str = f"Table {s.table.table_number}" if s.table else "Table"
        events.append({
            'type': 'session',
            'icon': 'bi-people-fill',
            'color': 'info',
            'title': f"Guest Seated: {table_str}",
            'desc': f"{s.customer_name} ({s.guest_count} guests) joined dining session [{s.session_name}]",
            'time': s.created_at,
            'link': f"/tables/{s.table.table_number if s.table else ''}/",
        })

    # Sort events by time descending
    events.sort(key=lambda x: x['time'] if x['time'] else timezone.now(), reverse=True)

    return render(request, 'dashboard/notifications.html', {
        'events': events[:40],
        'total_events': len(events),
    })


@login_required
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.CASHIER])
def cashier_dashboard(request):
    """Dedicated Cashier Operations Desk strictly scoped by restaurant tenant."""
    today = timezone.localdate()
    restaurant = getattr(request, 'restaurant', None) or get_current_restaurant(request)
    is_impersonating = getattr(request, 'is_impersonating', False) or is_impersonating_restaurant(request)

    if restaurant:
        invoices_qs = Invoice.objects.filter(restaurant=restaurant).select_related('table', 'session', 'order').prefetch_related('payments')
        orders_qs = Order.objects.filter(restaurant=restaurant).select_related('table', 'session', 'server').prefetch_related('items__menu_item')
        tables_qs = DiningTable.objects.filter(restaurant=restaurant, is_active=True)
    elif request.user.is_superuser and not is_impersonating:
        invoices_qs = Invoice.objects.select_related('table', 'session', 'order').prefetch_related('payments')
        orders_qs = Order.objects.select_related('table', 'session', 'server').prefetch_related('items__menu_item')
        tables_qs = DiningTable.objects.filter(is_active=True)
    else:
        invoices_qs = Invoice.objects.none()
        orders_qs = Order.objects.none()
        tables_qs = DiningTable.objects.none()

    # 2. Key Operational Counter Metrics
    unpaid_invoices = invoices_qs.exclude(status=Invoice.Status.PAID).order_by('-created_at')
    unpaid_bills_count = unpaid_invoices.count()
    unpaid_balance_total = sum(inv.balance_due for inv in unpaid_invoices)

    today_paid_invoices = invoices_qs.filter(paid_at__date=today, status=Invoice.Status.PAID)
    today_paid_count = today_paid_invoices.count()
    today_collected_total = today_paid_invoices.aggregate(total=Sum('total_amount'))['total'] or Decimal('0.00')

    active_orders_count = orders_qs.exclude(status__in=[Order.Status.COMPLETED, Order.Status.CANCELLED, Order.Status.SERVED]).count()

    occupied_tables_count = tables_qs.filter(
        status__in=[DiningTable.Status.OCCUPIED, DiningTable.Status.PARTIALLY_OCCUPIED, DiningTable.Status.BILL_REQUESTED]
    ).count()
    total_tables_count = tables_qs.count()

    pending_kitchen_count = orders_qs.filter(
        status__in=[Order.Status.PENDING, Order.Status.ACCEPTED, 'PLACED', Order.Status.PREPARING, 'IN_KITCHEN']
    ).count()
    today_orders_count = orders_qs.filter(created_at__date=today).count()

    # 3. Search & Filter for Cashier Billing workflow
    search_q = request.GET.get('q', '').strip()
    table_filter = request.GET.get('table', '').strip()

    pending_bills = unpaid_invoices
    if search_q:
        pending_bills = pending_bills.filter(
            Q(invoice_number__icontains=search_q) |
            Q(order__order_number__icontains=search_q) |
            Q(table__table_number__icontains=search_q) |
            Q(order__customer_name__icontains=search_q) |
            Q(session__session_name__icontains=search_q) |
            Q(customer_name__icontains=search_q)
        )
    if table_filter:
        pending_bills = pending_bills.filter(table__table_number__iexact=table_filter)

    # 4. Recent settled transactions
    recent_settled = invoices_qs.filter(status=Invoice.Status.PAID).order_by('-paid_at')[:8]

    # 5. Tables for quick table selector
    tables_list = tables_qs.order_by('table_number')

    context = {
        'today': today,
        'unpaid_bills_count': unpaid_bills_count,
        'unpaid_balance_total': unpaid_balance_total,
        'today_paid_count': today_paid_count,
        'today_collected_total': today_collected_total,
        'active_orders_count': active_orders_count,
        'occupied_tables_count': occupied_tables_count,
        'total_tables_count': total_tables_count,
        'pending_kitchen_count': pending_kitchen_count,
        'today_orders_count': today_orders_count,
        'pending_bills': pending_bills,
        'recent_settled': recent_settled,
        'tables_list': tables_list,
        'search_q': search_q,
        'table_filter': table_filter,
    }
    return render(request, 'dashboard/cashier.html', context)


@login_required
@role_required([User.Role.ADMIN, User.Role.MANAGER])
def restaurant_settings_view(request):
    """Tenant-scoped Restaurant Profile, Hours, Holidays, Fulfilment, Charges & Smart QR Security Settings."""
    import base64
    from superadmin.models import RestaurantConfig
    from .forms import TenantRestaurantSettingsForm

    if not request.user.is_superuser and request.user.role == User.Role.MANAGER:
        if getattr(request.user, 'admin_access_level', 'FULL') not in ('FULL', 'OPERATIONS'):
            messages.error(request, "Your access level does not permit modifying restaurant settings.")
            return redirect('dashboard:index')

    restaurant = getattr(request, 'restaurant', None) or get_current_restaurant(request)
    if not restaurant:
        messages.info(request, "Please impersonate or assign a restaurant tenant to edit tenant-specific settings.")
        return redirect('superadmin:general_settings' if request.user.is_superuser else 'dashboard:index')

    config = RestaurantConfig.get_config(restaurant)

    if request.method == 'POST':
        form = TenantRestaurantSettingsForm(request.POST, request.FILES, instance=config, restaurant=restaurant)
        if form.is_valid():
            cfg = form.save()
            # Sync primary restaurant profile fields & logo safely
            rest_changed = False
            if cfg.restaurant_name and cfg.restaurant_name != restaurant.name:
                if not Restaurant.objects.filter(name=cfg.restaurant_name).exclude(pk=restaurant.pk).exists():
                    restaurant.name = cfg.restaurant_name
                    rest_changed = True
            for field_name in ('phone', 'email', 'address'):
                val = getattr(cfg, field_name, '')
                if val != getattr(restaurant, field_name, ''):
                    setattr(restaurant, field_name, val)
                    rest_changed = True

            if request.POST.get('remove_restaurant_logo') == '1':
                if restaurant.logo:
                    try:
                        if restaurant.logo.storage.exists(restaurant.logo.name):
                            restaurant.logo.delete(save=False)
                    except Exception:
                        pass
                    restaurant.logo = None
                restaurant.logo_base64 = ''
                rest_changed = True
            else:
                logo_file = form.cleaned_data.get('restaurant_logo')
                if logo_file:
                    restaurant.logo = logo_file
                    try:
                        logo_file.seek(0)
                        raw = logo_file.read()
                        logo_file.seek(0)
                        ext = (logo_file.name.rsplit('.', 1)[-1] or '').lower()
                        mime = 'image/svg+xml' if ext == 'svg' else ('image/png' if ext == 'png' else ('image/webp' if ext == 'webp' else 'image/jpeg'))
                        restaurant.logo_base64 = f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}"
                    except Exception:
                        pass
                    rest_changed = True

            if rest_changed:
                restaurant.save()

            from superadmin.models import SecurityAuditLog
            SecurityAuditLog.log_event(
                request,
                action='LOCATION_CONFIG_UPDATED',
                target_type='RestaurantConfig',
                target_id=cfg.id,
                restaurant=restaurant,
                details=(
                    f"Updated restaurant/location settings: geofence_enabled={cfg.location_verification_enabled}, "
                    f"radius={cfg.geofence_radius_meters}m, max_acc={cfg.max_gps_accuracy_meters}m, "
                    f"expiry={cfg.qr_auth_expiry_minutes}m."
                ),
            )

            messages.success(request, f"Settings saved for {restaurant.name}.")
            return redirect('dashboard:restaurant_settings')
        else:
            messages.error(request, "Please correct the errors in your restaurant settings.")
    else:
        form = TenantRestaurantSettingsForm(instance=config, restaurant=restaurant)

    return render(request, 'dashboard/restaurant_settings.html', {
        'form': form,
        'config': config,
        'restaurant': restaurant,
    })
