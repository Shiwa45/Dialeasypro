"""
TeleCRM Backend — apps/leads/followup_rules.py

Whose follow-up is it, and who is told about it.

One rule, applied everywhere a follow-up is created, moved or announced:

    An open follow-up on an assigned lead belongs to the lead's agent.

Before this, ownership was decided differently in each place and drifted:

  * A follow-up belonged to whoever CREATED it. A team lead or manager
    scheduling one on an agent's lead got the reminders themselves; the agent
    who actually had to make the call was never told.
  * The auto follow-up booked by a call outcome went to whoever made the call.
  * Reassigning a lead (bulk assign, distribution, editing the lead) left its
    open follow-ups with the previous agent, who kept getting reminders for a
    lead they could no longer open, while the new agent got none.
  * Reminders went out for deleted leads and to deactivated agents.

`deliverable()` is the safety net under all of it: reminders, the overdue
chase and the phone's reminder list only ever cover follow-ups whose
recipient still owns the lead. Even if some future code path reassigns a lead
without calling `follow_lead_owner()`, the previous agent stops being told.
"""
from django.db.models import F, OuterRef, Q, Subquery
from django.utils import timezone
from rest_framework import serializers

from apps.core.constants import AgentRole

# Roles that see every lead, so may own a follow-up on an unassigned one.
_SEES_ALL = (AgentRole.ADMIN, AgentRole.MANAGER)


def owner_for(lead, *, actor, requested=None):
    """
    Who a new follow-up on `lead` belongs to.

    - The lead's agent, if it has one. Asking for anyone else is refused
      rather than silently overridden: the follow-up would never ring for
      them, and "reassign the lead" is the honest answer.
    - On an unassigned lead: `requested` if given (managers and admins only,
      active agents only), otherwise the person scheduling it.
    """
    owner_id = lead.assigned_to_id
    requested_id = getattr(requested, "pk", requested)

    if owner_id:
        if requested_id and requested_id != owner_id:
            raise serializers.ValidationError({
                "assigned_to": "Follow-ups go to the lead's agent. Reassign the lead to change who follows up.",
            })
        return lead.assigned_to

    if requested_id and requested_id != actor.pk:
        if getattr(actor, "role", None) not in _SEES_ALL:
            raise serializers.ValidationError({
                "assigned_to": "Only a manager or admin can schedule a follow-up for someone else.",
            })
        if not getattr(requested, "is_active", False):
            raise serializers.ValidationError({"assigned_to": "That agent is not active."})
        return requested
    return actor


def deliverable(followups):
    """
    Narrow a FollowUp queryset to those whose assignee should be told.

    Live lead, active assignee, and the assignee owns the lead — or, on an
    unassigned lead, is a manager/admin who can still open it.
    """
    return followups.filter(
        lead__is_deleted=False,
        assigned_to__is_active=True,
    ).filter(
        Q(lead__assigned_to=F("assigned_to"))
        | Q(lead__assigned_to__isnull=True, assigned_to__role__in=_SEES_ALL)
    )


def follow_lead_owner(lead_ids) -> int:
    """
    Move the open follow-ups of these leads to each lead's current agent.

    Call after any change of a lead's agent. Moved follow-ups get their
    reminder re-armed for the new agent, and the previous agent's unread
    notifications about them are marked read (they point at a lead that
    person can no longer open). Returns how many follow-ups moved.
    """
    from apps.authentication.models import Notification
    from apps.leads.models import FollowUp, Lead

    ids = list(lead_ids)
    if not ids:
        return 0

    stale = (
        FollowUp.objects.filter(lead_id__in=ids, is_completed=False, lead__assigned_to__isnull=False)
        .exclude(assigned_to=F("lead__assigned_to"))
    )
    moved_ids = list(stale.values_list("pk", flat=True))
    if not moved_ids:
        return 0

    owner = Lead.objects.filter(pk=OuterRef("lead_id")).values("assigned_to")[:1]
    FollowUp.objects.filter(pk__in=moved_ids).update(
        assigned_to=Subquery(owner),
        reminder_sent=False,
        reminder_sent_at=None,
    )

    now = timezone.now()
    Notification.objects.filter(followup_id_ref__in=moved_ids, is_read=False).update(
        is_read=True, read_at=now,
    )
    return len(moved_ids)


