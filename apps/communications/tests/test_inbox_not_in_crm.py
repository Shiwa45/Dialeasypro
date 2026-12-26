"""
WhatsApp messages from people who are not leads, and lead forms from people
who are.

- A message from a new number no longer opens a lead by itself. It is kept,
  listed in the inbox under "Not in CRM", and someone presses "Add as lead".
- A lead that arrives later with that number (a form, an import, typed in)
  takes the chat over.
- A lead form from someone already in the CRM no longer drops their answers
  as a "duplicate": they are added to the lead, and kept as a note.
"""
import json

import pytest
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.authentication.models import Agent
from apps.communications.models import WhatsAppConfig, WhatsAppConversation, WhatsAppMessage
from apps.communications.views import (
    WhatsAppInboxAddLeadView, WhatsAppInboxContactThreadView, WhatsAppInboxContactsView,
    WhatsAppInboxSummaryView,
)
from apps.core.constants import AgentRole, LeadSource
from apps.integrations.tests import meta_whatsapp_payloads as payloads
from apps.integrations.tests.test_meta_whatsapp import APP_SECRET, VERIFY_TOKEN, post_webhook
from apps.integrations.views import MetaLeadAdsWebhookView
from apps.leads.models import Lead, LeadActivity, LeadNote

pytestmark = pytest.mark.django_db
PHONE = "+" + payloads.CUSTOMER_WA_ID


@pytest.fixture(autouse=True)
def _no_enrichment(settings):
    settings.META_CTWA_ENRICH_ATTRIBUTION = False


@pytest.fixture
def number(db):
    conf = WhatsAppConfig.get_solo()
    conf.provider = "meta_cloud"
    conf.is_active = True
    conf.inbound_enabled = True
    conf.credentials = {"access_token": "t", "phone_number_id": payloads.PHONE_NUMBER_ID,
                        "business_account_id": payloads.WABA_ID, "verify_token": VERIFY_TOKEN,
                        "app_secret": APP_SECRET}
    conf.save()
    return conf


@pytest.fixture
def admin():
    return Agent.objects.create_agent(email="ad@x.com", name="Admin", password="Pw@12345678", role=AgentRole.ADMIN)


@pytest.fixture
def agent():
    return Agent.objects.create_agent(email="ag@x.com", name="Asha", password="Pw@12345678")


def _call(view, user, method="get", data=None, **kw):
    factory = APIRequestFactory()
    req = getattr(factory, method)("/x/", data or {}, format="json")
    req.has_feature = lambda key: True  # Outreach on
    force_authenticate(req, user=user)
    resp = view.as_view()(req, **kw)
    resp.render()
    return resp


def test_new_numbers_do_not_open_a_lead_by_default(number):
    assert WhatsAppConfig.get_solo().create_leads_from_inbound is False


def test_a_message_from_a_new_number_waits_in_the_inbox(client, number, admin):
    assert post_webhook(client, payloads.text_message(text="Price of 2BHK?")).status_code == 200
    assert not Lead.objects.exists()
    msg = WhatsAppMessage.objects.get()
    assert msg.lead is None and msg.conversation.lead is None and msg.content == "Price of 2BHK?"

    rows = _call(WhatsAppInboxContactsView, admin).data["results"]
    assert len(rows) == 1 and rows[0]["phone"] == PHONE and rows[0]["unread"] == 1
    summary = _call(WhatsAppInboxSummaryView, admin).data
    assert summary["not_in_crm"] == 1 and summary["not_in_crm_unread"] == 1

    thread = _call(WhatsAppInboxContactThreadView, admin, conversation_id=rows[0]["conversation_id"]).data
    assert [m["content"] for m in thread["messages"]] == ["Price of 2BHK?"]
    assert thread["existing_lead"] is None


def test_add_as_lead_creates_it_and_moves_the_chat(client, number, agent):
    post_webhook(client, payloads.text_message(message_id="wamid.1", text="hi"))
    post_webhook(client, payloads.text_message(message_id="wamid.2", text="need details"))
    conv = WhatsAppConversation.objects.get()

    resp = _call(WhatsAppInboxAddLeadView, agent, "post", {"name": "Ravi Kumar"}, conversation_id=conv.pk)
    assert resp.status_code == 201, resp.data
    lead = Lead.objects.get()
    assert lead.name == "Ravi Kumar" and lead.phone == PHONE and lead.source == LeadSource.WHATSAPP
    assert lead.assigned_to == agent  # an agent who adds someone looks after them
    assert WhatsAppMessage.objects.filter(lead=lead).count() == 2
    assert _call(WhatsAppInboxContactsView, agent).data["results"] == []
    # A second press does not make a second lead.
    again = _call(WhatsAppInboxAddLeadView, agent, "post", {}, conversation_id=conv.pk)
    assert again.data["lead_id"] == lead.pk and Lead.objects.count() == 1


