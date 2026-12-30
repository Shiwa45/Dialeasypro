"""
AI call summary minutes: a monthly allowance per plan (or per tenant).

    allowance = (Tenant.ai_minutes_override, else the plan's ai_minutes_per_month)
                + this month's top-ups (AIMinutesTopUp, added in the super admin)
                (None = unlimited, 0 = none; top-ups don't change "unlimited")
    used      = minutes charged this calendar month (AIMinutesUsage rows)

A call is charged once, when its recording is transcribed, rounded up to the
minute. A call that fails to transcribe is never charged, and transcribing it
again later does not charge it twice. When the allowance is used up, new
recordings wait (status "pending") until the 1st, or until more minutes are
added in the super admin; the backfill job then picks them up.
"""
from __future__ import annotations

import math
from datetime import date

from django.db import IntegrityError, transaction
from django.db.models import Sum
from django.utils import timezone


def this_month() -> str:
    return timezone.localdate().strftime("%Y-%m")


def _next_reset(today: date | None = None) -> date:
    today = today or timezone.localdate()
    return date(today.year + (today.month == 12), today.month % 12 + 1, 1)


def minutes_for(seconds: int) -> int:
    """Rounded up, and at least one."""
    return max(1, math.ceil((seconds or 0) / 60))


def base_allowance(tenant=None) -> int | None:
    """The monthly minutes before top-ups: the tenant's override, else the plan's. None = unlimited."""
    from apps.core.quotas import current_plan, current_tenant

    tenant = tenant if tenant is not None else current_tenant()
    if tenant is not None and tenant.ai_minutes_override is not None:
        return tenant.ai_minutes_override
    plan = current_plan()
    if plan is None and tenant is not None:
        plan = getattr(tenant, "plan", None)
    return getattr(plan, "ai_minutes_per_month", None)


def added(tenant=None, month: str | None = None) -> int:
    """Minutes topped up for this tenant this month."""
    from apps.core.quotas import current_tenant
    from apps.tenants.models import AIMinutesTopUp

    tenant = tenant if tenant is not None else current_tenant()
    if tenant is None or not tenant.pk:
        return 0
    return AIMinutesTopUp.objects.filter(tenant_id=tenant.pk, month=month or this_month()).aggregate(
        n=Sum("minutes"))["n"] or 0


def allowance(tenant=None) -> int | None:
    """Minutes this month for the current tenant, top-ups included. None = unlimited."""
    from apps.core.quotas import current_tenant

    tenant = tenant if tenant is not None else current_tenant()
    base = base_allowance(tenant)
    if base is None:
        return None
    return base + added(tenant)


def used(month: str | None = None) -> int:
    from apps.ai.models import AIMinutesUsage

    return AIMinutesUsage.objects.filter(month=month or this_month()).aggregate(
        n=Sum("minutes"))["n"] or 0


def state(tenant=None) -> dict:
    from apps.core.quotas import current_tenant

    tenant = tenant if tenant is not None else current_tenant()
    cap = allowance(tenant)
    base = base_allowance(tenant)
    extra = added(tenant)
    spent = used()
    return {
        "allowance": cap,
        "plan_allowance": base,
        "added": extra,
        "used": spent,
        "remaining": None if cap is None else max(0, cap - spent),
        "month": this_month(),
        "resets_on": _next_reset().isoformat(),
        "exhausted": cap is not None and spent >= cap,
    }


def already_charged(call_id) -> bool:
    from apps.ai.models import AIMinutesUsage

    return AIMinutesUsage.objects.filter(call_id=call_id).exists()


def exhausted_message(st: dict | None = None) -> str:
    st = st or state()
    d = date.fromisoformat(st["resets_on"])
    reset = f"{d.day} {d:%b}"
    if not st["allowance"]:
        return ("AI call summary minutes are not included in your plan. "
                "Ask DialSathi to add minutes; recordings will be summarised once they are.")
    return (f"This month's AI minutes are used up ({st['used']} of {st['allowance']}). "
            f"Recordings will be summarised when they renew on {reset}, or as soon as more minutes are added.")


def can_transcribe(call_id) -> tuple[bool, str]:
    """
    May this call be transcribed now? A call already charged (a re-run) always may.
    Returns (ok, reason when not).
    """
    if already_charged(call_id):
        return True, ""
    st = state()
    if st["exhausted"]:
        return False, exhausted_message(st)
    return True, ""


def charge(call, seconds: int):
    """Record the minutes a transcribed call used. Idempotent per call."""
    from apps.ai.models import AIMinutesUsage

    if already_charged(call.pk):
        return None
    try:
        with transaction.atomic():
            return AIMinutesUsage.objects.create(
                call=call, month=this_month(), seconds=seconds or 0, minutes=minutes_for(seconds),
            )
    except IntegrityError:  # charged by a parallel run
        return None
