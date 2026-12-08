"""
TeleCRM Backend — apps/communications/signals.py
Update campaign reply count when inbound WhatsApp received.
"""
import logging
from django.db.models.signals import post_save
from django.dispatch import receiver
from apps.communications.models import WhatsAppMessage

logger = logging.getLogger(__name__)

@receiver(post_save, sender=WhatsAppMessage)
def whatsapp_message_post_save(sender, instance, created, **kwargs):
    if created and instance.direction == "inbound" and instance.campaign_id:
        from django.db.models import F
        from apps.communications.models import BulkCampaign
        BulkCampaign.objects.filter(pk=instance.campaign_id).update(
            replied_count=F("replied_count") + 1
        )


@receiver(post_save, sender="leads.Lead")
def lead_takes_over_its_whatsapp_chat(sender, instance, created, **kwargs):
    """
    A lead created any way (a lead form, typed in, the app) takes over the
    WhatsApp chat its number had while it was not in the CRM, so the inbox
    shows one conversation and nothing waits under "Not in CRM" for it.
    """
    if not created:
        return
    try:
        from apps.communications.inbox import adopt_contact_chats

        adopt_contact_chats(instance)
    except Exception as exc:  # noqa: BLE001 — never block saving a lead
        logger.warning("[WA Inbox] could not attach earlier chat to lead %s: %s", instance.pk, exc)
