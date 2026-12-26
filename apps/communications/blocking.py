"""
Blocking a customer number on WhatsApp.

Block → the CRM drops everything that number sends (no message stored, no
lead opened, no notification, no workflow), refuses every send to it, and —
on Meta Cloud API numbers — asks WhatsApp to block it too, so the customer
cannot message that business number at all.

WhatsApp only accepts a block within 24 hours of the customer's last message
to that number. Outside that window Meta's refusal is recorded and the CRM
block still holds. Unblocking reverses both.
"""
from __future__ import annotations

import logging

import requests

from apps.core.utils import normalize_indian_phone

logger = logging.getLogger(__name__)

TIMEOUT = 15


def _normal(phone: str) -> str:
    return normalize_indian_phone(phone or "") or ""


def _digits(phone: str) -> str:
    return "".join(ch for ch in (phone or "") if ch.isdigit())


def is_blocked(phone: str) -> bool:
    """True when this number is blocked. Never raises: a failed lookup lets the message through."""
    from apps.communications.models import WhatsAppBlockedNumber

    normal = _normal(phone)
    if not normal:
        return False
    try:
        return WhatsAppBlockedNumber.objects.filter(phone=normal).exists()
    except Exception:  # noqa: BLE001 — e.g. the public schema, which has no such table
        return False


def blocked_phones(phones) -> set[str]:
    """The subset of `phones` (normalised) that is blocked — one query for a list."""
    from apps.communications.models import WhatsAppBlockedNumber

    normal = {p for p in (_normal(x) for x in phones) if p}
    if not normal:
        return set()
    return set(WhatsAppBlockedNumber.objects.filter(phone__in=normal).values_list("phone", flat=True))


# ---- Meta Cloud API ------------------------------------------

def _meta_accounts():
    from apps.communications.models import WhatsAppConfig

    return [
        a for a in WhatsAppConfig.objects.filter(provider="meta_cloud", is_active=True)
        if (a.credentials or {}).get("access_token") and (a.credentials or {}).get("phone_number_id")
    ]


def _meta_call(method: str, account, wa_id: str) -> str:
    """Ask Meta to block/unblock `wa_id` on one number. Returns "ok" or Meta's error."""
    from apps.communications.providers.whatsapp import MetaCloudProvider

    creds = account.credentials or {}
    url = f"https://graph.facebook.com/{MetaCloudProvider.API_VERSION}/{creds['phone_number_id']}/block_users"
    body = {"messaging_product": "whatsapp", "block_users": [{"user": wa_id}]}
    try:
        resp = requests.request(
            method, url, json=body, timeout=TIMEOUT,
            headers={"Authorization": f"Bearer {creds['access_token']}"},
        )
    except requests.RequestException as exc:
        return f"network error: {exc}"[:300]
    if resp.status_code < 400:
        try:
            data = resp.json()
        except ValueError:
            data = {}
        failed = ((data.get("block_users") or {}).get("failed_users") or [])
        if failed:
            errors = failed[0].get("errors") or [{}]
            return (errors[0].get("message") or "refused")[:300]
        return "ok"
    try:
        err = resp.json().get("error") or {}
        return (err.get("error_user_msg") or err.get("message") or resp.text)[:300]
    except ValueError:
        return f"HTTP {resp.status_code}"


def _meta_all(method: str, wa_id: str) -> dict:
    result = {}
    for account in _meta_accounts():
        try:
            outcome = _meta_call(method, account, wa_id)
        except Exception as exc:  # noqa: BLE001 — Meta's side is best-effort
            outcome = str(exc)[:300]
        result[str(account.pk)] = "ok" if outcome == "ok" else outcome
        if outcome != "ok":
            logger.info("[WA Block] Meta %s on account %s: %s", method, account.pk, outcome)
    return result


# ---- Block / unblock -----------------------------------------

def block(phone: str, *, by=None, reason: str = "", name: str = "", wa_id: str = ""):
    """Block a number. Idempotent: blocking it again refreshes the reason. Returns the row."""
    from apps.communications.models import WhatsAppBlockedNumber

    normal = _normal(phone)
    if not normal:
        raise ValueError("Not a valid phone number.")
    wa = _digits(wa_id) or _digits(normal)
    row, _ = WhatsAppBlockedNumber.objects.update_or_create(
        phone=normal,
        defaults={"wa_id": wa, "reason": reason[:200], "name": name[:200], "blocked_by": by},
    )
    row.meta_result = _meta_all("POST", wa)
    row.save(update_fields=["meta_result", "updated_at"])
    return row


def unblock(phone: str) -> bool:
    """Unblock a number. Returns False when it was not blocked."""
    from apps.communications.models import WhatsAppBlockedNumber

    normal = _normal(phone)
    row = WhatsAppBlockedNumber.objects.filter(phone=normal).first() if normal else None
    if row is None:
        return False
    _meta_all("DELETE", row.wa_id or _digits(normal))
    row.delete()
    return True


def describe(row) -> dict:
    results = row.meta_result or {}
    return {
        "phone": row.phone,
        "name": row.name,
        "reason": row.reason,
        "blocked_by": getattr(row.blocked_by, "name", None),
        "blocked_at": row.created_at.isoformat() if row.created_at else None,
        # Did WhatsApp itself block it on every Meta number? (None: no Meta number.)
        "on_whatsapp": (all(v == "ok" for v in results.values()) if results else None),
        "whatsapp_errors": [v for v in results.values() if v != "ok"],
    }
