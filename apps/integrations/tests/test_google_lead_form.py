"""
Google Ads lead forms post the answers as user_column_data. They used to be
ignored, so a real Google lead had no phone and was never created.
"""
import json

import pytest
from django.test import RequestFactory

from apps.core.constants import LeadSource
from apps.integrations.models import LeadSourceConfig, WebhookLog
from apps.integrations.views import GoogleAdsWebhookView
from apps.leads.models import Lead

pytestmark = pytest.mark.django_db


def _google(lead_id="g-1", is_test=False, extra=None):
    cols = [
        {"column_name": "Full Name", "string_value": "Priya Verma", "column_id": "FULL_NAME"},
        {"column_name": "User Phone", "string_value": "+919812300077", "column_id": "PHONE_NUMBER"},
        {"column_name": "User Email", "string_value": "priya@example.com", "column_id": "EMAIL"},
        {"column_name": "City", "string_value": "Pune", "column_id": "CITY"},
        {"column_name": "Postal Code", "string_value": "411001", "column_id": "POSTAL_CODE"},
        {"column_name": "What is your budget?", "string_value": "5-10 lakh", "column_id": "what_is_your_budget?"},
    ] + (extra or [])
    return {"lead_id": lead_id, "api_version": "1.0", "form_id": 40000000, "campaign_id": 12345,
            "google_key": "gk-1", "is_test": is_test, "gcl_id": "abc", "user_column_data": cols}


def _post(body):
    req = RequestFactory().post("/api/v1/integrations/google/", data=json.dumps(body),
                                content_type="application/json")
    return GoogleAdsWebhookView.as_view()(req)


@pytest.fixture
def config():
    return LeadSourceConfig.objects.create(source=LeadSource.GOOGLE_ADS, is_active=True,
                                           credentials={"google_key": "gk-1"})


def test_a_google_lead_form_submission_becomes_a_lead(config):
    assert _post(_google()).status_code == 200
    lead = Lead.objects.get()
    assert lead.phone == "+919812300077"
    assert lead.name == "Priya Verma"
    assert lead.email == "priya@example.com"
    assert lead.city == "Pune" and lead.pincode == "411001"
    assert lead.source_lead_id == "g-1"
    assert "google_key" not in json.dumps(lead.source_meta or {})
    assert WebhookLog.objects.get().error == ""


def test_a_custom_question_can_be_mapped_by_its_text(config):
    config.options = {"field_mapping": {"What is your budget?": "requirement"}}
    config.save()
    _post(_google())
    assert Lead.objects.get().requirement == "5-10 lakh"


def test_send_test_data_creates_a_marked_test_lead(config):
    _post(_google(is_test=True))
    assert "test lead" in Lead.objects.get().requirement.lower()


def test_google_retries_do_not_duplicate(config):
    _post(_google())
    _post(_google())
    assert Lead.objects.count() == 1
