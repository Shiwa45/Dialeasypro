"""
Sales campaigns (NeoDove-style): a named stream of leads and the agents who
work it. A lead is in at most one campaign; an agent can be in several.
"""
import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.authentication.models import Agent
from apps.core.constants import AgentRole, LeadSource
from apps.leads.campaigns import CampaignDetailView, CampaignListCreateView, LeadBulkCampaignView
from apps.leads.models import Campaign, Lead, LeadImportJob
from apps.leads.views import LeadDetailView, LeadDistributeView, LeadListCreateView

pytestmark = pytest.mark.django_db


@pytest.fixture
def manager():
    return Agent.objects.create_agent(email="m@x.com", name="Manager", password="Pw@12345678",
                                      role=AgentRole.MANAGER)


@pytest.fixture
def team():
    return [Agent.objects.create_agent(email=f"a{i}@x.com", name=f"Agent {i}", password="Pw@12345678")
            for i in range(1, 4)]


def _call(view, method, user, data=None, **kwargs):
    factory = APIRequestFactory()
    request = getattr(factory, method)("/x/", data or {}, format="json")
    force_authenticate(request, user=user)
    request.has_feature = lambda key: True
    response = view.as_view()(request, **kwargs)
    response.render()
    return response


def _lead(phone, **kw):
    return Lead.objects.create(name="L" + phone[-2:], phone=phone, **kw)


def test_a_manager_creates_a_campaign_with_members_an_agent_cannot(manager, team):
    r = _call(CampaignListCreateView, "post", manager,
              {"name": " Home loans ", "members": [team[0].pk, team[1].pk], "color": "#10B981"})
    assert r.status_code == 201, r.data
    camp = Campaign.objects.get(pk=r.data["id"])
    assert camp.name == "Home loans" and set(camp.members.all()) == {team[0], team[1]}
    assert camp.created_by == manager

    assert _call(CampaignListCreateView, "post", manager, {"name": "home LOANS"}).status_code == 400
    assert _call(CampaignListCreateView, "post", team[0], {"name": "Mine"}).status_code == 403


def test_an_agent_can_be_in_several_campaigns(team):
    a, b = Campaign.objects.create(name="A"), Campaign.objects.create(name="B")
    a.members.add(team[0])
    b.members.add(team[0])
    assert set(team[0].lead_campaigns.all()) == {a, b}


def test_counts_for_a_manager_and_only_own_leads_for_an_agent(manager, team):
    camp = Campaign.objects.create(name="Pune")
    camp.members.add(team[0])
    other = Campaign.objects.create(name="Mumbai")  # team[0] is not in it, and has no leads there
    _lead("+919800000001", campaign=camp, assigned_to=team[0], status="new")
    _lead("+919800000002", campaign=camp, assigned_to=team[1], status="converted")
    _lead("+919800000003", campaign=camp, status="lost")
    _lead("+919800000004", campaign=other, assigned_to=team[1])

    rows = {c["name"]: c for c in _call(CampaignListCreateView, "get", manager).data}
    assert rows["Pune"]["stats"] == {"total": 3, "unassigned": 1, "new": 1, "working": 0,
                                     "converted": 1, "closed": 1, "overdue": 0}

    mine = _call(CampaignListCreateView, "get", team[0]).data
    assert [c["name"] for c in mine] == ["Pune"]
    assert mine[0]["stats"]["total"] == 1


def test_leads_filter_by_campaign_or_none(manager):
    camp = Campaign.objects.create(name="Pune")
    in_it = _lead("+919800000011", campaign=camp)
    outside = _lead("+919800000012")

    def ids(campaign):
        request = APIRequestFactory().get("/x/", {"campaign": campaign})
        force_authenticate(request, user=manager)
        view = LeadListCreateView()
        view.request = view.initialize_request(request)
        view.request.user = manager
        view.format_kwarg = None
        return set(view.get_queryset().values_list("pk", flat=True))

    assert ids(str(camp.pk)) == {in_it.pk}
    assert ids("none") == {outside.pk}
    r = _call(LeadListCreateView, "get", manager, {"campaign": camp.pk})
    assert r.data["results"][0]["campaign_title"] == "Pune"


def test_a_lead_added_to_a_campaign_by_a_manager_goes_to_the_members_in_turn(manager, team):
    camp = Campaign.objects.create(name="Pune")
    camp.members.set([team[0], team[1]])
    owners = []
    for i in range(3):
        r = _call(LeadListCreateView, "post", manager,
                  {"name": f"N{i}", "phone": f"98000001{i}0", "campaign": camp.pk})
        assert r.status_code == 201, r.data
        owners.append(r.data["assigned_to"])
    assert owners == [team[0].pk, team[1].pk, team[0].pk]

    # An agent adding one keeps it.
    r = _call(LeadListCreateView, "post", team[2], {"name": "Own", "phone": "9800000199", "campaign": camp.pk})
    assert r.data["assigned_to"] == team[2].pk and r.data["campaign"] == camp.pk


def test_a_campaign_with_no_members_leaves_the_lead_with_whoever_added_it(manager):
    camp = Campaign.objects.create(name="Empty")
    r = _call(LeadListCreateView, "post", manager, {"name": "N", "phone": "9800000201", "campaign": camp.pk})
    assert r.data["assigned_to"] == manager.pk


