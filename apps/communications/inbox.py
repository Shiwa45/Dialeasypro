"""
TeleCRM Backend — apps/communications/inbox.py

The WhatsApp inbox: every lead with a WhatsApp message — sent or received,
on any of the tenant's numbers — newest conversation first, with what is
still unread.

Before this a customer's reply was stored on the lead and shown only to
somebody who happened to open that lead's WhatsApp tab. Nothing listed the
leads that had written, nothing counted what was unread, and the live
"message_received" event the webhook sent went to no screen that listened.

A conversation here is a LEAD, not a WhatsAppConversation row: those exist only
for Meta Cloud numbers, and a lead's thread already spans every number and
provider it has talked on. A lead that has only been messaged (a template, a
campaign) is a conversation too: a message the business sent that the inbox
did not show looked like a message that was never sent. `replied=1` narrows
the list to leads who have written back.

Read state lives on the inbound message (`seen_at`) and is shared by the team:
whoever opens the thread clears it for everyone, as in a shared mailbox.
"""
import logging
from datetime import timedelta

from django.db.models import Count, Exists, Max, OuterRef, Q, Subquery
from django.utils import timezone

logger = logging.getLogger(__name__)

#: Meta's customer-service window: a business may send free text only this
#: long after the customer's last message; after it, only a template.
REPLY_WINDOW = timedelta(hours=24)

#: Newest messages returned for one thread.
THREAD_LIMIT = 200


def _visible_leads(agent):
    """
    The leads this person may see, as a flat id subquery.

    `leads_visible_to` can be `.distinct()` over team joins; aggregating over
    it directly would count a message once per join row. Filtering by id
    keeps the counts honest.
    """
    from apps.leads.models import Lead
    from apps.leads.views import leads_visible_to

    return Lead.objects.filter(pk__in=leads_visible_to(agent).values("pk"))


def conversations(agent, params=None):
    """
    The inbox for `agent`: one row per lead with any WhatsApp message, newest
    activity first.

    `params` (a QueryDict or dict) narrows it:
      unread=1        only conversations with unread messages
      replied=1       only leads who have written in
      mine=1          only leads assigned to me
      unassigned=1    only leads with no owner
      agent=<id>      only leads assigned to this agent
      account=<id>    only conversations that used this WhatsApp number
      q=<text>        lead name or phone contains
    """
    from apps.communications.models import WhatsAppMessage

    params = params or {}
    last = WhatsAppMessage.objects.filter(lead=OuterRef("pk")).order_by("-created_at")

    qs = (
        _visible_leads(agent)
        .annotate(
            wa_last_at=Max("whatsapp_messages__created_at"),
            wa_last_inbound_at=Max(
                "whatsapp_messages__created_at",
                filter=Q(whatsapp_messages__direction="inbound"),
            ),
            wa_unread=Count(
                "whatsapp_messages",
                filter=Q(whatsapp_messages__direction="inbound",
                         whatsapp_messages__seen_at__isnull=True),
            ),
            wa_last_text=Subquery(last.values("content")[:1]),
            wa_last_direction=Subquery(last.values("direction")[:1]),
            wa_last_type=Subquery(last.values("message_type")[:1]),
            wa_last_status=Subquery(last.values("status")[:1]),
            wa_last_account=Subquery(last.values("account_id")[:1]),
            wa_last_template=Subquery(last.values("template__name")[:1]),
        )
        .filter(wa_last_at__isnull=False)
        .select_related("assigned_to")
    )

    def flag(name):
        return str(params.get(name, "")).lower() in ("1", "true", "yes")

    if flag("unread"):
        qs = qs.filter(wa_unread__gt=0)
    if flag("replied"):
        qs = qs.filter(wa_last_inbound_at__isnull=False)
    if flag("mine"):
        qs = qs.filter(assigned_to=agent)
    if flag("unassigned"):
        qs = qs.filter(assigned_to__isnull=True)
    if (owner := params.get("agent")) not in (None, ""):
        try:
            qs = qs.filter(assigned_to_id=int(owner))
        except (TypeError, ValueError):
            pass
    if (account := params.get("account")) not in (None, ""):
        try:
            qs = qs.filter(Exists(
                WhatsAppMessage.objects.filter(lead=OuterRef("pk"), account_id=int(account))
            ))
        except (TypeError, ValueError):
            pass
    if term := str(params.get("q", "")).strip():
        qs = qs.filter(Q(name__icontains=term) | Q(phone__icontains=term))

    return qs.order_by("-wa_last_at", "-pk")


