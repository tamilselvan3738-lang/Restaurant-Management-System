import logging
from django.conf import settings
from django.core.cache import cache
from django.core.mail import send_mail

logger = logging.getLogger('accounts.security')


def get_trusted_client_ip(request) -> str:
    """
    Resolve client IP safely without blindly trusting client-spoofable X-Forwarded-For[0].
    When NUM_PROXIES > 0, take the rightmost untrusted hop from X-Forwarded-For;
    otherwise use REMOTE_ADDR.
    """
    remote_addr = (request.META.get('REMOTE_ADDR') or '').strip()
    num_proxies = int(getattr(settings, 'NUM_PROXIES', 1 if getattr(settings, 'RENDER_EXTERNAL_HOSTNAME', '') else 0))
    xff = (request.META.get('HTTP_X_FORWARDED_FOR') or '').strip()
    if num_proxies > 0 and xff:
        hops = [h.strip() for h in xff.split(',') if h.strip()]
        if hops:
            idx = max(0, len(hops) - num_proxies)
            return hops[idx][:45]
    return (remote_addr or 'unknown')[:45]


def check_and_increment_rate_limit(key: str, limit: int, window_seconds: int) -> tuple[bool, int]:
    """
    Atomic sliding-window counter in Django cache.
    Returns (allowed: bool, current_count: int).
    """
    try:
        cache.add(key, 0, timeout=window_seconds)
        count = cache.incr(key)
    except Exception:
        count = int(cache.get(key, 0)) + 1
        cache.set(key, count, timeout=window_seconds)
    return (count <= limit, int(count))


def is_rate_limited(key: str, limit: int) -> bool:
    try:
        return int(cache.get(key, 0)) >= limit
    except Exception:
        return False


def increment_rate_counter(key: str, window_seconds: int) -> int:
    try:
        cache.add(key, 0, timeout=window_seconds)
        return int(cache.incr(key))
    except Exception:
        count = int(cache.get(key, 0)) + 1
        cache.set(key, count, timeout=window_seconds)
        return count


def log_login_event(request, status: str, user=None, username_attempted: str = '', reason: str = ''):
    """Record authentication activity to LoginAuditLog without ever storing secrets."""
    try:
        from accounts.models import LoginAuditLog
        ip_addr = get_trusted_client_ip(request)
        ua = (request.META.get('HTTP_USER_AGENT') or '')[:300]
        restaurant = getattr(user, 'restaurant', None) if user else None
        LoginAuditLog.objects.create(
            user=user if (user and getattr(user, 'pk', None)) else None,
            username_attempted=(username_attempted or (user.username if user else ''))[:150],
            restaurant=restaurant,
            ip_address=None if ip_addr == 'unknown' else ip_addr,
            user_agent=ua,
            status=status,
            reason=(reason or '')[:255],
        )
    except Exception as exc:
        logger.warning("Failed to persist LoginAuditLog: %s", exc)


def notify_suspicious_login_if_new_ip(request, user):
    """
    Notify staff/admin users by email if a successful login originates from an IP
    not seen in their recent successful login history.
    """
    if not user or not getattr(user, 'email', ''):
        return
    try:
        from accounts.models import LoginAuditLog
        ip_addr = get_trusted_client_ip(request)
        if not ip_addr or ip_addr in ('unknown', '127.0.0.1', '::1'):
            return
        prior_success = LoginAuditLog.objects.filter(
            user=user,
            status=LoginAuditLog.Status.SUCCESS,
        )
        if not prior_success.exists():
            return
        if prior_success.filter(ip_address=ip_addr).exists():
            return
        ua = (request.META.get('HTTP_USER_AGENT') or 'Unknown browser')[:180]
        send_mail(
            subject="Security Alert: New Sign-In Detected on Your Account",
            message=(
                f"Hello {user.get_full_name() or user.username},\n\n"
                f"A sign-in to your Growwpark RMS account was detected from a new IP address:\n"
                f"- IP Address: {ip_addr}\n"
                f"- Device / Browser: {ua}\n\n"
                f"If this was not you, please change your password immediately and use 'Logout All Devices' from your Profile."
            ),
            from_email=getattr(settings, 'DEFAULT_FROM_EMAIL', 'noreply@restaurantpos.com'),
            recipient_list=[user.email],
            fail_silently=True,
        )
    except Exception as exc:
        logger.debug("Suspicious login email skipped: %s", exc)
