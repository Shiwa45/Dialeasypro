"""
TeleCRM Backend — apps/communications/views.py

DRF API views for all communication channels.

WhatsAppTemplateListView     GET/POST  /api/v1/comms/whatsapp/templates/
WhatsAppMessageListView      GET       /api/v1/comms/whatsapp/messages/?lead={id}
SendWhatsAppView             POST      /api/v1/comms/whatsapp/send/
SendSMSView                  POST      /api/v1/comms/sms/send/
BulkCampaignListCreateView   GET/POST  /api/v1/comms/campaigns/
BulkCampaignDetailView       GET       /api/v1/comms/campaigns/{id}/
BulkCampaignLaunchView       POST      /api/v1/comms/campaigns/{id}/launch/
BulkCampaignPauseView        POST      /api/v1/comms/campaigns/{id}/pause/
WhatsAppWebhookView          POST      /api/v1/comms/webhook/whatsapp/{provider}/
WhatsAppVerifyTokenView      POST      /api/v1/comms/whatsapp/webhook-token/
WhatsAppConversationListView GET       /api/v1/comms/whatsapp/conversations/?lead={id}
"""
import logging

from django.db import connection, transaction
from rest_framework import generics, status
from rest_framework.exceptions import ValidationError
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.authentication.permissions import (
    IsNotReadOnly,
    HasFeatureAccess, IsActiveAgent, IsAuthenticatedAgent, IsManagerOrAdmin,
    IsTenantAdmin, feature_required, require_channel_feature,
)
from apps.communications.models import (
    BulkCampaign, WhatsAppConfig, WhatsAppConversation, WhatsAppMessage,
    WhatsAppTemplate,
)
from apps.communications.serializers import (
    BulkCampaignCreateSerializer, BulkCampaignSerializer,
    SendSMSSerializer, SendWhatsAppSerializer,
    WhatsAppConfigSerializer, WhatsAppConversationSerializer,
    WhatsAppMessageSerializer, WhatsAppTemplateSerializer,
)
from apps.core.constants import AgentRole, FeatureKey
from apps.core.pagination import StandardResultsSetPagination

# The Outreach screens (WhatsApp Inbox, Bulk Campaigns, …): in the plan on
# Business and up, an add-on on Starter and Growth. Sending to one lead from
# its page is not behind this.
OutreachRequired = feature_required(FeatureKey.OUTREACH)
from apps.superadmin.models import AuditLog
from apps.core.constants import AuditAction

logger = logging.getLogger(__name__)


class WhatsAppTemplateListView(generics.ListCreateAPIView):
    """
    GET  /api/v1/comms/whatsapp/templates/  → List approved templates
    POST /api/v1/comms/whatsapp/templates/  → Create new template (admin)
    """

    serializer_class = WhatsAppTemplateSerializer
    pagination_class = None  # Templates are a small, finite list; return plain array

    def get_permissions(self):
        if self.request.method == "POST":
            return [IsTenantAdmin()]
        return [IsAuthenticatedAgent()]

    def get_queryset(self):
        from django.db.models import Q

        qs = WhatsAppTemplate.objects.filter(is_active=True).select_related("account")
        if self.request.query_params.get("approved_only"):
            qs = qs.filter(status="approved")
        # ?account=<id>: templates that number can send — its own and the
        # shared ones.
        if account := self.request.query_params.get("account"):
            sender = WhatsAppConfig.objects.filter(pk=account).first() if str(account).isdigit() else None
            if sender is not None:
                # Its own templates, those of other numbers in the same
                # WhatsApp Business Account, and the shared ones.
                qs = qs.filter(Q(account__in=sender.same_business_account()) | Q(account__isnull=True))
        return qs.order_by("name")

    def perform_create(self, serializer):
        # Saved and sent to Meta together: if Meta refuses it (a name it
        # won't take, wording it rejects outright), nothing is kept, and the
        # admin sees Meta's own reason against the form.
        from apps.communications.meta_templates import TemplateSyncError, submit

        with transaction.atomic():
            template = serializer.save()
            if getattr(serializer, "submit_requested", False):
                try:
                    submit(template)
                except TemplateSyncError as exc:
                    raise ValidationError({"meta": [str(exc)]}) from exc


class WhatsAppTemplateDetailView(generics.RetrieveUpdateDestroyAPIView):
    """
    GET/PATCH/DELETE /api/v1/comms/whatsapp/templates/{id}/

    Templates could be created and never touched again. In particular nothing
    could mark one APPROVED, and a bulk campaign only accepts approved
    templates — so every template a tenant wrote sat at "pending" forever and
    the campaign form's template list was permanently empty.

    Approval happens in Meta's Business Manager or the provider's console, not
    here; this is where an admin records the answer they were given.

    DELETE deactivates rather than removes: campaigns and sent messages point
    at the template, and deleting one would take the record of what was sent
    with it.
    """

    serializer_class = WhatsAppTemplateSerializer

    def get_permissions(self):
        if self.request.method in ("PATCH", "PUT", "DELETE"):
            return [IsTenantAdmin()]
        return [IsAuthenticatedAgent()]

    def get_queryset(self):
        return WhatsAppTemplate.objects.all()

    def perform_update(self, serializer):
        # Wording changes go to Meta when asked (Meta allows editing approved,
        # rejected or paused templates; an approved one once a day). A change
        # only to the variable mapping or status stays in the CRM.
        from apps.communications.meta_templates import TemplateSyncError, submit

        with transaction.atomic():
            template = serializer.save()
            if getattr(serializer, "submit_requested", False):
                try:
                    submit(template)
                except TemplateSyncError as exc:
                    raise ValidationError({"meta": [str(exc)]}) from exc

    def perform_destroy(self, instance):
        # ?delete_on_meta=true also deletes it from the WhatsApp Business
        # Account (every language of that name, as Meta does).
        if self.request.query_params.get("delete_on_meta") == "true" and instance.meta_template_id:
            from apps.communications.meta_templates import TemplateSyncError, delete_on_meta

            try:
                delete_on_meta(instance)
            except TemplateSyncError as exc:
                raise ValidationError({"meta": [str(exc)]}) from exc
            instance.meta_status = "DELETED"
            instance.status = "disabled"
        instance.is_active = False
        instance.save(update_fields=["is_active", "meta_status", "status"])


