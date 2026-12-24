"""
"Connect WhatsApp" — Meta Embedded Signup through the platform's Tech
Provider app, including numbers that stay on the WhatsApp Business app
(coexistence).

Covered: the popup's code is exchanged and the account saved without anyone
copying ids or tokens; a WhatsApp Business app number is not re-registered
but has its contacts and chat history requested; a new Cloud API number is
registered; a number another workspace owns is refused; the platform webhook
routes a delivery to the right workspace; messages sent from the phone and
the phone's history land in the chat; the old "set up receiving" button can
never re-point the shared app's webhook.
"""
import hashlib
import hmac
import json
from unittest.mock import MagicMock, patch

import pytest
from django.db import connection
from django.test import override_settings
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.authentication.models import Agent
from apps.communications import embedded_signup as es
from apps.communications.models import WhatsAppConfig, WhatsAppConversation, WhatsAppMessage
from apps.communications.views import WhatsAppEmbeddedSignupView
from apps.integrations import meta_coexistence
from apps.leads.models import Lead
from apps.tenants.models import Tenant, WhatsAppNumberRoute

pytestmark = pytest.mark.django_db

PLATFORM = dict(META_APP_ID="999", META_APP_SECRET="platform-secret", META_WA_ES_CONFIG_ID="cfg-1",
                META_WA_APP_ID="", META_WA_APP_SECRET="", META_VERIFY_TOKEN="vt", BASE_DOMAIN="example.test")

COEX_NUMBER = {"id": "100000000000001", "display_phone_number": "+91 98765 43210",
               "verified_name": "Srineevee", "is_on_biz_app": True, "platform_type": "CLOUD_API"}
NEW_NUMBER = {"id": "111", "display_phone_number": "+91 98100 00001", "verified_name": "Acme",
              "is_on_biz_app": False}


def _resp(data, status=200):
    r = MagicMock()
    r.status_code = status
    r.json.return_value = data
    return r


class FakeGraph:
    """Answers the Graph calls finish() makes and records them."""

    def __init__(self, numbers, fail=()):
        self.numbers, self.fail, self.calls = numbers, set(fail), []

    def __call__(self, method, url, params=None, json=None, headers=None, timeout=None):
        path = url.split("/v", 1)[1].split("/", 1)[1]
        self.calls.append((method, path, params, json, headers))
        for f in self.fail:
            if f in path:
                return _resp({"error": {"message": f"{f} failed", "code": 100}}, 400)
        if path == "oauth/access_token":
            return _resp({"access_token": "BIZ-TOKEN"})
        if path.endswith("/phone_numbers"):
            return _resp({"data": self.numbers})
        if path.endswith("/smb_app_data"):
            return _resp({"request_id": f"req-{json['sync_type']}"})
        if path.endswith("/message_templates"):
            return _resp({"data": []})
        return _resp({"success": True})

    def paths(self):
        return [p for _, p, *_ in self.calls]


@pytest.fixture
def admin():
    return Agent.objects.create_agent(email="admin@x.com", name="Admin", password="Pw@12345678", role="admin")


def _connect(admin, graph, **data):
    req = APIRequestFactory().post("/x/", data, format="json")
    force_authenticate(req, user=admin)
    req.has_feature = lambda key: True
    with override_settings(**PLATFORM), patch("apps.communications.embedded_signup.requests.request", graph), \
            patch("apps.communications.meta_templates.requests.request", graph):
        return WhatsAppEmbeddedSignupView.as_view()(req)


def test_settings_say_whether_the_button_can_show(admin):
    req = APIRequestFactory().get("/x/")
    force_authenticate(req, user=admin)
    req.has_feature = lambda key: True
    with override_settings(**PLATFORM):
        data = WhatsAppEmbeddedSignupView.as_view()(req).data
    assert data == {"enabled": True, "app_id": "999", "config_id": "cfg-1", "graph_version": data["graph_version"]}
    with override_settings(**{**PLATFORM, "META_WA_ES_CONFIG_ID": ""}):
        data = WhatsAppEmbeddedSignupView.as_view()(req).data
    assert data["enabled"] is False and data["app_id"] == ""


