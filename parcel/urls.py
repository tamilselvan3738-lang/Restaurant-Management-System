from django.urls import path
from parcel import views_admin, views_ops, views_public

app_name = 'parcel'

urlpatterns = [
    # Admin & Management
    path('admin/dashboard/', views_admin.parcel_admin_dashboard, name='admin_dashboard'),
    path('admin/qr/', views_admin.parcel_qr_manage, name='qr_manage'),
    path('admin/qr/preview/', views_admin.parcel_qr_preview_png, name='qr_preview'),
    path('admin/qr/download/png/', views_admin.parcel_qr_download_png, name='qr_download_png'),
    path('admin/qr/download/pdf/', views_admin.parcel_qr_download_pdf, name='qr_download_pdf'),
    path('admin/settings/', views_admin.parcel_settings_view, name='settings'),
    path('admin/packaging/', views_admin.parcel_packaging_inventory, name='packaging_inventory'),
    path('admin/reports/', views_admin.parcel_reports, name='reports'),

    # Operations: Parcel Orders, Packing, Pickup & POS
    path('ops/orders/', views_ops.parcel_orders_list, name='orders_list'),
    path('ops/orders/<int:order_id>/', views_ops.parcel_order_detail, name='order_detail'),
    path('ops/orders/<int:order_id>/override/', views_ops.parcel_manual_override, name='manual_override'),
    path('ops/packing/', views_ops.parcel_packing_dashboard, name='packing_dashboard'),
    path('ops/packing/<int:order_id>/', views_ops.parcel_packing_detail, name='packing_detail'),
    path('ops/packing/<int:order_id>/label/', views_ops.parcel_packing_label, name='packing_label'),
    path('ops/pickup/', views_ops.parcel_pickup_verification, name='pickup_verification'),
    path('ops/pos/', views_ops.parcel_cashier_pos, name='cashier_pos'),

    # Secure Customer Tracking & Webhook (keep fixed prefixes before <qr_token> catch-all)
    path('track/<str:tracking_token>/', views_public.parcel_customer_track, name='customer_track'),
    path('track/<str:tracking_token>/pickup-qr/', views_public.parcel_customer_pickup_qr, name='customer_pickup_qr'),
    path('track/<str:tracking_token>/live/', views_public.parcel_customer_track_live, name='customer_track_live'),
    path('track/<str:tracking_token>/cancel/', views_public.parcel_customer_cancel, name='customer_cancel'),
    path('webhook/payment/', views_public.parcel_payment_webhook, name='payment_webhook'),

    # Delivery Operations Dashboard & Actions
    path('delivery/', views_ops.delivery_dashboard, name='delivery_dashboard'),
    path('delivery/<int:order_id>/status/', views_ops.delivery_update_status, name='delivery_update_status'),
    path('ops/orders/<int:order_id>/assign-delivery/', views_ops.parcel_assign_delivery, name='assign_delivery'),

    # Direct Customer Parcel QR Entry, Location Verification, Cart & Checkout
    path('<str:qr_token>/', views_public.parcel_qr_entry, name='qr_entry'),
    path('<str:qr_token>/verify-location/', views_public.parcel_verify_location, name='verify_location'),
    path('<str:qr_token>/cart/', views_public.parcel_cart_api, name='cart_api'),
    path('<str:qr_token>/checkout/', views_public.parcel_checkout, name='checkout'),
]
