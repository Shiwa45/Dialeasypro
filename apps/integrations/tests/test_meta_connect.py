"""
Meta Lead Ads through "Continue with Facebook".

The Graph API is faked at `requests.request`, so these pin the flow end to end:
sign-in lists the Pages, connecting subscribes the app and routes the Page to
this tenant, the platform webhook queues each lead for its tenant, a lead
lands in the CRM with the form's owner, and the poll imports what the webhook
missed — never twice.
"""
import hashlib
import hmac
import json
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.db import connection
from django.test import Client, override_settings
from django.utils import timezone

from apps.authentication.models import Agent, AgentTeam, Team
from apps.core.constants import LeadSource
from apps.integrations import meta_connect
from apps.integrations.models import LeadSourceConfig, MetaConnection, MetaLeadForm, MetaLeadPage
from apps.leads.models import Lead
from apps.tenants.models import MetaPageRoute, Tenant

pytestmark = pytest.mark.django_db

META = dict(META_APP_ID="111", META_APP_SECRET="appsecret", META_VERIFY_TOKEN="vt-123",
            META_LOGIN_CONFIG_ID="", BASE_DOMAIN="dialsathi.test", META_OAUTH_REDIRECT_URI="",
            # The platform host must be allowed, or django-tenants answers an
            # empty 404 before any view runs (the .env list varies by machine).
            ALLOWED_HOSTS=["dialsathi.test", "testtenant.localhost"])


class FakeResp:
    def __init__(self, data, status=200):
        self._data, self.status_code = data, status

    def json(self):
        return self._data


class FakeGraph:
    """Answers Graph calls by path; records what was called."""

    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def __call__(self, method, url, params=None, timeout=None):
        path = url.split("graph.facebook.com/")[-1].split("/", 1)[-1].split("?")[0]
        self.calls.append((method, path, dict(params or {})))
        for (m, p), answer in self.routes.items():
            if m == method and p == path:
                data = answer(params or {}) if callable(answer) else answer
                return FakeResp(data, 400 if "error" in data else 200)
        return FakeResp({"error": {"message": f"unexpected {method} {path}"}}, 400)


def _lead_json(leadgen_id, phone="+919812300001", name="Ravi Kumar", form_id="F1", platform="fb"):
    return {
        "id": leadgen_id, "created_time": "2026-11-27T10:00:00+0000", "form_id": form_id,
        "platform": platform, "ad_name": "Diwali Ad", "campaign_name": "Diwali",
        "field_data": [
            {"name": "full_name", "values": [name]},
            {"name": "phone_number", "values": [phone]},
        ],
    }


@pytest.fixture
def admin():
    return Agent.objects.filter(role="admin").first() or Agent.objects.create_agent(
        email="admin@x.com", name="Admin", password="Pw@12345678", role="admin",
    )


@pytest.fixture
def page():
    return MetaLeadPage.objects.create(page_id="P1", name="Acme Realty", secrets={"page_token": "PT"})


# ============================================================
# Sign-in
# ============================================================

@override_settings(**META)
def test_login_url_and_state_round_trip():
    url = meta_connect.login_url("test_tenant", 7)
    assert url.startswith("https://www.facebook.com/")
    assert "client_id=111" in url and "leads_retrieval" in url
    assert "redirect_uri=https%3A%2F%2Fdialsathi.test%2Fapi%2Fv1%2Fpublic%2Fmeta%2Foauth%2Fcallback%2F" in url
    state = url.split("state=")[1].split("&")[0]
    from urllib.parse import unquote

    assert meta_connect.read_state(unquote(state))["s"] == "test_tenant"
    with pytest.raises(meta_connect.MetaError):
        meta_connect.read_state("forged")


@override_settings(**{**META, "META_LOGIN_CONFIG_ID": "cfg9"})
def test_login_url_uses_business_configuration_when_set():
    url = meta_connect.login_url("test_tenant", 7)
    assert "config_id=cfg9" in url and "scope=" not in url


