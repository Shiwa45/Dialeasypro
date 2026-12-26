"""Target vs Achievement: derived targets, conversion attribution, call counts, guidance, API and permissions."""
from datetime import date, timedelta
from decimal import Decimal

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from apps.authentication.models import Agent
from apps.calls.models import CallLog
from apps.core.constants import LeadStatus
from apps.leads.models import Lead, LeadActivity
from apps.reports import targets as T
from apps.reports.models import AgentTarget

pytestmark = pytest.mark.django_db


def _agent(email, role="agent", name=None):
    return Agent.objects.create_agent(email=email, name=name or email.split("@")[0].title(),
                                      password="Pw@12345678", role=role)


@pytest.fixture
def admin():
    return Agent.objects.filter(role="admin").first() or _agent("admin@x.com", "admin", "Admin")


@pytest.fixture
def asha():
    return _agent("asha@x.com", name="Asha")


@pytest.fixture
def ravi():
    return _agent("ravi@x.com", name="Ravi")


def _api(user):
    api = APIClient(HTTP_HOST="testtenant.localhost")
    api.force_authenticate(user=user)
    return api


def _convert(agent, value, when=None, phone="+919800000001"):
    lead = Lead.objects.create(name="L", phone=phone, assigned_to=agent, status=LeadStatus.CONVERTED,
                               deal_value=Decimal(value))
    LeadActivity.objects.create(lead=lead, activity_type="status_change", performed_by=agent,
                                description="won", meta={"old_status": "negotiation", "new_status": "converted"},
                                timestamp=when or timezone.now())
    return lead


def _call(agent, connected=True, when=None, phone="+919811111111"):
    return CallLog.objects.create(agent=agent, phone_number=phone, is_connected=connected,
                                  started_at=when or timezone.now(), direction="outbound")


def test_inr_uses_indian_grouping():
    assert T.inr(0) == "₹0"
    assert T.inr(999) == "₹999"
    assert T.inr(1000) == "₹1,000"
    assert T.inr(123456) == "₹1,23,456"
    assert T.inr(12345678.4) == "₹1,23,45,678"


def test_blank_week_and_day_follow_the_monthly_figure(asha):
    t = AgentTarget.objects.create(agent=asha, monthly_sales=Decimal("300000"), daily_calls=40)
    periods = T.Periods(today=date(2026, 12, 15), week_start=date(2026, 12, 14), month_start=date(2026, 12, 1),
                        year_start=date(2026, 4, 1), days_in_month=31, days_left_in_month=17,
                        days_left_in_week=6, year_label="FY 2026-27")
    eff = T.effective_targets(t, periods, joined=date(2026, 12, 1))
    assert eff["sales"]["month"] == 300000
    assert eff["sales"]["week"] == round(300000 * 7 / 31)
    assert eff["sales"]["today"] == round(300000 / 31)
    assert eff["sales"]["year"] == 3600000
    assert eff["sales"]["since_joining"] == round(300000 / 31 * 15)
    assert eff["calls"]["today"] == 40 and eff["calls"]["week"] == 280 and eff["calls"]["month"] == 1240


def test_conversions_credit_the_converting_agent_once_on_the_latest_date(asha, ravi):
    lead = _convert(asha, "50000", when=timezone.now() - timedelta(days=40))
    # Re-opened and converted again by Ravi today: counts once, for Ravi, today.
    LeadActivity.objects.create(lead=lead, activity_type="call", performed_by=ravi, description="sale",
                                meta={"new_status": "converted"})
    rows = T.conversions()
    assert len(rows) == 1 and rows[0][0] == ravi.pk and rows[0][1] == timezone.localdate()
    # A lead converted and later lost is not a sale any more.
    lost = _convert(asha, "9999", phone="+919800000002")
    lost.status = LeadStatus.LOST
    lost.save(update_fields=["status"])
    assert all(r[3] != lost.pk for r in T.conversions())


def test_build_counts_sales_calls_and_gives_guidance(asha, ravi):
    AgentTarget.objects.create(agent=asha, monthly_sales=Decimal("100000"), daily_calls=10)
    _convert(asha, "30000")
    _convert(ravi, "80000", phone="+919800000003")
    for _ in range(4):
        _call(asha)
    _call(asha, connected=False)

    report = T.build([asha, ravi])
    a = next(c for c in report["agents"] if c["agent"]["id"] == asha.pk)
    month = a["periods"]["month"]["sales"]
    assert month["achieved"] == 30000 and month["target"] == 100000 and month["pct"] == 30.0
    assert month["remaining"] == 70000 and month["deals"] == 1
    today = a["periods"]["today"]["calls"]
    assert today["achieved"] == 5 and today["connected"] == 4 and today["remaining"] == 5
    texts = " ".join(g["text"] for g in a["guidance"])
    assert "Achieve ₹70,000 more to reach your minimum target of this month" in texts
    assert "Make 5 more calls today" in texts

    assert [t["agent"]["id"] for t in report["top"]] == [ravi.pk, asha.pk]
    assert report["summary"]["periods"]["month"]["sales"]["achieved"] == 110000
    assert "the team" in " ".join(g["text"] for g in report["summary"]["guidance"]).lower()


