"""
TeleCRM Backend — apps/communications/wa_media.py

The "WhatsApp media" add-on: photos, videos, voice notes, documents and
stickers that customers send are saved, so they can be opened in the inbox.

Without it the inbox only knows a message *was* a photo: Meta's webhook
carries a media id, never the file, and that id stops working after about 30
days. With it (super admin → Tenant → "WhatsApp media storage (GB)") each
media message is downloaded once, in the background, into private storage and
served only through an authenticated endpoint.

Storage is metered: the sum of saved files may not pass the tenant's GB.
When it is full, new media is not saved (status "storage_full"); what was
saved stays viewable, and an admin can delete files to make room.

Graph: GET /{media-id} → {url, mime_type, file_size}; GET url with the same
bearer token → the bytes (the url itself lives about five minutes).
"""
import logging
import mimetypes
import os

import requests
from django.core.files.base import ContentFile
from django.db import connection, transaction
from django.db.models import Sum

logger = logging.getLogger(__name__)

GIB = 1024 ** 3
#: Meta's largest media (documents) is 100 MB.
MAX_FILE_BYTES = 100 * 1024 * 1024
TIMEOUT = 30
MEDIA_TYPES = {"image", "video", "audio", "document", "sticker"}


class MediaError(Exception):
    """A download that failed; the message says why (no tokens)."""


# ============================================================
# Plan / quota
# ============================================================

def _tenant():
    from apps.tenants.models import Tenant

    if connection.schema_name in ("", "public"):
        return None
    return Tenant.objects.filter(schema_name=connection.schema_name).first()


def limit_bytes() -> int:
    tenant = _tenant()
    gb = getattr(tenant, "whatsapp_media_storage_gb", None) or 0
    return int(gb) * GIB


def enabled() -> bool:
    return limit_bytes() > 0


def used_bytes() -> int:
    from apps.communications.models import WhatsAppMessage

    total = WhatsAppMessage.objects.filter(media_status=WhatsAppMessage.MEDIA_SAVED).aggregate(
        n=Sum("media_size"))["n"]
    return int(total or 0)


def state() -> dict:
    """What the inbox and settings show: is it bought, and how full."""
    limit = limit_bytes()
    used = used_bytes() if limit else 0
    return {
        "enabled": limit > 0,
        "limit_bytes": limit,
        "used_bytes": used,
        "remaining_bytes": max(limit - used, 0),
        "full": bool(limit) and used >= limit,
    }


# ============================================================
# One message
# ============================================================

def media_meta(msg) -> dict:
    return dict(((msg.metadata or {}).get("media") or {}))


def has_media(msg) -> bool:
    return msg.message_type in MEDIA_TYPES and bool(media_meta(msg).get("media_id"))


def describe(msg) -> dict | None:
    """The media part of a message for the client. None when it has none."""
    meta = media_meta(msg)
    if msg.message_type not in MEDIA_TYPES and not msg.media_file:
        return None
    saved = msg.media_status == msg.MEDIA_SAVED and bool(msg.media_file)
    return {
        "status": msg.media_status or ("" if meta.get("media_id") else "unavailable"),
        "available": saved,
        "mime_type": meta.get("mime_type", ""),
        "filename": meta.get("filename", ""),
        "size": msg.media_size if saved else int(meta.get("file_size") or 0),
        "error": meta.get("error", "") if msg.media_status == msg.MEDIA_FAILED else "",
    }


def _set(msg, status, *, error="", **meta_updates):
    meta = dict(msg.metadata or {})
    media = dict(meta.get("media") or {})
    media.update({k: v for k, v in meta_updates.items() if v not in (None, "")})
    if error:
        media["error"] = error[:300]
    else:
        media.pop("error", None)
    meta["media"] = media
    msg.metadata = meta
    msg.media_status = status
    msg.save(update_fields=["media_status", "metadata", "updated_at"])


def _account_for(msg):
    from apps.communications.models import WhatsAppConfig

    return msg.account or WhatsAppConfig.get_default()


