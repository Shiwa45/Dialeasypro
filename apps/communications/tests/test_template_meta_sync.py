"""
WhatsApp templates sync both ways with Meta (WhatsApp Manager) for numbers on
the Meta Cloud API: templates made in Meta come into the CRM with their
approval status, and templates written in the CRM are submitted to Meta.
The Graph API is faked at `requests.request`.
"""
from unittest.mock import MagicMock, patch

import pytest
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.authentication.models import Agent
from apps.communications import meta_templates
from apps.communications.models import WhatsAppConfig, WhatsAppTemplate
from apps.communications.providers.whatsapp import MetaCloudProvider
from apps.communications.tasks import template_send_options
from apps.communications.views import (
    WhatsAppTemplateDetailView, WhatsAppTemplateListView, WhatsAppTemplateSubmitView, WhatsAppTemplateSyncView,
)
from apps.core.constants import AgentRole

pytestmark = pytest.mark.django_db


class Resp:
    def __init__(self, data, status=200):
        self._d, self.status_code = data, status

    def json(self):
        return self._d


class FakeGraph:
    def __init__(self, routes):
        self.routes, self.calls = routes, []

    def __call__(self, method, url, params=None, json=None, headers=None, timeout=None):
        path = url.split("graph.facebook.com/")[-1].split("/", 1)[-1]
        self.calls.append((method, path, params, json))
        answer = self.routes.get((method, path))
        if answer is None:
            return Resp({"error": {"message": f"unexpected {method} {path}"}}, 400)
        data = answer(params, json) if callable(answer) else answer
        return Resp(data, 400 if "error" in data else 200)


def _account(label="Sales", waba="W1", provider="meta_cloud"):
    acct = WhatsAppConfig(label=label, provider=provider, is_active=True,
                          credentials={"access_token": "tok", "phone_number_id": f"pn-{label}",
                                       "business_account_id": waba})
    acct.save()
    return acct


@pytest.fixture
def admin():
    return Agent.objects.create_agent(email="ad@x.com", name="Admin", password="Pw@12345678", role=AgentRole.ADMIN)


def _req(view, method, user, data=None, query="", **kw):
    request = getattr(APIRequestFactory(), method)(f"/x/{query}", data or {}, format="json")
    force_authenticate(request, user=user)
    request.has_feature = lambda key: True
    return view.as_view()(request, **kw)


META_LIST = {"data": [
    {"id": "111", "name": "welcome_offer", "status": "APPROVED", "category": "MARKETING", "language": "en_US",
     "components": [{"type": "HEADER", "format": "IMAGE"}, {"type": "BODY", "text": "Hi {{1}}, 20% off"},
                    {"type": "FOOTER", "text": "Reply STOP"},
                    {"type": "BUTTONS", "buttons": [{"type": "QUICK_REPLY", "text": "Yes"}]}]},
    {"id": "222", "name": "welcome_offer", "status": "PENDING", "category": "MARKETING", "language": "hi",
     "components": [{"type": "BODY", "text": "नमस्ते {{1}}"}]},
    {"id": "333", "name": "visit_reminder", "status": "REJECTED", "category": "UTILITY", "language": "en",
     "rejected_reason": "INVALID_FORMAT", "components": [{"type": "BODY", "text": "See you"}]},
], "paging": {"cursors": {"after": "x"}}}


def test_sync_brings_meta_templates_in_with_their_status(admin):
    acct = _account()
    graph = FakeGraph({("GET", "W1/message_templates"): META_LIST})
    with patch("apps.communications.meta_templates.requests.request", graph):
        r = _req(WhatsAppTemplateSyncView, "post", admin, {})
    assert r.status_code == 200, r.data
    assert r.data["created"] == 3 and r.data["accounts"] == 1

    en = WhatsAppTemplate.objects.get(name="welcome_offer", language="en_US")
    assert en.status == "approved" and en.meta_template_id == "111" and en.account == acct
    assert en.header_type == "image" and en.footer_text == "Reply STOP" and en.buttons[0]["text"] == "Yes"
    assert WhatsAppTemplate.objects.get(name="welcome_offer", language="hi").status == "pending"
    rej = WhatsAppTemplate.objects.get(name="visit_reminder")
    assert rej.status == "rejected" and rej.rejected_reason == "INVALID_FORMAT" and rej.category == "utility"


def test_a_second_sync_updates_keeps_the_mapping_and_switches_off_deleted_ones(admin):
    acct = _account()
    graph = FakeGraph({("GET", "W1/message_templates"): META_LIST})
    with patch("apps.communications.meta_templates.requests.request", graph):
        meta_templates.pull(acct)
    tpl = WhatsAppTemplate.objects.get(meta_template_id="222")
    tpl.variable_mapping = {"1": "name"}
    tpl.save()

    later = {"data": [dict(META_LIST["data"][1], status="APPROVED")]}
    with patch("apps.communications.meta_templates.requests.request",
               FakeGraph({("GET", "W1/message_templates"): later})):
        counts = meta_templates.pull(acct)
    tpl.refresh_from_db()
    assert tpl.status == "approved" and tpl.variable_mapping == {"1": "name"}
    assert counts["removed"] == 2
    assert not WhatsAppTemplate.objects.get(meta_template_id="111").is_active