class WhatsAppTemplateSyncView(APIView):
    """
    POST /api/v1/comms/whatsapp/templates/sync/   {"account": <id>?}

    Pull templates from Meta (WhatsApp Manager) for one number's WhatsApp
    Business Account, or every Meta Cloud number when none is named.
    """

    permission_classes = [IsTenantAdmin]

    def post(self, request):
        from apps.communications.meta_templates import TemplateSyncError, pull, pull_all

        account_id = request.data.get("account")
        if account_id:
            account = WhatsAppConfig.objects.filter(pk=account_id).first()
            if account is None:
                return Response({"error": "not_found", "message": "WhatsApp number not found."},
                                status=status.HTTP_404_NOT_FOUND)
            try:
                result = {**pull(account), "accounts": 1, "errors": []}
            except TemplateSyncError as exc:
                return Response({"error": "sync_failed", "message": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        else:
            result = pull_all()
            if result["accounts"] == 0 and not result["errors"]:
                return Response(
                    {"error": "no_meta_numbers",
                     "message": "No WhatsApp number is connected with the Meta Cloud API (with a WhatsApp "
                                "Business Account ID and access token), so there is nothing to sync."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        return Response(result)


class WhatsAppTemplateSubmitView(APIView):
    """POST /api/v1/comms/whatsapp/templates/<id>/submit/ — send it to Meta for review (or the edit)."""

    permission_classes = [IsTenantAdmin]

    def post(self, request, pk):
        from apps.communications.meta_templates import TemplateSyncError, submit

        template = WhatsAppTemplate.objects.select_related("account").filter(pk=pk, is_active=True).first()
        if template is None:
            return Response({"error": "not_found", "message": "Template not found."}, status=status.HTTP_404_NOT_FOUND)
        try:
            submit(template)
        except TemplateSyncError as exc:
            return Response({"error": "meta_refused", "message": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(WhatsAppTemplateSerializer(template, context={"request": request}).data)


class TemplateMediaUploadView(APIView):
    """
    POST /api/v1/comms/template-media/   (multipart: file)
    Upload an image for a template header (or one-click image message) to
    Cloudinary and return its URL. Tenant-admin only.
    """

    permission_classes = [IsTenantAdmin]
    parser_classes = [MultiPartParser, FormParser]

    MAX_BYTES = 10 * 1024 * 1024  # 10 MB
    ALLOWED_EXT = {"jpg", "jpeg", "png", "gif", "webp"}

    def post(self, request):
        upload = request.FILES.get("file")
        if not upload:
            return Response(
                {"error": "file_required", "message": "No image provided."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if upload.size > self.MAX_BYTES:
            return Response(
                {"error": "file_too_large", "message": "Image exceeds 10 MB."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        ext = (upload.name.rsplit(".", 1)[-1] if "." in upload.name else "").lower()
        if ext and ext not in self.ALLOWED_EXT:
            return Response(
                {"error": "invalid_format", "message": f"Unsupported image type: .{ext}"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        from apps.core.cloudinary_utils import upload_image
        result = upload_image(upload, tenant_schema=connection.schema_name)
        if not result:
            return Response(
                {"error": "upload_failed", "message": "Image storage is not configured or upload failed."},
                status=status.HTTP_502_BAD_GATEWAY,
            )
        return Response(
            {"url": result["url"], "public_id": result["public_id"]},
            status=status.HTTP_201_CREATED,
        )


class WhatsAppMessageListView(generics.ListAPIView):
    """
    GET /api/v1/comms/whatsapp/messages/?lead={id}
    WhatsApp conversation thread for a lead.
    """

    permission_classes = [IsAuthenticatedAgent]
    serializer_class = WhatsAppMessageSerializer
    pagination_class = StandardResultsSetPagination

    def get_queryset(self):
        # Only threads on leads this person may see. `?lead=` was not checked
        # at all, and with no `lead` the endpoint returned every WhatsApp
        # message in the tenant.
        from apps.leads.views import leads_visible_to

        qs = WhatsAppMessage.objects.select_related("sent_by", "template").filter(
            lead__in=leads_visible_to(self.request.user)
        )
        if lead_id := self.request.query_params.get("lead"):
            qs = qs.filter(lead_id=lead_id)
        return qs.order_by("created_at")


class SendWhatsAppView(APIView):
    """
    POST /api/v1/comms/whatsapp/send/
    Send a single WhatsApp message to a lead.
    Queues as Celery task for reliable delivery.
    Plan-gated on ONE_CLICK_WHATSAPP.
    """

    permission_classes = [IsAuthenticatedAgent, HasFeatureAccess, IsNotReadOnly]
    required_feature = FeatureKey.ONE_CLICK_WHATSAPP

    def post(self, request):
        serializer = SendWhatsAppSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        from apps.communications.tasks import send_single_whatsapp
        from apps.leads.models import Lead

        lead_id = serializer.validated_data["lead_id"]
        # Only a lead this agent may see; the lookup was unscoped.
        from apps.leads.views import leads_visible_to

        lead = leads_visible_to(request.user).filter(pk=lead_id).first()
        if lead is None:
            return Response({"error": "lead_not_found"}, status=404)

        # Only a template the provider will accept. The app offered pending,
        # rejected and switched-off ones too; the send then failed at the
        # provider with nothing but "Send failed" on the phone.
        template_id = serializer.validated_data.get("template_id")
        if template_id is not None:
            from apps.communications.models import WhatsAppTemplate

            template = WhatsAppTemplate.objects.filter(pk=template_id).first()
            if template is None or not template.is_active or template.status != "approved":
                return Response(
                    {"error": "template_not_usable",
                     "message": "That template is not an active, approved template."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            # A media header with no file, a header variable or a button that
            # needs a value: Meta refuses every send of it, so say why now.
            from apps.communications.whatsapp_ready import template_send_problem

            if problem := template_send_problem(template):
                return Response({"error": "template_not_usable", "message": problem},
                                status=status.HTTP_400_BAD_REQUEST)

        from apps.communications.whatsapp_accounts import resolve_sender
        from apps.communications.whatsapp_ready import (
            NOT_CONNECTED, mock_allowed, unmapped_placeholders, whatsapp_connected,
        )

        account_id = serializer.validated_data.get("account_id")
        sender = resolve_sender(
            account_id=account_id, template=template if template_id is not None else None, lead=lead,
            agent=request.user,
        )
        if sender.error:
            return Response(
                {"error": "sender_not_usable", "message": sender.error},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not whatsapp_connected(sender.account) and not mock_allowed():
            if account_id not in (None, "") and sender.account is not None:
                return Response(
                    {"error": "whatsapp_not_connected",
                     "message": f'"{sender.account.label}" isn\'t connected yet. '
                                "Send it a test message in Settings → WhatsApp, or pick another number."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            return Response(NOT_CONNECTED, status=status.HTTP_400_BAD_REQUEST)
        variables = serializer.validated_data.get("variables")
        if template_id and variables is None:
            missing = unmapped_placeholders(template)
            if missing:
                return Response(
                    {"error": "template_variables_unmapped",
                     "message": "Fill in " + ", ".join("{{%d}}" % n for n in missing)
                                + " — or map them to lead fields on the template."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        elif template_id:
            # Values typed by the agent win; one left blank falls back to the
            # template's mapping. A template nobody mapped (one synced from
            # Meta, say) can then still be sent by filling its variables in.
            from apps.communications.whatsapp_ready import placeholder_numbers, template_values

            numbers = placeholder_numbers(template.body_text)
            mapped = template_values(template, lead)
            merged = []
            for i in range(1, (max(numbers) if numbers else 0) + 1):
                typed = (variables[i - 1] if i - 1 < len(variables) else "").strip()
                merged.append(typed or (mapped[i - 1] if i - 1 < len(mapped) else ""))
            blank = [n for n in numbers if not merged[n - 1].strip()]
            if blank:
                return Response(
                    {"error": "template_variables_missing",
                     "message": "Fill in " + ", ".join("{{%d}}" % n for n in blank) + "."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            variables = merged

        # Sent now, not queued: the person pressing Send sees what WhatsApp
        # said. Queued, a refusal (template not found in Meta, no payment
        # method, a variable missing) was retried in the background and then
        # dropped — the screen said "sent" and the customer got nothing.
        from apps.communications.providers.whatsapp import WhatsAppTemporaryError
        from apps.communications.tasks import deliver_single_whatsapp

        resolved_account = sender.account.pk if sender.account is not None else None
        message_text = serializer.validated_data.get("message", "")
        try:
            msg = deliver_single_whatsapp(
                lead, message=message_text, template=template if template_id is not None else None,
                variables=variables, account_id=resolved_account, sent_by=request.user,
            )
        except WhatsAppTemporaryError:
            # WhatsApp did not answer: try again in the background.
            send_single_whatsapp.apply_async(
                kwargs={
                    "schema_name": connection.schema_name,
                    "lead_id": lead_id,
                    "message": message_text,
                    "template_id": template_id,
                    "sent_by_id": request.user.pk,
                    "variables": variables,
                    "account_id": resolved_account,
                },
                queue="notifications",
            )
            return Response({
                "message": "WhatsApp is slow to answer — the message will be sent shortly.",
                "status": "queued", "lead": lead.name,
            }, status=status.HTTP_202_ACCEPTED)

        if msg.status == "failed":
            return Response(
                {"error": "send_failed", "message": msg.error_message, "message_id": str(msg.pk)},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response({
            "message": "WhatsApp message sent.", "status": "sent", "lead": lead.name,
            "message_id": str(msg.pk),
            "sent_from": sender.account.sender_label if sender.account is not None else None,
        })


class LogNativeWhatsAppView(APIView):
    """
    POST /api/v1/comms/whatsapp/log-native/  {"lead_id", "message"}

    The app opened the phone's own WhatsApp for this lead. That left no
    trace in the CRM, so a manager could not see the contact happened. The
    app cannot know whether the agent then pressed Send inside WhatsApp, so
    this records exactly what is known: WhatsApp was opened, with this text.
    """

    permission_classes = [IsAuthenticatedAgent, IsNotReadOnly]

    def post(self, request):
        from apps.leads.models import LeadActivity
        from apps.leads.views import leads_visible_to

        try:
            lead_id = int(request.data.get("lead_id"))
        except (TypeError, ValueError):
            return Response({"error": "lead_id_required"}, status=400)
        lead = leads_visible_to(request.user).filter(pk=lead_id).first()
        if lead is None:
            return Response({"error": "lead_not_found"}, status=404)

        message = (request.data.get("message") or "").strip()
        LeadActivity.objects.create(
            lead=lead,
            activity_type="whatsapp",
            performed_by=request.user,
            description=(
                f"WhatsApp opened from the app: {message[:200]}" if message
                else "WhatsApp opened from the app"
            ),
        )
        lead.log_contact(contact_type="whatsapp")
        return Response({"logged": True}, status=201)


class SendSMSView(APIView):
    """POST /api/v1/comms/sms/send/ — Send a single SMS. Gated on ONE_CLICK_SMS."""

    permission_classes = [IsAuthenticatedAgent, HasFeatureAccess, IsNotReadOnly]
    required_feature = FeatureKey.ONE_CLICK_SMS

    def post(self, request):
        serializer = SendSMSSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        from apps.communications.tasks import send_single_sms
        from apps.leads.models import Lead

        lead_id = serializer.validated_data["lead_id"]
        # Only a lead this agent may see; the lookup was unscoped.
        from apps.leads.views import leads_visible_to

        lead = leads_visible_to(request.user).filter(pk=lead_id).first()
        if lead is None:
            return Response({"error": "lead_not_found"}, status=404)

        if lead.is_dnd:
            return Response(
                {"error": "dnd_blocked", "message": "This number is DND-registered."},
                status=status.HTTP_422_UNPROCESSABLE_ENTITY,
            )

        send_single_sms.apply_async(
            kwargs={
                "schema_name": connection.schema_name,
                "lead_id": lead_id,
                "message": serializer.validated_data["message"],
                "sender_id": serializer.validated_data.get("sender_id", ""),
                "sent_by_id": request.user.pk,
            },
            queue="notifications",
        )

        return Response({"message": "SMS queued.", "lead": lead.name})


class BulkCampaignListCreateView(generics.ListCreateAPIView):
    """
    GET  /api/v1/comms/campaigns/  → List campaigns
    POST /api/v1/comms/campaigns/  → Create draft campaign
    """

    permission_classes = [IsManagerOrAdmin, OutreachRequired]
    pagination_class = StandardResultsSetPagination

    def get_serializer_class(self):
        return BulkCampaignCreateSerializer if self.request.method == "POST" else BulkCampaignSerializer

    def get_queryset(self):
        qs = BulkCampaign.objects.select_related("created_by", "template").order_by("-created_at")
        if channel := self.request.query_params.get("channel"):
            qs = qs.filter(channel=channel)
        if status_filter := self.request.query_params.get("status"):
            qs = qs.filter(status=status_filter)
        return qs

    def create(self, request, *args, **kwargs):
        """
        Create, then answer with the full campaign.

        BulkCampaignCreateSerializer lists only the writable fields, so the
        201 came back without an id, a status or a recipient estimate — the
        client was handed a copy of what it had just sent. Nothing could link
        to the new campaign or tell whether it had become a draft or a
        scheduled send without refetching the whole list.
        """
        write = self.get_serializer(data=request.data)
        write.is_valid(raise_exception=True)
        campaign = self.perform_create(write)
        headers = self.get_success_headers(write.data)
        return Response(
            BulkCampaignSerializer(campaign).data,
            status=status.HTTP_201_CREATED,
            headers=headers,
        )

    def perform_create(self, serializer):
        # The required feature depends on the campaign's channel, so it can't
        # be a static required_feature on the view.
        require_channel_feature(
            self.request, serializer.validated_data.get("channel"), bulk=True
        )
        campaign = serializer.save(created_by=self.request.user)
        # Estimate recipient count
        from apps.communications.tasks import _resolve_campaign_audience
        audience = _resolve_campaign_audience(campaign)
        campaign.estimated_recipients = len(audience)
        campaign.save(update_fields=["estimated_recipients"])

        AuditLog.log(
            action=AuditAction.CREATE,
            actor_type="agent",
            actor_id=self.request.user.pk,
            actor_email=self.request.user.email,
            entity_type="BulkCampaign",
            entity_id=campaign.id,
            entity_repr=campaign.name,
            request=self.request,
        )
        return campaign


#: Leads checked for empty template values in a preview; enough to be
#: representative without making the form wait on a huge audience.
PREVIEW_CHECK_LIMIT = 3000


def template_check(template, leads, fallbacks=None) -> dict:
    """
    How this template will read for these leads, before a campaign is made:
    the message as the first lead gets it, and per {{N}} how many leads have
    nothing for it (and would fail) once the "if empty" values are applied.
    """
    from apps.communications.whatsapp_ready import (
        clean_fallbacks, clean_param, field_label, lead_value, placeholder_numbers,
        send_values, template_send_problem,
    )

    fallbacks = clean_fallbacks(fallbacks)
    mapping = template.variable_mapping or {}
    checked = leads[:PREVIEW_CHECK_LIMIT]
    variables = []
    for n in placeholder_numbers(template.body_text):
        field = str(mapping.get(str(n), "") or "")
        variables.append({"number": n, "field": field, "label": field_label(field) if field else "",
                          "fallback": fallbacks.get(str(n), ""), "empty": 0})
    will_fail, sample = 0, None
    for lead in checked:
        failing = False
        for v in variables:
            if not clean_param(lead_value(lead, v["field"])):
                v["empty"] += 1
                failing = failing or not v["fallback"]
        if failing:
            will_fail += 1
        elif sample is None:
            sample = {"lead_id": lead.pk, "lead_name": lead.name,
                      "text": template.render_with(send_values(template, lead, fallbacks))}
    return {
        "template_problem": template_send_problem(template),
        "variables": variables,
        "checked": len(checked),
        "will_fail": will_fail,
        "sample": sample,
    }


class CampaignAudiencePreviewView(APIView):
    """
    POST /api/v1/comms/campaigns/preview-audience/
    Body: {"audience_filters": {...}}  →  {"count": 412}

    How many leads a set of filters actually reaches, before a campaign is
    created. The form had no way to ask: an admin picked filters, saved the
    campaign, and only then found out whether it was addressing 4 people or
    4,000 — with a launch button next to the answer.

    Deliberately runs the same _resolve_campaign_audience the send uses, so
    the number shown and the number messaged cannot drift apart.
    """

    # Manager/admin only, like campaigns themselves. Any agent could call
    # this and count every lead in the tenant, past their own visibility.
    permission_classes = [IsManagerOrAdmin, OutreachRequired]

    def post(self, request):
        filters = request.data.get("audience_filters") or {}
        if not isinstance(filters, dict):
            return Response(
                {"error": "invalid_filters", "message": "audience_filters must be an object."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        from apps.communications.tasks import _resolve_campaign_audience

        # A stand-in campaign: the resolver only reads audience_filters, and
        # this must not create a row just to count.
        preview = BulkCampaign(audience_filters=filters)
        audience = _resolve_campaign_audience(preview)

        # DND leads are skipped at send time, so they are not "will be sent to".
        dnd = sum(1 for lead in audience if lead.is_dnd)
        with_phone = sum(1 for lead in audience if (lead.phone or "").strip() and not lead.is_dnd)
        with_email = sum(1 for lead in audience if (lead.email or "").strip())

        body = {
            "count": len(audience),
            "dnd": dnd,
            # Channel matters: an audience of 400 leads with 12 email
            # addresses is not a 400-recipient email campaign.
            "with_phone": with_phone,
            "with_email": with_email,
        }
        template_id = request.data.get("template")
        if template_id:
            template = WhatsAppTemplate.objects.filter(pk=template_id).first()
            if template is not None:
                sendable = [lead for lead in audience if (lead.phone or "").strip() and not lead.is_dnd]
                body.update(template_check(template, sendable, request.data.get("variable_fallbacks")))
        return Response(body)


class BulkCampaignDetailView(generics.RetrieveAPIView):
    """GET /api/v1/comms/campaigns/{id}/ — Campaign detail with live stats."""

    permission_classes = [IsManagerOrAdmin, OutreachRequired]
    serializer_class = BulkCampaignSerializer

    def get_queryset(self):
        return BulkCampaign.objects.all()


class CampaignRecipientListView(APIView):
    """
    GET /api/v1/comms/campaigns/{id}/recipients/?status=failed&page=1

    Who a campaign went to and what happened to each message. A finished
    campaign was a card with a count and nothing behind it — no way to see
    which customers failed, or why.
    """

    permission_classes = [IsManagerOrAdmin, OutreachRequired]

    def get(self, request, pk):
        from apps.communications.models import CampaignRecipient

        campaign = BulkCampaign.objects.filter(pk=pk).first()
        if campaign is None:
            return Response({"error": "not_found"}, status=404)
        qs = (
            CampaignRecipient.objects.filter(campaign=campaign)
            .select_related("lead").order_by("status", "lead__name")
        )
        if status_param := request.query_params.get("status"):
            qs = qs.filter(status=status_param)
        paginator = StandardResultsSetPagination()
        page = paginator.paginate_queryset(qs, request, view=self)
        rows = [
            {
                "id": r.pk,
                "lead_id": r.lead_id,
                "lead_name": r.lead.name if r.lead_id else "",
                "phone": r.phone,
                "status": r.status,
                "error_message": r.error_message,
                "sent_at": r.sent_at,
            }
            for r in page
        ]
        return paginator.get_paginated_response(rows)


LAUNCHABLE_STATUSES = ("draft", "scheduled", "paused")


class BulkCampaignLaunchView(APIView):
    """
    POST /api/v1/comms/campaigns/{id}/launch/ — Start sending a campaign.
    Gated per channel (bulk_whatsapp / bulk_email / bulk_sms). Re-checked here
    and not only at creation, since a plan can lapse between the two.
    """

    permission_classes = [IsManagerOrAdmin, OutreachRequired]

    def post(self, request, pk):
        try:
            campaign = BulkCampaign.objects.get(pk=pk, status__in=LAUNCHABLE_STATUSES)
        except BulkCampaign.DoesNotExist:
            return Response({"error": "campaign_not_found_or_not_launchable"}, status=404)

        require_channel_feature(request, campaign.channel, bulk=True)

        # The template was checked when the campaign was created, but it can
        # be switched off or its approval withdrawn since — and then every
        # message fails at the provider, long after the admin has left.
        template = campaign.template
        if campaign.channel == "whatsapp" and template is not None:
            if not template.is_active or template.status != "approved":
                return Response(
                    {"error": "template_not_usable",
                     "message": f'"{template.name}" is no longer an active, approved template. '
                                "Pick another before launching."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        if campaign.channel == "whatsapp":
            # Not connected → the mock provider would mark the whole audience
            # "sent" with nothing delivered. Unmapped {{N}} → customers get the
            # literal placeholder. Both refused here, before anything queues.
            from apps.communications.tasks import whatsapp_launch_problem
            from apps.communications.whatsapp_ready import NOT_CONNECTED

            problem = whatsapp_launch_problem(campaign)
            if problem:
                code = "whatsapp_not_connected" if problem == NOT_CONNECTED["message"] else "campaign_not_ready"
                return Response({"error": code, "message": problem}, status=status.HTTP_400_BAD_REQUEST)

        from apps.communications import tasks as comm_tasks

        CAMPAIGN_TASK_MAP = {
            "whatsapp": comm_tasks.send_bulk_whatsapp_campaign,
            "email": comm_tasks.send_bulk_email_campaign,
            "sms": comm_tasks.send_bulk_sms_campaign,
        }
        task_fn = CAMPAIGN_TASK_MAP.get(campaign.channel)
        if not task_fn:
            return Response({"error": "unsupported_channel"}, status=400)

        # Claim it before dispatching, conditionally — the same way the
        # scheduler does. This used to dispatch first and mark it running
        # after, so a double click, or a click as the scheduler picked up a
        # scheduled campaign, sent the whole audience twice. Whoever wins this
        # UPDATE owns the launch.
        previous_status = campaign.status
        claimed = BulkCampaign.objects.filter(
            pk=campaign.pk, status__in=LAUNCHABLE_STATUSES
        ).update(status="running")
        if not claimed:
            return Response(
                {"error": "campaign_already_launched",
                 "message": "This campaign is already running."},
                status=status.HTTP_409_CONFLICT,
            )

        try:
            result = task_fn.apply_async(
                args=[connection.schema_name, str(campaign.id)],
                queue="bulk_ops",
            )
        except Exception:
            # Nothing was queued — give the campaign back so it can be retried.
            BulkCampaign.objects.filter(pk=campaign.pk, status="running").update(
                status=previous_status
            )
            raise
        campaign.celery_task_id = result.id
        campaign.status = "running"
        campaign.save(update_fields=["celery_task_id"])

        AuditLog.log(
            action=AuditAction.BULK_ACTION,
            actor_type="agent",
            actor_id=request.user.pk,
            actor_email=request.user.email,
            entity_type="BulkCampaign",
            entity_id=campaign.id,
            entity_repr=f"Launched: {campaign.name}",
            request=request,
        )

        return Response({"message": f"Campaign '{campaign.name}' launched.", "id": str(campaign.id)})


class BulkCampaignPauseView(APIView):
    """POST /api/v1/comms/campaigns/{id}/pause/ — Pause a running campaign."""

    permission_classes = [IsManagerOrAdmin, OutreachRequired]

    def post(self, request, pk):
        try:
            campaign = BulkCampaign.objects.get(pk=pk, status="running")
        except BulkCampaign.DoesNotExist:
            return Response({"error": "campaign_not_running"}, status=400)

        # Revoke the celery task if it's still running
        if campaign.celery_task_id:
            from config.celery import app as celery_app
            celery_app.control.revoke(campaign.celery_task_id, terminate=True)

        campaign.status = "paused"
        campaign.save(update_fields=["status"])
        return Response({"message": "Campaign paused."})


def _require_whatsapp_feature(request):
    """403→402 upsell unless the plan has any WhatsApp channel feature."""
    has = getattr(request, "has_feature", lambda k: False)
    if has(FeatureKey.ONE_CLICK_WHATSAPP) or has(FeatureKey.BULK_WHATSAPP):
        return
    from apps.core.exceptions import FeatureNotEnabledException
    raise FeatureNotEnabledException(feature_key=FeatureKey.BULK_WHATSAPP)


def _audit_account(request, config, description):
    AuditLog.log(
        action=AuditAction.UPDATE,
        actor_type="agent",
        actor_id=request.user.pk,
        actor_email=request.user.email,
        tenant_schema=connection.schema_name,
        entity_type="WhatsAppConfig",
        entity_id=config.pk,
        entity_repr=config.label,
        description=description,
        request=request,
        is_sensitive=True,
    )


def _account_or_404(pk):
    from django.http import Http404

    config = WhatsAppConfig.objects.filter(pk=pk).first()
    if config is None:
        raise Http404("WhatsApp account not found.")
    return config


def _test_account(request, config):
    """
    Send a real one-off message through this account's saved credentials. On
    success the account is marked active (sends start flowing); on failure the
    provider's own error is stored and returned, and it stays inactive.
    """
    from django.utils import timezone

    from apps.communications.providers.whatsapp import (
        WhatsAppBlockedError, WhatsAppError, provider_class, verify_config,
    )

    phone = (request.data.get("phone") or "").strip()
    message = (request.data.get("message") or "TeleCRM WhatsApp test message.").strip()
    if not phone:
        return Response(
            {"error": "phone_required", "message": "Provide a phone number to test with."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    ok, detail = verify_config(config)
    if not ok:
        config.is_active = False
        config.last_error = detail
        config.save(update_fields=["is_active", "last_error", "updated_at"])
        return Response(
            {"ok": False, "error": "invalid_credentials", "message": detail},
            status=status.HTTP_400_BAD_REQUEST,
        )

    provider = provider_class(config.provider)(dict(config.credentials or {}))
    try:
        msg_id = provider.send_text(phone=phone, message=message)
    except WhatsAppBlockedError as exc:
        # The number, not the account: leave the account as it was.
        return Response({"ok": False, "error": "blocked", "message": str(exc)},
                        status=status.HTTP_400_BAD_REQUEST)
    except WhatsAppError as exc:
        config.is_active = False
        config.last_error = str(exc)[:500]
        config.save(update_fields=["is_active", "last_error", "updated_at"])
        return Response(
            {"ok": False, "error": "send_failed", "message": str(exc)},
            status=status.HTTP_502_BAD_GATEWAY,
        )

    config.is_active = True
    config.last_error = ""
    config.last_verified_at = timezone.now()
    config.save(update_fields=["is_active", "last_error", "last_verified_at", "updated_at"])
    return Response({"ok": True, "provider_message_id": msg_id, "sent_to": phone})


def _rotate_verify_token(request, config):
    """
    Mint a fresh webhook verify token and return it EXACTLY ONCE.

    The token is what proves a caller is Meta during the webhook handshake, so
    it is a secret: WhatsAppConfigSerializer masks it like any other, and the
    only way to read one is to create it here and paste it straight into the
    Meta app. Rotating invalidates the old one, which will break verification
    until Meta's webhook configuration is updated with the new value — that is
    the intended trade and the response says so.
    """
    import secrets

    token = secrets.token_urlsafe(32)
    credentials = dict(config.credentials or {})
    rotated = bool(credentials.get("verify_token"))
    credentials["verify_token"] = token
    config.credentials = credentials
    config.save(update_fields=["credentials", "updated_at"])

    _audit_account(request, config, f"Rotated the Meta WhatsApp webhook verify token ({config.label})")
    logger.info(
        "[Meta CTWA] Verify token rotated | schema=%s account=%s by=%s",
        connection.schema_name, config.pk, request.user.pk,
    )
    return Response({
        "verify_token": token,
        "rotated": rotated,
        "message": (
            "Copy this now — it is not shown again. Paste it into the Meta "
            "app's WhatsApp webhook configuration as the Verify Token, then "
            "click Verify and Save."
        ),
    })


class WhatsAppConfigView(APIView):
    """
    GET/PUT /api/v1/comms/whatsapp/config/

    The tenant's DEFAULT WhatsApp account — kept for the screens and app
    versions written when a tenant had one connection. The full list lives at
    /comms/whatsapp/accounts/. Admin-only, and only useful to a tenant whose
    plan includes a WhatsApp feature. Credentials are write-only; the
    response never contains a secret's value.
    """

    permission_classes = [IsAuthenticatedAgent, IsTenantAdmin]

    def get(self, request):
        _require_whatsapp_feature(request)
        config = WhatsAppConfig.get_solo()
        return Response(WhatsAppConfigSerializer(config, context={"request": request}).data)

    def put(self, request):
        _require_whatsapp_feature(request)
        config = WhatsAppConfig.get_solo()
        serializer = WhatsAppConfigSerializer(config, data=request.data, partial=True, context={"request": request})
        serializer.is_valid(raise_exception=True)
        serializer.save()
        _audit_account(request, config, f"Updated WhatsApp provider to {config.provider}")
        return Response(WhatsAppConfigSerializer(config, context={"request": request}).data)


class WhatsAppConfigTestView(APIView):
    """POST /api/v1/comms/whatsapp/config/test/ — test-send from the default account."""

    permission_classes = [IsAuthenticatedAgent, IsTenantAdmin]

    def post(self, request):
        return _test_account(request, WhatsAppConfig.get_solo())


class WhatsAppAccountListView(APIView):
    """
    GET  /api/v1/comms/whatsapp/accounts/  → every connected WhatsApp number
    POST /api/v1/comms/whatsapp/accounts/  → connect another one

    A second number needs the multi-account plan feature
    (WHATSAPP_MULTI_PROVIDER). Admin-only.
    """

    permission_classes = [IsAuthenticatedAgent, IsTenantAdmin]

    def get(self, request):
        _require_whatsapp_feature(request)
        from apps.communications.whatsapp_accounts import can_add_account

        accounts = WhatsAppConfig.objects.order_by("-is_default", "label", "pk")
        return Response({
            "results": WhatsAppConfigSerializer(accounts, many=True, context={"request": request}).data,
            "can_add": can_add_account(request),
        })

    def post(self, request):
        _require_whatsapp_feature(request)
        from apps.communications.whatsapp_accounts import can_add_account

        if not can_add_account(request):
            from apps.core.exceptions import FeatureNotEnabledException

            raise FeatureNotEnabledException(feature_key=FeatureKey.WHATSAPP_MULTI_PROVIDER)
        if not (request.data.get("label") or "").strip():
            return Response(
                {"error": "validation_error", "message": "Validation failed.",
                 "detail": {"label": ["Give this number a name, e.g. Sales or Support."]}},
                status=status.HTTP_400_BAD_REQUEST,
            )
        data = dict(request.data)
        config = WhatsAppConfig()
        source_id = data.pop("copy_credentials_from", None)
        if source_id not in (None, ""):
            # Another number in a WhatsApp Business Account that is already
            # connected: the token, app secret and webhook settings are the
            # account's, so only the new number's id has to be entered.
            source = WhatsAppConfig.objects.filter(pk=source_id).first()
            if source is None or source.provider != "meta_cloud":
                return Response(
                    {"error": "invalid_source",
                     "message": "Pick a connected Meta Cloud API number to copy the account details from."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            pnid = str((data.get("credentials") or {}).get("phone_number_id") or "").strip()
            if not pnid:
                return Response(
                    {"error": "validation_error", "message": "Validation failed.",
                     "detail": {"phone_number_id": ["Pick or enter the new number's Phone number ID."]}},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            shared = {k: v for k, v in (source.credentials or {}).items()
                      if k in SAME_ACCOUNT_CREDENTIALS and v}
            data["credentials"] = {**shared, "phone_number_id": pnid}
            # A number in ANOTHER WhatsApp Business Account whose token is the
            # same (one system user given both accounts): reuse the token and
            # app secret, but keep the new account's id.
            other_waba = str((request.data.get("credentials") or {}).get("business_account_id") or "").strip()
            if other_waba:
                data["credentials"]["business_account_id"] = other_waba
            data["provider"] = "meta_cloud"
            for field in SAME_ACCOUNT_SETTINGS:
                data.setdefault(field, getattr(source, f"{field}_id" if field == "inbound_assign_to" else field))
        serializer = WhatsAppConfigSerializer(config, data=data, partial=True, context={"request": request})
        serializer.is_valid(raise_exception=True)
        serializer.save()
        _audit_account(request, config, f"Connected WhatsApp number {config.label} ({config.provider})")
        return Response(
            WhatsAppConfigSerializer(config, context={"request": request}).data,
            status=status.HTTP_201_CREATED,
        )


#: Credentials that belong to the WhatsApp Business Account / Meta app rather
#: than to one number — copied when another number of the same account is added.
SAME_ACCOUNT_CREDENTIALS = (
    "access_token", "business_account_id", "app_secret", "verify_token", "ads_access_token",
)
#: Inbound settings copied the same way: the numbers share one webhook.
SAME_ACCOUNT_SETTINGS = (
    "default_language", "graph_api_version", "inbound_enabled", "create_leads_from_inbound",
    "ctwa_leads_only", "reopen_lead_on_inbound", "inbound_assign_to",
)


class WhatsAppAccountMetaNumbersView(APIView):
    """
    GET /api/v1/comms/whatsapp/accounts/{id}/meta-numbers/

    Every phone number in this number's Meta WhatsApp Business Account, read
    from Meta with the saved token — so adding a second number of the same
    account is a pick from a list, not a hunt for its Phone number ID.
    Each row says whether it is already connected here.
    """

    permission_classes = [IsAuthenticatedAgent, IsTenantAdmin]

    def get(self, request, pk):
        import requests
        from django.conf import settings

        _require_whatsapp_feature(request)
        config = _account_or_404(pk)
        creds = config.credentials or {}
        waba, token = config.business_account_id, creds.get("access_token")
        if config.provider != "meta_cloud" or not waba or not token:
            return Response(
                {"error": "not_meta_cloud",
                 "message": "This needs a Meta Cloud API number with its access token and "
                            "WhatsApp Business Account ID saved."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        version = config.graph_api_version or getattr(settings, "META_GRAPH_API_VERSION", "v25.0")

        def ask(fields):
            resp = requests.get(
                f"https://graph.facebook.com/{version}/{waba}/phone_numbers",
                params={"fields": fields},
                headers={"Authorization": f"Bearer {token}"},
                timeout=10,
            )
            return resp, (resp.json() if resp.content else {})

        try:
            resp, body = ask("id,display_phone_number,verified_name,quality_rating,code_verification_status,status")
            if "error" in body:
                # Some tokens may read the numbers but not every field of them
                # (Meta answers #200 / #100 for the whole call): ask for the basics.
                resp, body = ask("id,display_phone_number,verified_name")
        except (requests.RequestException, ValueError) as exc:
            logger.warning("[WA] Listing WABA numbers failed for account %s: %s", config.pk, exc)
            return Response({"error": "meta_unreachable", "message": "Could not reach Meta. Try again."},
                            status=status.HTTP_502_BAD_GATEWAY)
        if resp.status_code >= 400 or "error" in body:
            err = body.get("error") or {}
            message = err.get("message") or f"Meta answered {resp.status_code}."
            if err.get("code") in (10, 200, 100):
                message = (
                    "Meta won't list this account's numbers for the saved access token — it needs the "
                    "whatsapp_business_management permission on this WhatsApp Business Account "
                    f"(Meta said: {message})"
                )
            return Response({"error": "meta_error", "message": message}, status=status.HTTP_502_BAD_GATEWAY)

        connected = {
            a.phone_number_id: a.label for a in WhatsAppConfig.objects.exclude(phone_number_id="")
        }
        numbers = [
            {
                "phone_number_id": str(n.get("id") or ""),
                "display_phone": n.get("display_phone_number") or "",
                "verified_name": n.get("verified_name") or "",
                "quality_rating": n.get("quality_rating") or "",
                "status": n.get("status") or n.get("code_verification_status") or "",
                "connected_as": connected.get(str(n.get("id") or "")),
            }
            for n in body.get("data") or [] if n.get("id")
        ]
        return Response({"business_account_id": waba, "numbers": numbers})


class WhatsAppAccountDetailView(APIView):
    """GET/PATCH/DELETE /api/v1/comms/whatsapp/accounts/{id}/ — admin-only."""

    permission_classes = [IsAuthenticatedAgent, IsTenantAdmin]

    def get(self, request, pk):
        _require_whatsapp_feature(request)
        return Response(WhatsAppConfigSerializer(_account_or_404(pk), context={"request": request}).data)

    def patch(self, request, pk):
        _require_whatsapp_feature(request)
        config = _account_or_404(pk)
        serializer = WhatsAppConfigSerializer(config, data=request.data, partial=True, context={"request": request})
        serializer.is_valid(raise_exception=True)
        serializer.save()
        _audit_account(request, config, f"Updated WhatsApp number {config.label}")
        return Response(WhatsAppConfigSerializer(config, context={"request": request}).data)

    def delete(self, request, pk):
        """
        Disconnect a number. Its messages, templates and campaigns stay: they
        are history, and a message keeps its text even without a sender. A
        campaign still sending from it must be paused first.
        """
        _require_whatsapp_feature(request)
        config = _account_or_404(pk)
        if BulkCampaign.objects.filter(whatsapp_account=config, status__in=("running", "scheduled")).exists():
            return Response(
                {"error": "account_in_use",
                 "message": f"A running or scheduled campaign sends from {config.label}. Pause it first."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        label = config.label
        _audit_account(request, config, f"Disconnected WhatsApp number {label}")
        from apps.communications import embedded_signup

        embedded_signup.forget_route(config)
        config.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class WhatsAppAccountTestView(APIView):
    """POST /api/v1/comms/whatsapp/accounts/{id}/test/ {"phone": "+9198..."}"""

    permission_classes = [IsAuthenticatedAgent, IsTenantAdmin]

    def post(self, request, pk):
        return _test_account(request, _account_or_404(pk))


class WhatsAppAccountMakeDefaultView(APIView):
    """POST /api/v1/comms/whatsapp/accounts/{id}/make-default/"""

    permission_classes = [IsAuthenticatedAgent, IsTenantAdmin]

    def post(self, request, pk):
        config = _account_or_404(pk)
        config.is_default = True
        config.save()
        _audit_account(request, config, f"Made {config.label} the default WhatsApp number")
        return Response(WhatsAppConfigSerializer(config, context={"request": request}).data)


class WhatsAppAccountReceiveSetupView(APIView):
    """
    POST /api/v1/comms/whatsapp/accounts/{id}/receive-setup/  {"app_secret"?}

    Sets up the Meta webhook for this number so customer messages reach the
    CRM (see communications/meta_webhook_setup.py).
    """

    permission_classes = [IsAuthenticatedAgent, IsTenantAdmin]

    def post(self, request, pk):
        from apps.communications.meta_webhook_setup import WebhookSetupError, connect_receiving

        _require_whatsapp_feature(request)
        config = _account_or_404(pk)
        callback_url = request.build_absolute_uri("/api/v1/integrations/meta/whatsapp/")
        try:
            result = connect_receiving(config, callback_url, app_secret=str(request.data.get("app_secret") or ""))
        except WebhookSetupError as exc:
            return Response({"error": "receive_setup_failed", "message": str(exc)},
                            status=status.HTTP_400_BAD_REQUEST)
        _audit_account(request, config, f"Set up receiving WhatsApp messages on {config.label}")
        config.refresh_from_db()
        return Response({
            **result,
            "account": WhatsAppConfigSerializer(config, context={"request": request}).data,
        })


class WhatsAppAccountVerifyTokenView(APIView):
    """POST /api/v1/comms/whatsapp/accounts/{id}/webhook-token/ — see _rotate_verify_token."""

    permission_classes = [IsAuthenticatedAgent, IsTenantAdmin]

    def post(self, request, pk):
        return _rotate_verify_token(request, _account_or_404(pk))


class WhatsAppSendersView(APIView):
    """
    GET /api/v1/comms/whatsapp/senders/

    The numbers an agent can send from — names and numbers only, never a
    credential. Feeds the "Send from" picker on one-click sends and campaigns.
    An agent an admin tied to numbers gets only those.
    """

    permission_classes = [IsAuthenticatedAgent]

    def get(self, request):
        from apps.communications.whatsapp_accounts import allowed_account_ids, preferred_account

        # An agent tied to numbers sees only theirs; `preferred` marks the one
        # the picker starts on (theirs, else the company default).
        accounts = WhatsAppConfig.objects.order_by("-is_default", "label", "pk")
        allowed = allowed_account_ids(request.user)
        if allowed is not None:
            accounts = accounts.filter(pk__in=allowed)
        preferred = preferred_account(request.user)
        return Response([
            {
                "id": a.pk, "label": a.label, "display_phone": a.display_phone,
                "is_default": a.is_default, "is_active": a.is_active, "provider": a.provider,
                "preferred": preferred is not None and a.pk == preferred.pk,
            }
            for a in accounts
        ])


class WhatsAppWebhookView(APIView):
    """
    POST /api/v1/comms/webhook/whatsapp/{provider}/
    Receives delivery status updates and inbound messages from WhatsApp providers.
    Updates WhatsAppMessage status and creates inbound message records.
    """

    permission_classes = [AllowAny]
    # Not rate-limited. A provider posts every delivery and read receipt from
    # a handful of addresses; under the default anonymous throttle
    # (20/hour per IP) the 21st callback in an hour got a 429, and a campaign
    # of any size lost almost all of its statuses. Keeping strangers out is
    # the job of authentication, not of a throttle.
    throttle_classes = []

    def post(self, request, provider):
        # The URL must carry this tenant's webhook token. Without it, anyone
        # could mark messages delivered/read/failed or inject "customer
        # replies" — with a notification to the agent — into any thread.
        import hmac

        # Each WhatsApp account has its own token, so the token also says
        # which account (number) the post is for.
        sent = request.query_params.get("token") or request.headers.get("X-Webhook-Token") or ""
        config = None
        if sent:
            for candidate in WhatsAppConfig.objects.exclude(webhook_token=""):
                if hmac.compare_digest(sent, candidate.webhook_token):
                    config = candidate
                    break
        if config is None:
            logger.warning(f"[WA Webhook] Unauthenticated post refused ({provider})")
            return Response({"error": "unauthenticated"}, status=401)

        payload = request.data if isinstance(request.data, dict) else {}
        logger.info(f"[WA Webhook] Event from {provider}: {list(payload.keys())}")

        # Parsing and recording for every provider live in
        # whatsapp_webhooks.py. Always 200: a provider that gets an error
        # retries the same event, which cannot fix a payload we can't read.
        from apps.communications import whatsapp_webhooks

        try:
            whatsapp_webhooks.handle(provider, payload, account=config)
        except Exception as exc:
            logger.error(f"[WA Webhook] Handler error ({provider}): {exc}", exc_info=True)

        return Response({"status": "ok"})


# ============================================================
# Inbound WhatsApp — Click-to-WhatsApp administration
# ============================================================

class WhatsAppVerifyTokenView(APIView):
    """POST /api/v1/comms/whatsapp/webhook-token/ — the default account's (see _rotate_verify_token)."""

    permission_classes = [IsAuthenticatedAgent, IsTenantAdmin]

    def post(self, request):
        return _rotate_verify_token(request, WhatsAppConfig.get_solo())


class WhatsAppConversationListView(generics.ListAPIView):
    """
    GET /api/v1/comms/whatsapp/conversations/?lead={id}&ad_referred=true

    WhatsApp threads with their Meta ad attribution, newest activity first.
    Powers the "where did this lead come from?" panel on a lead, and a
    campaign-level view of Click-to-WhatsApp traffic.
    """

    permission_classes = [IsAuthenticatedAgent, IsActiveAgent]
    serializer_class = WhatsAppConversationSerializer
    pagination_class = StandardResultsSetPagination

    def get_queryset(self):
        queryset = WhatsAppConversation.objects.select_related("lead")

        # Secure by default, the same rule as the lead list: admins and
        # managers see every thread; everybody else sees only threads on leads
        # they can see.
        #
        # This used to be "if role == agent: restrict" — the inverted default
        # calls/scoping.py warns about — so HR, Accounts, Read-only, Senior
        # agents and any role added later could list EVERY WhatsApp
        # conversation in the tenant. Admin/manager skip the `lead__in`
        # subquery only because leads_visible_to would return every lead for
        # them anyway — the result is identical, the query is cheaper.
        from apps.leads.views import leads_visible_to

        agent = self.request.user
        if getattr(agent, "role", None) not in (AgentRole.ADMIN, AgentRole.MANAGER):
            queryset = queryset.filter(lead__in=leads_visible_to(agent))

        if lead_id := self.request.query_params.get("lead"):
            queryset = queryset.filter(lead_id=lead_id)
        if (ad_only := self.request.query_params.get("ad_referred")) is not None:
            queryset = queryset.filter(is_ad_referred=ad_only.lower() in ("1", "true", "yes"))
        if campaign_id := self.request.query_params.get("campaign_id"):
            queryset = queryset.filter(meta_campaign_id=campaign_id)

        return queryset.order_by("-last_message_at", "-created_at")


# ------------------------------------------------------------
# WhatsApp inbox — every lead that has written in, with what is unread.
# The rules live in apps/communications/inbox.py; these views only shape it.
# ------------------------------------------------------------

def _inbox_row(lead, accounts):
    from apps.communications import inbox

    account = accounts.get(lead.wa_last_account)
    text = lead.wa_last_text or ""
    if not text and lead.wa_last_template:
        text = f"Template: {lead.wa_last_template}"
    if not text and lead.wa_last_type and lead.wa_last_type != "text":
        text = f"[{lead.wa_last_type}]"
    return {
        "lead_id": lead.pk,
        "lead_name": lead.name,
        "phone": lead.phone,
        "status": lead.status,
        "owner_id": lead.assigned_to_id,
        "owner_name": getattr(lead.assigned_to, "name", None),
        "unread": lead.wa_unread,
        "last_message": {
            "text": text[:160],
            "direction": lead.wa_last_direction,
            "type": lead.wa_last_type,
            "status": lead.wa_last_status,
            "at": lead.wa_last_at,
            "account_id": lead.wa_last_account,
            "account_label": account.sender_label if account else None,
        },
        "last_inbound_at": lead.wa_last_inbound_at,
        "window": inbox.window(lead.wa_last_inbound_at),
    }


class WhatsAppInboxView(generics.GenericAPIView):
    """
    GET /api/v1/comms/whatsapp/inbox/?unread=1&mine=1&unassigned=1&agent=&account=&q=

    Leads who have written in on WhatsApp, newest conversation first. Each
    person sees the conversations on leads they may see (agents: their own).
    """

    permission_classes = [IsAuthenticatedAgent, OutreachRequired]
    pagination_class = StandardResultsSetPagination

    def get(self, request):
        from apps.communications import inbox

        page = self.paginate_queryset(inbox.conversations(request.user, request.query_params))
        accounts = {a.pk: a for a in WhatsAppConfig.objects.all()}
        return self.get_paginated_response([_inbox_row(lead, accounts) for lead in page])


def _has_outreach(request) -> bool:
    check = getattr(request, "has_feature", None)
    return bool(check and check(FeatureKey.OUTREACH))


class WhatsAppInboxSummaryView(APIView):
    """GET /api/v1/comms/whatsapp/inbox/summary/ — unread totals for the badge."""

    permission_classes = [IsAuthenticatedAgent]

    def get(self, request):
        from apps.communications import inbox

        if not _has_outreach(request):
            # Outreach is locked on this plan: an empty badge, not a 402 on
            # every page load.
            return Response({"unread_conversations": 0, "unread_messages": 0,
                             "not_in_crm_conversations": 0, "not_in_crm_unread": 0, "locked": True})
        return Response({**inbox.summary(request.user), **inbox.contact_summary(request.user)})


def _is_blocked(phone) -> bool:
    from apps.communications.blocking import is_blocked

    return is_blocked(phone)


def _inbox_lead(request, lead_id):
    from apps.leads.views import leads_visible_to

    return leads_visible_to(request.user).select_related("assigned_to").filter(pk=lead_id).first()


class WhatsAppInboxThreadView(APIView):
    """
    GET /api/v1/comms/whatsapp/inbox/{lead_id}/

    One conversation: the lead, whether free text can still be sent, and the
    newest messages (oldest first, for reading top to bottom). Reading it does
    not mark it read — the client posts to read/ when the thread is on screen.
    """

    permission_classes = [IsAuthenticatedAgent]  # one lead's chat: also its WhatsApp tab, so not behind Outreach

    def get(self, request, lead_id):
        from django.db.models import Max

        from apps.communications import inbox

        lead = _inbox_lead(request, lead_id)
        if lead is None:
            return Response({"error": "lead_not_found"}, status=status.HTTP_404_NOT_FOUND)

        messages = list(
            WhatsAppMessage.objects.filter(lead=lead)
            .select_related("sent_by", "template", "account")
            .order_by("-created_at")[:inbox.THREAD_LIMIT]
        )
        messages.reverse()
        last_inbound = WhatsAppMessage.objects.filter(lead=lead, direction="inbound").aggregate(
            at=Max("created_at"))["at"]
        last_account = next((m.account for m in reversed(messages) if m.account_id), None)
        return Response({
            "lead": {
                "id": lead.pk, "name": lead.name, "phone": lead.phone, "status": lead.status,
                "source": lead.source, "city": lead.city,
                "owner_id": lead.assigned_to_id,
                "owner_name": getattr(lead.assigned_to, "name", None),
            },
            "window": inbox.window(last_inbound),
            "unread": inbox.unread_count(lead),
            "last_account_id": last_account.pk if last_account else None,
            "last_account_label": last_account.sender_label if last_account else None,
            "blocked": _is_blocked(lead.phone),
            "messages": WhatsAppMessageSerializer(messages, many=True).data,
        })


class WhatsAppInboxReadView(APIView):
    """POST /api/v1/comms/whatsapp/inbox/{lead_id}/read/ — the thread was opened."""

    permission_classes = [IsAuthenticatedAgent]  # one lead's chat: also its WhatsApp tab, so not behind Outreach

    def post(self, request, lead_id):
        from apps.communications import inbox

        lead = _inbox_lead(request, lead_id)
        if lead is None:
            return Response({"error": "lead_not_found"}, status=status.HTTP_404_NOT_FOUND)
        cleared = inbox.mark_seen(lead)
        if cleared:
            # The owner's "wrote on WhatsApp" notification is answered too.
            from apps.authentication.models import Notification, NotificationKind

            from django.utils import timezone

            Notification.objects.filter(
                lead_id_ref=lead.pk, kind=NotificationKind.WHATSAPP_REPLY, is_read=False,
            ).update(is_read=True, read_at=timezone.now())
        return Response({"cleared": cleared, **inbox.summary(request.user)})


# ============================================================
# Inbox: people who wrote in but are not in the CRM
# ============================================================

def _contact_row(conv):
    return {
        "conversation_id": str(conv.pk),
        "name": conv.whatsapp_profile_name or "",
        "phone": conv.contact_phone,
        "business_number": conv.business_display_phone,
        "ad_referred": conv.is_ad_referred,
        "ad_name": conv.meta_ad_name,
        "last_at": conv.wa_last_at,
        "last_text": conv.wa_last_text or "",
        "last_type": conv.wa_last_type or "",
        "unread": conv.wa_unread,
    }


class WhatsAppInboxContactsView(generics.GenericAPIView):
    """
    GET /api/v1/comms/whatsapp/inbox/contacts/?unread=1&q=

    People who wrote in on WhatsApp and are not leads, newest first. Their
    messages wait here until someone adds them as a lead.
    """

    permission_classes = [IsAuthenticatedAgent, OutreachRequired]
    pagination_class = StandardResultsSetPagination

    def get(self, request):
        from apps.communications import inbox

        page = self.paginate_queryset(inbox.contacts(request.user, request.query_params))
        return self.get_paginated_response([_contact_row(c) for c in page])


def _contact_or_404(request, conversation_id):
    from apps.communications import inbox

    return inbox.contact_conversation(request.user, conversation_id)


class WhatsAppInboxContactThreadView(APIView):
    """GET /api/v1/comms/whatsapp/inbox/contacts/{conversation_id}/ — their messages."""

    permission_classes = [IsAuthenticatedAgent, OutreachRequired]

    def get(self, request, conversation_id):
        from apps.communications import inbox
        from apps.leads.models import Lead

        conv = _contact_or_404(request, conversation_id)
        if conv is None:
            # Added as a lead meanwhile: send the client to the lead's thread.
            from apps.communications.models import WhatsAppConversation

            taken = WhatsAppConversation.objects.filter(pk=conversation_id, lead__isnull=False).first()
            if taken is not None:
                return Response({"error": "now_a_lead", "lead_id": taken.lead_id}, status=status.HTTP_409_CONFLICT)
            return Response({"error": "not_found"}, status=status.HTTP_404_NOT_FOUND)
        messages = inbox.contact_messages(conv)
        last_inbound = max((m.created_at for m in messages if m.direction == "inbound"), default=None)
        existing = Lead.objects.filter(phone=conv.contact_phone, is_deleted=False).values("pk", "name").first()
        return Response({
            "contact": {
                "conversation_id": str(conv.pk),
                "name": conv.whatsapp_profile_name or "",
                "phone": conv.contact_phone,
                "business_number": conv.business_display_phone,
                "ad_referred": conv.is_ad_referred,
                "ad_name": conv.meta_ad_name,
                "campaign_name": conv.meta_campaign_name,
            },
            "existing_lead": existing,
            "blocked": _is_blocked(conv.contact_phone),
            "window": inbox.window(last_inbound),
            "messages": WhatsAppMessageSerializer(messages, many=True).data,
        })


class WhatsAppInboxContactReadView(APIView):
    """POST /api/v1/comms/whatsapp/inbox/contacts/{conversation_id}/read/"""

    permission_classes = [IsAuthenticatedAgent, OutreachRequired]

    def post(self, request, conversation_id):
        from apps.communications import inbox

        conv = _contact_or_404(request, conversation_id)
        if conv is None:
            return Response({"error": "not_found"}, status=status.HTTP_404_NOT_FOUND)
        cleared = inbox.mark_contact_seen(conv)
        return Response({"cleared": cleared, **inbox.summary(request.user), **inbox.contact_summary(request.user)})


class WhatsAppInboxAddLeadView(APIView):
    """
    POST /api/v1/comms/whatsapp/inbox/contacts/{conversation_id}/add-lead/
    Body (all optional): {"name": "...", "assigned_to": <agent id>, "campaign": <id>}

    Makes the person a lead and gives it their chat. If a lead with their
    number exists by now, that lead takes the chat and nothing is created.
    Agents may only give the lead to themselves.
    """

    permission_classes = [IsAuthenticatedAgent, OutreachRequired]

    def post(self, request, conversation_id):
        from apps.authentication.models import Agent
        from apps.communications import inbox
        from apps.core.exceptions import PlanLimitExceededException
        from apps.leads.models import Campaign

        conv = _contact_or_404(request, conversation_id)
        if conv is None:
            from apps.communications.models import WhatsAppConversation

            taken = WhatsAppConversation.objects.filter(pk=conversation_id, lead__isnull=False).first()
            if taken is not None:
                return Response({"lead_id": taken.lead_id, "created": False})
            return Response({"error": "not_found"}, status=status.HTTP_404_NOT_FOUND)

        name = str(request.data.get("name") or "").strip()[:200]
        assign_to = None
        if (owner := request.data.get("assigned_to")) not in (None, ""):
            if not getattr(request.user, "is_manager", False) and str(owner) != str(request.user.pk):
                return Response({"error": "not_allowed",
                                 "message": "Only a manager or admin can give the lead to someone else."},
                                status=status.HTTP_403_FORBIDDEN)
            assign_to = Agent.objects.filter(pk=owner, is_active=True).first()
            if assign_to is None:
                return Response({"error": "agent_not_found", "message": "That agent isn't active."},
                                status=status.HTTP_400_BAD_REQUEST)
        campaign = None
        if (camp := request.data.get("campaign")) not in (None, ""):
            campaign = Campaign.objects.filter(pk=camp, is_active=True).first() if str(camp).isdigit() else None
            if campaign is None:
                return Response({"error": "campaign_not_found",
                                 "message": "That campaign doesn't exist or is archived. Pick another one."},
                                status=status.HTTP_400_BAD_REQUEST)

        try:
            lead, created = inbox.add_lead_from_contact(
                conv, request.user, name=name, assign_to=assign_to, campaign=campaign)
        except PlanLimitExceededException:
            raise
        except inbox.AddLeadError as exc:
            return Response({"error": "cannot_add", "message": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response({"lead_id": lead.pk, "lead_name": lead.name, "created": created},
                        status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)


# ============================================================
# "Connect WhatsApp" — Meta Embedded Signup (see embedded_signup.py)
# ============================================================

class WhatsAppEmbeddedSignupView(APIView):
    """
    GET  /api/v1/comms/whatsapp/embedded-signup/
         → {enabled, app_id, config_id, graph_version}: what the page needs to
           open Meta's popup. Not secret.
    POST /api/v1/comms/whatsapp/embedded-signup/
         {code, waba_id, phone_number_id?, coexistence?, label?}
         → the connected account, and what was done.

    Admin-only. The popup's code lives about 30 seconds, so the page posts it
    straight away.
    """

    permission_classes = [IsAuthenticatedAgent, IsTenantAdmin]

    def get(self, request):
        from apps.communications import embedded_signup as es

        _require_whatsapp_feature(request)
        return Response({
            "enabled": es.is_configured(),
            "app_id": es.app_id() if es.is_configured() else "",
            "config_id": es.config_id() if es.is_configured() else "",
            "graph_version": es.graph_version(),
        })

    def post(self, request):
        from apps.communications import embedded_signup as es
        from apps.communications.whatsapp_accounts import can_add_account

        _require_whatsapp_feature(request)
        data = request.data or {}
        try:
            result = es.finish(
                code=str(data.get("code") or ""),
                waba_id=str(data.get("waba_id") or ""),
                phone_number_id=str(data.get("phone_number_id") or ""),
                coexistence=bool(data.get("coexistence")),
                label=str(data.get("label") or ""),
                allow_new_account=can_add_account(request),
            )
        except es.SignupError as exc:
            return Response({"error": "connect_failed", "message": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        account = result.pop("account")
        _audit_account(
            request, account,
            f"Connected WhatsApp {account.display_phone} with Connect WhatsApp"
            + (" (also on the WhatsApp Business app)" if result["coexistence"] else ""),
        )
        return Response({
            **result,
            "account": WhatsAppConfigSerializer(account, context={"request": request}).data,
        })


class WhatsAppAccountCoexSyncView(APIView):
    """
    POST /api/v1/comms/whatsapp/accounts/{id}/coex-sync/

    Ask Meta again for the WhatsApp Business app's contacts and chat history
    (only a sync that has not been accepted yet; Meta allows it within 24
    hours of connecting).
    """

    permission_classes = [IsAuthenticatedAgent, IsTenantAdmin]

    def post(self, request, pk):
        from apps.communications import embedded_signup as es

        _require_whatsapp_feature(request)
        account = _account_or_404(pk)
        if not (account.credentials or {}).get("coexistence"):
            return Response({"error": "not_coexistence",
                             "message": "This number is not shared with the WhatsApp Business app."},
                            status=status.HTTP_400_BAD_REQUEST)
        if not es.sync_state(account).get("can_retry"):
            return Response({"error": "sync_window_closed",
                             "message": "Meta only allows this within 24 hours of connecting. "
                                        "Disconnect the number on the phone and run Connect WhatsApp again."},
                            status=status.HTTP_400_BAD_REQUEST)
        sync = es.start_sync(account)
        account.refresh_from_db()
        return Response({"sync": sync, "state": es.sync_state(account)})


# ============================================================
# Received WhatsApp media (the "WhatsApp media" add-on; see wa_media.py)
# ============================================================

def _visible_message_or_none(request, message_id):
    """The message, if this person may see its chat (lead's or not-in-CRM)."""
    from apps.communications import inbox

    msg = WhatsAppMessage.objects.filter(pk=message_id).select_related("account", "conversation").first()
    if msg is None:
        return None
    if msg.lead_id:
        return msg if _inbox_lead(request, msg.lead_id) is not None else None
    if msg.conversation_id and inbox.contact_conversation(request.user, msg.conversation_id) is not None:
        return msg
    return None


class WhatsAppMessageMediaView(APIView):
    """
    GET    /api/v1/comms/whatsapp/messages/{id}/media/  → the saved file (inline)
    POST   /api/v1/comms/whatsapp/messages/{id}/media/  → save it now (older
           messages, or one that failed); Meta keeps media ~30 days
    DELETE /api/v1/comms/whatsapp/messages/{id}/media/  → delete the file to free
           space (admins)

    Files are private: only someone who can open the chat gets them.
    """

    permission_classes = [IsAuthenticatedAgent]

    def get_permissions(self):
        if self.request.method == "DELETE":
            return [IsAuthenticatedAgent(), IsTenantAdmin()]
        return super().get_permissions()

    def get(self, request, message_id):
        import mimetypes
        import os

        from django.http import FileResponse, Http404

        from apps.communications import wa_media

        msg = _visible_message_or_none(request, message_id)
        if msg is None or msg.media_status != WhatsAppMessage.MEDIA_SAVED or not msg.media_file:
            raise Http404("No saved media for this message.")
        meta = wa_media.media_meta(msg)
        mime = meta.get("mime_type") or mimetypes.guess_type(msg.media_file.name)[0] or "application/octet-stream"
        try:
            handle = msg.media_file.open("rb")
        except Exception:  # noqa: BLE001 — a file missing from storage
            raise Http404("The saved file is missing.")
        name = meta.get("filename") or f"whatsapp-{msg.message_type}{os.path.splitext(msg.media_file.name)[1]}"
        resp = FileResponse(handle, content_type=mime.split(";")[0].strip(),
                            as_attachment=request.query_params.get("download") == "1", filename=name)
        resp["Cache-Control"] = "private, max-age=3600"
        return resp

    def post(self, request, message_id):
        import requests as http

        from apps.communications import wa_media

        msg = _visible_message_or_none(request, message_id)
        if msg is None:
            return Response({"error": "not_found"}, status=status.HTTP_404_NOT_FOUND)
        if not wa_media.has_media(msg):
            return Response({"error": "no_media", "message": "This message has no media to save."},
                            status=status.HTTP_400_BAD_REQUEST)
        if not wa_media.enabled():
            return Response({"error": "media_not_enabled",
                             "message": "Saving WhatsApp media is an add-on. Ask DialSathi to add WhatsApp media storage."},
                            status=status.HTTP_402_PAYMENT_REQUIRED)
        if msg.media_status in (WhatsAppMessage.MEDIA_NOT_ENABLED, WhatsAppMessage.MEDIA_STORAGE_FULL,
                                WhatsAppMessage.MEDIA_FAILED, WhatsAppMessage.MEDIA_DELETED):
            msg.media_status = ""
        try:
            wa_media.save_media(msg)
        except http.RequestException:
            pass  # the status already says it could not reach Meta
        msg.refresh_from_db()
        return Response({"media": wa_media.describe(msg), "storage": wa_media.state()})

    def delete(self, request, message_id):
        from apps.communications import wa_media

        msg = _visible_message_or_none(request, message_id)
        if msg is None or not msg.media_file:
            return Response({"error": "not_found"}, status=status.HTTP_404_NOT_FOUND)
        freed = wa_media.delete_media(msg)
        return Response({"freed_bytes": freed, "storage": wa_media.state()})


class WhatsAppMediaStorageView(APIView):
    """GET /api/v1/comms/whatsapp/media/storage/ → is the add-on on, and how full."""

    permission_classes = [IsAuthenticatedAgent]

    def get(self, request):
        from apps.communications import wa_media

        return Response(wa_media.state())


# ============================================================
# Blocking a number (WhatsApp Inbox → ⋯ → Block)
# ============================================================

class WhatsAppBlockedListView(APIView):
    """
    GET  /api/v1/comms/whatsapp/blocked/            the blocked numbers
    POST /api/v1/comms/whatsapp/blocked/            {phone, reason?, name?}  block one
    POST /api/v1/comms/whatsapp/blocked/unblock/    {phone}                  unblock one

    Admins and managers. A blocked number's messages are dropped and nothing
    is sent to it; on Meta numbers WhatsApp is asked to block it as well.
    """

    permission_classes = [IsManagerOrAdmin, OutreachRequired]

    def get(self, request):
        from apps.communications.blocking import describe
        from apps.communications.models import WhatsAppBlockedNumber

        rows = WhatsAppBlockedNumber.objects.select_related("blocked_by")[:500]
        return Response({"results": [describe(r) for r in rows]})

    def post(self, request):
        from apps.communications import blocking

        phone = str(request.data.get("phone") or "").strip()
        try:
            row = blocking.block(
                phone, by=request.user,
                reason=str(request.data.get("reason") or ""),
                name=str(request.data.get("name") or ""),
            )
        except ValueError as exc:
            return Response({"error": "invalid_phone", "message": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(blocking.describe(row), status=status.HTTP_201_CREATED)


class WhatsAppUnblockView(APIView):
    permission_classes = [IsManagerOrAdmin, OutreachRequired]

    def post(self, request):
        from apps.communications import blocking

        phone = str(request.data.get("phone") or "").strip()
        if not blocking.unblock(phone):
            return Response({"error": "not_blocked", "message": "That number is not blocked."},
                            status=status.HTTP_404_NOT_FOUND)
        return Response({"phone": phone, "blocked": False})
