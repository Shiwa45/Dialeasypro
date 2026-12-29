"""
The super admin home page: tenants, renewals, billing, platform usage and
system health — the numbers the platform owner checks every morning.

Everything is read-only. The slow parts (counting across every workspace
schema, pinging Celery) are cached for a few minutes.
"""
from __future__ import annotations

import json
import logging
import shutil
import time
from collections import OrderedDict
from datetime import date, datetime, timedelta
from decimal import Decimal

from django.conf import settings
from django.core.cache import cache
from django.db import connection
from django.db import transaction
from django.db.models import Count, Max, Q, Sum
from django.urls import reverse
from django.utils import timezone

logger = logging.getLogger(__name__)

EXPIRY_WINDOW_DAYS = 14
USAGE_CACHE = ("superadmin:dash:usage", 600)
HEALTH_CACHE = ("superadmin:dash:health", 60)


def _inr(value) -> str:
    from apps.billing.gst import inr

    v = Decimal(value or 0)
    if v >= 10**7:
        return f"₹{v / 10**7:.2f} Cr"
    if v >= 10**5:
        return f"₹{v / 10**5:.2f} L"
    return f"₹{inr(v).rsplit('.', 1)[0]}"


def _months(n: int, today: date) -> list[date]:
    first = today.replace(day=1)
    out = []
    for _ in range(n):
        out.insert(0, first)
        first = (first - timedelta(days=1)).replace(day=1)
    return out


def _tenant_url(t) -> str:
    return reverse("admin:tenants_tenant_change", args=[t.pk])


# ---- Tenants ----------------------------------------------------------------

def tenant_stats(today: date) -> dict:
    from apps.core.constants import SubscriptionStatus
    from apps.plans.models import Subscription
    from apps.tenants.models import Tenant

    tenants = Tenant.objects.exclude(schema_name="public")
    usable = Q(is_active=True, subscription_status__in=SubscriptionStatus.ACTIVE_STATUSES)
    month_start = today.replace(day=1)
    last_month_start = (month_start - timedelta(days=1)).replace(day=1)

    paid = tenants.filter(usable, subscription_status=SubscriptionStatus.ACTIVE).count()
    trial = tenants.filter(usable, subscription_status=SubscriptionStatus.TRIAL).count()
    blocked = tenants.exclude(usable).count()
    new_this = tenants.filter(created_at__date__gte=month_start).count()
    new_last = tenants.filter(created_at__date__gte=last_month_start, created_at__date__lt=month_start).count()

    # When each usable tenant's access ends: the trial end on a trial, else
    # the end of the paid period on its latest usable subscription.
    period_end = {
        s["tenant_id"]: s["end"] for s in (
            Subscription.objects.filter(status__in=SubscriptionStatus.ACTIVE_STATUSES)
            .values("tenant_id").annotate(end=Max("current_period_end"))
        )
    }
    expiring, expired_recently = [], []
    horizon = today + timedelta(days=EXPIRY_WINDOW_DAYS)
    for t in tenants.select_related("plan"):
        end = t.trial_ends_at if t.subscription_status == SubscriptionStatus.TRIAL else period_end.get(t.pk)
        if end is None:
            continue
        end_day = timezone.localtime(end).date() if hasattr(end, "tzinfo") else end
        row = {
            "name": t.company_name or t.schema_name, "schema": t.schema_name, "url": _tenant_url(t),
            "plan": getattr(t.plan, "name", "—"), "status": t.get_subscription_status_display(),
            "ends": end_day, "days": (end_day - today).days,
            "invoice_url": f"{reverse('admin:billing_invoice_add')}?tenant={t.pk}",
            "email": t.primary_contact_email,
        }
        if t.is_active and today <= end_day <= horizon:
            expiring.append(row)
        elif today - timedelta(days=30) <= end_day < today:
            expired_recently.append(row)
    expiring.sort(key=lambda r: r["ends"])
    expired_recently.sort(key=lambda r: r["ends"], reverse=True)

    plan_mix = list(
        tenants.filter(usable).values("plan__name").annotate(n=Count("id")).order_by("-n")
    )
    total_usable = sum(p["n"] for p in plan_mix) or 1
    for p in plan_mix:
        p["name"] = p.pop("plan__name") or "No plan"
        p["pct"] = round(p["n"] * 100 / total_usable)

    months = _months(6, today)
    signups = OrderedDict((m, 0) for m in months)
    for row in (tenants.filter(created_at__date__gte=months[0])
                .values_list("created_at", flat=True)):
        key = timezone.localtime(row).date().replace(day=1)
        if key in signups:
            signups[key] += 1

    recent = [
        {"name": t.company_name or t.schema_name, "schema": t.schema_name, "url": _tenant_url(t),
         "plan": getattr(t.plan, "name", "—"), "created": timezone.localtime(t.created_at).date(),
         "status": t.get_subscription_status_display()}
        for t in tenants.select_related("plan").order_by("-created_at")[:6]
    ]

    return {
        "total": tenants.count(), "paid": paid, "trial": trial, "blocked": blocked,
        "new_this_month": new_this, "new_last_month": new_last,
        "expiring": expiring[:12], "expiring_count": len(expiring),
        "expired_recently": expired_recently[:8],
        "plan_mix": plan_mix, "recent": recent,
        "signups_chart": json.dumps({
            "labels": [m.strftime("%b") for m in months],
            "datasets": [{"label": "New workspaces", "data": list(signups.values()),
                          "backgroundColor": "var(--color-primary-600)", "borderRadius": 6,
                          "maxBarThickness": 34}],
        }),
    }


