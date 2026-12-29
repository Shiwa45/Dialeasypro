"""
TeleCRM Backend — apps/leads/views.py

DRF API views for the Flutter mobile app.

LeadListCreateView           GET/POST  /api/v1/leads/
LeadDetailView               GET/PATCH/DELETE /api/v1/leads/{id}/
LeadStatusUpdateView         PATCH     /api/v1/leads/{id}/status/
LeadBulkAssignView           POST      /api/v1/leads/bulk-assign/
FollowUpListCreateView       GET/POST  /api/v1/leads/{id}/followups/
FollowUpCompleteView         POST      /api/v1/followups/{id}/complete/
LeadNoteListCreateView       GET/POST  /api/v1/leads/{id}/notes/
LeadActivityListView         GET       /api/v1/leads/{id}/activities/
LeadImportView               POST      /api/v1/leads/import/
LeadImportJobDetailView      GET       /api/v1/leads/import/{id}/
CustomFieldListView          GET/POST  /api/v1/leads/custom-fields/
CustomFieldDetailView        GET/PATCH/DELETE /api/v1/leads/custom-fields/{id}/
LeadDashboardStatsView       GET       /api/v1/leads/stats/
LeadPipelineView             GET       /api/v1/leads/pipeline/

MVT views for tenant admin web UI are in leads/mvt_views.py
"""
import logging
from datetime import timedelta

from django.db import transaction
from django.db.models import Count, F, Q, Sum
from django.utils import timezone
from rest_framework import generics, status
from rest_framework.exceptions import APIException
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.constants import AgentRole, LeadStatus
from apps.core.exceptions import PlanLimitExceededException
from apps.core.pagination import LargeResultsSetPagination, StandardResultsSetPagination
from apps.core.renderers import CSVRenderer
from apps.leads.models import (
    CallQueue,
    CallQueueMembership,
    CustomField,
    FollowUp,
    Lead,
    LeadActivity,
    LeadBatch,
    LeadImportJob,
    LeadNote,
)
from apps.leads.serializers import (
    CallQueueSerializer,
    CallQueueSummarySerializer,
    CustomFieldSerializer,
    FollowUpCreateSerializer,
    FollowUpSerializer,
    LeadBatchSerializer,
    LeadBulkAssignSerializer,
    LeadCreateSerializer,
    LeadDetailSerializer,
    LeadImportJobSerializer,
    LeadListSerializer,
    LeadNoteSerializer,
    LeadUpdateSerializer,
)
from apps.authentication.permissions import (
    IsNotReadOnly,
    HasFeatureAccess,
    IsActiveAgent,
    IsAuthenticatedAgent,
    IsManagerOrAdmin,
    IsTenantAdmin,
    feature_required,
)
from apps.core.constants import FeatureKey
from apps.superadmin.models import AuditLog
from apps.core.constants import AuditAction

logger = logging.getLogger(__name__)


# ============================================================
# Lead visibility scoping (single source of truth)
# ============================================================

def leads_visible_to(agent):
    """
    Return the base queryset of leads an agent is allowed to see.

    STRICT rule:
      - Admins & Managers      → all leads in the tenant
      - Senior Agents          → own assigned leads + their teams' leads
      - Team leads             → own assigned leads + the leads of everyone
                                 in the teams they lead
      - Everyone else (Agent,  → ONLY leads assigned to themselves
        Read-only, Trainee,
        unknown roles)

    Using a secure default (the final `return`) ensures any role that is not
    explicitly granted broader access can only ever see its own assigned
    leads — an agent can never see leads the admin hasn't assigned to them.
    """
    qs = Lead.objects.filter(is_deleted=False)
    role = getattr(agent, "role", None)

    if role in (AgentRole.ADMIN, AgentRole.MANAGER):
        return qs
    if role == AgentRole.SENIOR_AGENT:
        return qs.filter(
            Q(assigned_to=agent)
            | Q(assigned_to__team_memberships__team__memberships__agent=agent)
        ).distinct()

    # A team lead sees their team, whatever their role. AgentTeam.is_team_lead
    # has said "Team leads can view their team members' leads" since the model
    # was written and nothing ever read it, so marking somebody a lead changed
    # nothing at all.
    led_team_ids = list(
        agent.team_memberships.filter(is_team_lead=True).values_list("team_id", flat=True)
    ) if hasattr(agent, "team_memberships") else []
    if led_team_ids:
        return qs.filter(
            Q(assigned_to=agent)
            | Q(assigned_to__team_memberships__team_id__in=led_team_ids)
        ).distinct()

    # Secure default: own assigned leads only.
    return qs.filter(assigned_to=agent)


class LeadUnavailable(APIException):
    """404 that says why: `lead_not_assigned` or `lead_deleted`."""

    status_code = status.HTTP_404_NOT_FOUND
    default_code = "not_found"

    def __init__(self, code, message):
        super().__init__(message, code)
        self._payload = {"error": code, "message": message}

    def get_error_payload(self):
        return self._payload


def assert_lead_visible(agent, lead_id):
    """
    Raise Http404 if the given lead is not visible to the agent.
    Used by child-resource views (notes, follow-ups, activities) so an agent
    cannot read or write sub-objects of a lead that isn't assigned to them.
    """
    from django.http import Http404
    if not leads_visible_to(agent).filter(pk=lead_id).exists():
        raise Http404("Lead not found.")


# ============================================================
# Lead CRUD
# ============================================================

def with_latest_note(qs):
    """
    Annotate each lead with its most recent note, for the Notes column:
    the newest of a note written on the lead and the notes typed with a
    call's outcome (where most agents write theirs).
    """
    from django.db.models import OuterRef, Subquery

    from apps.calls.models import CallLog
    from apps.leads.models import LeadNote

    note = LeadNote.objects.filter(lead=OuterRef("pk")).order_by("-created_at")
    call = (
        CallLog.objects.filter(lead=OuterRef("pk")).exclude(notes="")
        .order_by("-started_at")
    )
    return qs.annotate(
        _note_text=Subquery(note.values("content")[:1]),
        _note_at=Subquery(note.values("created_at")[:1]),
        _call_note_text=Subquery(call.values("notes")[:1]),
        _call_note_at=Subquery(call.values("started_at")[:1]),
    )


class LeadListCreateView(generics.ListCreateAPIView):
    """
    GET  /api/v1/leads/     → Paginated lead list with filters
    POST /api/v1/leads/     → Create new lead

    Filters: status, priority, source, assigned_to, city,
             search (name/phone/email), overdue, date_range
    """

    permission_classes = [IsAuthenticatedAgent, IsNotReadOnly]
    pagination_class = StandardResultsSetPagination

    def create(self, request, *args, **kwargs):
        """
        Create, then answer with the full lead.

        LeadCreateSerializer lists only the writable fields, so the 201 came
        back without an id — a copy of what the caller had just sent. The
        mobile app parses the response into a Lead, whose id is a non-null
        int, so every successful creation threw on the client and surfaced as
        "An unexpected error occurred". The lead existed; the agent was told
        it had failed, and retried, which is how duplicates get made.
        """
        write = self.get_serializer(data=request.data)
        write.is_valid(raise_exception=True)
        self.perform_create(write)
        headers = self.get_success_headers(write.data)
        return Response(
            LeadDetailSerializer(write.instance, context=self.get_serializer_context()).data,
            status=status.HTTP_201_CREATED,
            headers=headers,
        )

    def get_serializer_class(self):
        if self.request.method == "POST":
            return LeadCreateSerializer
        return LeadListSerializer

    def get_queryset(self):
        # Role-based visibility (agents see only their assigned leads).
        qs = leads_visible_to(self.request.user).select_related(
            "assigned_to", "batch", "campaign", "last_disposition",
        )

        # ---- Query param filters ----
        params = self.request.query_params

        # Last call outcome: a disposition id, "none" (never given one) or a
        # group (connected / not_connected).
        if last_outcome := params.get("last_disposition"):
            if last_outcome == "none":
                qs = qs.filter(last_disposition__isnull=True)
            elif last_outcome in ("connected", "not_connected"):
                qs = qs.filter(last_disposition__category=last_outcome)
            else:
                qs = qs.filter(last_disposition_id=last_outcome)
        # Dialled but never reached.
        if params.get("never_connected") == "true":
            qs = qs.filter(dial_attempts__gt=0, connected_calls=0)
        if params.get("never_called") == "true":
            qs = qs.filter(dial_attempts=0)

        if status_filter := params.get("status"):
            qs = qs.filter(status=status_filter)

        if priority := params.get("priority"):
            qs = qs.filter(priority=priority)

        if source := params.get("source"):
            qs = qs.filter(source=source)

        if assigned_to := params.get("assigned_to"):
            # "unassigned" lists the leads nobody owns yet (admin filter).
            if assigned_to == "unassigned":
                qs = qs.filter(assigned_to__isnull=True)
            else:
                qs = qs.filter(assigned_to_id=assigned_to)
        if batch := params.get("batch"):
            qs = qs.filter(batch_id=batch)

        if city := params.get("city"):
            qs = qs.filter(city__icontains=city)

        # The sales campaign (id, or "none" for leads in no campaign).
        if campaign := params.get("campaign"):
            if campaign == "none":
                qs = qs.filter(campaign__isnull=True)
            elif campaign.isdigit():
                qs = qs.filter(campaign_id=int(campaign))
        # The ad campaign the lead came from (Meta/Google), by name.
        if ad_campaign := params.get("ad_campaign"):
            qs = qs.filter(campaign_name__icontains=ad_campaign)

        if search := params.get("search"):
            from apps.leads.search import lead_search_q
            qs = qs.filter(lead_search_q(search))

        if params.get("overdue") == "true":
            from apps.leads.followup_rules import overdue_leads

            qs = overdue_leads(qs)
        if params.get("followup_due_today") == "true":
            # Asked for by the app's Follow-ups → Due Today tab, and ignored
            # until now, so that tab listed every lead.
            from apps.leads.followup_rules import due_today_leads

            qs = due_today_leads(qs)

        if date_from := params.get("date_from"):
            qs = qs.filter(created_at__date__gte=date_from)
        if date_to := params.get("date_to"):
            qs = qs.filter(created_at__date__lte=date_to)

        # Ordering. The overdue list defaults to most-overdue first — it was
        # newest-created first, which put the follow-ups in no useful order.
        default_order = "next_followup_at" if params.get("overdue") == "true" else "-created_at"
        order_by = params.get("order_by", default_order)
        allowed_orderings = [
            "created_at", "-created_at", "name", "-name",
            "next_followup_at", "-score", "score",
            "updated_at", "-updated_at",
        ]
        if order_by in allowed_orderings:
            # id breaks ties, so a page boundary never repeats or skips a lead.
            qs = qs.order_by(order_by, "-id" if order_by.startswith("-") else "id")

        return with_latest_note(qs)

    def perform_create(self, serializer):
        agent = self.request.user

        # An agent's new lead is theirs: they can't hand it to someone else
        # by naming an owner (assigning is a manager's job).
        if agent.role == AgentRole.AGENT:
            serializer.validated_data["assigned_to"] = agent

        # No owner named: a manager or admin adding a lead to a campaign that
        # shares its leads hands it to the next member; otherwise the person
        # adding it keeps it.
        campaign = serializer.validated_data.get("campaign")
        share = (
            not serializer.validated_data.get("assigned_to")
            and campaign is not None
            and agent.role in (AgentRole.ADMIN, AgentRole.MANAGER)
        )
        if not serializer.validated_data.get("assigned_to") and not share:
            serializer.validated_data["assigned_to"] = agent

        lead = serializer.save()
        if share:
            from apps.leads.campaigns import assign_from_campaign

            if not assign_from_campaign(lead, campaign, actor=agent):
                now = timezone.now()
                Lead.objects.filter(pk=lead.pk).update(assigned_to=agent, assigned_at=now, updated_at=now)
                lead.assigned_to = agent

        AuditLog.log(
            action=AuditAction.CREATE,
            actor_type="agent",
            actor_id=agent.pk,
            actor_email=agent.email,
            entity_type="Lead",
            entity_id=lead.pk,
            entity_repr=lead.name,
            request=self.request,
        )


