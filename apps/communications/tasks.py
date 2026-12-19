"""
TeleCRM Backend — apps/communications/tasks.py

Celery tasks for bulk and single-message communication.

send_bulk_whatsapp_campaign  : Fan out WhatsApp messages for a campaign
send_bulk_email_campaign     : Fan out emails for a campaign
send_bulk_sms_campaign       : Fan out SMS for a campaign
send_single_whatsapp         : Send one WhatsApp message
send_single_sms              : Send one SMS
update_whatsapp_delivery     : Process provider delivery webhook
"""
import logging
from datetime import timedelta

from celery import shared_task
from django.utils import timezone

from apps.core.tasks import TenantAwareTask

logger = logging.getLogger(__name__)

# ---- Daily per-channel rate limits (enforced per tenant by plan) ----
CHUNK_SIZE = 50          # messages per Celery sub-task
INTER_CHUNK_DELAY = 2    # seconds between chunks (avoid provider throttle)


# ============================================================
# WhatsApp Campaigns
# ============================================================

@shared_task(base=TenantAwareTask, bind=True, time_limit=7200)
def send_bulk_whatsapp_campaign(self, schema_name: str, campaign_id: str):
    """
    Main coordinator for a WhatsApp bulk campaign.
    Resolves audience → chunks leads → spawns send_whatsapp_chunk sub-tasks.
    """
    from apps.communications.models import BulkCampaign, CampaignRecipient
    from apps.leads.models import Lead

    try:
        campaign = BulkCampaign.objects.get(pk=campaign_id)
    except BulkCampaign.DoesNotExist:
        logger.error(f"[WA Campaign] {campaign_id} not found in {schema_name}")
        return

    # Mark as running
    campaign.status = "running"
    campaign.started_at = timezone.now()
    campaign.failure_reason = ""  # a relaunch must not show the last failure
    campaign.save(update_fields=["status", "started_at", "failure_reason"])

    try:
        # Resolve audience
        leads = _resolve_campaign_audience(campaign)

        # Check plan limit
        _check_daily_whatsapp_limit(schema_name, len(leads))

        # Create recipient rows (bulk)
        recipients = [
            CampaignRecipient(
                campaign=campaign,
                lead=lead,
                phone=lead.phone,
                status="pending",
            )
            for lead in leads
            if not lead.is_dnd  # Skip DND numbers
        ]
        CampaignRecipient.objects.bulk_create(recipients, ignore_conflicts=True)

        # Count the rows that exist, not the list we tried to insert:
        # ignore_conflicts silently drops duplicates (unique campaign+lead), so
        # len(recipients) over-reports on a relaunch and the progress bar never
        # reaches 100%.
        campaign.total_recipients = CampaignRecipient.objects.filter(
            campaign=campaign
        ).count()
        campaign.save(update_fields=["total_recipients"])

        # Dispatch chunks
        recipient_ids = list(
            CampaignRecipient.objects.filter(
                campaign=campaign, status="pending"
            ).values_list("id", flat=True)
        )

        if campaign.message_gap_max:
            # A gap between messages: one sender works down the list, waiting
            # between sends. A new token retires any earlier run of this
            # campaign (paused, then resumed), so two never send in parallel.
            import uuid

            token = uuid.uuid4().hex
            BulkCampaign.objects.filter(pk=campaign.pk).update(run_token=token)
            send_whatsapp_paced.apply_async(args=[schema_name, campaign_id, token], queue="bulk_ops")
            logger.info(
                f"[WA Campaign] {campaign.name} sending {len(recipient_ids)} messages "
                f"{campaign.message_gap_min}-{campaign.message_gap_max}s apart"
            )
            return

        for i, chunk_start in enumerate(range(0, len(recipient_ids), CHUNK_SIZE)):
            chunk = recipient_ids[chunk_start:chunk_start + CHUNK_SIZE]
            send_whatsapp_chunk.apply_async(
                args=[schema_name, campaign_id, chunk],
                countdown=i * INTER_CHUNK_DELAY,
                queue="bulk_ops",
            )

        logger.info(
            f"[WA Campaign] {campaign.name} dispatched "
            f"{len(recipient_ids)} messages in {len(recipient_ids)//CHUNK_SIZE + 1} chunks"
        )

    except Exception as exc:
        logger.error(f"[WA Campaign] Failed: {exc}", exc_info=True)
        _fail_campaign(campaign, exc)
        raise


