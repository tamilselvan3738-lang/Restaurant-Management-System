import json
import logging
from decimal import Decimal, InvalidOperation
from django.shortcuts import render, redirect, get_object_or_404
from django.http import JsonResponse, Http404
from django.urls import reverse
from django.contrib.auth.decorators import login_required
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from django.contrib import messages
from django.conf import settings
from django.utils import timezone
from django.db import IntegrityError, transaction
from django.db.models import Q, Prefetch
from django.core.paginator import Paginator
from accounts.models import User
from accounts.decorators import role_required
from accounts.security_utils import check_and_increment_rate_limit, get_trusted_client_ip
from accounts.tenant_utils import get_current_restaurant, get_tenant_object_or_404, filter_by_tenant, is_impersonating_restaurant
from orders.models import Order, OrderItem, OrderStatusHistory
from superadmin.models import RestaurantConfig, SecurityAuditLog

logger = logging.getLogger(__name__)
from tables.models import DiningTable, CustomerSession
from .models import Invoice, Payment, ConsolidatedBill, ConsolidatedBillItem, ConsolidatedPayment, BillRequest
from .forms import PaymentForm, DiscountApplyForm, ConsolidatedPaymentForm
from .razorpay_service import (
    RazorpayError,
    create_razorpay_order,
    is_razorpay_configured,
    verify_razorpay_payment_signature,
    verify_razorpay_webhook_signature,
)

@login_required
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.CASHIER])
def invoice_list(request):
    """
    Retired page redirected to the active Bill Requests command center.
    """
    return redirect('billing:bill_request_list')


@login_required
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.CASHIER])
def generate_or_view_invoice(request, order_id):
    order = get_tenant_object_or_404(Order.objects.prefetch_related('items'), request, id=order_id)
    if order.session and order.session.invoices.exists():
        inv = order.session.invoices.first()
        inv.recalculate(save=True)
        return redirect('billing:invoice_detail', invoice_id=inv.id)

    existing = Invoice.objects.filter(order=order).first()
    if existing:
        existing.recalculate(save=True)
        return redirect('billing:invoice_detail', invoice_id=existing.id)

    restaurant = get_current_restaurant(request) or order.restaurant
    inv = Invoice.objects.create(
        restaurant=restaurant,
        order=order,
        session=order.session,
        table=order.table,
        invoice_type=Invoice.InvoiceType.SESSION_BILL if order.session else Invoice.InvoiceType.SINGLE_ORDER
    )
    inv.recalculate(save=True)
    messages.success(request, f"Invoice {inv.invoice_number} generated for {order.order_number}.")
    return redirect('billing:invoice_detail', invoice_id=inv.id)


@login_required
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.CASHIER])
def invoice_detail(request, invoice_id):
    invoice = get_tenant_object_or_404(
        Invoice.objects.select_related('table', 'session', 'order').prefetch_related('payments__cashier'),
        request,
        id=invoice_id
    )

    # Recalculate invoice to ensure live order amounts are synced
    invoice.recalculate(save=True)

    payment_form = PaymentForm(initial={'amount': invoice.balance_due, 'tendered_amount': invoice.balance_due})
    discount_form = DiscountApplyForm(initial={'discount_amount': invoice.discount_amount, 'discount_notes': invoice.discount_notes})

    # Orders associated with this invoice (via session or single order)
    if invoice.session:
        orders = invoice.session.orders.exclude(status=Order.Status.CANCELLED).prefetch_related('items__menu_item')
    elif invoice.order:
        orders = [invoice.order]
    else:
        orders = []

    return render(request, 'billing/invoice_detail.html', {
        'invoice': invoice,
        'orders': orders,
        'payment_form': payment_form,
        'discount_form': discount_form,
        'paid_success': request.GET.get('paid_success') == '1',
        'razorpay_enabled': is_razorpay_configured(),
    })


@login_required
@require_POST
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.CASHIER])
def process_payment(request, invoice_id):
    with transaction.atomic():
        invoice = Invoice.objects.select_for_update().filter(id=invoice_id).first()
        if not invoice:
            raise Http404("Invoice not found")

        # Tenant isolation validation
        if not (request.user.is_superuser and not is_impersonating_restaurant(request)):
            rest = get_current_restaurant(request)
            if not rest or invoice.restaurant_id != rest.id:
                raise Http404("Invoice not found")

        if invoice.status == Invoice.Status.MERGED or invoice.consolidated_bill_id:
            messages.error(request, "This bill has been merged into a consolidated bill and cannot be paid separately.")
            return redirect('billing:consolidated_detail', bill_id=invoice.consolidated_bill_id)

        if invoice.status == Invoice.Status.PAID:
            messages.info(request, "This invoice is already fully settled and paid.")
            return redirect('billing:invoice_detail', invoice_id=invoice.id)

        form = PaymentForm(request.POST)
        if form.is_valid():
                payment = form.save(commit=False)
                if payment.amount > invoice.balance_due:
                    messages.error(request, f"Payment amount (₹{payment.amount}) cannot exceed remaining balance (₹{invoice.balance_due}).")
                    return redirect('billing:invoice_detail', invoice_id=invoice.id)
                payment.invoice = invoice
                payment.restaurant = invoice.restaurant
                payment.cashier = request.user

                # Handle cash tendered & change calculation
                if payment.payment_method == Payment.PaymentMethod.CASH and payment.tendered_amount > payment.amount:
                    payment.change_returned = payment.tendered_amount - payment.amount
                else:
                    payment.change_returned = Decimal('0.00')

                payment.status = Payment.Status.COMPLETED
                payment.save()

                SecurityAuditLog.log_event(
                    request,
                    action='PAYMENT_RECORDED',
                    target_type='Invoice',
                    target_id=invoice.id,
                    restaurant=invoice.restaurant,
                    details=f"Recorded {payment.payment_method} payment of {payment.amount} on {invoice.invoice_number}.",
                )

                # Recalculate invoice status
                invoice.recalculate(save=True)

                if invoice.status == Invoice.Status.PAID:
                    # Payment does NOT automatically release seats; staff/guests close session on departure.
                    if not invoice.session and invoice.order and invoice.order.status == Order.Status.SERVED:
                        invoice.order.status = Order.Status.COMPLETED
                        invoice.order.save(update_fields=['status'])

                    messages.success(request, f"Full payment of ₹{payment.amount} received! Change to return: ₹{payment.change_returned}. Close the dining session when guests depart.")
                    return redirect(f"{reverse('billing:invoice_detail', args=[invoice.id])}?paid_success=1")
                else:
                    messages.warning(request, f"Partial payment of ₹{payment.amount} recorded. Remaining balance: ₹{invoice.balance_due}.")
                    return redirect('billing:invoice_detail', invoice_id=invoice.id)
        else:
            for field, errs in form.errors.items():
                for err in errs:
                    messages.error(request, f"{err}")

    return redirect('billing:invoice_detail', invoice_id=invoice_id)


@login_required
@require_POST
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.CASHIER])
def split_bill(request, invoice_id):
    invoice = get_tenant_object_or_404(Invoice, request, id=invoice_id)
    if request.method == 'POST':
        try:
            count = max(1, int(request.POST.get('split_count', 1)))
            invoice.split_count = count
            invoice.save(update_fields=['split_count'])
            messages.success(request, f"Bill split into {count} equal shares of ₹{invoice.split_amount_per_person} each.")
        except ValueError:
            pass
    return redirect('billing:invoice_detail', invoice_id=invoice.id)


