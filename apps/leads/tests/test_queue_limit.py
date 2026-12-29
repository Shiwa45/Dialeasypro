"""A plan's (or the workspace's own) call-queue cap is enforced on create and on switching a queue back on."""
import pytest
from django.core.cache import cache
from django.db import connection

from apps.core.exceptions import PlanLimitExceededException
from apps.core.quotas import enforce_queue_quota, queue_limit
from apps.leads.models import CallQueue
from apps.plans.models import Plan, Subscription
from apps.tenants.models import Tenant

pytestmark = pytest.mark.django_db


@pytest.fixture
def capped():
    connection.set_schema_to_public()
    plan, _ = Plan.objects.update_or_create(slug="growth", defaults={"name": "Growth", "max_queues": 2})
    tenant = Tenant.objects.get(schema_name="test_tenant")
    tenant.max_queues_override = None
    tenant.save()
    Subscription.objects.filter(tenant=tenant).delete()
    Subscription.objects.create(tenant=tenant, plan=plan, status="active")
    connection.set_schema("test_tenant")
    cache.clear()
    return tenant


def test_the_plan_cap_counts_active_queues(capped):
    assert queue_limit() == 2
    CallQueue.objects.create(name="A")
    CallQueue.objects.create(name="B")
    CallQueue.objects.create(name="Old", is_active=False)
    with pytest.raises(PlanLimitExceededException):
        enforce_queue_quota()


def test_the_workspace_override_wins(capped):
    connection.set_schema_to_public()
    capped.max_queues_override = 5
    capped.save()
    connection.set_schema("test_tenant")
    cache.clear()
    assert queue_limit() == 5
