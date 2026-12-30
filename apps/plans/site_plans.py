"""
TeleCRM Backend — apps/plans/site_plans.py

The plans on dialsathi.com/pricing, and the code that brings the plan records
in line with them (`python manage.py match_site_plans`).

Rules (user, 29 Dec 2026):
* Only the plans on the site are changed (Growth, Enterprise). Every other
  plan (Starter, Business, Custom…) is left exactly as it is — never deleted.
* Matched strictly: what the site sells as an add-on is switched OFF on the
  plan, so it has to be sold separately.
* Workspaces already on Growth or Enterprise are NOT affected: every feature
  the plan switches off that they have today is kept for them as a
  TenantEntitlement (note "Kept on: …"), and a lower user / lead / queue limit
  becomes their own override at the old number.
* Features the site does not mention are left as they are on each plan.
"""
from __future__ import annotations

from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from apps.core.constants import FeatureKey as F
from apps.core.constants import ModuleKey

KEEP_NOTE = "Kept on: had it before the plan was matched to dialsathi.com ({date})"

# On both plans ("Every plan includes manual and auto dialing, call recording,
# follow-up alerts, the web CRM and the Android app").
INCLUDED = [
    F.AUTO_DIALER, F.CALL_QUEUES,                      # manual + auto dialing, queues
    F.LEAD_IMPORT, F.LEAD_PIPELINE, F.CONTACT_HISTORY,  # lead management
    F.FOLLOW_UP_AUTOMATION,                            # follow-up alerts
    F.ONE_CLICK_WHATSAPP,                              # click to WhatsApp
    F.CALL_RECORDING_ACCESS,                           # call recording
    F.BASIC_REPORTS, F.AGENT_PERFORMANCE_REPORTS,      # agent reports
    F.AGENT_MONITORING,                                # live monitoring
    F.LOGIN_REPORTS,                                   # login reports (user, 30 Dec: on Growth too)
    F.TEAM_MANAGEMENT,                                 # user management
]

# Enterprise only: "call insights and AI call summary". (The site also lists
# login reports here; the user put them on Growth as well, 30 Dec 2026.)
ENTERPRISE_EXTRA = [F.AI_CALL_TRANSCRIPTION, F.AI_CALL_INSIGHTS]

# Sold as add-ons on both plans (the site: HRMS, Sales & Billing, AI Call
# Summary, Bulk mailing, WhatsApp automation, Bulk WhatsApp, Business WhatsApp
# API, and API integration with Meta, Google Ads, IndiaMART, JustDial and more).
ADDONS = [
    *ModuleKey.FEATURES[ModuleKey.HRMS],
    *ModuleKey.FEATURES[ModuleKey.ERP_SALES],
    F.BULK_EMAIL, F.EMAIL_CAMPAIGNS,                                     # bulk mailing
    F.OUTREACH,                                                          # WhatsApp automation (inbox, workflows)
    F.BULK_WHATSAPP,                                                     # bulk WhatsApp
    F.WHATSAPP_SINGLE_PROVIDER, F.WHATSAPP_MULTI_PROVIDER, F.WHATSAPP_INCOMING,  # Business WhatsApp API
    F.META_LEAD_ADS, F.GOOGLE_ADS_LEADS, F.INDIAMART, F.JUSTDIAL,        # API integrations…
    F.NINETYNINEACRES, F.HOUSING_COM, F.MAGICBRICKS, F.SULEKHA, F.TRADEINDIA,
    F.WEBSITE_WIDGET, F.GENERIC_WEBHOOK, F.OUTBOUND_WEBHOOK, F.ZAPIER_INTEGRATION, F.API_ACCESS,
]

SITE_PLANS = {
    "growth": {
        "fields": {
            "name": "Growth",
            "description": "For growing teams: up to 10 users, 3 queues and 1 lakh contacts.",
            "price_yearly": Decimal("13999.00"),
            "price_monthly": Decimal("1167.00"),   # "works out to ₹1,167 a month"
            "max_agents": 10,
            "max_queues": 3,
            "max_leads": 100000,
            "is_active": True,
            "is_public": True,
        },
        "on": INCLUDED,
        "off": ADDONS + ENTERPRISE_EXTRA,
    },
    "enterprise": {
        "fields": {
            "name": "Enterprise",
            "description": "Everything in Growth plus call insights and AI call summary: "
                           "up to 20 users, 5 queues and 2 lakh contacts.",
            "price_yearly": Decimal("19999.00"),
            "price_monthly": Decimal("1667.00"),   # "works out to ₹1,667 a month"
            "max_agents": 20,
            "max_queues": 5,
            "max_leads": 200000,
            "is_active": True,
            "is_public": True,
        },
        "on": INCLUDED + ENTERPRISE_EXTRA,
        "off": ADDONS,
    },
}
UNLIMITED = 1_000_000  # an override standing in for "no cap" (0 would mean none)
LIMITS = [("max_agents", "max_agents_override"), ("max_leads", "max_leads_override"),
          ("max_queues", "max_queues_override")]