@login_required
@require_POST
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.CASHIER])
def apply_discount(request, invoice_id):
    if not request.user.is_superuser and not getattr(request.user, 'can_manage_discounts', True):
        messages.error(request, "You do not have permission to apply discounts.")
        return redirect('billing:invoice_detail', invoice_id=invoice_id)

    with transaction.atomic():
        invoice = get_tenant_object_or_404(Invoice.objects.select_for_update(), request, id=invoice_id)
        if invoice.status in [Invoice.Status.PAID, Invoice.Status.MERGED, Invoice.Status.REFUNDED]:
            messages.error(request, f"Cannot apply a discount to a {invoice.get_status_display()} invoice.")
            return redirect('billing:invoice_detail', invoice_id=invoice.id)

        form = DiscountApplyForm(request.POST)
        if form.is_valid():
            discount_amount = form.cleaned_data['discount_amount']
            discount_notes = form.cleaned_data['discount_notes']
            max_discount = (
                invoice.subtotal
                + invoice.tax_amount
                + invoice.service_charge_amount
                + invoice.packaging_charge_amount
                + invoice.delivery_fee_amount
            )
            if discount_amount > max_discount:
                messages.error(request, f"Discount (₹{discount_amount}) cannot exceed gross invoice total (₹{max_discount}).")
                return redirect('billing:invoice_detail', invoice_id=invoice.id)

            invoice.discount_amount = discount_amount
            invoice.discount_notes = discount_notes
            invoice.recalculate(save=True)
            SecurityAuditLog.log_event(
                request,
                action='INVOICE_DISCOUNT_APPLIED',
                target_type='Invoice',
                target_id=invoice.id,
                restaurant=invoice.restaurant,
                details=f"Discount ₹{discount_amount} applied on {invoice.invoice_number}. Notes: {discount_notes}",
            )
            messages.success(request, f"Discount of ₹{discount_amount} applied successfully.")

    return redirect('billing:invoice_detail', invoice_id=invoice.id)


@login_required
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.CASHIER])
def print_receipt(request, invoice_id):
    invoice = get_tenant_object_or_404(
        Invoice.objects.select_related('table', 'session', 'order').prefetch_related('payments'),
        request,
        id=invoice_id
    )

    if invoice.session:
        orders = invoice.session.orders.exclude(status=Order.Status.CANCELLED).prefetch_related('items__menu_item')
    elif invoice.order:
        orders = [invoice.order]
    else:
        orders = []

    return render(request, 'billing/print_receipt.html', {
        'invoice': invoice,
        'orders': orders,
    })


# ==============================================================================
# MERGE CUSTOMER BILLS & CONSOLIDATED BILLING WORKFLOW
# ==============================================================================

@login_required
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.CASHIER])
def merge_bills_select(request):
    """
    Step 1 & 2: Displays eligible active and unpaid customer bills belonging to the user's restaurant.
    Allows Admin or Cashier to select two or more bills to combine into one consolidated bill.
    """
    # Base query: eligible unpaid or partially paid bills not yet merged into another consolidated bill
    invoices = Invoice.objects.filter(
        status__in=[Invoice.Status.UNPAID, Invoice.Status.PARTIALLY_PAID],
        consolidated_bill__isnull=True
    ).select_related('table', 'session', 'order').prefetch_related(
        'payments',
        'session__orders__items__menu_item',
        'order__items__menu_item'
    )
    invoices = filter_by_tenant(invoices, request).order_by('-created_at')

    # Handle selection submission -> forward to preview
    if request.method == 'POST':
        selected_ids = request.POST.getlist('selected_invoices')
        if len(selected_ids) < 2:
            messages.error(request, "Please select at least two customer bills to merge.")
            return redirect('billing:merge_bills_select')

        # Store in session and redirect to confirmation preview
        request.session['merge_invoice_ids'] = selected_ids
        return redirect('billing:merge_bills_preview')

    # Decorate invoices with ordered items summary for display
    invoice_data = []
    for inv in invoices:
        items_summary = []
        if inv.session:
            for ord_obj in inv.session.orders.exclude(status=Order.Status.CANCELLED):
                for item in ord_obj.items.exclude(status='CANCELLED'):
                    items_summary.append(f"{item.quantity}x {item.menu_item.name}")
        elif inv.order:
            for item in inv.order.items.exclude(status='CANCELLED'):
                items_summary.append(f"{item.quantity}x {item.menu_item.name}")

        invoice_data.append({
            'invoice': inv,
            'items_summary': items_summary,
            'items_text': ", ".join(items_summary) if items_summary else "No dishes recorded",
        })

    return render(request, 'billing/merge_bills_select.html', {
        'invoice_data': invoice_data,
        'total_eligible': len(invoice_data),
    })


@login_required
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.CASHIER])
def merge_bills_preview(request):
    """
    Step 3: Merge Confirmation Preview displaying:
    - All selected original bills
    - All food items from each bill
    - Original table numbers & session references
    - Individual bill amounts & combined subtotal, taxes, discounts, service charges, final total
    - Two options: Confirm Merge or Cancel
    """
    selected_ids = request.session.get('merge_invoice_ids', [])
    if len(selected_ids) < 2:
        messages.error(request, "Please select at least two customer bills to merge.")
        return redirect('billing:merge_bills_select')

    # Fetch and validate all selected invoices with tenant filtering
    invoices = Invoice.objects.filter(
        id__in=selected_ids,
        status__in=[Invoice.Status.UNPAID, Invoice.Status.PARTIALLY_PAID],
        consolidated_bill__isnull=True
    ).select_related('table', 'session', 'order').prefetch_related(
        'payments',
        'session__orders__items__menu_item',
        'order__items__menu_item'
    )
    invoices = filter_by_tenant(invoices, request)

    if invoices.count() < 2:
        messages.error(request, "One or more selected bills are no longer eligible for merging. Please select again.")
        return redirect('billing:merge_bills_select')

    # Gather itemized dish breakdowns per customer bill
    bill_summaries = []
    combined_subtotal = Decimal('0.00')
    combined_tax = Decimal('0.00')
    combined_service = Decimal('0.00')
    combined_discount = Decimal('0.00')
    combined_total = Decimal('0.00')
    combined_paid = Decimal('0.00')
    combined_balance = Decimal('0.00')

    for inv in invoices:
        inv_items = []
        if inv.session:
            for ord_obj in inv.session.orders.exclude(status=Order.Status.CANCELLED):
                for item in ord_obj.items.exclude(status='CANCELLED'):
                    inv_items.append({
                        'name': item.menu_item.name,
                        'quantity': item.quantity,
                        'unit_price': item.unit_price,
                        'total_price': item.total_price,
                    })
        elif inv.order:
            for item in inv.order.items.exclude(status='CANCELLED'):
                inv_items.append({
                    'name': item.menu_item.name,
                    'quantity': item.quantity,
                    'unit_price': item.unit_price,
                    'total_price': item.total_price,
                })

    combined_subtotal = sum((inv.subtotal for inv in invoices), Decimal('0.00'))
    combined_tax = sum((inv.tax_amount for inv in invoices), Decimal('0.00'))
    combined_service = sum((inv.service_charge_amount for inv in invoices), Decimal('0.00'))
    combined_discount = sum((inv.discount_amount for inv in invoices), Decimal('0.00'))
    combined_total = sum((inv.total_amount for inv in invoices), Decimal('0.00'))
    combined_paid = sum((inv.total_paid for inv in invoices), Decimal('0.00'))
    combined_balance = sum((inv.balance_due for inv in invoices), Decimal('0.00'))

    for inv in invoices:
        inv_items = []
        if inv.session:
            for ord_obj in inv.session.orders.exclude(status=Order.Status.CANCELLED):
                for item in ord_obj.items.exclude(status='CANCELLED'):
                    inv_items.append({
                        'name': item.menu_item.name,
                        'quantity': item.quantity,
                        'unit_price': item.unit_price,
                        'total_price': item.total_price,
                    })
        elif inv.order:
            for item in inv.order.items.exclude(status='CANCELLED'):
                inv_items.append({
                    'name': item.menu_item.name,
                    'quantity': item.quantity,
                    'unit_price': item.unit_price,
                    'total_price': item.total_price,
                })

        bill_summaries.append({
            'invoice': inv,
            'table_number': inv.table.table_number if inv.table else "N/A",
            'session_name': inv.session.session_name if inv.session else (inv.customer_name or "Single Order"),
            'order_number': inv.order.order_number if inv.order else (inv.session.orders.first().order_number if inv.session and inv.session.orders.exists() else "N/A"),
            'items': inv_items,
            'subtotal': inv.subtotal,
            'tax': inv.tax_amount,
            'discount': inv.discount_amount,
            'service_charge': inv.service_charge_amount,
            'total': inv.total_amount,
            'paid': inv.total_paid,
            'balance': inv.balance_due,
        })

    context = {
        'bill_summaries': bill_summaries,
        'invoices': invoices,
        'combined_subtotal': combined_subtotal,
        'combined_tax': combined_tax,
        'combined_service': combined_service,
        'combined_discount': combined_discount,
        'combined_total': combined_total,
        'combined_paid': combined_paid,
        'combined_balance': combined_balance,
        'selected_ids': selected_ids,
    }
    return render(request, 'billing/merge_preview.html', context)