@shared_task(base=TenantAwareTask, bind=True, max_retries=2)
def send_whatsapp_chunk(self, schema_name: str, campaign_id: str, recipient_ids: list):
    """
    Send WhatsApp messages to a chunk of recipients.
    Updates CampaignRecipient rows with delivery status.
    """
    from apps.communications.models import BulkCampaign, CampaignRecipient

    try:
        campaign = BulkCampaign.objects.select_related("template__account", "whatsapp_account").get(pk=campaign_id)
    except Exception as exc:
        logger.error(f"[WA Chunk] Setup failed: {exc}")
        return

    if _campaign_halted(campaign, "WA Chunk"):
        return

    # status="pending" is load-bearing, not a tidy-up. Without it a chunk that
    # is retried or redelivered re-sends to recipients already marked sent —
    # a real message to a real customer, twice.
    recipients = CampaignRecipient.objects.filter(
        id__in=recipient_ids, status="pending"
    ).select_related("lead")

    sender = campaign_sender(campaign).account
    provider_service, provider_slug = _get_whatsapp_provider(sender)

    # No connected provider → the mock would "send" and every recipient would
    # be marked sent with nothing delivered. Fail them honestly instead.
    from apps.communications.whatsapp_ready import NOT_CONNECTED_REASON, mock_allowed

    if provider_slug == "mock" and not mock_allowed():
        failed_now = recipients.update(status="failed", error_message=NOT_CONNECTED_REASON)
        from django.db.models import F
        BulkCampaign.objects.filter(pk=campaign_id).update(
            failed_count=F("failed_count") + failed_now,
        )
        _check_campaign_completion(campaign_id)
        return

    sent, failed = 0, 0
    for recipient in recipients:
        # Re-checked inside the loop: a chunk of 50 takes a while, and an
        # admin hitting Pause expects it to stop now, not after this chunk.
        if _campaign_halted(campaign_id, "WA Chunk"):
            break
        if _send_campaign_message(campaign, recipient, provider_service, provider_slug, sender):
            sent += 1
        else:
            failed += 1

    # Update campaign counters atomically
    from django.db.models import F
    BulkCampaign.objects.filter(pk=campaign_id).update(
        sent_count=F("sent_count") + sent,
        failed_count=F("failed_count") + failed,
    )
    if sent and campaign.template_id:
        from apps.communications.models import WhatsAppTemplate
        WhatsAppTemplate.objects.filter(pk=campaign.template_id).update(
            usage_count=F("usage_count") + sent,
        )

    # Check if campaign is complete
    _check_campaign_completion(campaign_id)


def _send_campaign_message(campaign, recipient, provider_service, provider_slug, sender) -> bool:
    """
    Send the campaign's template to one recipient and record the outcome on
    the recipient row. True when it went out.

    The {{N}} values are worked out once, cleaned the way Meta requires, and
    the same values are both sent and stored — the stored copy used to be
    rendered separately, so it could differ from what the customer got.
    """
    from apps.communications.models import WhatsAppMessage
    from apps.communications.whatsapp_ready import MissingValue, send_values
    from apps.core.utils import normalize_indian_phone
    from apps.leads.models import LeadActivity

    template = campaign.template
    lead = recipient.lead
    try:
        phone = normalize_indian_phone(recipient.phone or lead.phone or "")
        if not phone:
            raise MissingValue("This lead has no valid phone number.")
        values = send_values(template, lead, campaign.variable_fallbacks) if template else []
        message_id = provider_service.send_template(
            phone=phone,
            template_id=template.provider_name if template else "",
            variables=values,
            **template_send_options(template),
        )
    except Exception as exc:  # noqa: BLE001 — one recipient must not stop the run
        from apps.communications.meta_errors import explain
        from apps.communications.providers.whatsapp import WhatsAppError

        logger.warning(f"[WA Campaign] Failed for {recipient.phone}: {exc}")
        recipient.status = "failed"
        recipient.error_message = (explain(str(exc)) if isinstance(exc, WhatsAppError) else str(exc))[:500]
        recipient.save(update_fields=["status", "error_message"])
        return False

    now = timezone.now()
    msg = WhatsAppMessage.objects.create(
        lead=lead,
        direction="outbound",
        message_type="template",
        content=template.render_with(values) if template else "",
        template=template,
        provider=provider_slug,
        provider_message_id=message_id,
        status="sent",
        sent_at=now,
        campaign=campaign,
        account=sender,
    )
    recipient.status = "sent"
    recipient.provider_message_id = message_id
    recipient.sent_at = now
    recipient.error_message = ""
    recipient.save(update_fields=["status", "provider_message_id", "sent_at", "error_message"])
    LeadActivity.objects.create(
        lead=lead,
        activity_type="whatsapp",
        description=f"WhatsApp sent via campaign: {campaign.name}",
        meta={"campaign_id": str(campaign.pk), "message_id": str(msg.id)},
    )
    return True


#: A paced run sends for at most this long before handing over to a fresh
#: task, so no worker is held for the whole campaign and nothing sits in the
#: queue with a long ETA (Redis redelivers those).
PACED_SLICE_SECONDS = 50
#: Longest gap that can be set, in seconds.
MAX_MESSAGE_GAP = 3600


def message_gap(campaign) -> int:
    """Seconds to wait before the next message: fixed, or random in the range."""
    import random

    low = min(campaign.message_gap_min or 0, MAX_MESSAGE_GAP)
    high = min(max(campaign.message_gap_max or 0, low), MAX_MESSAGE_GAP)
    return random.randint(low, high) if high > low else high


