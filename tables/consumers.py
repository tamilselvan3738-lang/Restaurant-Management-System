import json
import logging

from asgiref.sync import async_to_sync
from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncWebsocketConsumer
from channels.layers import get_channel_layer

logger = logging.getLogger(__name__)


def broadcast_group_cart_update(session_token, event_type='cart_updated', data=None):
    """
    Broadcasts real-time events to all active members of a group session.
    Supported events:
      - cart_updated: An item was added, updated, or removed
      - member_updated: A member joined, left, or had role updated
      - order_submitted: Order sent to kitchen
      - status_updated: Kitchen / bill status changed
    """
    try:
        channel_layer = get_channel_layer()
        if channel_layer:
            group_name = f"group_cart_{session_token}"
            async_to_sync(channel_layer.group_send)(
                group_name,
                {
                    'type': 'cart_message',
                    'event_type': event_type,
                    'data': data or {},
                }
            )
    except Exception as exc:
        logger.warning(f"Error broadcasting group cart update for session {session_token}: {exc}")


@database_sync_to_async
def _is_valid_customer_session(table_number, session_token):
    if not session_token:
        return False
    from tables.models import CustomerSession
    qs = CustomerSession.objects.filter(
        session_token=session_token,
        status__in=[CustomerSession.Status.ACTIVE, CustomerSession.Status.BILL_REQUESTED],
    )
    if table_number:
        qs = qs.filter(table__table_number__iexact=table_number)
    return qs.exists()


@database_sync_to_async
def _is_authorized_staff_for_restaurant(user, restaurant_id):
    if not user or not getattr(user, 'is_authenticated', False):
        return False
    if not user.is_active or getattr(user, 'is_suspended', False):
        return False
    if user.is_superuser:
        return True
    allowed_roles = {'ADMIN', 'MANAGER', 'CHEF', 'KITCHEN', 'WAITER', 'CASHIER', 'PACKING', 'DELIVERY'}
    if getattr(user, 'role', None) not in allowed_roles:
        return False
    user_rest_id = getattr(user, 'restaurant_id', None)
    if not user_rest_id and hasattr(user, 'kitchen_profile') and user.kitchen_profile:
        user_rest_id = user.kitchen_profile.restaurant_id
    return str(user_rest_id) == str(restaurant_id)


class GroupCartConsumer(AsyncWebsocketConsumer):
    async def connect(self):
        self.table_number = self.scope['url_route']['kwargs'].get('table_number')
        self.session_token = self.scope['url_route']['kwargs'].get('session_token')
        if not await _is_valid_customer_session(self.table_number, self.session_token):
            await self.close(code=4403)
            return
        self.group_name = f"group_cart_{self.session_token}"

        await self.channel_layer.group_add(
            self.group_name,
            self.channel_name
        )
        await self.accept()

    async def disconnect(self, close_code):
        if hasattr(self, 'group_name'):
            await self.channel_layer.group_discard(
                self.group_name,
                self.channel_name
            )

    async def receive(self, text_data):
        try:
            payload = json.loads(text_data)
        except Exception:
            payload = {}

        msg_type = payload.get('type')
        if msg_type == 'ping':
            await self.send(text_data=json.dumps({'type': 'pong'}))

    async def cart_message(self, event):
        await self.send(text_data=json.dumps({
            'event_type': event.get('event_type', 'cart_updated'),
            'data': event.get('data', {})
        }))


class OrderTrackingCustomerConsumer(AsyncWebsocketConsumer):
    """
    Authorized WebSocket consumer for customer QR live order tracking.
    Verifies session token ownership against the active CustomerSession before accepting.
    """
    async def connect(self):
        self.table_number = self.scope['url_route']['kwargs'].get('table_number')
        self.session_token = self.scope['url_route']['kwargs'].get('session_token')
        if not await _is_valid_customer_session(self.table_number, self.session_token):
            await self.close(code=4403)
            return
        self.group_name = f"order_track_session_{self.session_token}"
        await self.channel_layer.group_add(self.group_name, self.channel_name)
        await self.accept()

    async def disconnect(self, close_code):
        if hasattr(self, 'group_name'):
            await self.channel_layer.group_discard(self.group_name, self.channel_name)

    async def receive(self, text_data):
        try:
            payload = json.loads(text_data)
        except Exception:
            payload = {}
        if payload.get('type') == 'ping':
            await self.send(text_data=json.dumps({'type': 'pong'}))

    async def order_tracking_message(self, event):
        await self.send(text_data=json.dumps({
            'event_type': event.get('event_type', 'order_status_updated'),
            'data': event.get('data', {}),
        }))


class OrderTrackingStaffConsumer(AsyncWebsocketConsumer):
    """
    Authorized tenant-scoped WebSocket consumer for Kitchen, Waiter, Admin, and Cashier dashboards.
    Never leaks cross-restaurant events.
    """
    async def connect(self):
        self.restaurant_id = self.scope['url_route']['kwargs'].get('restaurant_id')
        user = self.scope.get('user')
        if not await _is_authorized_staff_for_restaurant(user, self.restaurant_id):
            await self.close(code=4403)
            return
        self.group_name = f"order_track_staff_{self.restaurant_id}"
        await self.channel_layer.group_add(self.group_name, self.channel_name)
        await self.accept()

    async def disconnect(self, close_code):
        if hasattr(self, 'group_name'):
            await self.channel_layer.group_discard(self.group_name, self.channel_name)

    async def receive(self, text_data):
        try:
            payload = json.loads(text_data)
        except Exception:
            payload = {}
        if payload.get('type') == 'ping':
            await self.send(text_data=json.dumps({'type': 'pong'}))

    async def order_tracking_message(self, event):
        await self.send(text_data=json.dumps({
            'event_type': event.get('event_type', 'order_status_updated'),
            'data': event.get('data', {}),
        }))


