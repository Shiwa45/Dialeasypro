"""
* Plan.max_queues — active call queues a plan allows (blank = unlimited, so
  every existing plan stays unlimited until someone sets a number).
* FeatureKey.LOGIN_REPORTS — Reports → Agent login used to ride on
  AGENT_MONITORING. It gets its own key, switched on exactly where
  AGENT_MONITORING is on today (plans and per-workspace grants), so nobody
  gains or loses the report on the day this ships.
"""
from django.db import connection, migrations, models

FEATURE = "login_reports"
FROM = "agent_monitoring"


def copy_monitoring(apps, schema_editor):
    if connection.schema_name != "public":
        return
    PlanFeature = apps.get_model("plans", "PlanFeature")
    TenantEntitlement = apps.get_model("plans", "TenantEntitlement")

    for pf in PlanFeature.objects.filter(feature_key=FROM):
        PlanFeature.objects.get_or_create(plan_id=pf.plan_id, feature_key=FEATURE,
                                          defaults={"is_enabled": pf.is_enabled})
    for ent in TenantEntitlement.objects.filter(feature_key=FROM):
        TenantEntitlement.objects.get_or_create(
            tenant_id=ent.tenant_id, feature_key=FEATURE,
            defaults={"is_enabled": ent.is_enabled, "expires_at": ent.expires_at,
                      "module_key": "", "note": (ent.note or "Copied from live monitoring")[:200]},
        )
    try:
        from django.core.cache import cache

        Tenant = apps.get_model("tenants", "Tenant")
        cache.delete_many([f"tenant_features:{s}" for s in Tenant.objects.values_list("schema_name", flat=True)])
    except Exception:  # pragma: no cover
        pass


def remove(apps, schema_editor):
    if connection.schema_name != "public":
        return
    apps.get_model("plans", "PlanFeature").objects.filter(feature_key=FEATURE).delete()
    apps.get_model("plans", "TenantEntitlement").objects.filter(feature_key=FEATURE).delete()


class Migration(migrations.Migration):

    dependencies = [
        ("plans", "0007_plan_ai_minutes_per_month"),
        ("tenants", "0015_tenant_max_queues_override"),
    ]

    operations = [
        migrations.AddField(
            model_name="plan",
            name="max_queues",
            field=models.PositiveIntegerField(
                blank=True,
                help_text="Active call queues allowed. Blank = unlimited.",
                null=True,
                verbose_name="Max call queues",
            ),
        ),
        migrations.RunPython(copy_monitoring, remove),
    ]
