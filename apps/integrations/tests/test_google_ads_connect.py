"""
Google Ads lead forms through "Connect with Google".

Google's token endpoint and the Google Ads REST API are faked at the
`requests` level, so these pin the flow end to end: sign-in keeps the refresh
token and lists the accounts (opening a manager account to its clients),
connecting lists the lead forms, the poll files each submission once with the
form's owner and campaign, and switched-off forms / integrations take nothing.
"""
from datetime import timedelta
from unittest.mock import patch
from urllib.parse import parse_qs, unquote, urlparse

import pytest
from django.core.cache import cache
from django.db import connection
from django.test import Client, override_settings
from django.utils import timezone

from apps.authentication.models import Agent, AgentTeam, Team
from apps.core.constants import LeadSource
from apps.integrations import google_ads_connect as gads
from apps.integrations.models import (
    GoogleAdsAccount, GoogleAdsConnection, GoogleAdsLeadForm, LeadSourceConfig,
)
from apps.leads.models import Lead

pytestmark = pytest.mark.django_db

GOOGLE = dict(GOOGLE_ADS_CLIENT_ID="cid.apps.googleusercontent.com", GOOGLE_ADS_CLIENT_SECRET="gsecret",
              GOOGLE_ADS_OAUTH_REDIRECT_URI="", GOOGLE_ADS_API_VERSION="v25", GOOGLE_ADS_DEVELOPER_TOKEN="",
              BASE_DOMAIN="dialsathi.test", ALLOWED_HOSTS=["dialsathi.test", "testtenant.localhost"])


class FakeResp:
    def __init__(self, data, status=200):
        self._data, self.status_code = data, status

    def json(self):
        return self._data


class FakeAds:
    """Answers Google Ads REST calls; `search` routes GAQL by its FROM clause and customer."""

    def __init__(self, *, accessible=("1111111111",), customers=None, children=None, forms=None, leads=None):
        self.accessible = list(accessible)
        self.customers = customers or {"1111111111": {"id": "1111111111", "descriptiveName": "Acme Ads",
                                                      "manager": False, "currencyCode": "INR",
                                                      "timeZone": "Asia/Kolkata"}}
        self.children = children or {}
        self.forms = forms or {}
        self.leads = leads or {}
        self.calls = []

    def __call__(self, method, url, headers=None, json=None, timeout=None):
        path = url.split("googleads.googleapis.com/v25/")[-1]
        self.calls.append((method, path, dict(headers or {}), json))
        if path == "customers:listAccessibleCustomers":
            return FakeResp({"resourceNames": [f"customers/{c}" for c in self.accessible]})
        if path.endswith("/googleAds:search"):
            cid = path.split("/")[1]
            q = (json or {}).get("query", "")
            if "FROM customer_client" in q:
                return FakeResp({"results": [{"customerClient": c} for c in self.children.get(cid, [])]})
            if "FROM customer " in q or q.endswith("FROM customer LIMIT 1"):
                if cid not in self.customers:
                    return FakeResp({"error": {"message": "The customer account can't be accessed because it is not yet enabled or has been deactivated.", "status": "PERMISSION_DENIED"}}, 403)
                return FakeResp({"results": [{"customer": self.customers[cid]}]})
            if "FROM asset" in q:
                return FakeResp({"results": [{"asset": a} for a in self.forms.get(cid, [])]})
            if "FROM lead_form_submission_data" in q:
                return FakeResp({"results": self.leads.get(cid, [])})
        return FakeResp({"error": {"message": f"unexpected {method} {path}", "status": "NOT_FOUND"}}, 404)


def fake_post_token(url, data=None, timeout=None):
    if data.get("grant_type") == "authorization_code":
        return FakeResp({"access_token": "AT1", "refresh_token": "RT1", "expires_in": 3599,
                         "scope": f"openid email profile {gads.ADWORDS_SCOPE}"})
    if data.get("grant_type") == "refresh_token":
        return FakeResp({"access_token": "AT2", "expires_in": 3599})
    return FakeResp({}, 200)


def fake_userinfo(url, headers=None, timeout=None):
    return FakeResp({"email": "shiwansh@easyian.in", "name": "Shiwansh"})


def _sub(sub_id, phone="+919812300001", name="Ravi Kumar", asset="9001", custom=None):
    return {
        "leadFormSubmissionData": {
            "id": sub_id, "asset": f"customers/1111111111/assets/{asset}",
            "campaign": "customers/1111111111/campaigns/55", "gclid": "GCLID-x",
            "submissionDateTime": "2026-12-21 10:00:00+05:30",
            "leadFormSubmissionFields": [
                {"fieldType": "FULL_NAME", "fieldValue": name},
                {"fieldType": "PHONE_NUMBER", "fieldValue": phone},
                {"fieldType": "CITY", "fieldValue": "Noida"},
            ],
            "customLeadFormSubmissionFields": custom or [],
        },
        "campaign": {"name": "Search - CRM"},
        "adGroup": {"name": "Dialer keywords"},
    }