def test_an_agent_cannot_give_the_lead_to_someone_else(client, number, agent, admin):
    post_webhook(client, payloads.text_message())
    conv = WhatsAppConversation.objects.get()
    resp = _call(WhatsAppInboxAddLeadView, agent, "post", {"assigned_to": admin.pk}, conversation_id=conv.pk)
    assert resp.status_code == 403 and not Lead.objects.exists()


def test_a_lead_created_later_takes_the_chat_over(client, number, admin):
    post_webhook(client, payloads.text_message())
    lead = Lead.objects.create(name="From form", phone=PHONE)
    assert WhatsAppMessage.objects.get().lead == lead
    assert WhatsAppConversation.objects.get().lead == lead
    assert _call(WhatsAppInboxContactsView, admin).data["results"] == []


def test_auto_create_can_still_be_switched_on(client, number):
    number.create_leads_from_inbound = True
    number.save()
    post_webhook(client, payloads.text_message())
    assert Lead.objects.filter(phone=PHONE).exists()


# ---- A lead form from someone already in the CRM ----------------------------

def _form(view_source=LeadSource.META_FACEBOOK, **data):
    view = MetaLeadAdsWebhookView()
    view.source = view_source
    lead_data = {"name": "Ravi Kumar", "phone": "9876543210", "email": "ravi@example.com",
                 "city": "Pune", "source_lead_id": "lg-1",
                 "meta": {"full_name": "Ravi Kumar", "budget_range": "50-60 lakh",
                          "form_name": "2BHK Pune", "campaign_name": "Diwali", "ad_id": "9"}}
    lead_data.update(data)
    return view._create_or_update_lead(lead_data, None, duplicate_action="skip")


def test_a_form_from_someone_who_messaged_first_keeps_every_answer(client, number):
    number.create_leads_from_inbound = True
    number.save()
    post_webhook(client, payloads.text_message())  # opened as a WhatsApp lead
    lead = Lead.objects.get()
    assert lead.source == LeadSource.WHATSAPP

    created, same = _form()
    assert not created and same.pk == lead.pk
    lead.refresh_from_db()
    assert lead.name == "Ravi Kumar"          # the typed name replaces the WhatsApp profile name
    assert lead.email == "ravi@example.com" and lead.city == "Pune"
    assert lead.source == LeadSource.META_FACEBOOK and lead.source_lead_id == "lg-1"
    note = LeadNote.objects.get(lead=lead).content
    assert "2BHK Pune" in note and "budget_range: 50-60 lakh" in note and "ad_id" not in note

    # The same submission again (webhook retry, the 5-minute poll): no second note.
    _form()
    assert LeadNote.objects.filter(lead=lead).count() == 1
    assert LeadActivity.objects.filter(lead=lead, meta__form_submission_id="lg-1").count() == 1


def test_a_form_never_overwrites_what_the_team_entered():
    lead = Lead.objects.create(name="Mr. Ravi (VIP)", phone="+919876543210", email="old@x.com",
                               source=LeadSource.MANUAL)
    _form(city="Mumbai")
    lead.refresh_from_db()
    assert lead.name == "Mr. Ravi (VIP)" and lead.email == "old@x.com"
    assert lead.city == "Mumbai" and lead.source == LeadSource.MANUAL
    assert LeadNote.objects.filter(lead=lead).exists()


def test_add_as_lead_into_a_campaign(client, number, admin, agent):
    from apps.leads.models import Campaign

    camp = Campaign.objects.create(name="Diwali Offer", auto_assign=True)
    camp.members.add(agent)
    post_webhook(client, payloads.text_message())
    conv = WhatsAppConversation.objects.get()

    bad = _call(WhatsAppInboxAddLeadView, admin, "post", {"campaign": 999999}, conversation_id=conv.pk)
    assert bad.status_code == 400 and bad.data["error"] == "campaign_not_found" and not Lead.objects.exists()

    resp = _call(WhatsAppInboxAddLeadView, admin, "post", {"campaign": camp.pk}, conversation_id=conv.pk)
    assert resp.status_code == 201, resp.data
    lead = Lead.objects.get()
    assert lead.campaign == camp
    assert lead.assigned_to == agent  # the campaign shares its new leads among its members
