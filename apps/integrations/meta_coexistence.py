"""
TeleCRM Backend — apps/integrations/meta_coexistence.py

Webhooks only a number on BOTH the WhatsApp Business app and the Cloud API
("coexistence", connected with Connect WhatsApp) receives:

  smb_message_echoes   a message the business sent from the phone (or a linked
                       device). Stored as an outbound message in the chat, so
                       the CRM thread matches the phone. Edits and deletions
                       update the stored copy.
  history              past chats from the phone (up to 180 days), in chunks,
                       sent once after onboarding if the owner chose to share
                       them. Stored as already-read messages: old chats must
                       not light up the inbox as unread.
  smb_app_state_sync   the phone's contact list. Counted only — contacts are
                       not leads.

Customer messages to a coexistence number arrive as ordinary `messages`
webhooks and go through meta_whatsapp.process_message like any other.

Every copy is keyed on Meta's message id, so a redelivered chunk stores
nothing twice. Nothing here triggers workflows, auto-replies or notifications:
these messages were already sent (or read) on the phone.
"""
import logging
from datetime import datetime, timezone as dt_timezone

from django.db.models import F
from django.utils import timezone

from apps.core.utils import normalize_indian_phone

logger = logging.getLogger(__name__)

COEX_FIELDS = {"smb_message_echoes", "history", "smb_app_state_sync"}

HISTORY_STATUS = {
    "READ": "read", "PLAYED": "read", "DELIVERED": "delivered", "SENT": "sent",
    "PENDING": "queued", "ERROR": "failed",
}
HISTORY_DECLINED = 2593109


def _ts(value):
    try:
        return datetime.fromtimestamp(int(value), tz=dt_timezone.utc)
    except (TypeError, ValueError, OSError, OverflowError):
        return None


def _content(message: dict):
    """(message_type, text, media) for one message object, in our terms."""
    from apps.communications.models import WhatsAppMessage
    from apps.integrations.meta_whatsapp import _extract_media, _extract_text

    raw = str(message.get("type") or "text")
    if raw == "media_placeholder":
        return "unsupported", "[Media sent on WhatsApp]", {}
    valid = {k for k, _ in WhatsAppMessage.MESSAGE_TYPES}
    msg_type = raw if raw in valid else "unsupported"
    text = _extract_text(message, raw)
    if not text and msg_type == "unsupported":
        text = f"[{raw}]"
    return msg_type, text, _extract_media(message, raw)


def _conversation(account, *, contact_wa_id: str, phone_number_id: str, display_phone: str,
                  waba_id: str, when, lead):
    from apps.integrations.meta_whatsapp import InboundMessage, _resolve_conversation

    pseudo = InboundMessage(
        message_id="", from_wa_id=contact_wa_id, phone_number_id=phone_number_id,
        display_phone_number=display_phone, waba_id=waba_id, timestamp=when,
    )
    conversation, _ = _resolve_conversation(pseudo, lead, {})
    return conversation


def store_copy(account, *, contact_wa_id: str, phone_number_id: str, display_phone: str, waba_id: str,
               message_id: str, outbound: bool, message: dict, status: str, origin: str):
    """
    Store one message that already happened on the phone. Returns the row, or
    None when it was stored before (or can't be tied to a contact).
    """
    from apps.communications.models import WhatsAppMessage
    from apps.communications.whatsapp_webhooks import lead_for_number
    from apps.core.constants import WhatsAppProvider

    phone = normalize_indian_phone(contact_wa_id)
    if not message_id or not contact_wa_id or not phone:
        return None
    if WhatsAppMessage.objects.filter(provider_message_id=message_id).exists():
        return None

    when = _ts(message.get("timestamp")) or timezone.now()
    lead = lead_for_number(phone)
    conversation = _conversation(account, contact_wa_id=contact_wa_id, phone_number_id=phone_number_id,
                                 display_phone=display_phone, waba_id=waba_id, when=when, lead=lead)
    msg_type, text, media = _content(message)
    metadata = {"origin": origin}
    if media:
        metadata["media"] = media
    if message.get("context"):
        metadata["context"] = message["context"]

    row = WhatsAppMessage.objects.create(
        lead=lead or (conversation.lead if conversation and conversation.lead_id else None),
        conversation=conversation,
        direction="outbound" if outbound else "inbound",
        message_type=msg_type,
        content=text,
        provider=WhatsAppProvider.META_CLOUD,
        provider_message_id=message_id,
        status=status,
        sent_at=when if outbound else None,
        wa_timestamp=when,
        # A message from the phone's past was read there; it is not new.
        seen_at=None if outbound else timezone.now(),
        metadata=metadata,
        account=account,
    )
    if media:
        from apps.communications import wa_media

        wa_media.queue_media(row)
    if conversation is not None:
        update = {"message_count": F("message_count") + 1, "updated_at": timezone.now()}
        if not conversation.last_message_at or when > conversation.last_message_at:
            update["last_message_at"] = when
        if not outbound and (not conversation.last_inbound_at or when > conversation.last_inbound_at):
            update["last_inbound_at"] = when
        if not conversation.first_message_at or when < conversation.first_message_at:
            update["first_message_at"] = when
        type(conversation).objects.filter(pk=conversation.pk).update(**update)
    return row