@shared_task(base=TenantAwareTask, bind=True, max_retries=0)
def send_whatsapp_paced(self, schema_name: str, campaign_id: str, token: str):
    """
    Send a campaign one message at a time with the campaign's gap between
    messages. Works for up to PACED_SLICE_SECONDS, then queues itself again
    for when the next message is due. Stops when the campaign is paused or
    finished, or when a newer run (a resume) has taken over.
    """
    import time

    from django.db import transaction
    from django.db.models import F

    from apps.communications.models import BulkCampaign, CampaignRecipient, WhatsAppTemplate
    from apps.communications.whatsapp_ready import NOT_CONNECTED_REASON, mock_allowed

    campaign = (BulkCampaign.objects.select_related("template__account", "whatsapp_account")
                .filter(pk=campaign_id).first())
    if campaign is None or campaign.run_token != token or _campaign_halted(campaign, "WA Paced"):
        return

    sender = campaign_sender(campaign).account
    provider_service, provider_slug = _get_whatsapp_provider(sender)
    if provider_slug == "mock" and not mock_allowed():
        failed_now = CampaignRecipient.objects.filter(campaign_id=campaign_id, status="pending").update(
            status="failed", error_message=NOT_CONNECTED_REASON)
        BulkCampaign.objects.filter(pk=campaign_id).update(failed_count=F("failed_count") + failed_now)
        _check_campaign_completion(campaign_id)
        return

    started = time.monotonic()
    while True:
        if _campaign_halted(campaign_id, "WA Paced"):
            return
        if not BulkCampaign.objects.filter(pk=campaign_id, run_token=token).exists():
            return  # a newer run took over
        with transaction.atomic():
            recipient = (CampaignRecipient.objects.select_for_update(skip_locked=True)
                         .select_related("lead").filter(campaign_id=campaign_id, status="pending")
                         .order_by("id").first())
            if recipient is None:
                break
            ok = _send_campaign_message(campaign, recipient, provider_service, provider_slug, sender)
        BulkCampaign.objects.filter(pk=campaign_id).update(
            sent_count=F("sent_count") + (1 if ok else 0),
            failed_count=F("failed_count") + (0 if ok else 1),
        )
        if ok and campaign.template_id:
            WhatsAppTemplate.objects.filter(pk=campaign.template_id).update(usage_count=F("usage_count") + 1)

        if not CampaignRecipient.objects.filter(campaign_id=campaign_id, status="pending").exists():
            break
        gap = message_gap(campaign)
        if time.monotonic() - started + gap > PACED_SLICE_SECONDS:
            send_whatsapp_paced.apply_async(args=[schema_name, campaign_id, token],
                                            countdown=gap, queue="bulk_ops")
            return
        if gap:
            time.sleep(gap)

    _check_campaign_completion(campaign_id)


# ============================================================
# Email Campaigns
# ============================================================

@shared_task(base=TenantAwareTask, bind=True, time_limit=7200)
def send_bulk_email_campaign(self, schema_name: str, campaign_id: str):
    """Coordinator for bulk email campaign."""
    from apps.communications.models import BulkCampaign, CampaignRecipient

    try:
        campaign = BulkCampaign.objects.get(pk=campaign_id)
    except BulkCampaign.DoesNotExist:
        return

    campaign.status = "running"
    campaign.started_at = timezone.now()
    campaign.failure_reason = ""  # a relaunch must not show the last failure
    campaign.save(update_fields=["status", "started_at", "failure_reason"])

    try:
        leads = _resolve_campaign_audience(campaign)
        eligible = [lead for lead in leads if lead.email]
        # Email had no cap check at all, so Plan.max_email_bulk_per_day was
        # decorative.
        _enforce_daily_limit("email", len(eligible))
        recipients = [
            CampaignRecipient(campaign=campaign, lead=lead, phone=lead.phone, status="pending")
            for lead in eligible
        ]
        CampaignRecipient.objects.bulk_create(recipients, ignore_conflicts=True)
        campaign.total_recipients = CampaignRecipient.objects.filter(
            campaign=campaign
        ).count()
        campaign.save(update_fields=["total_recipients"])

        recipient_ids = list(
            CampaignRecipient.objects.filter(campaign=campaign, status="pending")
            .values_list("id", flat=True)
        )
        for i, chunk_start in enumerate(range(0, len(recipient_ids), CHUNK_SIZE)):
            chunk = recipient_ids[chunk_start:chunk_start + CHUNK_SIZE]
            send_email_chunk.apply_async(
                args=[schema_name, campaign_id, chunk],
                countdown=i * INTER_CHUNK_DELAY,
                queue="bulk_ops",
            )
    except Exception as exc:
        logger.error(f"[Email Campaign] Failed: {exc}", exc_info=True)
        _fail_campaign(campaign, exc)
        raise


