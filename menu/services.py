from decimal import Decimal
import logging
from django.db import transaction
from django.db.models import Case, DecimalField, F, Value, When

from kitchen.models import KitchenNotification
from menu.models import Ingredient, MenuItemIngredient

logger = logging.getLogger(__name__)


def deduct_ingredients_for_order(order):
    """
    Idempotently deducts linked recipe Ingredients from stock for active items in `order`.
    Never goes below 0.00; raises low-stock KitchenNotifications when threshold is crossed.
    """
    if not order or not order.pk:
        return 0

    deducted_items = 0
    with transaction.atomic():
        items = list(
            order.items.select_for_update(of=('self',))
            .select_related('menu_item')
            .filter(ingredients_deducted=False, is_combo_header=False)
            .exclude(status__in=['CANCELLED', 'UNAVAILABLE'])
        )
        for item in items:
            if not item.menu_item_id:
                continue
            recipes = list(
                MenuItemIngredient.objects.select_related('ingredient').filter(menu_item=item.menu_item)
            )
            if not recipes:
                continue
            for recipe in recipes:
                req_qty = Decimal(str(recipe.quantity_required or 0)) * Decimal(item.quantity or 1)
                if req_qty <= Decimal('0.00'):
                    continue
                ing_qs = Ingredient.objects.select_for_update().filter(pk=recipe.ingredient_id)
                if order.restaurant_id:
                    ing_qs = ing_qs.filter(restaurant_id=order.restaurant_id)
                ing = ing_qs.first()
                if not ing:
                    continue
                prev_stock = ing.current_stock or Decimal('0.00')
                new_stock = max(Decimal('0.00'), prev_stock - req_qty)
                ing.current_stock = new_stock
                ing.save(update_fields=['current_stock', 'last_restocked'])

                if new_stock <= ing.low_stock_threshold and prev_stock > ing.low_stock_threshold:
                    try:
                        KitchenNotification.objects.create(
                            restaurant=order.restaurant or ing.restaurant,
                            notification_type=KitchenNotification.NotificationType.GENERAL,
                            title=f"Low Ingredient Stock: {ing.name}",
                            message=f"{ing.name} dropped to {new_stock} {ing.unit} after Order #{order.order_number}.",
                            related_order=order,
                        )
                    except Exception as exc:
                        logger.warning(f"Low stock notification failed: {exc}")

            item.ingredients_deducted = True
            item.save(update_fields=['ingredients_deducted'])
            deducted_items += 1
    return deducted_items