def test_only_a_manager_moves_a_lead_between_campaigns(manager, team):
    a, b = Campaign.objects.create(name="A"), Campaign.objects.create(name="B")
    lead = _lead("+919800000301", campaign=a, assigned_to=team[0])

    r = _call(LeadDetailView, "patch", team[0], {"campaign": b.pk}, pk=lead.pk)
    assert r.status_code == 400
    r = _call(LeadDetailView, "patch", manager, {"campaign": b.pk}, pk=lead.pk)
    assert r.status_code == 200
    lead.refresh_from_db()
    assert lead.campaign == b


def test_bulk_move_and_share_the_unowned_ones(manager, team):
    camp = Campaign.objects.create(name="Pune")
    camp.members.set([team[0], team[1]])
    owned = _lead("+919800000401", assigned_to=team[2])
    free = [_lead(f"+91980000040{i}") for i in range(2, 6)]

    r = _call(LeadBulkCampaignView, "post", manager,
              {"lead_ids": [owned.pk] + [x.pk for x in free], "campaign": camp.pk, "share_unassigned": True})
    assert r.status_code == 200, r.data
    assert r.data["moved"] == 5 and r.data["assigned"] == 4
    assert Lead.objects.filter(campaign=camp).count() == 5
    owned.refresh_from_db()
    assert owned.assigned_to == team[2], "an owned lead keeps its owner"
    assert {Lead.objects.get(pk=x.pk).assigned_to for x in free} == {team[0], team[1]}

    r = _call(LeadBulkCampaignView, "post", manager, {"lead_ids": [owned.pk], "campaign": None})
    owned.refresh_from_db()
    assert owned.campaign is None
    assert _call(LeadBulkCampaignView, "post", team[0], {"lead_ids": [owned.pk], "campaign": camp.pk}).status_code == 403


def test_an_archived_campaign_takes_no_new_leads(manager):
    camp = Campaign.objects.create(name="Old", is_active=False)
    lead = _lead("+919800000501")
    assert _call(LeadBulkCampaignView, "post", manager,
                 {"lead_ids": [lead.pk], "campaign": camp.pk}).status_code == 400
    assert _call(LeadListCreateView, "post", manager,
                 {"name": "N", "phone": "9800000502", "campaign": camp.pk}).status_code == 400


def test_deleting_a_campaign_keeps_its_leads(manager):
    camp = Campaign.objects.create(name="Gone")
    lead = _lead("+919800000601", campaign=camp)
    assert _call(CampaignDetailView, "delete", manager, pk=camp.pk).status_code == 204
    lead.refresh_from_db()
    assert lead.campaign is None and not lead.is_deleted


def test_edit_members_and_archive(manager, team):
    camp = Campaign.objects.create(name="Pune")
    r = _call(CampaignDetailView, "patch", manager, {"members": [team[2].pk], "is_active": False}, pk=camp.pk)
    assert r.status_code == 200, r.data
    assert r.data["member_names"] == [{"id": team[2].pk, "name": "Agent 3", "is_active": True}]
    assert r.data["is_active"] is False and r.data["stats"]["total"] == 0


def test_distribute_can_be_narrowed_to_a_campaign(manager, team):
    camp = Campaign.objects.create(name="Pune")
    inside = _lead("+919800000701", campaign=camp)
    outside = _lead("+919800000702")
    r = _call(LeadDistributeView, "post", manager, {"agent_ids": [team[0].pk], "campaign_ids": [camp.pk]})
    assert r.data["distributed"] == 1
    inside.refresh_from_db()
    outside.refresh_from_db()
    assert inside.assigned_to == team[0] and outside.assigned_to is None


CSV = "name,phone\nAsha,9876500001\nBala,9876500002\nChetan,9876500003\n"


def test_an_import_into_a_campaign_puts_every_lead_in_it_and_shares_them(manager, team):
    from django.db import connection

    from apps.leads.tasks import process_lead_import

    camp = Campaign.objects.create(name="Expo")
    camp.members.set([team[0], team[1]])
    job = LeadImportJob.objects.create(
        file=SimpleUploadedFile("l.csv", CSV.encode()), original_filename="l.csv",
        column_mapping={"name": "name", "phone": "phone"}, default_source=LeadSource.CSV_IMPORT,
        campaign=camp, auto_assign=True, assign_to_agents=[team[0].pk, team[1].pk],
    )
    process_lead_import(connection.schema_name, str(job.id))
    leads = Lead.objects.filter(import_job=job)
    assert leads.count() == 3 and all(x.campaign == camp for x in leads)
    assert {x.assigned_to for x in leads} == {team[0], team[1]}


def test_the_import_endpoint_shares_among_members_when_nobody_was_picked(manager, team):
    from unittest.mock import patch

    from apps.leads.views import LeadImportView

    camp = Campaign.objects.create(name="Expo")
    camp.members.set([team[1], team[0]])
    factory = APIRequestFactory()
    request = factory.post("/x/", {"file": SimpleUploadedFile("l.csv", CSV.encode()),
                                   "batch_name": "Expo day 1", "campaign": str(camp.pk)},
                           format="multipart")
    force_authenticate(request, user=manager)
    request.has_feature = lambda key: True
    with patch("apps.leads.tasks.process_lead_import.apply_async") as run, \
            patch("apps.authentication.permissions.HasFeatureAccess.has_permission", return_value=True):
        run.return_value.id = "t"
        r = LeadImportView.as_view()(request)
    assert r.status_code == 202, r.data
    job = LeadImportJob.objects.get()
    assert job.campaign == camp and job.auto_assign
    assert job.assign_to_agents == sorted([team[0].pk, team[1].pk])
    assert job.default_assigned_to is None