class LeadDetailView(generics.RetrieveUpdateDestroyAPIView):
    """
    GET    /api/v1/leads/{id}/  → Lead detail with followups, notes, activities
    PATCH  /api/v1/leads/{id}/  → Update lead fields
    DELETE /api/v1/leads/{id}/  → Soft delete (sets is_deleted=True)
    """

    permission_classes = [IsAuthenticatedAgent]

    def get_permissions(self):
        # Deleting a lead is a manager's call, as bulk assignment is. Any agent
        # used to be able to soft-delete the leads assigned to them.
        if self.request.method == "DELETE":
            return [IsManagerOrAdmin()]
        # Read-only users may open a lead but never change it.
        return [IsAuthenticatedAgent(), IsNotReadOnly()]

    def get_serializer_class(self):
        if self.request.method in ("PUT", "PATCH"):
            return LeadUpdateSerializer
        return LeadDetailSerializer

    def get_queryset(self):
        # Scope to leads the agent may see, then prefetch detail relations.
        return leads_visible_to(self.request.user).prefetch_related(
            "followups", "notes", "activities", "custom_field_values__field"
        ).select_related("assigned_to")

    def get_object(self):
        """
        The lead, or the reason the caller cannot have it.

        A plain 404 left the app to print "status code of 404". It is usually
        an ordinary event — a notification or follow-up for a lead that has
        since gone to another agent or been deleted — and the agent should be
        told which. Who has the lead now is not said.
        """
        from django.http import Http404

        try:
            return super().get_object()
        except Http404:
            lead = Lead.objects.filter(pk=self.kwargs.get("pk")).only("is_deleted").first()
            if lead is None:
                raise
            if lead.is_deleted:
                raise LeadUnavailable("lead_deleted", "This lead has been deleted.")
            raise LeadUnavailable("lead_not_assigned", "This lead is no longer assigned to you.")

    def perform_destroy(self, instance):
        instance.is_deleted = True
        instance.save(update_fields=["is_deleted"])
        LeadBatch.recount_ids([instance.batch_id])
        AuditLog.log(
            action=AuditAction.DELETE,
            actor_type="agent",
            actor_id=self.request.user.pk,
            actor_email=self.request.user.email,
            entity_type="Lead",
            entity_id=instance.pk,
            entity_repr=instance.name,
            request=self.request,
        )

    def perform_update(self, serializer):
        old_status = serializer.instance.status
        old_owner = serializer.instance.assigned_to_id
        reason = ""
        if "status" in serializer.validated_data:
            from apps.leads.status_rules import check_manual_status_change

            reason = check_manual_status_change(
                self.request.user, old_status, serializer.validated_data["status"],
                self.request.data.get("status_reason") or self.request.data.get("reason"),
            )
        lead = serializer.save()
        new_status = lead.status

        if lead.assigned_to_id != old_owner:
            from apps.leads.followup_rules import follow_lead_owner

            follow_lead_owner([lead.pk])

        if old_status != new_status:
            LeadActivity.objects.create(
                lead=lead,
                activity_type="status_change",
                description=f"Status changed: {old_status} → {new_status}" + (f". Reason: {reason}" if reason else ""),
                performed_by=self.request.user,
                meta={"old_status": old_status, "new_status": new_status},
            )
            from apps.leads.followup_rules import settle_after_status_change

            settle_after_status_change(lead, new_status, by_person=True)


