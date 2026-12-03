"""
TeleCRM Backend — apps/communications/meta_templates.py

Two-way sync of WhatsApp message templates with Meta (WhatsApp Manager), for
numbers connected through the Meta Cloud API.

    pull(account)        Meta → CRM: every template in the number's WhatsApp
                         Business Account (WABA) is created or updated here,
                         with its approval status; templates deleted in Meta
                         are switched off here.
    submit(template)     CRM → Meta: create the template in the WABA (it goes
                         to Meta for review), or edit one that is already
                         there.
    delete_on_meta(t)    Remove it from the WABA too.
    apply_status_update  Meta's `message_template_status_update` webhook:
                         approval / rejection lands without waiting for a sync.

Graph API: GET/POST /{waba-id}/message_templates, POST /{template-id} (edit),
DELETE /{waba-id}/message_templates?name=&hsm_id=.

Other providers (Interakt, AiSensy, WATI, Gupshup) manage templates in their
own consoles; for them nothing here applies and the CRM keeps its manual
"Mark approved" flow.
"""
import logging
import re

import requests
from django.db import transaction
from django.utils import timezone

logger = logging.getLogger(__name__)

TIMEOUT = 20
NAME_RE = re.compile(r"^[a-z0-9_]{1,512}$")

# Meta's status → ours.
STATUS_MAP = {
    "APPROVED": "approved",
    "PENDING": "pending",
    "IN_APPEAL": "pending",
    "PENDING_DELETION": "disabled",
    "REJECTED": "rejected",
    "PAUSED": "paused",
    "DISABLED": "disabled",
    "LIMIT_EXCEEDED": "paused",
    "ARCHIVED": "disabled",
    "DELETED": "disabled",
}
MEDIA_FORMATS = {"IMAGE": "image", "VIDEO": "video", "DOCUMENT": "document"}

# Sample values Meta asks for with a template that has {{n}} variables.
_SAMPLES = {
    "name": "Ravi", "first_name": "Ravi", "phone": "9876543210", "email": "ravi@example.com",
    "city": "Pune", "state": "Maharashtra", "agent_name": "Asha", "company": "Easyian",
}


class TemplateSyncError(Exception):
    """Meta refused, or the account cannot sync. The message is shown to the admin."""


# ============================================================
# Plumbing
# ============================================================

def syncable(account) -> bool:
    return bool(
        account is not None and account.provider == "meta_cloud"
        and account.business_account_id and (account.credentials or {}).get("access_token")
    )


def _require(account):
    if account is None:
        raise TemplateSyncError("Pick the WhatsApp number this template belongs to.")
    if account.provider != "meta_cloud":
        raise TemplateSyncError(
            f"{account.label} sends through {account.get_provider_display()}. Templates sync with Meta "
            "only for numbers connected with the Meta Cloud API — manage this one in the provider's console."
        )
    if not account.business_account_id:
        raise TemplateSyncError(
            f"{account.label} has no WhatsApp Business Account ID. Add it in Settings → WhatsApp, then sync."
        )
    if not (account.credentials or {}).get("access_token"):
        raise TemplateSyncError(f"{account.label} has no access token. Add it in Settings → WhatsApp.")


def _graph(account, method: str, path: str, *, params=None, json=None) -> dict:
    from apps.integrations.meta_whatsapp import graph_version

    url = f"https://graph.facebook.com/{graph_version(account)}/{path.lstrip('/')}"
    headers = {"Authorization": f"Bearer {account.credentials['access_token']}"}
    try:
        resp = requests.request(method, url, params=params, json=json, headers=headers, timeout=TIMEOUT)
    except requests.RequestException as exc:
        raise TemplateSyncError(f"Could not reach Meta: {exc}") from exc
    try:
        data = resp.json()
    except ValueError:
        data = {}
    if resp.status_code >= 400 or (isinstance(data, dict) and data.get("error")):
        err = (data or {}).get("error") or {}
        msg = err.get("error_user_msg") or err.get("message") or f"HTTP {resp.status_code}"
        title = err.get("error_user_title")
        raise TemplateSyncError(f"Meta: {title + ' — ' if title else ''}{msg}")
    return data if isinstance(data, dict) else {}


# ============================================================
# Meta → CRM
# ============================================================

def _fields_from_meta(item: dict) -> dict:
    """Our template fields from one Graph `message_templates` row."""
    header_type, header_text, body, footer, buttons = "none", "", "", "", []
    for comp in item.get("components") or []:
        kind = str(comp.get("type") or "").upper()
        if kind == "HEADER":
            fmt = str(comp.get("format") or "TEXT").upper()
            if fmt == "TEXT":
                header_type, header_text = "text", (comp.get("text") or "")[:60]
            elif fmt in MEDIA_FORMATS:
                header_type = MEDIA_FORMATS[fmt]
        elif kind == "BODY":
            body = comp.get("text") or ""
        elif kind == "FOOTER":
            footer = (comp.get("text") or "")[:60]
        elif kind == "BUTTONS":
            buttons = comp.get("buttons") or []
    meta_status = str(item.get("status") or "").upper()
    category = str(item.get("category") or "MARKETING").lower()
    return {
        "category": category if category in ("marketing", "utility", "authentication") else "marketing",
        "header_type": header_type, "header_text": header_text,
        "body_text": body or "(no body text)", "footer_text": footer, "buttons": buttons,
        "meta_template_id": str(item.get("id") or ""),
        "meta_status": meta_status,
        "status": STATUS_MAP.get(meta_status, "pending"),
        "rejected_reason": str(item.get("rejected_reason") or "")[:300] if meta_status == "REJECTED" else "",
    }


