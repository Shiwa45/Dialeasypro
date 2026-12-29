"""
TeleCRM Backend — apps/tenants/signals.py

Django signals for Tenant lifecycle events.

post_schema_sync  : Fired by django-tenants after a new tenant schema is
                    created and all migrations have run. We use this to:
                    1. Create the default tenant admin Agent
                    2. Set the trial period
                    3. Create default subscription + assign features
                    4. Register domains for all BASE_DOMAINS
                    5. Queue a welcome email

pre_delete        : Clean up before tenant deletion.
"""
import logging
import secrets
import string

from django.conf import settings
from django.db import connection
from django.db.models.signals import post_save, pre_delete
from django.dispatch import receiver
from django_tenants.signals import post_schema_sync

from apps.tenants.models import Tenant

logger = logging.getLogger(__name__)


@receiver(post_schema_sync, sender=Tenant)
def tenant_post_schema_sync(sender, tenant, **kwargs):
    """
    Called after a new tenant's schema is created and migrations have run.
    Sets up the initial state for a new tenant.
    """
    if tenant.schema_name == "public":
        return

    logger.info(f"[Tenant Signal] post_schema_sync for: {tenant.schema_name}")

    # Each step on its own: one failing step (say, the welcome email or the
    # default admin) used to abort every step after it, so a workspace could
    # be created with no Domain row — its <schema>.<BASE_DOMAIN> address then
    # fell through to the public site and every webhook to it answered 404.
    from django.conf import settings as django_settings

    steps = (
        ("trial", lambda: _start_trial_unless_active(tenant, getattr(django_settings, "DEFAULT_TRIAL_DAYS", 14))),
        ("domains", lambda: _register_tenant_domains(tenant)),
        ("admin", lambda: _create_default_tenant_admin(tenant)),
        ("subscription", lambda: _create_default_subscription(tenant)),
        ("dispositions", lambda: _seed_default_dispositions(tenant)),
        ("welcome_email", lambda: _queue_welcome_email(tenant)),
    )
    for name, step in steps:
        try:
            step()
        except Exception as exc:  # noqa: BLE001 — the next steps still run
            logger.error(
                f"[Tenant Signal] post_schema_sync step '{name}' failed for {tenant.schema_name}: {exc}",
                exc_info=True,
            )


def _start_trial_unless_active(tenant: Tenant, days: int):
    """
    A new workspace starts on a trial — unless the super admin created it as
    Active (a paying client), which the trial step used to overwrite.
    """
    from apps.core.constants import SubscriptionStatus

    if tenant.subscription_status in ("", SubscriptionStatus.TRIAL):
        tenant.set_trial(days=days)


def _create_default_tenant_admin(tenant: Tenant):
    """
    Create the first agent (tenant admin) in the new tenant schema.
    Password is auto-generated and sent via welcome email.
    """
    from apps.authentication.models import Agent
    from apps.core.constants import AgentRole

    previous_schema = connection.schema_name

    try:
        connection.set_schema(tenant.schema_name)

        # Check if any agent already exists (idempotent)
        if Agent.objects.filter(is_tenant_admin=True).exists():
            logger.info(
                f"[Tenant Signal] Admin already exists in {tenant.schema_name}, skipping."
            )
            return

        if not tenant.primary_contact_email:
            logger.error(
                f"[Tenant Signal] Cannot create admin for {tenant.schema_name}: "
                f"no primary_contact_email set on Tenant."
            )
            return

        # Set fixed default password for tenant admin
        temp_password = getattr(settings, "DEFAULT_TENANT_PASSWORD", "Admin@123456")

        admin_agent = Agent(
            email=tenant.primary_contact_email.lower().strip(),
            name=tenant.primary_contact_name or "Admin",
            phone=getattr(tenant, "primary_contact_phone", ""),
            role=AgentRole.ADMIN,
            is_tenant_admin=True,
            is_active=True,
            must_change_password=True,  # Force password change on first login
        )
        admin_agent.set_password(temp_password)
        admin_agent.save()

        # Store temp password on tenant for welcome email (temporary in-memory attribute)
        tenant._temp_admin_password = temp_password

        logger.info(
            f"[Tenant Signal] Created admin agent '{tenant.primary_contact_email}' "
            f"in {tenant.schema_name}"
        )

    except Exception as exc:
        logger.error(
            f"[Tenant Signal] Failed to create admin for {tenant.schema_name}: {exc}",
            exc_info=True,
        )
    finally:
        connection.set_schema(previous_schema)


