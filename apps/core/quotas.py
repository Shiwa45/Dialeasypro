"""
TeleCRM Backend — apps/core/quotas.py

Plan capacity enforcement for resources created outside a request context
(webhooks, Celery tasks, management commands) as well as inside one.

Feature *flags* answer "may this tenant use X at all?" (see permissions.py).
Quotas answer "has this tenant used up their allowance of X?" — Plan.max_leads,
max_leads_per_day, storage_gb, etc.

Counts are cached briefly. A quota is a soft ceiling: admitting a handful of
extra rows under concurrency is fine, refusing a paying tenant is not.
"""
import logging
from datetime import date

from django.core.cache import cache
from django.db import connection
from django.utils import timezone

from apps.core.constants import CacheTimeout, SubscriptionStatus
from apps.core.exceptions import PlanLimitExceededException

logger = logging.getLogger(__name__)

# Counts are re-read at most this often. Short enough to stop runaway ingestion,
# long enough that a webhook burst doesn't COUNT(*) the leads table per lead.
COUNT_TTL = 60


def current_plan():
    """
    The active Plan for the tenant of the CURRENT database schema, or None.

    Reuses the same `tenant_plan_id:{schema}` cache key as
    TenantFeatureFlagMiddleware, so `invalidate_cache()` clears both.
    """
    schema = connection.schema_name
    if not schema or schema == "public":
        return None

    cache_key = f"tenant_plan_id:{schema}"
    plan_id = cache.get(cache_key)

    if plan_id is None:
        from apps.plans.models import Subscription
        from apps.tenants.models import Tenant

        try:
            tenant = Tenant.objects.get(schema_name=schema)
        except Tenant.DoesNotExist:
            return None

        subscription = (
            Subscription.objects.filter(
                tenant=tenant, status__in=SubscriptionStatus.ACTIVE_STATUSES
            )
            .select_related("plan")
            .first()
        )
        plan = subscription.plan if subscription else None
        cache.set(cache_key, plan.pk if plan else 0, timeout=CacheTimeout.FEATURE_FLAGS)
        return plan

    if not plan_id:
        return None

    from apps.plans.models import Plan
    return Plan.objects.filter(pk=plan_id).first()


def current_tenant():
    """
    The Tenant row for the current schema, or None in the public schema.

    Not cached: this is read on seat changes, which happen a handful of times
    in a tenant's life. A stale cap here would be a support ticket — "I raised
    their limit and it still refuses" — for no measurable gain.
    """
    schema = connection.schema_name
    if not schema or schema == "public":
        return None

    from apps.tenants.models import Tenant

    return Tenant.objects.filter(schema_name=schema).first()


def agent_limit() -> int | None:
    """
    How many ACTIVE agents this tenant may have. None = no cap.

    The tenant's own override wins over the plan, so a seat count can be sold,
    raised or frozen for one customer from the super admin without inventing a
    new plan for them. 0 is a real answer — "no further agents" — which is why
    the override is nullable rather than defaulting to zero.
    """
    tenant = current_tenant()
    if tenant is not None and tenant.max_agents_override is not None:
        return tenant.max_agents_override

    plan = current_plan()
    # A plan with max_agents unset (or 0) is not a plan that allows nobody in;
    # it is one that never said, and seats are then unlimited.
    return getattr(plan, "max_agents", None) or None


def active_agent_count() -> int:
    """Agents currently holding a seat. Deactivated agents do not."""
    from apps.authentication.models import Agent

    return Agent.objects.filter(is_active=True).count()


def agent_quota_error(count: int = 1) -> PlanLimitExceededException | None:
    """
    The exception to raise if `count` more active agents would breach the cap,
    else None.

    Unlike the lead quota, this does not fail open on an unexpected error: the
    callers used to swallow every exception around this check, so anything
    going wrong silently handed out a free seat.
    """
    limit = agent_limit()
    if limit is None:
        return None

    current = active_agent_count()
    if current + count > limit:
        return PlanLimitExceededException(
            limit_type="agents", current=current, max_allowed=limit,
        )
    return None


def enforce_agent_quota(count: int = 1):
    """Raise PlanLimitExceededException (402) if the seat cap would be breached."""
    if exc := agent_quota_error(count):
        raise exc


def queue_limit() -> int | None:
    """Active call queues this tenant may have. None = no cap (the tenant override wins)."""
    tenant = current_tenant()
    if tenant is not None and getattr(tenant, "max_queues_override", None) is not None:
        return tenant.max_queues_override
    return getattr(current_plan(), "max_queues", None) or None


def enforce_queue_quota(count: int = 1):
    """Raise PlanLimitExceededException (402) if `count` more active queues would breach the cap."""
    limit = queue_limit()
    if limit is None:
        return
    from apps.leads.models import CallQueue

    current = CallQueue.objects.filter(is_active=True).count()
    if current + count > limit:
        raise PlanLimitExceededException(limit_type="queues", current=current, max_allowed=limit)


def lead_limit(plan=None) -> int | None:
    """
    How many ACTIVE leads this tenant may hold. None = no cap.

    The tenant's own override (super admin → Tenant → "Total lead cap
    (override)") wins over the plan, so one customer can be given more room
    without raising the cap for everyone on the same plan.
    """
    tenant = current_tenant()
    if tenant is not None and tenant.max_leads_override is not None:
        return tenant.max_leads_override or None
    if plan is None:
        plan = current_plan()
    return getattr(plan, "max_leads", None) or None


