import os
from django.core.asgi import get_asgi_application

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'restaurant_management.settings')

django_asgi_app = get_asgi_application()

from channels.routing import ProtocolTypeRouter, URLRouter
from channels.auth import AuthMiddlewareStack
from channels.security.websocket import AllowedHostsOriginValidator
import tables.routing

application = ProtocolTypeRouter({
    "http": django_asgi_app,
    "websocket": AllowedHostsOriginValidator(
        AuthMiddlewareStack(
            URLRouter(
                tables.routing.websocket_urlpatterns
            )
        )
    ),
})

# Ensure database migrations and initial superadmin/tenant exist before serving requests.
# Fast-paths in ~15ms when migrations are already up to date.
try:
    from restaurant_management.db_bootstrap import ensure_database_ready
    ensure_database_ready()
except Exception as e:
    print(f"[ASGI INIT NOTICE] {e}")
