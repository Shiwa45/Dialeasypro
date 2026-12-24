"""
TeleCRM Backend — apps/communications/embedded_signup.py

"Connect WhatsApp": Meta's Embedded Signup, run by the platform's Tech
Provider app.

The tenant admin clicks the button, Meta's popup opens, they log in with
Facebook, pick (or create) their business and WhatsApp Business Account and
the number. A number already on the WhatsApp Business app can be connected
too and KEEPS working in the app ("coexistence"): the owner confirms it from
the phone with a code or a QR scan. The popup hands the page a one-time code
(valid ~30 seconds) and the ids it created or picked; `finish()` does the rest:

  1. code → business token (GET /oauth/access_token with the app secret)
  2. the number's details (GET /{waba}/phone_numbers)
  3. the tenant's WhatsApp account saved with that token — no copying of ids
     or tokens by hand
  4. POST /{waba}/subscribed_apps — the number's events reach the platform
     app, whose one webhook (/api/v1/public/meta/whatsapp/) routes them to the
     tenant by phone number (tenants.WhatsAppNumberRoute)
  5. a new Cloud API number is registered (POST /{phone}/register with a
     two-step PIN). A WhatsApp Business app number is already registered and
     is NOT; instead its contacts and chat history are requested
     (POST /{phone}/smb_app_data) — Meta allows that only within 24 hours of
     onboarding, so it runs straight away and can be retried from settings.
  6. the WABA's templates are pulled.

Nothing here ever returns or logs a token.
"""
import logging
import re
import secrets

import requests
from django.conf import settings
from django.db import connection
from django.utils import timezone

logger = logging.getLogger(__name__)

TIMEOUT = 20
SYNC_TYPES = ("smb_app_state_sync", "history")
#: How long after onboarding Meta still accepts a contacts / history sync.
SYNC_WINDOW_HOURS = 24


class SignupError(Exception):
    """Something went wrong that the admin can read. Never carries a token."""


# ============================================================
# Settings
# ============================================================

def app_id() -> str:
    return str(settings.META_WA_APP_ID or settings.META_APP_ID or "")


def app_secret() -> str:
    return str(settings.META_WA_APP_SECRET or settings.META_APP_SECRET or "")


def config_id() -> str:
    return str(settings.META_WA_ES_CONFIG_ID or "")


def is_configured() -> bool:
    """Without the app and a signup configuration the button stays hidden."""
    return bool(app_id() and app_secret() and config_id())


def graph_version() -> str:
    return getattr(settings, "META_GRAPH_API_VERSION", "v25.0")


def webhook_url() -> str:
    from apps.core.utils import public_api_base_url

    return f"{public_api_base_url()}/api/v1/public/meta/whatsapp/"


def is_platform_account(account) -> bool:
    """Was this number connected with "Connect WhatsApp" (the platform app)?"""
    creds = account.credentials or {}
    return creds.get("connected_via") == "embedded_signup"


# ============================================================
# Graph
# ============================================================

def _graph(method: str, path: str, *, token: str = "", params=None, json=None, what: str = "") -> dict:
    url = f"https://graph.facebook.com/{graph_version()}/{path.lstrip('/')}"
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    try:
        resp = requests.request(method, url, params=params, json=json, headers=headers, timeout=TIMEOUT)
    except requests.RequestException as exc:
        raise SignupError(f"Could not reach Meta ({exc.__class__.__name__}). Try again.") from exc
    try:
        data = resp.json()
    except ValueError:
        data = {}
    if resp.status_code >= 400 or (isinstance(data, dict) and data.get("error")):
        err = (data or {}).get("error") or {}
        msg = err.get("error_user_msg") or err.get("message") or f"HTTP {resp.status_code}"
        code = err.get("code")
        raise SignupError(f"Meta refused {what or path}: {msg}" + (f" (#{code})" if code else ""))
    return data if isinstance(data, dict) else {}


def exchange_code(code: str) -> str:
    """The popup's one-time code → the business's token for our app."""
    data = _graph("GET", "oauth/access_token", params={
        "client_id": app_id(),
        "client_secret": app_secret(),
        "code": code,
    }, what="the sign-in code")
    token = str(data.get("access_token") or "")
    if not token:
        raise SignupError("Meta did not return an access token. Run Connect WhatsApp again.")
    return token


