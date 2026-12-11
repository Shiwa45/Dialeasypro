"""
TeleCRM Backend — apps/leads/signals.py

Django signals for the Lead lifecycle.

post_save Lead      → Sync next_followup_at, broadcast to monitoring
post_save FollowUp  → Update Lead.next_followup_at
post_save Lead      → Check plan lead limit on creation
"""
import logging

from django.db.models.signals import post_delete, post_save, pre_save
from django.dispatch import receiver

from apps.leads.models import FollowUp, Lead

logger = logging.getLogger(__name__)


@receiver(pre_save, sender=Lead)
def lead_pre_save(sender, instance, **kwargs):
    """
    Before saving a Lead:
    - Normalize phone number
    - Auto-set assigned_at when assigned_to changes
    """
    from apps.core.utils import normalize_indian_phone

    if instance.phone:
        normalized = normalize_indian_phone(instance.phone)
        if normalized:
            instance.phone = normalized

    if instance.alternate_phone:
        normalized = normalize_indian_phone(instance.alternate_phone)
        if normalized:
            instance.alternate_phone = normalized

    # Track assignment timestamp
    if instance.pk:
        try:
            from django.utils import timezone
            old = Lead.objects.get(pk=instance.pk)
            if old.assigned_to_id != instance.assigned_to_id and instance.assigned_to_id:
                instance.assigned_at = timezone.now()
            # What it was, for workflows started by a status or owner change.
            instance._old_status = old.status
            instance._old_owner_id = old.assigned_to_id
        except Lead.DoesNotExist:
            pass


@receiver(post_save, sender=Lead)
def lead_post_save(sender, instance, created, **kwargs):
    """
    After saving a Lead:
    1. On creation: check plan limits
    2. Broadcast status change to monitoring dashboard
    """
    if created:
        _check_lead_plan_limit(instance)

    # Workflows: a new lead, a status change, a new owner.
    from apps.automation import hooks

    hooks.lead_saved(
        instance, created=created,
        old_status=getattr(instance, "_old_status", None),
        old_owner_id=getattr(instance, "_old_owner_id", None),
    )
    instance._old_status = instance.status
    instance._old_owner_id = instance.assigned_to_id

    # Broadcast to monitoring dashboard (non-blocking — best effort)
    try:
        from apps.core.consumers import broadcast_to_monitors
        from django.db import connection

        broadcast_to_monitors(
            schema_name=connection.schema_name,
            event_type="lead_updated",
            data={
                "lead_id": instance.pk,
                "status": instance.status,
                "assigned_to": instance.assigned_to_id,
                "is_new": created,
            },
        )
    except Exception:
        pass


@receiver(post_save, sender=FollowUp)
def followup_post_save(sender, instance, created, **kwargs):
    """
    After saving a FollowUp:
    Update the lead's denormalized next_followup_at field.
    This avoids expensive subqueries on the lead list view.
    """
    _sync_lead_next_followup(instance.lead)


def _sync_lead_next_followup(lead: Lead):
    """Update Lead.next_followup_at — see Lead.refresh_next_followup."""
    lead.refresh_next_followup()


@receiver(post_delete, sender=FollowUp)
def followup_post_delete(sender, instance, **kwargs):
    """A deleted follow-up is no longer owed; nothing re-synced on delete."""
    lead = Lead.objects.filter(pk=instance.lead_id).first()
    if lead is not None:
        lead.refresh_next_followup()


def _check_lead_plan_limit(lead: Lead):
    """
    Check if this tenant has exceeded their plan's max_leads limit.
    Logs a warning but does NOT block creation (to avoid disrupting sales flow).
    Sends alert to admin via WebSocket if limit is exceeded.
    """
    try:
        from apps.core.consumers import broadcast_to_monitors
        from apps.core.quotas import current_plan, lead_limit
        from django.db import connection

        # This tenant's plan — Subscription is in the shared schema, and the
        # unfiltered query compared against whichever tenant came first.
        plan = current_plan()
        if not plan:
            return

        limit = lead_limit(plan)
        if not limit:
            return
        current_count = Lead.objects.filter(is_deleted=False).count()

        if current_count >= limit:
            logger.warning(
                f"[Signal] Tenant exceeded lead limit: {current_count}/{limit}"
            )
            broadcast_to_monitors(
                schema_name=connection.schema_name,
                event_type="system_alert",
                data={
                    "alert_type": "lead_limit_reached",
                    "current": current_count,
                    "limit": limit,
                    "message": f"Lead limit reached ({current_count}/{limit}). Please upgrade your plan.",
                },
            )
    except Exception as exc:
        logger.debug(f"[Signal] Plan limit check failed: {exc}")
