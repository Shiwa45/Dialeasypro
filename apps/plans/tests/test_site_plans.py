"""
Matching Growth and Enterprise to dialsathi.com: only those plans change, add-ons
are switched off, and workspaces already on them keep everything they had.
"""
from decimal import Decimal

import pytest
from django.core.cache import cache
from django.db import connection

from apps.core.constants import FeatureKey as F
from apps.plans import site_plans
from apps.plans.models import Plan, PlanFeature, Subscription, TenantEntitlement
from apps.tenants.models import Tenant

pytestmark = pytest.mark.django_db


@pytest.fixture
def setup():
    connection.set_schema_to_public()
    growth, _ = Plan.objects.update_or_create(slug="growth", defaults={
        "name": "Growth", "price_yearly": Decimal("23990"), "max_agents": 20, "max_leads": 25000})
    starter, _ = Plan.objects.update_or_create(slug="starter", defaults={"name": "Starter", "max_agents": 5})
    for key in (F.BULK_WHATSAPP, F.META_LEAD_ADS, F.AI_CALL_INSIGHTS, F.LEAD_IMPORT):
        PlanFeature.objects.update_or_create(plan=growth, feature_key=key, defaults={"is_enabled": True})
    PlanFeature.objects.update_or_create(plan=starter, feature_key=F.BULK_WHATSAPP, defaults={"is_enabled": True})
    tenant = Tenant.objects.get(schema_name="test_tenant")
    tenant.plan = growth
    tenant.max_agents_override = tenant.max_leads_override = tenant.max_queues_override = None
    tenant.save()
    Subscription.objects.filter(tenant=tenant).delete()
    Subscription.objects.create(tenant=tenant, plan=growth, status="active")
    TenantEntitlement.objects.filter(tenant=tenant).delete()
    # One feature this workspace was already denied: that decision stands.
    TenantEntitlement.objects.create(tenant=tenant, feature_key=F.META_LEAD_ADS, is_enabled=False)
    cache.clear()
    yield growth, starter, tenant
    connection.set_schema("test_tenant")


def _on(plan):
    return {pf.feature_key for pf in PlanFeature.objects.filter(plan=plan, is_enabled=True)}


def test_dry_run_changes_nothing(setup):
    growth, _, tenant = setup
    site_plans.match(apply=False, log=lambda *_: None)
    growth.refresh_from_db()
    assert growth.price_yearly == Decimal("23990") and F.BULK_WHATSAPP in _on(growth)
    assert not TenantEntitlement.objects.filter(tenant=tenant, is_enabled=True).exists()


def test_apply_matches_the_site_and_keeps_existing_workspaces_whole(setup):
    growth, starter, tenant = setup
    site_plans.match(apply=True, log=lambda *_: None)

    growth.refresh_from_db()
    assert (growth.price_yearly, growth.price_monthly) == (Decimal("13999"), Decimal("1167"))
    assert (growth.max_agents, growth.max_leads, growth.max_queues) == (10, 100000, 3)
    on = _on(growth)
    assert F.BULK_WHATSAPP not in on and F.AI_CALL_INSIGHTS not in on and F.META_LEAD_ADS not in on
    assert {F.AUTO_DIALER, F.AGENT_MONITORING, F.LEAD_IMPORT, F.LOGIN_REPORTS} <= on

    enterprise = Plan.objects.get(slug="enterprise")  # created: it wasn't there
    assert {F.AI_CALL_INSIGHTS, F.LOGIN_REPORTS} <= _on(enterprise) and F.BULK_WHATSAPP not in _on(enterprise)

    # Starter is not on the site: untouched, not deleted.
    starter.refresh_from_db()
    assert starter.max_agents == 5 and F.BULK_WHATSAPP in _on(starter)

    # The workspace keeps what the plan took away…
    kept = set(TenantEntitlement.objects.filter(tenant=tenant, is_enabled=True).values_list("feature_key", flat=True))
    assert {F.BULK_WHATSAPP, F.AI_CALL_INSIGHTS} <= kept
    # …but a feature it was already denied stays denied.
    assert not TenantEntitlement.objects.get(tenant=tenant, feature_key=F.META_LEAD_ADS).is_enabled
    tenant.refresh_from_db()
    assert tenant.max_agents_override == 20          # had 20 seats, the plan now has 10
    assert tenant.max_leads_override is None          # 25,000 → 1 lakh is more room, no override
    assert tenant.max_queues_override == site_plans.UNLIMITED  # queues were unlimited


def test_running_it_twice_changes_nothing_more(setup):
    site_plans.match(apply=True, log=lambda *_: None)
    counts = site_plans.match(apply=True, log=lambda *_: None)
    assert counts["fields"] == counts["features_on"] == counts["features_off"] == counts["kept"] == 0
