"""
Bulk WhatsApp: a gap between messages, and every lead's values checked the
way Meta checks them.

- A campaign can wait N seconds (or a random time in a range) between two
  messages instead of sending as fast as possible.
- A lead with nothing for a {{N}} used to reach Meta with an empty parameter
  and fail with Meta's code. The campaign's "if empty" value fills it; with
  none, the recipient fails with a sentence naming the field.
- Values with new lines or tabs (Meta #132018) are cleaned before sending,
  and what is stored on the lead is exactly what was sent.
"""
from unittest.mock import MagicMock, patch

import pytest
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.authentication.models import Agent
from apps.communications.models import (
    BulkCampaign, CampaignRecipient, WhatsAppConfig, WhatsAppMessage, WhatsAppTemplate,
)
from apps.communications.providers.whatsapp import MetaCloudProvider, WhatsAppError
from apps.communications.serializers import BulkCampaignCreateSerializer
from apps.communications.tasks import (
    message_gap, send_bulk_whatsapp_campaign, send_whatsapp_chunk, send_whatsapp_paced,
)
from apps.communications.views import CampaignAudiencePreviewView
from apps.communications.whatsapp_ready import MissingValue, clean_param, send_values
from apps.leads.models import Lead

pytestmark = pytest.mark.django_db
TEST_SCHEMA = "test_tenant"


def _template(**kw):
    fields = dict(name="offer", body_text="Hi {{1}}, we are now in {{2}}.", status="approved",
                  variable_mapping={"1": "name", "2": "city"})
    fields.update(kw)
    return WhatsAppTemplate.objects.create(**fields)


def _account():
    acct = WhatsAppConfig(label="Sales", provider="meta_cloud", is_active=True,
                          credentials={"access_token": "t", "phone_number_id": "pn-1"})
    acct.save()
    return acct


def _campaign(template, **kw):
    kw.setdefault("status", "running")
    return BulkCampaign.objects.create(name="Diwali", channel="whatsapp",
                                       audience_filters={}, template=template, **kw)


def _provider():
    provider = MagicMock()
    provider.send_template.side_effect = lambda **k: f"wamid.{k['phone']}"
    return provider


# ---- Values ---------------------------------------------------------------

def test_values_are_cleaned_the_way_meta_requires():
    assert clean_param("Need a\n2 BHK\tflat") == "Need a 2 BHK flat"
    assert clean_param("a      b") == "a   b"
    assert clean_param("  x ") == "x"


def test_an_empty_value_uses_the_campaigns_fallback():
    lead = Lead.objects.create(name="Ravi", phone="+919812300001", city="")
    assert send_values(_template(), lead, {"2": "your city"}) == ["Ravi", "your city"]


def test_an_empty_value_without_fallback_names_the_field():
    lead = Lead.objects.create(name="Ravi", phone="+919812300001", city="")
    with pytest.raises(MissingValue, match="city"):
        send_values(_template(), lead)


def test_a_chunk_records_exactly_what_was_sent():
    _account()
    template = _template()
    ok = Lead.objects.create(name="Asha\nRani", phone="+919812300002", city="Pune")
    empty = Lead.objects.create(name="Ravi", phone="+919812300003", city="")
    campaign = _campaign(template)
    ids = [CampaignRecipient.objects.create(campaign=campaign, lead=lead, phone=lead.phone).pk
           for lead in (ok, empty)]
    provider = _provider()
    with patch("apps.communications.tasks._get_whatsapp_provider", return_value=(provider, "meta_cloud")):
        send_whatsapp_chunk.run(TEST_SCHEMA, str(campaign.pk), ids)

    sent = provider.send_template.call_args_list
    assert len(sent) == 1 and sent[0].kwargs["variables"] == ["Asha Rani", "Pune"]
    assert WhatsAppMessage.objects.get().content == "Hi Asha Rani, we are now in Pune."
    failed = CampaignRecipient.objects.get(lead=empty)
    assert failed.status == "failed" and "city" in failed.error_message
    campaign.refresh_from_db()
    assert (campaign.sent_count, campaign.failed_count, campaign.status) == (1, 1, "completed")