@shared_task(base=TenantAwareTask, bind=True, max_retries=2)
def send_email_chunk(self, schema_name: str, campaign_id: str, recipient_ids: list):
    """Send emails to a chunk of recipients."""
    from apps.communications.models import BulkCampaign, CampaignRecipient, EmailLog
    from django.core.mail import send_mail
    from django.db.models import F

    try:
        campaign = BulkCampaign.objects.get(pk=campaign_id)
    except Exception as exc:
        logger.error(f"[Email Chunk] Setup failed: {exc}")
        return

    if _campaign_halted(campaign, "Email Chunk"):
        return

    recipients = CampaignRecipient.objects.filter(
        id__in=recipient_ids, status="pending"
    ).select_related("lead")

    # One SMTP connection for the whole chunk. send_mail() opens and tears down
    # a connection per message, which is both slow and a good way to trip an
    # SMTP provider's connection-rate limit halfway through a campaign.
    from django.core.mail import get_connection
    mail_connection = get_connection(fail_silently=False)
    try:
        mail_connection.open()
    except Exception as exc:
        # The mail server being down is not 50 individual failures to
        # diagnose; mark the chunk and let the reason show once per recipient.
        logger.error(f"[Email Chunk] Could not open SMTP connection: {exc}")
        marked = CampaignRecipient.objects.filter(
            id__in=recipient_ids, status="pending"
        ).update(status="failed", error_message=f"Mail server unreachable: {exc}"[:500])
        if marked:
            BulkCampaign.objects.filter(pk=campaign_id).update(
                failed_count=F("failed_count") + marked
            )
        _check_campaign_completion(campaign_id)
        return

    sent, failed = 0, 0
    for recipient in recipients:
        if _campaign_halted(campaign_id, "Email Chunk"):
            break
        lead = recipient.lead
        if not lead.email:
            recipient.status = "skipped"
            recipient.error_message = "No email address"
            recipient.save(update_fields=["status", "error_message"])
            continue
        try:
            from apps.core.utils import render_template_with_variables
            subject = render_template_with_variables(
                campaign.email_subject, {"name": lead.name, "city": lead.city}
            )
            body = render_template_with_variables(
                campaign.email_body, {"name": lead.name, "city": lead.city, "phone": lead.phone}
            )
            send_mail(
                subject=subject,
                message=body,
                from_email=None,  # Uses DEFAULT_FROM_EMAIL
                recipient_list=[lead.email],
                fail_silently=False,
                connection=mail_connection,
            )
            EmailLog.objects.create(
                lead=lead, campaign=campaign, to_email=lead.email,
                subject=subject, body=body, status="sent", sent_at=timezone.now(),
            )
            recipient.status = "sent"
            recipient.sent_at = timezone.now()
            recipient.save(update_fields=["status", "sent_at"])
            sent += 1
        except Exception as exc:
            logger.warning(f"[Email Chunk] Failed for {lead.email}: {exc}")
            recipient.status = "failed"
            recipient.error_message = str(exc)[:500]
            recipient.save(update_fields=["status", "error_message"])
            failed += 1

    try:
        mail_connection.close()
    except Exception:  # noqa: BLE001 — closing must not fail a sent chunk
        pass

    BulkCampaign.objects.filter(pk=campaign_id).update(
        sent_count=F("sent_count") + sent,
        failed_count=F("failed_count") + failed,
    )
    _check_campaign_completion(campaign_id)


# ============================================================
# SMS Campaigns
# ============================================================

@shared_task(base=TenantAwareTask, bind=True, time_limit=7200)
def send_bulk_sms_campaign(self, schema_name: str, campaign_id: str):
    """Coordinator for bulk SMS campaign. Enforces TRAI DND."""
    from apps.communications.models import BulkCampaign, CampaignRecipient

    try:
        campaign = BulkCampaign.objects.get(pk=campaign_id)
    except BulkCampaign.DoesNotExist:
        return

    campaign.status = "running"
    campaign.started_at = timezone.now()
    campaign.failure_reason = ""  # a relaunch must not show the last failure
    campaign.save(update_fields=["status", "started_at", "failure_reason"])

    try:
        leads = _resolve_campaign_audience(campaign)
        # Filter: skip DND-registered numbers for SMS (TRAI regulation)
        eligible = [l for l in leads if not l.is_dnd]
        skipped_dnd = len(leads) - len(eligible)
        if skipped_dnd:
            logger.info(f"[SMS Campaign] Skipped {skipped_dnd} DND-registered leads")

        # Same omission as email: Plan.max_sms_per_day was never consulted.
        _enforce_daily_limit("sms", len(eligible))

        recipients = [
            CampaignRecipient(campaign=campaign, lead=lead, phone=lead.phone, status="pending")
            for lead in eligible
        ]
        CampaignRecipient.objects.bulk_create(recipients, ignore_conflicts=True)
        campaign.total_recipients = CampaignRecipient.objects.filter(
            campaign=campaign
        ).count()
        campaign.save(update_fields=["total_recipients"])

        recipient_ids = list(
            CampaignRecipient.objects.filter(campaign=campaign, status="pending")
            .values_list("id", flat=True)
        )
        for i, chunk_start in enumerate(range(0, len(recipient_ids), CHUNK_SIZE)):
            chunk = recipient_ids[chunk_start:chunk_start + CHUNK_SIZE]
            send_sms_chunk.apply_async(
                args=[schema_name, campaign_id, chunk],
                countdown=i * INTER_CHUNK_DELAY,
                queue="bulk_ops",
            )
    except Exception as exc:
        logger.error(f"[SMS Campaign] Failed: {exc}", exc_info=True)
        _fail_campaign(campaign, exc)
        raise