# ---- Billing -----------------------------------------------------------------

def billing_stats(today: date) -> dict:
    from apps.billing.models import BillingDocument, Payment

    month_start = today.replace(day=1)
    invoices = BillingDocument.objects.filter(kind=BillingDocument.INVOICE).exclude(
        status=BillingDocument.CANCELLED)
    open_inv = invoices.filter(balance_due__gt=0).exclude(status=BillingDocument.DRAFT)
    overdue = open_inv.filter(due_date__lt=today)
    collected_month = Payment.objects.filter(paid_on__gte=month_start).aggregate(s=Sum("amount"))["s"] or 0
    invoiced_month = invoices.filter(issue_date__gte=month_start).exclude(
        status=BillingDocument.DRAFT).aggregate(s=Sum("total_amount"))["s"] or 0
    quotes = BillingDocument.objects.filter(kind=BillingDocument.QUOTATION,
                                            status__in=[BillingDocument.DRAFT, BillingDocument.SENT])

    months = _months(6, today)
    collected = OrderedDict((m, Decimal(0)) for m in months)
    for paid_on, amount in Payment.objects.filter(paid_on__gte=months[0]).values_list("paid_on", "amount"):
        collected[paid_on.replace(day=1)] += amount
    # Older Razorpay invoices paid online count too.
    try:
        from apps.plans.models import Invoice as RazorpayInvoice

        for paid_at, amount in (RazorpayInvoice.objects.filter(payment_status="paid", paid_at__date__gte=months[0])
                                .values_list("paid_at", "total_amount")):
            key = timezone.localtime(paid_at).date().replace(day=1)
            if key in collected:
                collected[key] += amount
    except Exception:  # noqa: BLE001
        pass

    overdue_rows = [
        {"number": d.number, "customer": d.customer_name, "balance": _inr(d.balance_due),
         "days": (today - d.due_date).days, "url": reverse("admin:billing_invoice_change", args=[d.pk])}
        for d in overdue.order_by("due_date")[:8]
    ]
    return {
        "collected_month": _inr(collected_month),
        "invoiced_month": _inr(invoiced_month),
        "outstanding": _inr(open_inv.aggregate(s=Sum("balance_due"))["s"] or 0),
        "outstanding_count": open_inv.count(),
        "overdue": _inr(overdue.aggregate(s=Sum("balance_due"))["s"] or 0),
        "overdue_count": overdue.count(),
        "quotes_open": quotes.count(),
        "quotes_value": _inr(quotes.aggregate(s=Sum("total_amount"))["s"] or 0),
        "overdue_rows": overdue_rows,
        "revenue_chart": json.dumps({
            "labels": [m.strftime("%b") for m in months],
            "datasets": [{"label": "Collected (₹)", "data": [float(v) for v in collected.values()],
                          "backgroundColor": "var(--color-primary-500)", "borderRadius": 6,
                          "maxBarThickness": 34}],
        }),
    }


