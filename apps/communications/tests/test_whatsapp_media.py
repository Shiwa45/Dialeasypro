"""
The "WhatsApp media" add-on: received photos / videos / voice notes /
documents are saved and can be opened in the inbox.

- Without the add-on the message is kept as before, marked "not_enabled".
- With it, the file is downloaded from Meta (GET /{media-id}, then the URL)
  into private storage, metered against the tenant's GB.
- When storage is full nothing new is saved; old files stay.
- Files are served only to someone who can open the chat; admins can delete
  a file to free space.
"""
from unittest.mock import MagicMock, patch

import pytest
from django.db import connection
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.authentication.models import Agent
from apps.communications import wa_media
from apps.communications.models import WhatsAppConfig, WhatsAppMessage
from apps.communications.views import WhatsAppMediaStorageView, WhatsAppMessageMediaView
from apps.core.constants import AgentRole
from apps.integrations.tests import meta_whatsapp_payloads as payloads
from apps.integrations.tests.test_meta_whatsapp import APP_SECRET, VERIFY_TOKEN, post_webhook
from apps.leads.models import Lead
from apps.tenants.models import Tenant

pytestmark = pytest.mark.django_db
PHONE = "+" + payloads.CUSTOMER_WA_ID
JPEG = b"\xff\xd8\xff\xe0" + b"x" * 2000


@pytest.fixture(autouse=True)
def _setup(settings, tmp_path):
    settings.META_CTWA_ENRICH_ATTRIBUTION = False
    settings.MEDIA_ROOT = str(tmp_path)


@pytest.fixture
def tenant():
    t = Tenant.objects.get(schema_name=connection.schema_name)
    t.whatsapp_media_storage_gb = None
    t.save(update_fields=["whatsapp_media_storage_gb"])
    yield t
    t.whatsapp_media_storage_gb = None
    t.save(update_fields=["whatsapp_media_storage_gb"])


@pytest.fixture
def number(db):
    conf = WhatsAppConfig.get_solo()
    conf.provider = "meta_cloud"
    conf.is_active = True
    conf.inbound_enabled = True
    conf.credentials = {"access_token": "tok", "phone_number_id": payloads.PHONE_NUMBER_ID,
                        "business_account_id": payloads.WABA_ID, "verify_token": VERIFY_TOKEN,
                        "app_secret": APP_SECRET}
    conf.save()
    return conf


@pytest.fixture
def admin():
    return Agent.objects.create_agent(email="ad@x.com", name="Admin", password="Pw@12345678", role=AgentRole.ADMIN)


def _meta(size=len(JPEG), status=200, body=JPEG):
    """requests.get stand-in: the media-info call, then the download."""
    info = MagicMock(status_code=200, content=b"{}")
    info.json.return_value = {"url": "https://lookaside.fbsbx.com/x", "mime_type": "image/jpeg", "file_size": size}
    dl = MagicMock(status_code=status)
    dl.iter_content.return_value = [body[i:i + 700] for i in range(0, len(body), 700)]
    dl.__enter__.return_value = dl
    dl.__exit__.return_value = False
    return [info, dl]


def _image(client, lead=True, mid="wamid.IMG1"):
    if lead:
        Lead.objects.get_or_create(phone=PHONE, defaults={"name": "Ravi"})
    post_webhook(client, payloads.image_message(message_id=mid))
    return WhatsAppMessage.objects.get(provider_message_id=mid)


def _call(view, user, method="get", data=None, **kw):
    req = getattr(APIRequestFactory(), method)("/x/", data or {}, format="json")
    force_authenticate(req, user=user)
    return view.as_view()(req, **kw)