def save_media(msg) -> str:
    """
    Download and keep this message's media if the add-on allows it.
    Returns the media status. Never raises for an ordinary failure.
    """
    from apps.communications.models import WhatsAppMessage
    from apps.integrations.meta_whatsapp import access_token_for, graph_version

    if not has_media(msg):
        return msg.media_status
    if msg.media_status == WhatsAppMessage.MEDIA_SAVED and msg.media_file:
        return msg.media_status
    if not enabled():
        _set(msg, WhatsAppMessage.MEDIA_NOT_ENABLED)
        return msg.media_status

    account = _account_for(msg)
    token = access_token_for(account) if account is not None else ""
    if not token:
        _set(msg, WhatsAppMessage.MEDIA_FAILED, error="No access token for this WhatsApp number.")
        return msg.media_status

    meta = media_meta(msg)
    headers = {"Authorization": f"Bearer {token}"}
    try:
        info = requests.get(f"https://graph.facebook.com/{graph_version(account)}/{meta['media_id']}",
                            headers=headers, timeout=TIMEOUT)
        data = info.json() if info.content else {}
        if info.status_code >= 400 or data.get("error"):
            err = (data.get("error") or {}).get("message") or f"HTTP {info.status_code}"
            raise MediaError(f"Meta no longer has this file ({err}). Media is kept by Meta for about 30 days.")
        url = data.get("url")
        if not url:
            raise MediaError("Meta did not return a download link.")
        mime = data.get("mime_type") or meta.get("mime_type") or "application/octet-stream"
        size_hint = int(data.get("file_size") or 0)

        remaining = limit_bytes() - used_bytes()
        if size_hint and size_hint > remaining:
            _set(msg, WhatsAppMessage.MEDIA_STORAGE_FULL, mime_type=mime, file_size=size_hint)
            return msg.media_status

        cap = min(MAX_FILE_BYTES, max(remaining, 0))
        chunks, got = [], 0
        with requests.get(url, headers=headers, timeout=TIMEOUT, stream=True) as resp:
            if resp.status_code >= 400:
                raise MediaError(f"Download refused by Meta (HTTP {resp.status_code}).")
            for chunk in resp.iter_content(64 * 1024):
                got += len(chunk)
                if got > cap:
                    if got > MAX_FILE_BYTES:
                        raise MediaError("The file is larger than 100 MB.")
                    _set(msg, WhatsAppMessage.MEDIA_STORAGE_FULL, mime_type=mime, file_size=size_hint or got)
                    return msg.media_status
                chunks.append(chunk)
    except MediaError as exc:
        _set(msg, WhatsAppMessage.MEDIA_FAILED, error=str(exc))
        return msg.media_status
    except (requests.RequestException, ValueError) as exc:
        # Network trouble: the task retries; the status says what happened meanwhile.
        _set(msg, WhatsAppMessage.MEDIA_FAILED, error=f"Could not reach Meta ({exc.__class__.__name__}).")
        raise

    body = b"".join(chunks)
    filename = meta.get("filename") or ""
    ext = os.path.splitext(filename)[1] or mimetypes.guess_extension(mime.split(";")[0].strip()) or ".bin"
    msg.media_file.save(f"media{ext}", ContentFile(body), save=False)
    msg.media_size = len(body)
    msg.save(update_fields=["media_file", "media_size", "updated_at"])
    _set(msg, WhatsAppMessage.MEDIA_SAVED, mime_type=mime, file_size=len(body))
    logger.info("[WA media] saved message=%s bytes=%s schema=%s", msg.pk, len(body), connection.schema_name)
    return msg.media_status


def delete_media(msg) -> int:
    """Remove the saved file (to free space). Returns the bytes freed."""
    from apps.communications.models import WhatsAppMessage

    freed = msg.media_size or 0
    if msg.media_file:
        try:
            msg.media_file.delete(save=False)
        except Exception as exc:  # noqa: BLE001 — the row is updated either way
            logger.warning("[WA media] could not delete file for %s: %s", msg.pk, exc)
    msg.media_file = ""
    msg.media_size = 0
    msg.save(update_fields=["media_file", "media_size", "updated_at"])
    _set(msg, WhatsAppMessage.MEDIA_DELETED)
    return freed


def queue_media(msg):
    """After a media message is stored: save its file in the background (add-on only)."""
    from apps.communications.models import WhatsAppMessage

    if not has_media(msg):
        return
    if not enabled():
        WhatsAppMessage.objects.filter(pk=msg.pk, media_status="").update(
            media_status=WhatsAppMessage.MEDIA_NOT_ENABLED)
        return
    from apps.communications.tasks import save_whatsapp_media

    schema, pk = connection.schema_name, str(msg.pk)
    transaction.on_commit(lambda: save_whatsapp_media.apply_async(args=[schema, pk], queue="integrations"))