def test_a_lead_without_a_phone_fails_with_a_clear_reason():
    _account()
    lead = Lead.objects.create(name="Ravi", phone="+919812300004", city="Pune")
    campaign = _campaign(_template())
    rec = CampaignRecipient.objects.create(campaign=campaign, lead=lead, phone="")
    Lead.objects.filter(pk=lead.pk).update(phone="")
    provider = _provider()
    with patch("apps.communications.tasks._get_whatsapp_provider", return_value=(provider, "meta_cloud")):
        send_whatsapp_chunk.run(TEST_SCHEMA, str(campaign.pk), [rec.pk])
    rec.refresh_from_db()
    assert not provider.send_template.called
    assert "phone" in rec.error_message


def test_meta_is_never_sent_an_empty_recipient():
    provider = MetaCloudProvider({"access_token": "t", "phone_number_id": "p"})
    with patch("apps.communications.providers.whatsapp.requests.post") as post:
        with pytest.raises(WhatsAppError, match="phone number"):
            provider.send_text("", "hi")
    assert not post.called


# ---- Gap between messages -------------------------------------------------

def test_gap_is_fixed_or_random_in_the_range():
    fixed = BulkCampaign(message_gap_min=5, message_gap_max=5)
    ranged = BulkCampaign(message_gap_min=5, message_gap_max=15)
    assert message_gap(fixed) == 5
    assert all(5 <= message_gap(ranged) <= 15 for _ in range(50))
    assert message_gap(BulkCampaign()) == 0


def test_a_campaign_with_a_gap_is_sent_by_one_paced_sender(settings):
    _account()
    template = _template()
    for i in range(3):
        Lead.objects.create(name=f"L{i}", phone=f"+91981230010{i}", city="Pune")
    campaign = _campaign(template, status="running", message_gap_min=10, message_gap_max=10)
    with patch("apps.communications.tasks._check_daily_whatsapp_limit"), \
            patch("apps.communications.tasks.send_whatsapp_paced.apply_async") as paced, \
            patch("apps.communications.tasks.send_whatsapp_chunk.apply_async") as chunk:
        send_bulk_whatsapp_campaign.run(TEST_SCHEMA, str(campaign.pk))
    assert paced.called and not chunk.called
    campaign.refresh_from_db()
    assert paced.call_args.kwargs["args"][2] == campaign.run_token


def test_the_paced_sender_waits_between_messages_and_hands_over():
    _account()
    template = _template()
    campaign = _campaign(template, message_gap_min=20, message_gap_max=20, run_token="tok")
    for i in range(4):
        lead = Lead.objects.create(name=f"L{i}", phone=f"+91981230020{i}", city="Pune")
        CampaignRecipient.objects.create(campaign=campaign, lead=lead, phone=lead.phone)
    provider = _provider()
    clock = [1000.0]
    with patch("apps.communications.tasks._get_whatsapp_provider", return_value=(provider, "meta_cloud")), \
            patch("time.monotonic", side_effect=lambda: clock[0]), \
            patch("time.sleep", side_effect=lambda s: clock.__setitem__(0, clock[0] + s)) as sleep, \
            patch("apps.communications.tasks.send_whatsapp_paced.apply_async") as again:
        send_whatsapp_paced.run(TEST_SCHEMA, str(campaign.pk), "tok")
    # 50-second slice: send, wait 20, send, wait 20, send, then hand over.
    assert provider.send_template.call_count == 3
    assert [c.args[0] for c in sleep.call_args_list] == [20, 20]
    assert again.call_args.kwargs["countdown"] == 20
    campaign.refresh_from_db()
    assert campaign.sent_count == 3 and campaign.status == "running"


