"""
Outreach as a plan feature / add-on, and blocking a number on WhatsApp.
"""
import importlib
from unittest.mock import MagicMock, patch

import pytest
from django.apps import apps as django_apps
from django.db import connection
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.authentication.models import Agent
from apps.communications import blocking
from apps.communications.models import WhatsAppBlockedNumber, WhatsAppConfig, WhatsAppMessage
from apps.communications.providers.whatsapp import (
    MetaCloudProvider, MockWhatsAppProvider, WhatsAppBlockedError,
)
from apps.communications.views import (
    WhatsAppBlockedListView, WhatsAppInboxSummaryView, WhatsAppInboxThreadView,
    WhatsAppInboxView, WhatsAppUnblockView,
)
from apps.core.constants import AgentRole, FeatureKey, ModuleKey
from apps.leads.models import Lead

pytestmark = pytest.mark.django_db

migration = importlib.import_module("apps.plans.migrations.0006_outreach_feature")


def _call(view, user, method="get", data=None, features=(FeatureKey.OUTREACH,), **kw):
    req = getattr(APIRequestFactory(), method)("/x/", data or {}, format="json")
    req.has_feature = lambda key: key in features
    force_authenticate(req, user=user)
    resp = view.as_view()(req, **kw)
    resp.render()
    return resp


@pytest.fixture
def admin():
    return Agent.objects.create_tenant_admin(email="adm@x.com", name="Adm", password="Pw@12345678")


@pytest.fixture
def agent():
    return Agent.objects.create_agent(email="ag@x.com", name="Ag", password="Pw@12345678", role=AgentRole.AGENT)


# ---- The Outreach gate ------------------------------------------------

def test_outreach_is_a_sellable_module():
    assert ModuleKey.FEATURES[ModuleKey.OUTREACH] == [FeatureKey.OUTREACH]
    assert FeatureKey.OUTREACH in FeatureKey.ALL


def test_inbox_is_refused_without_outreach_and_the_badge_is_just_empty(admin):
    assert _call(WhatsAppInboxView, admin, features=()).status_code == 402
    summary = _call(WhatsAppInboxSummaryView, admin, features=())
    assert summary.status_code == 200 and summary.data["locked"] is True
    assert summary.data["unread_conversations"] == 0
    assert _call(WhatsAppInboxView, admin).status_code == 200


def test_feature_required_checks_its_own_key_even_when_the_view_names_another():
    from apps.core.permissions import feature_required

    perm = feature_required(FeatureKey.OUTREACH)()
    view = MagicMock(required_feature=FeatureKey.FOLLOW_UP_AUTOMATION)
    req = MagicMock()
    req.has_feature = lambda key: key == FeatureKey.FOLLOW_UP_AUTOMATION
    from apps.core.exceptions import FeatureNotEnabledException

    with pytest.raises(FeatureNotEnabledException):
        perm.has_permission(req, view)
    req.has_feature = lambda key: key == FeatureKey.OUTREACH
    assert perm.has_permission(req, view) is True


def test_migration_puts_outreach_on_top_plans_and_keeps_it_for_whatsapp_users():
    from apps.plans.models import Plan, PlanFeature, Subscription, TenantEntitlement
    from apps.tenants.models import Tenant

    # A connected WhatsApp number in the test tenant's schema.
    WhatsAppConfig.objects.create(label="Main", provider="mock", is_active=True)

    connection.set_schema_to_public()
    try:
        plans = {s: Plan.objects.get_or_create(slug=s, defaults={"name": s.title()})[0]
                 for s in ("starter", "growth", "business", "enterprise")}
        PlanFeature.objects.filter(feature_key="outreach").delete()
        tenant = Tenant.objects.get(schema_name="test_tenant")
        TenantEntitlement.objects.filter(tenant=tenant, feature_key="outreach").delete()
        Subscription.objects.filter(tenant=tenant).delete()
        Subscription.objects.create(tenant=tenant, plan=plans["growth"], status="active")

        migration.add_feature(django_apps, None)
        migration.add_feature(django_apps, None)  # idempotent

        rows = {r.plan.slug: r.is_enabled for r in
                PlanFeature.objects.filter(feature_key="outreach", plan__in=plans.values())}
        assert rows == {"starter": False, "growth": False, "business": True, "enterprise": True}
        kept = TenantEntitlement.objects.get(tenant=tenant, feature_key="outreach")
        assert kept.is_enabled and kept.module_key == "outreach"

        Subscription.objects.filter(tenant=tenant).delete()
        kept.delete()
    finally:
        connection.set_schema("test_tenant")