def list_numbers(waba_id: str, token: str) -> list[dict]:
    data = _graph("GET", f"{waba_id}/phone_numbers", token=token, params={
        "fields": "id,display_phone_number,verified_name,is_on_biz_app,platform_type,"
                  "code_verification_status,status",
        "limit": 100,
    }, what="the WhatsApp Business Account's numbers")
    return [n for n in data.get("data") or [] if isinstance(n, dict) and n.get("id")]


def _digits(value: str) -> str:
    return re.sub(r"\D", "", str(value or ""))


def pick_number(numbers: list[dict], phone_number_id: str = "") -> dict | None:
    """The number the popup named; else the only one; else the business-app one."""
    if phone_number_id:
        return next((n for n in numbers if str(n["id"]) == str(phone_number_id)), None)
    if len(numbers) == 1:
        return numbers[0]
    on_app = [n for n in numbers if n.get("is_on_biz_app")]
    return on_app[0] if len(on_app) == 1 else None


# ============================================================
# Saving the account
# ============================================================

def _unique_label(base: str, exclude_pk=None) -> str:
    from apps.communications.models import WhatsAppConfig

    base = (base or "WhatsApp").strip()[:50] or "WhatsApp"
    label, n = base, 2
    while WhatsAppConfig.objects.filter(label__iexact=label).exclude(pk=exclude_pk).exists():
        label, n = f"{base} {n}"[:60], n + 1
    return label


def find_account(phone_number_id: str, display_phone: str):
    """
    The tenant's account this number should land in, or None for a new one:
    the account already holding this phone number id, else an account never
    connected (inactive) that is empty or shows the same phone number.
    """
    from apps.communications.models import WhatsAppConfig

    existing = WhatsAppConfig.for_phone_number_id(phone_number_id)
    if existing is not None:
        return existing
    digits = _digits(display_phone)[-10:]
    for account in WhatsAppConfig.objects.filter(is_active=False).order_by("-is_default", "pk"):
        creds = account.credentials or {}
        if digits and _digits(account.display_phone)[-10:] == digits:
            return account
        if not any(v for v in creds.values()):
            return account
    return None


def _save_account(*, account, label: str, number: dict, waba_id: str, token: str, coexistence: bool, pin: str):
    from apps.communications.models import WhatsAppConfig

    if account is None:
        account = WhatsAppConfig()
    creds = dict(account.credentials or {}) if account.provider == "meta_cloud" else {}
    creds.update({
        "access_token": token,
        "phone_number_id": str(number["id"]),
        "business_account_id": str(waba_id),
        "app_id": app_id(),
        "connected_via": "embedded_signup",
        "coexistence": bool(coexistence),
        "connected_at": timezone.now().isoformat(),
    })
    # The platform app's secret belongs to the platform, not the tenant: the
    # shared webhook checks signatures with it, so a stale per-number secret
    # (from an earlier manual set-up on another app) is dropped.
    creds.pop("app_secret", None)
    if pin:
        creds["two_step_pin"] = pin
    if coexistence:
        creds["coex_sync"] = {}
    account.credentials = creds
    account.provider = "meta_cloud"
    account.display_phone = str(number.get("display_phone_number") or account.display_phone or "")[:25]
    if not account.pk or not account.label:
        # An existing account keeps the name the team knows it by.
        account.label = _unique_label(label or number.get("verified_name") or "WhatsApp", exclude_pk=account.pk)
    account.is_active = True
    account.inbound_enabled = True
    account.last_error = ""
    account.last_verified_at = timezone.now()
    account.save()
    return account


def _route(number: dict, waba_id: str, coexistence: bool):
    """Point the shared webhook at this tenant for this number."""
    from apps.tenants.models import Tenant, WhatsAppNumberRoute

    tenant = Tenant.objects.get(schema_name=connection.schema_name)
    WhatsAppNumberRoute.objects.update_or_create(
        phone_number_id=str(number["id"]),
        defaults={
            "tenant": tenant,
            "waba_id": str(waba_id),
            "display_phone": str(number.get("display_phone_number") or "")[:25],
            "coexistence": bool(coexistence),
        },
    )


