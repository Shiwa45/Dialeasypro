"""
A template sent from the CRM that WhatsApp refuses.

The send was queued and the screen said "sent". In the background Meta's
refusal (template not in Meta, no payment method, wrong number of values...)
was retried three times and then dropped: nothing on the lead's thread, no
reason anywhere, and the customer got nothing. Now the send happens at once,
a refusal comes back to the person who pressed Send in plain words, and it is
kept on the thread as a failed message. Only "WhatsApp did not answer" is
retried in the background.
"""
from unittest.mock import MagicMock, patch

import pytest
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.authentication.models import Agent
from apps.communications.meta_errors import explain
from apps.communications.models import WhatsAppConfig, WhatsAppMessage, WhatsAppTemplate
from apps.communications.providers.whatsapp import WhatsAppError, WhatsAppTemporaryError
from apps.communications.tasks import send_single_whatsapp
from apps.communications.views import SendWhatsAppView
from apps.leads.models import Lead

pytestmark = pytest.mark.django_db

PAYMENT = ('MetaCloudProvider HTTP 400: {"error":{"message":"(#131042) Business eligibility payment '
           'issue","type":"OAuthException","code":131042}}')
NO_TEMPLATE = ('MetaCloudProvider HTTP 404: {"error":{"message":"(#132001) Template name does not exist in '
               'the translation","code":132001}}')


@pytest.fixture
def agent():
    return Agent.objects.create_agent(email="a@x.com", name="Asha", password="Pw@12345678")


@pytest.fixture
def lead(agent):
    return Lead.objects.create(name="Ravi", phone="+919812300001", assigned_to=agent)


@pytest.fixture
def number():
    acct = WhatsAppConfig(label="Sales", provider="meta_cloud", is_active=True,
                          credentials={"access_token": "t", "phone_number_id": "pn-1"})
    acct.save()
    return acct


def _template(**kw):
    return WhatsAppTemplate.objects.create(name="offer", body_text="Hi {{1}}", status="approved",
                                           variable_mapping={"1": "name"}, **kw)


def _send(agent, provider, **data):
    req = APIRequestFactory().post("/x/", data, format="json")
    force_authenticate(req, user=agent)
    req.has_feature = lambda key: True
    with patch("apps.communications.tasks._get_whatsapp_provider", return_value=(provider, "meta_cloud")), \
            patch("apps.communications.tasks.send_single_whatsapp.apply_async") as queued:
        resp = SendWhatsAppView.as_view()(req)
    return resp, queued


def test_meta_codes_become_instructions():
    assert "payment method" in explain(PAYMENT)
    assert "Re-sync templates" in explain(NO_TEMPLATE)
    assert "code 131042" in explain(PAYMENT)
    assert explain("something odd") == "something odd"


def test_a_sent_template_is_reported_as_sent(agent, lead, number):
    provider = MagicMock()
    provider.send_template.return_value = "wamid.1"
    resp, queued = _send(agent, provider, lead_id=lead.pk, template_id=_template().pk)
    assert resp.status_code == 200 and resp.data["status"] == "sent", resp.data
    assert WhatsAppMessage.objects.get().status == "sent" and not queued.called


def test_a_refusal_reaches_the_sender_and_the_thread(agent, lead, number):
    provider = MagicMock()
    provider.send_template.side_effect = WhatsAppError(PAYMENT)
    resp, queued = _send(agent, provider, lead_id=lead.pk, template_id=_template().pk)
    assert resp.status_code == 400 and "payment method" in resp.data["message"]
    msg = WhatsAppMessage.objects.get()
    assert msg.status == "failed" and "payment method" in msg.error_message
    assert msg.content == "Hi Ravi"
    assert not queued.called  # a refusal is not retried


def test_whatsapp_not_answering_is_retried_in_the_background(agent, lead, number):
    provider = MagicMock()
    provider.send_template.side_effect = WhatsAppTemporaryError("Network error talking to WhatsApp provider")
    resp, queued = _send(agent, provider, lead_id=lead.pk, template_id=_template().pk)
    assert resp.status_code == 202 and queued.called
    assert not WhatsAppMessage.objects.exists()


def test_a_template_that_cannot_be_filled_is_refused_before_sending(agent, lead, number):
    provider = MagicMock()
    template = _template(header_type="image", header_media_url="")
    resp, _ = _send(agent, provider, lead_id=lead.pk, template_id=template.pk)
    assert resp.status_code == 400 and "header" in resp.data["message"]
    assert not provider.send_template.called


def test_the_background_task_keeps_a_refusal_instead_of_retrying_it(lead, number):
    provider = MagicMock()
    provider.send_template.side_effect = WhatsAppError(NO_TEMPLATE)
    template = _template()
    with patch("apps.communications.tasks._get_whatsapp_provider", return_value=(provider, "meta_cloud")):
        send_single_whatsapp.run("test_tenant", lead.pk, "", template_id=template.pk)
    msg = WhatsAppMessage.objects.get()
    assert msg.status == "failed" and "Re-sync templates" in msg.error_message
    assert provider.send_template.call_count == 1