@pytest.fixture(autouse=True)
def _clear_cache():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def admin():
    return Agent.objects.filter(role="admin").first() or Agent.objects.create_agent(
        email="admin@x.com", name="Admin", password="Pw@12345678", role="admin",
    )


@pytest.fixture
def account():
    conn = GoogleAdsConnection.objects.create(google_email="a@b.c", secrets={"refresh_token": "RT1"})
    return GoogleAdsAccount.objects.create(customer_id="1111111111", name="Acme Ads", connection=conn,
                                           time_zone="Asia/Kolkata")


def _connected(account):
    account.connected = True
    account.last_polled_at = timezone.now() - timedelta(minutes=10)
    account.save()
    LeadSourceConfig.objects.get_or_create(
        source=LeadSource.GOOGLE_ADS,
        defaults={"is_active": True, "credentials": {"mode": "google_login"}, "options": {"duplicate_action": "skip"}},
    )
    return account


# ============================================================
# Sign-in
# ============================================================

@override_settings(**GOOGLE)
def test_login_url_asks_for_offline_google_ads_access():
    url = gads.login_url("test_tenant", 7)
    assert url.startswith("https://accounts.google.com/o/oauth2/v2/auth?")
    q = parse_qs(urlparse(url).query)
    assert q["client_id"] == ["cid.apps.googleusercontent.com"]
    assert gads.ADWORDS_SCOPE in q["scope"][0]
    assert q["access_type"] == ["offline"] and q["prompt"] == ["consent"]
    assert q["redirect_uri"] == ["https://dialsathi.test/api/v1/public/google/oauth/callback/"]
    assert gads.read_state(unquote(q["state"][0]))["s"] == "test_tenant"
    with pytest.raises(gads.GoogleAdsError):
        gads.read_state("forged")


@override_settings(**GOOGLE)
def test_callback_keeps_the_refresh_token_and_lists_accounts_through_a_manager(admin):
    ads = FakeAds(
        accessible=["9999999999", "2222222222"],
        customers={
            "9999999999": {"id": "9999999999", "descriptiveName": "Agency MCC", "manager": True},
            "2222222222": {"id": "2222222222", "descriptiveName": "Direct Shop", "manager": False,
                           "currencyCode": "INR", "timeZone": "Asia/Kolkata"},
        },
        children={"9999999999": [
            {"id": "3333333333", "descriptiveName": "Client A", "manager": False, "status": "ENABLED",
             "currencyCode": "INR", "timeZone": "Asia/Kolkata"},
            {"id": "4444444444", "descriptiveName": "Closed client", "manager": False, "status": "CANCELED"},
        ]},
    )
    state = gads.make_state(connection.schema_name, admin.pk)
    with patch("apps.integrations.google_ads_connect.requests.post", fake_post_token), \
            patch("apps.integrations.google_ads_connect.requests.get", fake_userinfo), \
            patch("apps.integrations.google_ads_connect.requests.request", ads):
        response = Client(HTTP_HOST="dialsathi.test").get(
            "/api/v1/public/google/oauth/callback/", {"code": "abc", "state": state})

    assert response.status_code == 200
    assert b"dialsathi-google" in response.content and b"Found 2 Google Ads accounts" in response.content
    assert b"RT1" not in response.content and b"AT1" not in response.content
    connection.set_schema("test_tenant")
    login = GoogleAdsConnection.latest()
    assert login.google_email == "shiwansh@easyian.in" and login.refresh_token == "RT1"
    accounts = {a.customer_id: a for a in GoogleAdsAccount.objects.all()}
    assert set(accounts) == {"2222222222", "3333333333"}  # manager opened up; cancelled client skipped
    assert accounts["3333333333"].login_customer_id == "9999999999"
    assert accounts["2222222222"].login_customer_id == ""
    assert not any(a.connected for a in accounts.values())
    # A client reached through a manager is queried with login-customer-id.
    child_calls = [c for c in ads.calls if c[1] == "customers/9999999999/googleAds:search"]
    assert child_calls and child_calls[0][2]["login-customer-id"] == "9999999999"
    assert "developer-token" not in child_calls[0][2]