def route_owner(phone_number_id: str):
    """The tenant (schema name) another workspace connected this number to, or None."""
    from apps.tenants.models import WhatsAppNumberRoute

    route = WhatsAppNumberRoute.objects.filter(phone_number_id=str(phone_number_id)).select_related("tenant").first()
    if route is None or route.tenant.schema_name == connection.schema_name:
        return None
    return route.tenant.schema_name


# ============================================================
# Coexistence: contacts and chat history from the WhatsApp Business app
# ============================================================

def start_sync(account) -> dict:
    """
    Ask Meta to send the WhatsApp Business app's contacts and chat history.

    Each sync may run once, within 24 hours of onboarding. A sync already
    accepted is not repeated; one that failed can be retried. History arrives
    later as `history` webhooks (if the owner chose to share it on the phone).
    """
    creds = dict(account.credentials or {})
    state = dict(creds.get("coex_sync") or {})
    token = creds.get("access_token", "")
    pnid = account.phone_number_id
    result = {}
    for sync_type in SYNC_TYPES:
        done = state.get(sync_type) or {}
        if done.get("request_id"):
            result[sync_type] = {"status": "requested", "at": done.get("at")}
            continue
        try:
            data = _graph("POST", f"{pnid}/smb_app_data", token=token, json={
                "messaging_product": "whatsapp", "sync_type": sync_type,
            }, what=f"the {'contacts' if sync_type == 'smb_app_state_sync' else 'chat history'} sync")
            state[sync_type] = {"request_id": str(data.get("request_id") or "accepted"),
                                "at": timezone.now().isoformat()}
            result[sync_type] = {"status": "requested", "at": state[sync_type]["at"]}
        except SignupError as exc:
            state[sync_type] = {"error": str(exc)[:300], "at": timezone.now().isoformat()}
            result[sync_type] = {"status": "failed", "error": str(exc)[:300]}
    creds["coex_sync"] = state
    account.credentials = creds
    account.save(update_fields=["credentials", "updated_at"])
    return result


def sync_state(account) -> dict:
    """What the settings screen shows about the coexistence syncs. No secrets."""
    creds = account.credentials or {}
    state = creds.get("coex_sync") or {}
    connected_at = creds.get("connected_at") or ""
    out = {}
    for sync_type in SYNC_TYPES:
        item = state.get(sync_type) or {}
        if item.get("request_id"):
            out[sync_type] = "requested"
        elif item.get("error"):
            out[sync_type] = "failed"
        else:
            out[sync_type] = "not_started"
    if state.get("history_declined"):
        out["history"] = "declined"
    out["connected_at"] = connected_at
    try:
        from datetime import datetime, timedelta

        started = datetime.fromisoformat(connected_at)
        out["retry_until"] = (started + timedelta(hours=SYNC_WINDOW_HOURS)).isoformat()
        out["can_retry"] = timezone.now() < started + timedelta(hours=SYNC_WINDOW_HOURS)
    except (TypeError, ValueError):
        out["retry_until"], out["can_retry"] = "", False
    return out


# ============================================================
# The whole thing
# ============================================================