# ---- Usage across every workspace (cached) -----------------------------------

def usage_stats(today: date) -> dict:
    cached = cache.get(USAGE_CACHE[0])
    if cached:
        return cached
    from apps.tenants.models import Tenant

    agents = leads = calls_today = calls_month = 0
    failed = []
    per_schema = {}  # schema → (active agents, leads, calls today); the Tenants list reads it
    tz = timezone.get_current_timezone()
    day_start = timezone.make_aware(datetime.combine(today, datetime.min.time()), tz)
    month_start = day_start.replace(day=1)
    start = time.monotonic()
    with connection.cursor() as cur:
        for schema in Tenant.objects.exclude(schema_name="public").values_list("schema_name", flat=True):
            q = connection.ops.quote_name(schema)
            try:
              with transaction.atomic():  # a savepoint: one broken schema doesn't abort the rest
                cur.execute(f"SELECT count(*) FROM {q}.authentication_agent WHERE is_active")
                a = cur.fetchone()[0]
                cur.execute(f"SELECT count(*) FROM {q}.leads_lead WHERE NOT is_deleted")
                n = cur.fetchone()[0]
                agents += a
                leads += n
                cur.execute(f"SELECT count(*) FILTER (WHERE started_at >= %s), count(*) "
                            f"FROM {q}.calls_calllog WHERE started_at >= %s", [day_start, month_start])
                t, m = cur.fetchone()
                calls_today += t
                calls_month += m
                per_schema[schema] = (a, n, t)
            except Exception:  # noqa: BLE001 — a broken schema must not hide the rest
                failed.append(schema)
    data = {
        "agents": f"{agents:,}", "leads": f"{leads:,}", "calls_today": f"{calls_today:,}",
        "calls_month": f"{calls_month:,}", "broken_schemas": failed, "per_schema": per_schema,
        "took_ms": int((time.monotonic() - start) * 1000),
        "as_of": timezone.localtime().strftime("%H:%M"),
    }
    cache.set(USAGE_CACHE[0], data, USAGE_CACHE[1])
    return data


def tenant_usage() -> dict:
    """{schema: (active agents, leads, calls today)} — shares usage_stats' 10-minute cache."""
    try:
        return usage_stats(timezone.localdate()).get("per_schema") or {}
    except Exception:  # noqa: BLE001 — a list column must not break the page
        logger.warning("[SuperAdmin] tenant usage failed", exc_info=True)
        return {}


# ---- System health (cached) ---------------------------------------------------

def _check(name, ok, detail, level=None):
    return {"name": name, "ok": ok, "detail": detail, "level": level or ("ok" if ok else "bad")}