def test_business_app_number_is_connected_without_registering_and_history_requested(admin):
    # The tenant's existing, never-working "Main number" for the same phone.
    old = WhatsAppConfig(label="Main number", provider="meta_cloud", is_active=False,
                         credentials={"access_token": "old", "phone_number_id": COEX_NUMBER["id"],
                                      "app_secret": "client-app-secret"})
    old.save()
    graph = FakeGraph([COEX_NUMBER])
    resp = _connect(admin, graph, code="CODE", waba_id="200000000000002", coexistence=True)
    assert resp.status_code == 200, resp.data
    assert resp.data["coexistence"] is True and resp.data["warnings"] == []

    acct = WhatsAppConfig.objects.get()
    assert acct.pk == old.pk and acct.label == "Main number"
    assert acct.is_active and acct.inbound_enabled and acct.display_phone == "+91 98765 43210"
    creds = acct.credentials
    assert creds["access_token"] == "BIZ-TOKEN" and creds["business_account_id"] == "200000000000002"
    assert creds["connected_via"] == "embedded_signup" and creds["coexistence"] is True
    assert "app_secret" not in creds
    assert creds["coex_sync"]["history"]["request_id"] == "req-history"
    assert creds["coex_sync"]["smb_app_state_sync"]["request_id"] == "req-smb_app_state_sync"

    paths = graph.paths()
    assert "200000000000002/subscribed_apps" in paths
    assert not any(p.endswith("/register") for p in paths), "a business-app number must not be re-registered"
    # The code exchange is the platform app's, with its secret.
    exchange = next(c for c in graph.calls if c[1] == "oauth/access_token")
    assert exchange[2] == {"client_id": "999", "client_secret": "platform-secret", "code": "CODE"}

    route = WhatsAppNumberRoute.objects.get(phone_number_id=COEX_NUMBER["id"])
    assert route.tenant.schema_name == connection.schema_name and route.coexistence

    conn = resp.data["account"]["connection"]
    assert conn["via"] == "embedded_signup" and conn["coexistence"]
    assert conn["sync"]["history"] == "requested" and conn["sync"]["can_retry"] is True
    assert "BIZ-TOKEN" not in json.dumps(resp.data)


def test_new_cloud_number_is_registered_with_a_pin(admin):
    graph = FakeGraph([NEW_NUMBER])
    resp = _connect(admin, graph, code="C", waba_id="222", phone_number_id="111")
    assert resp.status_code == 200, resp.data
    assert resp.data["coexistence"] is False
    reg = next(c for c in graph.calls if c[1] == "111/register")
    pin = reg[3]["pin"]
    assert len(pin) == 6 and pin.isdigit()
    acct = WhatsAppConfig.objects.get()
    assert acct.credentials["two_step_pin"] == pin and acct.label == "Acme"
    assert not any(p.endswith("smb_app_data") for p in graph.paths())


def test_a_failed_step_is_reported_but_the_number_stays_connected(admin):
    graph = FakeGraph([NEW_NUMBER], fail={"register"})
    resp = _connect(admin, graph, code="C", waba_id="222", phone_number_id="111")
    assert resp.status_code == 200
    assert "register failed" in resp.data["warnings"][0]
    assert WhatsAppConfig.objects.get().last_error.startswith("Meta refused registering the number")


def test_bad_code_is_a_readable_error(admin):
    graph = FakeGraph([NEW_NUMBER], fail={"oauth/access_token"})
    resp = _connect(admin, graph, code="C", waba_id="222")
    assert resp.status_code == 400 and "sign-in code" in resp.data["message"]
    assert not WhatsAppConfig.objects.exists()