def finish(*, code: str, waba_id: str, phone_number_id: str = "", coexistence: bool = False,
           label: str = "", allow_new_account: bool = True) -> dict:
    """
    Complete a "Connect WhatsApp" popup for the current tenant. Returns the
    account and what was done; raises SignupError with a readable message.
    """
    if not is_configured():
        raise SignupError("Connect WhatsApp is not set up on this server yet.")
    code = str(code or "").strip()
    waba_id = str(waba_id or "").strip()
    phone_number_id = str(phone_number_id or "").strip()
    if not code:
        raise SignupError("Meta did not send a sign-in code. Run Connect WhatsApp again.")
    if not waba_id.isdigit() or (phone_number_id and not phone_number_id.isdigit()):
        raise SignupError("Meta did not say which WhatsApp Business Account was chosen. Run Connect WhatsApp again.")

    token = exchange_code(code)
    numbers = list_numbers(waba_id, token)
    number = pick_number(numbers, phone_number_id)
    if number is None:
        if not numbers:
            raise SignupError("That WhatsApp Business Account has no phone number yet.")
        raise SignupError("Meta did not say which number was chosen. Run Connect WhatsApp again and pick one number.")

    owner = route_owner(number["id"])
    if owner:
        raise SignupError(
            f"{number.get('display_phone_number') or 'This number'} is already connected to another "
            "workspace. Disconnect it there first."
        )

    coex = bool(coexistence or number.get("is_on_biz_app"))
    account = find_account(str(number["id"]), str(number.get("display_phone_number") or ""))
    if account is None and not allow_new_account:
        raise SignupError(
            "Your plan includes one WhatsApp number and it is already connected. "
            "Upgrade to add another, or remove the old number first."
        )

    pin = ""
    if not coex:
        pin = (account.credentials or {}).get("two_step_pin", "") if account else ""
        pin = pin or f"{secrets.randbelow(10**6):06d}"

    account = _save_account(account=account, label=label, number=number, waba_id=waba_id,
                            token=token, coexistence=coex, pin=pin)
    _route(number, waba_id, coex)

    steps, warnings = [], []
    # The platform app must have its WhatsApp webhook, or Meta has nowhere to
    # deliver this number's messages: sending works and the inbox stays empty.
    from apps.integrations.meta_platform_webhooks import ensure_quietly

    hook = ensure_quietly().get("whatsapp") or {}
    if hook.get("status") in ("ok", "set"):
        steps.append("webhook")
    elif hook.get("status") == "elsewhere":
        warnings.append(
            "Receiving is not switched on: the app's WhatsApp webhook points at "
            f"{hook.get('current')}. Ask support to move it to the CRM."
        )
    elif hook:
        warnings.append(f"Receiving could not be switched on yet: {hook.get('error') or 'Meta refused'}. "
                        "The CRM retries every hour.")
    try:
        _graph("POST", f"{waba_id}/subscribed_apps", token=token, what="receiving messages")
        steps.append("subscribed")
    except SignupError as exc:
        warnings.append(str(exc))

    sync = {}
    if coex:
        sync = start_sync(account)
        for sync_type, item in sync.items():
            if item.get("status") == "failed":
                warnings.append(item["error"])
    else:
        try:
            _graph("POST", f"{number['id']}/register", token=token, json={
                "messaging_product": "whatsapp", "pin": pin,
            }, what="registering the number")
            steps.append("registered")
        except SignupError as exc:
            # Already registered numbers (or a two-step PIN set before) end
            # here; sending still works for most of them, and the test send
            # on the settings screen tells for sure.
            warnings.append(str(exc))

    try:
        from apps.communications import meta_templates

        counts = meta_templates.pull(account)
        steps.append(f"templates:{counts.get('total', 0)}")
    except Exception as exc:  # noqa: BLE001 — templates can be synced later
        logger.warning("[Connect WhatsApp] template pull failed for account %s: %s", account.pk, exc)

    if warnings:
        account.last_error = warnings[0][:500]
        account.save(update_fields=["last_error", "updated_at"])

    logger.info(
        "[Connect WhatsApp] schema=%s account=%s waba=%s number=%s coexistence=%s steps=%s warnings=%s",
        connection.schema_name, account.pk, waba_id, number["id"], coex, steps, len(warnings),
    )
    return {
        "account": account,
        "coexistence": coex,
        "display_phone": account.display_phone,
        "verified_name": str(number.get("verified_name") or ""),
        "steps": steps,
        "warnings": warnings,
        "sync": sync,
    }


def forget_route(account) -> None:
    """A disconnected number's messages stop coming to this workspace."""
    from apps.tenants.models import WhatsAppNumberRoute

    if not account.phone_number_id or not is_platform_account(account):
        return
    WhatsAppNumberRoute.objects.filter(
        phone_number_id=account.phone_number_id, tenant__schema_name=connection.schema_name,
    ).delete()