@override_settings(**GOOGLE)
def test_callback_refuses_when_google_ads_access_was_not_ticked(admin):
    def no_adwords(url, data=None, timeout=None):
        return FakeResp({"access_token": "AT1", "refresh_token": "RT1", "scope": "openid email"})

    state = gads.make_state(connection.schema_name, admin.pk)
    with patch("apps.integrations.google_ads_connect.requests.post", no_adwords):
        response = Client(HTTP_HOST="dialsathi.test").get(
            "/api/v1/public/google/oauth/callback/", {"code": "abc", "state": state})
    assert b'"ok": false' in response.content and b"Manage your Google Ads" in response.content
    connection.set_schema("test_tenant")
    assert GoogleAdsConnection.objects.count() == 0


@override_settings(**GOOGLE)
def test_a_cancelled_or_forged_sign_in_changes_nothing():
    c = Client(HTTP_HOST="dialsathi.test")
    assert b'"ok": false' in c.get("/api/v1/public/google/oauth/callback/", {"error": "access_denied"}).content
    assert b'"ok": false' in c.get("/api/v1/public/google/oauth/callback/", {"code": "x", "state": "nope"}).content


@override_settings(**GOOGLE)
def test_an_expired_refresh_token_asks_to_sign_in_again(account):
    def revoked(url, data=None, timeout=None):
        return FakeResp({"error": "invalid_grant", "error_description": "Token has been expired or revoked."}, 400)

    with patch("apps.integrations.google_ads_connect.requests.post", revoked):
        with pytest.raises(gads.GoogleAdsError) as exc:
            gads.access_token(account.connection)
    assert exc.value.code == "invalid_grant" and "sign in again" in exc.value.message


# ============================================================
# Connecting an account
# ============================================================

@override_settings(**GOOGLE)
def test_connect_lists_the_lead_forms_and_switches_the_integration_on(account, admin):
    ads = FakeAds(forms={"1111111111": [
        {"id": "9001", "name": "CRM demo form", "leadFormAsset": {
            "headline": "Book a CRM demo", "fields": [{"inputType": "FULL_NAME"}, {"inputType": "PHONE_NUMBER"}],
            "customQuestionFields": [{"customQuestionText": "How many agents?"}]}},
        {"id": "9002", "name": "", "leadFormAsset": {"headline": "Pricing"}},
    ]})
    with patch("apps.integrations.google_ads_connect.requests.post", fake_post_token), \
            patch("apps.integrations.google_ads_connect.requests.request", ads):
        gads.connect_account(account, agent=admin)

    account.refresh_from_db()
    assert account.connected and account.last_polled_at is not None
    forms = {f.asset_id: f for f in GoogleAdsLeadForm.objects.all()}
    assert forms["9001"].name == "CRM demo form" and forms["9001"].enabled
    assert forms["9002"].name == "Pricing"  # headline when the asset has no name
    assert {"key": "How many agents?", "label": "How many agents?"} in forms["9001"].questions
    config = LeadSourceConfig.objects.get(source=LeadSource.GOOGLE_ADS)
    assert config.is_active and config.credentials["mode"] == "google_login"


@override_settings(**GOOGLE)
def test_connecting_keeps_an_existing_webhook_key(account):
    LeadSourceConfig.objects.create(source=LeadSource.GOOGLE_ADS, is_active=True,
                                    credentials={"google_key": "k-123"}, options={})
    with patch("apps.integrations.google_ads_connect.requests.post", fake_post_token), \
            patch("apps.integrations.google_ads_connect.requests.request", FakeAds()):
        gads.connect_account(account)
    creds = LeadSourceConfig.objects.get(source=LeadSource.GOOGLE_ADS).credentials
    assert creds == {"google_key": "k-123", "mode": "google_login"}


# ============================================================
# Leads
# ============================================================

def _poll(ads, **kw):
    with patch("apps.integrations.google_ads_connect.requests.post", fake_post_token), \
            patch("apps.integrations.google_ads_connect.requests.request", ads):
        return gads.poll_tenant(**kw)