@override_settings(**META)
def test_callback_stores_login_and_lists_pages(admin):
    graph = FakeGraph({
        ("GET", "oauth/access_token"): lambda p: {"access_token": "LONG" if p.get("grant_type") else "SHORT",
                                                   "expires_in": 5_000_000},
        ("GET", "me"): {"id": "U1", "name": "Shiwansh"},
        ("GET", "me/permissions"): {"data": [{"permission": s, "status": "granted"} for s in
                                             ("leads_retrieval", "pages_manage_metadata", "pages_show_list")]},
        ("GET", "me/accounts"): {"data": [
            {"id": "P1", "name": "Acme Realty", "access_token": "PT1", "picture": {"data": {"url": "https://x/p.jpg"}}},
            {"id": "P2", "name": "Acme Homes", "access_token": "PT2"},
        ]},
    })
    state = meta_connect.make_state(connection.schema_name, admin.pk)
    with patch("apps.integrations.meta_connect.requests.request", graph):
        response = Client(HTTP_HOST="dialsathi.test").get(
            "/api/v1/public/meta/oauth/callback/", {"code": "abc", "state": state})

    assert response.status_code == 200
    assert b"dialsathi-meta" in response.content and b"Found 2 Facebook Pages" in response.content
    assert b"PT1" not in response.content  # no token ever reaches the browser
    connection.set_schema("test_tenant")
    login = MetaConnection.latest()
    assert login.fb_user_name == "Shiwansh" and login.secrets["user_token"] == "LONG"
    assert MetaLeadPage.objects.get(page_id="P1").token == "PT1"
    assert MetaLeadPage.objects.filter(connected=True).count() == 0  # listed, not connected


@override_settings(**META)
def test_callback_refuses_a_forged_state():
    response = Client(HTTP_HOST="dialsathi.test").get(
        "/api/v1/public/meta/oauth/callback/", {"code": "abc", "state": "nope"})
    assert response.status_code == 200 and b'"ok": false' in response.content


# ============================================================
# Connecting a Page
# ============================================================

@override_settings(**META)
def test_connect_subscribes_routes_and_lists_forms(page, admin):
    graph = FakeGraph({
        ("POST", "P1/subscribed_apps"): {"success": True},
        ("GET", "P1/leadgen_forms"): {"data": [
            {"id": "F1", "name": "Site visit", "status": "ACTIVE"},
            {"id": "F0", "name": "Old form", "status": "ARCHIVED"},
        ]},
    })
    with patch("apps.integrations.meta_connect.requests.request", graph):
        meta_connect.connect_page(page, agent=admin)

    assert ("POST", "P1/subscribed_apps", {"subscribed_fields": "leadgen", "access_token": "PT"}) in graph.calls
    page.refresh_from_db()
    assert page.connected
    route = MetaPageRoute.objects.get(page_id="P1")
    assert route.tenant.schema_name == "test_tenant"
    assert MetaLeadForm.objects.get(form_id="F1").enabled
    assert not MetaLeadForm.objects.get(form_id="F0").enabled
    config = LeadSourceConfig.objects.get(source=LeadSource.META_FACEBOOK)
    assert config.is_active


@override_settings(**META)
def test_a_page_owned_by_another_workspace_is_refused(page):
    from django_tenants.utils import schema_context

    with schema_context("public"):
        other = Tenant(schema_name="other_ws", company_name="Other", primary_contact_name="O",
                       primary_contact_email="o@o.test", primary_contact_phone="+919800000000")
        other.auto_create_schema = False
        other.save()
    MetaPageRoute.objects.create(page_id="P1", tenant=other)

    with pytest.raises(meta_connect.MetaError, match="another DialSathi workspace"):
        meta_connect.connect_page(page)
    assert not MetaLeadPage.objects.get(page_id="P1").connected


@override_settings(**META)
def test_disconnect_unsubscribes_and_removes_the_route(page):
    page.connected = True
    page.save()
    MetaPageRoute.objects.create(page_id="P1", tenant=Tenant.objects.get(schema_name="test_tenant"))
    graph = FakeGraph({("DELETE", "P1/subscribed_apps"): {"success": True}})
    with patch("apps.integrations.meta_connect.requests.request", graph):
        meta_connect.disconnect_page(page)
    assert not MetaPageRoute.objects.filter(page_id="P1").exists()
    assert not MetaLeadPage.objects.get(page_id="P1").connected


# ============================================================
# The platform webhook
# ============================================================

def _signed_post(body: dict, secret="appsecret"):
    raw = json.dumps(body).encode()
    sig = "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    return Client(HTTP_HOST="dialsathi.test").post(
        "/api/v1/public/meta/leadgen/", data=raw, content_type="application/json",
        HTTP_X_HUB_SIGNATURE_256=sig)