@shared_task(base=TenantAwareTask, bind=True, max_retries=2)
def send_sms_chunk(self, schema_name: str, campaign_id: str, recipient_ids: list):
    """Send SMS to a chunk of recipients via configured provider."""
    from apps.communications.models import BulkCampaign, CampaignRecipient, SMSLog
    from django.db.models import F

    try:
        campaign = BulkCampaign.objects.get(pk=campaign_id)
    except Exception as exc:
        logger.error(f"[SMS Chunk] Setup failed: {exc}")
        return

    if _campaign_halted(campaign, "SMS Chunk"):
        return

    recipients = CampaignRecipient.objects.filter(
        id__in=recipient_ids, status="pending"
    ).select_related("lead")

    sms_service = _get_sms_provider()
    sent, failed = 0, 0

    for recipient in recipients:
        if _campaign_halted(campaign_id, "SMS Chunk"):
            break
        lead = recipient.lead
        try:
            from apps.core.utils import render_template_with_variables
            message = render_template_with_variables(
                campaign.sms_text, {"name": lead.name, "city": lead.city}
            )
            msg_id = sms_service.send(
                phone=recipient.phone,
                message=message,
                sender_id=campaign.sms_sender_id,
            )
            SMSLog.objects.create(
                lead=lead, campaign=campaign,
                phone_number=recipient.phone, message=message,
                sender_id=campaign.sms_sender_id,
                status="sent", sent_at=timezone.now(),
                provider_message_id=msg_id,
            )
            recipient.status = "sent"
            recipient.sent_at = timezone.now()
            recipient.provider_message_id = msg_id
            recipient.save(update_fields=["status", "sent_at", "provider_message_id"])
            sent += 1
        except Exception as exc:
            logger.warning(f"[SMS Chunk] Failed for {recipient.phone}: {exc}")
            recipient.status = "failed"
            recipient.error_message = str(exc)[:500]
            recipient.save(update_fields=["status", "error_message"])
            failed += 1

    BulkCampaign.objects.filter(pk=campaign_id).update(
        sent_count=F("sent_count") + sent,
        failed_count=F("failed_count") + failed,
    )
    _check_campaign_completion(campaign_id)


# ============================================================
# Single message tasks
# ============================================================

def deliver_single_whatsapp(lead, *, message: str = "", template=None, variables=None,
                            account_id=None, sent_by=None):
    """
    Send one WhatsApp message to a lead now, and record it on the lead's
    thread either way. Returns the WhatsAppMessage: status "sent", or "failed"
    with the reason in words an agent can act on.

    Raises WhatsAppTemporaryError when the provider could not be reached (or
    failed on its side): the caller may retry. Every other failure — Meta
    refusing the template, a missing payment method, an unregistered number —
    is recorded as failed, because sending the same thing again gets the same
    answer. Those failures used to be retried three times in the background
    and then dropped without a trace: the agent saw "sent" and the customer
    got nothing.
    """
    from apps.communications.meta_errors import explain
    from apps.communications.models import WhatsAppMessage, WhatsAppTemplate
    from apps.communications.providers.whatsapp import WhatsAppError, WhatsAppTemporaryError
    from apps.communications.whatsapp_accounts import resolve_sender
    from apps.communications.whatsapp_ready import NOT_CONNECTED_REASON, mock_allowed
    from apps.leads.models import LeadActivity

    sender = resolve_sender(account_id=account_id, template=template, lead=lead)
    account = sender.account
    kind = "template" if template else "text"

    def failed(reason: str, provider: str = "mock"):
        return WhatsAppMessage.objects.create(
            lead=lead, sent_by=sent_by, direction="outbound", message_type=kind,
            content=(template.render_with(variables) if template and variables is not None
                     else template.render(lead) if template else message),
            template=template, provider=provider, status="failed",
            error_message=str(reason)[:500], account=account,
        )

    try:
        provider_service, provider_slug = _get_whatsapp_provider(account)
    except WhatsAppError as exc:
        return failed(f"This WhatsApp number's settings are incomplete: {exc}")
    if sender.error or (provider_slug == "mock" and not mock_allowed()):
        # Not retried: retrying cannot connect WhatsApp.
        return failed(sender.error or NOT_CONNECTED_REASON)

    try:
        if template:
            # The values the agent filled in; the template's mapping otherwise.
            values = variables if variables is not None else _extract_variables(template, lead)
            msg_id = provider_service.send_template(
                phone=lead.phone,
                template_id=template.provider_name,
                variables=values,
                **template_send_options(template),
            )
            # Record what the customer actually received.
            message = template.render_with(values)
        else:
            msg_id = provider_service.send_text(phone=lead.phone, message=message)
    except WhatsAppTemporaryError:
        raise
    except WhatsAppError as exc:
        logger.warning(f"[WA Single] Refused for lead {lead.pk}: {exc}")
        return failed(explain(str(exc)), provider=provider_slug)

    msg = WhatsAppMessage.objects.create(
        lead=lead, sent_by=sent_by, direction="outbound",
        message_type=kind, content=message, template=template,
        provider=provider_slug,
        provider_message_id=msg_id, status="sent", sent_at=timezone.now(),
        account=account,
    )
    if template:
        from django.db.models import F
        WhatsAppTemplate.objects.filter(pk=template.pk).update(usage_count=F("usage_count") + 1)
    LeadActivity.objects.create(
        lead=lead, activity_type="whatsapp",
        description=f"WhatsApp sent: {message[:80]}",
        performed_by=sent_by,
    )
    lead.log_contact(contact_type="whatsapp")
    logger.info(f"[WA] Sent to lead {lead.pk}")
    return msg