class LeadStatusUpdateView(APIView):
    """
    PATCH /api/v1/leads/{id}/status/
    Dedicated endpoint for quick status updates from the kanban board.
    """

    permission_classes = [IsAuthenticatedAgent, IsNotReadOnly]

    def patch(self, request, pk):
        # Only allow status changes on leads visible to this agent.
        try:
            lead = leads_visible_to(request.user).get(pk=pk)
        except Lead.DoesNotExist:
            return Response({"error": "not_found", "message": "Lead not found."}, status=404)

        new_status = request.data.get("status")
        if new_status not in dict(LeadStatus.CHOICES):
            return Response(
                {"error": "invalid_status", "message": "Invalid lead status."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        from apps.leads.status_rules import check_manual_status_change

        reason = check_manual_status_change(request.user, lead.status, new_status, request.data.get("reason"))
        if new_status != lead.status:
            lead.update_status(new_status, agent=request.user, note=f"Reason: {reason}" if reason else "")
        return Response({"id": lead.pk, "status": new_status, "status_display": lead.get_status_display()})


class LeadBulkAssignView(APIView):
    """
    POST /api/v1/leads/bulk-assign/
    Assign multiple leads to one agent at once.
    """

    permission_classes = [IsManagerOrAdmin]

    def post(self, request):
        serializer = LeadBulkAssignSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        lead_ids = serializer.validated_data["lead_ids"]
        agent = serializer.validated_data["assigned_to"]

        updated = Lead.objects.filter(
            pk__in=lead_ids, is_deleted=False
        ).update(assigned_to=agent, assigned_at=timezone.now())

        # Their open follow-ups go with them — see followup_rules.
        from apps.leads.followup_rules import follow_lead_owner

        follow_lead_owner(lead_ids)

        return Response(
            {"updated": updated, "assigned_to": agent.name},
            status=status.HTTP_200_OK,
        )


class LeadBulkDeleteView(APIView):
    """
    POST /api/v1/leads/bulk-delete/   {"lead_ids": [1, 2, 3]}

    Delete the leads an admin ticked in the list — the same soft delete as
    deleting one lead (history kept, hidden everywhere), so a cleanup no
    longer means opening each lead in turn. Managers and admins, like a
    single delete; at most 1000 at a time.
    """

    permission_classes = [IsManagerOrAdmin]
    MAX_IDS = 1000

    def post(self, request):
        raw = request.data.get("lead_ids")
        if not isinstance(raw, list) or not raw:
            return Response(
                {"error": "lead_ids_required", "message": "Select the leads to delete."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            ids = sorted({int(x) for x in raw})
        except (TypeError, ValueError):
            return Response(
                {"error": "invalid_ids", "message": "lead_ids must be numbers."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if len(ids) > self.MAX_IDS:
            return Response(
                {"error": "too_many", "message": f"Delete at most {self.MAX_IDS} leads at a time."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        visible = list(
            leads_visible_to(request.user).filter(pk__in=ids, is_deleted=False)
            .values_list("pk", "batch_id")
        )
        leads = Lead.objects.filter(pk__in=[pk for pk, _ in visible])
        batch_ids = {b for _, b in visible}
        deleted = leads.update(
            is_deleted=True,
            # A deleted lead must not stay checked out in a calling queue.
            locked_by=None, locked_at=None, lock_expires_at=None, locked_queue=None,
        )
        LeadBatch.recount_ids(batch_ids)

        AuditLog.log(
            action=AuditAction.BULK_ACTION,
            actor_type="agent",
            actor_id=request.user.pk,
            actor_email=request.user.email,
            entity_type="Lead",
            description=f"Deleted {deleted} lead(s): {', '.join(map(str, ids[:50]))}"
                        + (" …" if len(ids) > 50 else ""),
            request=request,
        )
        return Response({"deleted": deleted}, status=status.HTTP_200_OK)


class LeadSourceCountsView(APIView):
    """
    GET /api/v1/leads/sources/

    The sources the caller's leads came from, with how many each — for the
    app's source filter, so an agent sees only sources they actually have.
    """

    permission_classes = [IsAuthenticatedAgent]

    def get(self, request):
        from django.db.models import Count

        from apps.core.constants import LeadSource

        labels = dict(LeadSource.CHOICES)
        rows = (
            leads_visible_to(request.user).filter(is_deleted=False)
            .order_by().values("source").annotate(n=Count("pk", distinct=True))
        )
        result = sorted(
            ({"value": r["source"], "label": labels.get(r["source"], r["source"] or "Unknown"), "count": r["n"]}
             for r in rows if r["source"]),
            key=lambda r: -r["count"],
        )
        return Response(result)


class LeadMatchingIdsView(LeadListCreateView):
    """
    GET /api/v1/leads/ids/?<the list's filters>

    The ids of EVERY lead matching the list's filters, not just one page — so
    "select all N matching leads" can delete them in chunks with a progress
    bar. Managers and admins; at most MAX ids.
    """

    permission_classes = [IsManagerOrAdmin]
    MAX = 100_000

    def get(self, request, *args, **kwargs):
        qs = self.get_queryset().filter(is_deleted=False)
        ids = list(qs.order_by().values_list("pk", flat=True).distinct()[: self.MAX + 1])
        return Response({
            "ids": ids[: self.MAX],
            "count": min(len(ids), self.MAX),
            "truncated": len(ids) > self.MAX,
        })

    def post(self, request, *args, **kwargs):  # the parent's create is not offered here
        return Response(status=status.HTTP_405_METHOD_NOT_ALLOWED)


class LeadUnassignByAgentView(APIView):
    """
    POST /api/v1/leads/unassign-by-agent/   {"agent_id": <int>}

    Clears assigned_to (and assigned_at) on every lead currently assigned to
    one agent — e.g. an agent who's leaving, or whose book needs a clean
    reset before redistribution. The leads themselves are never touched
    beyond that FK: no delete, no status change, no note/history removal.

    Admin-only — this can affect an agent's entire book in one click, a wider
    blast radius than LeadBulkAssignView's hand-picked list, so it sits at the
    same permission level as LeadFlushView rather than IsManagerOrAdmin.
    """

    permission_classes = [IsTenantAdmin]

    def post(self, request):
        from apps.authentication.models import Agent

        agent_id = request.data.get("agent_id")
        agent = Agent.objects.filter(pk=agent_id).first()
        if agent is None:
            return Response(
                {"error": "not_found", "message": "Agent not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        qs = Lead.objects.filter(assigned_to=agent, is_deleted=False)
        count = qs.count()
        qs.update(assigned_to=None, assigned_at=None)

        AuditLog.log(
            action=AuditAction.BULK_ACTION,
            actor_type="tenant_admin",
            actor_id=request.user.pk,
            actor_email=request.user.email,
            entity_type="Lead",
            description=f"Unassigned {count} lead(s) from {agent.name} ({agent.email})",
            request=request,
        )
        logger.info(
            f"[LeadUnassign] {request.user.email} unassigned {count} lead(s) "
            f"from {agent.email}."
        )

        return Response(
            {"unassigned": count, "agent": agent.name},
            status=status.HTTP_200_OK,
        )


class LeadDistributeView(APIView):
    """
    POST /api/v1/leads/distribute/
    Distribute leads matching a filter across one or more agents in one action.
    Multiple agents → round-robin (even) split. Replaces one-by-one assignment.
    """

    permission_classes = [IsManagerOrAdmin]

    def post(self, request):
        from apps.leads.serializers import LeadDistributeSerializer

        serializer = LeadDistributeSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        d = serializer.validated_data
        agents = d["agent_ids"]  # validated → list of Agent objects

        qs = Lead.objects.filter(is_deleted=False)
        if d.get("batch_ids"):
            qs = qs.filter(batch_id__in=d["batch_ids"])
        if d.get("campaign_ids"):
            qs = qs.filter(campaign_id__in=d["campaign_ids"])
        if d.get("only_unassigned"):
            qs = qs.filter(assigned_to__isnull=True)
        if d.get("statuses"):
            qs = qs.filter(status__in=[s.lower() for s in d["statuses"]])
        if d.get("priorities"):
            qs = qs.filter(priority__in=[p.lower() for p in d["priorities"]])
        if d.get("sources"):
            qs = qs.filter(source__in=[s.lower() for s in d["sources"]])
        if d.get("search"):
            from apps.leads.search import lead_search_q
            qs = qs.filter(lead_search_q(d["search"]))

        # created_at, not pk, so an equal split gives each agent a
        # time-coherent slice and a re-run produces the same plan.
        qs = qs.order_by("created_at", "id")
        if d.get("limit"):
            qs = qs[: d["limit"]]

        lead_ids = list(qs.values_list("id", flat=True))
        if not lead_ids:
            return Response(
                {"distributed": 0, "unassigned": 0, "per_agent": {},
                 "message": "No leads matched the filter."},
                status=status.HTTP_200_OK,
            )

        # The shared engine, so this path and the import task's auto-assign can
        # never drift apart — the round-robin used to live inline here, which
        # is exactly why the import path could not reuse it.
        from apps.leads.services import distribution as dist

        result = dist.distribute(
            lead_ids, agents,
            method=d.get("method") or dist.Method.ROUND_ROBIN,
            max_per_agent=d.get("max_per_agent"),
            actor=request.user,
        )

        AuditLog.log(
            action=AuditAction.BULK_ACTION,
            actor_type="tenant_admin",
            actor_id=request.user.pk,
            actor_email=request.user.email,
            entity_type="Lead",
            description=(
                f"Distributed {result['distributed']} leads across "
                f"{len(agents)} agent(s) using {result['method']}"
            ),
            request=request,
        )

        return Response(result, status=status.HTTP_200_OK)


class LeadFlushView(APIView):
    """
    POST /api/v1/leads/flush/
    DANGER: Permanently delete leads (hard delete). Tenant-admin only.

    Body:
      confirm   — must equal "FLUSH ALL" (server-side safety guard)
      only_unassigned (optional bool) — restrict to unassigned leads
      statuses  (optional list)       — restrict to these statuses

    Returns the number of leads removed.
    """

    permission_classes = [IsTenantAdmin]

    CONFIRM_PHRASE = "FLUSH ALL"

    def post(self, request):
        if (request.data.get("confirm") or "").strip().upper() != self.CONFIRM_PHRASE:
            return Response(
                {
                    "error": "confirmation_required",
                    "message": f'Type "{self.CONFIRM_PHRASE}" to confirm permanent deletion.',
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Include soft-deleted rows too — this is a true flush.
        qs = Lead.objects.all()
        if request.data.get("only_unassigned"):
            qs = qs.filter(assigned_to__isnull=True)
        if statuses := request.data.get("statuses"):
            qs = qs.filter(status__in=[s.lower() for s in statuses])

        count = qs.count()
        batch_ids = set(qs.values_list("batch_id", flat=True).distinct())
        qs.delete()  # cascades to notes/followups/activities/custom values
        LeadBatch.recount_ids(batch_ids)

        AuditLog.log(
            action=AuditAction.DELETE,
            actor_type="tenant_admin",
            actor_id=request.user.pk,
            actor_email=request.user.email,
            entity_type="Lead",
            description=f"FLUSHED {count} leads (permanent delete)",
            request=request,
        )
        logger.warning(
            f"[LeadFlush] {request.user.email} permanently deleted {count} leads."
        )

        return Response({"deleted": count}, status=status.HTTP_200_OK)


# ============================================================
# Follow-ups
# ============================================================

class FollowUpListCreateView(generics.ListCreateAPIView):
    """
    GET  /api/v1/leads/{lead_id}/followups/   → List follow-ups for a lead
    POST /api/v1/leads/{lead_id}/followups/   → Schedule new follow-up
    """

    permission_classes = [IsAuthenticatedAgent, IsNotReadOnly]

    def get_serializer_class(self):
        return FollowUpCreateSerializer if self.request.method == "POST" else FollowUpSerializer

    def get_queryset(self):
        assert_lead_visible(self.request.user, self.kwargs["lead_id"])
        return FollowUp.objects.filter(
            lead_id=self.kwargs["lead_id"]
        ).select_related("assigned_to").order_by("scheduled_at")

    def perform_create(self, serializer):
        from apps.leads.followup_rules import owner_for, retire_notifications

        agent = self.request.user
        assert_lead_visible(agent, self.kwargs["lead_id"])
        lead = Lead.objects.select_related("assigned_to").get(pk=self.kwargs["lead_id"])
        # The lead's agent, not whoever happens to be scheduling it — see
        # followup_rules. A team lead scheduling one on an agent's lead used to
        # get every reminder themselves.
        owner = owner_for(lead, actor=agent, requested=serializer.validated_data.get("assigned_to"))
        followup = serializer.save(lead_id=lead.pk, assigned_to=owner)

        # A follow-up scheduled by hand replaces the one the call outcome
        # booked automatically: the agent has just said when to call back, and
        # both ringing (24 h later AND at the time they chose) is noise.
        superseded = list(
            FollowUp.objects.filter(lead_id=lead.pk, is_auto=True, is_completed=False)
            .exclude(pk=followup.pk)
            .values_list("pk", flat=True)
        )
        if superseded:
            FollowUp.objects.filter(pk__in=superseded).update(
                is_completed=True, completed_at=timezone.now(),
                completion_notes="Replaced by a follow-up scheduled by hand.",
            )
            retire_notifications(superseded)
            lead.refresh_next_followup()

        LeadActivity.objects.create(
            lead=lead,
            activity_type="followup_created",
            description=(
                f"Follow-up scheduled: {followup.get_followup_type_display()} "
                f"at {followup.scheduled_at.strftime('%d %b %H:%M')}"
            ),
            performed_by=agent,
        )

        # Tell the agent it landed on. A manager scheduling a follow-up on
        # someone else's lead was previously silent: the row appeared in the
        # database and the agent found out only if they happened to open that
        # lead. Scheduling your own is not worth a notification — you just did
        # it, and it would arrive before the dialog closed.
        if followup.assigned_to_id and followup.assigned_to_id != agent.pk:
            from apps.authentication.notifications import followup_scheduled

            followup_scheduled(followup)


class MyFollowUpsView(generics.ListAPIView):
    """
    GET /api/v1/leads/followups/mine/?days=14

    Every follow-up assigned to the caller that is still open, soonest first.

    Follow-ups could previously only be listed one lead at a time, so nothing
    could answer "what is coming up for me" — which is exactly what a phone
    needs in order to hand the reminders to Android and have them fire whether
    or not the app is running.

    Overdue ones are included deliberately. They are the ones that most need
    to be on the list.
    """

    permission_classes = [IsAuthenticatedAgent]
    serializer_class = FollowUpSerializer
    pagination_class = None

    def get_queryset(self):
        from datetime import timedelta

        try:
            days = max(1, min(int(self.request.query_params.get("days", 14)), 90))
        except (TypeError, ValueError):
            days = 14

        from apps.leads.followup_rules import deliverable

        horizon = timezone.now() + timedelta(days=days)
        # deliverable(): not for deleted leads, nor for a lead that has since
        # gone to another agent. The phone builds its alarms from this list.
        return (
            deliverable(FollowUp.objects.filter(
                assigned_to=self.request.user,
                is_completed=False,
                scheduled_at__lte=horizon,
            ))
            .select_related("lead", "assigned_to")
            .order_by("scheduled_at")[:200]
        )


class FollowUpCompleteView(APIView):
    """POST /api/v1/followups/{id}/complete/ — Mark follow-up as done."""

    permission_classes = [IsAuthenticatedAgent, IsNotReadOnly]

    def post(self, request, pk):
        # Only allow completing follow-ups on leads visible to this agent.
        try:
            followup = FollowUp.objects.select_related("lead").get(
                pk=pk, lead__in=leads_visible_to(request.user)
            )
        except FollowUp.DoesNotExist:
            return Response({"error": "not_found"}, status=404)

        notes = request.data.get("notes", "")
        followup.complete(notes=notes, agent=request.user)
        return Response({"id": followup.pk, "completed": True})


# ============================================================
# Notes & Activities
# ============================================================

class LeadNoteListCreateView(generics.ListCreateAPIView):
    """
    GET  /api/v1/leads/{lead_id}/notes/  → Notes for a lead
    POST /api/v1/leads/{lead_id}/notes/  → Add note
    """

    permission_classes = [IsAuthenticatedAgent, IsNotReadOnly]
    serializer_class = LeadNoteSerializer
    # The web sends a form (it may carry a file); the app sends JSON.
    parser_classes = [JSONParser, MultiPartParser, FormParser]

    def get_queryset(self):
        assert_lead_visible(self.request.user, self.kwargs["lead_id"])
        return LeadNote.objects.filter(
            lead_id=self.kwargs["lead_id"]
        ).select_related("agent").order_by("-is_pinned", "-created_at")

    def perform_create(self, serializer):
        assert_lead_visible(self.request.user, self.kwargs["lead_id"])
        note = serializer.save(
            lead_id=self.kwargs["lead_id"],
            agent=self.request.user,
        )
        LeadActivity.objects.create(
            lead=note.lead,
            activity_type="note_added",
            description=note.content[:100],
            performed_by=self.request.user,
        )


class LeadActivityListView(generics.ListAPIView):
    """GET /api/v1/leads/{lead_id}/activities/ — Immutable activity feed."""

    permission_classes = [IsAuthenticatedAgent]

    def get_queryset(self):
        assert_lead_visible(self.request.user, self.kwargs["lead_id"])
        return LeadActivity.objects.filter(
            lead_id=self.kwargs["lead_id"]
        ).select_related("performed_by").order_by("-timestamp")

    def get_serializer_class(self):
        from apps.leads.serializers import LeadActivitySerializer
        return LeadActivitySerializer


# ============================================================
# Import
# ============================================================

class LeadImportView(APIView):
    """
    POST /api/v1/leads/import/
    Upload CSV/XLSX file to import leads.
    Returns an import job ID for progress tracking.
    Plan-gated on LEAD_IMPORT.
    """

    permission_classes = [IsManagerOrAdmin, HasFeatureAccess]
    required_feature = FeatureKey.LEAD_IMPORT
    parser_classes = [MultiPartParser]

    def post(self, request):
        from apps.leads.tasks import process_lead_import
        from django.db import connection

        file = request.FILES.get("file")
        if not file:
            return Response(
                {"error": "file_required", "message": "Please upload a CSV or XLSX file."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Accept any file — format auto-detected during parsing
        pass

        # Get column mapping from form data
        import json
        column_mapping = {}
        if mapping_str := request.data.get("column_mapping"):
            try:
                column_mapping = json.loads(mapping_str)
            except json.JSONDecodeError:
                pass

        # Get default assigned_to
        from apps.authentication.models import Agent
        assigned_to = None
        if assigned_id := request.data.get("assigned_to"):
            assigned_to = Agent.objects.filter(pk=assigned_id, is_active=True).first()

        # ---- Batch & auto-assign options --------------------
        # `auto_assign` arrives from multipart form data, so it is the STRING
        # "true"/"false" — `bool("false")` is True, which would silently turn
        # auto-assign on for everyone who explicitly turned it off.
        raw_auto = str(request.data.get("auto_assign", "")).strip().lower()
        auto_assign = raw_auto in ("true", "1", "yes", "on")

        assign_to_agents = []
        if raw_agents := request.data.get("assign_to_agents"):
            try:
                parsed = json.loads(raw_agents) if isinstance(raw_agents, str) else raw_agents
                if isinstance(parsed, list):
                    # Keep the admin's order; round robin starts with their
                    # first pick. Validate against active agents so a stale id
                    # from the browser cannot silently shrink the rotation.
                    wanted = [int(x) for x in parsed]
                    live = set(
                        Agent.objects.filter(pk__in=wanted, is_active=True)
                        .values_list("pk", flat=True)
                    )
                    assign_to_agents = [pk for pk in wanted if pk in live]
            except (json.JSONDecodeError, TypeError, ValueError):
                assign_to_agents = []

        from apps.leads.services.distribution import Method

        assign_method = str(request.data.get("assign_method") or Method.ROUND_ROBIN)
        if assign_method not in Method.ALL:
            assign_method = Method.ROUND_ROBIN

        max_per_agent = None
        if raw_cap := request.data.get("assign_max_per_agent"):
            try:
                max_per_agent = max(1, int(raw_cap))
            except (TypeError, ValueError):
                max_per_agent = None

        if auto_assign and not assign_to_agents:
            return Response(
                {
                    "error": "agents_required",
                    "message": (
                        "Auto-assign is on but no active agents were selected. "
                        "Pick at least one agent, or turn auto-assign off."
                    ),
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        # A batch name is required. "Batch 14" tells nobody where a
        # consignment came from, and the name is how anyone finds it again
        # when they come to assign or report on it weeks later.
        batch_name = str(request.data.get("batch_name") or "").strip()[:150]
        if not batch_name:
            return Response(
                {
                    "error": "batch_name_required",
                    "message": "Give this batch a name before importing.",
                    "detail": {"batch_name": ["Required."]},
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        # The campaign every lead in the file goes into (optional).
        campaign = None
        if raw_campaign := str(request.data.get("campaign") or "").strip():
            from apps.leads.models import Campaign

            campaign = Campaign.objects.filter(pk=raw_campaign if raw_campaign.isdigit() else 0).first()
            if campaign is None or not campaign.is_active:
                return Response(
                    {"error": "campaign_invalid",
                     "message": "That campaign was not found or is archived.",
                     "detail": {"campaign": ["Pick an active campaign."]}},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            # Nobody chosen to take the leads: a campaign that shares its
            # leads deals them out among its members.
            if not auto_assign and assigned_to is None and campaign.auto_assign:
                member_ids = list(
                    Agent.objects.filter(lead_campaigns=campaign, is_active=True)
                    .order_by("pk").values_list("pk", flat=True)
                )
                if member_ids:
                    auto_assign, assign_to_agents = True, member_ids

        # Create import job
        job = LeadImportJob.objects.create(
            campaign=campaign,
            imported_by=request.user,
            file=file,
            original_filename=file.name,
            column_mapping=column_mapping,
            duplicate_action=request.data.get("duplicate_action", "skip"),
            # When auto-assign is on, leads must land UNASSIGNED so the
            # distributor has something to place. Defaulting them to the
            # importing admin first would make every lead look assigned and
            # the distribution a no-op.
            default_assigned_to=None if auto_assign else (assigned_to or request.user),
            default_source=request.data.get("source", "manual"),
            batch_name=batch_name,
            auto_assign=auto_assign,
            assign_method=assign_method,
            assign_to_agents=assign_to_agents,
            assign_max_per_agent=max_per_agent,
        )

        # Kick off Celery task
        schema_name = connection.schema_name
        result = process_lead_import.apply_async(
            args=[schema_name, str(job.id)],
            queue="bulk_ops",
        )
        job.celery_task_id = result.id
        job.save(update_fields=["celery_task_id"])

        return Response(
            {
                "import_job_id": str(job.id),
                "message": "Import started. Use the job ID to track progress.",
                "status_url": f"/api/v1/leads/import/{job.id}/",
            },
            status=status.HTTP_202_ACCEPTED,
        )



def auto_map_custom_fields(headers: list, custom_fields: list) -> dict:
    """
    Guess which sheet column belongs to each custom field.

    The mapping screen defaults every field to "Do Not Import". Standard columns
    arrive with a guess already filled in; custom fields did not, so an admin who
    clicked straight through step 2 got leads with every custom field blank —
    which, on the lead detail screen, looks exactly like the import having
    dropped them.

    Matching is deliberately strict: a header only maps when it equals the
    field's name or its key once case, spaces, underscores and hyphens are
    normalised away, so "Loan Amount", "loan_amount" and "LOAN AMOUNT" all hit
    the same field while "amount" hits nothing. A wrong guess silently writes
    bad data into a field someone later has to notice and correct, which is a
    worse outcome than making them pick from the dropdown — so near-misses are
    deliberately left unmapped.

    Returns {"custom_<field_key>": "<header>"} for the confident matches only.
    """
    def norm(text) -> str:
        return "".join(ch for ch in str(text).lower() if ch.isalnum())

    by_header = {}
    for header in headers:
        # First header wins, so a duplicated column name cannot flip the target.
        by_header.setdefault(norm(header), header)

    mapping = {}
    for field in custom_fields:
        for candidate in (field.name, field.field_key):
            if header := by_header.get(norm(candidate)):
                mapping[f"custom_{field.field_key}"] = header
                break
    return mapping

class LeadImportPreviewView(APIView):
    """
    POST /api/v1/leads/import/preview/
    Upload CSV/XLSX file to parse headers and preview sample rows for column mapping.
    """

    permission_classes = [IsManagerOrAdmin, HasFeatureAccess]
    required_feature = FeatureKey.LEAD_IMPORT
    parser_classes = [MultiPartParser]

    def post(self, request):
        from apps.leads.tasks import _parse_import_file
        from apps.leads.models import CustomField

        file = request.FILES.get("file")
        if not file:
            return Response(
                {"error": "file_required", "message": "Please upload a CSV or XLSX file."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        filename = file.name.lower()
        file_content = file.read()
        rows = _parse_import_file(file_content, filename)
        if rows is None or not rows:
            return Response(
                {"error": "invalid_file", "message": "Could not read data from the uploaded file. Please make sure it is a valid CSV or Excel spreadsheet with header rows."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        headers = list(rows[0].keys())
        sample_rows = rows[:3]

        # Auto-match headers to CRM lead fields
        default_mapping = {
            "name": ["name", "full name", "contact name", "customer name", "lead name", "first name"],
            "phone": ["phone", "mobile", "contact", "phone number", "mobile number", "contact no", "cell"],
            "email": ["email", "email address", "mail"],
            "city": ["city", "location", "town"],
            "state": ["state"],
            "requirement": ["requirement", "query", "message", "remarks", "comments", "description"],
            "budget": ["budget", "amount", "price"],
            "notes": ["notes", "note"],
        }

        auto_mapping = {}
        normalized_headers = {h.lower().strip(): h for h in headers}
        for lead_field, aliases in default_mapping.items():
            for alias in aliases:
                if alias in normalized_headers:
                    auto_mapping[lead_field] = normalized_headers[alias]
                    break

        available_fields = [
            {"key": "name", "label": "Full Name / Lead Name", "required": True},
            {"key": "phone", "label": "Phone Number", "required": True},
            {"key": "email", "label": "Email Address"},
            {"key": "city", "label": "City"},
            {"key": "state", "label": "State"},
            {"key": "requirement", "label": "Requirement / Query"},
            {"key": "budget", "label": "Budget"},
            {"key": "notes", "label": "Notes / Remarks"},
        ]

        # Offer the tenant's custom fields as mapping targets, and pre-fill the
        # ones whose header is unambiguous — see auto_map_custom_fields.
        c_fields = list(CustomField.objects.filter(is_active=True))
        for cf in c_fields:
            available_fields.append({
                "key": f"custom_{cf.field_key}",
                "label": f"{cf.name} (Custom Field)",
            })
        auto_mapping.update(auto_map_custom_fields(headers, c_fields))

        return Response({
            "headers": headers,
            "sample_rows": sample_rows,
            "total_rows": len(rows),
            "auto_mapping": auto_mapping,
            "available_fields": available_fields,
        })


class LeadImportJobDetailView(generics.RetrieveAPIView):
    """GET /api/v1/leads/import/{id}/ — Poll import job status."""

    permission_classes = [IsManagerOrAdmin]
    serializer_class = LeadImportJobSerializer

    def get_queryset(self):
        return LeadImportJob.objects.filter(imported_by=self.request.user)


# ============================================================
# Custom Fields
# ============================================================

class CustomFieldListView(generics.ListCreateAPIView):
    """
    GET  /api/v1/leads/custom-fields/  → the workspace's active custom fields
         (?include_inactive=1 also lists switched-off ones, for admins).
    POST /api/v1/leads/custom-fields/  → add a field (workspace admins).

    Custom fields are the extra boxes on the Add Lead form and the columns an
    import can map onto. They used to be set only from the platform panel;
    workspace admins now manage their own, within the plan's custom-field
    limit. The platform panel (Tenants → Import fields) still works too.
    """

    serializer_class = CustomFieldSerializer
    pagination_class = None  # Small finite list; return plain array

    def get_permissions(self):
        if self.request.method == "POST":
            return [IsTenantAdmin()]
        return [IsAuthenticatedAgent()]

    def get_queryset(self):
        qs = CustomField.objects.order_by("sort_order", "name")
        wants_all = self.request.query_params.get("include_inactive") in ("1", "true")
        if wants_all and _is_admin(self.request.user):
            return qs
        return qs.filter(is_active=True)

    def perform_create(self, serializer):
        enforce_custom_field_quota()
        serializer.save()


class CustomFieldDetailView(generics.RetrieveUpdateDestroyAPIView):
    """
    GET/PATCH/DELETE /api/v1/leads/custom-fields/<id>/  (workspace admins)

    The key and the type are fixed once a field exists: imports, the mobile
    app and saved values refer to the key, and a value typed as text cannot
    be read back as a date. Rename, reorder, change options, or switch the
    field off instead. DELETE also removes every value captured for it.
    """

    serializer_class = CustomFieldSerializer
    permission_classes = [IsTenantAdmin]
    queryset = CustomField.objects.all()

    def perform_update(self, serializer):
        turning_on = serializer.validated_data.get("is_active") is True and not serializer.instance.is_active
        if turning_on:
            enforce_custom_field_quota()
        serializer.save()


def _is_admin(user) -> bool:
    return getattr(user, "role", None) == AgentRole.ADMIN or getattr(user, "is_superuser", False)


def enforce_custom_field_quota():
    """402 if one more ACTIVE custom field would pass the plan's limit."""
    from apps.core.quotas import current_plan

    limit = getattr(current_plan(), "custom_fields_limit", None) or None
    if limit is None:
        return
    current = CustomField.objects.filter(is_active=True).count()
    if current + 1 > limit:
        raise PlanLimitExceededException(limit_type="custom_fields", current=current, max_allowed=limit)


class LeadFormConfigView(APIView):
    """
    GET /api/v1/leads/form-config/

    What this client's Add Lead form shows: the standard money fields (shown
    or not, and their labels) and the custom fields set for them in the
    platform panel. One call, so the mobile form renders in one go.
    """

    permission_classes = [IsAuthenticatedAgent]

    def get(self, request):
        from django.db import connection

        from apps.tenants.models import Tenant

        tenant = Tenant.objects.filter(schema_name=connection.schema_name).first()
        standard = tenant.lead_form() if tenant else Tenant.LEAD_FORM_DEFAULTS
        fields = CustomField.objects.filter(is_active=True).order_by("sort_order", "name")
        return Response({
            "standard": standard,
            "custom_fields": CustomFieldSerializer(fields, many=True).data,
        })


# ============================================================
# Dashboard Stats & Pipeline
# ============================================================

class LeadDashboardStatsView(APIView):
    """
    GET /api/v1/leads/stats/
    Returns aggregated lead statistics for the dashboard KPI cards.
    """

    permission_classes = [IsAuthenticatedAgent]

    def get(self, request):
        agent = request.user
        today = timezone.localdate()

        base_qs = leads_visible_to(agent)

        # Today's stats
        today_new = base_qs.filter(created_at__date=today).count()
        # Leads, not follow-ups, and each in one bucket — the same rule as the
        # Follow-ups screen's tabs (see followup_rules), so the home card and
        # the list it opens show the same numbers.
        from apps.leads.followup_rules import due_today_leads, overdue_leads

        today_followups = due_today_leads(base_qs).count()
        overdue_followups = overdue_leads(base_qs).count()

        # Status breakdown
        status_counts = dict(
            base_qs.values_list("status")
            .annotate(count=Count("id"))
            .values_list("status", "count")
        )

        # Conversion rate (won / (won + lost))
        won = status_counts.get(LeadStatus.WON, 0)
        lost = status_counts.get(LeadStatus.LOST, 0)
        conversion = round((won / (won + lost) * 100) if (won + lost) > 0 else 0, 1)

        won_value = base_qs.filter(status=LeadStatus.WON).aggregate(total=Sum("deal_value"))["total"] or 0

        # Deal value
        pipeline_value = base_qs.filter(
            status__in=[LeadStatus.INTERESTED, LeadStatus.FOLLOW_UP, LeadStatus.NEGOTIATION]
        ).aggregate(total=Sum("deal_value"))["total"] or 0

        return Response({
            "today": {
                "new_leads": today_new,
                "followups_due": today_followups,
                "overdue_followups": overdue_followups,
            },
            "total": {
                "total_leads": base_qs.count(),
                "active_leads": base_qs.filter(
                    status__in=[
                        LeadStatus.NEW, LeadStatus.ATTEMPTED, LeadStatus.CONTACTED,
                        LeadStatus.INTERESTED, LeadStatus.FOLLOW_UP, LeadStatus.NEGOTIATION,
                    ]
                ).count(),
                "won": won,
                "lost": lost,
                "conversion_rate": conversion,
                # ₹ of the leads won (their Deal value), shown with or instead
                # of the rate per the workspace's dashboard setting.
                "won_value": float(won_value),
                "pipeline_value": float(pipeline_value),
            },
            "by_status": status_counts,
        })


class LeadPipelineView(APIView):
    """
    GET /api/v1/leads/pipeline/
    Returns leads grouped by status for the kanban board.
    Lightweight — only returns fields needed for the board cards.
    """

    permission_classes = [IsAuthenticatedAgent]

    def get(self, request):
        qs = leads_visible_to(request.user).select_related("assigned_to")

        pipeline_statuses = [
            LeadStatus.NEW, LeadStatus.ATTEMPTED, LeadStatus.CONTACTED,
            LeadStatus.INTERESTED, LeadStatus.FOLLOW_UP, LeadStatus.NEGOTIATION,
        ]

        result = {}
        for status_key in pipeline_statuses:
            leads = qs.filter(status=status_key).values(
                "id", "name", "phone", "city", "priority",
                "score", "deal_value", "next_followup_at",
                "assigned_to__name", "created_at",
            ).order_by("-priority", "-score")[:50]  # Cap per column
            result[status_key] = list(leads)

        return Response(result)


class LeadExportView(APIView):
    """
    GET /api/v1/leads/export/
    Export leads as CSV. Respects same filters as LeadListCreateView.
    Plan-gated on LEAD_EXPORT.
    Returns streaming CSV response.
    """

    permission_classes = [IsManagerOrAdmin, HasFeatureAccess]
    required_feature = FeatureKey.LEAD_EXPORT
    # JSON first, so a plan-limit or permission refusal still renders as JSON
    # for a client that asked for anything. CSVRenderer is declared so that a
    # client asking for `Accept: text/csv` — which the CRM's Export button
    # does — negotiates successfully instead of being refused with 406 before
    # this method is ever reached.
    renderer_classes = [JSONRenderer, CSVRenderer]

    def get(self, request):
        from django.http import StreamingHttpResponse

        qs = leads_visible_to(request.user).select_related("assigned_to")

        # The same filters the list applies, so the file matches the screen it
        # was exported from. Source, priority, search and overdue were missing
        # here: narrowing the list to one source and pressing Export quietly
        # produced every lead in the tenant.
        params = request.query_params
        if status_filter := params.get("status"):
            qs = qs.filter(status=status_filter)
        if priority := params.get("priority"):
            qs = qs.filter(priority=priority)
        if source := params.get("source"):
            qs = qs.filter(source=source)
        if assigned_to := params.get("assigned_to"):
            if assigned_to == "unassigned":
                qs = qs.filter(assigned_to__isnull=True)
            else:
                qs = qs.filter(assigned_to_id=assigned_to)
        if campaign := params.get("campaign"):
            if campaign == "none":
                qs = qs.filter(campaign__isnull=True)
            elif campaign.isdigit():
                qs = qs.filter(campaign_id=int(campaign))
        if batch := params.get("batch"):
            qs = qs.filter(batch_id=batch)
        if city := params.get("city"):
            qs = qs.filter(city__icontains=city)
        if search := params.get("search"):
            from apps.leads.search import lead_search_q
            qs = qs.filter(lead_search_q(search))
        if params.get("overdue") == "true":
            from apps.leads.followup_rules import overdue_leads

            qs = overdue_leads(qs)
        if params.get("followup_due_today") == "true":
            # Asked for by the app's Follow-ups → Due Today tab, and ignored
            # until now, so that tab listed every lead.
            from apps.leads.followup_rules import due_today_leads

            qs = due_today_leads(qs)
        if date_from := params.get("date_from"):
            qs = qs.filter(created_at__date__gte=date_from)
        if date_to := params.get("date_to"):
            qs = qs.filter(created_at__date__lte=date_to)

        # Cap export at 50,000 rows
        qs = qs.order_by("-created_at")[:50000]

        fields = [
            "name", "phone", "alternate_phone", "email", "city", "state",
            "source", "status", "priority", "score", "budget", "requirement",
            "deal_value", "assigned_to__name", "campaign__name", "next_followup_at",
            "last_contacted_at", "contact_count", "is_dnd", "created_at",
        ]
        headers = [
            "Name", "Phone", "Alt Phone", "Email", "City", "State",
            "Source", "Status", "Priority", "Score", "Budget (₹)", "Requirement",
            "Deal Value (₹)", "Assigned To", "Campaign", "Next Follow-up",
            "Last Contacted", "Contact Count", "DND", "Created At",
        ]

        # Escaped against formula injection, with a BOM for Excel and times in
        # local time — see apps/core/csv_export.py.
        from apps.core.csv_export import csv_stream

        filename = f"leads_{timezone.localtime().strftime('%Y%m%d_%H%M')}.csv"
        response = StreamingHttpResponse(
            csv_stream(headers, qs.values_list(*fields)),
            content_type="text/csv; charset=utf-8",
        )
        response["Content-Disposition"] = f'attachment; filename="{filename}"'

        from apps.superadmin.models import AuditLog
        from apps.core.constants import AuditAction
        AuditLog.log(
            action=AuditAction.EXPORT,
            actor_type="agent",
            actor_id=request.user.pk,
            actor_email=request.user.email,
            entity_type="Lead",
            description="Exported leads CSV",
            request=request,
        )
        return response


# ============================================================
# Call Queue API (industry-grade calling queue system)
# ============================================================

class CallQueueListCreateView(generics.ListCreateAPIView):
    """
    GET  /api/v1/leads/queues/   → List all queues (admin/manager)
    POST /api/v1/leads/queues/   → Create a queue (admin/manager)
    """

    permission_classes = [IsManagerOrAdmin]
    serializer_class = CallQueueSerializer
    pagination_class = None

    def get_queryset(self):
        return CallQueue.objects.prefetch_related("memberships__agent").order_by("name")

    def perform_create(self, serializer):
        from apps.core.quotas import enforce_queue_quota

        if serializer.validated_data.get("is_active", True):
            enforce_queue_quota()
        serializer.save()


class CallQueueDetailView(generics.RetrieveUpdateDestroyAPIView):
    """
    GET/PATCH/DELETE /api/v1/leads/queues/{id}/  (admin/manager)
    """

    permission_classes = [IsManagerOrAdmin]
    serializer_class = CallQueueSerializer

    def get_queryset(self):
        return CallQueue.objects.prefetch_related("memberships__agent")

    def perform_update(self, serializer):
        if serializer.validated_data.get("is_active") and not serializer.instance.is_active:
            from apps.core.quotas import enforce_queue_quota

            enforce_queue_quota()  # switching a queue back on takes a slot
        queue = serializer.save()
        if not queue.is_active:
            # Switched off: its checked-out leads go back to their owners.
            queue.release_locks()

    def perform_destroy(self, instance):
        # Deleting used to leave its leads locked until the lock ran out.
        instance.release_locks()
        instance.delete()


class AvailableQueuesView(APIView):
    """
    GET /api/v1/leads/queues/available/
    Queues the current agent is a member of, with live pending-lead counts.
    """

    permission_classes = [IsAuthenticatedAgent]

    def get(self, request):
        agent = request.user
        queues = (
            CallQueue.objects.filter(is_active=True, memberships__agent=agent)
            .distinct()
            .order_by("name")
        )
        data = CallQueueSummarySerializer(
            queues, many=True, context={"agent": agent}
        ).data
        return Response(data)


class QueuePullNextView(APIView):
    """
    POST /api/v1/leads/queues/{id}/pull/
    Atomically check out the next eligible lead from the queue and lock it to
    the requesting agent. Guarantees no two agents ever receive the same lead.
    """

    permission_classes = [IsAuthenticatedAgent, IsNotReadOnly]

    def post(self, request, pk):
        agent = request.user

        try:
            queue = CallQueue.objects.get(pk=pk, is_active=True)
        except CallQueue.DoesNotExist:
            return Response(
                {"error": "not_found", "message": "Queue not found or inactive."},
                status=status.HTTP_404_NOT_FOUND,
            )

        if not queue.memberships.filter(agent=agent).exists():
            return Response(
                {"error": "not_a_member", "message": "You are not assigned to this queue."},
                status=status.HTTP_403_FORBIDDEN,
            )

        now = timezone.now()
        with transaction.atomic():
            # A lead this agent already has checked out from this queue comes
            # back first. Pulling again (the app restarted, the queue was
            # re-opened) used to check out a SECOND lead and leave the first
            # locked, unworked, for the whole lock time.
            lead = (
                Lead.objects.select_for_update()
                .filter(
                    locked_by=agent, locked_queue=queue, lock_expires_at__gt=now,
                    assigned_to=agent, is_deleted=False,
                )
                .order_by("locked_at")
                .first()
            )
            resumed = lead is not None
            if lead is None:
                # Lock the row at the DB level; skip rows another txn is locking.
                lead = (
                    queue.eligible_leads(agent)
                    .select_for_update(skip_locked=True)
                    .first()
                )
            if lead is None:
                return Response(
                    {"empty": True, "message": "No leads available in this queue right now."},
                    status=status.HTTP_200_OK,
                )

            lead.locked_by = agent
            lead.locked_at = now
            lead.lock_expires_at = now + timedelta(minutes=queue.lock_ttl_minutes)
            lead.locked_queue = queue
            lead.save(update_fields=[
                "locked_by", "locked_at", "lock_expires_at", "locked_queue",
            ])

        return Response(
            {
                "lead": LeadDetailSerializer(lead, context={"request": request}).data,
                "lock_expires_at": lead.lock_expires_at.isoformat(),
                "queue": {"id": queue.pk, "name": queue.name, "mode": queue.mode},
                "resumed": resumed,
            },
            status=status.HTTP_200_OK,
        )


class QueueReleaseView(APIView):
    """
    POST /api/v1/leads/queues/release/
    Release a lead the agent had checked out.
    Body: { "lead_id": <id>, "mark_dialed": false, "return_to_queue": false }

    By default the lead is SKIPPED: it stays out of this agent's queue until
    its lock time runs out. Releasing it outright put it straight back at the
    top of the queue, so the next pull served the very same lead and Skip
    could never move on. `return_to_queue: true` (leaving the queue) puts it
    back at once.
    """

    permission_classes = [IsAuthenticatedAgent, IsNotReadOnly]

    def post(self, request):
        agent = request.user
        lead_id = request.data.get("lead_id")
        mark_dialed = bool(request.data.get("mark_dialed", False))

        try:
            lead = Lead.objects.get(pk=lead_id, locked_by=agent)
        except (Lead.DoesNotExist, ValueError, TypeError):
            return Response(
                {"error": "not_found", "message": "No such lead locked by you."},
                status=status.HTTP_404_NOT_FOUND,
            )

        return_to_queue = str(request.data.get("return_to_queue", "")).lower() in ("1", "true")

        if mark_dialed:
            lead.mark_worked(dialed=True)
        if return_to_queue or mark_dialed:
            lead.release_lock()
            return Response({"released": True, "lead_id": lead.pk})

        ttl = lead.locked_queue.lock_ttl_minutes if lead.locked_queue_id else 30
        until = timezone.now() + timedelta(minutes=ttl)
        Lead.objects.filter(pk=lead.pk).update(
            locked_queue=None, lock_expires_at=until,
        )
        return Response({"released": True, "lead_id": lead.pk, "skipped_until": until.isoformat()})


# ============================================================
# Lead batches
# ============================================================

class LeadBatchListView(generics.ListAPIView):
    """
    GET /api/v1/leads/batches/

    Filters: status, source, kind, q (matches the name or the number).
    Ordered newest batch first, which is the one an admin almost always wants.
    """

    serializer_class = LeadBatchSerializer
    permission_classes = [IsManagerOrAdmin]
    pagination_class = StandardResultsSetPagination

    def get_queryset(self):
        from apps.leads.models import LeadBatch

        qs = LeadBatch.objects.select_related("created_by", "import_job")
        p = self.request.query_params
        if status_filter := p.get("status"):
            qs = qs.filter(status=status_filter)
        if source := p.get("source"):
            qs = qs.filter(source=source)
        if kind := p.get("kind"):
            qs = qs.filter(kind=kind)
        if p.get("has_unassigned") == "true":
            # Batches with at least one lead still to place — the working set
            # for someone who has come here to distribute.
            qs = qs.filter(leads__is_deleted=False, leads__assigned_to__isnull=True).distinct()
        if q := p.get("q"):
            cond = Q(name__icontains=q)
            if q.strip().isdigit():
                cond |= Q(number=int(q.strip()))
            qs = qs.filter(cond)
        return qs.order_by("-number")


class LeadBatchDetailView(generics.RetrieveUpdateDestroyAPIView):
    """
    GET/PATCH/DELETE /api/v1/leads/batches/{id}/

    PATCH accepts `name` and `notes` only — everything else about a batch is
    decided by the system (see LeadBatchSerializer.read_only_fields).

    DELETE detaches the leads and removes the batch; it never deletes leads.
    Deleting a consignment record must not delete the people in it.
    """

    serializer_class = LeadBatchSerializer
    permission_classes = [IsManagerOrAdmin]

    def get_queryset(self):
        from apps.leads.models import LeadBatch

        return LeadBatch.objects.select_related("created_by", "import_job")

    def destroy(self, request, *args, **kwargs):
        """
        DELETE …/batches/{id}/                    the batch only; its leads stay
        DELETE …/batches/{id}/?delete_leads=1     the batch AND its leads (soft
            delete, as everywhere: gone from the CRM, the app and every queue)
        """
        instance = self.get_object()
        if str(request.query_params.get("delete_leads", "")).lower() not in ("1", "true", "yes"):
            self.perform_destroy(instance)
            return Response(status=status.HTTP_204_NO_CONTENT)

        label = str(instance)
        leads = Lead.objects.filter(batch=instance, is_deleted=False)
        deleted = leads.update(
            is_deleted=True, batch=None,
            locked_by=None, locked_at=None, lock_expires_at=None, locked_queue=None,
        )
        instance.leads.update(batch=None)  # already-deleted ones too
        instance.delete()
        AuditLog.log(
            action=AuditAction.BULK_ACTION,
            actor_type="agent",
            actor_id=request.user.pk,
            actor_email=request.user.email,
            entity_type="LeadBatch",
            entity_repr=label,
            description=f"Deleted batch {label} with its {deleted} lead(s)",
            request=request,
        )
        return Response({"deleted_batch": True, "leads_deleted": deleted}, status=status.HTTP_200_OK)

    def perform_destroy(self, instance):
        instance.leads.update(batch=None)
        instance.delete()


class LeadBatchStatusView(APIView):
    """POST /api/v1/leads/batches/{id}/status/ {"status": "closed"|"open"}"""

    permission_classes = [IsManagerOrAdmin]

    def post(self, request, pk):
        from apps.leads.models import LeadBatch

        batch = LeadBatch.objects.filter(pk=pk).first()
        if batch is None:
            return Response({"error": "not_found"}, status=status.HTTP_404_NOT_FOUND)

        wanted = (request.data.get("status") or "").strip()
        if wanted == LeadBatch.STATUS_CLOSED:
            batch.close()
        elif wanted == LeadBatch.STATUS_OPEN:
            batch.reopen()
        else:
            return Response(
                {"error": "invalid_status", "message": "status must be 'open' or 'closed'."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response(LeadBatchSerializer(batch).data)


class LeadBatchUnassignView(APIView):
    """
    POST /api/v1/leads/batches/{id}/unassign/   {"only_uncalled": false}

    Take a batch's leads back from every agent they were given to, so the
    batch can be assigned again (to other agents). The leads keep their
    status, notes, calls and history; only the owner is cleared.

    only_uncalled: just the leads nobody has dialled yet — the worked ones
    stay with the agent who has been working them.

    Admin only, like unassign-by-agent: one click can move hundreds of leads.
    """

    permission_classes = [IsTenantAdmin]

    def post(self, request, pk):
        from apps.leads.models import LeadBatch

        batch = LeadBatch.objects.filter(pk=pk).first()
        if batch is None:
            return Response({"error": "not_found", "message": "Batch not found."},
                            status=status.HTTP_404_NOT_FOUND)

        only_uncalled = str(request.data.get("only_uncalled", "")).lower() in ("1", "true")
        leads = Lead.objects.filter(batch=batch, is_deleted=False, assigned_to__isnull=False)
        if only_uncalled:
            leads = leads.filter(dial_attempts=0)

        per_agent = dict(
            leads.values("assigned_to__name").annotate(n=Count("id"))
            .values_list("assigned_to__name", "n")
        )
        count = leads.update(
            assigned_to=None, assigned_at=None,
            # Out of every agent's calling queue too.
            locked_by=None, locked_at=None, lock_expires_at=None, locked_queue=None,
        )

        AuditLog.log(
            action=AuditAction.BULK_ACTION,
            actor_type="tenant_admin",
            actor_id=request.user.pk,
            actor_email=request.user.email,
            entity_type="LeadBatch",
            entity_id=batch.pk,
            entity_repr=batch.label,
            description=f"Unassigned {count} lead(s) of batch #{batch.number}"
                        + (" (not yet called)" if only_uncalled else ""),
            request=request,
        )
        batch.refresh_from_db()
        return Response({
            "unassigned": count,
            "per_agent": per_agent,
            "batch": LeadBatchSerializer(batch).data,
        })


class LeadBatchDistributeView(APIView):
    """
    POST /api/v1/leads/batches/distribute/

    Distribute the leads in one or more batches across agents. This is the
    endpoint the Batches screen calls: an admin ticks batch 1 and batch 3,
    picks four agents and a method, and only those batches are touched.

    Methods live in apps/leads/services/distribution.py and are shared with the
    import task's auto-assign, so a batch distributed by hand and one
    distributed on import split identically.
    """

    permission_classes = [IsManagerOrAdmin]

    def post(self, request):
        from apps.leads.models import LeadBatch
        from apps.leads.serializers import LeadBatchDistributeSerializer
        from apps.leads.services import distribution as dist

        serializer = LeadBatchDistributeSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        d = serializer.validated_data
        agents = d["agent_ids"]  # validated → Agent objects, caller order kept

        lead_ids = dist.leads_for_batches(
            d["batch_ids"],
            only_unassigned=d.get("only_unassigned", True),
            limit=d.get("limit"),
        )
        if not lead_ids:
            return Response({
                "distributed": 0,
                "unassigned": 0,
                "per_agent": {},
                "message": (
                    "Nothing to distribute — every lead in the selected batch(es) "
                    "is already assigned."
                    if d.get("only_unassigned", True)
                    else "The selected batch(es) contain no leads."
                ),
            })

        result = dist.distribute(
            lead_ids, agents,
            method=d["method"],
            # "Max leads per agent" on this screen = at most N each from this
            # assignment, not a ceiling on what they already hold (an agent
            # with 80 open leads and a cap of 100 got only 20, and one with
            # 100+ got none — read as "the cap doesn't work").
            max_per_agent=d.get("max_per_agent"),
            cap_includes_existing=False,
            actor=request.user,
        )

        labels = [
            b.label for b in LeadBatch.objects.filter(pk__in=d["batch_ids"])
        ]
        result["batches"] = labels

        AuditLog.log(
            action=AuditAction.BULK_ACTION,
            actor_type="tenant_admin",
            actor_id=request.user.pk,
            actor_email=request.user.email,
            entity_type="Lead",
            description=(
                f"Distributed {result['distributed']} lead(s) from "
                f"{len(d['batch_ids'])} batch(es) across {len(agents)} agent(s) "
                f"using {d['method']}"
            ),
            request=request,
        )
        return Response(result)


class LeadBatchStatsView(APIView):
    """
    GET /api/v1/leads/batches/{id}/stats/

    Per-agent breakdown and status mix for one batch — what an admin looks at
    after distributing, to check the split landed the way they meant.
    """

    permission_classes = [IsManagerOrAdmin]

    def get(self, request, pk):
        from apps.leads.models import Lead, LeadBatch

        batch = LeadBatch.objects.filter(pk=pk).first()
        if batch is None:
            return Response({"error": "not_found"}, status=status.HTTP_404_NOT_FOUND)

        leads = Lead.objects.filter(batch=batch, is_deleted=False)
        by_agent = list(
            leads.filter(assigned_to__isnull=False)
            .values("assigned_to")
            .annotate(n=Count("id"), name=F("assigned_to__name"))
            .order_by("-n")
        )
        by_status = dict(
            leads.values_list("status").annotate(n=Count("id")).values_list("status", "n")
        )

        return Response({
            "batch": LeadBatchSerializer(batch).data,
            "total": leads.count(),
            "unassigned": leads.filter(assigned_to__isnull=True).count(),
            "by_agent": [
                {"agent_id": r["assigned_to"], "name": r["name"], "leads": r["n"]}
                for r in by_agent
            ],
            "by_status": by_status,
        })


class LeadLimitsView(APIView):
    """
    GET /api/v1/leads/limits/

    The workspace's lead caps and what is left: total active leads (the plan's
    limit, or the one the platform set for this workspace) and leads added
    today. Shown in Settings → Lead Limits and on the import screen.
    """

    permission_classes = [IsManagerOrAdmin]

    def get(self, request):
        from apps.core.quotas import lead_allowance_detail

        return Response(lead_allowance_detail())


#: Who can be given a lead: the CRM roles. Back-office (HR, accounts,
#: recruiter) and read-only accounts never work leads.
LEAD_OWNER_ROLES = {AgentRole.ADMIN, AgentRole.MANAGER, AgentRole.SENIOR_AGENT, AgentRole.AGENT}


class LeadAssignView(APIView):
    """
    POST /api/v1/leads/{id}/assign/   {"assigned_to": <agent id> | null}

    Give one lead to an agent, move it to another, or (null) take it back —
    from the lead's own page. Managers and admins only, like bulk assignment.

    Unlike bulk assign (a plain UPDATE), this goes through Lead.assign_to, so
    the change is in the lead's activity, its open follow-ups move with it,
    workflows on "lead assigned" run, the queue lock of the previous agent is
    released, and the new agent is notified.
    """

    permission_classes = [IsManagerOrAdmin, IsNotReadOnly]

    def post(self, request, pk):
        from apps.authentication.models import Agent, NotificationKind

        lead = leads_visible_to(request.user).filter(pk=pk, is_deleted=False).select_related("assigned_to").first()
        if lead is None:
            return Response({"error": "not_found", "message": "Lead not found."}, status=status.HTTP_404_NOT_FOUND)

        raw = request.data.get("assigned_to")
        agent = None
        if raw not in (None, "", "null"):
            try:
                agent = Agent.objects.filter(pk=int(raw), is_active=True).first()
            except (TypeError, ValueError):
                agent = None
            if agent is None:
                return Response(
                    {"error": "agent_not_found", "message": "That agent doesn't exist or is inactive."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if agent.role not in LEAD_OWNER_ROLES:
                return Response(
                    {"error": "agent_cannot_own_leads",
                     "message": f"{agent.name} is a {agent.get_role_display()} account and can't be given leads."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        previous = lead.assigned_to
        if (agent.pk if agent else None) == lead.assigned_to_id:
            return Response(self._payload(lead, previous, changed=False))

        # Whoever held it in a call queue no longer owns it.
        if lead.locked_by_id and lead.locked_by_id != (agent.pk if agent else None):
            lead.release_lock()

        if agent is not None:
            lead.assign_to(agent, assigned_by=request.user)
            try:
                from apps.authentication.notifications import notify

                notify(
                    agent, NotificationKind.LEAD_ASSIGNED,
                    f"New lead: {lead.name}",
                    body=f"{getattr(request.user, 'name', 'Your manager')} assigned {lead.name} ({lead.phone}) to you.",
                    lead_id=lead.pk, url=f"/leads/{lead.pk}",
                )
            except Exception as exc:  # noqa: BLE001 — the assignment stands either way
                logger.warning("[Assign] notification failed for lead %s: %s", lead.pk, exc)
        else:
            from apps.leads.followup_rules import follow_lead_owner
            from apps.leads.models import LeadActivity

            lead.assigned_to = None
            lead.assigned_at = None
            lead.save(update_fields=["assigned_to", "assigned_at"])
            follow_lead_owner([lead.pk])
            LeadActivity.objects.create(
                lead=lead, activity_type="assigned", performed_by=request.user,
                description=f"Lead unassigned by {request.user.name}"
                            + (f" (was {previous.name})" if previous else ""),
                meta={"old_agent": str(previous) if previous else "", "new_agent": ""},
            )

        lead.refresh_from_db()
        return Response(self._payload(lead, previous, changed=True))

    @staticmethod
    def _payload(lead, previous, *, changed: bool) -> dict:
        return {
            "id": lead.pk,
            "assigned_to": lead.assigned_to_id,
            "assigned_to_name": lead.assigned_to.name if lead.assigned_to_id else None,
            "assigned_at": lead.assigned_at,
            "previous_name": previous.name if previous else None,
            "changed": changed,
        }