def test_a_template_written_in_the_crm_is_matched_not_duplicated():
    acct = _account()
    mine = WhatsAppTemplate.objects.create(account=acct, name="visit_reminder", language="en", body_text="x")
    with patch("apps.communications.meta_templates.requests.request",
               FakeGraph({("GET", "W1/message_templates"): META_LIST})):
        meta_templates.pull(acct)
    mine.refresh_from_db()
    assert mine.meta_template_id == "333" and WhatsAppTemplate.objects.filter(name="visit_reminder").count() == 1


def test_creating_in_the_crm_submits_it_to_meta(admin):
    acct = _account()
    graph = FakeGraph({("POST", "W1/message_templates"): {"id": "999", "status": "PENDING", "category": "MARKETING"}})
    with patch("apps.communications.meta_templates.requests.request", graph):
        r = _req(WhatsAppTemplateListView, "post", admin, {
            "account": acct.pk, "name": "site_visit", "language": "en", "category": "marketing",
            "body_text": "Hi {{1}}, see you in {{2}}", "variable_mapping": {"1": "name", "2": "city"},
            "provider": "meta_cloud", "submit_to_meta": True,
        })
    assert r.status_code == 201, r.data
    tpl = WhatsAppTemplate.objects.get(name="site_visit")
    assert tpl.meta_template_id == "999" and tpl.status == "pending"
    sent = graph.calls[0][3]
    assert sent["name"] == "site_visit" and sent["category"] == "MARKETING"
    assert sent["components"][0]["example"] == {"body_text": [["Ravi", "Pune"]]}


def test_meta_refusing_it_keeps_nothing_and_says_why(admin):
    acct = _account()
    graph = FakeGraph({("POST", "W1/message_templates"): {"error": {
        "message": "Invalid parameter", "error_user_title": "Template name exists",
        "error_user_msg": "Pick another name."}}})
    with patch("apps.communications.meta_templates.requests.request", graph):
        r = _req(WhatsAppTemplateListView, "post", admin, {
            "account": acct.pk, "name": "dupe", "body_text": "Hi", "provider": "meta_cloud", "submit_to_meta": True,
        })
    assert r.status_code == 400 and "Pick another name" in str(r.data), r.data
    assert not WhatsAppTemplate.objects.filter(name="dupe").exists()


def test_meta_names_and_media_headers_are_checked_before_sending():
    acct = _account()
    bad = WhatsAppTemplate.objects.create(account=acct, name="Bad Name", body_text="Hi")
    with pytest.raises(meta_templates.TemplateSyncError, match="lowercase"):
        meta_templates.submit(bad)
    media = WhatsAppTemplate.objects.create(account=acct, name="promo", body_text="Hi", header_type="image")
    with pytest.raises(meta_templates.TemplateSyncError, match="WhatsApp Manager"):
        meta_templates.submit(media)


def test_editing_a_synced_template_edits_it_on_meta(admin):
    acct = _account()
    tpl = WhatsAppTemplate.objects.create(account=acct, name="visit", body_text="Old", meta_template_id="555",
                                          status="approved", provider="meta_cloud")
    graph = FakeGraph({("POST", "555"): {"success": True}})
    with patch("apps.communications.meta_templates.requests.request", graph):
        r = _req(WhatsAppTemplateDetailView, "patch", admin, {"body_text": "New wording", "submit_to_meta": True},
                 pk=tpl.pk)
    assert r.status_code == 200, r.data
    assert graph.calls[0][3]["components"][0]["text"] == "New wording"
    tpl.refresh_from_db()
    assert tpl.status == "pending"


def test_submit_button_and_delete_on_meta(admin):
    acct = _account()
    tpl = WhatsAppTemplate.objects.create(account=acct, name="later", body_text="Hi")
    with patch("apps.communications.meta_templates.requests.request",
               FakeGraph({("POST", "W1/message_templates"): {"id": "777", "status": "PENDING"}})):
        r = _req(WhatsAppTemplateSubmitView, "post", admin, pk=tpl.pk)
    assert r.status_code == 200 and r.data["meta_template_id"] == "777"

    graph = FakeGraph({("DELETE", "W1/message_templates"): {"success": True}})
    with patch("apps.communications.meta_templates.requests.request", graph):
        r = _req(WhatsAppTemplateDetailView, "delete", admin, query="?delete_on_meta=true", pk=tpl.pk)
    assert r.status_code == 204
    assert graph.calls[0][2] == {"name": "later", "hsm_id": "777"}
    tpl.refresh_from_db()
    assert not tpl.is_active and tpl.status == "disabled"


def test_a_number_on_another_provider_is_told_to_use_its_console(admin):
    acct = _account(provider="interakt")
    r = _req(WhatsAppTemplateSyncView, "post", admin, {"account": acct.pk})
    assert r.status_code == 400 and "Meta Cloud API" in r.data["message"]
    assert _req(WhatsAppTemplateSyncView, "post", admin, {}).status_code == 400