@override_settings(**GOOGLE)
def test_poll_files_each_submission_once_with_its_ad_details(account):
    _connected(account)
    GoogleAdsLeadForm.objects.create(account=account, asset_id="9001", name="CRM demo form")
    ads = FakeAds(leads={"1111111111": [
        _sub("S1", custom=[{"questionText": "How many agents?", "fieldValue": "12"}]),
        _sub("S2", phone="+919812300002", name="Neha"),
    ]})
    totals = _poll(ads)
    assert totals["created"] == 2

    lead = Lead.objects.get(source_lead_id="gads:S1")
    assert lead.name == "Ravi Kumar" and lead.phone.endswith("9812300001")
    assert lead.source == LeadSource.GOOGLE_ADS
    assert lead.city == "Noida"
    assert lead.campaign_name == "Search - CRM" and lead.ad_name == "Dialer keywords"
    # The query asks only for what changed since the last check.
    q = [c[3]["query"] for c in ads.calls if c[3] and "lead_form_submission_data" in c[3]["query"]][0]
    assert "submission_date_time >=" in q

    again = _poll(ads)  # the next poll sees the same rows
    assert again["created"] == 0 and again["duplicate"] == 2
    assert Lead.objects.filter(source=LeadSource.GOOGLE_ADS).count() == 2
    account.refresh_from_db()
    form = GoogleAdsLeadForm.objects.get(asset_id="9001")
    assert account.leads_received == 2 and form.leads_received == 2


@override_settings(**GOOGLE)
def test_switched_off_forms_and_integration_take_nothing(account):
    _connected(account)
    GoogleAdsLeadForm.objects.create(account=account, asset_id="9001", enabled=False)
    ads = FakeAds(leads={"1111111111": [_sub("S1")]})
    assert _poll(ads)["skipped"] == 1
    assert not Lead.objects.filter(source_lead_id="gads:S1").exists()

    GoogleAdsLeadForm.objects.filter(asset_id="9001").update(enabled=True)
    LeadSourceConfig.objects.filter(source=LeadSource.GOOGLE_ADS).update(is_active=False)
    assert _poll(ads)["accounts"] == 0
    assert not Lead.objects.filter(source_lead_id="gads:S1").exists()


@override_settings(**GOOGLE)
def test_a_new_form_follows_the_accounts_auto_add_switch(account):
    _connected(account)
    account.auto_add_new_forms = False
    account.save()
    _poll(FakeAds(leads={"1111111111": [_sub("S1", asset="7777")]}))
    form = GoogleAdsLeadForm.objects.get(asset_id="7777")
    assert form.enabled is False and not Lead.objects.filter(source_lead_id="gads:S1").exists()


@override_settings(**GOOGLE)
def test_a_form_sends_its_leads_to_an_agent_or_a_team_in_turn(account):
    _connected(account)
    asha = Agent.objects.create_agent(email="asha@x.com", name="Asha", password="Pw@12345678")
    form = GoogleAdsLeadForm.objects.create(account=account, asset_id="9001",
                                            assign_mode="agent", assign_agent=asha)
    _poll(FakeAds(leads={"1111111111": [_sub("S1")]}))
    assert Lead.objects.get(source_lead_id="gads:S1").assigned_to == asha

    team = Team.objects.create(name="Google desk")
    b1 = Agent.objects.create_agent(email="b1@x.com", name="B1", password="Pw@12345678")
    b2 = Agent.objects.create_agent(email="b2@x.com", name="B2", password="Pw@12345678")
    AgentTeam.objects.create(agent=b1, team=team)
    AgentTeam.objects.create(agent=b2, team=team)
    form.assign_mode, form.assign_team = "team", team
    form.save()
    _poll(FakeAds(leads={"1111111111": [_sub("S2", phone="+919812300002"),
                                         _sub("S3", phone="+919812300003")]}))
    owners = {Lead.objects.get(source_lead_id=s).assigned_to for s in ("gads:S2", "gads:S3")}
    assert owners == {b1, b2}


@override_settings(**GOOGLE)
def test_a_form_puts_its_leads_in_its_campaign(account):
    from apps.leads.models import Campaign

    _connected(account)
    camp = Campaign.objects.create(name="Google search")
    GoogleAdsLeadForm.objects.create(account=account, asset_id="9001", campaign=camp)
    _poll(FakeAds(leads={"1111111111": [_sub("S1")]}))
    assert Lead.objects.get(source_lead_id="gads:S1").campaign == camp


@override_settings(**GOOGLE)
def test_a_lead_already_in_the_crm_is_merged_not_duplicated(account):
    _connected(account)
    existing = Lead.objects.create(name="Ravi", phone="+919812300001", source=LeadSource.MANUAL)
    totals = _poll(FakeAds(leads={"1111111111": [_sub("S1")]}))
    assert totals["created"] == 0 and totals["duplicate"] == 1
    assert Lead.objects.filter(phone=existing.phone).count() == 1
    assert _poll(FakeAds(leads={"1111111111": [_sub("S1")]}))["duplicate"] == 1  # applied once


