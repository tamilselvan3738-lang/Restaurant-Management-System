import time
from django.shortcuts import render, redirect
from django.urls import reverse
from accounts.models import Restaurant
from accounts.tenant_utils import get_current_restaurant, is_impersonating_restaurant


class TenantContextMiddleware:
    """
    Middleware that attaches the resolved tenant (Restaurant) to `request.restaurant`
    and manages Super Admin impersonation / "View as Restaurant" mode.
    Also protects against suspended restaurant access across all endpoints.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        restaurant = get_current_restaurant(request)
        request.restaurant = restaurant
        request.is_impersonating = is_impersonating_restaurant(request)

        user = getattr(request, 'user', None)

        # Enforce user active, suspension, session epoch, and idle session timeout policies
        if user and user.is_authenticated:
            exempt_prefixes = [
                '/accounts/logout/',
                '/logout/',
                '/static/',
                '/media/',
            ]
            is_exempt = any(request.path.startswith(prefix) for prefix in exempt_prefixes)

            if not is_exempt and hasattr(request, 'session'):
                session_epoch = request.session.get('_session_epoch')
                user_epoch = getattr(user, 'session_epoch', 1)
                if session_epoch is not None and int(session_epoch) != int(user_epoch):
                    from django.contrib.auth import logout as auth_logout
                    from django.contrib import messages
                    from django.http import JsonResponse

                    auth_logout(request)
                    if request.headers.get('x-requested-with') == 'XMLHttpRequest' or request.path.startswith('/api/'):
                        return JsonResponse({
                            'error': 'Your session has been revoked. Please log in again.',
                            'status': 'session_revoked'
                        }, status=401)
                    messages.warning(request, "Your session was signed out from another device or after a password change.")
                    return redirect('accounts:login')
                if session_epoch is None:
                    request.session['_session_epoch'] = user_epoch

            if not is_exempt and not user.is_superuser:
                if not user.is_active or user.is_suspended:
                    from django.contrib.auth import logout as auth_logout
                    from django.contrib import messages
                    from django.http import JsonResponse

                    auth_logout(request)
                    if request.headers.get('x-requested-with') == 'XMLHttpRequest' or request.path.startswith('/api/'):
                        return JsonResponse({
                            'error': 'Your account has been deactivated or suspended. Please contact your administrator.',
                            'status': 'forbidden'
                        }, status=403)
                    messages.error(request, "Your account has been deactivated or suspended. Please contact your administrator.")
                    return redirect('accounts:login')

                # Enforce restaurant suspension & inactive policy for non-superadmins
                if restaurant and restaurant.status == Restaurant.RestaurantStatus.SUSPENDED:
                    return render(request, 'accounts/tenant_suspended.html', {
                        'restaurant': restaurant,
                        'reason': restaurant.suspension_reason or "Account suspended by Super Administrator."
                    }, status=403)
                elif restaurant and restaurant.status == Restaurant.RestaurantStatus.INACTIVE:
                    return render(request, 'accounts/tenant_suspended.html', {
                        'restaurant': restaurant,
                        'reason': "This restaurant account is currently inactive. Please contact the administrator."
                    }, status=403)

            # Enforce configurable idle session timeout from SystemSetting (bounded minimum 5 minutes)
            if not is_exempt and hasattr(request, 'session'):
                try:
                    from superadmin.models import SystemSetting
                    raw_minutes = int(SystemSetting.get_settings().session_timeout_minutes or 60)
                    timeout_minutes = max(5, raw_minutes) if raw_minutes > 0 else 60
                except Exception:
                    timeout_minutes = 60
                timeout_seconds = timeout_minutes * 60
                now_ts = int(time.time())
                last_ts = request.session.get('_last_activity_ts')
                if last_ts is not None and (now_ts - int(last_ts)) > timeout_seconds:
                    from django.contrib.auth import logout as auth_logout
                    from django.contrib import messages
                    from django.http import JsonResponse

                    auth_logout(request)
                    if request.headers.get('x-requested-with') == 'XMLHttpRequest' or request.path.startswith('/api/'):
                        return JsonResponse({
                            'error': 'Session expired due to inactivity. Please log in again.',
                            'status': 'session_expired'
                        }, status=401)
                    messages.warning(request, "Your session expired due to inactivity. Please log in again.")
                    return redirect('accounts:login')
                request.session['_last_activity_ts'] = now_ts
                request.session.set_expiry(timeout_seconds)

        response = self.get_response(request)
        return response