def test_an_agent_without_a_target_is_told_so(ravi):
    card = T.build([ravi])["agents"][0]
    assert card["has_target"] is False
    assert card["periods"]["month"]["sales"]["pct"] is None
    assert "No target set" in card["guidance"][0]["text"]


def test_admin_sets_targets_and_sees_everyone(admin, asha, ravi):
    api = _api(admin)
    r = api.put(f"/api/v1/reports/targets/agents/{asha.pk}/",
                {"monthly_sales": "250000", "daily_calls": 50, "weekly_sales": ""}, format="json")
    assert r.status_code == 200 and r.json()["monthly_sales"] == 250000.0 and r.json()["weekly_sales"] is None
    assert api.put(f"/api/v1/reports/targets/agents/{asha.pk}/", {"daily_calls": 2.5}, format="json").status_code == 400
    assert api.put(f"/api/v1/reports/targets/agents/{asha.pk}/", {"monthly_sales": -1}, format="json").status_code == 400

    r = api.post("/api/v1/reports/targets/bulk/", {"agent_ids": [asha.pk, ravi.pk], "monthly_calls": 1200},
                 format="json")
    assert r.json()["updated"] == 2
    assert AgentTarget.objects.get(agent=asha).monthly_sales == Decimal("250000.00")  # untouched by bulk
    assert AgentTarget.objects.get(agent=ravi).monthly_calls == 1200

    data = api.get("/api/v1/reports/targets/").json()
    assert data["scope"] == "all"
    assert {c["agent"]["id"] for c in data["agents"]} >= {asha.pk, ravi.pk}


def test_an_agent_sees_only_their_own_and_cannot_set_targets(asha, ravi):
    api = _api(asha)
    data = api.get("/api/v1/reports/targets/").json()
    assert data["scope"] == "own" and [c["agent"]["id"] for c in data["agents"]] == [asha.pk]
    me = api.get("/api/v1/reports/targets/me/").json()
    assert me["agent"]["id"] == asha.pk and "guidance" in me
    assert api.put(f"/api/v1/reports/targets/agents/{asha.pk}/", {"monthly_sales": 1}, format="json").status_code == 403
    assert api.post("/api/v1/reports/targets/bulk/", {"agent_ids": [ravi.pk]}, format="json").status_code == 403


def test_dashboard_settings(admin, asha):
    api = _api(admin)
    assert api.get("/api/v1/reports/dashboard-settings/").json() == {"conversion_display": "both", "year_start_month": 4}
    r = api.patch("/api/v1/reports/dashboard-settings/", {"conversion_display": "value", "year_start_month": 1},
                  format="json")
    assert r.json() == {"conversion_display": "value", "year_start_month": 1}
    assert api.patch("/api/v1/reports/dashboard-settings/", {"conversion_display": "x"}, format="json").status_code == 400
    assert _api(asha).patch("/api/v1/reports/dashboard-settings/", {"conversion_display": "both"},
                            format="json").status_code == 403
    assert _api(asha).get("/api/v1/reports/dashboard-settings/").json()["conversion_display"] == "value"
    # Restore for other tests sharing the tenant row.
    api.patch("/api/v1/reports/dashboard-settings/", {"conversion_display": "both", "year_start_month": 4}, format="json")


def test_dashboard_stats_include_the_value_won(admin, asha):
    _convert(asha, "42000")
    data = _api(admin).get("/api/v1/leads/stats/").json()
    assert data["total"]["won_value"] >= 42000


def test_the_pipeline_shows_non_conversations_as_attempted(admin, asha):
    from apps.calls.models import CallDisposition

    dropped = CallDisposition.objects.filter(slug="call_dropped").first() or CallDisposition.objects.create(
        name="Call dropped", slug="call_dropped", category="connected")
    Lead.objects.create(name="A", phone="+919800000011", status=LeadStatus.CONTACTED, last_disposition=dropped)
    Lead.objects.create(name="B", phone="+919800000012", status=LeadStatus.CONTACTED)
    from django.core.cache import cache

    cache.clear()
    from unittest.mock import patch

    with patch("apps.core.permissions.HasFeatureAccess.has_permission", return_value=True):
        resp = _api(admin).get("/api/v1/reports/conversion-funnel/?current=1")
    assert resp.status_code == 200, resp.content[:300]
    data = resp.json()
    stages = {s["status"]: s["count"] for s in data["pipeline"]}
    assert stages["contacted"] == 1 and stages["attempted"] >= 1
