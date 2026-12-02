"""
TeleCRM Backend — apps/leads/campaigns.py

Sales campaigns (see models.Campaign): the rules and the API.

    GET    /api/v1/leads/campaigns/            list, with lead counts
    POST   /api/v1/leads/campaigns/            create            (manager/admin)
    GET    /api/v1/leads/campaigns/<id>/       one campaign
    PATCH  /api/v1/leads/campaigns/<id>/       edit / archive    (manager/admin)
    DELETE /api/v1/leads/campaigns/<id>/       delete; its leads stay, campaign-less
    POST   /api/v1/leads/bulk-campaign/        move ticked leads into a campaign

Who sees what: managers and admins see every campaign and all its counts.
Anyone else sees the campaigns they are a member of, plus any that hold one
of their own leads, with counts of their own leads only — the list is for
filtering their work, not for a look at the whole team's.
"""
from django.db import transaction
from django.db.models import Count, Q
from django.utils import timezone
from rest_framework import generics, serializers, status
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.authentication.models import Agent
from apps.authentication.permissions import IsAuthenticatedAgent, IsManagerOrAdmin
from apps.core.constants import AgentRole, LeadStatus
from apps.leads.models import Campaign, Lead, LeadActivity

_SEES_ALL = (AgentRole.ADMIN, AgentRole.MANAGER)


def sees_all(agent) -> bool:
    return getattr(agent, "role", None) in _SEES_ALL


def campaigns_visible_to(agent):
    qs = Campaign.objects.all()
    if sees_all(agent):
        return qs
    # By pk, not by joining here: a join on `leads` in this filter would also
    # narrow the lead counts annotated afterwards.
    mine = Campaign.objects.filter(
        Q(members=agent) | Q(leads__assigned_to=agent, leads__is_deleted=False),
    ).values("pk")
    return qs.filter(pk__in=mine)


def with_counts(qs, agent):
    """Annotate lead counts — the whole campaign's, or only the caller's leads."""
    now = timezone.now()
    live = Q(leads__is_deleted=False)
    if not sees_all(agent):
        live &= Q(leads__assigned_to=agent)
    return qs.annotate(
        lead_count=Count("leads", filter=live, distinct=True),
        unassigned_count=Count("leads", filter=live & Q(leads__assigned_to__isnull=True), distinct=True),
        fresh_count=Count("leads", filter=live & Q(leads__status=LeadStatus.NEW), distinct=True),
        working_count=Count(
            "leads",
            filter=live & Q(leads__status__in=[s for s in LeadStatus.ACTIVE_STATUSES if s != LeadStatus.NEW]),
            distinct=True,
        ),
        converted_count=Count("leads", filter=live & Q(leads__status=LeadStatus.CONVERTED), distinct=True),
        closed_count=Count("leads", filter=live & Q(leads__status__in=LeadStatus.CLOSED_STATUSES), distinct=True),
        overdue_count=Count("leads", filter=live & Q(leads__next_followup_at__lt=now), distinct=True),
    )


def assign_from_campaign(lead, campaign, *, actor=None) -> bool:
    """
    Give an unowned lead to the campaign's next member, if the campaign shares
    its leads out. Returns True when the lead got an owner.
    """
    if lead.assigned_to_id or campaign is None:
        return False
    member = campaign.next_member()
    if member is None:
        return False
    now = timezone.now()
    Lead.objects.filter(pk=lead.pk).update(assigned_to=member, assigned_at=now, updated_at=now)
    lead.assigned_to = member
    from apps.leads.followup_rules import follow_lead_owner

    follow_lead_owner([lead.pk])
    LeadActivity.objects.create(
        lead=lead, activity_type="assigned",
        description=f"Lead assigned to {member.name} — campaign {campaign.name}, in turn",
        performed_by=actor,
        meta={"campaign_id": campaign.pk, "new_agent": member.name},
    )
    return True


# ============================================================
# Serializers
# ============================================================

class CampaignSerializer(serializers.ModelSerializer):
    members = serializers.PrimaryKeyRelatedField(
        many=True, required=False,
        queryset=Agent.objects.filter(is_active=True),
    )
    member_names = serializers.SerializerMethodField()
    created_by_name = serializers.CharField(source="created_by.name", read_only=True, default=None)
    stats = serializers.SerializerMethodField()

    class Meta:
        model = Campaign
        fields = [
            "id", "name", "description", "color", "is_active", "auto_assign",
            "members", "member_names", "created_by_name", "created_at", "updated_at", "stats",
        ]
        read_only_fields = ["id", "created_at", "updated_at"]

    def get_member_names(self, obj) -> list[dict]:
        return [{"id": a.pk, "name": a.name, "is_active": a.is_active} for a in obj.members.all()]

    def get_stats(self, obj) -> dict | None:
        if not hasattr(obj, "lead_count"):
            return None
        return {
            "total": obj.lead_count, "unassigned": obj.unassigned_count, "new": obj.fresh_count,
            "working": obj.working_count, "converted": obj.converted_count,
            "closed": obj.closed_count, "overdue": obj.overdue_count,
        }

    def validate_name(self, value):
        value = (value or "").strip()
        if not value:
            raise serializers.ValidationError("Give the campaign a name.")
        clash = Campaign.objects.filter(name__iexact=value)
        if self.instance is not None:
            clash = clash.exclude(pk=self.instance.pk)
        if clash.exists():
            raise serializers.ValidationError("A campaign with this name already exists.")
        return value[:150]

    def validate_color(self, value):
        import re

        if value and not re.fullmatch(r"#[0-9A-Fa-f]{6}", value):
            raise serializers.ValidationError("Use a colour like #6366F1.")
        return value or "#6366F1"