def test_an_old_run_stops_when_a_resume_takes_over():
    _account()
    campaign = _campaign(_template(), message_gap_min=5, message_gap_max=5, run_token="new")
    lead = Lead.objects.create(name="L", phone="+919812300301", city="Pune")
    CampaignRecipient.objects.create(campaign=campaign, lead=lead, phone=lead.phone)
    provider = _provider()
    with patch("apps.communications.tasks._get_whatsapp_provider", return_value=(provider, "meta_cloud")):
        send_whatsapp_paced.run(TEST_SCHEMA, str(campaign.pk), "old")
    assert not provider.send_template.called


def test_a_paused_campaign_stops_the_paced_sender():
    _account()
    campaign = _campaign(_template(), status="paused", message_gap_min=5, message_gap_max=5, run_token="t")
    lead = Lead.objects.create(name="L", phone="+919812300401", city="Pune")
    CampaignRecipient.objects.create(campaign=campaign, lead=lead, phone=lead.phone)
    provider = _provider()
    with patch("apps.communications.tasks._get_whatsapp_provider", return_value=(provider, "meta_cloud")):
        send_whatsapp_paced.run(TEST_SCHEMA, str(campaign.pk), "t")
    assert not provider.send_template.called


# ---- Creating the campaign -------------------------------------------------

def _create(**data):
    s = BulkCampaignCreateSerializer(data={"name": "D", "channel": "whatsapp", "audience_filters": {}, **data})
    s.is_valid()
    return s


def test_gap_and_fallbacks_are_saved():
    t = _template()
    s = _create(template=t.pk, message_gap_min=5, message_gap_max=15,
                variable_fallbacks={"2": " your city ", "9": "unused", "1": ""})
    assert not s.errors, s.errors
    c = s.save()
    assert (c.message_gap_min, c.message_gap_max) == (5, 15)
    assert c.variable_fallbacks == {"2": "your city"}


def test_a_max_below_the_min_becomes_a_fixed_gap_and_huge_gaps_are_refused():
    t = _template()
    assert _create(template=t.pk, message_gap_min=30, message_gap_max=0).validated_data["message_gap_max"] == 30
    assert "message_gap_max" in _create(template=t.pk, message_gap_min=0, message_gap_max=99999).errors


def test_templates_bulk_cannot_fill_are_refused_up_front():
    no_file = _template(name="img", header_type="image", header_media_url="")
    url_var = _template(name="btn", buttons=[{"type": "URL", "text": "Track", "url": "https://x.in/{{1}}"}])
    assert "file" in str(_create(template=no_file.pk).errors["template"])
    assert "button" in str(_create(template=url_var.pk).errors["template"])


def test_the_preview_shows_the_message_and_who_would_fail():
    admin = Agent.objects.create_tenant_admin(email="o@x.com", name="O", password="Pw@12345678")
    t = _template()
    Lead.objects.create(name="Asha", phone="+919812300501", city="Pune")
    Lead.objects.create(name="Ravi", phone="+919812300502", city="")
    req = APIRequestFactory().post("/x/", {"audience_filters": {}, "template": t.pk}, format="json")
    req.has_feature = lambda key: True
    force_authenticate(req, user=admin)
    body = CampaignAudiencePreviewView.as_view()(req).data
    assert body["will_fail"] == 1
    assert body["sample"]["text"] in ("Hi Asha, we are now in Pune.",)
    city = next(v for v in body["variables"] if v["number"] == 2)
    assert city["empty"] == 1 and city["label"] == "city"

    req = APIRequestFactory().post("/x/", {"audience_filters": {}, "template": t.pk,
                                           "variable_fallbacks": {"2": "your city"}}, format="json")
    req.has_feature = lambda key: True
    force_authenticate(req, user=admin)
    assert CampaignAudiencePreviewView.as_view()(req).data["will_fail"] == 0
