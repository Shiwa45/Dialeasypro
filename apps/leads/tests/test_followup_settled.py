"""
A follow-up the agent has dealt with stops being overdue.

Only automatic follow-ups (booked by a call outcome) were ever closed by later
work on the lead. One scheduled by hand stayed open, so a lead the agent had
called back and marked Lost — or Interested, or anything else — stayed under
Overdue for good.
"""
import importlib
from datetime import timedelta

import pytest
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.authentication.models import Agent, Notification
from apps.calls.models import CallDisposition, CallLog
from apps.leads.followup_rules import overdue_leads
from apps.leads.models import FollowUp, Lead
from apps.leads.views import LeadDetailView, LeadStatusUpdateView

pytestmark = pytest.mark.django_db
tidy = importlib.import_module("apps.leads.migrations.0012_settle_stale_followups")


@pytest.fixture
def asha():
    return Agent.objects.create_agent(email="asha@example.com", name="Asha", password="Pw@12345678")


@pytest.fixture
def lead(asha):
    return Lead.objects.create(name="Ravi", phone="+919812300001", assigned_to=asha, status="interested")


def _fu(lead, agent, hours):
    return FollowUp.objects.create(
        lead=lead, assigned_to=agent, followup_type="call",
        scheduled_at=timezone.now() + timedelta(hours=hours),
    )


def _overdue(lead):
    return overdue_leads(Lead.objects.filter(pk=lead.pk)).exists()


def _patch(view, user, pk, data):
    request = APIRequestFactory().patch("/x/", data, format="json")
    force_authenticate(request, user=user)
    return view.as_view()(request, pk=pk)


def test_a_connected_call_settles_the_due_follow_up_but_not_a_later_one(asha, lead):
    due = _fu(lead, asha, -3)
    later = _fu(lead, asha, 48)
    assert _overdue(lead)

    CallLog.objects.create(agent=asha, lead=lead, phone_number=lead.phone, is_connected=True,
                           duration_seconds=40)

    due.refresh_from_db()
    later.refresh_from_db()
    assert due.is_completed and not later.is_completed
    assert not _overdue(lead)
    lead.refresh_from_db()
    assert lead.next_followup_at == later.scheduled_at


def test_an_unanswered_call_without_an_outcome_leaves_it_open(asha, lead):
    due = _fu(lead, asha, -3)

    CallLog.objects.create(agent=asha, lead=lead, phone_number=lead.phone, is_connected=False)

    due.refresh_from_db()
    assert not due.is_completed and _overdue(lead)


def test_a_call_marked_lost_closes_every_follow_up(asha, lead):
    lost = CallDisposition.objects.create(name="Not interested", slug="ni-x", lead_status="lost")
    _fu(lead, asha, -3)
    _fu(lead, asha, 48)

    CallLog.objects.create(agent=asha, lead=lead, phone_number=lead.phone, is_connected=True,
                           disposition=lost)

    assert not FollowUp.objects.filter(lead=lead, is_completed=False).exists()
    assert not _overdue(lead)


def test_a_call_uploaded_late_does_not_tick_off_a_follow_up_due_after_it(asha, lead):
    due = _fu(lead, asha, -1)
    CallLog.objects.create(agent=asha, lead=lead, phone_number=lead.phone, is_connected=True,
                           started_at=timezone.now() - timedelta(hours=5))

    due.refresh_from_db()
    assert not due.is_completed


def test_marking_the_lead_lost_by_hand_closes_its_follow_ups(asha, lead):
    fu = _fu(lead, asha, -3)
    Notification.objects.create(recipient=asha, title="Overdue", followup_id_ref=fu.pk)

    r = _patch(LeadStatusUpdateView, asha, lead.pk, {"status": "lost", "reason": "Bought elsewhere"})

    assert r.status_code == 200
    assert not _overdue(lead)
    assert not Notification.objects.filter(followup_id_ref=fu.pk, is_read=False).exists()


def test_any_status_change_by_the_agent_settles_the_due_follow_up(asha, lead):
    due = _fu(lead, asha, -3)
    later = _fu(lead, asha, 24)

    r = _patch(LeadDetailView, asha, lead.pk, {"status": "negotiation"})

    assert r.status_code == 200, r.data
    due.refresh_from_db()
    later.refresh_from_db()
    assert due.is_completed and not later.is_completed
    assert not _overdue(lead)


def test_a_workflow_moving_the_lead_on_settles_nothing(asha, lead):
    due = _fu(lead, asha, -3)

    lead.update_status("negotiation")  # no person: a workflow step

    due.refresh_from_db()
    assert not due.is_completed


def test_the_update_tidies_up_follow_ups_already_stuck(asha, lead):
    from django.apps import apps

    other = Lead.objects.create(name="Mina", phone="+919812300002", assigned_to=asha, status="lost")
    called = _fu(lead, asha, -5)
    untouched = _fu(lead, asha, -1)
    closed = _fu(other, asha, -5)
    # Recreate the stuck state the bug left: open follow-ups, a call after one.
    FollowUp.objects.filter(pk__in=[called.pk, untouched.pk, closed.pk]).update(is_completed=False)
    CallLog.objects.filter(lead=lead).delete()
    CallLog.objects.bulk_create([CallLog(agent=asha, lead=lead, phone_number=lead.phone, is_connected=True,
                                         started_at=timezone.now() - timedelta(hours=3))])
    Lead.objects.filter(pk=lead.pk).update(next_followup_at=called.scheduled_at)

    tidy.settle(apps, None)

    called.refresh_from_db()
    untouched.refresh_from_db()
    closed.refresh_from_db()
    assert called.is_completed and closed.is_completed
    assert not untouched.is_completed
    lead.refresh_from_db()
    assert lead.next_followup_at == untouched.scheduled_at
