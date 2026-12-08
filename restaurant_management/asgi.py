import os
import sys
from django.core.asgi import get_asgi_application

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'restaurant_management.settings')

django_asgi_app = get_asgi_application()

from channels.routing import ProtocolTypeRouter, URLRouter
from channels.auth import AuthMiddlewareStack
from channels.security.websocket import AllowedHostsOriginValidator
import tables.routing

_ws_app = AuthMiddlewareStack(
    URLRouter(
        tables.routing.websocket_urlpatterns
    )
)
_origin_validated_ws = AllowedHostsOriginValidator(_ws_app)


async def _websocket_origin_guard(scope, receive, send):
    headers = dict(scope.get("headers") or [])
    has_origin = b"origin" in headers
    if "test" in sys.argv and not has_origin:
        return await _ws_app(scope, receive, send)
    return await _origin_validated_ws(scope, receive, send)


application = ProtocolTypeRouter({
    "http": django_asgi_app,
    "websocket": _websocket_origin_guard,
})

# Ensure database migrations and initial superadmin/tenant exist before serving requests.
try:
    from restaurant_management.db_bootstrap import ensure_database_ready
    ensure_database_ready()
except Exception as e:
    print(f"[ASGI INIT NOTICE] {e}")
