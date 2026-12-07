from django.contrib import admin
from .models import (
    PackagingItem,
    PackagingUsage,
    ParcelCartItem,
    ParcelCartSession,
    ParcelPackingSession,
    ParcelPickupVerification,
    ParcelQRConfiguration,
    ParcelQRRevokedToken,
    ParcelQRScanLog,
    ParcelSettings,
    PickupSlot,
)

admin.site.register(ParcelSettings)
admin.site.register(ParcelQRConfiguration)
admin.site.register(ParcelQRRevokedToken)
admin.site.register(ParcelQRScanLog)
admin.site.register(ParcelCartSession)
admin.site.register(ParcelCartItem)
admin.site.register(PickupSlot)
admin.site.register(PackagingItem)
admin.site.register(PackagingUsage)
admin.site.register(ParcelPackingSession)
admin.site.register(ParcelPickupVerification)