@login_required
@require_POST
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.CASHIER])
def merge_bills_confirm(request):
    """
    Step 4: Executes atomic merge transaction.
    - Generates one unique ConsolidatedBill.
    - Attaches all original bills via ConsolidatedBillItem and sets invoice.status = MERGED.
    - Preserves all original customer sessions, table assignments, and orders untouched.
    """
    selected_ids = request.session.get('merge_invoice_ids', []) or request.POST.getlist('selected_invoices')
    if len(selected_ids) < 2:
        messages.error(request, "Please select at least two customer bills to merge.")
        return redirect('billing:merge_bills_select')

    restaurant = get_current_restaurant(request)

    with transaction.atomic():
        # Lock eligible invoices for update to prevent concurrent race conditions
        invoices_qs = Invoice.objects.select_for_update().filter(
            id__in=selected_ids,
            status__in=[Invoice.Status.UNPAID, Invoice.Status.PARTIALLY_PAID],
            consolidated_bill__isnull=True
        )
        invoices = list(filter_by_tenant(invoices_qs, request))

        if len(invoices) < 2:
            messages.error(request, "Merge failed: One or more bills were already modified, merged, or paid by another cashier.")
            return redirect('billing:merge_bills_select')

        tenant_ids = {inv.restaurant_id for inv in invoices}
        if len(tenant_ids) > 1:
            messages.error(request, "Cannot merge bills from different restaurants.")
            return redirect('billing:merge_bills_select')
        if not restaurant:
            restaurant = invoices[0].restaurant

        # Create Consolidated Bill record
        consolidated_bill = ConsolidatedBill.objects.create(
            restaurant=restaurant,
            created_by=request.user,
            notes=request.POST.get('merge_notes', '').strip()
        )

        # Attach original bills and update status to MERGED
        for inv in invoices:
            ConsolidatedBillItem.objects.create(
                consolidated_bill=consolidated_bill,
                invoice=inv,
                original_amount=inv.total_amount,
                outstanding_amount=inv.balance_due,
                allocated_amount=Decimal('0.00')
            )
            inv.status = Invoice.Status.MERGED
            inv.consolidated_bill = consolidated_bill
            inv.merged_at = timezone.now()
            inv.merged_by = request.user
            inv.save(update_fields=['status', 'consolidated_bill', 'merged_at', 'merged_by'])

        # Recalculate consolidated bill financial amounts
        consolidated_bill.recalculate(save=True)

    # Clear session key
    request.session.pop('merge_invoice_ids', None)

    messages.success(
        request,
        f"Consolidated Bill {consolidated_bill.bill_number} generated successfully! Combined {len(invoices)} bills with total ₹{consolidated_bill.total_amount}."
    )
    return redirect('billing:consolidated_detail', bill_id=consolidated_bill.id)


@login_required
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.CASHIER])
def consolidated_bill_list(request):
    """
    Displays all consolidated bills with filter options.
    """
    status_filter = request.GET.get('status')
    bills = filter_by_tenant(ConsolidatedBill.objects.prefetch_related('original_invoices__table', 'payments'), request).order_by('-created_at')

    if status_filter:
        bills = bills.filter(status=status_filter)

    paginator = Paginator(bills, 25)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)

    return render(request, 'billing/consolidated_list.html', {
        'bills': page_obj,
        'page_obj': page_obj,
        'status_filter': status_filter,
        'statuses': ConsolidatedBill.Status.choices,
    })


@login_required
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.CASHIER])
def consolidated_detail(request, bill_id):
    """
    Consolidated bill detail page showing:
    - Bill metadata, total, balance due, payment status
    - List of attached original customer bills with tables and sessions
    - Complete consolidated dish breakdown
    - Single consolidated payment form
    - Option to void/unmerge if no payments have occurred
    """
    consolidated_bill = get_tenant_object_or_404(
        ConsolidatedBill.objects.prefetch_related(
            'original_invoices__table',
            'original_invoices__session',
            'original_invoices__order',
            'payments__cashier',
            'bill_items__invoice'
        ),
        request,
        id=bill_id
    )

    consolidated_bill.recalculate(save=True)

    payment_form = ConsolidatedPaymentForm(initial={
        'amount': consolidated_bill.balance_due,
        'tendered_amount': consolidated_bill.balance_due
    })

    # Gather all food items from all merged bills
    combined_dishes = []
    for inv in consolidated_bill.original_invoices.all():
        if inv.session:
            for ord_obj in inv.session.orders.exclude(status=Order.Status.CANCELLED):
                for item in ord_obj.items.exclude(status='CANCELLED'):
                    combined_dishes.append({
                        'table': inv.table.table_number if inv.table else "N/A",
                        'session': inv.session.session_name if inv.session else (inv.customer_name or "Guest"),
                        'order_number': ord_obj.order_number,
                        'item_name': item.menu_item.name,
                        'quantity': item.quantity,
                        'unit_price': item.unit_price,
                        'total_price': item.total_price,
                    })
        elif inv.order:
            for item in inv.order.items.exclude(status='CANCELLED'):
                combined_dishes.append({
                    'table': inv.table.table_number if inv.table else "N/A",
                    'session': inv.customer_name or "Single Order",
                    'order_number': inv.order.order_number,
                    'item_name': item.menu_item.name,
                    'quantity': item.quantity,
                    'unit_price': item.unit_price,
                    'total_price': item.total_price,
                })

    can_void = (
        consolidated_bill.status != ConsolidatedBill.Status.VOIDED and
        consolidated_bill.payments.filter(status='COMPLETED').count() == 0 and
        request.user.role in [User.Role.ADMIN, User.Role.MANAGER, User.Role.CASHIER]
    )

    return render(request, 'billing/consolidated_detail.html', {
        'bill': consolidated_bill,
        'combined_dishes': combined_dishes,
        'payment_form': payment_form,
        'can_void': can_void,
        'paid_success': request.GET.get('paid_success') == '1',
    })