def test_without_the_add_on_media_is_marked_not_enabled(client, number, tenant, admin):
    msg = _image(client)
    assert msg.media_status == WhatsAppMessage.MEDIA_NOT_ENABLED and not msg.media_file
    d = wa_media.describe(msg)
    assert d["status"] == "not_enabled" and d["available"] is False and d["mime_type"] == "image/jpeg"
    assert _call(WhatsAppMediaStorageView, admin).data["enabled"] is False
    resp = _call(WhatsAppMessageMediaView, admin, "post", message_id=msg.pk)
    assert resp.status_code == 402 and resp.data["error"] == "media_not_enabled"


def test_with_the_add_on_the_file_is_saved_and_served(client, number, tenant, admin):
    tenant.whatsapp_media_storage_gb = 1
    tenant.save(update_fields=["whatsapp_media_storage_gb"])
    msg = _image(client)
    with patch("apps.communications.wa_media.requests.get", side_effect=_meta()) as get:
        assert wa_media.save_media(msg) == WhatsAppMessage.MEDIA_SAVED
    assert get.call_args_list[0].kwargs["headers"]["Authorization"] == "Bearer tok"
    msg.refresh_from_db()
    assert msg.media_size == len(JPEG) and msg.media_file.name.startswith("whatsapp_media/")
    assert wa_media.state()["used_bytes"] == len(JPEG)

    resp = _call(WhatsAppMessageMediaView, admin, message_id=msg.pk)
    assert resp.status_code == 200 and resp["Content-Type"] == "image/jpeg"
    assert b"".join(resp.streaming_content) == JPEG

    # Admin frees the space.
    freed = _call(WhatsAppMessageMediaView, admin, "delete", message_id=msg.pk)
    assert freed.status_code == 200 and freed.data["freed_bytes"] == len(JPEG)
    msg.refresh_from_db()
    assert msg.media_status == WhatsAppMessage.MEDIA_DELETED and wa_media.used_bytes() == 0


def test_full_storage_saves_nothing_new(client, number, tenant):
    tenant.whatsapp_media_storage_gb = 1
    tenant.save(update_fields=["whatsapp_media_storage_gb"])
    msg = _image(client)
    with patch("apps.communications.wa_media.limit_bytes", return_value=100), \
            patch("apps.communications.wa_media.requests.get", side_effect=_meta()):
        assert wa_media.save_media(msg) == WhatsAppMessage.MEDIA_STORAGE_FULL
    msg.refresh_from_db()
    assert not msg.media_file and msg.media_size == 0


def test_expired_media_is_reported(client, number, tenant):
    tenant.whatsapp_media_storage_gb = 1
    tenant.save(update_fields=["whatsapp_media_storage_gb"])
    msg = _image(client)
    gone = MagicMock(status_code=400, content=b"{}")
    gone.json.return_value = {"error": {"message": "Unsupported get request", "code": 100}}
    with patch("apps.communications.wa_media.requests.get", return_value=gone):
        assert wa_media.save_media(msg) == WhatsAppMessage.MEDIA_FAILED
    msg.refresh_from_db()
    assert "30 days" in wa_media.describe(msg)["error"]


def test_only_people_who_can_open_the_chat_get_the_file(client, number, tenant, admin):
    tenant.whatsapp_media_storage_gb = 1
    tenant.save(update_fields=["whatsapp_media_storage_gb"])
    other = Agent.objects.create_agent(email="o@x.com", name="Other", password="Pw@12345678")
    msg = _image(client)
    with patch("apps.communications.wa_media.requests.get", side_effect=_meta()):
        wa_media.save_media(msg)
    assert _call(WhatsAppMessageMediaView, other, message_id=msg.pk).status_code == 404
    assert _call(WhatsAppMessageMediaView, other, "delete", message_id=msg.pk).status_code == 403


def test_serializer_carries_media(client, number, tenant):
    from apps.communications.serializers import WhatsAppMessageSerializer

    msg = _image(client)
    data = WhatsAppMessageSerializer(msg).data
    assert data["media"]["status"] == "not_enabled"
    text = WhatsAppMessage.objects.create(direction="inbound", message_type="text", content="hi")
    assert WhatsAppMessageSerializer(text).data["media"] is None
