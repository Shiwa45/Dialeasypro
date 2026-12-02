"""
"Last updated" on a lead, and sorting the list by it.

updated_at was only written by a full save, so a status change, a call
outcome, a reassignment or a note (all saved with update_fields or a
queryset update) left it at the lead's creation time.
"""
from datetime import timedelta

import pytest
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.authentication.models import Agent
from apps.leads import views as lv
from apps.leads.models import Lead, LeadNote

pytestmark = pytest.mark.django_db


@pytest.fixture
def admin():
    return Agent.objects.create_tenant_admin(email="adm@u.l", name="Adm", password="Pw@12345678")


def _age(lead, days):
    Lead.objects.filter(pk=lead.pk).update(updated_at=timezone.now() - timedelta(days=days))
    lead.refresh_from_db()
    return lead.updated_at


def test_a_partial_save_counts_as_an_update(admin):
    lead = Lead.objects.create(name="A", phone="+919800000001")
    old = _age(lead, 3)
    lead.update_status("contacted", agent=admin)
    lead.refresh_from_db()
    assert lead.updated_at > old


def test_a_queue_lock_is_not_an_update(admin):
    lead = Lead.objects.create(name="A", phone="+919800000002")
    old = _age(lead, 3)
    lead.release_lock()
    lead.refresh_from_db()
    assert lead.updated_at == old


def test_a_note_counts_as_an_update(admin):
    lead = Lead.objects.create(name="A", phone="+919800000003")
    old = _age(lead, 3)
    LeadNote.objects.create(lead=lead, agent=admin, content="Called, wants a demo")
    lead.refresh_from_db()
    assert lead.updated_at > old


def test_the_list_sorts_by_last_updated_and_sends_it(admin):
    a = Lead.objects.create(name="A", phone="+919800000004")
    b = Lead.objects.create(name="B", phone="+919800000005")
    c = Lead.objects.create(name="C", phone="+919800000006")
    _age(a, 1), _age(b, 5), _age(c, 3)

    def ids(order):
        req = APIRequestFactory().get("/x/", {"order_by": order})
        force_authenticate(req, user=admin)
        req.has_feature = lambda k: True
        r = lv.LeadListCreateView.as_view()(req)
        assert r.status_code == 200, r.data
        assert "updated_at" in r.data["results"][0]
        return [row["id"] for row in r.data["results"]]

    assert ids("-updated_at") == [a.pk, c.pk, b.pk]
    assert ids("updated_at") == [b.pk, c.pk, a.pk]