def test_only_an_admin_syncs():
    agent = Agent.objects.create_agent(email="ag@x.com", name="Ag", password="Pw@12345678")
    assert _req(WhatsAppTemplateSyncView, "post", agent, {}).status_code == 403


def test_the_status_webhook_approves_a_template():
    from apps.integrations.meta_whatsapp import process_payload

    acct = _account()
    tpl = WhatsAppTemplate.objects.create(account=acct, name="site_visit", body_text="Hi", meta_template_id="999",
                                          status="pending")
    payload = {"object": "whatsapp_business_account", "entry": [{"id": "W1", "changes": [{
        "field": "message_template_status_update",
        "value": {"event": "APPROVED", "message_template_id": 999, "message_template_name": "site_visit",
                  "message_template_language": "en", "reason": "NONE"}}]}]}
    summary = process_payload(payload, acct)
    tpl.refresh_from_db()
    assert summary["templates_updated"] == 1 and tpl.status == "approved" and tpl.meta_status == "APPROVED"


def test_sends_use_the_templates_language_and_media_header():
    tpl = WhatsAppTemplate(name="welcome_offer", language="en_US", body_text="Hi {{1}}",
                           header_type="image", header_media_url="https://cdn.x/p.jpg")
    provider = MetaCloudProvider({"access_token": "t", "phone_number_id": "pn", "language": "en"})
    provider._post = MagicMock(return_value={"messages": [{"id": "wamid.1"}]})
    provider.send_template("+919812300001", tpl.provider_name, ["Ravi"], **template_send_options(tpl))
    sent = provider._post.call_args.kwargs["json"]["template"]
    assert sent["language"] == {"code": "en_US"}
    assert sent["components"][0] == {"type": "header", "parameters": [
        {"type": "image", "image": {"link": "https://cdn.x/p.jpg"}}]}
    assert sent["components"][1]["parameters"] == [{"type": "text", "text": "Ravi"}]


def test_the_same_name_in_two_languages_is_allowed(admin):
    acct = _account()
    WhatsAppTemplate.objects.create(account=acct, name="hello", language="en", body_text="Hi")
    r = _req(WhatsAppTemplateListView, "post", admin, {"account": acct.pk, "name": "hello", "language": "hi",
                                                      "body_text": "नमस्ते"})
    assert r.status_code == 201, r.data
    r = _req(WhatsAppTemplateListView, "post", admin, {"account": acct.pk, "name": "hello", "language": "hi",
                                                      "body_text": "x"})
    assert r.status_code == 400


# ---- Mappings survive the sync; fixed text as a variable ----

def test_a_template_that_comes_back_as_a_new_row_keeps_its_mapping(admin):
    old = _account("Old", waba="W0")
    WhatsAppTemplate.objects.create(account=old, name="welcome_offer", language="en_US", provider="meta_cloud",
                                    body_text="Hi {{1}}, 20% off", status="approved", meta_template_id="999",
                                    variable_mapping={"1": "text:Easyian"})
    # The number moved to another WhatsApp Business Account: Meta now lists
    # the template under a new id, so the sync files a new row.
    new = _account("New", waba="W1")
    with patch("apps.communications.meta_templates.requests.request",
               FakeGraph({("GET", "W1/message_templates"): META_LIST})):
        meta_templates.pull(new)
    fresh = WhatsAppTemplate.objects.get(meta_template_id="111")
    assert fresh.account == new and fresh.variable_mapping == {"1": "text:Easyian"}
    # Another sync changes nothing about it.
    with patch("apps.communications.meta_templates.requests.request",
               FakeGraph({("GET", "W1/message_templates"): META_LIST})):
        meta_templates.pull(new)
    fresh.refresh_from_db()
    assert fresh.variable_mapping == {"1": "text:Easyian"}


def test_fixed_text_can_fill_a_variable(admin):
    from apps.communications.whatsapp_ready import template_values, unmapped_placeholders
    from apps.leads.models import Lead

    acct = _account()
    tpl = WhatsAppTemplate.objects.create(account=acct, name="event_reminder", language="en",
                                          provider="meta_cloud", body_text="Hi {{1}}, see you at {{2}}",
                                          status="approved")
    r = _req(WhatsAppTemplateDetailView, "patch", admin,
             {"variable_mapping": {"1": "first_name", "2": "text:  Hotel Taj, Noida  "}}, pk=tpl.pk)
    assert r.status_code == 200, r.data
    tpl.refresh_from_db()
    assert unmapped_placeholders(tpl) == []
    lead = Lead.objects.create(name="Ravi Kumar", phone="+919800000111")
    assert template_values(tpl, lead) == ["Ravi", "Hotel Taj, Noida"]
    # Empty text is not a mapping.
    r = _req(WhatsAppTemplateDetailView, "patch", admin, {"variable_mapping": {"2": "text:   "}}, pk=tpl.pk)
    assert r.status_code == 400
