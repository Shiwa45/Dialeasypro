"""
Deleting every lead that matches the list's filters (all pages), and deleting
a batch together with its leads.
"""
import pytest
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.authentication.models import Agent
from apps.core.constants import AgentRole
from apps.leads.models import Lead, LeadBatch
from apps.leads.views import LeadBatchDetailView, LeadMatchingIdsView

pytestmark = pytest.mark.django_db


@pytest.fixture
def admin():
    return Agent.objects.create_tenant_admin(email="adm@d.l", name="Adm", password="Pw@12345678")


def _req(method, user, path="/x/", data=None):
    req = getattr(APIRequestFactory(), method)(path, data or {}, format="json")
    req.has_feature = lambda key: True
    force_authenticate(req, user=user)
    return req


def test_ids_of_every_matching_lead_across_pages(admin):
    for i in range(30):
        Lead.objects.create(name=f"L{i}", phone=f"+9198123{i:05d}", status="new" if i % 3 else "attempted")
    Lead.objects.create(name="Gone", phone="+919812399999", status="new", is_deleted=True)
    resp = LeadMatchingIdsView.as_view()(_req("get", admin, "/x/?status=new"))
    assert resp.status_code == 200
    assert resp.data["count"] == 20 and len(resp.data["ids"]) == 20 and not resp.data["truncated"]
    assert set(resp.data["ids"]) == set(Lead.objects.filter(status="new", is_deleted=False).values_list("pk", flat=True))


def test_agents_cannot_list_ids():
    agent = Agent.objects.create_agent(email="ag@d.l", name="Ag", password="Pw@12345678", role=AgentRole.AGENT)
    assert LeadMatchingIdsView.as_view()(_req("get", agent)).status_code == 403


def test_deleting_a_batch_keeps_its_leads_by_default(admin):
    batch = LeadBatch.objects.create(name="Diwali")
    lead = Lead.objects.create(name="A", phone="+919812300011", batch=batch)
    resp = LeadBatchDetailView.as_view()(_req("delete", admin), pk=batch.pk)
    assert resp.status_code == 204
    lead.refresh_from_db()
    assert not lead.is_deleted and lead.batch_id is None
    assert not LeadBatch.objects.filter(pk=batch.pk).exists()


def test_deleting_a_batch_with_its_leads(admin):
    batch = LeadBatch.objects.create(name="Diwali")
    kept = Lead.objects.create(name="Other", phone="+919812300012")
    leads = [Lead.objects.create(name=f"B{i}", phone=f"+91981230002{i}", batch=batch) for i in range(3)]
    resp = LeadBatchDetailView.as_view()(_req("delete", admin, "/x/?delete_leads=1"), pk=batch.pk)
    assert resp.status_code == 200 and resp.data["leads_deleted"] == 3
    assert all(Lead.objects.get(pk=lead.pk).is_deleted for lead in leads)
    assert not Lead.objects.get(pk=kept.pk).is_deleted
    assert not LeadBatch.objects.filter(pk=batch.pk).exists()


def test_source_counts_cover_only_the_callers_leads():
    from apps.leads.views import LeadSourceCountsView

    agent = Agent.objects.create_agent(email="ag2@d.l", name="Ag2", password="Pw@12345678", role=AgentRole.AGENT)
    Lead.objects.create(name="A", phone="+919812300101", source="website", assigned_to=agent)
    Lead.objects.create(name="B", phone="+919812300102", source="website", assigned_to=agent)
    Lead.objects.create(name="C", phone="+919812300103", source="indiamart", assigned_to=agent)
    Lead.objects.create(name="D", phone="+919812300104", source="google_ads")  # not theirs
    resp = LeadSourceCountsView.as_view()(_req("get", agent))
    assert resp.status_code == 200
    assert resp.data == [{"value": "website", "label": "Website Widget", "count": 2},
                         {"value": "indiamart", "label": "IndiaMART", "count": 1}]
