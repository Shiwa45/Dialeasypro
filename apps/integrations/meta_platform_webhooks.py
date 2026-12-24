"""
TeleCRM Backend — apps/integrations/meta_platform_webhooks.py

Keep the platform Meta app's own webhooks pointed at the CRM.

A workspace that brings its own Meta app gets its webhook set up by the CRM
in one click (communications/meta_webhook_setup.py). The platform app — the
one behind "Connect WhatsApp" and "Continue with Facebook" — serves every
workspace through two app-level subscriptions:

  whatsapp_business_account → /api/v1/public/meta/whatsapp/   (messages, receipts,
                              coexistence echoes, history, contact sync)
  page                      → /api/v1/public/meta/leadgen/    (Lead Ads)

Those were left to a one-time management command. When it was never run, a
number connected with "Connect WhatsApp" — above all a WhatsApp Business app
number (coexistence) — sent from the CRM but received nothing: Meta had no
address to deliver its messages to. Lead Ads still arrived, late, through the
5-minute poll.

`ensure_all()` checks both subscriptions with the app token
(app_id|app_secret) and creates or completes them. It is idempotent and
cheap, and runs after every "Connect WhatsApp", when a Page is connected, and
hourly from beat, so a missing or half-filled webhook repairs itself. A
subscription that points somewhere else is reported, never moved, unless
forced (the management command's --force).
"""
import logging

import requests
from django.conf import settings
from django.core.cache import cache

logger = logging.getLogger(__name__)

WHATSAPP_FIELDS = [
    "messages",
    "message_template_status_update",
    "account_update",
    "smb_message_echoes",
    "history",
    "smb_app_state_sync",
]
LEADGEN_FIELDS = ["leadgen"]
CACHE_KEY = "meta-platform-webhooks-ok"
CACHE_SECONDS = 3600
TIMEOUT = 20


def _graph_version() -> str:
    return getattr(settings, "META_GRAPH_API_VERSION", "v25.0")


def _app() -> tuple[str, str]:
    from apps.communications import embedded_signup as es

    return es.app_id(), es.app_secret()


def targets() -> list[dict]:
    """What the platform app should be subscribed to, for the features switched on."""
    from apps.communications import embedded_signup as es
    from apps.integrations import meta_connect

    out = []
    if es.app_id() and es.app_secret():
        out.append({"key": "whatsapp", "object": "whatsapp_business_account",
                    "callback_url": es.webhook_url(), "fields": WHATSAPP_FIELDS})
    if meta_connect.is_configured() and str(settings.META_APP_ID) == es.app_id():
        out.append({"key": "leadgen", "object": "page",
                    "callback_url": meta_connect.webhook_url(), "fields": LEADGEN_FIELDS})
    return out


def _get(url, params):
    return requests.get(url, params=params, timeout=TIMEOUT)


def _post(url, params):
    return requests.post(url, params=params, timeout=TIMEOUT)


def _subscriptions(app_id: str, app_token: str) -> list[dict]:
    url = f"https://graph.facebook.com/{_graph_version()}/{app_id}/subscriptions"
    resp = _get(url, {"access_token": app_token})
    data = resp.json() if resp.content else {}
    if resp.status_code >= 400 or data.get("error"):
        raise RuntimeError(((data.get("error") or {}).get("message")) or f"HTTP {resp.status_code}")
    return data.get("data") or []


def _field_names(sub: dict) -> list[str]:
    return [f.get("name") if isinstance(f, dict) else str(f) for f in sub.get("fields") or []]


def ensure_all(*, force: bool = False, dry_run: bool = False, use_cache: bool = True) -> dict:
    """
    Make the platform app's webhooks point at the CRM with every field it handles.

    Returns {key: {"status": ok|set|elsewhere|error|skipped, "callback_url", "current", "fields", "error"}}.
    """
    want = targets()
    if not want:
        return {}
    if use_cache and not force and not dry_run and cache.get(CACHE_KEY):
        return {t["key"]: {"status": "ok", "callback_url": t["callback_url"], "cached": True} for t in want}

    app_id, secret = _app()
    verify = settings.META_VERIFY_TOKEN or ""
    app_token = f"{app_id}|{secret}"
    result = {}
    try:
        current = {s.get("object"): s for s in _subscriptions(app_id, app_token)}
    except (requests.RequestException, ValueError, RuntimeError) as exc:
        logger.warning("[Meta webhooks] could not read the app's subscriptions: %s", exc)
        return {t["key"]: {"status": "error", "error": str(exc)[:300]} for t in want}

    all_ok = True
    for t in want:
        sub = current.get(t["object"]) or {}
        have_url = sub.get("callback_url") or ""
        have_fields = _field_names(sub)
        entry = {"callback_url": t["callback_url"], "current": have_url, "fields": t["fields"]}
        if have_url == t["callback_url"] and sub.get("active", True) and set(t["fields"]) <= set(have_fields):
            result[t["key"]] = {**entry, "status": "ok"}
            continue
        if have_url and have_url != t["callback_url"] and not force:
            logger.warning("[Meta webhooks] %s webhook points at %s, not %s — left alone",
                           t["object"], have_url, t["callback_url"])
            result[t["key"]] = {**entry, "status": "elsewhere"}
            all_ok = False
            continue
        if not verify:
            result[t["key"]] = {**entry, "status": "error", "error": "META_VERIFY_TOKEN is not set."}
            all_ok = False
            continue
        if dry_run:
            result[t["key"]] = {**entry, "status": "would_set"}
            all_ok = False
            continue
        fields = sorted(set(t["fields"]) | (set(have_fields) if have_url == t["callback_url"] else set()))
        try:
            resp = _post(
                f"https://graph.facebook.com/{_graph_version()}/{app_id}/subscriptions",
                {
                    "object": t["object"], "callback_url": t["callback_url"], "verify_token": verify,
                    "fields": ",".join(fields), "include_values": "true", "access_token": app_token,
                },
            )
            data = resp.json() if resp.content else {}
        except (requests.RequestException, ValueError) as exc:
            data = {"error": {"message": str(exc)}}
        if data.get("success"):
            logger.info("[Meta webhooks] %s webhook set to %s (%s)", t["object"], t["callback_url"], ",".join(fields))
            result[t["key"]] = {**entry, "status": "set", "fields": fields}
        else:
            err = data.get("error") or {}
            msg = err.get("error_user_msg") or err.get("message") or str(data)[:200]
            logger.warning("[Meta webhooks] setting the %s webhook failed: %s", t["object"], msg)
            result[t["key"]] = {**entry, "status": "error", "error": msg[:300]}
            all_ok = False

    if all_ok:
        cache.set(CACHE_KEY, True, CACHE_SECONDS)
    return result


def ensure_quietly() -> dict:
    """ensure_all() for request paths: never raises."""
    try:
        return ensure_all()
    except Exception as exc:  # noqa: BLE001 — receiving set-up must not break a sign-in
        logger.warning("[Meta webhooks] ensure failed: %s", exc, exc_info=True)
        return {}