@login_required
@require_POST
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.CASHIER])
def consolidated_pay(request, bill_id):
    """
    Step 7: Collects one consolidated payment for the merged bill.
    - Updates ConsolidatedBill payment status.
    - Records ConsolidatedPayment transaction.
    - Transparently allocates payment amount to each original bill's outstanding balance.
    - Marks original bills as PAID with auditable payment history.
    """
    with transaction.atomic():
        consolidated_bill = get_tenant_object_or_404(ConsolidatedBill.objects.select_for_update(), request, id=bill_id)

        if consolidated_bill.status == ConsolidatedBill.Status.VOIDED:
            messages.error(request, "Cannot pay a voided consolidated bill.")
            return redirect('billing:consolidated_detail', bill_id=consolidated_bill.id)

        if consolidated_bill.status == ConsolidatedBill.Status.PAID:
            messages.info(request, "This consolidated bill is already fully paid.")
            return redirect('billing:consolidated_detail', bill_id=consolidated_bill.id)

        form = ConsolidatedPaymentForm(request.POST)
        if form.is_valid():
            payment = form.save(commit=False)
            if payment.amount > consolidated_bill.balance_due:
                messages.error(request, f"Payment amount (₹{payment.amount}) cannot exceed consolidated balance due (₹{consolidated_bill.balance_due}).")
                return redirect('billing:consolidated_detail', bill_id=consolidated_bill.id)
            payment.consolidated_bill = consolidated_bill
            payment.cashier = request.user

            # Handle cash tendered & change calculation
            if payment.payment_method == Payment.PaymentMethod.CASH and payment.tendered_amount > payment.amount:
                payment.change_returned = payment.tendered_amount - payment.amount
            else:
                payment.change_returned = Decimal('0.00')

            payment.status = Payment.Status.COMPLETED
            payment.save()

            # Transparent, auditable allocation of payment to original bills
            remaining_to_allocate = payment.amount
            for link in consolidated_bill.bill_items.select_for_update(of=('self',)).select_related('invoice'):
                orig_inv = link.invoice
                orig_due = orig_inv.balance_due
                if orig_due > Decimal('0.00') and remaining_to_allocate > Decimal('0.00'):
                    allocated = min(orig_due, remaining_to_allocate)
                    link.allocated_amount += allocated
                    link.save(update_fields=['allocated_amount'])

                    # Record payment directly on original bill
                    Payment.objects.create(
                        invoice=orig_inv,
                        restaurant=orig_inv.restaurant,
                        payment_method=payment.payment_method,
                        amount=allocated,
                        tendered_amount=allocated,
                        change_returned=Decimal('0.00'),
                        transaction_reference=payment.transaction_reference or f"CONS-{consolidated_bill.bill_number}",
                        status=Payment.Status.COMPLETED,
                        cashier=request.user,
                        notes=f"Settled via Consolidated Bill {consolidated_bill.bill_number}"
                    )
                    orig_inv.recalculate(save=True)

                    # Mark original invoice as PAID
                    if orig_inv.status == Invoice.Status.PAID:
                        if orig_inv.session:
                            orig_inv.session.close_session()
                        elif orig_inv.order and orig_inv.order.status == Order.Status.SERVED:
                            orig_inv.order.status = Order.Status.COMPLETED
                            orig_inv.order.save(update_fields=['status'])

                    remaining_to_allocate -= allocated

            # Recalculate parent consolidated bill
            consolidated_bill.recalculate(save=True)

            messages.success(
                request,
                f"Full consolidated payment of ₹{payment.amount} recorded successfully! (Change: ₹{payment.change_returned})"
            )
            return redirect(f"{reverse('billing:consolidated_detail', args=[consolidated_bill.id])}?paid_success=1")
        else:
            for field, errs in form.errors.items():
                for err in errs:
                    messages.error(request, f"{err}")

    return redirect('billing:consolidated_detail', bill_id=bill_id)


@login_required
@require_POST
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.CASHIER])
def consolidated_void(request, bill_id):
    """
    Step 5: Voids / reverses a consolidated bill under controlled conditions.
    Allowed only if no conflicting completed payments have been recorded.
    Restores original customer bills to their previous independent status.
    """
    with transaction.atomic():
        consolidated_bill = get_tenant_object_or_404(ConsolidatedBill.objects.select_for_update(), request, id=bill_id)

        if consolidated_bill.payments.filter(status='COMPLETED').exists():
            messages.error(request, "Cannot unmerge or void a consolidated bill that already has completed payments.")
            return redirect('billing:consolidated_detail', bill_id=consolidated_bill.id)

        # Restore original invoices
        for inv in consolidated_bill.original_invoices.select_for_update():
            inv.consolidated_bill = None
            inv.merged_at = None
            inv.merged_by = None
            inv.status = Invoice.Status.PARTIALLY_PAID if inv.total_paid > Decimal('0.00') else Invoice.Status.UNPAID
            inv.save(update_fields=['consolidated_bill', 'merged_at', 'merged_by', 'status'])

        consolidated_bill.status = ConsolidatedBill.Status.VOIDED
        consolidated_bill.save(update_fields=['status'])

        messages.success(
            request,
            f"Consolidated Bill {consolidated_bill.bill_number} has been voided. All original customer bills have been restored to independent status."
        )

    return redirect('billing:bill_request_list')


@login_required
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.CASHIER])
def consolidated_print(request, bill_id):
    """
    Step 4 & 7: Printable and downloadable consolidated invoice.
    Shows all original bills, combined itemized dishes, table numbers, and payment receipts.
    """
    consolidated_bill = get_tenant_object_or_404(
        ConsolidatedBill.objects.prefetch_related(
            'original_invoices__table',
            'original_invoices__session',
            'original_invoices__order',
            'payments__cashier',
            'bill_items__invoice'
        ),
        request,
        id=bill_id
    )

    combined_dishes = []
    for inv in consolidated_bill.original_invoices.all():
        if inv.session:
            for ord_obj in inv.session.orders.exclude(status=Order.Status.CANCELLED):
                for item in ord_obj.items.exclude(status='CANCELLED'):
                    combined_dishes.append({
                        'table': inv.table.table_number if inv.table else "N/A",
                        'session': inv.session.session_name if inv.session else (inv.customer_name or "Guest"),
                        'order_number': ord_obj.order_number,
                        'item_name': item.menu_item.name,
                        'quantity': item.quantity,
                        'unit_price': item.unit_price,
                        'total_price': item.total_price,
                    })
        elif inv.order:
            for item in inv.order.items.exclude(status='CANCELLED'):
                combined_dishes.append({
                    'table': inv.table.table_number if inv.table else "N/A",
                    'session': inv.customer_name or "Single Order",
                    'order_number': inv.order.order_number,
                    'item_name': item.menu_item.name,
                    'quantity': item.quantity,
                    'unit_price': item.unit_price,
                    'total_price': item.total_price,
                })

    return render(request, 'billing/consolidated_print.html', {
        'bill': consolidated_bill,
        'combined_dishes': combined_dishes,
    })


