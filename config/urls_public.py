"""
TeleCRM Backend — config/urls_public.py

URL configuration for the PUBLIC schema.
Served on: telecrm.in / admin.telecrm.in

Routes:
  /superadmin/        → Django Admin (Unfold theme) — super admin panel
  /api/v1/public/     → Public API (registration, plan listing, subdomain check)
  /health/            → Health check endpoint
  /webhooks/razorpay/ → Razorpay payment webhooks
"""
from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.urls import include, path
from django.views.generic import RedirectView

from apps.core.views import HealthCheckView
from apps.integrations.google_ads_connect_views import GoogleOAuthCallbackView
from apps.integrations.views import PublicWebhookView
from apps.integrations.meta_connect_views import (
    MetaOAuthCallbackView, MetaPlatformLeadgenWebhookView, MetaPlatformWhatsAppWebhookView,
)
from apps.plans.webhooks import RazorpayWebhookView

admin.site.site_header = "TeleCRM Super Admin"
admin.site.site_title = "TeleCRM"
admin.site.index_title = "Platform Management"

urlpatterns = [
    # ---- Root → redirect to admin -------------------------
    path("", RedirectView.as_view(url=f"/{settings.ADMIN_URL}", permanent=False)),

    # ---- Django Admin (Super Admin Panel with Unfold) ------
    path(settings.ADMIN_URL, admin.site.urls),

    # (superadmin-dashboard/ was removed: its template never existed, so it
    # only ever returned 500. The admin index is the dashboard.)

    # ---- Meta Lead Ads, "Continue with Facebook" ----------
    # One redirect URI and one webhook for every tenant (routed by Page id).
    path("api/v1/public/meta/oauth/callback/", MetaOAuthCallbackView.as_view(), name="meta_oauth_callback"),
    # ---- Google Ads lead forms, "Connect with Google" ----
    path("api/v1/public/google/oauth/callback/", GoogleOAuthCallbackView.as_view(), name="google_oauth_callback"),
    path("api/v1/public/meta/leadgen/", MetaPlatformLeadgenWebhookView.as_view(), name="meta_leadgen_webhook"),
    # "Connect WhatsApp" (Embedded Signup): one WhatsApp webhook for every
    # tenant's number, routed by phone number id.
    path("api/v1/public/meta/whatsapp/", MetaPlatformWhatsAppWebhookView.as_view(),
         name="meta_platform_whatsapp_webhook"),

    # ---- Website forms / generic webhooks -----------------
    # One address for every workspace: the token names the workspace.
    path("api/v1/integrations/webhook/<str:token>/", PublicWebhookView.as_view(), name="public_generic_webhook"),

    # ---- Public API (no auth required) ---------------------
    # Includes: /register/, /check-subdomain/, /plans/
    path("api/v1/public/", include("apps.tenants.urls", namespace="public_api")),

    # ---- Razorpay Webhook ----------------------------------
    path("webhooks/razorpay/", RazorpayWebhookView.as_view(), name="razorpay_webhook"),

    # ---- Health Check --------------------------------------
    path("health/", HealthCheckView.as_view(), name="health_check"),
]

# ---- Development: Serve static/media files -----------------
if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
    urlpatterns += static(settings.STATIC_URL, document_root=settings.STATIC_ROOT)
    try:
        import debug_toolbar
        urlpatterns = [path("__debug__/", include(debug_toolbar.urls))] + urlpatterns
    except ImportError:
        pass