@shared_task(base=TenantAwareTask, bind=True, max_retries=3)
def send_single_whatsapp(self, schema_name: str, lead_id: int, message: str,
                          template_id: int = None, sent_by_id: int = None,
                          variables: list = None, account_id: int = None):
    """
    Send a single WhatsApp message to one lead in the background (the app's
    send, workflows, and the retry of a send WhatsApp did not answer).
    Only a provider that could not be reached is retried; a refusal is
    recorded on the lead's thread with the reason.
    """
    from apps.communications.models import WhatsAppMessage, WhatsAppTemplate
    from apps.communications.providers.whatsapp import WhatsAppTemporaryError
    from apps.leads.models import Lead

    lead = Lead.objects.filter(pk=lead_id, is_deleted=False).first()
    if lead is None:
        logger.warning(f"[WA Single] Lead {lead_id} not found in {schema_name}")
        return
    template = WhatsAppTemplate.objects.filter(pk=template_id).first() if template_id else None
    sent_by = None
    if sent_by_id:
        from apps.authentication.models import Agent
        sent_by = Agent.objects.filter(pk=sent_by_id).first()

    try:
        deliver_single_whatsapp(lead, message=message, template=template, variables=variables,
                                account_id=account_id, sent_by=sent_by)
    except WhatsAppTemporaryError as exc:
        if self.request.retries >= self.max_retries:
            WhatsAppMessage.objects.create(
                lead=lead, sent_by=sent_by, direction="outbound",
                message_type="template" if template else "text",
                content=template.render(lead) if template else message,
                template=template, provider="meta_cloud", status="failed",
                error_message=f"WhatsApp did not answer after several tries: {exc}"[:500],
            )
            return
        raise self.retry(exc=exc, countdown=30 * (self.request.retries + 1))
    except Exception as exc:  # noqa: BLE001 — never lose a send without a trace
        logger.error(f"[WA Single] Failed for lead {lead_id}: {exc}", exc_info=True)
        WhatsAppMessage.objects.create(
            lead=lead, sent_by=sent_by, direction="outbound",
            message_type="template" if template else "text",
            content=message or (template.name if template else ""),
            template=template, provider="meta_cloud", status="failed",
            error_message=f"Could not send: {exc}"[:500],
        )


@shared_task(base=TenantAwareTask, bind=True, max_retries=3)
def send_single_sms(self, schema_name: str, lead_id: int, message: str,
                    sender_id: str = "", sent_by_id: int = None):
    """Send a single SMS to one lead."""
    from apps.communications.models import SMSLog
    from apps.leads.models import Lead, LeadActivity

    try:
        lead = Lead.objects.get(pk=lead_id, is_deleted=False)
        if lead.is_dnd:
            logger.warning(f"[SMS] Skipped DND lead {lead_id}")
            return

        sms_service = _get_sms_provider()
        msg_id = sms_service.send(phone=lead.phone, message=message, sender_id=sender_id)

        sent_by = None
        if sent_by_id:
            from apps.authentication.models import Agent
            sent_by = Agent.objects.filter(pk=sent_by_id).first()

        SMSLog.objects.create(
            lead=lead, phone_number=lead.phone, message=message,
            sender_id=sender_id, status="sent", sent_at=timezone.now(),
            provider_message_id=msg_id,
        )
        LeadActivity.objects.create(
            lead=lead, activity_type="sms",
            description=f"SMS sent: {message[:80]}",
            performed_by=sent_by,
        )
    except Exception as exc:
        raise self.retry(exc=exc, countdown=30 * (self.request.retries + 1))


# ============================================================
# Helpers
# ============================================================

def _resolve_campaign_audience(campaign):
    """Resolve campaign audience_filters to a queryset of leads."""
    from apps.leads.models import Lead
    from django.db.models import Q

    qs = Lead.objects.filter(is_deleted=False)
    filters = campaign.audience_filters or {}

    if status := filters.get("status"):
        qs = qs.filter(status=status)
    if city := filters.get("city"):
        qs = qs.filter(city__icontains=city)
    if source := filters.get("source"):
        qs = qs.filter(source=source)
    if assigned_to := filters.get("assigned_to"):
        qs = qs.filter(assigned_to_id=assigned_to)
    if batch := filters.get("batch"):
        qs = qs.filter(batch_id=batch)
    if tags := filters.get("tags"):
        for tag in tags:
            qs = qs.filter(tags__contains=tag)

    return list(qs)


# Campaign states in which a chunk must stop sending. "paused" and
# "cancelled" are the point of the Pause button; "failed" and "completed"
# mean something already finished this campaign.
HALTED_STATUSES = {"paused", "cancelled", "failed", "completed"}


def _fail_campaign(campaign, exc: Exception):
    """
    Mark a campaign failed with a reason an admin can act on.

    PlanLimitExceededException carries a sentence written for a person
    ("Daily SMS limit reached: 4000/4000"); anything else falls back to the
    exception text, which is at least a starting point. Never let this bury
    the original error — the caller re-raises.
    """
    from apps.core.exceptions import PlanLimitExceededException

    if isinstance(exc, PlanLimitExceededException):
        reason = str(getattr(exc, "detail", exc))
    else:
        reason = f"{exc.__class__.__name__}: {exc}"

    type(campaign).objects.filter(pk=campaign.pk).update(
        status="failed", failure_reason=reason[:500],
    )


def _campaign_halted(campaign_or_id, tag: str) -> bool:
    """
    Whether this campaign should stop sending right now.

    Pausing a campaign revokes the coordinator task, but by then the
    coordinator has usually finished and the per-chunk tasks are already
    queued with their countdowns — revoking it stops nothing. The chunks have
    to check for themselves, which is why this is consulted before a chunk
    starts AND between recipients: a 50-message chunk takes long enough that
    "stops after this chunk" is not what an admin pressing Pause means.

    Always re-read from the database; the campaign object a chunk loaded at
    start-up cannot know about a pause that happened since.
    """
    from apps.communications.models import BulkCampaign

    campaign_id = getattr(campaign_or_id, "pk", campaign_or_id)
    status = (
        BulkCampaign.objects.filter(pk=campaign_id)
        .values_list("status", flat=True)
        .first()
    )
    if status in HALTED_STATUSES:
        logger.info(f"[{tag}] Campaign {campaign_id} is {status} — stopping.")
        return True
    return False


