import os
import time
import base64
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth import login, logout, authenticate, update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import PasswordChangeForm
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db.models import Q
from django.core.paginator import Paginator
from django.urls import NoReverseMatch
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST
from .models import Restaurant, LoginAuditLog
from .tenant_utils import get_current_restaurant
from .forms import CustomLoginForm, StaffCreationForm, StaffUpdateForm, UserProfileForm
from .decorators import role_required
from .mfa import generate_totp_secret, verify_totp_code, build_totp_uri, build_totp_qr_base64
from .security_utils import (
    get_trusted_client_ip,
    is_rate_limited,
    increment_rate_counter,
    log_login_event,
    notify_suspicious_login_if_new_ip,
)

User = get_user_model()


def _home_redirect_for_user(user):
    if user.is_superuser:
        return redirect('superadmin:admin_list')
    elif user.role in [User.Role.CHEF, User.Role.KITCHEN]:
        return redirect('chef:dashboard')
    elif user.role == User.Role.PACKING:
        return redirect('parcel:packing_dashboard')
    elif user.role == User.Role.DELIVERY:
        try:
            return redirect('parcel:delivery_dashboard')
        except NoReverseMatch:
            return redirect('accounts:profile')
    elif user.role == User.Role.CASHIER:
        return redirect('dashboard:cashier')
    elif user.role == User.Role.WAITER:
        return redirect('tables:waiter_requests')
    elif user.role == User.Role.CUSTOMER:
        return redirect('accounts:profile')
    return redirect('dashboard:index')


def _get_max_login_attempts():
    try:
        from superadmin.models import SystemSetting
        return max(3, int(SystemSetting.get_settings().max_login_attempts or 5))
    except Exception:
        return 5


