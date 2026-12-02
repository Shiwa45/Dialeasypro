"""
POST /leads/{id}/notes/ — what the web Add Note button sends.

The web sends multipart form data with just `content` (and maybe a file).
The lead comes from the URL.
"""
import pytest
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.authentication.models import Agent
from apps.leads.models import Lead, LeadNote
from apps.leads.views import LeadNoteListCreateView

pytestmark = pytest.mark.django_db


@pytest.fixture
def admin():
    return Agent.objects.create_tenant_admin(
        email="notes-admin@example.com", name="Admin", password="Pw@12345678",
    )


@pytest.fixture
def lead(admin):
    return Lead.objects.create(name="Ravi", phone="+919812345678")


def _post(agent, lead_id, data):
    request = APIRequestFactory().post(f"/api/v1/leads/{lead_id}/notes/", data, format="multipart")
    force_authenticate(request, user=agent)
    response = LeadNoteListCreateView.as_view()(request, lead_id=lead_id)
    response.render()
    return response


def test_admin_adds_a_note_with_only_content(admin, lead):
    r = _post(admin, lead.pk, {"content": "Call back after lunch"})

    assert r.status_code == 201, r.data
    note = LeadNote.objects.get()
    assert note.lead_id == lead.pk
    assert note.agent == admin
    assert note.content == "Call back after lunch"


def test_the_app_adds_a_note_as_json(admin, lead):
    """The mobile app posts JSON, which the endpoint used to refuse (415)."""
    request = APIRequestFactory().post(
        f"/api/v1/leads/{lead.pk}/notes/", {"content": "From the app"}, format="json",
    )
    force_authenticate(request, user=admin)
    r = LeadNoteListCreateView.as_view()(request, lead_id=lead.pk)
    r.render()

    assert r.status_code == 201, r.data
    assert LeadNote.objects.get().lead_id == lead.pk