def _current_plan():
    """
    This tenant's plan. Subscription lives in the shared schema, so it must be
    filtered by tenant — the unfiltered query returned whichever tenant's
    subscription came first and enforced that plan's caps on everyone.
    """
    from apps.core.quotas import current_plan

    return current_plan()


def _enforce_daily_limit(channel: str, count: int):
    """
    Refuse a campaign that would breach the plan's daily cap for its channel.

    Counts what has actually been sent today rather than assuming zero — the
    previous version compared `0 + count`, so a tenant could run twenty
    campaigns of just under the cap and never trip it. Only bulk sends are
    counted, matching what the plan field is named after.

    A missing subscription or an unreadable counter is not a reason to block a
    send, so both fall through permissively; the cap is a billing guardrail,
    not a security control.
    """
    from apps.communications.models import EmailLog, SMSLog, WhatsAppMessage
    from apps.core.exceptions import PlanLimitExceededException

    plan = _current_plan()
    if not plan:
        return

    today = timezone.localdate()

    if channel == "whatsapp":
        limit = plan.max_whatsapp_bulk_per_day
        used = WhatsAppMessage.objects.filter(
            direction="outbound", campaign__isnull=False, created_at__date=today,
        ).count()
    elif channel == "email":
        limit = plan.max_email_bulk_per_day
        used = EmailLog.objects.filter(
            campaign__isnull=False, created_at__date=today,
        ).count()
    elif channel == "sms":
        limit = plan.max_sms_per_day
        used = SMSLog.objects.filter(
            campaign__isnull=False, created_at__date=today,
        ).count()
    else:
        return

    if not limit:
        return  # 0/None on the plan means unlimited

    if used + count > limit:
        raise PlanLimitExceededException(
            limit_type=f"{channel}_per_day",
            current=used,
            max_allowed=limit,
        )


def _check_daily_whatsapp_limit(schema_name: str, count: int):
    """Back-compat shim for the WhatsApp coordinator."""
    _enforce_daily_limit("whatsapp", count)


def _check_campaign_completion(campaign_id: str):
    """
    Mark the campaign complete once every recipient has been processed.

    Scoped to status="running": the previous version updated unconditionally,
    so the last chunk of a campaign an admin had just PAUSED would flip it to
    "completed" — the pause silently undone, and the remaining recipients
    stranded as pending under a campaign that claims it finished.
    """
    from apps.communications.models import BulkCampaign, CampaignRecipient

    pending = CampaignRecipient.objects.filter(
        campaign_id=campaign_id, status="pending"
    ).count()
    if pending:
        return
    BulkCampaign.objects.filter(pk=campaign_id, status="running").update(
        status="completed", completed_at=timezone.now()
    )


def _get_whatsapp_provider(account=None):
    """
    Build the WhatsApp provider for one of the tenant's accounts — the
    default one when none is given.

    The provider and its credentials come from the tenant's own WhatsApp
    account, not from a template or global settings — every tenant sends
    through their own WhatsApp Business account. Returns (provider, slug) so
    callers can record which provider actually sent the message; slug is
    "mock" when the account isn't configured (or activated).
    """
    from apps.communications.models import WhatsAppConfig
    from apps.communications.providers.whatsapp import build_provider

    config = account if account is not None else WhatsAppConfig.get_default()
    provider = build_provider(config)
    slug = config.provider if (config and config.is_active) else "mock"
    return provider, slug


def campaign_sender(campaign):
    """The account a WhatsApp campaign sends from (see whatsapp_accounts)."""
    from apps.communications.whatsapp_accounts import resolve_sender

    return resolve_sender(account_id=campaign.whatsapp_account_id, template=campaign.template)


def _get_sms_provider():
    """
    The tenant's SMS provider, or the mock when none is configured.

    This used to return MockSMSProvider() unconditionally — so every bulk SMS
    campaign logged a fake message id, marked every recipient "sent", and
    delivered nothing. The campaign reported 100% success and no SMS existed.

    Credentials are platform-level (settings) because there is no per-tenant
    SMS config model yet, unlike WhatsApp. Add one before selling SMS to
    tenants who need their own sender ID and billing.
    """
    from django.conf import settings

    from apps.communications.providers.sms import MockSMSProvider, MSG91Provider

    if getattr(settings, "MSG91_AUTH_KEY", ""):
        return MSG91Provider()

    logger.warning(
        "[SMS] No provider configured (MSG91_AUTH_KEY unset) — messages are "
        "logged, not sent."
    )
    return MockSMSProvider()