# ============================================================
# Views
# ============================================================

class CampaignListCreateView(generics.ListCreateAPIView):
    """
    GET  → campaigns (active first). ?include_archived=false hides archived;
           ?counts=false skips the lead counts (for pickers).
    POST → create (manager/admin).
    """

    serializer_class = CampaignSerializer
    pagination_class = None

    def get_permissions(self):
        if self.request.method == "GET":
            return [IsAuthenticatedAgent()]
        return [IsManagerOrAdmin()]

    def get_queryset(self):
        agent = self.request.user
        qs = campaigns_visible_to(agent).select_related("created_by").prefetch_related("members")
        if self.request.query_params.get("include_archived") == "false":
            qs = qs.filter(is_active=True)
        if self.request.query_params.get("counts") != "false":
            qs = with_counts(qs, agent)
        return qs.order_by("-is_active", "name")

    def perform_create(self, serializer):
        serializer.save(created_by=self.request.user)


class CampaignDetailView(generics.RetrieveUpdateDestroyAPIView):
    serializer_class = CampaignSerializer

    def get_permissions(self):
        if self.request.method == "GET":
            return [IsAuthenticatedAgent()]
        return [IsManagerOrAdmin()]

    def get_queryset(self):
        agent = self.request.user
        return with_counts(
            campaigns_visible_to(agent).select_related("created_by").prefetch_related("members"), agent,
        )

    def get_object(self):
        # Writes go through the plain row: an annotated queryset cannot be
        # locked or updated cleanly.
        if self.request.method != "GET":
            return generics.get_object_or_404(Campaign.objects.all(), pk=self.kwargs["pk"])
        return super().get_object()

    def update(self, request, *args, **kwargs):
        super().update(request, *args, **kwargs)
        fresh = with_counts(Campaign.objects.filter(pk=self.kwargs["pk"]), request.user).first()
        return Response(CampaignSerializer(fresh, context=self.get_serializer_context()).data)

    def perform_destroy(self, instance):
        # Leads stay; they just lose the campaign. Facebook forms mapped to
        # it go back to no campaign (SET_NULL on both).
        from apps.leads.models import CallQueue

        pk = instance.pk
        instance.delete()
        # Call queues limited to it drop it. One left with no campaign at all
        # is switched off rather than left to serve every lead.
        for q in CallQueue.objects.filter(filter_campaigns__contains=[pk]):
            q.filter_campaigns = [c for c in q.filter_campaigns if int(c) != pk]
            fields = ["filter_campaigns", "updated_at"]
            if not q.filter_campaigns and q.is_active:
                q.is_active = False
                fields.append("is_active")
                q.release_locks()
            q.save(update_fields=fields)


class BulkCampaignSerializer(serializers.Serializer):
    lead_ids = serializers.ListField(child=serializers.IntegerField(), min_length=1, max_length=5000)
    # null → take the leads out of any campaign.
    campaign = serializers.IntegerField(allow_null=True)
    # Give the moved leads nobody owns to the campaign's members, in turn.
    share_unassigned = serializers.BooleanField(default=False)

    def validate_campaign(self, value):
        if value is None:
            return None
        campaign = Campaign.objects.filter(pk=value).first()
        if campaign is None:
            raise serializers.ValidationError("Campaign not found.")
        if not campaign.is_active:
            raise serializers.ValidationError("This campaign is archived. Restore it before adding leads.")
        return campaign


class LeadBulkCampaignView(APIView):
    """
    POST /api/v1/leads/bulk-campaign/
        {"lead_ids": [...], "campaign": 4 | null, "share_unassigned": true}

    Moves the leads into the campaign (or out of every campaign). With
    share_unassigned, the moved leads nobody owns are dealt out among the
    campaign's active members.
    """

    permission_classes = [IsManagerOrAdmin]

    def post(self, request):
        s = BulkCampaignSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        campaign = s.validated_data["campaign"]
        ids = list(
            Lead.objects.filter(pk__in=s.validated_data["lead_ids"], is_deleted=False)
            .values_list("pk", flat=True)
        )
        with transaction.atomic():
            moved = Lead.objects.filter(pk__in=ids).exclude(campaign=campaign).update(campaign=campaign, updated_at=timezone.now())
            if moved:
                label = f"Moved to campaign {campaign.name}" if campaign else "Removed from its campaign"
                LeadActivity.objects.bulk_create([
                    LeadActivity(lead_id=pk, activity_type="other", description=label,
                                 performed_by=request.user,
                                 meta={"campaign_id": campaign.pk if campaign else None})
                    for pk in ids
                ])

        result = {"moved": moved, "assigned": 0}
        if campaign is not None and s.validated_data["share_unassigned"]:
            from apps.leads.services import distribution as dist

            members = list(Agent.objects.filter(lead_campaigns=campaign, is_active=True).order_by("pk"))
            unowned = list(
                Lead.objects.filter(pk__in=ids, assigned_to__isnull=True)
                .order_by("created_at", "id").values_list("pk", flat=True)
            )
            if not members:
                result["message"] = "The campaign has no active members, so nobody was given the leads."
            elif unowned:
                shared = dist.distribute(unowned, members, actor=request.user)
                result["assigned"] = shared["distributed"]
                result["per_agent"] = shared["per_agent"]
        return Response(result, status=status.HTTP_200_OK)
