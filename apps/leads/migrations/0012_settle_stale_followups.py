"""
Close the follow-ups that were left "overdue" by the bug fixed alongside this
migration (see followup_rules.settle_followups).

Only automatic follow-ups were ever closed by later work on a lead, so a
follow-up scheduled by hand stayed open — and the lead stayed under Overdue —
after the agent had called the lead and marked it Lost, Interested or
anything else. This applies the new rules to what is already in the database:

  * the lead is closed (Lost, Won, Not interested, Invalid, Duplicate)
    → every open follow-up on it is done;
  * after the follow-up fell due (15 minutes' grace), the lead was reached on
    a call, given a call outcome, or had its status changed by a person
    → that follow-up is done.

Then each touched lead's next_followup_at is recomputed and the reminders of
the closed follow-ups are marked read.
"""
from datetime import timedelta

from django.db import migrations
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

FINAL = ["converted", "lost", "duplicate", "not_interested", "invalid"]
GRACE = timedelta(minutes=15)


def settle(apps, schema_editor):
    FollowUp = apps.get_model("leads", "FollowUp")
    Lead = apps.get_model("leads", "Lead")
    LeadActivity = apps.get_model("leads", "LeadActivity")
    CallLog = apps.get_model("calls", "CallLog")
    Notification = apps.get_model("authentication", "Notification")

    now = timezone.now()
    open_fus = FollowUp.objects.filter(is_completed=False)

    closed_ids = list(open_fus.filter(lead__status__in=FINAL).values_list("pk", flat=True))

    called = CallLog.objects.filter(
        lead_id=OuterRef("lead_id"),
        started_at__gte=OuterRef("scheduled_at") - GRACE,
    ).filter(Q(is_connected=True) | Q(disposition__isnull=False))
    status_changed = LeadActivity.objects.filter(
        lead_id=OuterRef("lead_id"),
        activity_type="status_change",
        performed_by__isnull=False,
        timestamp__gte=OuterRef("scheduled_at") - GRACE,
    )
    done_ids = list(
        open_fus.exclude(pk__in=closed_ids)
        .filter(scheduled_at__lte=now)
        .filter(Exists(called) | Exists(status_changed))
        .values_list("pk", flat=True)
    )

    if closed_ids:
        FollowUp.objects.filter(pk__in=closed_ids).update(
            is_completed=True, completed_at=now, completion_notes="Lead closed (tidied up by an update).",
        )
    if done_ids:
        FollowUp.objects.filter(pk__in=done_ids).update(
            is_completed=True, completed_at=now,
            completion_notes="Done — the lead was called or updated after it fell due (tidied up by an update).",
        )
    ids = closed_ids + done_ids
    if not ids:
        return

    Notification.objects.filter(followup_id_ref__in=ids, is_read=False).update(is_read=True, read_at=now)

    lead_ids = set(FollowUp.objects.filter(pk__in=ids).values_list("lead_id", flat=True))
    for lead in Lead.objects.filter(pk__in=lead_ids).only("pk", "next_followup_at"):
        earliest = (
            FollowUp.objects.filter(lead_id=lead.pk, is_completed=False)
            .order_by("scheduled_at").values_list("scheduled_at", flat=True).first()
        )
        if lead.next_followup_at != earliest:
            Lead.objects.filter(pk=lead.pk).update(next_followup_at=earliest)


class Migration(migrations.Migration):
    dependencies = [
        ("leads", "0011_clean_queue_filters"),
        ("calls", "0010_recording_match_kinds"),
        ("authentication", "0009_notification_whatsapp_reply"),
    ]

    operations = [migrations.RunPython(settle, migrations.RunPython.noop)]