def health() -> list[dict]:
    cached = cache.get(HEALTH_CACHE[0])
    if cached:
        return cached
    checks = []

    t0 = time.monotonic()
    try:
        with connection.cursor() as cur:
            cur.execute("SELECT 1")
        checks.append(_check("Database", True, f"{int((time.monotonic() - t0) * 1000)} ms"))
    except Exception as exc:  # noqa: BLE001
        checks.append(_check("Database", False, str(exc)[:80]))

    t0 = time.monotonic()
    try:
        cache.set("superadmin:ping", "1", 10)
        ok = cache.get("superadmin:ping") == "1"
        checks.append(_check("Cache (Redis)", ok, f"{int((time.monotonic() - t0) * 1000)} ms" if ok else "no answer"))
    except Exception as exc:  # noqa: BLE001
        checks.append(_check("Cache (Redis)", False, str(exc)[:80]))

    try:
        from config.celery import app as celery_app

        replies = celery_app.control.inspect(timeout=1.0).ping() or {}
        n = len(replies)
        checks.append(_check("Background workers", n > 0, f"{n} online" if n else "none answered"))
    except Exception as exc:  # noqa: BLE001
        checks.append(_check("Background workers", False, str(exc)[:80]))

    try:
        from django_celery_beat.models import PeriodicTask

        last = PeriodicTask.objects.filter(enabled=True).aggregate(m=Max("last_run_at"))["m"]
        if last is None:
            checks.append(_check("Scheduler (beat)", False, "no run recorded"))
        else:
            mins = int((timezone.now() - last).total_seconds() // 60)
            checks.append(_check("Scheduler (beat)", mins <= 15, f"last run {mins} min ago",
                                 "ok" if mins <= 15 else ("warn" if mins <= 60 else "bad")))
    except Exception as exc:  # noqa: BLE001
        checks.append(_check("Scheduler (beat)", False, str(exc)[:80]))

    try:
        import os

        root = str(getattr(settings, "MEDIA_ROOT", "") or "")
        usage = shutil.disk_usage(root if root and os.path.exists(root) else "/")
        pct = usage.used * 100 // usage.total
        free_gb = usage.free / 1024**3
        checks.append(_check("Disk", pct < 85, f"{pct}% used · {free_gb:.1f} GB free",
                             "ok" if pct < 85 else ("warn" if pct < 95 else "bad")))
    except Exception as exc:  # noqa: BLE001
        checks.append(_check("Disk", False, str(exc)[:80]))

    backend = getattr(settings, "EMAIL_BACKEND", "")
    smtp = "smtp" in backend and bool(getattr(settings, "EMAIL_HOST_USER", ""))
    checks.append(_check("E-mail", smtp, "SMTP configured" if smtp else backend.rsplit(".", 1)[-1],
                         "ok" if smtp else "warn"))

    integrations = [
        ("Meta (Facebook / WhatsApp)", bool(getattr(settings, "META_APP_ID", "") and getattr(settings, "META_APP_SECRET", ""))),
        ("Google Ads", bool(getattr(settings, "GOOGLE_ADS_CLIENT_ID", "") and getattr(settings, "GOOGLE_ADS_CLIENT_SECRET", ""))),
    ]
    for name, ok in integrations:
        checks.append(_check(name, ok, "keys set" if ok else "not set up", "ok" if ok else "warn"))
    try:
        from apps.ai.services.providers import current_config

        ai = current_config()
        checks.append(_check("AI providers", ai.ready, "keys set" if ai.ready else "missing a key",
                             "ok" if ai.ready else "warn"))
    except Exception:  # noqa: BLE001
        pass

    cache.set(HEALTH_CACHE[0], checks, HEALTH_CACHE[1])
    return checks


# ---- Everything ---------------------------------------------------------------

def build(request) -> dict:
    today = timezone.localdate()
    out = {"today": today, "user": request.user.get_full_name() or request.user.get_username()}
    for key, fn in (("tenants", lambda: tenant_stats(today)), ("billing", lambda: billing_stats(today)),
                    ("usage", lambda: usage_stats(today)), ("health", health)):
        try:
            out[key] = fn()
        except Exception as exc:  # noqa: BLE001 — one failing panel must not blank the page
            logger.warning("[SuperAdmin Dashboard] %s failed: %s", key, exc, exc_info=True)
            out[key] = None
    if out.get("health"):
        out["health_bad"] = sum(1 for c in out["health"] if c["level"] == "bad")
        out["health_warn"] = sum(1 for c in out["health"] if c["level"] == "warn")
    out["links"] = {
        "tenants": reverse("admin:tenants_tenant_changelist"),
        "add_tenant": reverse("admin:tenants_tenant_add"),
        "invoices": reverse("admin:billing_invoice_changelist"),
        "add_invoice": reverse("admin:billing_invoice_add"),
        "add_quotation": reverse("admin:billing_quotation_add"),
        "quotations": reverse("admin:billing_quotation_changelist"),
        "billing_settings": reverse("admin:billing_billingprofile_changelist"),
        "subscriptions": reverse("admin:plans_subscription_changelist"),
    }
    return out
