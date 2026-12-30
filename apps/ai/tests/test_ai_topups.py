"""Minutes added to one workspace from the super admin count on top of its monthly allowance, for one month."""
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.db import connection

from apps.ai import minutes
from apps.plans.models import Plan, Subscription
from apps.tenants.models import AIMinutesTopUp, Tenant

pytestmark = pytest.mark.django_db


@pytest.fixture
def tenant():
    connection.set_schema_to_public()
    plan, _ = Plan.objects.update_or_create(slug="growth", defaults={"name": "Growth", "ai_minutes_per_month": 100})
    t = Tenant.objects.get(schema_name="test_tenant")
    t.ai_minutes_override = None
    t.plan = plan
    t.save()
    Subscription.objects.filter(tenant=t).delete()
    Subscription.objects.create(tenant=t, plan=plan, status="active")
    AIMinutesTopUp.objects.filter(tenant=t).delete()
    connection.set_schema("test_tenant")
    cache.clear()
    return t


def test_top_ups_add_to_this_month_only(tenant):
    assert minutes.allowance() == 100
    AIMinutesTopUp.objects.create(tenant=tenant, minutes=250)
    AIMinutesTopUp.objects.create(tenant=tenant, minutes=40, month="2099-01")  # another month
    st = minutes.state()
    assert (st["allowance"], st["plan_allowance"], st["added"]) == (350, 100, 250)


def test_an_override_is_topped_up_too(tenant):
    connection.set_schema_to_public()
    tenant.ai_minutes_override = 0  # "none included"
    tenant.save()
    AIMinutesTopUp.objects.create(tenant=tenant, minutes=60)
    connection.set_schema("test_tenant")
    assert minutes.allowance() == 60


def test_unlimited_stays_unlimited(tenant):
    connection.set_schema_to_public()
    Plan.objects.filter(slug="growth").update(ai_minutes_per_month=None)
    AIMinutesTopUp.objects.create(tenant=tenant, minutes=60)
    connection.set_schema("test_tenant")
    cache.clear()
    assert minutes.allowance() is None and minutes.state()["added"] == 60


def test_admin_add_minutes_page(client, tenant):
    from django.contrib.auth.models import User
    from django.urls import NoReverseMatch, reverse, set_urlconf

    connection.set_schema_to_public()
    try:
        url = reverse("admin:tenants_tenant_detail_add_ai_minutes", args=[tenant.pk], urlconf="config.urls_public")
    except NoReverseMatch:
        pytest.skip("admin URLs are only in the public urlconf")
    set_urlconf("config.urls_public")
    try:
        user = User.objects.create_superuser("boss", "boss@x.test", "Pw@12345678")
        client.defaults["HTTP_HOST"] = "api.unknown-host.test"
        client.force_login(user)
        assert "Add AI call summary minutes" in client.get(url).content.decode()
        assert client.post(url, {"minutes": "0", "month": ""}).status_code == 200  # refused, form again
        resp = client.post(url, {"minutes": "500", "month": "", "note": "INV/2026-27/0007"})
        assert resp.status_code == 302
        top = AIMinutesTopUp.objects.get(tenant=tenant)
        assert top.minutes == 500 and top.month == minutes.this_month() and top.added_by == "boss"
    finally:
        set_urlconf(None)
        connection.set_schema("test_tenant")
