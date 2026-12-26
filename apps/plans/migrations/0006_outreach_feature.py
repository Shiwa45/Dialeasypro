"""
Outreach (WhatsApp Inbox, Communications, Bulk Campaigns, Workflows) becomes
a plan feature, FeatureKey.OUTREACH.

* Business, Enterprise and Custom plans include it; Starter and Growth get the
  row switched OFF (the "Outreach" add-on in super admin turns it on for a
  workspace).
* Workspaces on Starter or Growth that already have a WhatsApp number
  connected keep Outreach: they are given the add-on, noted as kept on, so
  nobody loses a screen they use on the day this ships.

Feature maps are cached per tenant; they are cleared so it applies at once.
"""
from django.db import connection, migrations

FEATURE = "outreach"
ON_FOR = ("business", "enterprise", "custom")
NOTE = "Kept on: was using WhatsApp before Outreach became an add-on"


def _has_whatsapp(schema: str) -> bool:
    with connection.cursor() as cur:
        cur.execute("SELECT to_regclass(%s)", [f'"{schema}".communications_whatsappconfig'])
        if cur.fetchone()[0] is None:
            return False
        cur.execute(f'SELECT 1 FROM "{schema}".communications_whatsappconfig WHERE is_active LIMIT 1')
        return cur.fetchone() is not None


def add_feature(apps, schema_editor):
    if connection.schema_name != "public":
        return
    Plan = apps.get_model("plans", "Plan")
    PlanFeature = apps.get_model("plans", "PlanFeature")
    Subscription = apps.get_model("plans", "Subscription")
    TenantEntitlement = apps.get_model("plans", "TenantEntitlement")

    for plan in Plan.objects.all():
        PlanFeature.objects.get_or_create(
            plan=plan, feature_key=FEATURE, defaults={"is_enabled": plan.slug in ON_FOR},
        )

    locked_plans = [p.pk for p in Plan.objects.all() if p.slug not in ON_FOR]
    seen = set()
    for sub in Subscription.objects.filter(plan_id__in=locked_plans).select_related("tenant"):
        tenant = sub.tenant
        if tenant.pk in seen or tenant.schema_name == "public":
            continue
        seen.add(tenant.pk)
        try:
            keep = _has_whatsapp(tenant.schema_name)
        except Exception:  # noqa: BLE001 — a broken schema must not stop the migration
            keep = False
        if keep:
            TenantEntitlement.objects.get_or_create(
                tenant=tenant, feature_key=FEATURE,
                defaults={"is_enabled": True, "module_key": "outreach", "note": NOTE},
            )

    try:
        from django.core.cache import cache

        schemas = set(Subscription.objects.values_list("tenant__schema_name", flat=True))
        cache.delete_many([f"tenant_features:{schema}" for schema in schemas])
    except Exception:  # pragma: no cover
        pass


def remove_feature(apps, schema_editor):
    if connection.schema_name != "public":
        return
    apps.get_model("plans", "PlanFeature").objects.filter(feature_key=FEATURE).delete()
    apps.get_model("plans", "TenantEntitlement").objects.filter(feature_key=FEATURE, note=NOTE).delete()


class Migration(migrations.Migration):

    dependencies = [
        ("plans", "0005_agent_web_access_feature"),
    ]

    operations = [
        migrations.RunPython(add_feature, remove_feature),
    ]
