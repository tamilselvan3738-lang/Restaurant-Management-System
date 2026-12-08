from functools import wraps
from django.contrib import messages
from django.contrib.auth.mixins import UserPassesTestMixin
from django.http import JsonResponse
from django.shortcuts import redirect
from django.urls import NoReverseMatch


def _wants_json(request):
    return (
        request.headers.get('x-requested-with') == 'XMLHttpRequest'
        or request.path.startswith('/api/')
        or 'application/json' in (request.headers.get('accept') or '')
    )


def _redirect_for_role(user):
    role = getattr(user, 'role', None)
    if getattr(user, 'is_superuser', False):
        return redirect('superadmin:admin_list')
    if role in ['CHEF', 'KITCHEN']:
        return redirect('chef:dashboard')
    if role == 'PACKING':
        return redirect('parcel:packing_dashboard')
    if role == 'DELIVERY':
        try:
            return redirect('parcel:delivery_dashboard')
        except NoReverseMatch:
            return redirect('accounts:profile')
    if role == 'CASHIER':
        return redirect('dashboard:cashier')
    if role == 'WAITER':
        return redirect('tables:waiter_requests')
    if role == 'CUSTOMER':
        return redirect('accounts:profile')
    return redirect('dashboard:index')


def role_required(allowed_roles=None):
    """
    Decorator for views that checks that the logged-in user is active,
    and has one of the allowed roles (or is a superuser).
    """
    if allowed_roles is None:
        allowed_roles = []

    def decorator(view_func):
        @wraps(view_func)
        def _wrapped_view(request, *args, **kwargs):
            if not request.user.is_authenticated:
                if _wants_json(request):
                    return JsonResponse({'error': 'Authentication required.'}, status=401)
                return redirect('accounts:login')

            if not getattr(request.user, 'is_active', False) or getattr(request.user, 'is_suspended', False):
                if _wants_json(request):
                    return JsonResponse({'error': 'Account inactive or suspended.'}, status=403)
                messages.error(request, "Your account is inactive or suspended.")
                return redirect('accounts:login')

            if request.user.is_superuser or request.user.role in allowed_roles:
                return view_func(request, *args, **kwargs)

            if _wants_json(request):
                return JsonResponse({'error': 'Forbidden: Insufficient permissions.'}, status=403)
            messages.error(request, "Access denied. You do not have permission to view this resource.")
            return _redirect_for_role(request.user)

        return _wrapped_view
    return decorator


def chef_required(view_func):
    """
    Decorator for views reserved for Chef / Kitchen Staff (or Restaurant Admin/Manager).
    """
    @wraps(view_func)
    def _wrapped_view(request, *args, **kwargs):
        if not request.user.is_authenticated:
            if _wants_json(request):
                return JsonResponse({'error': 'Authentication required.'}, status=401)
            return redirect('accounts:login')

        if not getattr(request.user, 'is_active', False) or getattr(request.user, 'is_suspended', False):
            if _wants_json(request):
                return JsonResponse({'error': 'Account inactive or suspended.'}, status=403)
            messages.error(request, "Your account is inactive or suspended.")
            return redirect('accounts:login')

        if request.user.is_superuser or request.user.role in ['CHEF', 'KITCHEN', 'ADMIN', 'MANAGER']:
            return view_func(request, *args, **kwargs)

        if _wants_json(request):
            return JsonResponse({'error': 'Forbidden: Kitchen access required.'}, status=403)
        messages.error(request, "Access restricted to authorized Kitchen & Chef personnel.")
        if getattr(request.user, 'role', None) == 'CASHIER':
            return redirect('dashboard:cashier')
        return redirect('dashboard:index')

    return _wrapped_view


class RoleRequiredMixin(UserPassesTestMixin):
    """
    CBV mixin that checks user role against allowed_roles.
    """
    allowed_roles = []

    def test_func(self):
        user = self.request.user
        if not user.is_authenticated or not user.is_active or getattr(user, 'is_suspended', False):
            return False
        return user.is_superuser or user.role in self.allowed_roles

    def handle_no_permission(self):
        if not self.request.user.is_authenticated:
            return redirect('accounts:login')
        messages.error(self.request, "Access denied. Insufficient permissions.")
        if getattr(self.request.user, 'role', None) in ['CHEF', 'KITCHEN']:
            return redirect('chef:dashboard')
        if getattr(self.request.user, 'role', None) == 'CASHIER':
            return redirect('dashboard:cashier')
        return redirect('dashboard:index')