# ==============================================================================
# CUSTOMER BILL REQUEST MANAGEMENT (ADMIN & CASHIER)
# ==============================================================================

@login_required
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.CASHIER])
def bill_request_list(request):
    """
    Step 3 & 4: Bill Requests Dashboard for Admin and Cashier.
    Displays all bill requests belonging to the user's restaurant.
    Includes status filter tabs, live search, and action controls.
    """
    status_filter = request.GET.get('status', '').upper()
    query = request.GET.get('q', '').strip()

    requests_qs = BillRequest.objects.select_related(
        'table', 'session', 'invoice', 'accepted_by', 'restaurant'
    ).prefetch_related(
        Prefetch(
            'session__orders',
            queryset=Order.objects.exclude(status='CANCELLED').prefetch_related(
                Prefetch(
                    'items',
                    queryset=OrderItem.objects.exclude(status='CANCELLED').select_related('menu_item'),
                    to_attr='prefetched_active_items'
                )
            ),
            to_attr='prefetched_active_orders'
        )
    )
    restaurant = get_current_restaurant(request)
    user = getattr(request, 'user', None)
    if user and user.is_authenticated and user.is_superuser and not is_impersonating_restaurant(request):
        rest_filter = request.GET.get('restaurant_id') or request.GET.get('restaurant')
        if rest_filter and rest_filter.isdigit():
            requests_qs = requests_qs.filter(Q(restaurant_id=int(rest_filter)) | Q(table__restaurant_id=int(rest_filter)))
    elif restaurant:
        requests_qs = requests_qs.filter(
            Q(restaurant=restaurant) | Q(table__restaurant=restaurant) | Q(session__restaurant=restaurant)
        ).distinct()
    else:
        requests_qs = filter_by_tenant(requests_qs, request)
    requests_qs = requests_qs.order_by('-requested_at')

    # Counts per status for tab counters
    total_count = requests_qs.count()
    pending_count = requests_qs.filter(status=BillRequest.Status.PENDING).count()
    accepted_count = requests_qs.filter(status=BillRequest.Status.ACCEPTED).count()
    bill_generated_count = requests_qs.filter(status=BillRequest.Status.BILL_GENERATED).count()
    payment_pending_count = requests_qs.filter(status=BillRequest.Status.PAYMENT_PENDING).count()
    completed_count = requests_qs.filter(status__in=[BillRequest.Status.PAID, BillRequest.Status.COMPLETED]).count()
    cancelled_count = requests_qs.filter(status=BillRequest.Status.CANCELLED).count()

    if status_filter == 'PENDING':
        requests_qs = requests_qs.filter(status=BillRequest.Status.PENDING)
    elif status_filter == 'ACCEPTED':
        requests_qs = requests_qs.filter(status=BillRequest.Status.ACCEPTED)
    elif status_filter == 'BILL_GENERATED':
        requests_qs = requests_qs.filter(status=BillRequest.Status.BILL_GENERATED)
    elif status_filter == 'PAYMENT_PENDING':
        requests_qs = requests_qs.filter(status=BillRequest.Status.PAYMENT_PENDING)
    elif status_filter == 'COMPLETED':
        requests_qs = requests_qs.filter(status__in=[BillRequest.Status.PAID, BillRequest.Status.COMPLETED])
    elif status_filter == 'CANCELLED':
        requests_qs = requests_qs.filter(status=BillRequest.Status.CANCELLED)

    if query:
        requests_qs = requests_qs.filter(
            Q(request_number__icontains=query) |
            Q(table__table_number__icontains=query) |
            Q(session__session_name__icontains=query) |
            Q(session__customer_name__icontains=query) |
            Q(session__join_code__icontains=query)
        )

    paginator = Paginator(requests_qs, 24)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)

    decorated_requests = []
    for req_obj in page_obj:
        decorated_requests.append({
            'req': req_obj,
            'items': req_obj.items_summary(),
            'orders': req_obj.orders_list(),
        })

    context = {
        'decorated_requests': decorated_requests,
        'page_obj': page_obj,
        'status_filter': status_filter or 'ALL',
        'query': query,
        'total_count': total_count,
        'pending_count': pending_count,
        'accepted_count': accepted_count,
        'bill_generated_count': bill_generated_count,
        'payment_pending_count': payment_pending_count,
        'completed_count': completed_count,
        'cancelled_count': cancelled_count,
    }
    return render(request, 'billing/bill_request_list.html', context)


def get_tenant_bill_request(request, pk, for_update=False):
    """
    Safely resolves a BillRequest by pk respecting multi-tenancy, orphan backfilling,
    and concurrent access, without ever crashing with an unhandled 404 or PostgreSQL
    'FOR UPDATE cannot be applied to the nullable side of an outer join' error.
    """
    restaurant = get_current_restaurant(request)
    user = getattr(request, 'user', None)

    if for_update:
        # PostgreSQL error: "FOR UPDATE cannot be applied to the nullable side of an outer join".
        # Therefore, do NOT perform select_related or multi-table joins during row-locking.
        # Query only the single BillRequest table for row-locking:
        bill_req = BillRequest.objects.select_for_update().filter(pk=pk).first()
        if not bill_req:
            return None

        # Verify tenant isolation on the locked instance (allow auto-heal ONLY if linked table/session/invoice belongs to this tenant)
        if not (user and user.is_authenticated and user.is_superuser and not is_impersonating_restaurant(request)):
            if not restaurant:
                return None
            linked_table_rest = getattr(bill_req.table, 'restaurant_id', None) if bill_req.table_id else None
            linked_session_rest = getattr(bill_req.session, 'restaurant_id', None) if bill_req.session_id else None
            linked_invoice_rest = getattr(bill_req.invoice, 'restaurant_id', None) if bill_req.invoice_id else None
            is_authorized = (
                bill_req.restaurant_id == restaurant.id or
                (bill_req.restaurant_id is None and (
                    linked_table_rest == restaurant.id or
                    linked_session_rest == restaurant.id or
                    linked_invoice_rest == restaurant.id
                ))
            )
            if not is_authorized:
                return None

        # Auto-heal orphaned record if restaurant is known
        target_restaurant = restaurant or getattr(bill_req.table, 'restaurant', None) or getattr(bill_req.session, 'restaurant', None)
        if not bill_req.restaurant_id and target_restaurant:
            try:
                bill_req.restaurant = target_restaurant
                bill_req.save(update_fields=['restaurant'])
            except Exception:
                pass

        return bill_req

    # Non-locking query (for_update=False): safe to use select_related and join filters
    qs = BillRequest.objects.select_related('table', 'session', 'invoice', 'accepted_by', 'restaurant')

    # 1. Super Admin global mode (not impersonating)
    if user and user.is_authenticated and user.is_superuser and not is_impersonating_restaurant(request):
        bill_req = qs.filter(pk=pk).first()
    elif restaurant:
        # Check direct restaurant OR linked table/session/invoice restaurant
        bill_req = qs.filter(
            Q(pk=pk) & (
                Q(restaurant=restaurant) |
                Q(table__restaurant=restaurant) |
                Q(session__restaurant=restaurant) |
                Q(invoice__restaurant=restaurant)
            )
        ).first()
    else:
        bill_req = None

    # 2. Auto-heal orphaned record if restaurant is known
    if bill_req:
        target_restaurant = restaurant or getattr(bill_req.table, 'restaurant', None) or getattr(bill_req.session, 'restaurant', None)
        if not bill_req.restaurant_id and target_restaurant:
            try:
                bill_req.restaurant = target_restaurant
                bill_req.save(update_fields=['restaurant'])
            except Exception:
                pass
        return bill_req

    return None


