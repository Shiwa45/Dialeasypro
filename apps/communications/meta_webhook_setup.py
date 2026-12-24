"""
TeleCRM Backend — apps/communications/meta_webhook_setup.py

Turning on "receive WhatsApp messages" for a Meta Cloud API number, in one
click.

Replies, and every message a customer sends, only reach the CRM through
Meta's webhook. Before this the admin had to find a switch on the
Click-to-WhatsApp ads card (off by default), copy a callback URL and a verify
token into their Meta app's WhatsApp → Configuration page, tick the right
webhook fields and subscribe the WhatsApp Business Account to the app. Almost
nobody finished it, so messages were sent from the CRM but nothing came back,
and the inbox stayed empty.

Here the CRM does the Meta side itself with what it already holds:

  1. GET  /app                         → the Meta app the access token belongs to
  2. POST /{app_id}/subscriptions      → that app's WhatsApp webhook: our callback
     URL, verify token and fields (needs the app secret: app_id|app_secret)
  3. POST /{waba}/subscribed_apps      → the WhatsApp Business Account sends its
     events to that app
  4. inbound switched on for every number of that WhatsApp Business Account

Meta calls the callback URL (GET, hub.challenge) during step 2, so the verify
token and the switch are saved before it.
"""
import logging
import secrets

import requests

logger = logging.getLogger(__name__)

TIMEOUT = 15
#: What the CRM listens to: customer messages and delivery receipts, and
#: template approvals / rejections.
FIELDS = ["messages", "message_template_status_update"]


class WebhookSetupError(Exception):
    """Something the admin can act on. The message is shown to them."""


def _version(account) -> str:
    from apps.integrations.meta_whatsapp import graph_version

    return graph_version(account)


def _call(method, url, *, params=None, headers=None, what=""):
    try:
        resp = requests.request(method, url, params=params, headers=headers, timeout=TIMEOUT)
    except requests.RequestException as exc:
        raise WebhookSetupError(f"Could not reach Meta: {exc}") from exc
    try:
        data = resp.json()
    except ValueError:
        data = {}
    if resp.status_code >= 400 or (isinstance(data, dict) and data.get("error")):
        err = (data or {}).get("error") or {}
        msg = err.get("error_user_msg") or err.get("message") or f"HTTP {resp.status_code}"
        raise WebhookSetupError(f"Meta refused {what}: {msg}")
    return data if isinstance(data, dict) else {}


def _known_secrets(account, app_id: str) -> list[str]:
    """Saved App secrets worth trying for `app_id`, most likely first."""
    from apps.communications.models import WhatsAppConfig

    own = (account.credentials or {}).get("app_secret", "")
    same_app, others = [], []
    for other in WhatsAppConfig.objects.filter(provider="meta_cloud").exclude(pk=account.pk):
        oc = other.credentials or {}
        secret = oc.get("app_secret", "")
        if not secret:
            continue
        (same_app if oc.get("app_id") == app_id else others).append(secret)
    ordered = ([own] if own else []) + same_app + others
    return list(dict.fromkeys(ordered))[:6]