@database_sync_to_async
def _is_valid_queue_token(queue_token):
    if not queue_token:
        return False
    from tables.models import TableWaitingQueue
    return TableWaitingQueue.objects.filter(
        queue_token=queue_token,
        status__in=[
            TableWaitingQueue.Status.WAITING,
            TableWaitingQueue.Status.CALLED,
            TableWaitingQueue.Status.TABLE_ASSIGNED,
        ],
    ).exists()


class ServiceRequestSessionConsumer(AsyncWebsocketConsumer):
    """
    WebSocket consumer for active customer table sessions.
    Receives real-time updates when a waiter accepts, starts, or completes their service request.
    """
    async def connect(self):
        self.session_token = self.scope['url_route']['kwargs'].get('session_token')
        if not await _is_valid_customer_session(None, self.session_token):
            await self.close(code=4403)
            return
        self.group_name = f"service_req_session_{self.session_token}"
        await self.channel_layer.group_add(self.group_name, self.channel_name)
        await self.accept()

    async def disconnect(self, close_code):
        if hasattr(self, 'group_name'):
            await self.channel_layer.group_discard(self.group_name, self.channel_name)

    async def service_message(self, event):
        await self.send(text_data=json.dumps({
            'event_type': event.get('event_type', 'request_updated'),
            'data': event.get('data', {})
        }))


class ServiceRequestStaffConsumer(AsyncWebsocketConsumer):
    """
    WebSocket consumer for Waiter and Admin dashboards.
    Receives real-time updates whenever a new service request is submitted or claimed.
    """
    async def connect(self):
        self.restaurant_id = self.scope['url_route']['kwargs'].get('restaurant_id')
        user = self.scope.get('user')
        if not self.restaurant_id or not await _is_authorized_staff_for_restaurant(user, self.restaurant_id):
            await self.close(code=4403)
            return
        self.group_name = f"service_req_staff_{self.restaurant_id}"
        await self.channel_layer.group_add(self.group_name, self.channel_name)
        await self.accept()

    async def disconnect(self, close_code):
        if hasattr(self, 'group_name'):
            await self.channel_layer.group_discard(self.group_name, self.channel_name)

    async def service_message(self, event):
        await self.send(text_data=json.dumps({
            'event_type': event.get('event_type', 'staff_request_updated'),
            'data': event.get('data', {})
        }))


class QueueConsumer(AsyncWebsocketConsumer):
    """
    WebSocket consumer for waiting customers tracking their digital queue token live.
    Receives real-time position updates, table-ready alerts, and seating notifications.
    """
    async def connect(self):
        self.queue_token = self.scope['url_route']['kwargs'].get('queue_token')
        if not await _is_valid_queue_token(self.queue_token):
            await self.close(code=4403)
            return
        self.group_name = f"queue_token_{self.queue_token}"
        await self.channel_layer.group_add(self.group_name, self.channel_name)
        await self.accept()

    async def disconnect(self, close_code):
        if hasattr(self, 'group_name'):
            await self.channel_layer.group_discard(self.group_name, self.channel_name)

    async def queue_message(self, event):
        await self.send(text_data=json.dumps({
            'event_type': event.get('event_type', 'queue_updated'),
            'data': event.get('data', {})
        }))


def broadcast_table_occupancy_update(restaurant_id, event_type='table_updated', data=None):
    """Broadcasts tenant-scoped table occupancy updates to authorized staff."""
    if not restaurant_id:
        return
    try:
        channel_layer = get_channel_layer()
        if channel_layer:
            group_name = f"table_occupancy_{restaurant_id}"
            async_to_sync(channel_layer.group_send)(
                group_name,
                {
                    'type': 'occupancy_message',
                    'event_type': event_type,
                    'data': data or {},
                }
            )
    except Exception as exc:
        logger.warning(f"Error broadcasting table occupancy update for restaurant {restaurant_id}: {exc}")


class TableOccupancyConsumer(AsyncWebsocketConsumer):
    """
    Tenant-scoped WebSocket consumer for live Floor Plan & Table Occupancy updates.
    Enforces staff authentication and strict restaurant_id isolation.
    """
    async def connect(self):
        self.restaurant_id = self.scope['url_route']['kwargs'].get('restaurant_id')
        user = self.scope.get('user')
        if not self.restaurant_id or not await _is_authorized_staff_for_restaurant(user, self.restaurant_id):
            await self.close(code=4403)
            return
        self.group_name = f"table_occupancy_{self.restaurant_id}"
        await self.channel_layer.group_add(self.group_name, self.channel_name)
        await self.accept()

    async def disconnect(self, close_code):
        if hasattr(self, 'group_name'):
            await self.channel_layer.group_discard(self.group_name, self.channel_name)

    async def occupancy_message(self, event):
        await self.send(text_data=json.dumps({
            'event_type': event.get('event_type', 'table_updated'),
            'data': event.get('data', {})
        }))
