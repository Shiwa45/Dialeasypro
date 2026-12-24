"""TeleCRM Backend — apps/integrations/api_urls.py"""
from django.urls import path
from apps.integrations.views import (
    IndiaMArtWebhookView, MetaLeadAdsWebhookView, MetaWhatsAppWebhookView,
    GoogleAdsWebhookView, GenericWebhookView,
    IntegrationConfigListView, IntegrationConfigDetailView,
    WebhookLogListView, MetaFormFieldsView, MetaSyncLeadsView,
)
from apps.integrations.google_ads_connect_views import (
    GoogleConnectAccountActionView, GoogleConnectAccountView, GoogleConnectFetchView, GoogleConnectFormView,
    GoogleConnectSignOutView, GoogleConnectStartView, GoogleConnectStatusView,
)
from apps.integrations.meta_connect_views import (
    MetaConnectCopyMappingView, MetaConnectFetchView, MetaConnectFormFieldsView, MetaConnectFormView, MetaConnectPageActionView,
    MetaConnectPageView, MetaConnectStartView, MetaConnectStatusView,
)

urlpatterns = [
    # Lead source webhooks (per-tenant, no auth — validated by signature/token)
    path("indiamart/", IndiaMArtWebhookView.as_view(), name="api_indiamart_webhook"),
    # Click-to-WhatsApp (WhatsApp Business Platform) — must precede "meta/".
    path("meta/whatsapp/", MetaWhatsAppWebhookView.as_view(), name="api_meta_whatsapp_webhook"),
    # "Continue with Facebook" (Lead Ads through the platform's Meta app)
    path("meta/connect/", MetaConnectStatusView.as_view(), name="api_meta_connect"),
    path("meta/connect/start/", MetaConnectStartView.as_view(), name="api_meta_connect_start"),
    path("meta/connect/fetch/", MetaConnectFetchView.as_view(), name="api_meta_connect_fetch"),
    path("meta/connect/pages/<str:page_id>/", MetaConnectPageView.as_view(), name="api_meta_connect_page"),
    path("meta/connect/pages/<str:page_id>/<str:action>/", MetaConnectPageActionView.as_view(),
         name="api_meta_connect_page_action"),
    path("meta/connect/forms/<str:form_id>/", MetaConnectFormView.as_view(), name="api_meta_connect_form"),
    path("meta/connect/forms/<str:form_id>/fields/", MetaConnectFormFieldsView.as_view(),
         name="api_meta_connect_form_fields"),
    path("meta/connect/forms/<str:form_id>/copy-mapping/", MetaConnectCopyMappingView.as_view(),
         name="api_meta_connect_form_copy_mapping"),
    path("meta/forms/", MetaFormFieldsView.as_view(), name="api_meta_forms"),
    path("meta/sync/", MetaSyncLeadsView.as_view(), name="api_meta_sync"),
    path("meta/", MetaLeadAdsWebhookView.as_view(), name="api_meta_webhook"),
    # "Connect with Google" (Google Ads lead forms through the platform's OAuth client)
    path("google/connect/", GoogleConnectStatusView.as_view(), name="api_google_connect"),
    path("google/connect/start/", GoogleConnectStartView.as_view(), name="api_google_connect_start"),
    path("google/connect/fetch/", GoogleConnectFetchView.as_view(), name="api_google_connect_fetch"),
    path("google/connect/sign-out/", GoogleConnectSignOutView.as_view(), name="api_google_connect_sign_out"),
    path("google/connect/accounts/<str:customer_id>/", GoogleConnectAccountView.as_view(),
         name="api_google_connect_account"),
    path("google/connect/accounts/<str:customer_id>/<str:action>/", GoogleConnectAccountActionView.as_view(),
         name="api_google_connect_account_action"),
    path("google/connect/forms/<str:asset_id>/", GoogleConnectFormView.as_view(), name="api_google_connect_form"),
    path("google/", GoogleAdsWebhookView.as_view(), name="api_google_webhook"),
    path("webhook/<str:token>/", GenericWebhookView.as_view(), name="api_generic_webhook"),

    # Integration management (authenticated)
    path("configs/", IntegrationConfigListView.as_view(), name="api_integration_configs"),
    path("configs/<int:pk>/", IntegrationConfigDetailView.as_view(), name="api_integration_config_detail"),
    path("logs/", WebhookLogListView.as_view(), name="api_webhook_logs"),
]