def window(last_inbound_at, now=None):
    """Whether free text may still be sent, and until when."""
    if last_inbound_at is None:
        return {"open": False, "closes_at": None}
    closes = last_inbound_at + REPLY_WINDOW
    return {"open": closes > (now or timezone.now()), "closes_at": closes}


def summary(agent):
    """Unread totals for the badge."""
    from apps.communications.models import WhatsAppMessage

    totals = WhatsAppMessage.objects.filter(
        direction="inbound", seen_at__isnull=True,
        lead__in=_visible_leads(agent).values("pk"),
    ).aggregate(messages=Count("pk"), conversations=Count("lead", distinct=True))
    return {
        "unread_conversations": totals["conversations"] or 0,
        "unread_messages": totals["messages"] or 0,
    }


def mark_seen(lead):
    """Clear the lead's unread messages. Returns how many were cleared."""
    from apps.communications.models import WhatsAppMessage

    return WhatsAppMessage.objects.filter(
        lead=lead, direction="inbound", seen_at__isnull=True,
    ).update(seen_at=timezone.now())


def unread_count(lead):
    from apps.communications.models import WhatsAppMessage

    return WhatsAppMessage.objects.filter(
        lead=lead, direction="inbound", seen_at__isnull=True,
    ).count()


def message_arrived(lead, preview, *, is_new_lead=False):
    """
    Tell people a customer has written. Called once per stored inbound
    message, after it is saved; never raises.

    - Every open CRM tab for the lead's owner, and the admins' monitor
      screens, get a live `whatsapp_inbox` event so the inbox and its badge
      refresh at once.
    - The owner gets a notification (bell, phone) — but only when this
      message starts a new unread run. A customer who sends five messages in
      a row is one notification, not five; the inbox count says the rest.
    """
    from django.db import connection

    preview = (preview or "").strip()[:100] or "[media]"
    payload = {
        "lead_id": lead.pk,
        "lead_name": lead.name,
        "phone": lead.phone,
        "channel": "whatsapp",
        "message_preview": preview,
        "new_lead": bool(is_new_lead),
    }
    schema = connection.schema_name

    try:
        from apps.core.consumers import broadcast_to_monitors, send_agent_notification

        if lead.assigned_to_id:
            send_agent_notification(schema_name=schema, agent_id=lead.assigned_to_id,
                                    event_type="whatsapp_inbox", data=payload)
        broadcast_to_monitors(schema_name=schema, event_type="whatsapp_inbox", data=payload)
    except Exception as exc:  # noqa: BLE001 — realtime is never load-bearing
        logger.debug("[WA Inbox] realtime push skipped: %s", exc)

    if not lead.assigned_to_id:
        return
    try:
        if unread_count(lead) != 1:
            return
        from apps.authentication.models import NotificationKind
        from apps.authentication.notifications import notify

        notify(
            lead.assigned_to_id,
            NotificationKind.WHATSAPP_REPLY,
            f"{lead.name} wrote on WhatsApp" if not is_new_lead else f"New WhatsApp lead: {lead.name}",
            body=preview,
            lead_id=lead.pk,
            url=f"/inbox/{lead.pk}",
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("[WA Inbox] notification for lead %s failed: %s", lead.pk, exc)


# ============================================================
# "Not in CRM": people who wrote in but are not leads
# ============================================================
#
# A message from a number with no lead no longer opens one by itself (see
# WhatsAppConfig.create_leads_from_inbound). It is kept on a conversation
# with no lead and listed here, one row per person, until someone presses
# "Add as lead" — or a lead with that number arrives some other way (a lead
# form, an import, typed in), which takes the chat over automatically.

def adopt_contact_chats(lead) -> int:
    """
    Give `lead` the chats its number had before it was a lead. Returns how many
    messages moved. Safe to call any number of times.
    """
    from apps.communications.models import WhatsAppConversation, WhatsAppMessage

    phone = (getattr(lead, "phone", "") or "").strip()
    if not phone or getattr(lead, "is_deleted", False):
        return 0
    convs = WhatsAppConversation.objects.filter(lead__isnull=True, contact_phone=phone)
    conv_ids = list(convs.values_list("pk", flat=True))
    if not conv_ids:
        return 0
    moved = WhatsAppMessage.objects.filter(lead__isnull=True, conversation_id__in=conv_ids).update(lead=lead)
    convs.update(lead=lead, updated_at=timezone.now())
    if moved:
        logger.info("[WA Inbox] %s earlier message(s) from %s joined lead %s", moved, phone[-4:], lead.pk)
    return moved


def _contact_conversations(agent):
    """Lead-less conversations on the numbers this person may use."""
    from apps.communications.models import WhatsAppConfig, WhatsAppConversation
    from apps.communications.whatsapp_accounts import allowed_account_ids

    qs = WhatsAppConversation.objects.filter(lead__isnull=True)
    ids = allowed_account_ids(agent)
    if ids is not None:
        numbers = WhatsAppConfig.objects.filter(pk__in=ids).values_list("phone_number_id", flat=True)
        qs = qs.filter(business_phone_number_id__in=[n for n in numbers if n])
    return qs


def contacts(agent, params=None):
    """
    One row per person not in the CRM who has written in, newest first:
    the conversation (its id opens the thread), the last message and the
    unread count.
    """
    from apps.communications.models import WhatsAppMessage

    params = params or {}
    last = WhatsAppMessage.objects.filter(conversation=OuterRef("pk")).order_by("-created_at")
    qs = (
        _contact_conversations(agent)
        .annotate(
            wa_last_at=Max("messages__created_at"),
            wa_unread=Count("messages", filter=Q(messages__direction="inbound",
                                                 messages__seen_at__isnull=True)),
            wa_last_text=Subquery(last.values("content")[:1]),
            wa_last_type=Subquery(last.values("message_type")[:1]),
        )
        .filter(wa_last_at__isnull=False)
        .order_by("-wa_last_at")
    )
    if str(params.get("unread", "")).lower() in ("1", "true", "yes"):
        qs = qs.filter(wa_unread__gt=0)
    if term := str(params.get("q", "")).strip():
        qs = qs.filter(Q(whatsapp_profile_name__icontains=term) | Q(contact_phone__icontains=term))
    # A person whose ad click opened a second thread is still one row.
    seen, rows = set(), []
    for conv in qs[:500]:
        if conv.contact_wa_id in seen:
            continue
        seen.add(conv.contact_wa_id)
        rows.append(conv)
    return rows


def contact_conversation(agent, conversation_id):
    """The lead-less conversation, if this person may see it."""
    return _contact_conversations(agent).filter(pk=conversation_id).first()


def contact_messages(conversation):
    """Every message from this person while they were not a lead, oldest first."""
    from apps.communications.models import WhatsAppMessage

    msgs = list(
        WhatsAppMessage.objects.filter(
            lead__isnull=True, conversation__contact_wa_id=conversation.contact_wa_id,
            conversation__business_phone_number_id=conversation.business_phone_number_id,
        ).select_related("account", "template").order_by("-created_at")[:THREAD_LIMIT]
    )
    msgs.reverse()
    return msgs


def mark_contact_seen(conversation) -> int:
    from apps.communications.models import WhatsAppMessage

    return WhatsAppMessage.objects.filter(
        lead__isnull=True, direction="inbound", seen_at__isnull=True,
        conversation__contact_wa_id=conversation.contact_wa_id,
    ).update(seen_at=timezone.now())


def contact_summary(agent) -> dict:
    from apps.communications.models import WhatsAppMessage

    convs = _contact_conversations(agent)
    unread = WhatsAppMessage.objects.filter(
        lead__isnull=True, direction="inbound", seen_at__isnull=True, conversation__in=convs,
    ).aggregate(messages=Count("pk"), people=Count("conversation__contact_wa_id", distinct=True))
    return {
        "not_in_crm": convs.values("contact_wa_id").distinct().count(),
        "not_in_crm_unread": unread["people"] or 0,
    }


class AddLeadError(Exception):
    """Shown to the person who pressed Add as lead."""


def add_lead_from_contact(conversation, agent, *, name="", assign_to=None, campaign=None):
    """
    Make the person behind a lead-less conversation a lead, and give it their
    chat. If a lead with their number exists by now (a form arrived, someone
    typed it in), that lead takes the chat instead and nothing is created.

    Returns (lead, created).
    """
    from apps.core.constants import LeadPriority, LeadSource, LeadStatus
    from apps.core.quotas import enforce_lead_quota, note_leads_created
    from apps.leads.models import Lead, LeadActivity, LeadBatch

    phone = (conversation.contact_phone or "").strip()
    if not phone:
        raise AddLeadError("This chat has no phone number to make a lead from.")

    existing = Lead.objects.filter(phone=phone, is_deleted=False).order_by("id").first()
    if existing is not None:
        adopt_contact_chats(existing)
        return existing, False

    enforce_lead_quota(1)
    if campaign is not None and not campaign.is_active:
        campaign = None
    if assign_to is None and campaign is not None:
        assign_to = campaign.next_member()
    if assign_to is None and not getattr(agent, "is_manager", False):
        assign_to = agent  # an agent who adds someone looks after them

    source = LeadSource.META_CTWA if conversation.is_ad_referred else LeadSource.WHATSAPP
    batch = LeadBatch.open_for_source(source)
    first = contact_messages(conversation)
    first_text = next((m.content for m in first if m.direction == "inbound" and m.content), "")
    lead = Lead.objects.create(
        batch=batch,
        name=(name or conversation.whatsapp_profile_name or "WhatsApp Lead").strip()[:200],
        phone=phone,
        source=source,
        status=LeadStatus.NEW,
        priority=LeadPriority.WARM,
        assigned_to=assign_to,
        assigned_at=timezone.now() if assign_to else None,
        campaign=campaign,
        campaign_name=(conversation.meta_campaign_name or "")[:300],
        ad_name=(conversation.meta_ad_name or "")[:300],
        source_meta={
            "channel": "whatsapp",
            "wa_id": conversation.contact_wa_id,
            "business_phone_number_id": conversation.business_phone_number_id,
            "first_message": first_text[:1000],
            "added_from_inbox_by": getattr(agent, "pk", None),
        },
    )
    note_leads_created(1)
    if batch is not None:
        batch.note_leads_added(1)
    adopt_contact_chats(lead)
    LeadActivity.objects.create(
        lead=lead, performed_by=agent if getattr(agent, "pk", None) else None, activity_type="imported",
        description=f"Added as a lead from the WhatsApp inbox by {getattr(agent, 'name', 'someone')}",
        meta={"source": source, "conversation_id": str(conversation.pk)},
    )
    return lead, True


def contact_message_arrived(conversation, preview):
    """Live refresh for a message from someone not in the CRM. Never raises."""
    from django.db import connection

    try:
        from apps.core.consumers import broadcast_to_monitors

        broadcast_to_monitors(schema_name=connection.schema_name, event_type="whatsapp_inbox", data={
            "lead_id": None, "conversation_id": str(conversation.pk) if conversation else "",
            "lead_name": getattr(conversation, "whatsapp_profile_name", "") or "",
            "phone": getattr(conversation, "contact_phone", ""),
            "channel": "whatsapp", "message_preview": (preview or "")[:100], "new_lead": False,
            "not_in_crm": True,
        })
    except Exception as exc:  # noqa: BLE001
        logger.debug("[WA Inbox] realtime push skipped: %s", exc)