def test_a_number_owned_by_another_workspace_is_refused(admin):
    other = Tenant(schema_name="other_ws", company_name="Other", primary_contact_name="O",
                   primary_contact_email="o@o.test", primary_contact_phone="+919800000000")
    other.auto_create_schema = False
    here = connection.schema_name
    connection.set_schema_to_public()
    try:
        other.save()
    finally:
        connection.set_schema(here)
    WhatsAppNumberRoute.objects.create(phone_number_id="111", waba_id="222", tenant=other)
    resp = _connect(admin, FakeGraph([NEW_NUMBER]), code="C", waba_id="222", phone_number_id="111")
    assert resp.status_code == 400 and "another workspace" in resp.data["message"]


def test_several_numbers_without_a_choice_is_an_error(admin):
    resp = _connect(admin, FakeGraph([NEW_NUMBER, {**NEW_NUMBER, "id": "112"}]), code="C", waba_id="222")
    assert resp.status_code == 400 and "which number" in resp.data["message"]


def test_old_receive_setup_never_touches_the_shared_app():
    from apps.communications.meta_webhook_setup import connect_receiving

    acct = WhatsAppConfig(label="S", provider="meta_cloud", is_active=True,
                          credentials={"access_token": "t", "phone_number_id": "9", "business_account_id": "8",
                                       "connected_via": "embedded_signup"})
    acct.save()
    with override_settings(**PLATFORM), \
            patch("apps.communications.meta_webhook_setup.requests.request") as req, \
            patch("apps.integrations.meta_platform_webhooks.ensure_all", return_value={"whatsapp": {"status": "ok"}}):
        req.return_value.status_code = 200
        req.return_value.json.return_value = {"success": True}
        result = connect_receiving(acct, "https://t.example/api/v1/integrations/meta/whatsapp/")
    assert result["already_connected"]
    # Only the number's own WhatsApp Business Account is (re)subscribed; the
    # shared app's webhook is never pointed at this workspace.
    urls = [c.args[1] for c in req.call_args_list]
    assert urls and all(u.endswith("/8/subscribed_apps") for u in urls)


# ---- Webhooks: routing, phone echoes, history ------------------------------

def _coex_account():
    acct = WhatsAppConfig(label="Main", provider="meta_cloud", is_active=True,
                          credentials={"access_token": "t", "phone_number_id": "PN", "business_account_id": "WB",
                                       "connected_via": "embedded_signup", "coexistence": True})
    acct.save()
    return acct


def _change(field, value):
    return {"object": "whatsapp_business_account",
            "entry": [{"id": "WB", "changes": [{"field": field, "value": {
                "messaging_product": "whatsapp",
                "metadata": {"display_phone_number": "919876543210", "phone_number_id": "PN"}, **value}}]}]}


def test_message_sent_from_the_phone_shows_in_the_lead_chat():
    acct = _coex_account()
    lead = Lead.objects.create(name="Ravi", phone="+919812300001")
    payload = _change("smb_message_echoes", {"message_echoes": [
        {"from": "919876543210", "to": "919812300001", "id": "wamid.E1", "timestamp": "1765000000",
         "type": "text", "text": {"body": "Sent from my phone"}}]})
    assert meta_coexistence.process(payload, acct)["echoes"] == 1
    assert meta_coexistence.process(payload, acct)["echoes"] == 0  # redelivery
    msg = WhatsAppMessage.objects.get()
    assert (msg.lead, msg.direction, msg.content, msg.status) == (lead, "outbound", "Sent from my phone", "sent")
    assert msg.metadata["origin"] == "whatsapp_business_app" and msg.account == acct
    assert msg.conversation.contact_wa_id == "919812300001"

    edit = _change("smb_message_echoes", {"message_echoes": [
        {"from": "919876543210", "to": "919812300001", "id": "wamid.E2", "timestamp": "1765000100",
         "type": "edit", "edit": {"original_message_id": "wamid.E1",
                                  "message": {"type": "text", "text": {"body": "Edited"}}}}]})
    meta_coexistence.process(edit, acct)
    msg.refresh_from_db()
    assert msg.content == "Edited" and msg.metadata["edited"]