def connect_receiving(account, callback_url: str, *, app_secret: str = "") -> dict:
    """
    Point the number's Meta app webhook at this workspace and subscribe its
    WhatsApp Business Account. Returns what was set up.
    """
    from apps.communications.models import WhatsAppConfig

    if account.provider != "meta_cloud":
        raise WebhookSetupError(
            f"{account.label} sends through {account.get_provider_display()}. Set up replies in that "
            "provider's console with the webhook URL shown for it."
        )
    from apps.communications import embedded_signup

    if embedded_signup.is_platform_account(account):
        # Connected with "Connect WhatsApp": the platform app's one webhook
        # delivers this number's messages. It is never re-pointed at this
        # workspace (every other workspace's messages would go with it); the
        # platform webhook itself is checked and repaired, and the number's
        # WhatsApp Business Account re-subscribed to the app.
        from apps.integrations.meta_platform_webhooks import ensure_all

        hook = ensure_all(use_cache=False).get("whatsapp") or {}
        if hook and hook.get("status") not in ("ok", "set"):
            raise WebhookSetupError(
                "DialSathi's WhatsApp webhook could not be switched on"
                + (f" ({hook.get('error')})" if hook.get("error") else "")
                + ". Please contact support."
            )
        creds = account.credentials or {}
        waba = account.business_account_id or creds.get("business_account_id")
        if creds.get("access_token") and waba:
            _call("POST", f"https://graph.facebook.com/{_version(account)}/{waba}/subscribed_apps",
                  headers={"Authorization": f"Bearer {creds['access_token']}"},
                  what="subscribing the WhatsApp Business Account")
        if not account.inbound_enabled:
            account.inbound_enabled = True
            account.save(update_fields=["inbound_enabled", "updated_at"])
        return {"app_id": embedded_signup.app_id(), "callback_url": embedded_signup.webhook_url(),
                "fields": FIELDS, "other_numbers": 0, "already_connected": True,
                "webhook": hook.get("status", "")}
    creds = dict(account.credentials or {})
    token = creds.get("access_token")
    waba = account.business_account_id or creds.get("business_account_id")
    if not token or not waba:
        raise WebhookSetupError("Save this number's access token and WhatsApp Business Account ID first.")
    if not callback_url.startswith("https://"):
        raise WebhookSetupError("Meta only calls an HTTPS address. Open the CRM over https and try again.")

    given = (app_secret or "").strip()

    version = _version(account)
    base = f"https://graph.facebook.com/{version}"
    bearer = {"Authorization": f"Bearer {token}"}

    # 1. Which Meta app the token was issued by.
    app = _call("GET", f"{base}/app", headers=bearer, what="the access token")
    app_id = str(app.get("id") or "")
    if not app_id:
        raise WebhookSetupError("Meta did not say which app this access token belongs to.")
    if app_id == embedded_signup.app_id():
        raise WebhookSetupError(
            "This access token was made in DialSathi's own Meta app, which serves every workspace. "
            "Connect the number with the Connect WhatsApp button instead."
        )

    # The App secret belongs to the Meta APP, not to the number: every number
    # whose token comes from the same app shares it. So a second number needs
    # no secret of its own — the one already saved for that app is reused
    # (and, for numbers set up before the app id was recorded, each saved
    # secret is tried in turn; Meta accepts only the right one).
    candidates = [given] if given else _known_secrets(account, app_id)
    if not candidates:
        raise WebhookSetupError(
            "Paste your Meta app's App secret (Meta app → App settings → Basic → App secret → Show). "
            "Meta signs every message with it, and the CRM needs it to accept them."
        )

    # Save the verify token first: Meta checks the callback with it while
    # subscribing. The app secret is saved only once Meta has accepted it —
    # a wrong one used to stay saved, and the screen then hid the field to
    # replace it.
    verify_token = creds.get("verify_token") or secrets.token_urlsafe(24)
    creds["verify_token"] = verify_token
    account.credentials = creds
    account.inbound_enabled = True
    account.save(update_fields=["credentials", "inbound_enabled", "updated_at"])

    # 2. The app's WhatsApp webhook.
    app_secret = None
    for candidate in candidates:
        try:
            _call("POST", f"{base}/{app_id}/subscriptions", params={
                "object": "whatsapp_business_account",
                "callback_url": callback_url,
                "verify_token": verify_token,
                "fields": ",".join(FIELDS),
                "include_values": "true",
                "access_token": f"{app_id}|{candidate}",
            }, what="the webhook")
        except WebhookSetupError as exc:
            if "access token" in str(exc).lower() or "oauth" in str(exc).lower():
                continue  # not this app's secret
            raise
        app_secret = candidate
        break
    if app_secret is None:
        raise WebhookSetupError(
            "Meta did not accept the App secret. It must be the secret of the same Meta app "
            f"(ID {app_id}) the access token was created in."
            + ("" if given else " Paste that app's secret here.")
        )

    creds["app_secret"] = app_secret
    creds["app_id"] = app_id
    account.credentials = creds
    account.save(update_fields=["credentials", "updated_at"])

    # 3. The WhatsApp Business Account sends its events to that app.
    _call("POST", f"{base}/{waba}/subscribed_apps", headers=bearer, what="subscribing the WhatsApp Business Account")

    # 4. Every number of this WhatsApp Business Account shares the webhook.
    siblings = 0
    for other in WhatsAppConfig.objects.filter(provider="meta_cloud").exclude(pk=account.pk):
        if other.business_account_id != waba:
            continue
        oc = dict(other.credentials or {})
        oc.setdefault("app_secret", app_secret)
        oc.setdefault("app_id", app_id)
        oc.setdefault("verify_token", verify_token)
        other.credentials = oc
        other.inbound_enabled = True
        other.save(update_fields=["credentials", "inbound_enabled", "updated_at"])
        siblings += 1

    logger.info("[WA webhook] Receiving set up | account=%s app=%s waba=%s", account.pk, app_id, waba)
    return {"app_id": app_id, "callback_url": callback_url, "fields": FIELDS, "other_numbers": siblings}