def retire_notifications(followup_ids) -> None:
    """A finished follow-up has nothing left to tell anyone: clear its unread
    reminders from every bell, so "Overdue: …" does not linger after it is done."""
    from apps.authentication.models import Notification

    Notification.objects.filter(followup_id_ref__in=list(followup_ids), is_read=False).update(
        is_read=True, read_at=timezone.now(),
    )


# ============================================================
# Settling follow-ups once the lead has been dealt with
# ============================================================
#
# A follow-up is a reminder to deal with a lead. Before this, only the
# AUTOMATIC follow-ups (booked by a call outcome) were ever closed by later
# work on the lead: one scheduled by hand stayed open until someone ticked it
# "done" — so an agent who rang the lead, spoke to them and marked it Lost
# still saw it under Overdue, and so did their manager, for ever.
#
# Now:
#   * the lead is closed (Lost, Won, Not interested, Invalid, Duplicate)
#     → every open follow-up on it is done;
#   * the agent reached the lead, saved a call outcome, or changed its status
#     by hand → the follow-ups that were already due are done (a later one,
#     e.g. "call again next Monday", stays).

# A follow-up due in the next few minutes counts as due: the agent who calls
# at 10:55 for an 11:00 follow-up has done it.
DUE_GRACE_MINUTES = 15


def settle_followups(lead, *, everything: bool = False, note: str = "", at=None) -> int:
    """
    Mark the lead's open follow-ups done — all of them, or only those due by
    `at` (default now; a call passes its own start time, so a call log the
    phone uploads a day late does not tick off today's follow-ups). Retires
    their reminders and refreshes Lead.next_followup_at, which is what the
    Overdue filter, badge and counts read. Returns how many closed.
    """
    from datetime import timedelta

    from apps.leads.models import FollowUp

    open_fus = FollowUp.objects.filter(lead_id=lead.pk, is_completed=False)
    if not everything:
        when = min(at or timezone.now(), timezone.now())
        open_fus = open_fus.filter(scheduled_at__lte=when + timedelta(minutes=DUE_GRACE_MINUTES))
    ids = list(open_fus.values_list("pk", flat=True))
    if ids:
        FollowUp.objects.filter(pk__in=ids).update(
            is_completed=True, completed_at=timezone.now(), completion_notes=note[:500],
        )
        retire_notifications(ids)
    lead.refresh_next_followup()
    return len(ids)


def settle_after_status_change(lead, new_status: str, *, by_person: bool) -> int:
    """
    The lead's status changed. Closing it settles every follow-up; any other
    change made by a person settles the ones already due. A workflow moving a
    lead along by itself settles nothing unless it closes the lead.
    """
    from apps.core.constants import LeadStatus

    label = dict(LeadStatus.CHOICES).get(new_status, new_status)
    if new_status in LeadStatus.FINAL_STATUSES:
        return settle_followups(lead, everything=True, note=f"Lead closed: {label}.")
    if by_person:
        return settle_followups(lead, note=f"Done — status updated to {label}.")
    return 0


# ============================================================
# Overdue and due today — one definition for every count and list
# ============================================================
#
# The app's home card counted follow-ups dated today (overdue ones from this
# morning included, and twice for a lead with two), the Overdue count counted
# leads, and the Follow-ups screen's "Due Today" tab sent a filter the API did
# not have, so it listed every lead. Three numbers that could never agree.
#
# Both are by lead, on its next open follow-up (Lead.next_followup_at), and a
# lead is in exactly one: overdue if that moment has passed, due today if it
# is later today in the tenant's timezone.

def _today_bounds():
    from datetime import datetime, time, timedelta

    now = timezone.now()
    tomorrow = timezone.localdate() + timedelta(days=1)
    end = timezone.make_aware(datetime.combine(tomorrow, time.min), timezone.get_current_timezone())
    return now, end


def overdue_leads(leads):
    now, _ = _today_bounds()
    return leads.filter(next_followup_at__isnull=False, next_followup_at__lt=now)


def due_today_leads(leads):
    now, end = _today_bounds()
    return leads.filter(next_followup_at__gte=now, next_followup_at__lt=end)
