"""
Creating a workspace from the super admin: the chosen plan and status are
kept (they were replaced by a Starter trial), the welcome e-mail goes after
the commit, and default call outcomes can be (re)loaded from the tenant page.
"""
from unittest.mock import patch

import pytest
from django.db import connection

from apps.plans.models import Plan, Subscription
from apps.tenants import signals
from apps.tenants.models import Tenant

pytestmark = pytest.mark.django_db


@pytest.fixture
def tenant():
    connection.set_schema_to_public()
    t = Tenant.objects.get(schema_name="test_tenant")
    yield t
    connection.set_schema("test_tenant")


def test_the_chosen_plan_and_active_status_are_kept(tenant):
    growth, _ = Plan.objects.get_or_create(slug="growth", defaults={"name": "Growth"})
    Plan.objects.get_or_create(slug="starter", defaults={"name": "Starter"})
    Subscription.objects.filter(tenant=tenant).delete()
    tenant.plan, tenant.subscription_status = growth, "active"
    signals._start_trial_unless_active(tenant, 14)
    assert tenant.subscription_status == "active"          # not turned into a trial
    signals._create_default_subscription(tenant)
    sub = Subscription.objects.get(tenant=tenant)
    assert sub.plan == growth and sub.status == "active"
    assert Tenant.objects.get(pk=tenant.pk).plan == growth


def test_self_signup_still_gets_a_starter_trial(tenant):
    starter, _ = Plan.objects.get_or_create(slug="starter", defaults={"name": "Starter"})
    Subscription.objects.filter(tenant=tenant).delete()
    Tenant.objects.filter(pk=tenant.pk).update(plan=None)
    tenant.refresh_from_db()
    tenant.subscription_status = "trial"
    signals._create_default_subscription(tenant)
    sub = Subscription.objects.get(tenant=tenant)
    assert sub.plan == starter and sub.status == "trial"


def test_the_welcome_email_is_queued_after_commit(tenant, django_capture_on_commit_callbacks):
    with patch("apps.tenants.tasks.send_tenant_welcome_email.apply_async") as send:
        with django_capture_on_commit_callbacks(execute=False) as callbacks:
            signals._queue_welcome_email(tenant)
        assert send.call_count == 0 and len(callbacks) == 1
        callbacks[0]()
        assert send.call_count == 1


def test_default_dispositions_can_be_loaded_from_the_tenant_page(tenant):
    from django.contrib import admin
    from django_tenants.utils import schema_context

    from apps.calls.models import CallDisposition

    with schema_context("test_tenant"):
        CallDisposition.objects.all().delete()
    model_admin = admin.site._registry[Tenant]
    result = model_admin._load_dispositions(tenant)
    assert result["before"] == 0 and result["after"] > 5
    with schema_context("test_tenant"):
        assert CallDisposition.objects.filter(slug="interested").exists()
