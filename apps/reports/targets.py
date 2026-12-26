"""
TeleCRM Backend — apps/reports/targets.py

Target vs Achievement.

Targets (AgentTarget) are set per agent by an admin or manager: calls per
day / week / month and sales in ₹ per day / week / month. A blank figure is
worked out from the others at the same daily rate — fill in only "₹3,00,000 a
month" and the week and day follow (₹3,00,000 × 7 / days in the month, …).
The year's target is twelve months; "since joining" is the daily rate × the
days since the agent joined.

Achieved sales are the Deal value of leads that are Converted / Won now,
credited to the agent who converted them, on the day they did — read from the
lead's activity trail (a status change on the lead page, or a call outcome
such as "Sale done"). Lead.updated_at is never used: any later edit would move
the sale into another month. A lead converted, re-opened and converted again
counts once, on its latest conversion.

Achieved calls are calls the agent made (any direction, answered or not); the
answered ones are reported alongside.
"""
from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal

from django.db.models import Count, Q
from django.utils import timezone

from apps.core.constants import AgentRole, LeadStatus

PERIODS = ("today", "week", "month", "year", "since_joining")
#: Roles listed on the targets screen even before they have a target.
TARGET_ROLES = {AgentRole.AGENT, AgentRole.SENIOR_AGENT}
#: Roles that may be given a target.
TARGETABLE_ROLES = {AgentRole.ADMIN, AgentRole.MANAGER, AgentRole.SENIOR_AGENT, AgentRole.AGENT}


# ============================================================
# Formatting
# ============================================================

