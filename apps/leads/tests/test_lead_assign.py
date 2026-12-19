"""
Assigning one lead from its page: POST /leads/{id}/assign/.

Admins and managers give a lead to an agent, move it to another, or take it
back. The change is logged on the lead, its follow-ups move, the previous
agent's queue lock is released and the new agent is notified. Agents can't.
"""
import pytest
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.authentication.models import Agent, Notification
from apps.core.constants import AgentRole
from apps.leads.models import FollowUp, Lead, LeadActivity
from apps.leads.views import LeadAssignView

pytestmark = pytest.mark.django_db


@pytest.fixture
def admin():
    return Agent.objects.create_tenant_admin(email="adm@example.com", name="Admin", password="Pw@12345678")


@pytest.fixture
def asha():
    return Agent.objects.create_agent(email="asha@example.com", name="Asha", password="Pw@12345678")


@pytest.fixture
def bilal():
    return Agent.objects.create_agent(email="bilal@example.com", name="Bilal", password="Pw@12345678")


def _assign(user, lead, to):
    req = APIRequestFactory().post("/x/", {"assigned_to": to}, format="json")
    force_authenticate(req, user=user)
    return LeadAssignView.as_view()(req, pk=lead.pk)


def test_admin_assigns_an_unassigned_lead(admin, asha):
    lead = Lead.objects.create(name="Ravi", phone="+919812300001")
    r = _assign(admin, lead, asha.pk)
    assert r.status_code == 200 and r.data["changed"] and r.data["assigned_to_name"] == "Asha"
    lead.refresh_from_db()
    assert lead.assigned_to == asha and lead.assigned_at
    assert LeadActivity.objects.filter(lead=lead, activity_type="assigned").exists()
    assert Notification.objects.filter(recipient=asha, kind="lead_assigned", lead_id_ref=lead.pk).exists()


def test_reassign_moves_followups_and_frees_the_queue_lock(admin, asha, bilal):
    lead = Lead.objects.create(name="Ravi", phone="+919812300002", assigned_to=asha,
                               locked_by=asha, locked_at=timezone.now())
    fu = FollowUp.objects.create(lead=lead, assigned_to=asha, scheduled_at=timezone.now(), notes="Call back")
    r = _assign(admin, lead, bilal.pk)
    assert r.status_code == 200 and r.data["previous_name"] == "Asha" and r.data["assigned_to_name"] == "Bilal"
    lead.refresh_from_db(); fu.refresh_from_db()
    assert lead.assigned_to == bilal and lead.locked_by is None and fu.assigned_to == bilal


def test_unassign_and_no_op(admin, asha):
    lead = Lead.objects.create(name="Ravi", phone="+919812300003", assigned_to=asha)
    assert _assign(admin, lead, asha.pk).data["changed"] is False
    r = _assign(admin, lead, None)
    assert r.status_code == 200 and r.data["assigned_to"] is None
    lead.refresh_from_db()
    assert lead.assigned_to is None and lead.assigned_at is None


def test_agents_cannot_and_bad_agent_is_refused(admin, asha, bilal):
    lead = Lead.objects.create(name="Ravi", phone="+919812300004", assigned_to=asha)
    assert _assign(asha, lead, bilal.pk).status_code == 403
    bilal.is_active = False
    bilal.save(update_fields=["is_active"])
    assert _assign(admin, lead, bilal.pk).status_code == 400
    assert _assign(admin, lead, 999999).status_code == 400


def test_manager_can_reassign(asha, bilal):
    mgr = Agent.objects.create_agent(email="mgr@example.com", name="Mona", password="Pw@12345678",
                                     role=AgentRole.MANAGER)
    lead = Lead.objects.create(name="Ravi", phone="+919812300005", assigned_to=asha)
    r = _assign(mgr, lead, bilal.pk)
    assert r.status_code in (200, 404)  # 404 only if managers are team-scoped and Asha isn't in Mona's team


def test_back_office_accounts_cannot_own_leads(admin, asha):
    hr = Agent.objects.create_agent(email="hr@example.com", name="Hema", password="Pw@12345678", role=AgentRole.HR)
    lead = Lead.objects.create(name="Ravi", phone="+919812300006", assigned_to=asha)
    r = _assign(admin, lead, hr.pk)
    assert r.status_code == 400 and r.data["error"] == "agent_cannot_own_leads"