@login_required
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.CASHIER])
def bill_request_detail(request, pk):
    """
    Step 6: Detailed view of a customer bill request.
    Displays customer info, table number, order breakdown, item cancellations,
    billing breakdown, and staff action buttons.
    """
    bill_req = get_tenant_bill_request(request, pk)
    if not bill_req:
        messages.warning(request, f"Customer Bill Request #{pk} was not found or has already been resolved.")
        return redirect('billing:bill_request_list')

    session = bill_req.session
    orders = session.orders.prefetch_related('items__menu_item').order_by('created_at') if session else []

    invoice = bill_req.invoice
    if not invoice and session:
        restaurant = get_current_restaurant(request) or bill_req.restaurant
        invoice, _ = Invoice.objects.get_or_create(
            session=session,
            defaults={'table': bill_req.table, 'invoice_type': Invoice.InvoiceType.SESSION_BILL, 'restaurant': restaurant}
        )
        if not invoice.restaurant:
            invoice.restaurant = restaurant
            invoice.save(update_fields=['restaurant'])
        invoice.recalculate(save=True)
        bill_req.invoice = invoice
        bill_req.save(update_fields=['invoice'])

    if invoice:
        invoice.recalculate(save=True)
        bill_req.total_amount = invoice.total_amount
        bill_req.paid_amount = invoice.total_paid
        bill_req.balance_due = invoice.balance_due
        bill_req.save(update_fields=['total_amount', 'paid_amount', 'balance_due'])

    context = {
        'bill_req': bill_req,
        'session': session,
        'orders': orders,
        'invoice': invoice,
    }
    return render(request, 'billing/bill_request_detail.html', context)


@login_required
@require_POST
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.CASHIER])
def bill_request_accept(request, pk):
    """
    Step 7: Accept Bill Request.
    Uses select_for_update() inside a transaction to prevent race conditions.
    If another staff already accepted it, alerts:
    'This bill request has already been accepted by [Staff Name].'
    """
    with transaction.atomic():
        bill_req = get_tenant_bill_request(request, pk, for_update=True)
        if not bill_req:
            messages.warning(request, f"Customer Bill Request #{pk} was not found or has already been resolved.")
            return redirect('billing:bill_request_list')

        if bill_req.status != BillRequest.Status.PENDING:
            staff_name = bill_req.accepted_by.get_full_name() or bill_req.accepted_by.username if bill_req.accepted_by else "another staff member"
            messages.warning(request, f"This bill request has already been accepted by {staff_name}.")
            return redirect('billing:bill_request_detail', pk=bill_req.pk)

        bill_req.status = BillRequest.Status.ACCEPTED
        bill_req.accepted_by = request.user
        bill_req.accepted_at = timezone.now()
        bill_req.save(update_fields=['status', 'accepted_by', 'accepted_at'])

    staff_display = request.user.get_full_name() or request.user.username
    messages.success(request, f"Bill request {bill_req.request_number} accepted successfully by {staff_display}! Customer has been notified.")
    return redirect('billing:bill_request_detail', pk=bill_req.pk)


@login_required
@require_POST
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.CASHIER])
def bill_request_generate_bill(request, pk):
    """
    Step 8: Generate or finalize bill for this bill request with atomic transaction safety.
    Links the invoice, updates the bill request status to BILL_GENERATED.
    Guaranteed not to raise an unhandled 404 error even with legacy or orphaned records.
    """
    with transaction.atomic():
        bill_req = get_tenant_bill_request(request, pk, for_update=True)
        if not bill_req:
            messages.warning(request, f"Customer Bill Request #{pk} was not found or has already been resolved.")
            return redirect('billing:bill_request_list')

        restaurant = get_current_restaurant(request) or bill_req.restaurant

        try:
            if bill_req.session:
                invoice, _ = Invoice.objects.select_for_update().get_or_create(
                    session=bill_req.session,
                    defaults={'table': bill_req.table, 'invoice_type': Invoice.InvoiceType.SESSION_BILL, 'restaurant': restaurant}
                )
            elif bill_req.table:
                invoice, _ = Invoice.objects.select_for_update().get_or_create(
                    table=bill_req.table,
                    session=None,
                    defaults={'invoice_type': Invoice.InvoiceType.SESSION_BILL, 'restaurant': restaurant}
                )
            else:
                invoice = bill_req.invoice or Invoice.objects.create(
                    invoice_type=Invoice.InvoiceType.SESSION_BILL,
                    restaurant=restaurant
                )

            if not invoice.restaurant and restaurant:
                invoice.restaurant = restaurant
                invoice.save(update_fields=['restaurant'])
            invoice.recalculate(save=True)

            bill_req.invoice = invoice
            bill_req.total_amount = invoice.total_amount
            bill_req.paid_amount = invoice.total_paid
            bill_req.balance_due = invoice.balance_due
            bill_req.status = BillRequest.Status.BILL_GENERATED
            bill_req.save(update_fields=['invoice', 'total_amount', 'paid_amount', 'balance_due', 'status'])

            target_title = (
                bill_req.session.session_name if bill_req.session
                else (f"Table {bill_req.table.table_number}" if bill_req.table else "Customer")
            )
            messages.success(request, f"Invoice {invoice.invoice_number} generated for {target_title}!")
            return redirect('billing:invoice_detail', invoice_id=invoice.id)
        except Exception as exc:
            messages.error(request, f"Unable to generate bill for request #{pk}: {exc}")
            return redirect('billing:bill_request_list')


@login_required
@require_POST
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.CASHIER])
def bill_request_cancel(request, pk):
    """
    Cancels a bill request with an optional cancellation reason.
    """
    bill_req = get_tenant_bill_request(request, pk)
    if not bill_req:
        messages.warning(request, f"Customer Bill Request #{pk} was not found or has already been resolved.")
        return redirect('billing:bill_request_list')

    reason = request.POST.get('cancellation_reason', 'Cancelled by staff.')
    bill_req.status = BillRequest.Status.CANCELLED
    bill_req.cancellation_reason = reason
    bill_req.completed_at = timezone.now()
    bill_req.save(update_fields=['status', 'cancellation_reason', 'completed_at'])

    messages.info(request, f"Bill request {bill_req.request_number} marked as Cancelled.")
    return redirect('billing:bill_request_list')