def inr(amount) -> str:
    """₹ with Indian digit grouping: 1234567.5 → ₹12,34,568."""
    value = int(Decimal(str(amount or 0)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    sign = "-" if value < 0 else ""
    digits = str(abs(value))
    if len(digits) > 3:
        head, tail = digits[:-3], digits[-3:]
        groups = []
        while len(head) > 2:
            groups.insert(0, head[-2:])
            head = head[:-2]
        if head:
            groups.insert(0, head)
        digits = ",".join(groups) + "," + tail
    return f"{sign}₹{digits}"


def _num(value) -> float:
    return float(value or 0)


# ============================================================
# Periods
# ============================================================

@dataclass
class Periods:
    today: date
    week_start: date
    month_start: date
    year_start: date
    days_in_month: int
    days_left_in_month: int
    days_left_in_week: int
    year_label: str

    @classmethod
    def now(cls, year_start_month: int = 4) -> "Periods":
        today = timezone.localdate()
        week_start = today - timedelta(days=today.weekday())   # Monday
        month_start = today.replace(day=1)
        dim = calendar.monthrange(today.year, today.month)[1]
        if year_start_month == 1:
            year_start = date(today.year, 1, 1)
            label = str(today.year)
        else:
            y = today.year if today.month >= year_start_month else today.year - 1
            year_start = date(y, year_start_month, 1)
            label = f"FY {y}-{str(y + 1)[-2:]}"
        return cls(today=today, week_start=week_start, month_start=month_start, year_start=year_start,
                   days_in_month=dim, days_left_in_month=dim - today.day + 1,
                   days_left_in_week=7 - today.weekday(), year_label=label)

    def start(self, period: str, joined: date) -> date:
        return {
            "today": self.today, "week": self.week_start, "month": self.month_start,
            "year": self.year_start, "since_joining": joined,
        }[period]


def _aware(d: date) -> datetime:
    return timezone.make_aware(datetime.combine(d, time.min))


# ============================================================
# Targets
# ============================================================

def _rates(daily, weekly, monthly, dim: int):
    """(per-day, per-week, per-month) with blanks derived at one daily rate, or None if all blank."""
    d = None if daily in (None, "") else Decimal(str(daily))
    w = None if weekly in (None, "") else Decimal(str(weekly))
    m = None if monthly in (None, "") else Decimal(str(monthly))
    if d is None and w is None and m is None:
        return None
    if m is not None:
        per_day = m / dim
    elif w is not None:
        per_day = w / 7
    else:
        per_day = d
    return (
        d if d is not None else per_day,
        w if w is not None else per_day * 7,
        m if m is not None else per_day * dim,
        per_day,
    )


def effective_targets(target, periods: Periods, joined: date) -> dict:
    """{"sales": {period: amount|None}, "calls": {period: int|None}} for one agent."""
    dim = periods.days_in_month
    out = {"sales": dict.fromkeys(PERIODS), "calls": dict.fromkeys(PERIODS)}
    if target is None:
        return out
    days_since = max(1, (periods.today - joined).days + 1)
    for kind, fields in (("sales", ("daily_sales", "weekly_sales", "monthly_sales")),
                         ("calls", ("daily_calls", "weekly_calls", "monthly_calls"))):
        rates = _rates(*(getattr(target, f) for f in fields), dim)
        if rates is None:
            continue
        d, w, m, per_day = rates
        vals = {"today": d, "week": w, "month": m, "year": m * 12, "since_joining": per_day * days_since}
        if kind == "calls":
            out[kind] = {k: int(v.to_integral_value(rounding=ROUND_HALF_UP)) for k, v in vals.items()}
        else:
            out[kind] = {k: float(v.quantize(Decimal("1"), rounding=ROUND_HALF_UP)) for k, v in vals.items()}
    return out


# ============================================================
# Achievements
# ============================================================

def conversions(agent_ids=None, since: date | None = None) -> list[tuple[int, date, float, int]]:
    """
    [(agent_id, local date, deal value, lead_id)] — one row per lead that is
    Converted now, on its latest conversion.
    """
    from apps.leads.models import LeadActivity

    rows = LeadActivity.objects.filter(
        activity_type__in=("status_change", "call"),
        meta__new_status=LeadStatus.CONVERTED,
        lead__status=LeadStatus.CONVERTED,
        lead__is_deleted=False,
    )
    if since is not None:
        rows = rows.filter(timestamp__gte=_aware(since))
    latest = {}
    for lead_id, by, owner, ts, value in rows.order_by("lead_id", "timestamp").values_list(
            "lead_id", "performed_by_id", "lead__assigned_to_id", "timestamp", "lead__deal_value"):
        latest[lead_id] = (by or owner, timezone.localtime(ts).date(), _num(value), lead_id)
    out = list(latest.values())
    if agent_ids is not None:
        wanted = set(agent_ids)
        out = [r for r in out if r[0] in wanted]
    return out


def call_counts(agent_ids, periods: Periods, joined: dict) -> dict:
    """{agent_id: {period: {"calls": n, "connected": n}}}"""
    from apps.calls.models import CallLog

    out = {}
    if not agent_ids:
        return out
    earliest = min([periods.year_start] + [joined[a] for a in agent_ids])
    aggs = {}
    for p in ("today", "week", "month", "year"):
        since = _aware(periods.start(p, periods.today))
        aggs[f"{p}_calls"] = Count("id", filter=Q(started_at__gte=since))
        aggs[f"{p}_connected"] = Count("id", filter=Q(started_at__gte=since, is_connected=True))
    rows = (CallLog.objects.filter(agent_id__in=agent_ids, started_at__gte=_aware(earliest))
            .values("agent_id").annotate(**aggs))
    by_agent = {r["agent_id"]: r for r in rows}
    # Since joining: per agent, from their own joining day.
    for agent_id in agent_ids:
        r = by_agent.get(agent_id, {})
        since_join = CallLog.objects.filter(agent_id=agent_id, started_at__gte=_aware(joined[agent_id])).aggregate(
            calls=Count("id"), connected=Count("id", filter=Q(is_connected=True)))
        out[agent_id] = {
            **{p: {"calls": r.get(f"{p}_calls", 0), "connected": r.get(f"{p}_connected", 0)}
               for p in ("today", "week", "month", "year")},
            "since_joining": {"calls": since_join["calls"] or 0, "connected": since_join["connected"] or 0},
        }
    return out


# ============================================================
# Report
# ============================================================

def joined_on(agent, hrms_dates: dict | None = None) -> date:
    """The agent's joining day: HRMS date of joining when there is one, else when the login was made."""
    if hrms_dates and hrms_dates.get(agent.pk):
        return hrms_dates[agent.pk]
    return timezone.localtime(agent.created_at).date() if agent.created_at else timezone.localdate()


def _hrms_joining_dates(ids) -> dict:
    try:
        from apps.hrms.models import Employee

        return dict(Employee.objects.filter(agent_id__in=ids, date_of_joining__isnull=False)
                    .values_list("agent_id", "date_of_joining"))
    except Exception:  # noqa: BLE001 — HRMS tables missing in an odd schema
        return {}


def _pct(achieved, target):
    return round(achieved / target * 100, 1) if target else None


def _cell(achieved, target, **extra):
    return {
        "target": target,
        "achieved": achieved,
        "pct": _pct(achieved, target),
        "remaining": max(0, (target or 0) - achieved) if target else None,
        **extra,
    }


def guidance(card: dict, periods: Periods, *, you: bool = True) -> list[dict]:
    """Short next-step messages from one agent's (or the team's) card."""
    who, your = ("you", "your") if you else ("the team", "the team's")
    msgs = []
    month = card["periods"]["month"]["sales"]
    if month["target"]:
        if month["remaining"]:
            per_day = month["remaining"] / max(1, periods.days_left_in_month)
            msgs.append({"tone": "push", "text": (
                f"Achieve {inr(month['remaining'])} more to reach {your} minimum target of this month — "
                f"about {inr(per_day)} a day for the {periods.days_left_in_month} "
                f"day{'s' if periods.days_left_in_month != 1 else ''} left.")})
        else:
            over = month["achieved"] - month["target"]
            msgs.append({"tone": "done", "text": (
                f"Monthly sales target achieved" + (f" — {inr(over)} above target." if over > 0 else ".")
                + " Keep going!")})
    week = card["periods"]["week"]["sales"]
    if week["target"] and week["remaining"]:
        msgs.append({"tone": "push", "text": f"Achieve {inr(week['remaining'])} more this week to stay on target."})
    today_calls = card["periods"]["today"]["calls"]
    if today_calls["target"]:
        if today_calls["remaining"]:
            msgs.append({"tone": "push", "text": (
                f"Make {today_calls['remaining']} more call{'s' if today_calls['remaining'] != 1 else ''} today "
                f"to reach {your} daily target of {today_calls['target']}.")})
        else:
            msgs.append({"tone": "done", "text": (
                f"Daily call target done — {today_calls['achieved']} of {today_calls['target']} calls.")})
    month_calls = card["periods"]["month"]["calls"]
    if month_calls["target"] and month_calls["remaining"]:
        day_no = periods.today.day
        pace = round(month_calls["target"] * day_no / periods.days_in_month)
        behind = pace - month_calls["achieved"]
        if behind > 0:
            msgs.append({"tone": "warn", "text": (
                f"{who.capitalize()} {'are' if you else 'is'} {behind} call{'s' if behind != 1 else ''} "
                f"behind this month's pace ({month_calls['achieved']} of {pace} expected by today).")})
    if not msgs:
        msgs.append({"tone": "info", "text": "No target set yet. An admin or manager can set it in Settings → Targets."})
    return msgs


def build(agents, periods: Periods | None = None) -> dict:
    """Cards for these agents, the team summary and the top 3 this month."""
    from apps.reports.models import AgentTarget

    periods = periods or Periods.now()
    agents = list(agents)
    ids = [a.pk for a in agents]
    hrms = _hrms_joining_dates(ids)
    joined = {a.pk: joined_on(a, hrms) for a in agents}
    targets = {t.agent_id: t for t in AgentTarget.objects.filter(agent_id__in=ids)}
    calls = call_counts(ids, periods, joined)
    sales = {a: {p: 0.0 for p in PERIODS} for a in ids}
    deals = {a: {p: 0 for p in PERIODS} for a in ids}
    earliest = min([periods.year_start] + list(joined.values())) if ids else periods.year_start
    for agent_id, day, value, _lead in conversions(ids, since=earliest):
        for p in PERIODS:
            if day >= periods.start(p, joined[agent_id]):
                sales[agent_id][p] += value
                deals[agent_id][p] += 1

    cards = []
    for a in agents:
        eff = effective_targets(targets.get(a.pk), periods, joined[a.pk])
        card = {
            "agent": {"id": a.pk, "name": a.name, "role": a.role},
            "joined_on": joined[a.pk].isoformat(),
            "has_target": a.pk in targets,
            "periods": {
                p: {
                    "sales": _cell(round(sales[a.pk][p], 2), eff["sales"][p], deals=deals[a.pk][p]),
                    "calls": _cell(calls[a.pk][p]["calls"], eff["calls"][p], connected=calls[a.pk][p]["connected"]),
                } for p in PERIODS
            },
        }
        card["guidance"] = guidance(card, periods)
        cards.append(card)

    summary = {"periods": {}}
    for p in PERIODS:
        if p == "since_joining":
            continue
        s_t = sum(c["periods"][p]["sales"]["target"] or 0 for c in cards) or None
        s_a = round(sum(c["periods"][p]["sales"]["achieved"] for c in cards), 2)
        c_t = sum(c["periods"][p]["calls"]["target"] or 0 for c in cards) or None
        c_a = sum(c["periods"][p]["calls"]["achieved"] for c in cards)
        summary["periods"][p] = {
            "sales": _cell(s_a, s_t, deals=sum(c["periods"][p]["sales"]["deals"] for c in cards)),
            "calls": _cell(c_a, c_t, connected=sum(c["periods"][p]["calls"]["connected"] for c in cards)),
        }
    summary["guidance"] = guidance({"periods": {**summary["periods"], "since_joining": summary["periods"]["year"]}},
                                   periods, you=False) if cards else []

    ranked = sorted(
        (c for c in cards if c["periods"]["month"]["sales"]["achieved"] > 0),
        key=lambda c: (c["periods"]["month"]["sales"]["achieved"], c["periods"]["month"]["sales"]["pct"] or 0),
        reverse=True,
    )
    top = [{
        "rank": i + 1, "agent": c["agent"],
        "achieved": c["periods"]["month"]["sales"]["achieved"],
        "target": c["periods"]["month"]["sales"]["target"],
        "pct": c["periods"]["month"]["sales"]["pct"],
        "deals": c["periods"]["month"]["sales"]["deals"],
    } for i, c in enumerate(ranked[:3])]

    return {
        "as_of": periods.today.isoformat(),
        "year_label": periods.year_label,
        "period_labels": {
            "today": "Today", "week": "This week", "month": periods.today.strftime("%B %Y"),
            "year": periods.year_label, "since_joining": "Since joining",
        },
        "days_left_in_month": periods.days_left_in_month,
        "summary": summary,
        "agents": cards,
        "top": top,
    }


def year_start_month() -> int:
    from django.db import connection

    from apps.tenants.models import Tenant

    tenant = Tenant.objects.filter(schema_name=connection.schema_name).first()
    return tenant.dashboard()["year_start_month"] if tenant else 4