def whatsapp_launch_problem(campaign) -> str:
    """
    Why this WhatsApp campaign can't go out, as a sentence — or "".

    Shared by the launch button and the scheduler so a scheduled campaign is
    held to exactly the rules a manual launch is.
    """
    from apps.communications.whatsapp_ready import (
        NOT_CONNECTED, mock_allowed, unmapped_placeholders, whatsapp_connected,
    )

    sender = campaign_sender(campaign)
    if sender.error:
        return sender.error
    if not whatsapp_connected(sender.account) and not mock_allowed():
        if sender.account is not None and campaign.whatsapp_account_id:
            return (f'The sending number "{sender.account.label}" isn\'t connected. '
                    "Send it a test message in Settings → WhatsApp, or pick another number.")
        return NOT_CONNECTED["message"]
    template = campaign.template
    if template is None:
        return "Pick a template before launching."
    if not template.is_active or template.status != "approved":
        return f'"{template.name}" is no longer an active, approved template.'
    missing = unmapped_placeholders(template)
    if missing:
        nums = ", ".join("{{%d}}" % n for n in missing)
        return f'Template "{template.name}" has unmapped variables ({nums}). Map them in Communications → Templates.'
    from apps.communications.whatsapp_ready import template_send_problem

    return template_send_problem(template)


def template_send_options(template) -> dict:
    """The template's language, and its media header file, for the provider."""
    if template is None:
        return {}
    opts = {"language": template.language or None}
    if template.header_type in ("image", "video", "document") and template.header_media_url:
        opts["header"] = {"type": template.header_type, "url": template.header_media_url}
    return opts


def _extract_variables(template, lead) -> list:
    """Ordered values for {{1}}..{{N}} from the template's mapping."""
    if not template:
        return []
    from apps.communications.whatsapp_ready import template_values

    return template_values(template, lead)


@shared_task(base=TenantAwareTask, bind=True)
def launch_scheduled_campaigns(self, schema_name: str = None):
    """
    Beat-scheduled task: check for campaigns scheduled to start now.
    Runs every 5 minutes. Dispatches per-tenant if schema_name given,
    otherwise dispatches across all tenants.
    """
    from apps.communications.models import BulkCampaign
    from django.db import connection

    if not schema_name:
        from apps.core.utils import get_all_tenant_schemas
        for schema in get_all_tenant_schemas():
            launch_scheduled_campaigns.apply_async(
                args=[schema], queue="bulk_ops"
            )
        return

    now = timezone.now()
    due_campaigns = BulkCampaign.objects.filter(
        status="scheduled",
        scheduled_at__lte=now,
    )

    TASK_MAP = {
        "whatsapp": send_bulk_whatsapp_campaign,
        "email": send_bulk_email_campaign,
        "sms": send_bulk_sms_campaign,
    }

    for campaign in due_campaigns:
        task_fn = TASK_MAP.get(campaign.channel)
        if not task_fn:
            logger.warning(
                f"[Task] Scheduled campaign {campaign.name} has unknown channel "
                f"'{campaign.channel}' — skipping."
            )
            continue

        if campaign.channel == "whatsapp":
            refusal = whatsapp_launch_problem(campaign)
            if refusal:
                BulkCampaign.objects.filter(pk=campaign.pk, status="scheduled").update(
                    status="failed", failure_reason=refusal[:500],
                )
                logger.warning(f"[Task] Scheduled campaign {campaign.name} not launched: {refusal}")
                continue

        # Claim it first, conditionally. Beat ticks every few minutes and the
        # coordinator only marks the campaign "running" once it actually
        # starts — so a backed-up queue let the next tick dispatch the same
        # campaign again, sending the whole audience twice. Whoever wins this
        # UPDATE owns the launch.
        claimed = BulkCampaign.objects.filter(
            pk=campaign.pk, status="scheduled"
        ).update(status="running", started_at=timezone.now())
        if not claimed:
            continue

        task_fn.apply_async(
            args=[schema_name, str(campaign.id)],
            queue="bulk_ops",
        )
        logger.info(f"[Task] Launched scheduled campaign: {campaign.name}")


@shared_task(base=TenantAwareTask, bind=True)
def sync_whatsapp_templates(self, schema_name: str = None):
    """
    Beat, hourly: pull WhatsApp templates from Meta for every tenant with a
    Meta Cloud number, so templates made in WhatsApp Manager appear in the CRM
    and approval states stay current even when Meta's template-status webhook
    is not subscribed. Tenants without such a number do nothing.
    """
    if not schema_name:
        from apps.core.utils import get_all_tenant_schemas

        for schema in get_all_tenant_schemas():
            sync_whatsapp_templates.apply_async(args=[schema], queue="default")
        return None

    from apps.communications.meta_templates import pull_all, syncable
    from apps.communications.models import WhatsAppConfig

    accounts = [a for a in WhatsAppConfig.objects.filter(provider="meta_cloud") if syncable(a)]
    if not accounts:
        return None
    result = pull_all(accounts)
    for err in result.get("errors") or []:
        logger.warning("[WA templates] %s: %s", schema_name, err)
    return result


@shared_task(
    base=TenantAwareTask,
    bind=True,
    max_retries=3,
    default_retry_delay=60,
    queue="integrations",
)
def save_whatsapp_media(self, schema_name: str, message_id: str):
    """
    Download one received WhatsApp photo / video / voice note / document into
    the tenant's private storage (the "WhatsApp media" add-on). Network
    failures are retried; Meta refusing (expired id) is final.
    """
    import requests

    from apps.communications import wa_media
    from apps.communications.models import WhatsAppMessage

    msg = WhatsAppMessage.objects.filter(pk=message_id).select_related("account").first()
    if msg is None:
        return "missing"
    try:
        return wa_media.save_media(msg)
    except requests.RequestException as exc:
        raise self.retry(exc=exc)