def _lead_counts() -> tuple[int, int]:
    """(total non-deleted leads, leads created today) — cached for COUNT_TTL."""
    schema = connection.schema_name
    today = timezone.localdate()

    total_key = f"quota:leads_total:{schema}"
    today_key = f"quota:leads_today:{schema}:{today.isoformat()}"

    total = cache.get(total_key)
    today_count = cache.get(today_key)

    if total is None or today_count is None:
        from apps.leads.models import Lead

        if total is None:
            total = Lead.objects.filter(is_deleted=False).count()
            cache.set(total_key, total, timeout=COUNT_TTL)
        if today_count is None:
            today_count = Lead.objects.filter(created_at__date=today).count()
            cache.set(today_key, today_count, timeout=COUNT_TTL)

    return int(total), int(today_count)


def lead_quota_error(count: int = 1) -> PlanLimitExceededException | None:
    """
    Return the exception to raise if creating `count` more leads would breach
    the plan, else None. Callers that must not blow up (webhooks) inspect this
    instead of catching.

    Tenants with no resolvable plan are not throttled — refusing their leads
    would be worse than admitting them.
    """
    plan = current_plan()
    if plan is None:
        return None

    total, today = _lead_counts()

    cap = lead_limit(plan)
    if cap and total + count > cap:
        return PlanLimitExceededException(
            limit_type="total leads", current=total, max_allowed=cap
        )
    if plan.max_leads_per_day and today + count > plan.max_leads_per_day:
        return PlanLimitExceededException(
            limit_type="leads per day", current=today, max_allowed=plan.max_leads_per_day
        )
    return None


def enforce_lead_quota(count: int = 1):
    """Raise PlanLimitExceededException (402) if the lead caps would be breached."""
    if exc := lead_quota_error(count):
        raise exc


def note_leads_created(n: int = 1):
    """
    Nudge the cached counters after creating leads, so a burst inside one TTL
    window still converges on the cap instead of sailing past it.
    """
    schema = connection.schema_name
    today = timezone.localdate()
    for key in (f"quota:leads_total:{schema}", f"quota:leads_today:{schema}:{today.isoformat()}"):
        try:
            if cache.get(key) is not None:
                cache.incr(key, n)
        except ValueError:
            # Key expired between the get and the incr — next read recomputes.
            pass


def lead_allowance_detail() -> dict:
    """
    The tenant's lead caps in plain numbers, for screens and error messages:
    total active leads (plan or the tenant's override) and leads created today.
    Each part is {"limit", "used", "remaining"}; limit/remaining are None when
    uncapped. `blocked_by` names the cap that stops the next lead, if any.
    """
    plan = current_plan()
    total, today = _lead_counts()
    total_cap = lead_limit(plan) if plan is not None else None
    daily_cap = (getattr(plan, "max_leads_per_day", None) or None) if plan is not None else None

    def part(cap, used):
        return {"limit": cap, "used": used, "remaining": None if cap is None else max(cap - used, 0)}

    detail = {
        "total": part(total_cap, total),
        "today": part(daily_cap, today),
        "plan": getattr(plan, "name", None),
        "overridden": bool(current_tenant() and current_tenant().max_leads_override is not None),
    }
    remaining = [p["remaining"] for p in (detail["total"], detail["today"]) if p["remaining"] is not None]
    detail["can_add"] = None if not remaining else min(remaining)
    detail["blocked_by"] = (
        "total" if detail["total"]["remaining"] == 0
        else "today" if detail["today"]["remaining"] == 0
        else None
    )
    return detail


def lead_limit_message(skipped: int, detail: dict | None = None) -> str:
    """Why rows were not imported, in words a client can act on."""
    detail = detail or lead_allowance_detail()
    t, d = detail["total"], detail["today"]
    room = []
    if t["limit"] is not None:
        room.append(f"{t['used']:,} of {t['limit']:,} total leads used (room for {t['remaining']:,})")
    if d["limit"] is not None:
        room.append(f"{d['used']:,} of {d['limit']:,} added today (room for {d['remaining']:,}; resets at midnight)")
    daily_binds = d["remaining"] is not None and (t["remaining"] is None or d["remaining"] < t["remaining"])
    advice = (
        "Import the rest tomorrow, or ask your account manager to raise the daily limit."
        if daily_binds else
        "Delete leads you no longer need, or ask your account manager to raise the total limit."
    )
    msg = f"Lead limit reached — {skipped:,} row(s) not imported."
    if room:
        msg += " Before this import: " + "; ".join(room) + "."
    return f"{msg} {advice}"


def remaining_lead_allowance() -> int | None:
    """
    How many more leads may be created right now (None = unlimited/no plan).
    Used by bulk paths (CSV import) to truncate rather than fail row-by-row.
    """
    plan = current_plan()
    if plan is None:
        return None

    total, today = _lead_counts()
    limits = []
    cap = lead_limit(plan)
    if cap:
        limits.append(cap - total)
    if plan.max_leads_per_day:
        limits.append(plan.max_leads_per_day - today)
    if not limits:
        return None
    return max(0, min(limits))