LEADGEN = {"object": "page", "entry": [{"id": "P1", "changes": [{"field": "leadgen", "value": {
    "leadgen_id": "L1", "page_id": "P1", "form_id": "F1", "ad_id": "A1"}}]}]}


@override_settings(**META)
def test_webhook_verification_uses_the_platform_token():
    c = Client(HTTP_HOST="dialsathi.test")
    ok = c.get("/api/v1/public/meta/leadgen/", {"hub.mode": "subscribe", "hub.verify_token": "vt-123",
                                                "hub.challenge": "42"})
    assert ok.status_code == 200 and ok.content == b"42"
    assert c.get("/api/v1/public/meta/leadgen/", {"hub.mode": "subscribe", "hub.verify_token": "x",
                                                  "hub.challenge": "42"}).status_code == 403


@override_settings(**META)
def test_webhook_routes_each_lead_to_its_workspace():
    MetaPageRoute.objects.create(page_id="P1", tenant=Tenant.objects.get(schema_name="test_tenant"))
    with patch("apps.integrations.tasks.process_meta_leadgen.apply_async") as queued:
        assert _signed_post(LEADGEN).status_code == 200
    queued.assert_called_once()
    assert queued.call_args.kwargs["args"] == ["test_tenant", "P1", "F1", "L1"]


@override_settings(**META)
def test_webhook_refuses_a_bad_signature_and_ignores_unknown_pages():
    with patch("apps.integrations.tasks.process_meta_leadgen.apply_async") as queued:
        assert _signed_post(LEADGEN, secret="wrong").status_code == 401
        assert _signed_post(LEADGEN).status_code == 200  # no route for P1
    queued.assert_not_called()


# ============================================================
# One lead into the CRM
# ============================================================

def _connected(page):
    page.connected = True
    page.save()
    LeadSourceConfig.objects.get_or_create(source=LeadSource.META_FACEBOOK, defaults={"is_active": True})
    return page


@override_settings(**META)
def test_a_lead_lands_with_its_ad_details(page):
    _connected(page)
    MetaLeadForm.objects.create(page=page, form_id="F1", name="Site visit")
    graph = FakeGraph({("GET", "L1"): _lead_json("L1")})
    with patch("apps.integrations.meta_connect.requests.request", graph):
        assert meta_connect.handle_leadgen("P1", "F1", "L1") == "created"
        assert meta_connect.handle_leadgen("P1", "F1", "L1") == "duplicate"  # webhook retry

    lead = Lead.objects.get(source_lead_id="L1")
    assert lead.name == "Ravi Kumar" and lead.phone.endswith("9812300001")
    assert lead.source == LeadSource.META_FACEBOOK
    assert lead.campaign_name == "Diwali" and lead.ad_name == "Diwali Ad"
    assert lead.source_meta["form_name"] == "Site visit"
    page.refresh_from_db()
    assert page.leads_received == 1
    assert MetaLeadForm.objects.get(form_id="F1").leads_received == 1


@override_settings(**META)
def test_instagram_leads_are_marked_instagram(page):
    _connected(page)
    MetaLeadForm.objects.create(page=page, form_id="F1")
    graph = FakeGraph({("GET", "L9"): _lead_json("L9", platform="ig")})
    with patch("apps.integrations.meta_connect.requests.request", graph):
        meta_connect.handle_leadgen("P1", "F1", "L9")
    assert Lead.objects.get(source_lead_id="L9").source == LeadSource.META_INSTAGRAM


@override_settings(**META)
def test_a_switched_off_form_or_page_takes_no_leads(page):
    _connected(page)
    MetaLeadForm.objects.create(page=page, form_id="F1", enabled=False)
    graph = FakeGraph({("GET", "L1"): _lead_json("L1")})
    with patch("apps.integrations.meta_connect.requests.request", graph):
        assert meta_connect.handle_leadgen("P1", "F1", "L1") == "form_off"
        page.connected = False
        page.save()
        assert meta_connect.handle_leadgen("P1", "F2", "L2") == "page_not_connected"
    assert not Lead.objects.filter(source_lead_id__in=["L1", "L2"]).exists()


