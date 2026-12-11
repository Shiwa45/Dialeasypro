"""
A per-tenant total lead cap.

The total-leads cap came from the plan alone, so giving one customer more
room (financialway, full at the Growth plan's 40,002) meant raising it for
every tenant on Growth. `Tenant.max_leads_override`, set in the super admin,
wins over the plan for that tenant only.
"""
import pytest
from django.core.cache import cache
from django.db import connection

from apps.core.constants import SubscriptionStatus
from apps.core.exceptions import PlanLimitExceededException
from apps.core.quotas import enforce_lead_quota, lead_limit, remaining_lead_allowance
from apps.leads.models import Lead
from apps.plans.models import Plan, Subscription
from apps.tenants.models import Tenant

pytestmark = pytest.mark.django_db


@pytest.fixture
def tenant():
    t = Tenant.objects.get(schema_name=connection.schema_name)
    plan, _ = Plan.objects.get_or_create(
        slug="lead-cap-test", defaults={"name": "Lead Cap Test", "price_monthly": 999})
    plan.max_leads, plan.max_leads_per_day = 2, 100
    plan.save(update_fields=["max_leads", "max_leads_per_day"])
    Subscription.objects.filter(tenant=t).delete()
    Subscription.objects.create(tenant=t, plan=plan, status=SubscriptionStatus.ACTIVE)
    t.plan, t.max_leads_override = plan, None
    t.save(update_fields=["plan", "max_leads_override"])
    cache.clear()
    yield t
    t.max_leads_override = None
    t.save(update_fields=["max_leads_override"])
    cache.clear()


def _fill(n):
    for i in range(n):
        Lead.objects.create(name=f"L{i}", phone=f"+9198000000{i:02d}")
    cache.clear()


def test_plan_cap_applies_without_an_override(tenant):
    _fill(2)
    assert lead_limit() == 2 and remaining_lead_allowance() == 0
    with pytest.raises(PlanLimitExceededException):
        enforce_lead_quota(1)


def test_override_raises_the_cap_for_this_tenant_only(tenant):
    _fill(2)
    tenant.max_leads_override = 300000
    tenant.save(update_fields=["max_leads_override"])
    assert lead_limit() == 300000
    enforce_lead_quota(1)  # no longer refused
    # The daily cap still applies: 100 a day minus the 2 created today.
    assert remaining_lead_allowance() == 98
    assert Plan.objects.get(slug="lead-cap-test").max_leads == 2, "the plan itself is untouched"


def test_limits_detail_and_message(tenant):
    from apps.core.quotas import lead_allowance_detail, lead_limit_message

    _fill(2)
    d = lead_allowance_detail()
    assert d["total"] == {"limit": 2, "used": 2, "remaining": 0}
    assert d["today"] == {"limit": 100, "used": 2, "remaining": 98}
    assert d["blocked_by"] == "total" and d["can_add"] == 0 and d["overridden"] is False
    msg = lead_limit_message(5, d)
    assert "5 row(s) not imported" in msg and "2 of 2 total leads used" in msg
    assert "raise the total limit" in msg

    tenant.max_leads_override = 1000
    tenant.save(update_fields=["max_leads_override"])
    d = lead_allowance_detail()
    assert d["total"]["remaining"] == 998 and d["overridden"] is True and d["can_add"] == 98
    assert "raise the daily limit" in lead_limit_message(1, d)


def test_limits_endpoint_and_import_errors_are_visible(tenant):
    from rest_framework.test import APIRequestFactory, force_authenticate

    from apps.authentication.models import Agent
    from apps.leads.models import LeadImportJob
    from apps.leads.serializers import LeadImportJobSerializer
    from apps.leads.views import LeadLimitsView

    admin = Agent.objects.create_tenant_admin(email="lim@example.com", name="Lim", password="Pw@12345678")
    req = APIRequestFactory().get("/x/")
    force_authenticate(req, user=admin)
    data = LeadLimitsView.as_view()(req).data
    assert data["total"]["limit"] == 2 and "today" in data

    job = LeadImportJob(original_filename="a.csv", imported_by=admin,
                        row_errors=[{"row": 3, "data": "x", "error": "Invalid phone number: 12"}])
    assert LeadImportJobSerializer(job).data["row_errors"][0]["error"].startswith("Invalid phone")


def test_limits_url_is_routed(tenant):
    from django.urls import resolve, reverse

    url = reverse("api_leads:api_lead_limits", urlconf="config.urls")
    assert url.endswith("/leads/limits/")
    assert resolve(url, urlconf="config.urls").func.view_class.__name__ == "LeadLimitsView"