def _list_meta(account) -> list[dict]:
    items, params = [], {
        "fields": "id,name,status,category,language,components,rejected_reason", "limit": 100,
    }
    path = f"{account.business_account_id}/message_templates"
    for _ in range(50):  # 5000 templates is far beyond Meta's per-WABA cap
        data = _graph(account, "GET", path, params=params)
        items.extend(data.get("data") or [])
        after = ((data.get("paging") or {}).get("cursors") or {}).get("after")
        if not after or not (data.get("paging") or {}).get("next"):
            break
        params = {**params, "after": after}
    return items


def _saved_mapping(name: str, language: str, *, exclude_pk=None) -> dict:
    """
    The variable mapping last saved in the CRM for a template of this name and
    language, on any number. A template that comes back from Meta as a new row
    — the number was moved to another WhatsApp Business Account, or the row was
    removed and synced again — used to arrive with every variable unmapped, as
    if the mapping had been wiped by the sync.
    """
    from apps.communications.models import WhatsAppTemplate

    donors = WhatsAppTemplate.objects.filter(name=name, language=language).exclude(variable_mapping={})
    if exclude_pk is not None:
        donors = donors.exclude(pk=exclude_pk)
    donor = donors.order_by("-updated_at").first()
    return dict(donor.variable_mapping) if donor is not None else {}


def pull(account) -> dict:
    """
    Bring the WABA's templates into the CRM. Matching is by Meta's template
    id, then by name + language among the templates of this WhatsApp Business
    Account, so a template first written in the CRM is updated, not duplicated.
    New ones are filed under `account`. Variable mappings set in the CRM are
    kept. Returns counts.
    """
    from apps.communications.models import WhatsAppTemplate

    _require(account)
    items = _list_meta(account)
    group = account.same_business_account()
    now = timezone.now()
    counts = {"created": 0, "updated": 0, "removed": 0, "total": len(items)}
    seen_ids = set()

    for item in items:
        name, language = str(item.get("name") or ""), str(item.get("language") or "en")[:10]
        if not name:
            continue
        fields = _fields_from_meta(item)
        seen_ids.add(fields["meta_template_id"])
        existing = (
            WhatsAppTemplate.objects.filter(meta_template_id=fields["meta_template_id"]).first()
            or WhatsAppTemplate.objects.filter(account__in=group, name=name, language=language).first()
        )
        if existing is None:
            WhatsAppTemplate.objects.create(
                account=account, name=name[:100], language=language, provider="meta_cloud",
                last_synced_at=now, variable_mapping=_saved_mapping(name, language), **fields,
            )
            counts["created"] += 1
            continue
        # The CRM's own fields (variable mapping, media link, active switch)
        # are never taken from Meta; only Meta's fields below are compared.
        changed = {k: v for k, v in fields.items() if getattr(existing, k) != v}
        if not existing.variable_mapping:
            inherited = _saved_mapping(name, language, exclude_pk=existing.pk)
            if inherited:
                changed["variable_mapping"] = inherited
        if not existing.is_active and fields["status"] != "disabled":
            changed["is_active"] = True
        if existing.provider != "meta_cloud":
            changed["provider"] = "meta_cloud"
        for k, v in changed.items():
            setattr(existing, k, v)
        existing.last_synced_at = now
        existing.save(update_fields=[*changed.keys(), "last_synced_at", "updated_at"])
        if changed:
            counts["updated"] += 1

    # Deleted in WhatsApp Manager: switched off here (kept for the record of
    # what was sent with it).
    gone = WhatsAppTemplate.objects.filter(account__in=group, is_active=True).exclude(meta_template_id="") \
        .exclude(meta_template_id__in=seen_ids)
    counts["removed"] = gone.update(is_active=False, status="disabled", meta_status="DELETED", last_synced_at=now)
    return counts


def pull_all(accounts=None) -> dict:
    """Pull for each WhatsApp Business Account once (numbers can share one)."""
    from apps.communications.models import WhatsAppConfig

    accounts = list(accounts) if accounts is not None else list(
        WhatsAppConfig.objects.filter(provider="meta_cloud").order_by("-is_default", "pk")
    )
    done, totals, errors = set(), {"created": 0, "updated": 0, "removed": 0, "total": 0}, []
    for account in accounts:
        if not syncable(account) or account.business_account_id in done:
            continue
        done.add(account.business_account_id)
        try:
            for k, v in pull(account).items():
                totals[k] += v
        except TemplateSyncError as exc:
            errors.append(f"{account.label}: {exc}")
    totals["accounts"] = len(done)
    totals["errors"] = errors
    return totals