def test_migration_gives_nothing_to_a_growth_tenant_without_whatsapp():
    from apps.plans.models import Plan, Subscription, TenantEntitlement
    from apps.tenants.models import Tenant

    WhatsAppConfig.objects.all().delete()
    connection.set_schema_to_public()
    try:
        growth = Plan.objects.get_or_create(slug="growth", defaults={"name": "Growth"})[0]
        tenant = Tenant.objects.get(schema_name="test_tenant")
        TenantEntitlement.objects.filter(tenant=tenant, feature_key="outreach").delete()
        Subscription.objects.filter(tenant=tenant).delete()
        Subscription.objects.create(tenant=tenant, plan=growth, status="active")
        migration.add_feature(django_apps, None)
        assert not TenantEntitlement.objects.filter(tenant=tenant, feature_key="outreach").exists()
        Subscription.objects.filter(tenant=tenant).delete()
    finally:
        connection.set_schema("test_tenant")


# ---- Blocking -----------------------------------------------------------

def test_block_and_unblock_through_the_api(admin):
    resp = _call(WhatsAppBlockedListView, admin, "post", {"phone": "98123 00777", "reason": "spam"})
    assert resp.status_code == 201, resp.data
    assert resp.data["phone"] == "+919812300777"
    assert resp.data["on_whatsapp"] is None  # no Meta number connected
    assert blocking.is_blocked("+919812300777")
    assert [r["phone"] for r in _call(WhatsAppBlockedListView, admin).data["results"]] == ["+919812300777"]

    assert _call(WhatsAppUnblockView, admin, "post", {"phone": "9812300777"}).status_code == 200
    assert not blocking.is_blocked("9812300777")
    assert _call(WhatsAppUnblockView, admin, "post", {"phone": "9812300777"}).status_code == 404


def test_agents_cannot_block(agent):
    assert _call(WhatsAppBlockedListView, agent, "post", {"phone": "9812300777"}).status_code == 403


def test_a_bad_number_is_refused(admin):
    assert _call(WhatsAppBlockedListView, admin, "post", {"phone": "12"}).status_code == 400


def test_nothing_is_sent_to_a_blocked_number():
    blocking.block("+919812300888")
    with pytest.raises(WhatsAppBlockedError):
        MockWhatsAppProvider().send_text("+919812300888", "hi")
    with pytest.raises(WhatsAppBlockedError):
        MetaCloudProvider({"access_token": "t", "phone_number_id": "1"}).send_template("9812300888", "x", [])
    assert MockWhatsAppProvider().send_text("+919812300889", "hi")  # others unaffected


def test_messages_from_a_blocked_number_are_dropped():
    from apps.integrations.meta_whatsapp import process_payload
    from apps.integrations.tests import meta_whatsapp_payloads as payloads

    cfg = WhatsAppConfig.objects.create(
        label="Meta", provider="meta_cloud", is_active=True, inbound_enabled=True,
        credentials={"access_token": "t", "phone_number_id": payloads.PHONE_NUMBER_ID},
    )
    payload = payloads.text_message(text="hello")
    sender = payload["entry"][0]["changes"][0]["value"]["messages"][0]["from"]
    with patch("apps.communications.blocking.requests.request") as call:
        call.return_value = MagicMock(status_code=200, json=lambda: {"block_users": {"added_users": []}})
        row = blocking.block(sender, wa_id=sender)
    assert row.meta_result == {str(cfg.pk): "ok"}
    method, url = call.call_args.args[:2]
    assert method == "POST" and url.endswith(f"/{payloads.PHONE_NUMBER_ID}/block_users")

    summary = process_payload(payload, cfg)
    assert summary["blocked"] == 1
    assert not WhatsAppMessage.objects.exists()


def test_meta_refusal_is_recorded_and_the_crm_block_holds():
    WhatsAppConfig.objects.create(
        label="Meta", provider="meta_cloud", is_active=True,
        credentials={"access_token": "t", "phone_number_id": "555"},
    )
    refusal = MagicMock(status_code=400, json=lambda: {"error": {"message": "outside 24h window"}})
    with patch("apps.communications.blocking.requests.request", return_value=refusal):
        row = blocking.block("+919812300999")
    info = blocking.describe(row)
    assert info["on_whatsapp"] is False and info["whatsapp_errors"] == ["outside 24h window"]
    assert blocking.is_blocked("+919812300999")


def test_the_thread_says_whether_the_number_is_blocked(admin):
    lead = Lead.objects.create(name="Asha", phone="+919812300501")
    WhatsAppMessage.objects.create(lead=lead, direction="inbound", content="hi", status="received")
    assert _call(WhatsAppInboxThreadView, admin, lead_id=lead.pk).data["blocked"] is False
    blocking.block(lead.phone)
    assert _call(WhatsAppInboxThreadView, admin, lead_id=lead.pk).data["blocked"] is True


def test_an_agent_adding_a_lead_keeps_it_even_naming_someone_else(agent, admin):
    from apps.leads.views import LeadListCreateView

    resp = _call(LeadListCreateView, agent, "post",
                 {"name": "New One", "phone": "9812300601", "assigned_to": admin.pk})
    assert resp.status_code == 201, resp.data
    assert Lead.objects.get(phone="+919812300601").assigned_to_id == agent.pk
