import json
from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncWebsocketConsumer
from orders.models import Order


class ParcelTrackingCustomerConsumer(AsyncWebsocketConsumer):
    """Authorized private WebSocket channel scoped strictly by unguessable customer_tracking_token."""

    async def connect(self):
        self.tracking_token = self.scope['url_route']['kwargs'].get('tracking_token', '')
        is_valid = await self.validate_token(self.tracking_token)
        if not is_valid:
            await self.close(code=4403)
            return

        self.group_name = f"parcel_track_{self.tracking_token}"
        await self.channel_layer.group_add(self.group_name, self.channel_name)
        await self.accept()

    async def disconnect(self, close_code):
        if hasattr(self, 'group_name'):
            await self.channel_layer.group_discard(self.group_name, self.channel_name)

    async def parcel_tracking_message(self, event):
        await self.send(text_data=json.dumps({
            'event_type': event.get('event_type', 'parcel_status_updated'),
            'data': event.get('data', {}),
        }))

    @database_sync_to_async
    def validate_token(self, token):
        if not token:
            return False
        return Order.objects.filter(
            order_type__in=[Order.OrderType.PARCEL_PICKUP, Order.OrderType.DELIVERY],
            customer_tracking_token=token,
        ).exists()