@override_settings(**GOOGLE)
def test_a_google_error_is_shown_on_the_account_and_retried_later(account):
    _connected(account)
    before = account.last_polled_at

    class Broken(FakeAds):
        def __call__(self, method, url, headers=None, json=None, timeout=None):
            return FakeResp({"error": {"message": "Request had insufficient authentication scopes.",
                                       "status": "PERMISSION_DENIED"}}, 403)

    totals = _poll(Broken())
    account.refresh_from_db()
    assert totals["failed"] == 1 and "insufficient" in account.last_error
    assert account.last_polled_at == before  # the window is tried again next time


@override_settings(**GOOGLE)
def test_fetch_looks_back_further_than_the_last_check(account):
    _connected(account)
    ads = FakeAds(leads={"1111111111": []})
    with patch("apps.integrations.google_ads_connect.requests.post", fake_post_token), \
            patch("apps.integrations.google_ads_connect.requests.request", ads):
        gads.poll_tenant(lookback=timedelta(days=90))   # capped at Google's 60 days
    q = [c[3]["query"] for c in ads.calls if c[3] and "lead_form_submission_data" in c[3]["query"]][0]
    since = q.split(">= '")[1][:10]
    from datetime import date

    assert (date.today() - date.fromisoformat(since)).days in (59, 60, 61)


@override_settings(**GOOGLE)
def test_the_poll_task_runs_in_the_tenant_schema(account):
    from apps.integrations.tasks import poll_google_ads_leads

    _connected(account)
    ads = FakeAds(leads={"1111111111": [_sub("S1")]})
    with patch("apps.integrations.google_ads_connect.requests.post", fake_post_token), \
            patch("apps.integrations.google_ads_connect.requests.request", ads):
        totals = poll_google_ads_leads.run(connection.schema_name)
    assert totals["created"] == 1


# ============================================================
# API
# ============================================================

@override_settings(**GOOGLE)
def test_status_form_settings_and_sign_out_api(account, admin):
    from rest_framework.test import APIClient

    _connected(account)
    GoogleAdsLeadForm.objects.create(account=account, asset_id="9001", name="CRM demo form")
    asha = Agent.objects.create_agent(email="asha3@x.com", name="Asha", password="Pw@12345678")
    api = APIClient(HTTP_HOST="testtenant.localhost")
    api.force_authenticate(user=admin)

    data = api.get("/api/v1/integrations/google/connect/").json()
    assert data["available"] is True and data["signed_in"] is True
    acc = data["accounts"][0]
    assert acc["display_id"] == "111-111-1111" and acc["forms"][0]["name"] == "CRM demo form"
    assert "refresh_token" not in str(data) and "RT1" not in str(data)

    r = api.patch("/api/v1/integrations/google/connect/forms/9001/",
                  {"assign_mode": "agent", "assign_agent": asha.pk}, format="json")
    assert r.status_code == 200 and r.json()["assign_agent_name"] == "Asha"
    assert api.patch("/api/v1/integrations/google/connect/forms/9001/",
                     {"assign_mode": "team"}, format="json").status_code == 400
    assert api.patch("/api/v1/integrations/google/connect/forms/9001/",
                     {"campaign": 999999}, format="json").status_code == 400

    r = api.patch("/api/v1/integrations/google/connect/accounts/1111111111/",
                  {"auto_add_new_forms": False}, format="json")
    assert r.json()["auto_add_new_forms"] is False

    with patch("apps.integrations.views.check_may_activate"):
        r = api.post("/api/v1/integrations/google/connect/start/")
    assert r.status_code == 200 and r.json()["url"].startswith("https://accounts.google.com/")

    with patch("apps.integrations.google_ads_connect.requests.post") as revoke:
        assert api.post("/api/v1/integrations/google/connect/sign-out/").status_code == 200
    assert revoke.call_args[0][0] == gads.REVOKE_URL
    account.refresh_from_db()
    assert not account.connected and GoogleAdsConnection.objects.count() == 0


@override_settings(**{**GOOGLE, "GOOGLE_ADS_CLIENT_ID": ""})
def test_without_a_client_id_the_button_is_off(admin):
    from rest_framework.test import APIClient

    api = APIClient(HTTP_HOST="testtenant.localhost")
    api.force_authenticate(user=admin)
    assert api.get("/api/v1/integrations/google/connect/").json()["available"] is False
    assert api.post("/api/v1/integrations/google/connect/start/").status_code == 400


def test_agents_cannot_use_the_google_api():
    from rest_framework.test import APIClient

    agent = Agent.objects.create_agent(email="ag@x.com", name="Ag", password="Pw@12345678", role="agent")
    api = APIClient(HTTP_HOST="testtenant.localhost")
    api.force_authenticate(user=agent)
    assert api.get("/api/v1/integrations/google/connect/").status_code == 403