def _tenants_on(plan):
    """Workspaces on this plan: by the tenant's own plan or an active subscription to it."""
    from django.db.models import Q

    from apps.core.constants import SubscriptionStatus
    from apps.tenants.models import Tenant

    return (Tenant.objects.exclude(schema_name="public")
            .filter(Q(plan=plan) | Q(subscriptions__plan=plan,
                                     subscriptions__status__in=SubscriptionStatus.ACTIVE_STATUSES))
            .distinct().order_by("schema_name"))


def match(apply: bool = False, log=print) -> dict:
    """
    Compare (and with apply=True, change) the site's plans. Returns counts.
    Dry run by default: nothing is written unless apply is True.
    """
    from apps.plans.models import Plan, PlanFeature, TenantEntitlement

    today = timezone.localdate().strftime("%d %b %Y")
    note = KEEP_NOTE.format(date=today)
    counts = {"plans": 0, "fields": 0, "features_on": 0, "features_off": 0, "kept": 0, "overrides": 0}
    touched = set()

    with transaction.atomic():
        for slug, spec in SITE_PLANS.items():
            plan = Plan.objects.filter(slug=slug).first()
            if plan is None:
                log(f"+ {spec['fields']['name']}: not found — will be created")
                plan = Plan(slug=slug, sort_order=Plan.objects.count() + 1)
                old = {f: None for f in spec["fields"]}
            else:
                old = {f: getattr(plan, f) for f in spec["fields"]}
            counts["plans"] += 1
            log(f"\n== {spec['fields']['name']} ==")

            for field, new in spec["fields"].items():
                if old[field] != new:
                    log(f"  {field}: {old[field]!r} -> {new!r}")
                    counts["fields"] += 1
                    setattr(plan, field, new)
            if apply:
                plan.save()

            current = {pf.feature_key: pf.is_enabled for pf in PlanFeature.objects.filter(plan=plan)} if plan.pk else {}
            turn_on = [k for k in spec["on"] if not current.get(k)]
            turn_off = [k for k in spec["off"] if current.get(k)]
            if turn_on:
                log("  switch ON : " + ", ".join(turn_on))
            if turn_off:
                log("  switch OFF: " + ", ".join(turn_off))
            counts["features_on"] += len(turn_on)
            counts["features_off"] += len(turn_off)

            tenants = list(_tenants_on(plan)) if plan.pk else []
            for t in tenants:
                kept, overrides = [], []
                have = {e.feature_key for e in TenantEntitlement.objects.filter(tenant=t)}
                for key in turn_off:
                    if key in have:  # already granted or revoked for this workspace: leave that decision
                        continue
                    kept.append(key)
                    if apply:
                        TenantEntitlement.objects.create(tenant=t, feature_key=key, is_enabled=True, note=note)
                changed = []
                for plan_field, override in LIMITS:
                    was = old.get(plan_field)
                    new = spec["fields"][plan_field]
                    if getattr(t, override) is not None:
                        continue  # their own number already decides
                    # Lower than before (None/0 = was unlimited): keep the old room.
                    if new is not None and (not was or was > new):
                        keep_at = was or UNLIMITED
                        overrides.append(f"{override}={'unlimited' if keep_at == UNLIMITED else keep_at}")
                        setattr(t, override, keep_at)
                        changed.append(override)
                if changed and apply:
                    t.save(update_fields=changed)
                if kept or overrides:
                    touched.add(t.schema_name)
                    counts["kept"] += len(kept)
                    counts["overrides"] += len(overrides)
                    log(f"  keep for {t.schema_name}: " + "; ".join(
                        ([f"features {', '.join(kept)}"] if kept else []) + overrides))

            if apply:
                for key in turn_on:
                    PlanFeature.objects.update_or_create(plan=plan, feature_key=key, defaults={"is_enabled": True})
                for key in turn_off:
                    PlanFeature.objects.filter(plan=plan, feature_key=key).update(is_enabled=False)

        if not apply:
            transaction.set_rollback(True)

    if apply:
        try:
            from apps.core.middleware import TenantFeatureFlagMiddleware

            for schema in touched | {t.schema_name for s in SITE_PLANS
                                     for p in Plan.objects.filter(slug=s) for t in _tenants_on(p)}:
                TenantFeatureFlagMiddleware.invalidate_cache(schema)
        except Exception:  # noqa: BLE001 — caches expire on their own
            pass
    log("\n" + ("Applied." if apply else "Dry run — nothing changed. Run again with --apply to write it."))
    log(f"Other plans were not touched: {', '.join(Plan.objects.exclude(slug__in=SITE_PLANS).values_list('name', flat=True)) or 'none'}")
    return counts