@override_settings(**META)
def test_a_new_form_follows_the_pages_auto_add_switch(page):
    _connected(page)
    graph = FakeGraph({
        ("GET", "F7"): {"name": "New form", "status": "ACTIVE"},
        ("GET", "L7"): _lead_json("L7", form_id="F7"),
    })
    with patch("apps.integrations.meta_connect.requests.request", graph):
        assert meta_connect.handle_leadgen("P1", "F7", "L7") == "created"
    assert MetaLeadForm.objects.get(form_id="F7").name == "New form"

    page.auto_add_new_forms = False
    page.save()
    graph = FakeGraph({("GET", "F8"): {"name": "Another", "status": "ACTIVE"}})
    with patch("apps.integrations.meta_connect.requests.request", graph):
        assert meta_connect.handle_leadgen("P1", "F8", "L8") == "form_off"


@override_settings(**META)
def test_a_form_can_send_its_leads_to_one_agent(page):
    _connected(page)
    asha = Agent.objects.create_agent(email="asha@x.com", name="Asha", password="Pw@12345678")
    MetaLeadForm.objects.create(page=page, form_id="F1", assign_mode="agent", assign_agent=asha)
    graph = FakeGraph({("GET", "L1"): _lead_json("L1")})
    with patch("apps.integrations.meta_connect.requests.request", graph):
        meta_connect.handle_leadgen("P1", "F1", "L1")
    assert Lead.objects.get(source_lead_id="L1").assigned_to == asha


@override_settings(**META)
def test_a_team_takes_turns(page):
    _connected(page)
    team = Team.objects.create(name="Noida")
    a = Agent.objects.create_agent(email="a@x.com", name="A", password="Pw@12345678")
    b = Agent.objects.create_agent(email="b@x.com", name="B", password="Pw@12345678")
    for ag in (a, b):
        AgentTeam.objects.create(agent=ag, team=team)
    MetaLeadForm.objects.create(page=page, form_id="F1", assign_mode="team", assign_team=team)
    graph = FakeGraph({("GET", f"L{i}"): _lead_json(f"L{i}", phone=f"+91981230000{i}") for i in range(1, 4)})
    with patch("apps.integrations.meta_connect.requests.request", graph):
        for i in range(1, 4):
            meta_connect.handle_leadgen("P1", "F1", f"L{i}")
    owners = [Lead.objects.get(source_lead_id=f"L{i}").assigned_to for i in range(1, 4)]
    assert owners == [a, b, a]


@override_settings(**META)
def test_the_task_routes_into_the_tenant_schema(page):
    from apps.integrations.tasks import process_meta_leadgen

    _connected(page)
    MetaLeadForm.objects.create(page=page, form_id="F1")
    graph = FakeGraph({("GET", "L1"): _lead_json("L1")})
    with patch("apps.integrations.meta_connect.requests.request", graph):
        assert process_meta_leadgen.apply(args=["test_tenant", "P1", "F1", "L1"]).get() == "created"


# ============================================================
# The safety-net poll
# ============================================================

@override_settings(**META)
def test_poll_imports_what_the_webhook_missed_once(page):
    _connected(page)
    page.last_polled_at = timezone.now() - timedelta(minutes=5)
    page.save()
    MetaLeadForm.objects.create(page=page, form_id="F1", enabled=True)
    graph = FakeGraph({
        ("GET", "P1/leadgen_forms"): {"data": [{"id": "F1", "name": "Site visit", "status": "ACTIVE"}]},
        ("GET", "F1/leads"): {"data": [_lead_json("L1"), _lead_json("L2", phone="+919812300002")]},
    })
    with patch("apps.integrations.meta_connect.requests.request", graph):
        first = meta_connect.poll_tenant()
        second = meta_connect.poll_tenant()

    assert first["created"] == 2
    assert second["created"] == 0 and second["duplicate"] == 2
    leads_call = [c for c in graph.calls if c[1] == "F1/leads"][0]
    assert "time_created" in leads_call[2]["filtering"]
    assert Lead.objects.filter(source_lead_id__in=["L1", "L2"]).count() == 2


@override_settings(**META)
def test_poll_respects_the_integration_switch(page):
    _connected(page)
    LeadSourceConfig.objects.filter(source=LeadSource.META_FACEBOOK).update(is_active=False)
    graph = FakeGraph({})
    with patch("apps.integrations.meta_connect.requests.request", graph):
        assert meta_connect.poll_tenant()["pages"] == 0
    assert graph.calls == []


# ============================================================
# Tenant API
# ============================================================