def test_history_is_stored_read_and_threaded():
    acct = _coex_account()
    payload = _change("history", {"history": [{"metadata": {"phase": 0, "chunk_order": 1, "progress": 100},
        "threads": [{"id": "919812300002", "messages": [
            {"from": "919812300002", "id": "wamid.H1", "timestamp": "1764000000", "type": "text",
             "text": {"body": "Hi, price?"}, "history_context": {"status": "READ"}},
            {"from": "919876543210", "to": "919812300002", "id": "wamid.H2", "timestamp": "1764000060",
             "type": "text", "text": {"body": "Rs 500"}, "history_context": {"status": "DELIVERED"}},
            {"from": "919812300002", "id": "wamid.H3", "timestamp": "1764000120", "type": "media_placeholder"},
        ]}]}]})
    assert meta_coexistence.process(payload, acct)["history"] == 3
    rows = list(WhatsAppMessage.objects.order_by("wa_timestamp"))
    assert [(m.direction, m.status) for m in rows] == [
        ("inbound", "received"), ("outbound", "delivered"), ("inbound", "received")]
    assert all(m.lead is None for m in rows), "history never creates leads"
    assert all(m.seen_at for m in rows if m.direction == "inbound"), "old chats are not unread"
    conv = WhatsAppConversation.objects.get()
    assert conv.message_count == 3 and conv.last_message_at == rows[-1].wa_timestamp


def test_history_declined_is_remembered():
    acct = _coex_account()
    meta_coexistence.process(_change("history", {"history": [{"errors": [{"code": 2593109}]}]}), acct)
    acct.refresh_from_db()
    assert acct.credentials["coex_sync"]["history_declined"] is True
    assert es.sync_state(acct)["history"] == "declined"


def test_platform_webhook_routes_by_number_and_checks_the_signature(client):
    from django.test import Client

    own_schema = connection.schema_name
    tenant = Tenant.objects.get(schema_name=own_schema)
    WhatsAppNumberRoute.objects.create(phone_number_id="PN", waba_id="WB", tenant=tenant)
    payload = _change("messages", {"messages": [
        {"from": "919812300009", "id": "wamid.M1", "timestamp": "1765000000", "type": "text",
         "text": {"body": "hello"}}]})
    body = json.dumps(payload).encode()
    sig = "sha256=" + hmac.new(b"platform-secret", body, hashlib.sha256).hexdigest()
    public = Client(HTTP_HOST="unknown-host.example")  # no tenant domain → public urlconf
    # An unlisted host is a DisallowedHost, which django-tenants answers with
    # an empty 404 before the view runs; production lists the platform domain.
    with override_settings(**PLATFORM, ALLOWED_HOSTS=["unknown-host.example"]), \
            patch("apps.integrations.tasks.process_meta_whatsapp_webhook.delay") as queued:
        bad = public.post("/api/v1/public/meta/whatsapp/", body, content_type="application/json",
                          HTTP_X_HUB_SIGNATURE_256="sha256=nope")
        ok = public.post("/api/v1/public/meta/whatsapp/", body, content_type="application/json",
                         HTTP_X_HUB_SIGNATURE_256=sig)
        verify = public.get("/api/v1/public/meta/whatsapp/",
                            {"hub.mode": "subscribe", "hub.verify_token": "vt", "hub.challenge": "42"})
    assert bad.status_code == 401
    assert ok.status_code == 200 and queued.call_count == 1
    schema, log_id = queued.call_args[0]
    assert schema == own_schema
    connection.set_schema(schema)
    from apps.integrations.models import WebhookLog

    assert WebhookLog.objects.get(pk=log_id).payload["entry"][0]["changes"][0]["value"]["messages"][0]["id"] \
        == "wamid.M1"
    assert verify.status_code == 200 and verify.content == b"42"
