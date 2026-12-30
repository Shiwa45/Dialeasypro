"""
TeleCRM Backend — apps/integrations/signals.py

Browser access to the generic webhook from any website.

A tenant's website form (a static marketing site, a landing page builder)
posts leads straight from the visitor's browser to
/api/v1/integrations/webhook/<token>/. CORS is otherwise limited to the CRM's
own domains, so the browser refused every such submission unless the site's
domain had been added to the server's CORS_ALLOWED_ORIGINS — a server change
for each customer's website.

Allowing any origin on that one path is safe: it is authenticated by the
secret token in its URL alone. It reads no cookies or session and returns no
data, so a page on another site gains nothing it could not do with the token
from any HTTP client. Every other endpoint keeps the strict origin list.
"""
import re

from corsheaders.signals import check_request_enabled
from django.dispatch import receiver

# The generic webhook only. Provider webhooks (Meta, Google, IndiaMART) are
# called server to server and need no browser access.
_WEBSITE_WEBHOOK_PATH = re.compile(r"^/api/v1/integrations/webhook/[^/]+/?$")


@receiver(check_request_enabled)
def allow_website_forms(sender, request, **kwargs):
    return bool(_WEBSITE_WEBHOOK_PATH.match(request.path))


# ---- One public address for website forms ------------------------------
# Keep tenants.WebhookTokenRoute in step with each workspace's integrations,
# so https://api.<domain>/api/v1/integrations/webhook/<token>/ finds the
# right workspace (see apps/integrations/webhook_routes.py).

from django.db.models.signals import post_delete, post_save  # noqa: E402


def _route_saved(sender, instance, **kwargs):
    from apps.integrations import webhook_routes

    try:
        webhook_routes.remember(instance)
    except Exception:  # noqa: BLE001 — the route is rebuilt on first use anyway
        import logging

        logging.getLogger(__name__).warning("[Integrations] webhook route not saved", exc_info=True)


def _route_deleted(sender, instance, **kwargs):
    from apps.integrations import webhook_routes

    try:
        webhook_routes.forget(instance)
    except Exception:  # noqa: BLE001
        pass


def _connect_route_signals():
    from apps.integrations.models import LeadSourceConfig

    post_save.connect(_route_saved, sender=LeadSourceConfig, dispatch_uid="webhook_route_saved")
    post_delete.connect(_route_deleted, sender=LeadSourceConfig, dispatch_uid="webhook_route_deleted")


_connect_route_signals()