@override_settings(**META)
def test_status_and_form_settings_api(client, admin, page):
    from rest_framework_simplejwt.tokens import RefreshToken  # noqa: F401  (auth via force_login below)

    _connected(page)
    MetaLeadForm.objects.create(page=page, form_id="F1", name="Site visit")
    asha = Agent.objects.create_agent(email="asha2@x.com", name="Asha", password="Pw@12345678")

    from rest_framework.test import APIClient

    api = APIClient(HTTP_HOST="testtenant.localhost")
    api.force_authenticate(user=admin)
    with patch("apps.integrations.meta_connect_views.meta_connect.route_owner", return_value=None):
        data = api.get("/api/v1/integrations/meta/connect/").json()
    assert data["available"] is True
    assert data["pages"][0]["forms"][0]["name"] == "Site visit"

    r = api.patch("/api/v1/integrations/meta/connect/forms/F1/",
                  {"assign_mode": "agent", "assign_agent": asha.pk}, format="json")
    assert r.status_code == 200 and r.json()["assign_agent_name"] == "Asha"
    r = api.patch("/api/v1/integrations/meta/connect/forms/F1/", {"assign_mode": "team"}, format="json")
    assert r.status_code == 400  # a team must be picked

    with patch("apps.integrations.views.check_may_activate"):
        r = api.post("/api/v1/integrations/meta/connect/start/")
    assert r.status_code == 200 and r.json()["url"].startswith("https://www.facebook.com/")


@override_settings(**META)
def test_a_form_puts_its_leads_in_a_campaign_shared_by_its_members(page):
    """A form mapped to a campaign: leads land in it, dealt out among its members."""
    from apps.leads.models import Campaign

    _connected(page)
    a = Agent.objects.create_agent(email="ca@x.com", name="CA", password="Pw@12345678")
    b = Agent.objects.create_agent(email="cb@x.com", name="CB", password="Pw@12345678")
    camp = Campaign.objects.create(name="Diwali offer")
    camp.members.set([a, b])
    MetaLeadForm.objects.create(page=page, form_id="F1", campaign=camp)
    graph = FakeGraph({("GET", f"L{i}"): _lead_json(f"L{i}", phone=f"+91981230000{i}") for i in range(1, 4)})
    with patch("apps.integrations.meta_connect.requests.request", graph):
        for i in range(1, 4):
            meta_connect.handle_leadgen("P1", "F1", f"L{i}")
    leads = [Lead.objects.get(source_lead_id=f"L{i}") for i in range(1, 4)]
    assert all(lead.campaign == camp for lead in leads)
    assert [lead.assigned_to for lead in leads] == [a, b, a]


@override_settings(**META)
def test_a_forms_own_agent_still_wins_over_the_campaign_rotation(page):
    from apps.leads.models import Campaign

    _connected(page)
    asha = Agent.objects.create_agent(email="asha2@x.com", name="Asha", password="Pw@12345678")
    other = Agent.objects.create_agent(email="o@x.com", name="O", password="Pw@12345678")
    camp = Campaign.objects.create(name="Pune")
    camp.members.set([other])
    MetaLeadForm.objects.create(page=page, form_id="F1", assign_mode="agent", assign_agent=asha, campaign=camp)
    graph = FakeGraph({("GET", "L1"): _lead_json("L1")})
    with patch("apps.integrations.meta_connect.requests.request", graph):
        meta_connect.handle_leadgen("P1", "F1", "L1")
    lead = Lead.objects.get(source_lead_id="L1")
    assert lead.assigned_to == asha and lead.campaign == camp


def test_the_form_api_sets_and_clears_the_campaign(page, admin):
    from rest_framework.test import APIRequestFactory, force_authenticate

    from apps.integrations.meta_connect_views import MetaConnectFormView
    from apps.leads.models import Campaign

    camp = Campaign.objects.create(name="Loans")
    archived = Campaign.objects.create(name="Old", is_active=False)
    MetaLeadForm.objects.create(page=page, form_id="F1")

    def patch_form(data):
        request = APIRequestFactory().patch("/x/", data, format="json")
        force_authenticate(request, user=admin)
        return MetaConnectFormView.as_view()(request, form_id="F1")

    r = patch_form({"campaign": camp.pk})
    assert r.status_code == 200 and r.data["campaign"] == camp.pk and r.data["campaign_name"] == "Loans"
    assert patch_form({"campaign": archived.pk}).status_code == 400
    r = patch_form({"campaign": None})
    assert r.data["campaign"] is None


