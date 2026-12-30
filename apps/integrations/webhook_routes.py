"""
TeleCRM Backend — apps/integrations/webhook_routes.py

One public address for every workspace's website form / generic webhook:

    https://api.<domain>/api/v1/integrations/webhook/<token>/

The workspace's own address (https://<workspace>.<domain>/…) keeps working;
on the public host the token alone says which workspace the lead is for,
through tenants.WebhookTokenRoute.
"""
from __future__ import annotations

import hashlib
import logging

from django.core.cache import cache
from django.db import connection, transaction

logger = logging.getLogger(__name__)

MISS_TTL = 60  # an unknown token is not searched for again for a minute
MAX_SCANS_PER_MINUTE = 30  # random tokens can't make the server search every workspace non-stop


def _current_tenant():
    from apps.tenants.models import Tenant

    schema = connection.schema_name
    if not schema or schema == "public":
        return None
    return Tenant.objects.filter(schema_name=schema).first()


def remember(config) -> None:
    """Record (or move) the route for one LeadSourceConfig of the current workspace."""
    from apps.tenants.models import WebhookTokenRoute

    tenant = _current_tenant()
    if tenant is None or not config.webhook_token:
        return
    cid = str(config.pk)
    WebhookTokenRoute.objects.filter(tenant=tenant, config_id=cid).exclude(token=config.webhook_token).delete()
    WebhookTokenRoute.objects.update_or_create(
        token=config.webhook_token, defaults={"tenant": tenant, "config_id": cid})
    cache.delete(_miss_key(config.webhook_token))


def forget(config) -> None:
    from apps.tenants.models import WebhookTokenRoute

    tenant = _current_tenant()
    if tenant is None:
        return
    WebhookTokenRoute.objects.filter(tenant=tenant, config_id=str(config.pk)).delete()


def _miss_key(token: str) -> str:
    return "webhook_route_miss:" + hashlib.sha256(token.encode()).hexdigest()[:32]


def _find_in_schemas(token: str):
    """(tenant, config_id) holding this token, searching every workspace. Slow path."""
    from apps.tenants.models import Tenant

    with connection.cursor() as cur:
        for tenant in Tenant.objects.exclude(schema_name="public").order_by("pk"):
            table = f"{connection.ops.quote_name(tenant.schema_name)}.integrations_leadsourceconfig"
            try:
                with transaction.atomic():  # a savepoint: one broken schema doesn't stop the search
                    cur.execute(f"SELECT id FROM {table} WHERE webhook_token = %s LIMIT 1", [token])
                    row = cur.fetchone()
            except Exception:  # noqa: BLE001
                continue
            if row:
                return tenant, str(row[0])
    return None, None


def tenant_for_token(token: str):
    """The workspace this token belongs to, or None."""
    from apps.tenants.models import WebhookTokenRoute

    if not token or len(token) > 64:
        return None
    route = WebhookTokenRoute.objects.filter(token=token).select_related("tenant").first()
    if route is not None:
        return route.tenant
    if cache.get(_miss_key(token)):
        return None
    # Every real token is routed when its integration is saved (and the
    # migration routed the old ones), so this search is rare; cap it.
    cache.add("webhook_route_scans", 0, 60)
    try:
        scans = cache.incr("webhook_route_scans")
    except ValueError:
        scans = 1
    if scans > MAX_SCANS_PER_MINUTE:
        logger.warning("[Integrations] webhook route search skipped: too many unknown tokens this minute")
        return None
    tenant, cid = _find_in_schemas(token)
    if tenant is None:
        cache.set(_miss_key(token), 1, MISS_TTL)
        return None
    WebhookTokenRoute.objects.update_or_create(token=token, defaults={"tenant": tenant, "config_id": cid})
    return tenant


def rebuild() -> int:
    """Re-create every route from the workspaces' own integrations. Returns the count."""
    from apps.tenants.models import Tenant, WebhookTokenRoute

    n = 0
    with connection.cursor() as cur:
        for tenant in Tenant.objects.exclude(schema_name="public"):
            table = f"{connection.ops.quote_name(tenant.schema_name)}.integrations_leadsourceconfig"
            try:
                with transaction.atomic():
                    cur.execute(f"SELECT id, webhook_token FROM {table} WHERE webhook_token <> ''")
                    rows = cur.fetchall()
            except Exception:  # noqa: BLE001
                continue
            for cid, token in rows:
                WebhookTokenRoute.objects.update_or_create(
                    token=token, defaults={"tenant": tenant, "config_id": str(cid)})
                n += 1
    return n