def _complete_authenticated_login(request, user, next_url=None):
    """Complete login with session rotation, epoch tracking, login history, and new-IP alert."""
    notify_suspicious_login_if_new_ip(request, user)
    login(request, user)
    try:
        request.session.cycle_key()
    except Exception:
        pass
    request.session['_session_epoch'] = getattr(user, 'session_epoch', 1)
    request.session['_last_activity_ts'] = int(time.time())
    log_login_event(request, LoginAuditLog.Status.SUCCESS, user=user, username_attempted=user.username)
    emp_str = f" [{user.employee_id}]" if user.employee_id else ""
    messages.success(request, f"Welcome back, {user.first_name or user.username}{emp_str}!")
    if next_url and url_has_allowed_host_and_scheme(
        next_url, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        return redirect(next_url)
    return _home_redirect_for_user(user)


def user_login(request):
    if request.user.is_authenticated:
        return _home_redirect_for_user(request.user)

    if request.method == 'POST':
        client_ip = get_trusted_client_ip(request)
        raw_ident = (request.POST.get('username') or '').strip().lower()
        ip_lock_key = f"login_fail:ip:{client_ip}:{raw_ident}"
        acct_lock_key = f"login_fail:acct:{raw_ident}"
        max_attempts = _get_max_login_attempts()
        if is_rate_limited(ip_lock_key, max_attempts) or (raw_ident and is_rate_limited(acct_lock_key, max_attempts * 2)):
            log_login_event(
                request,
                LoginAuditLog.Status.LOCKED,
                username_attempted=raw_ident,
                reason="Rate limit exceeded on login.",
            )
            messages.error(request, "Too many failed login attempts. Please wait a few minutes and try again.")
            return render(request, 'accounts/login.html', {'form': CustomLoginForm(request)})

        form = CustomLoginForm(request, data=request.POST)
        if form.is_valid():
            cache.delete(ip_lock_key)
            if raw_ident:
                cache.delete(acct_lock_key)
            user = form.get_user()
            if not user.is_active or user.is_suspended:
                log_login_event(
                    request,
                    LoginAuditLog.Status.SUSPENDED,
                    user=user,
                    username_attempted=raw_ident or user.username,
                    reason="Account inactive or suspended.",
                )
                messages.error(request, "This account is inactive or suspended. Please contact your restaurant administrator.")
                return redirect('accounts:login')

            if not user.is_superuser and getattr(user, 'restaurant', None) and user.restaurant.status == 'SUSPENDED':
                log_login_event(
                    request,
                    LoginAuditLog.Status.SUSPENDED,
                    user=user,
                    username_attempted=raw_ident or user.username,
                    reason="Restaurant tenant suspended.",
                )
                messages.error(request, f"Access blocked: '{user.restaurant.name}' has been suspended. Please contact platform administration.")
                return redirect('accounts:login')

            next_url = request.GET.get('next') or request.POST.get('next') or ''
            if getattr(user, 'mfa_enabled', False) and getattr(user, 'mfa_secret', ''):
                request.session['pending_mfa_user_id'] = user.id
                request.session['pending_mfa_exp'] = int(time.time()) + 300
                request.session['pending_mfa_next'] = next_url
                log_login_event(
                    request,
                    LoginAuditLog.Status.MFA_REQUIRED,
                    user=user,
                    username_attempted=user.username,
                )
                return redirect('accounts:mfa_verify')

            return _complete_authenticated_login(request, user, next_url=next_url)
        else:
            increment_rate_counter(ip_lock_key, 300)
            if raw_ident:
                increment_rate_counter(acct_lock_key, 300)
            log_login_event(
                request,
                LoginAuditLog.Status.FAILED,
                username_attempted=raw_ident,
                reason="Invalid username/email or password.",
            )
            messages.error(
                request,
                "Invalid credentials. Please enter your valid Username or Email Address and password."
            )
    else:
        form = CustomLoginForm()

    return render(request, 'accounts/login.html', {
        'form': form,
    })


def mfa_verify_view(request):
    """Second-step TOTP verification during login when user has MFA enabled."""
    if request.user.is_authenticated:
        return _home_redirect_for_user(request.user)

    uid = request.session.get('pending_mfa_user_id')
    exp = request.session.get('pending_mfa_exp', 0)
    if not uid or time.time() > int(exp or 0):
        request.session.pop('pending_mfa_user_id', None)
        request.session.pop('pending_mfa_exp', None)
        request.session.pop('pending_mfa_next', None)
        messages.warning(request, "Your multi-factor verification session expired. Please sign in again.")
        return redirect('accounts:login')

    user = User.objects.filter(id=uid, is_active=True, is_suspended=False).first()
    if not user or not user.mfa_enabled or not user.mfa_secret:
        request.session.pop('pending_mfa_user_id', None)
        return redirect('accounts:login')

    if request.method == 'POST':
        client_ip = get_trusted_client_ip(request)
        rl_key = f"mfa_fail:{user.id}:{client_ip}"
        if is_rate_limited(rl_key, 5):
            log_login_event(request, LoginAuditLog.Status.LOCKED, user=user, username_attempted=user.username, reason="MFA rate limit exceeded.")
            messages.error(request, "Too many invalid authenticator codes. Please wait 5 minutes and sign in again.")
            return redirect('accounts:login')

        code = request.POST.get('totp_code', '')
        if verify_totp_code(user.mfa_secret, code):
            cache.delete(rl_key)
            next_url = request.session.pop('pending_mfa_next', None)
            request.session.pop('pending_mfa_user_id', None)
            request.session.pop('pending_mfa_exp', None)
            return _complete_authenticated_login(request, user, next_url=next_url)

        increment_rate_counter(rl_key, 300)
        log_login_event(request, LoginAuditLog.Status.MFA_FAILED, user=user, username_attempted=user.username, reason="Invalid TOTP code.")
        messages.error(request, "Invalid authenticator code. Please check your 6-digit code and try again.")

    return render(request, 'accounts/mfa_verify.html', {'pending_user': user})


def user_logout(request):
    if request.user.is_authenticated:
        if getattr(request.user, 'role', None) == User.Role.WAITER:
            try:
                from tables.services import handle_waiter_shift_end_or_logout
                handle_waiter_shift_end_or_logout(request.user)
            except Exception:
                pass
        logout(request)
    messages.info(request, "You have been logged out successfully. Thank you for dining with us!")
    return redirect('login')


@login_required
def user_profile(request):
    user = request.user
    current_restaurant = getattr(user, 'restaurant', None) or get_current_restaurant(request)
    if not current_restaurant and user.pk:
        current_restaurant = Restaurant.objects.filter(users=user).first()

    rest_config = None
    if current_restaurant:
        try:
            from superadmin.models import RestaurantConfig
            rest_config = RestaurantConfig.get_config(current_restaurant)
        except Exception:
            rest_config = None

    form = UserProfileForm(instance=user, restaurant=current_restaurant)
    password_form = PasswordChangeForm(user=user)

    if request.method == 'POST':
        if 'change_password' in request.POST:
            password_form = PasswordChangeForm(user=user, data=request.POST)
            if password_form.is_valid():
                saved_user = password_form.save()
                saved_user.logout_all_devices(keep_session_key=request.session.session_key)
                update_session_auth_hash(request, saved_user)
                try:
                    request.session.cycle_key()
                except Exception:
                    pass
                request.session['_session_epoch'] = saved_user.session_epoch
                messages.success(request, "Your password has been changed and all other sessions were signed out.")
                return redirect('accounts:profile')
            else:
                messages.error(request, "Please correct the password errors below.")
        else:
            form = UserProfileForm(request.POST, request.FILES, instance=user, restaurant=current_restaurant)
            if form.is_valid():
                instance = form.save(commit=False)
                if request.POST.get('remove_profile_picture') == '1':
                    if instance.profile_picture:
                        try:
                            if instance.profile_picture.storage.exists(instance.profile_picture.name):
                                instance.profile_picture.delete(save=False)
                        except Exception:
                            pass
                        instance.profile_picture = None
                instance.save()
                form.save_m2m()

                # If admin user, handle restaurant logo, brand icon & map location updates
                is_admin_user = user.is_superuser or user.role == User.Role.ADMIN or getattr(user, 'is_super_or_admin', False)
                if is_admin_user:
                    restaurant = current_restaurant
                    if restaurant:
                        rest_logo = form.cleaned_data.get('restaurant_logo')
                        rest_logo_icon = form.cleaned_data.get('restaurant_logo_icon')
                        remove_rest_logo = request.POST.get('remove_restaurant_logo') == '1'
                        rest_changed = False

                        if remove_rest_logo:
                            if restaurant.logo:
                                try:
                                    if restaurant.logo.storage.exists(restaurant.logo.name):
                                        restaurant.logo.delete(save=False)
                                except Exception:
                                    pass
                                restaurant.logo = None
                            restaurant.logo_base64 = ''
                            rest_changed = True
                        elif rest_logo:
                            restaurant.logo = rest_logo
                            try:
                                rest_logo.seek(0)
                                logo_bytes = rest_logo.read()
                                rest_logo.seek(0)
                                ext = os.path.splitext(rest_logo.name)[1].lower()
                                mime = 'image/svg+xml' if ext == '.svg' else ('image/png' if ext == '.png' else ('image/webp' if ext == '.webp' else 'image/jpeg'))
                                restaurant.logo_base64 = f"data:{mime};base64,{base64.b64encode(logo_bytes).decode('ascii')}"
                            except Exception:
                                pass
                            rest_changed = True

                        if rest_logo_icon and rest_logo_icon != restaurant.logo_icon:
                            restaurant.logo_icon = rest_logo_icon
                            rest_changed = True

                        if 'restaurant_address' in form.cleaned_data:
                            new_rest_addr = (form.cleaned_data.get('restaurant_address') or '').strip()
                            if new_rest_addr != (restaurant.address or ''):
                                restaurant.address = new_rest_addr
                                rest_changed = True

                        if rest_changed:
                            restaurant.save()
                            if not user.restaurant:
                                user.restaurant = restaurant
                                user.save(update_fields=['restaurant'])

                        # Sync address & GPS map pin coordinates to RestaurantConfig
                        if (
                            'restaurant_address' in form.cleaned_data
                            or 'restaurant_latitude' in form.cleaned_data
                            or 'restaurant_longitude' in form.cleaned_data
                        ):
                            try:
                                from superadmin.models import RestaurantConfig
                                cfg = RestaurantConfig.get_config(restaurant)
                                cfg_fields = []
                                if 'restaurant_address' in form.cleaned_data:
                                    addr_val = (form.cleaned_data.get('restaurant_address') or '').strip()
                                    if addr_val != (cfg.address or ''):
                                        cfg.address = addr_val
                                        cfg_fields.append('address')
                                new_lat = form.cleaned_data.get('restaurant_latitude')
                                new_lng = form.cleaned_data.get('restaurant_longitude')
                                if new_lat != cfg.latitude:
                                    cfg.latitude = new_lat
                                    cfg_fields.append('latitude')
                                if new_lng != cfg.longitude:
                                    cfg.longitude = new_lng
                                    cfg_fields.append('longitude')
                                if cfg_fields:
                                    cfg.save(update_fields=cfg_fields)
                            except Exception:
                                pass

                messages.success(request, "Your personal information, restaurant branding, and location have been updated successfully.")
                return redirect('accounts:profile')
            else:
                messages.error(request, "Please correct the errors in the form below.")

    return render(request, 'accounts/profile.html', {
        'form': form,
        'password_form': password_form,
        'profile_restaurant': current_restaurant,
        'profile_rest_config': rest_config,
    })


@login_required
@role_required([User.Role.ADMIN, User.Role.MANAGER])
def staff_list(request):
    staff_members = User.objects.exclude(
        role__in=[User.Role.ADMIN, User.Role.CUSTOMER]
    ).exclude(is_superuser=True).order_by('role', 'employee_id')

    if not request.user.is_superuser:
        if request.user.restaurant:
            staff_members = staff_members.filter(restaurant=request.user.restaurant)
        else:
            staff_members = staff_members.none()

    # Search query
    q = request.GET.get('q', '').strip()
    if q:
        staff_members = staff_members.filter(
            Q(username__icontains=q) |
            Q(first_name__icontains=q) |
            Q(last_name__icontains=q) |
            Q(employee_id__icontains=q) |
            Q(email__icontains=q) |
            Q(phone_number__icontains=q)
        )

    # Role filter
    role_filter = request.GET.get('role', '').strip()
    if role_filter:
        staff_members = staff_members.filter(role=role_filter)

    # Duty status filter
    duty_filter = request.GET.get('duty', '').strip()
    if duty_filter == 'on':
        staff_members = staff_members.filter(is_on_duty=True)
    elif duty_filter == 'off':
        staff_members = staff_members.filter(is_on_duty=False)

    total_staff = staff_members.count()
    on_duty_count = staff_members.filter(is_on_duty=True).count()

    paginator = Paginator(staff_members, 25)
    page_obj = paginator.get_page(request.GET.get('page'))

    return render(request, 'accounts/staff_list.html', {
        'staff_members': page_obj,
        'page_obj': page_obj,
        'search_q': q,
        'role_filter': role_filter,
        'duty_filter': duty_filter,
        'total_staff': total_staff,
        'on_duty_count': on_duty_count,
        'roles': User.Role,
    })


@login_required
@role_required([User.Role.ADMIN, User.Role.MANAGER])
def staff_create(request):
    if not request.user.is_superuser and not getattr(request.user, 'can_manage_staff', True):
        messages.error(request, "You do not have permission to create staff accounts.")
        return redirect('accounts:staff_list')
    if request.method == 'POST':
        form = StaffCreationForm(request.POST, request.FILES, user=request.user)
        if request.user.role == User.Role.MANAGER and not request.user.is_superuser:
            form.fields['role'].choices = [c for c in form.fields['role'].choices if c[0] != User.Role.MANAGER]
        if form.is_valid():
            if request.user.role == User.Role.MANAGER and not request.user.is_superuser and form.cleaned_data.get('role') == User.Role.MANAGER:
                form.add_error('role', "Managers cannot create other Manager accounts.")
            else:
                try:
                    from django.db import IntegrityError, transaction
                    with transaction.atomic():
                        user = form.save()
                    messages.success(
                        request,
                        f"Staff member {user.get_full_name() or user.username} [{user.employee_id}] created successfully."
                    )
                    return redirect('accounts:staff_list')
                except IntegrityError:
                    form.add_error(
                        'username',
                        "This username is already registered in your organization. Please choose another username."
                    )
    else:
        form = StaffCreationForm(user=request.user)
        if request.user.role == User.Role.MANAGER and not request.user.is_superuser:
            form.fields['role'].choices = [c for c in form.fields['role'].choices if c[0] != User.Role.MANAGER]

    return render(request, 'accounts/staff_form.html', {
        'form': form,
        'title': 'Add New Staff Member'
    })


@login_required
@role_required([User.Role.ADMIN, User.Role.MANAGER])
def staff_edit(request, user_id):
    if not request.user.is_superuser and not getattr(request.user, 'can_manage_staff', True):
        messages.error(request, "You do not have permission to edit staff accounts.")
        return redirect('accounts:staff_list')
    staff_base = User.objects.exclude(role__in=[User.Role.ADMIN, User.Role.CUSTOMER]).exclude(is_superuser=True)
    if request.user.is_superuser:
        staff_member = get_object_or_404(staff_base, id=user_id)
    elif request.user.restaurant:
        staff_member = get_object_or_404(staff_base, id=user_id, restaurant=request.user.restaurant)
    else:
        staff_member = get_object_or_404(staff_base.none(), id=user_id)

    if request.user.role == User.Role.MANAGER and not request.user.is_superuser:
        if staff_member == request.user or staff_member.role == User.Role.MANAGER:
            messages.error(request, "Managers cannot edit their own or another Manager's account.")
            return redirect('accounts:staff_list')

    if request.method == 'POST':
        form = StaffUpdateForm(request.POST, request.FILES, instance=staff_member, user=request.user)
        if request.user.role == User.Role.MANAGER and not request.user.is_superuser:
            form.fields['role'].choices = [c for c in form.fields['role'].choices if c[0] != User.Role.MANAGER]
        if form.is_valid():
            try:
                from django.db import IntegrityError, transaction
                with transaction.atomic():
                    updated_user = form.save()
                messages.success(
                    request,
                    f"Staff account for {staff_member.username} [{staff_member.employee_id}] updated."
                )
                return redirect('accounts:staff_list')
            except IntegrityError:
                form.add_error(
                    'username',
                    "This username is already registered in your organization. Please choose another username."
                )
    else:
        form = StaffUpdateForm(instance=staff_member, user=request.user)
        if request.user.role == User.Role.MANAGER and not request.user.is_superuser:
            form.fields['role'].choices = [c for c in form.fields['role'].choices if c[0] != User.Role.MANAGER]

    return render(request, 'accounts/staff_form.html', {
        'form': form,
        'title': f'Edit Staff: {staff_member.get_full_name() or staff_member.username} ({staff_member.employee_id})',
        'is_edit': True,
        'staff_member': staff_member,
    })


@login_required
@require_POST
@role_required([User.Role.ADMIN, User.Role.MANAGER])
def staff_toggle_duty(request, user_id):
    if not request.user.is_superuser and not getattr(request.user, 'can_manage_staff', True):
        messages.error(request, "You do not have permission to update staff duty status.")
        return redirect('accounts:staff_list')
    staff_base = User.objects.exclude(role__in=[User.Role.ADMIN, User.Role.CUSTOMER]).exclude(is_superuser=True)
    if not request.user.is_superuser:
        if request.user.restaurant:
            staff_base = staff_base.filter(restaurant=request.user.restaurant)
        else:
            staff_base = staff_base.none()
    staff_member = get_object_or_404(staff_base, id=user_id)
    if request.user.role == User.Role.MANAGER and not request.user.is_superuser and staff_member.role == User.Role.MANAGER and staff_member != request.user:
        messages.error(request, "Managers cannot modify another Manager's duty status.")
        return redirect('accounts:staff_list')
    staff_member.is_on_duty = not staff_member.is_on_duty
    staff_member.save()
    status = "On Duty" if staff_member.is_on_duty else "Off Duty"
    messages.info(request, f"{staff_member.username} [{staff_member.employee_id}] is now marked {status}.")
    return redirect('accounts:staff_list')


@login_required
@require_POST
@role_required([User.Role.ADMIN, User.Role.MANAGER])
def staff_delete(request, user_id):
    if not request.user.is_superuser and not getattr(request.user, 'can_manage_staff', True):
        messages.error(request, "You do not have permission to delete staff accounts.")
        return redirect('accounts:staff_list')
    staff_base = User.objects.exclude(role__in=[User.Role.ADMIN, User.Role.CUSTOMER]).exclude(is_superuser=True)
    if not request.user.is_superuser:
        if request.user.restaurant:
            staff_base = staff_base.filter(restaurant=request.user.restaurant)
        else:
            staff_base = staff_base.none()
    staff_member = get_object_or_404(staff_base, id=user_id)
    if staff_member == request.user:
        messages.error(request, "You cannot delete your own account.")
        return redirect('accounts:staff_list')
    if request.user.role == User.Role.MANAGER and not request.user.is_superuser and staff_member.role == User.Role.MANAGER:
        messages.error(request, "Managers cannot delete other Manager accounts.")
        return redirect('accounts:staff_list')
    username = staff_member.username
    staff_member.delete()
    messages.success(request, f"Staff member '{username}' has been deleted.")
    return redirect('accounts:staff_list')


@login_required
def mfa_setup_view(request):
    """Enable TOTP multi-factor authentication on the signed-in user's account."""
    user = request.user
    if request.method == 'POST':
        secret = request.session.get('pending_mfa_setup_secret') or user.mfa_secret
        code = request.POST.get('totp_code', '')
        if not secret:
            messages.error(request, "MFA setup session expired. Please try again.")
            return redirect('accounts:mfa_setup')
        if verify_totp_code(secret, code):
            user.mfa_secret = secret
            user.mfa_enabled = True
            user.save(update_fields=['mfa_secret', 'mfa_enabled'])
            request.session.pop('pending_mfa_setup_secret', None)
            messages.success(request, "Two-Factor Authentication (TOTP MFA) is now enabled on your account.")
            return redirect('accounts:profile')
        messages.error(request, "Invalid 6-digit authenticator code. Please verify your device clock and try again.")
    else:
        secret = generate_totp_secret()
        request.session['pending_mfa_setup_secret'] = secret

    secret = request.session.get('pending_mfa_setup_secret') or generate_totp_secret()
    request.session['pending_mfa_setup_secret'] = secret
    uri = build_totp_uri(secret, user.username)
    qr_data_uri = build_totp_qr_base64(uri)
    return render(request, 'accounts/mfa_setup.html', {
        'secret': secret,
        'qr_data_uri': qr_data_uri,
        'mfa_enabled': user.mfa_enabled,
    })


@login_required
@require_POST
def mfa_disable_view(request):
    """Disable TOTP MFA after confirming current password."""
    password = request.POST.get('current_password', '')
    if not request.user.check_password(password):
        messages.error(request, "Current password verification failed. MFA was not disabled.")
        return redirect('accounts:profile')
    request.user.mfa_enabled = False
    request.user.mfa_secret = ''
    request.user.save(update_fields=['mfa_enabled', 'mfa_secret'])
    messages.info(request, "Two-Factor Authentication (TOTP MFA) has been disabled.")
    return redirect('accounts:profile')


@login_required
@require_POST
def logout_all_devices_view(request):
    """Revoke all other active sessions for the current user."""
    user = request.user
    user.logout_all_devices(keep_session_key=request.session.session_key)
    try:
        request.session.cycle_key()
    except Exception:
        pass
    request.session['_session_epoch'] = user.session_epoch
    log_login_event(
        request,
        LoginAuditLog.Status.LOGOUT_ALL,
        user=user,
        username_attempted=user.username,
        reason="User triggered Logout All Devices.",
    )
    messages.success(request, "All other active sessions and devices have been signed out.")
    return redirect('accounts:profile')


@login_required
def login_history_view(request):
    """Show the authenticated user's recent login audit history (or tenant history for Admin)."""
    logs = LoginAuditLog.objects.filter(user=request.user).select_related('restaurant')[:50]
    return render(request, 'accounts/login_history.html', {
        'logs': logs,
    })