@override_settings(**META)
def test_a_card_added_before_signing_in_switches_to_field_mapping(page, admin):
    """
    The Meta card added first (no mode) used to keep asking for a Page token
    and app secret after "Continue with Facebook". Connecting a Page marks it.
    """
    from apps.integrations.serializers import LeadSourceConfigSerializer

    old = LeadSourceConfig.objects.create(source=LeadSource.META_FACEBOOK, is_active=True,
                                          credentials={"verify_token": "vt"}, options={"field_mapping": {"q": "city"}})
    ig = LeadSourceConfig.objects.create(source=LeadSource.META_INSTAGRAM, is_active=True, credentials={})
    assert not LeadSourceConfigSerializer(ig).data["credentials_status"]["facebook_login"]

    graph = FakeGraph({
        ("POST", "P1/subscribed_apps"): {"success": True},
        ("GET", "P1/leadgen_forms"): {"data": []},
    })
    with patch("apps.integrations.meta_connect.requests.request", graph):
        meta_connect.connect_page(page, agent=admin)

    old.refresh_from_db()
    assert old.credentials["mode"] == "facebook_login" and old.credentials["verify_token"] == "vt"
    assert old.options["field_mapping"] == {"q": "city"}
    assert LeadSourceConfigSerializer(old).data["credentials_status"]["facebook_login"]
    # The Instagram card has no flag, but a Page is connected: mapping view too.
    assert LeadSourceConfigSerializer(ig).data["credentials_status"]["facebook_login"]


def test_the_manual_token_set_up_still_shows_its_token_fields(page):
    from apps.integrations.serializers import LeadSourceConfigSerializer

    page.connected = True
    page.save()
    manual = LeadSourceConfig.objects.create(source=LeadSource.META_FACEBOOK, is_active=True,
                                             credentials={"access_token": "x", "page_id": "P9"})
    assert not LeadSourceConfigSerializer(manual).data["credentials_status"]["facebook_login"]


@override_settings(**META)
def test_an_instagram_lead_uses_the_instagram_cards_mapping(page):
    _connected(page)
    LeadSourceConfig.objects.create(source=LeadSource.META_INSTAGRAM, is_active=True,
                                    options={"field_mapping": {"which_city": "city"}})
    MetaLeadForm.objects.create(page=page, form_id="F1")
    data = _lead_json("L5", platform="ig")
    data["field_data"].append({"name": "which_city", "values": ["Nagpur"]})
    with patch("apps.integrations.meta_connect.requests.request", FakeGraph({("GET", "L5"): data})):
        meta_connect.handle_leadgen("P1", "F1", "L5")
    assert Lead.objects.get(source_lead_id="L5").city == "Nagpur"


# ============================================================
# Field mapping per form
# ============================================================

def _form_req(view, method, user, form_id, data=None):
    from rest_framework.test import APIRequestFactory, force_authenticate

    request = getattr(APIRequestFactory(), method)("/x/", data or {}, format="json")
    force_authenticate(request, user=user)
    return view.as_view()(request, form_id=form_id)


@override_settings(**META)
def test_each_form_lists_its_own_questions_with_what_happens_to_them(page, admin):
    from apps.integrations.meta_connect_views import MetaConnectFormFieldsView

    _connected(page)
    LeadSourceConfig.objects.filter(source=LeadSource.META_FACEBOOK).update(
        options={"field_mapping": {"Which course?": "requirement"}})
    MetaLeadForm.objects.create(page=page, form_id="F1", name="Course enquiry", field_mapping={"phone_number": "alternate_phone"})
    graph = FakeGraph({("GET", "F1"): {"questions": [
        {"key": "full_name", "label": "Full name", "type": "FULL_NAME"},
        {"key": "phone_number", "label": "Phone", "type": "PHONE"},
        {"key": "which_course?", "label": "Which course?", "type": "CUSTOM"},
        {"key": "batch_time", "label": "Batch time", "type": "CUSTOM"},
    ]}})
    with patch("apps.integrations.meta_connect.requests.request", graph):
        r = _form_req(MetaConnectFormFieldsView, "get", admin, "F1")
    assert r.status_code == 200
    rows = {q["key"]: q for q in r.data["questions"]}
    assert rows["full_name"]["fallback"] == "name" and rows["full_name"]["target"] == ""
    assert rows["phone_number"]["target"] == "alternate_phone"
    assert rows["which_course?"]["fallback"] == "requirement"
    assert rows["batch_time"]["fallback"] == ""
    assert len(MetaLeadForm.objects.get(form_id="F1").questions) == 4  # kept for later


