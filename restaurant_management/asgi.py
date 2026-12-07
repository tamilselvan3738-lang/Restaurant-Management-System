import os
from django.core.asgi import get_asgi_application

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'restaurant_management.settings')

django_asgi_app = get_asgi_application()

from channels.routing import ProtocolTypeRouter, URLRouter
from channels.auth import AuthMiddlewareStack
import tables.routing

application = ProtocolTypeRouter({
    "http": django_asgi_app,
    "websocket": AuthMiddlewareStack(
        URLRouter(
            tables.routing.websocket_urlpatterns
        )
    ),
})

# Automatically ensure database migrations and superadmin are ready in background
# so Daphne workers accept HTTP/WebSocket traffic immediately without blocking boot.
try:
    import threading
    from restaurant_management.db_bootstrap import ensure_database_ready
    threading.Thread(target=ensure_database_ready, daemon=True).start()
except Exception as e:
    print(f"[ASGI INIT NOTICE] {e}")
