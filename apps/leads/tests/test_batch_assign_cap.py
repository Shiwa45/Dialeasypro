"""
Lead Batches → Assign with "Max leads per agent": every selected agent gets
the same number from this assignment (at most the cap), however many leads
they already hold. Leftovers stay unassigned.
"""
import pytest
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.authentication.models import Agent
from apps.core.constants import AgentRole
from apps.leads.models import Lead, LeadBatch
from apps.leads.views import LeadBatchDistributeView

pytestmark = pytest.mark.django_db


@pytest.fixture
def setup():
    admin = Agent.objects.create_tenant_admin(email="a@cap.l", name="A", password="Pw@12345678")
    one = Agent.objects.create_agent(email="1@cap.l", name="One", password="Pw@12345678", role=AgentRole.AGENT)
    two = Agent.objects.create_agent(email="2@cap.l", name="Two", password="Pw@12345678", role=AgentRole.AGENT)
    batch = LeadBatch.objects.create(name="Diwali")
    for i in range(30):
        Lead.objects.create(name=f"B{i}", phone=f"+9198100{i:05d}", batch=batch)
    # One already holds plenty of open leads; that must not matter.
    for i in range(12):
        Lead.objects.create(name=f"O{i}", phone=f"+9198200{i:05d}", assigned_to=one, status="new")
    return admin, one, two, batch


def _assign(admin, batch, agents, **kw):
    req = APIRequestFactory().post("/x/", {"batch_ids": [batch.pk], "agent_ids": [a.pk for a in agents], **kw},
                                   format="json")
    force_authenticate(req, user=admin)
    return LeadBatchDistributeView.as_view()(req)


@pytest.mark.parametrize("method", ["round_robin", "equal_split", "least_loaded"])
def test_everyone_gets_the_cap_whatever_they_already_hold(setup, method):
    admin, one, two, batch = setup
    resp = _assign(admin, batch, [one, two], method=method, max_per_agent=10)
    assert resp.status_code == 200
    assert resp.data["distributed"] == 20 and resp.data["unassigned"] == 10
    assert Lead.objects.filter(batch=batch, assigned_to=one).count() == 10
    assert Lead.objects.filter(batch=batch, assigned_to=two).count() == 10
    assert "maximum of 10" in resp.data["message"]


def test_fewer_leads_than_the_cap_are_split_evenly(setup):
    admin, one, two, batch = setup
    resp = _assign(admin, batch, [one, two], method="round_robin", max_per_agent=100)
    assert resp.data["distributed"] == 30 and resp.data["unassigned"] == 0
    assert Lead.objects.filter(batch=batch, assigned_to=one).count() == 15
    assert Lead.objects.filter(batch=batch, assigned_to=two).count() == 15


def test_without_a_cap_everything_is_assigned(setup):
    admin, one, two, batch = setup
    resp = _assign(admin, batch, [one, two], method="round_robin")
    assert resp.data["distributed"] == 30


def test_least_loaded_with_a_cap_ignores_current_load(setup):
    admin, one, two, batch = setup
    # 30 leads, cap 20 each (room for 40): an even 15/15, though One holds 12 already.
    resp = _assign(admin, batch, [one, two], method="least_loaded", max_per_agent=20)
    assert resp.data["distributed"] == 30
    assert Lead.objects.filter(batch=batch, assigned_to=one).count() == 15
    assert Lead.objects.filter(batch=batch, assigned_to=two).count() == 15