def test_saving_a_forms_mapping_checks_the_targets(page, admin):
    from apps.integrations.meta_connect_views import MetaConnectFormView
    from apps.leads.models import CustomField

    CustomField.objects.create(name="Batch time", field_key="batch_time", field_type="text")
    MetaLeadForm.objects.create(page=page, form_id="F1")
    r = _form_req(MetaConnectFormView, "patch", admin, "F1",
                  {"field_mapping": {"batch_time": "custom:batch_time", "full_name": "", "x": "ignore"}})
    assert r.status_code == 200 and r.data["mapped_count"] == 2
    assert MetaLeadForm.objects.get(form_id="F1").field_mapping == {"batch_time": "custom:batch_time", "x": "ignore"}
    r = _form_req(MetaConnectFormView, "patch", admin, "F1", {"field_mapping": {"a": "salary"}})
    assert r.status_code == 400


@override_settings(**META)
def test_two_forms_map_the_same_question_differently(page):
    _connected(page)
    LeadSourceConfig.objects.filter(source=LeadSource.META_FACEBOOK).update(
        options={"field_mapping": {"location": "state"}})
    MetaLeadForm.objects.create(page=page, form_id="F1", field_mapping={"location": "city"})
    MetaLeadForm.objects.create(page=page, form_id="F2")

    def lead(lid, form_id, phone):
        d = _lead_json(lid, phone=phone, form_id=form_id)
        d["field_data"].append({"name": "location", "values": ["Kerala"]})
        return d

    graph = FakeGraph({("GET", "L1"): lead("L1", "F1", "+919812300001"),
                       ("GET", "L2"): lead("L2", "F2", "+919812300002")})
    with patch("apps.integrations.meta_connect.requests.request", graph):
        meta_connect.handle_leadgen("P1", "F1", "L1")
        meta_connect.handle_leadgen("P1", "F2", "L2")
    first, second = Lead.objects.get(source_lead_id="L1"), Lead.objects.get(source_lead_id="L2")
    assert first.city == "Kerala" and first.state == ""
    assert second.state == "Kerala", "a form without its own mapping uses the integration-wide one"


@override_settings(**META)
def test_refreshing_forms_keeps_their_questions(page):
    _connected(page)
    graph = FakeGraph({("GET", "P1/leadgen_forms"): {"data": [
        {"id": "F3", "name": "New", "status": "ACTIVE", "questions": [{"key": "email", "label": "Email", "type": "EMAIL"}]},
    ]}})
    with patch("apps.integrations.meta_connect.requests.request", graph):
        meta_connect.refresh_forms(page)
    assert MetaLeadForm.objects.get(form_id="F3").questions == [{"key": "email", "label": "Email", "type": "EMAIL"}]


def test_a_forms_mapping_copies_onto_the_same_questions_elsewhere(page, admin):
    from apps.integrations.meta_connect_views import MetaConnectCopyMappingView

    MetaLeadForm.objects.create(page=page, form_id="F1", questions=[
        {"key": "which_course?", "label": "Which course?", "type": "CUSTOM"},
        {"key": "batch", "label": "Batch time", "type": "CUSTOM"}],
        field_mapping={"which_course?": "requirement", "batch": "ignore"})
    MetaLeadForm.objects.create(page=page, form_id="F2", questions=[
        {"key": "which_course_(v2)?", "label": "Which course?", "type": "CUSTOM"},
        {"key": "city", "label": "City", "type": "CITY"}], field_mapping={"city": "state"})
    MetaLeadForm.objects.create(page=page, form_id="F3", questions=[{"key": "batch", "label": "Batch", "type": "CUSTOM"}])
    MetaLeadForm.objects.create(page=page, form_id="F4", questions=[{"key": "x", "label": "X", "type": "CUSTOM"}])

    r = _form_req(MetaConnectCopyMappingView, "post", admin, "F1", {"to": "all"})
    assert r.status_code == 200 and r.data == {"forms_updated": 2, "fields_set": 2}
    assert MetaLeadForm.objects.get(form_id="F2").field_mapping == {"city": "state", "which_course_(v2)?": "requirement"}
    assert MetaLeadForm.objects.get(form_id="F3").field_mapping == {"batch": "ignore"}
    assert MetaLeadForm.objects.get(form_id="F4").field_mapping == {}
    assert _form_req(MetaConnectCopyMappingView, "post", admin, "F4", {"to": "all"}).status_code == 400