# ============================================================
# CRM → Meta
# ============================================================

def _examples(template) -> list[str]:
    from apps.communications.whatsapp_ready import placeholder_numbers

    out = []
    for n in placeholder_numbers(template.body_text):
        field = (template.variable_mapping or {}).get(str(n), "")
        if field.startswith("text:") and field[5:].strip():
            out.append(field[5:].strip()[:60])  # fixed text is its own example
            continue
        out.append(_SAMPLES.get(field.split(":")[-1], f"sample{n}"))
    return out


def components_for(template) -> list[dict]:
    """The Graph `components` for this template's wording."""
    comps = []
    if template.header_type == "text" and template.header_text:
        if "{{" in template.header_text:
            raise TemplateSyncError("A header with a variable can't be sent to Meta from the CRM — keep the header plain text.")
        comps.append({"type": "HEADER", "format": "TEXT", "text": template.header_text})
    elif template.header_type in ("image", "video", "document"):
        raise TemplateSyncError(
            "Templates with an image, video or document header must be created in WhatsApp Manager "
            "(Meta needs the file uploaded there). Create it there, then press Sync with Meta."
        )
    body = {"type": "BODY", "text": template.body_text}
    examples = _examples(template)
    if examples:
        body["example"] = {"body_text": [examples]}
    comps.append(body)
    if template.footer_text:
        comps.append({"type": "FOOTER", "text": template.footer_text})
    if template.buttons:
        comps.append({"type": "BUTTONS", "buttons": template.buttons})
    return comps


def submit(template):
    """
    Send the template to Meta: create it in the WABA (Meta reviews it, usually
    within minutes to a day), or — if it is already there — edit its wording.
    Meta only lets an approved, rejected or paused template be edited, and an
    approved one only once a day.
    """
    _require(template.account)
    if template.category == "authentication":
        raise TemplateSyncError(
            "Authentication (OTP) templates have a fixed layout — create them in WhatsApp Manager, then sync.")
    if not NAME_RE.fullmatch(template.name or ""):
        raise TemplateSyncError(
            "Meta template names use only lowercase letters, numbers and underscores, e.g. welcome_offer_1.")
    account = template.account
    comps = components_for(template)

    if template.meta_template_id:
        _graph(account, "POST", template.meta_template_id,
               json={"category": template.category.upper(), "components": comps})
        data = {"status": "PENDING"}
    else:
        data = _graph(account, "POST", f"{account.business_account_id}/message_templates", json={
            "name": template.name, "language": template.language,
            "category": template.category.upper(), "components": comps,
        })
    meta_status = str(data.get("status") or "PENDING").upper()
    template.meta_template_id = str(data.get("id") or template.meta_template_id)
    template.meta_status = meta_status
    template.status = STATUS_MAP.get(meta_status, "pending")
    template.rejected_reason = ""
    template.provider = "meta_cloud"
    template.last_synced_at = timezone.now()
    template.save(update_fields=[
        "meta_template_id", "meta_status", "status", "rejected_reason", "provider", "last_synced_at", "updated_at",
    ])
    return template


def delete_on_meta(template) -> None:
    if not template.meta_template_id:
        return
    _require(template.account)
    params = {"name": template.name, "hsm_id": template.meta_template_id}
    _graph(template.account, "DELETE", f"{template.account.business_account_id}/message_templates", params=params)


# ============================================================
# Webhook: message_template_status_update
# ============================================================

def apply_status_updates(payload: dict) -> int:
    """
    Apply every `message_template_status_update` in a WhatsApp webhook
    delivery. Returns how many templates changed.
    """
    from apps.communications.models import WhatsAppTemplate

    changed = 0
    if not isinstance(payload, dict):
        return 0
    for entry in payload.get("entry") or []:
        if not isinstance(entry, dict):
            continue
        for change in entry.get("changes") or []:
            if not isinstance(change, dict) or change.get("field") != "message_template_status_update":
                continue
            value = change.get("value") or {}
            event = str(value.get("event") or "").upper()
            tid = str(value.get("message_template_id") or "")
            if not event or not tid:
                continue
            with transaction.atomic():
                tpl = WhatsAppTemplate.objects.select_for_update().filter(meta_template_id=tid).first()
                if tpl is None:
                    tpl = WhatsAppTemplate.objects.select_for_update().filter(
                        name=value.get("message_template_name") or "",
                        language=value.get("message_template_language") or "",
                        account__business_account_id=str(entry.get("id") or ""),
                    ).first()
                if tpl is None:
                    continue
                tpl.meta_template_id = tid
                tpl.meta_status = event
                tpl.status = STATUS_MAP.get(event, tpl.status)
                reason = str(value.get("reason") or "")
                tpl.rejected_reason = reason[:300] if event == "REJECTED" and reason != "NONE" else ""
                tpl.last_synced_at = timezone.now()
                tpl.save(update_fields=[
                    "meta_template_id", "meta_status", "status", "rejected_reason", "last_synced_at", "updated_at",
                ])
                changed += 1
    return changed