def _apply_edit(echo: dict) -> bool:
    from apps.communications.models import WhatsAppMessage

    kind = echo.get("type")
    body = echo.get(kind) or {}
    original = str(body.get("original_message_id") or "")
    row = WhatsAppMessage.objects.filter(provider_message_id=original).first() if original else None
    if row is None:
        return False
    meta = dict(row.metadata or {})
    if kind == "revoke":
        meta["revoked"] = True
        row.content = "This message was deleted"
    else:
        _, text, _ = _content(body.get("message") or {})
        meta["edited"] = True
        row.content = text or row.content
    row.metadata = meta
    row.save(update_fields=["content", "metadata", "updated_at"])
    return True


def _mark_history_declined(account):
    creds = dict(account.credentials or {})
    state = dict(creds.get("coex_sync") or {})
    state["history_declined"] = True
    creds["coex_sync"] = state
    account.credentials = creds
    account.save(update_fields=["credentials", "updated_at"])


def process(payload: dict, default_config=None) -> dict:
    """Handle the coexistence fields of one delivery. Never raises per message."""
    from apps.integrations.meta_whatsapp import config_for_number

    summary = {"echoes": 0, "history": 0, "edits": 0, "contacts": 0, "skipped": 0, "errors": 0}
    if not isinstance(payload, dict):
        return summary

    for entry in payload.get("entry") or []:
        if not isinstance(entry, dict):
            continue
        waba_id = str(entry.get("id") or "")
        for change in entry.get("changes") or []:
            if not isinstance(change, dict) or change.get("field") not in COEX_FIELDS:
                continue
            value = change.get("value") or {}
            meta = value.get("metadata") or {}
            pnid = str(meta.get("phone_number_id") or "")
            display = str(meta.get("display_phone_number") or "")
            account = config_for_number(pnid, fallback=default_config)
            if account is None or not account.inbound_enabled:
                summary["skipped"] += 1
                continue
            field = change["field"]

            if field == "smb_app_state_sync":
                summary["contacts"] += len(value.get("state_sync") or [])
                continue

            if field == "smb_message_echoes":
                for echo in value.get("message_echoes") or []:
                    try:
                        if not isinstance(echo, dict):
                            continue
                        if echo.get("type") in ("edit", "revoke"):
                            summary["edits"] += int(_apply_edit(echo))
                            continue
                        row = store_copy(
                            account, contact_wa_id=str(echo.get("to") or ""), phone_number_id=pnid,
                            display_phone=display, waba_id=waba_id, message_id=str(echo.get("id") or ""),
                            outbound=True, message=echo, status="sent", origin="whatsapp_business_app",
                        )
                        summary["echoes"] += int(row is not None)
                    except Exception as exc:  # noqa: BLE001 — one echo must not sink the rest
                        summary["errors"] += 1
                        logger.error("[Coexistence] echo failed: %s", exc, exc_info=True)
                continue

            # history
            for chunk in value.get("history") or []:
                if not isinstance(chunk, dict):
                    continue
                if any((e or {}).get("code") == HISTORY_DECLINED for e in chunk.get("errors") or []):
                    _mark_history_declined(account)
                    continue
                for thread in chunk.get("threads") or []:
                    contact = str((thread or {}).get("id") or "")
                    for message in (thread or {}).get("messages") or []:
                        try:
                            if not isinstance(message, dict):
                                continue
                            outbound = _digits(message.get("from")) != _digits(contact)
                            status = HISTORY_STATUS.get(
                                str((message.get("history_context") or {}).get("status") or "").upper(),
                                "sent",
                            ) if outbound else "received"
                            row = store_copy(
                                account, contact_wa_id=contact, phone_number_id=pnid, display_phone=display,
                                waba_id=waba_id, message_id=str(message.get("id") or ""), outbound=outbound,
                                message=message, status=status, origin="history",
                            )
                            summary["history"] += int(row is not None)
                        except Exception as exc:  # noqa: BLE001
                            summary["errors"] += 1
                            logger.error("[Coexistence] history message failed: %s", exc, exc_info=True)
    if any(summary[k] for k in ("echoes", "history", "edits", "contacts", "errors")):
        logger.info("[Coexistence] %s", summary)
    return summary


def _digits(value) -> str:
    return "".join(ch for ch in str(value or "") if ch.isdigit())