@login_required
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.CASHIER])
def bill_request_poll_api(request):
    """
    Step 10: Real-time JSON polling endpoint for Admin & Cashier navbar/dashboard.
    Returns the count of pending bill requests and active items with full details
    (table, customer/person name, total amount, balance due, time, action URLs).
    """
    restaurant = get_current_restaurant(request)
    user = getattr(request, 'user', None)

    qs = BillRequest.objects.filter(status=BillRequest.Status.PENDING).select_related('table', 'session', 'restaurant')

    if user and user.is_authenticated and user.is_superuser and not is_impersonating_restaurant(request):
        rest_filter = request.GET.get('restaurant_id') or request.GET.get('restaurant')
        if rest_filter and rest_filter.isdigit():
            qs = qs.filter(Q(restaurant_id=int(rest_filter)) | Q(table__restaurant_id=int(rest_filter)))
    elif restaurant:
        qs = qs.filter(
            Q(restaurant=restaurant) | Q(table__restaurant=restaurant) | Q(session__restaurant=restaurant)
        ).distinct()
    else:
        qs = filter_by_tenant(qs, request)

    pending_count = qs.count()
    latest = qs.order_by('-requested_at').first()

    latest_data = None
    table_summary = ""
    if latest:
        table_number = latest.table.table_number if latest.table else "N/A"
        if pending_count == 1:
            table_summary = f"Table {table_number}"
        else:
            table_summary = f"Table {table_number} (+{pending_count - 1})"

        customer_name = latest.session.customer_name if latest.session and latest.session.customer_name else ""
        session_name = latest.session.session_name if latest.session and latest.session.session_name else ""

        if customer_name and session_name and customer_name != session_name:
            person_display = f"{customer_name} ({session_name})"
        elif customer_name:
            person_display = customer_name
        elif session_name:
            person_display = session_name
        else:
            person_display = "Guest"

        total_fmt = f"{latest.total_amount:.2f}"
        balance_fmt = f"{latest.balance_due:.2f}"
        paid_fmt = f"{latest.paid_amount:.2f}"

        latest_data = {
            'id': latest.id,
            'request_number': latest.request_number,
            'table': table_number,
            'person': person_display,
            'customer_name': customer_name or "Guest",
            'session_name': session_name or "",
            'total_amount': total_fmt,
            'balance_due': balance_fmt,
            'paid_amount': paid_fmt,
            'amount': total_fmt,
            'time': latest.requested_at.strftime('%I:%M %p'),
            'detail_url': reverse('billing:bill_request_detail', args=[latest.id]),
            'accept_url': reverse('billing:bill_request_accept', args=[latest.id]),
        }

    return JsonResponse({
        'pending_count': pending_count,
        'table_summary': table_summary,
        'latest': latest_data,
    })


@login_required
@require_POST
@role_required([User.Role.ADMIN, User.Role.MANAGER, User.Role.CASHIER])
def refund_invoice(request, invoice_id):
    """Issues an audited full or partial refund against settled invoice payments."""
    reason = (request.POST.get('refund_reason') or request.POST.get('reason') or '').strip()
    if not reason:
        messages.error(request, "A mandatory reason must be recorded when issuing a refund.")
        return redirect('billing:invoice_detail', invoice_id=invoice_id)

    with transaction.atomic():
        locked = get_tenant_object_or_404(Invoice.objects.select_for_update(), request, id=invoice_id)
        if locked.status == Invoice.Status.REFUNDED or locked.refund_status == 'COMPLETED':
            messages.error(request, "This invoice has already been refunded.")
            return redirect('billing:invoice_detail', invoice_id=locked.id)

        try:
            req_amt = request.POST.get('refund_amount', '').strip()
            refund_amt = Decimal(req_amt) if req_amt else (locked.refund_due if locked.refund_due > Decimal('0.00') else locked.total_paid)
        except (ValueError, InvalidOperation):
            messages.error(request, "Invalid refund amount specified.")
            return redirect('billing:invoice_detail', invoice_id=locked.id)

        if refund_amt <= Decimal('0.00') or refund_amt > locked.total_paid:
            messages.error(request, f"Refund amount must be between 0.01 and total paid ({locked.total_paid}).")
            return redirect('billing:invoice_detail', invoice_id=locked.id)

        locked.refund_amount = refund_amt
        locked.refund_status = 'COMPLETED'
        if refund_amt >= locked.total_paid:
            locked.status = Invoice.Status.REFUNDED
        locked.save(update_fields=['refund_amount', 'refund_status', 'status'])

        SecurityAuditLog.log_event(
            request,
            action='INVOICE_REFUND_ISSUED',
            target_type='Invoice',
            target_id=locked.id,
            restaurant=locked.restaurant,
            details=f"Refund {refund_amt:.2f} processed on {locked.invoice_number}. Reason: {reason}",
        )

        if locked.order:
            OrderStatusHistory.objects.create(
                order=locked.order,
                restaurant=locked.restaurant,
                from_status=locked.order.status,
                to_status=locked.order.status,
                changed_by=request.user,
                actor_role=request.user.role,
                reason=reason[:255],
                notes=f"Invoice {locked.invoice_number} refund processed: {refund_amt}. Reason: {reason}",
            )

    messages.success(request, f"Refund of {refund_amt:.2f} marked COMPLETED on Invoice {locked.invoice_number}.")
    return redirect('billing:invoice_detail', invoice_id=locked.id)


def _authorize_invoice_payer(request, invoice):
    """Authorizes either tenant staff or the rightful customer holding session/tracking token (via POST/cookie/session)."""
    user = getattr(request, 'user', None)
    if user and getattr(user, 'is_authenticated', False):
        if user.is_superuser or (user.role != User.Role.CUSTOMER and invoice.restaurant_id and user.restaurant_id == invoice.restaurant_id):
            return True
    sess_tok = (
        request.POST.get('session_token')
        or (request.COOKIES.get(f'rms_session_{invoice.table_id}') if invoice.table_id else None)
        or (request.session.get(f'table_{invoice.table_id}_session_token') if (invoice.table_id and hasattr(request, 'session')) else None)
    )
    if invoice.session and sess_tok and sess_tok == invoice.session.session_token:
        return True
    track_tok = (
        request.POST.get('tracking_token')
        or (request.COOKIES.get(f'parcel_track_{invoice.order_id}') if invoice.order_id else None)
    )
    if invoice.order and track_tok and track_tok == invoice.order.customer_tracking_token:
        return True
    return False


@require_POST
def razorpay_create_order_view(request, invoice_id):
    ip_addr = get_trusted_client_ip(request)
    ok, _ = check_and_increment_rate_limit(f"rzp_create_rl:{ip_addr}:{invoice_id}", limit=15, window_seconds=300)
    if not ok:
        return JsonResponse({'success': False, 'error': 'Too many payment attempts. Please wait a moment.'}, status=429)

    invoice = get_object_or_404(Invoice.objects.select_related('restaurant', 'session', 'order'), id=invoice_id)
    if not _authorize_invoice_payer(request, invoice):
        return JsonResponse({'success': False, 'error': 'Unauthorized invoice payment request.'}, status=403)
    if invoice.status == Invoice.Status.MERGED or invoice.consolidated_bill_id:
        return JsonResponse({'success': False, 'error': 'Invoice has been merged into a consolidated bill.'}, status=400)

    invoice.recalculate(save=True)
    if invoice.balance_due <= Decimal('0.00'):
        return JsonResponse({'success': False, 'error': 'Invoice has no remaining balance due.'}, status=400)

    cfg = RestaurantConfig.get_config(invoice.restaurant) if invoice.restaurant else RestaurantConfig.get_config()
    try:
        data = create_razorpay_order(invoice, amount=invoice.balance_due, currency_symbol=cfg.currency)
        Payment.objects.create(
            restaurant=invoice.restaurant,
            invoice=invoice,
            payment_method=Payment.PaymentMethod.ONLINE,
            amount=invoice.balance_due,
            tendered_amount=invoice.balance_due,
            change_returned=Decimal('0.00'),
            gateway_provider='RAZORPAY',
            gateway_order_id=data['razorpay_order_id'][:120],
            status=Payment.Status.PENDING,
            cashier=request.user if request.user.is_authenticated and request.user.role != User.Role.CUSTOMER else None,
            paid_by_name=invoice.customer_name,
            notes="Awaiting Razorpay checkout completion",
        )
        return JsonResponse({'success': True, **data})
    except RazorpayError as exc:
        return JsonResponse({'success': False, 'error': exc.message, 'code': exc.code}, status=exc.http_status)