def _create_default_subscription(tenant: Tenant):
    """
    Assign the default (Starter) plan subscription to new tenant.
    Invalidates the feature-flag cache so features are immediately available.
    """
    try:
        from apps.plans.models import Plan, Subscription
        from apps.core.constants import PlanSlug, SubscriptionStatus

        # The plan picked when the workspace was created (super admin form);
        # Starter only when none was picked (self sign-up). This used to be
        # Starter always, so a workspace created on Growth landed on Starter
        # and had to be "synced" by hand.
        starter_plan = tenant.plan if tenant.plan_id else Plan.objects.filter(
            slug=PlanSlug.STARTER, is_active=True
        ).first()
        status = (tenant.subscription_status
                  if tenant.subscription_status in SubscriptionStatus.ACTIVE_STATUSES
                  else SubscriptionStatus.TRIAL)

        if not starter_plan:
            logger.error(
                f"[Tenant Signal] No active starter plan found for {tenant.schema_name}! "
                f"Features will NOT work until a plan is assigned."
            )
            return

        subscription, created = Subscription.objects.get_or_create(
            tenant=tenant,
            defaults={
                "plan": starter_plan,
                "status": status,
                "trial_end": tenant.trial_ends_at if status == SubscriptionStatus.TRIAL else None,
            },
        )

        if not created:
            # Subscription already existed — make sure it's pointing to the right plan
            if subscription.status not in SubscriptionStatus.ACTIVE_STATUSES:
                subscription.status = status
                subscription.plan = starter_plan
                subscription.save(update_fields=["status", "plan"])
                logger.info(
                    f"[Tenant Signal] Reactivated subscription for {tenant.schema_name}"
                )

        # Update tenant plan reference
        tenant.plan = starter_plan
        tenant.save(update_fields=["plan"])

        # CRITICAL: Invalidate the feature-flag cache so the new features
        # are immediately available on the very first request.
        try:
            from apps.core.middleware import TenantFeatureFlagMiddleware
            TenantFeatureFlagMiddleware.invalidate_cache(tenant.schema_name)
        except Exception:
            pass

        logger.info(
            f"[Tenant Signal] Assigned starter plan '{starter_plan.name}' "
            f"to {tenant.schema_name} (subscription status: {subscription.status})"
        )

    except Exception as exc:
        logger.error(
            f"[Tenant Signal] Failed to create subscription for {tenant.schema_name}: {exc}",
            exc_info=True,
        )


def _register_tenant_domains(tenant: Tenant):
    """
    Register a Domain entry for each root domain in settings.BASE_DOMAINS.

    This ensures that both old (dialeasypro.easyian.com) and new (easyian.shop)
    domains resolve to this tenant, allowing a gradual migration.
    """
    from apps.tenants.models import Domain

    base_domains = getattr(settings, "BASE_DOMAINS", [settings.BASE_DOMAIN])
    is_first = True

    for root_domain in base_domains:
        domain_str = f"{tenant.schema_name}.{root_domain}"

        domain_obj, created = Domain.objects.get_or_create(
            domain=domain_str,
            defaults={
                "tenant": tenant,
                "is_primary": is_first,  # First domain is primary
            },
        )
        if not created and domain_obj.tenant_id != tenant.pk:
            # The address already belongs to another tenant (or the public
            # site). It is never taken over; say so loudly instead of the old
            # "already exists, skipping".
            logger.error(
                f"[Tenant Signal] Domain '{domain_str}' belongs to "
                f"'{domain_obj.tenant.schema_name}', not {tenant.schema_name}. "
                "This workspace will not be reachable on it — run "
                "`manage.py ensure_tenant_domains` to review."
            )
            is_first = False
            continue

        if created:
            logger.info(
                f"[Tenant Signal] Registered domain '{domain_str}' for "
                f"{tenant.schema_name} (primary={is_first})"
            )
        else:
            logger.info(
                f"[Tenant Signal] Domain '{domain_str}' already exists for "
                f"{tenant.schema_name}, skipping."
            )

        is_first = False


def _queue_welcome_email(tenant: Tenant):
    """Queue the welcome email to be sent via Celery."""
    try:
        from apps.tenants.tasks import send_tenant_welcome_email

        temp_password = getattr(tenant, "_temp_admin_password", None)

        if not temp_password:
            logger.warning(
                f"[Tenant Signal] No temp password available for {tenant.schema_name} "
                f"welcome email — admin may not have been created."
            )

        from django.db import transaction

        # After the commit: queued inside the creating transaction (the super
        # admin's save), the task could run before the tenant row existed and
        # fail — so the email had to be sent again by hand.
        transaction.on_commit(lambda: send_tenant_welcome_email.apply_async(
            kwargs={
                "tenant_id": tenant.pk,
                "temp_password": temp_password,
            },
            countdown=5,
            queue="notifications",
        ))

        logger.info(
            f"[Tenant Signal] Queued welcome email for {tenant.schema_name} "
            f"to {tenant.primary_contact_email}"
        )
    except Exception as exc:
        logger.warning(f"[Tenant Signal] Could not queue welcome email: {exc}")


def _seed_default_dispositions(tenant):
    """Seed default call dispositions for a new tenant."""
    try:
        from django.core.management import call_command
        call_command("seed_dispositions", schema=tenant.schema_name, verbosity=0)
        logger.info(f"[Tenant Signal] Dispositions seeded for {tenant.schema_name}")
    except Exception as exc:
        logger.warning(f"[Tenant Signal] Could not seed dispositions: {exc}")


def _generate_temp_password(length: int = 10) -> str:
    """Generate a clean, unambiguous temporary password (e.g. Pass-9k2mP4xL)."""
    chars = string.ascii_letters + string.digits
    rand_str = "".join(secrets.choice(chars) for _ in range(8))
    return f"Pass-{rand_str}"


@receiver(pre_delete, sender=Tenant)
def tenant_pre_delete(sender, instance, **kwargs):
    """
    Clean up before tenant deletion.
    Logs the deletion for audit purposes.
    """
    if instance.schema_name == "public":
        return

    logger.warning(
        f"[Tenant Signal] Tenant being DELETED: {instance.company_name} "
        f"({instance.schema_name})"
    )