@require_POST
def razorpay_verify_payment_view(request, invoice_id):
    invoice = get_object_or_404(Invoice.objects.select_related('restaurant', 'session', 'order'), id=invoice_id)
    if not _authorize_invoice_payer(request, invoice):
        return JsonResponse({'success': False, 'error': 'Unauthorized verification request.'}, status=403)

    try:
        body = json.loads(request.body.decode('utf-8')) if request.body and 'json' in (request.content_type or '') else request.POST
    except Exception:
        return JsonResponse({'success': False, 'error': 'Invalid request body.'}, status=400)

    rp_order_id = (body.get('razorpay_order_id') or '').strip()
    rp_payment_id = (body.get('razorpay_payment_id') or '').strip()
    rp_signature = (body.get('razorpay_signature') or '').strip()

    if not verify_razorpay_payment_signature(rp_order_id, rp_payment_id, rp_signature):
        logger.warning("Razorpay signature verification failed for invoice=%s order=%s", invoice_id, rp_order_id)
        return JsonResponse({'success': False, 'error': 'Invalid Razorpay payment signature.'}, status=400)

    with transaction.atomic():
        locked_inv = Invoice.objects.select_for_update().get(id=invoice.id)
        existing_pay = Payment.objects.filter(gateway_payment_id=rp_payment_id).first()
        if existing_pay:
            if existing_pay.invoice_id != locked_inv.id:
                return JsonResponse({'success': False, 'error': 'Payment ID already bound to a different invoice.'}, status=400)
            return JsonResponse({'success': True, 'payment_id': existing_pay.id, 'idempotent': True})

        pending_pay = Payment.objects.select_for_update().filter(
            invoice=locked_inv,
            gateway_provider='RAZORPAY',
            gateway_order_id=rp_order_id,
            status=Payment.Status.PENDING,
        ).first()
        if not pending_pay:
            return JsonResponse({'success': False, 'error': 'No matching pending Razorpay order found for this invoice.'}, status=400)

        locked_inv.recalculate(save=True)
        amt = min(pending_pay.amount, locked_inv.balance_due)
        if amt <= Decimal('0.00'):
            return JsonResponse({'success': False, 'error': 'Invoice is already settled.'}, status=400)

        pending_pay.amount = amt
        pending_pay.tendered_amount = amt
        pending_pay.transaction_reference = rp_payment_id[:100]
        pending_pay.gateway_payment_id = rp_payment_id[:120]
        pending_pay.gateway_signature_verified = True
        pending_pay.status = Payment.Status.COMPLETED
        pending_pay.notes = "Verified via Razorpay HMAC-SHA256 Checkout"
        try:
            pending_pay.save()
        except IntegrityError:
            return JsonResponse({'success': False, 'error': 'Duplicate Razorpay payment reference.'}, status=400)
    return JsonResponse({'success': True, 'payment_id': pending_pay.id, 'invoice_status': pending_pay.invoice.status})


@csrf_exempt
@require_POST
def razorpay_webhook_view(request):
    """Idempotent Razorpay webhook endpoint validating X-Razorpay-Signature."""
    sig = request.META.get('HTTP_X_RAZORPAY_SIGNATURE', '')
    if not verify_razorpay_webhook_signature(request.body, sig):
        logger.warning("Razorpay webhook signature verification failed from IP %s", get_trusted_client_ip(request))
        return JsonResponse({'success': False, 'error': 'Invalid webhook signature.'}, status=401)

    try:
        payload = json.loads(request.body.decode('utf-8'))
    except Exception:
        return JsonResponse({'success': False, 'error': 'Invalid JSON payload.'}, status=400)

    event_id = (request.META.get('HTTP_X_RAZORPAY_EVENT_ID') or payload.get('id') or '').strip()
    if event_id and Payment.objects.filter(webhook_event_id=event_id).exists():
        return JsonResponse({'success': True, 'idempotent': True})

    event_type = payload.get('event', '')
    if event_type not in ('payment.captured', 'order.paid'):
        return JsonResponse({'success': True, 'ignored': event_type})

    pay_entity = payload.get('payload', {}).get('payment', {}).get('entity', {})
    notes = pay_entity.get('notes', {}) or {}
    inv_id = notes.get('invoice_id')
    rp_payment_id = str(pay_entity.get('id', ''))
    rp_order_id = str(pay_entity.get('order_id', ''))
    amount_subunits = pay_entity.get('amount')

    invoice = None
    if inv_id and str(inv_id).isdigit():
        invoice = Invoice.objects.filter(id=int(inv_id)).first()
    if not invoice:
        return JsonResponse({'success': False, 'error': 'Referenced invoice not found.'}, status=404)

    with transaction.atomic():
        locked = Invoice.objects.select_for_update().get(id=invoice.id)
        if locked.status == Invoice.Status.MERGED or locked.consolidated_bill_id:
            return JsonResponse({'success': False, 'error': 'Invoice is merged into a consolidated bill.'}, status=400)
        if rp_payment_id and Payment.objects.filter(gateway_payment_id=rp_payment_id).exists():
            return JsonResponse({'success': True, 'idempotent': True})
        locked.recalculate(save=True)
        amt = (Decimal(str(amount_subunits)) / Decimal('100')) if amount_subunits else locked.balance_due
        if amt <= Decimal('0.00') or locked.balance_due <= Decimal('0.00'):
            return JsonResponse({'success': True, 'already_settled': True})
        amt = min(amt, locked.balance_due)
        try:
            pay = Payment.objects.create(
                restaurant=locked.restaurant,
                invoice=locked,
                payment_method=Payment.PaymentMethod.ONLINE,
                amount=amt,
                tendered_amount=amt,
                change_returned=Decimal('0.00'),
                transaction_reference=rp_payment_id[:100],
                gateway_provider='RAZORPAY',
                gateway_order_id=rp_order_id[:120],
                gateway_payment_id=rp_payment_id[:120],
                gateway_signature_verified=True,
                webhook_event_id=event_id[:120] if event_id else None,
                status=Payment.Status.COMPLETED,
                paid_by_name=locked.customer_name,
                notes="Settled via Razorpay verified webhook",
            )
        except IntegrityError:
            return JsonResponse({'success': True, 'idempotent': True})
    return JsonResponse({'success': True, 'payment_id': pay.id})
