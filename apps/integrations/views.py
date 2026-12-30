"""
TeleCRM Backend — apps/integrations/views.py

Inbound webhook handlers for all Indian lead sources.

IndiaMART Webhook      POST /api/v1/integrations/indiamart/
Meta Lead Ads Webhook  POST /api/v1/integrations/meta/
Meta Click-to-WhatsApp GET/POST /api/v1/integrations/meta/whatsapp/
Google Ads Webhook     POST /api/v1/integrations/google/
Generic Webhook        POST /api/v1/integrations/webhook/{token}/
Portal Webhook         POST /api/v1/integrations/portal/{slug}/
IntegrationConfigView  GET/POST/PATCH /api/v1/integrations/configs/
"""
import hashlib
import hmac
import json
import logging

from django.db import connection
from django.http import HttpResponse, JsonResponse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.csrf import csrf_exempt
from rest_framework import generics
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.authentication.permissions import (
    IsAuthenticatedAgent,
    IsTenantAdmin,
    require_feature,
)
from apps.core.constants import LeadPriority, LeadSource
from apps.core.exceptions import PlanLimitExceededException
from apps.core.quotas import enforce_lead_quota, note_leads_created
from apps.core.utils import normalize_indian_phone
from apps.integrations.models import LeadSourceConfig, WebhookLog
from apps.integrations.serializers import LeadSourceConfigSerializer

logger = logging.getLogger(__name__)


# ============================================================
# Base Webhook View
# ============================================================

UNAUTHENTICATED_MESSAGE = (
    "Unauthenticated delivery refused. Copy the webhook URL again from "
    "Integrations — it now carries this integration's token — or set the "
    "provider's signing secret."
)


def parse_body(request, raw_body: bytes) -> dict:
    """
    The delivery as a dict: JSON, or an ordinary HTML form post
    (application/x-www-form-urlencoded or multipart/form-data) — a plain
    <form action="…webhook URL…" method="post"> on a client's website needs
    no JavaScript. Anything else is kept as {"raw": …}.
    """
    try:
        data = json.loads(raw_body)
        if isinstance(data, dict):
            return data
        if isinstance(data, list) and data and isinstance(data[0], dict):
            return data[0]
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
        pass
    ctype = (request.content_type or "").lower()
    if ctype in ("application/x-www-form-urlencoded", "multipart/form-data"):
        try:
            form = request.POST
            return {k: (", ".join(v for v in form.getlist(k) if v) if len(form.getlist(k)) > 1 else form.get(k))
                    for k in form.keys()}
        except Exception:  # noqa: BLE001 — fall through to raw
            pass
    return {"raw": raw_body.decode("utf-8", errors="replace")[:5000]}


# Website-form control fields: never saved on the lead.
FORM_REDIRECT_FIELDS = ("_redirect", "_next", "redirect_url")
FORM_HONEYPOT_FIELDS = ("_honey", "_gotcha")


class BaseWebhookView(View):
    """
    Base class for all lead source webhook handlers.
    Subclasses implement parse_payload() and signature_valid() / provider_key_valid().
    """

    source = None   # Override in subclass: LeadSource.INDIAMART etc.

    @method_decorator(csrf_exempt)
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)

    def post(self, request, *args, **kwargs):
        config = self._get_config()
        if config and not config.is_active:
            # Recorded, not merely refused: "we turned IndiaMART off and leads
            # kept arriving" and "we turned it off and cannot see that anything
            # was sent" are both answered by a row in the webhook log.
            WebhookLog.objects.create(
                source=self.source or "webhook",
                config=config,
                method="POST",
                headers=dict(request.headers),
                payload={"raw": request.body.decode("utf-8", errors="replace")[:5000]},
                error="Integration is switched off — delivery rejected.",
            )
            logger.info(
                "[Integration] Delivery rejected, %s is switched off | schema=%s",
                self.source, connection.schema_name,
            )
            return HttpResponse("Integration disabled", status=403)

        # Log raw payload immediately (before any processing)
        raw_body = request.body
        payload = parse_body(request, raw_body)

        log = WebhookLog.objects.create(
            source=self.source or "webhook",
            config=config,
            method="POST",
            headers=dict(request.headers),
            payload=payload,
        )

        # Every delivery must prove where it came from. This used to check a
        # signature only when a secret happened to be configured, so with no
        # secret — or no integration set up at all — anyone who knew the
        # (predictable) URL could create leads and burn the lead quota.
        if not self.is_authentic(request, raw_body, config, payload):
            log.error = UNAUTHENTICATED_MESSAGE
            log.save(update_fields=["error"])
            if config:
                config.error_message = UNAUTHENTICATED_MESSAGE
                config.save(update_fields=["error_message"])
            logger.warning(f"[Integration] Unauthenticated delivery refused — source={self.source}")
            return HttpResponse("Unauthenticated webhook", status=401)

        # Parse and create leads
        try:
            leads_created, leads_updated = self.process_payload(payload, config, request)
            log.processed = True
            log.leads_created = leads_created
            log.leads_updated = leads_updated
            log.save(update_fields=["processed", "leads_created", "leads_updated"])

            if config:
                config.total_leads_received += leads_created
                config.last_received_at = timezone.now()
                config.error_message = ""
                config.save(update_fields=["total_leads_received", "last_received_at", "error_message"])

        except PlanLimitExceededException as exc:
            # The tenant is over their plan's lead cap. Surface it distinctly so
            # the Integrations UI shows an upgrade prompt rather than a generic
            # failure — and still answer 200 so the provider doesn't retry
            # forever against a limit that only an upgrade can lift.
            msg = str(exc.detail)
            logger.warning(f"[Integration] Lead quota reached — source={self.source}: {msg}")
            log.error = msg[:500]
            log.save(update_fields=["error"])
            if config:
                config.error_message = msg[:500]
                config.status = "error"
                config.save(update_fields=["error_message", "status"])
            return JsonResponse({"status": "quota_exceeded", "message": msg}, status=200)

        except Exception as exc:
            logger.error(f"[Integration] Processing failed — source={self.source}: {exc}", exc_info=True)
            log.error = str(exc)[:500]
            log.save(update_fields=["error"])
            if config:
                config.error_message = str(exc)[:500]
                config.status = "error"
                config.save(update_fields=["error_message", "status"])

        return JsonResponse({"status": "ok"})

    def is_authentic(self, request, raw_body: bytes, config, payload) -> bool:
        """
        True when the delivery proves it is for this tenant's integration:
        a valid provider signature, the config's webhook token (in the URL as
        ?token= or an X-Webhook-Token header), or a provider key in the body.
        No config means nothing to prove it against — refused.
        """
        if config is None:
            return False
        return (
            self.signature_valid(request, raw_body, config)
            or self.token_valid(request, config)
            or self.provider_key_valid(payload, config)
        )

    @staticmethod
    def token_valid(request, config) -> bool:
        sent = request.GET.get("token") or request.headers.get("X-Webhook-Token") or ""
        return bool(sent and config.webhook_token) and hmac.compare_digest(sent, config.webhook_token)

    def signature_valid(self, request, raw_body: bytes, config) -> bool:
        """Provider signature, verified against a configured secret. Override."""
        return False

    def provider_key_valid(self, payload, config) -> bool:
        """A shared key the provider puts in the body. Override."""
        return False

    def process_payload(self, payload: dict, config, request) -> tuple:
        """Override to implement provider-specific lead creation."""
        raise NotImplementedError

    def _get_config(self):
        """
        This source's config, switched on or off.

        Deliberately NOT filtered to is_active: filtering here made a disabled
        integration look like an unconfigured one, so `if config and not
        config.is_active` could never fire and switching an integration off in
        the CRM did nothing at all — deliveries kept creating leads, minus the
        field mapping and assignment rules the config carries.

        .first() (not .get()) — a duplicate config for the same source would
        raise MultipleObjectsReturned and 500 every webhook delivery. Active
        first, so an active config still wins if a duplicate ever exists.
        """
        return (
            LeadSourceConfig.objects.filter(source=self.source)
            .order_by("-is_active", "id")
            .first()
        )

    def _create_or_update_lead(self, lead_data: dict, config, duplicate_action: str = "skip",
                               assign_to=None, campaign=None):
        """
        Core lead creation logic — shared by all webhook handlers.
        Returns (created: bool, lead).

        `assign_to`: an agent who takes the new lead instead of the
        integration's auto-assign setting (a Facebook form's own owner).
        `campaign`: the sales campaign the lead goes into. With no agent
        named, a campaign that shares its leads gives it to its next member,
        before the integration's own auto-assign is considered.
        """
        from apps.leads.models import Lead, LeadActivity
        from apps.authentication.models import Agent

        phone = normalize_indian_phone(lead_data.get("phone", ""))
        if not phone:
            raise ValueError(f"Invalid phone: {lead_data.get('phone')}")

        existing = Lead.objects.filter(phone=phone, is_deleted=False).first()

        if campaign is not None and not campaign.is_active:
            campaign = None

        # Determine assigned agent
        assigned_to = assign_to
        if assigned_to is None and campaign is not None and not existing:
            assigned_to = campaign.next_member()
        if assigned_to is None and config and config.options.get("auto_assign_to"):
            assigned_to = Agent.objects.filter(
                pk=config.options["auto_assign_to"], is_active=True
            ).first()

        if existing:
            if duplicate_action in ("skip", "update"):
                # A form filled in by someone already in the CRM (they wrote
                # on WhatsApp first, an earlier form, an import). Their answers
                # used to be dropped as a "duplicate"; they now go onto the
                # existing lead, and the whole submission is kept as a note.
                self._merge_into_existing(existing, lead_data, campaign=campaign, assign_to=assigned_to)
                return False, existing

        # Plan capacity. A new lead (not a dedupe-update) counts against the
        # tenant's max_leads / max_leads_per_day caps.
        enforce_lead_quota(1)

        # Today's batch for this source, opened on first arrival and reused
        # for the rest of the day. Webhook leads trickle in one at a time, so
        # a batch per lead would be meaningless — a day is the unit people
        # already think in when they look at a source's output.
        from apps.leads.models import LeadBatch

        batch = LeadBatch.open_for_source(self.source or LeadSource.WEBHOOK)

        lead = Lead.objects.create(
            batch=batch,
            phone=phone,
            name=lead_data.get("name", "Unknown"),
            email=lead_data.get("email", ""),
            city=lead_data.get("city", ""),
            state=lead_data.get("state", ""),
            pincode=lead_data.get("pincode", ""),
            alternate_phone=normalize_indian_phone(lead_data.get("alternate_phone", "")) or "",
            requirement=lead_data.get("requirement", ""),
            source=self.source or LeadSource.WEBHOOK,
            source_meta=lead_data.get("meta", {}),
            source_lead_id=str(lead_data.get("source_lead_id", "")),
            campaign_name=lead_data.get("campaign_name", "")[:300],
            ad_name=lead_data.get("ad_name", "")[:300],
            priority=lead_data.get("priority", LeadPriority.WARM),
            assigned_to=assigned_to,
            campaign=campaign,
        )
        note_leads_created(1)
        if batch is not None:
            batch.note_leads_added(1)

        # Persist any mapped custom-field values.
        self._save_custom_values(lead, lead_data.get("custom_values"))

        LeadActivity.objects.create(
            lead=lead, activity_type="imported",
            description=f"Lead received via {dict(LeadSource.CHOICES).get(self.source, self.source) or 'webhook'}",
            meta={"source": self.source},
        )
        logger.info(f"[Integration] Lead created: {lead.name} ({lead.phone}) via {self.source}")
        return True, lead

    #: Attribution and plumbing in a submission, not answers the person typed.
    NOT_ANSWERS = {
        "campaign_id", "campaign_name", "adset_name", "ad_id", "ad_name", "form_id", "form_name",
        "platform", "via", "lead_id", "api_version", "gcl_id", "is_test", "google_key",
        "adgroup_id", "adgroup_name", "creative_id", "asset_group_id",
    }

    def _merge_into_existing(self, lead, lead_data: dict, *, campaign=None, assign_to=None):
        """
        Put a form submission onto a lead that already has this number.

        - Blank fields are filled; values already on the lead are kept.
        - A name that only came from WhatsApp (a profile name) or a placeholder
          is replaced by the name typed into the form.
        - A lead that only existed because they messaged on WhatsApp now counts
          as coming from the form (its source), so reports show the form.
        - Custom-field answers are saved, and the full submission is added as
          a note, so nothing the person filled in is lost.
        Each submission is applied once (retries and the 5-minute poll repeat).
        """
        from apps.core.constants import LeadSource
        from apps.leads.models import LeadActivity, LeadNote

        submission_id = str(lead_data.get("source_lead_id") or "")
        if submission_id and LeadActivity.objects.filter(
            lead=lead, meta__form_submission_id=submission_id,
        ).exists():
            return

        source = self.source or LeadSource.WEBHOOK
        meta = dict(lead_data.get("meta") or {})
        changed = {}

        from_whatsapp = lead.source in (LeadSource.WHATSAPP, LeadSource.META_CTWA)
        placeholder = (lead.name or "").strip().lower() in ("", "unknown", "whatsapp lead")
        form_name = str(lead_data.get("name") or "").strip()
        if form_name and (placeholder or (from_whatsapp and not (lead.source_meta or {}).get("form_merged"))):
            if form_name != lead.name:
                changed["name"] = form_name[:200]

        updatable = {"email", "city", "state", "pincode", "requirement", "campaign_name", "ad_name"}
        for field in updatable:
            value = str(lead_data.get(field) or "").strip()
            if value and not getattr(lead, field, ""):
                changed[field] = value[:300] if field in ("campaign_name", "ad_name") else value
        alt = normalize_indian_phone(lead_data.get("alternate_phone", "")) or ""
        if alt and not lead.alternate_phone and alt != lead.phone:
            changed["alternate_phone"] = alt

        if campaign is not None and not lead.campaign_id:
            changed["campaign"] = campaign
        if assign_to is not None and not lead.assigned_to_id:
            changed["assigned_to"] = assign_to
            changed["assigned_at"] = timezone.now()

        source_meta = dict(lead.source_meta or {})
        if lead.source == LeadSource.WHATSAPP and source != LeadSource.WHATSAPP:
            # Opened only because they messaged; the form is where they came from.
            changed["source"] = source
            if submission_id:
                changed["source_lead_id"] = submission_id
        source_meta["form_merged"] = True
        source_meta.setdefault("forms", [])
        source_meta["forms"] = (source_meta["forms"] + [{
            "source": source, "id": submission_id, "at": timezone.now().isoformat(),
            "form_name": meta.get("form_name", ""), "campaign_name": meta.get("campaign_name", ""),
        }])[-10:]
        changed["source_meta"] = source_meta

        for field, value in changed.items():
            setattr(lead, field, value)
        lead.save(update_fields=list(changed.keys()))
        self._save_custom_values(lead, lead_data.get("custom_values"))

        label = dict(LeadSource.CHOICES).get(source, source) or "a form"
        answers = [
            f"{k}: {v}" for k, v in meta.items()
            if k not in self.NOT_ANSWERS and v not in (None, "", [], {}) and not isinstance(v, (dict, list))
        ]
        heading = f"Form submitted again via {label}"
        if meta.get("form_name"):
            heading += f' — "{meta["form_name"]}"'
        if meta.get("campaign_name") or lead_data.get("campaign_name"):
            heading += f" (campaign: {meta.get('campaign_name') or lead_data.get('campaign_name')})"
        LeadNote.objects.create(lead=lead, content=heading + "\n" + "\n".join(answers[:60]))
        LeadActivity.objects.create(
            lead=lead, activity_type="imported",
            description=f"{label} form received for this existing lead — answers added",
            meta={"source": source, "form_submission_id": submission_id,
                  "updated_fields": sorted(k for k in changed if k not in ("source_meta",))},
        )
        logger.info(f"[Integration] Form merged into existing lead {lead.pk} via {source}")

    @staticmethod
    def _save_custom_values(lead, custom_values: dict | None):
        """Write mapped custom-field values, ignoring keys with no matching field."""
        if not custom_values:
            return
        from apps.leads.models import CustomField, CustomFieldValue
        for field_key, value in custom_values.items():
            field = CustomField.objects.filter(field_key=field_key, is_active=True).first()
            if field:
                CustomFieldValue.objects.update_or_create(
                    lead=lead, field=field, defaults={"value": str(value)},
                )


# ============================================================
# IndiaMART Webhook
# ============================================================

class IndiaMArtWebhookView(BaseWebhookView):
    """
    POST /api/v1/integrations/indiamart/
    Receives buyer enquiries from IndiaMART via their Lead Manager API.
    Docs: https://seller.indiamart.com/leadmanager/leadsapi

    IndiaMART sends leads as JSON array or single object.
    HMAC-SHA256 signature in X-IM-SIGNATURE header.
    """

    source = LeadSource.INDIAMART

    def signature_valid(self, request, raw_body: bytes, config) -> bool:
        secret = config.credentials.get("webhook_secret", "")
        if not secret:
            return False
        signature = request.headers.get("X-Im-Signature", "")
        expected = hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected, signature)

    def process_payload(self, payload: dict, config, request) -> tuple:
        # IndiaMART wraps leads in different structures depending on API version
        leads_data = []
        if isinstance(payload, list):
            leads_data = payload
        elif "RESPONSE" in payload:
            leads_data = payload["RESPONSE"] if isinstance(payload["RESPONSE"], list) else [payload["RESPONSE"]]
        elif "leads" in payload:
            leads_data = payload["leads"]
        else:
            leads_data = [payload]

        from apps.integrations.field_mapping import apply_field_mapping

        duplicate_action = (config.options.get("duplicate_action", "skip") if config else "skip")
        mapping = (config.options or {}).get("field_mapping", {}) if config else {}
        created, updated = 0, 0

        for raw_lead in leads_data:
            try:
                lead_data, custom_values = apply_field_mapping(raw_lead, mapping)
                lead_data["custom_values"] = custom_values
                lead_data["source_lead_id"] = (
                    raw_lead.get("UNIQUE_QUERY_ID") or raw_lead.get("id", "")
                )
                is_created, _ = self._create_or_update_lead(lead_data, config, duplicate_action)
                if is_created:
                    created += 1
                else:
                    updated += 1
            except Exception as exc:
                logger.warning(f"[IndiaMART] Failed to process lead: {exc}")

        return created, updated


# ============================================================
# Meta (Facebook/Instagram) Lead Ads Webhook
# ============================================================

class MetaLeadAdsWebhookView(BaseWebhookView):
    """
    GET  /api/v1/integrations/meta/  → Webhook verification (Meta requires GET)
    POST /api/v1/integrations/meta/  → Lead form submission event

    Meta sends a GET request first to verify the webhook endpoint.
    Then sends POST with lead form data in real time.
    Lead form values must be fetched via Meta Graph API (not included in webhook payload).
    """

    source = LeadSource.META_FACEBOOK

    def get(self, request, *args, **kwargs):
        """Handle Meta's webhook verification challenge."""
        mode = request.GET.get("hub.mode")
        token = request.GET.get("hub.verify_token") or ""
        challenge = request.GET.get("hub.challenge")

        config = self._get_config()
        verify_token = config.credentials.get("verify_token", "") if config else ""

        # A token must be configured: with none set, an empty hub.verify_token
        # used to equal the empty expected value and pass. Constant-time, like
        # the WhatsApp handshake below.
        if mode == "subscribe" and verify_token and hmac.compare_digest(token, verify_token):
            logger.info("[Meta] Webhook verified")
            return HttpResponse(challenge, content_type="text/plain")

        return HttpResponse("Forbidden", status=403)

    def signature_valid(self, request, raw_body: bytes, config) -> bool:
        """Validate X-Hub-Signature-256 from Meta."""
        app_secret = config.credentials.get("app_secret", "")
        if not app_secret:
            return False
        signature = request.headers.get("X-Hub-Signature-256", "")
        if not signature.startswith("sha256="):
            return False
        expected = f"sha256={hmac.new(app_secret.encode(), raw_body, hashlib.sha256).hexdigest()}"
        return hmac.compare_digest(expected, signature)

    def process_payload(self, payload: dict, config, request) -> tuple:
        """
        Meta sends leadgen events. We extract lead ID and fetch details via Graph API.
        For now, log and return — full Graph API fetch is implemented below.
        """
        created, updated = 0, 0

        entries = payload.get("entry", [])
        for entry in entries:
            for change in entry.get("changes", []):
                if change.get("field") != "leadgen":
                    continue
                value = change.get("value", {})
                lead_id = value.get("leadgen_id")
                form_id = value.get("form_id")
                page_id = value.get("page_id")

                if lead_id and config:
                    # Fetch lead details from Meta Graph API
                    lead_data = self._fetch_meta_lead(lead_id, config)
                    if lead_data:
                        is_created, _ = self._create_or_update_lead(
                            lead_data, config,
                            duplicate_action=config.options.get("duplicate_action", "skip"),
                        )
                        if is_created:
                            created += 1

        return created, updated

    def _fetch_meta_lead(self, lead_id: str, config) -> dict | None:
        """
        Fetch lead form details from Meta Graph API and map them to CRM fields
        using the tenant's configured field mapping.
        """
        try:
            import requests as req
            from apps.integrations.field_mapping import (
                flatten_meta_field_data, apply_field_mapping,
            )

            access_token = config.credentials.get("access_token", "")
            if not access_token:
                return None

            # Request campaign/ad attribution alongside the form field data.
            resp = req.get(
                f"https://graph.facebook.com/v25.0/{lead_id}",
                params={
                    "access_token": access_token,
                    "fields": (
                        "field_data,created_time,ad_id,ad_name,adset_id,"
                        "adset_name,campaign_id,campaign_name,form_id,platform"
                    ),
                },
                timeout=10,
            )
            resp.raise_for_status()
            data = resp.json()

            raw_fields = flatten_meta_field_data(data.get("field_data", []))
            mapping = (config.options or {}).get("field_mapping", {})
            lead_data, custom_values = apply_field_mapping(raw_fields, mapping)

            lead_data["source_lead_id"] = lead_id
            lead_data["custom_values"] = custom_values
            # Campaign attribution (explicit mapping can still override).
            lead_data.setdefault("campaign_name", data.get("campaign_name", ""))
            lead_data.setdefault("ad_name", data.get("ad_name") or data.get("adset_name", ""))
            # Keep full attribution in raw meta for reporting/debugging.
            lead_data["meta"].update({
                "campaign_id": data.get("campaign_id", ""),
                "campaign_name": data.get("campaign_name", ""),
                "adset_name": data.get("adset_name", ""),
                "ad_id": data.get("ad_id", ""),
                "ad_name": data.get("ad_name", ""),
                "form_id": data.get("form_id", ""),
                "platform": data.get("platform", ""),
            })
            return lead_data
        except Exception as exc:
            logger.error(f"[Meta] Failed to fetch lead {lead_id}: {exc}")
            return None


# ============================================================
# Google Ads Lead Forms Webhook
# ============================================================

class GoogleAdsWebhookView(BaseWebhookView):
    """
    POST /api/v1/integrations/google/
    Receives lead form submissions from Google Ads Lead Form extensions.
    Uses Zapier or direct webhook integration.
    """

    source = LeadSource.GOOGLE_ADS

    def provider_key_valid(self, payload, config) -> bool:
        """Google Ads lead forms send the webhook key you set as `google_key`."""
        expected = config.credentials.get("google_key", "")
        sent = payload.get("google_key", "") if isinstance(payload, dict) else ""
        return bool(expected and sent) and hmac.compare_digest(str(sent), expected)

    def process_payload(self, payload: dict, config, request) -> tuple:
        from apps.integrations.field_mapping import apply_field_mapping, flatten_google_columns

        mapping = (config.options or {}).get("field_mapping", {}) if config else {}
        # Google puts the form's answers in user_column_data, a list; they
        # were never read, so every real Google lead failed for "no phone".
        # The webhook key is a secret and is not kept on the lead.
        fields = flatten_google_columns(payload.get("user_column_data"))
        for key, value in payload.items():
            if key not in ("user_column_data", "google_key") and not isinstance(value, (dict, list)):
                fields.setdefault(key, value)
        lead_data, custom_values = apply_field_mapping(fields, mapping)
        lead_data["custom_values"] = custom_values
        lead_data["source_lead_id"] = str(payload.get("lead_id", "") or "")
        if payload.get("is_test"):
            # "Send test data" in Google Ads: dummy answers, safe to delete.
            lead_data.setdefault("requirement", "Google Ads test lead (sample data) - safe to delete")
        # Google Lead Form extensions include campaign attribution.
        lead_data.setdefault("campaign_name", payload.get("campaign_name", "") or payload.get("campaign", ""))
        lead_data.setdefault("ad_name", payload.get("adgroup_name", "") or payload.get("ad_name", ""))
        is_created, _ = self._create_or_update_lead(
            lead_data, config,
            duplicate_action=config.options.get("duplicate_action", "skip") if config else "skip",
        )
        return (1, 0) if is_created else (0, 1)


# ============================================================
# Generic Webhook (token-based)
# ============================================================

class GenericWebhookView(BaseWebhookView):
    """
    POST /api/v1/integrations/webhook/{token}/
    A universal webhook URL that any external system can POST to.
    Token is unique per tenant and per integration source.

    Payload format (flexible — tries to extract common fields):
    {
      "name": "Rahul Sharma",
      "phone": "9876543210",
      "email": "rahul@example.com",
      "city": "Mumbai",
      "message": "Looking for 2BHK in Andheri"
    }
    """

    source = LeadSource.WEBHOOK

    def post(self, request, token, *args, **kwargs):
        # Find config by token (overrides base class which uses source)
        config = LeadSourceConfig.objects.filter(webhook_token=token).first() if token else None
        if config is None or not hmac.compare_digest(token, config.webhook_token):
            return HttpResponse("Invalid webhook token", status=401)
        self.source = config.source
        self._config = config

        request.body  # noqa: B018 — read the raw body first, so request.POST can parse it after
        is_form = (request.content_type or "").lower() in (
            "application/x-www-form-urlencoded", "multipart/form-data")
        if is_form and any((request.POST.get(f) or "").strip() for f in FORM_HONEYPOT_FIELDS):
            # A bot filled the hidden field: answer as if it worked, file nothing.
            return self._form_reply(request) if self._wants_page(request) else JsonResponse({"status": "ok"})

        response = super().post(request, token=token, *args, **kwargs)
        if is_form and response.status_code == 200 and self._wants_page(request):
            # A plain HTML form navigates to this URL: send the visitor on
            # (the form's _redirect field) or show a short thank-you page,
            # never raw JSON.
            return self._form_reply(request)
        return response

    @staticmethod
    def _wants_page(request) -> bool:
        accept = request.headers.get("Accept", "")
        return "text/html" in accept and request.headers.get("X-Requested-With") != "XMLHttpRequest"

    @staticmethod
    def _form_reply(request):
        from django.http import HttpResponseRedirect
        from django.utils.html import escape
        from urllib.parse import urlsplit

        for field in FORM_REDIRECT_FIELDS:
            target = (request.POST.get(field) or "").strip()
            if target and urlsplit(target).scheme in ("http", "https") and urlsplit(target).netloc:
                return HttpResponseRedirect(target, status=303)
        back = request.headers.get("Referer", "")
        back_link = (f'<p><a href="{escape(back)}">← Back to the website</a></p>'
                     if urlsplit(back).scheme in ("http", "https") else "")
        return HttpResponse(
            "<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
            "<title>Thank you</title><div style='font-family:system-ui,sans-serif;max-width:480px;margin:15vh auto;"
            "text-align:center;padding:0 20px'><h1 style='font-size:26px'>Thank you!</h1>"
            f"<p style='color:#555'>We have received your details and will contact you shortly.</p>{back_link}</div>",
            content_type="text/html; charset=utf-8",
        )

    def _get_config(self):
        # The config found by its token. This returned None, so the base
        # class processed every generic delivery with no config at all — its
        # field mapping, duplicate rule and assignment were all ignored, and a
        # switched-off integration kept accepting leads.
        return self._config

    def is_authentic(self, request, raw_body, config, payload) -> bool:
        return True  # the token in the path already proved it

    def process_payload(self, payload: dict, config, request) -> tuple:
        from apps.integrations.field_mapping import apply_field_mapping

        mapping = (config.options or {}).get("field_mapping", {}) if config else {}
        payload = {k: v for k, v in payload.items()
                   if k not in FORM_REDIRECT_FIELDS + FORM_HONEYPOT_FIELDS
                   and k not in ("csrfmiddlewaretoken", "g-recaptcha-response")}
        lead_data, custom_values = apply_field_mapping(payload, mapping)
        lead_data["custom_values"] = custom_values
        lead_data["source_lead_id"] = payload.get("id") or payload.get("lead_id", "")
        lead_data.setdefault("campaign_name", payload.get("campaign_name", "") or payload.get("utm_campaign", ""))
        duplicate_action = config.options.get("duplicate_action", "skip") if config else "skip"
        is_created, _ = self._create_or_update_lead(lead_data, config, duplicate_action)
        return (1, 0) if is_created else (0, 1)


class PublicWebhookView(View):
    """
    POST https://api.<domain>/api/v1/integrations/webhook/{token}/

    The same website/webhook delivery on the public (no-workspace) host: the
    token says which workspace it is for (tenants.WebhookTokenRoute), and the
    delivery is then handled exactly as on the workspace's own address.
    """

    @method_decorator(csrf_exempt)
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)

    def post(self, request, token, *args, **kwargs):
        from apps.integrations.webhook_routes import tenant_for_token

        tenant = tenant_for_token(token)
        if tenant is None:
            return HttpResponse("Invalid webhook token", status=401)
        previous = connection.tenant if hasattr(connection, "tenant") else None
        connection.set_tenant(tenant)
        request.tenant = tenant
        try:
            return GenericWebhookView.as_view()(request, token=token)
        finally:
            if previous is not None:
                connection.set_tenant(previous)
            else:
                connection.set_schema_to_public()

    def get(self, request, token, *args, **kwargs):
        return HttpResponse("This address accepts leads sent with POST (a website form or a webhook).",
                            content_type="text/plain", status=405)


# ============================================================
# Integration Config API
# ============================================================

def check_may_activate(request, source, *, exclude_pk=None, enforce_cap=True):
    """
    May this tenant have `source` switched on right now?

    The FEATURE gate applies wherever an integration starts running, creation
    or switch-on alike. A downgrade leaves the config row behind, and without
    this, switching it back on quietly resumes a source the tenant no longer
    pays for.

    The COUNT cap (`enforce_cap`) applies on creation only. Applying it to a
    switch-on strands anyone whose active integrations already outnumber their
    plan's cap — which is not hypothetical: a plan's limit can be lowered after
    the fact, and a tenant in that state who switched one off to look at
    something could not put it back. Nothing new is added to the account by
    restoring a config the tenant already has, and the cap still governs
    adding one.

    Raises what the create path raises: 402 for a source the plan does not
    include, 402 for one integration too many.
    """
    if feature_key := LeadSource.FEATURE_MAP.get(source):
        require_feature(request, feature_key)

    if not enforce_cap:
        return

    plan = getattr(request, "tenant_plan", None)
    if plan and plan.lead_sources_limit:
        active = LeadSourceConfig.objects.filter(is_active=True)
        if exclude_pk is not None:
            active = active.exclude(pk=exclude_pk)
        count = active.count()
        if count >= plan.lead_sources_limit:
            raise PlanLimitExceededException(
                limit_type="lead source integrations",
                current=count,
                max_allowed=plan.lead_sources_limit,
            )


class IntegrationConfigListView(generics.ListCreateAPIView):
    """
    GET  /api/v1/integrations/configs/  → List all configured integrations
    POST /api/v1/integrations/configs/  → Enable/configure a new integration

    Each lead source maps to its own plan feature (LeadSource.FEATURE_MAP), and
    the plan also caps how many integrations may be active at once
    (Plan.lead_sources_limit).
    """

    permission_classes = [IsTenantAdmin]
    serializer_class = LeadSourceConfigSerializer
    pagination_class = None  # Small finite list; return plain array

    def get_queryset(self):
        return LeadSourceConfig.objects.order_by("source")

    def perform_create(self, serializer):
        source = serializer.validated_data.get("source")
        check_may_activate(self.request, source)
        serializer.save()


class IntegrationConfigDetailView(generics.RetrieveUpdateDestroyAPIView):
    """
    GET/PATCH/DELETE /api/v1/integrations/configs/{id}/

    Switch an integration on or off, change its options, or remove it.
    Switching off is the reversible one: the credentials, field mapping and
    webhook token are kept, and inbound deliveries are refused until it is
    switched back on.
    """

    permission_classes = [IsTenantAdmin]
    serializer_class = LeadSourceConfigSerializer

    def get_queryset(self):
        return LeadSourceConfig.objects.all()

    def perform_update(self, serializer):
        config = self.get_object()
        turning_on = serializer.validated_data.get("is_active") and not config.is_active
        if turning_on:
            # Feature gate only: restoring a config the tenant already owns is
            # not the same as adding one. See check_may_activate.
            check_may_activate(
                self.request, config.source, exclude_pk=config.pk, enforce_cap=False,
            )
        serializer.save()


class MetaFormFieldsView(APIView):
    """
    GET /api/v1/integrations/meta/forms/
    Introspect the tenant's Meta Lead Ad forms + their question field names,
    so the UI can offer the REAL field names to map (no guessing).

    Requires the Meta config to have access_token and a page_id saved.
    """

    permission_classes = [IsTenantAdmin]

    def get(self, request):
        configs = LeadSourceConfig.objects.filter(
            source__in=[LeadSource.META_FACEBOOK, LeadSource.META_INSTAGRAM]
        )
        # The integrations page can contain more than one Meta configuration.
        # Use the card the administrator is currently editing instead of an
        # arbitrary `.first()` record, which may hold an old User token.
        config_id = request.query_params.get("config_id")
        config = configs.filter(pk=config_id).first() if config_id else configs.order_by("id").first()
        if not config:
            return Response(
                {
                    "error": "no_config",
                    "message": "The selected Meta integration was not found. Reopen its configuration and try again.",
                },
                status=404,
            )

        access_token = (config.credentials or {}).get("access_token", "")
        page_id = (config.credentials or {}).get("page_id") or (config.options or {}).get("page_id")
        if not access_token or not page_id:
            # Connected with "Continue with Facebook": each connected Page
            # holds its own token, so list the forms of all of them.
            from apps.integrations import meta_connect
            from apps.integrations.models import MetaLeadPage

            pages = list(MetaLeadPage.objects.filter(connected=True))
            if pages:
                forms = []
                for page in pages:
                    try:
                        items = meta_connect._get_all(f"{page.page_id}/leadgen_forms", {
                            "access_token": page.token, "fields": "id,name,status,questions", "limit": 100,
                        })
                    except meta_connect.MetaError as exc:
                        return Response({"error": "fetch_failed", "message": f"{page.name}: {exc.message}"},
                                        status=400)
                    for form in items:
                        forms.append({
                            "id": form.get("id"),
                            "name": f"{form.get('name')} ({page.name})",
                            "status": form.get("status"),
                            "fields": [
                                {"key": q.get("key") or q.get("id"), "label": q.get("label", "")}
                                for q in form.get("questions", [])
                            ],
                        })
                return Response({"forms": forms})
            return Response(
                {
                    "error": "missing_credentials",
                    "message": "Save your Page Access Token and Page ID first to auto-fetch form fields.",
                },
                status=400,
            )

        try:
            import requests as req

            # Try primary page_id first
            resp = req.get(
                f"https://graph.facebook.com/v25.0/{page_id}/leadgen_forms",
                params={"access_token": access_token, "fields": "id,name,status,questions"},
                timeout=15,
            )

            # If primary call succeeded:
            if resp.status_code == 200:
                forms = []
                for form in resp.json().get("data", []):
                    questions = [
                        {"key": q.get("key") or q.get("id"), "label": q.get("label", "")}
                        for q in form.get("questions", [])
                    ]
                    forms.append({
                        "id": form.get("id"),
                        "name": form.get("name"),
                        "status": form.get("status"),
                        "fields": questions,
                    })
                return Response({"forms": forms})

            # A 190 here means the saved token is a User token.  Convert it to
            # the Page token for *this configured Page* before trying the edge
            # again.  Do not scan/save a different managed Page.
            logger.info("[Meta] Primary request failed; resolving a Page token through /me/accounts.")
            accounts_resp = req.get(
                "https://graph.facebook.com/v25.0/me/accounts",
                params={"access_token": access_token, "fields": "id,name,access_token"},
                timeout=15,
            )

            def meta_error(response):
                """Return Meta's safe error message without ever logging a token."""
                try:
                    return (response.json().get("error", {}).get("message") or response.text)[:300]
                except (ValueError, TypeError):
                    return response.text[:300]

            if accounts_resp.status_code != 200:
                detail = meta_error(accounts_resp)
                logger.warning("[Meta] /me/accounts failed (%s): %s", accounts_resp.status_code, detail)
                return Response(
                    {
                        "error": "page_token_resolution_failed",
                        "message": (
                            f"Meta could not list Pages for this User Token ({accounts_resp.status_code}): {detail}. "
                            "Generate a User Token for this app with pages_show_list, pages_read_engagement, "
                            "and leads_retrieval, then save it again."
                        ),
                    },
                    status=400,
                )

            pages = accounts_resp.json().get("data", [])
            page = next((item for item in pages if str(item.get("id")) == str(page_id)), None)
            page_token = page.get("access_token") if page else None

            # A System User token (created in Meta Business Settings) is not a
            # human User token, so /me/accounts legitimately returns no Pages.
            # It can nevertheless obtain the token for an asset assigned to the
            # System User through the Page's access_token field.
            if not page_token:
                page_token_resp = req.get(
                    f"https://graph.facebook.com/v25.0/{page_id}",
                    params={"access_token": access_token, "fields": "id,name,access_token"},
                    timeout=15,
                )
                if page_token_resp.status_code == 200:
                    page_token = page_token_resp.json().get("access_token")

            if not page_token:
                detail = meta_error(page_token_resp) if 'page_token_resp' in locals() else ""
                logger.warning(
                    "[Meta] Could not resolve a Page token for Page %s; /me/accounts returned %d Page(s). %s",
                    page_id,
                    len(pages),
                    detail,
                )
                return Response(
                    {
                        "error": "page_token_not_returned",
                        "message": (
                            "Meta could not obtain a Page Access Token for this Page. "
                            "Assign the Easyian Page and Dialeasypro app to the Meta Business System User, "
                            "then generate a System User token with leads_retrieval and save it here."
                            + (f" Meta says: {detail}" if detail else "")
                        ),
                    },
                    status=400,
                )

            page_forms_resp = req.get(
                f"https://graph.facebook.com/v25.0/{page_id}/leadgen_forms",
                params={"access_token": page_token, "fields": "id,name,status,questions"},
                timeout=15,
            )
            if page_forms_resp.status_code != 200:
                detail = meta_error(page_forms_resp)
                logger.warning("[Meta] Page token request for Page %s failed (%s): %s", page_id, page_forms_resp.status_code, detail)
                return Response(
                    {
                        "error": "page_token_rejected",
                        "message": f"Meta rejected the Page token ({page_forms_resp.status_code}): {detail}",
                    },
                    status=400,
                )

            # Persist the Page token even when there are no lead forms.  The
            # previous implementation only saved it when at least one form was
            # returned, leaving the User Token in place and repeating error 190.
            credentials = dict(config.credentials or {})
            credentials["page_id"] = str(page_id)
            credentials["access_token"] = page_token
            config.credentials = credentials
            config.save(update_fields=["credentials"])

            forms = []
            for form in page_forms_resp.json().get("data", []):
                questions = [
                    {"key": q.get("key") or q.get("id"), "label": q.get("label", "")}
                    for q in form.get("questions", [])
                ]
                forms.append({
                    "id": form.get("id"),
                    "name": form.get("name"),
                    "status": form.get("status"),
                    "fields": questions,
                })
            return Response({"forms": forms})
        except Exception as exc:
            logger.warning(f"[Meta] Form introspection failed: {exc}", exc_info=True)
            return Response(
                {"error": "fetch_failed", "message": f"Could not fetch forms from Meta: {exc}"},
                status=400,
            )


class MetaSyncLeadsView(APIView):
    """
    POST /api/v1/integrations/meta/sync/
    Manually pull the newest Meta Lead Ads leads into the CRM — a fallback for
    when the realtime webhook hasn't delivered (or missed) leads.
    """

    permission_classes = [IsTenantAdmin]

    def post(self, request):
        from apps.integrations.models import MetaLeadPage

        if MetaLeadPage.objects.filter(connected=True).exists():
            # Connected with "Continue with Facebook": pull every connected
            # Page (and the manual set-up, if there is one) the same way the
            # 5-minute poll does, looking back two days.
            from datetime import timedelta

            from apps.integrations.meta_connect import poll_tenant

            totals = poll_tenant(lookback=timedelta(days=2))
            msg = f"{totals['created']} new lead(s) imported"
            if totals["duplicate"]:
                msg += f", {totals['duplicate']} already in CRM"
            return Response({**totals, "skipped": totals["duplicate"], "message": msg})

        config = LeadSourceConfig.objects.filter(
            source__in=[LeadSource.META_FACEBOOK, LeadSource.META_INSTAGRAM]
        ).first()
        if not config:
            return Response(
                {"error": "no_config", "message": "Add the Meta integration first."},
                status=404,
            )

        from apps.integrations.meta_sync import sync_meta_leads

        result = sync_meta_leads(config)
        if result.get("error") == "missing_credentials":
            return Response(
                {"error": "missing_credentials",
                 "message": "Save your Page Access Token and Page ID first."},
                status=400,
            )
        if result.get("error"):
            return Response(
                {"error": "fetch_failed",
                 "message": "Could not fetch leads from Meta. Check the token/Page ID."},
                status=502,
            )

        msg = f"{result['created']} new lead(s) imported"
        if result["skipped"]:
            msg += f", {result['skipped']} already in CRM"
        if result.get("quota_reached"):
            msg += ". Stopped early — your plan's lead limit was reached. Upgrade to import the rest."
        return Response({**result, "message": msg})


class WebhookLogListView(generics.ListAPIView):
    """GET /api/v1/integrations/logs/ — Integration webhook log for debugging."""

    permission_classes = [IsTenantAdmin]
    pagination_class = None  # Already capped at 200 rows; return plain array
    from apps.integrations.serializers import WebhookLogSerializer as _LogSer

    def get_serializer_class(self):
        from apps.integrations.serializers import WebhookLogSerializer
        return WebhookLogSerializer

    def get_queryset(self):
        qs = WebhookLog.objects.order_by("-created_at")
        if source := self.request.query_params.get("source"):
            qs = qs.filter(source=source)
        return qs[:200]


# ============================================================
# Meta Click-to-WhatsApp Webhook (WhatsApp Business Platform)
# ============================================================

class MetaWhatsAppWebhookView(View):
    """
    GET  /api/v1/integrations/meta/whatsapp/  → Meta webhook verification
    POST /api/v1/integrations/meta/whatsapp/  → inbound messages + statuses

    Click-to-WhatsApp ads, NOT Lead Ads. The customer taps WhatsApp on an ad
    and sends a message; there is no Lead Form anywhere in the flow, and the ad
    attribution rides along on the message itself as `referral`.
    MetaLeadAdsWebhookView above handles the entirely separate `leadgen` event.

    This deliberately does not extend BaseWebhookView: that base is built
    around LeadSourceConfig and a lead-per-payload shape, while a WhatsApp
    delivery is a batch of messages and receipts configured on the tenant's
    WhatsAppConfig. It reuses WebhookLog, which is the part worth sharing.

    The handler validates and returns; the CRM work runs on the integrations
    queue, because Meta retries anything it considers slow.
    """

    source = LeadSource.META_CTWA

    @method_decorator(csrf_exempt)
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)

    # ---- Verification (Meta calls this once, on subscribe) ----
    def get(self, request, *args, **kwargs):
        from apps.integrations.meta_whatsapp import any_verify_token_matches

        mode = request.GET.get("hub.mode")
        token = request.GET.get("hub.verify_token") or ""
        challenge = request.GET.get("hub.challenge") or ""

        # Any of the tenant's WhatsApp accounts may be the one Meta is
        # verifying: each Meta app is set up with its account's token.
        matched = any_verify_token_matches(token)

        if mode == "subscribe" and matched:
            logger.info("[Meta CTWA] Webhook verified for schema=%s", connection.schema_name)
            return HttpResponse(challenge, content_type="text/plain")

        # Never say WHICH part was wrong — that turns this into a token oracle.
        logger.warning(
            "[Meta CTWA] Verification rejected | schema=%s mode=%s",
            connection.schema_name, mode,
        )
        return HttpResponse("Forbidden", status=403)

    # ---- Deliveries -------------------------------------------
    def post(self, request, *args, **kwargs):
        from apps.integrations.meta_whatsapp import (
            all_configs, app_secrets, signature_required, verify_signature,
        )
        from apps.integrations.tasks import process_meta_whatsapp_webhook

        raw_body = request.body
        configs = all_configs()

        # 1. Authenticity, before anything is parsed or stored. Accounts set
        #    up on different Meta apps sign with different secrets; a delivery
        #    is genuine if any of them signed it.
        signature = request.headers.get("X-Hub-Signature-256", "")
        secrets_ = app_secrets()
        if secrets_ or signature or signature_required():
            if not any(verify_signature(raw_body, signature, s) for s in secrets_):
                logger.warning(
                    "[Meta CTWA] Invalid signature | schema=%s has_secret=%s has_header=%s",
                    connection.schema_name, bool(secrets_), bool(signature),
                )
                return HttpResponse("Invalid signature", status=401)

        # 2. Parse. A body Meta could not have sent is dropped, not retried.
        try:
            payload = json.loads(raw_body)
        except json.JSONDecodeError:
            logger.warning("[Meta CTWA] Malformed JSON body | schema=%s", connection.schema_name)
            return JsonResponse({"status": "ignored", "reason": "malformed"}, status=400)

        if not isinstance(payload, dict):
            return JsonResponse({"status": "ignored", "reason": "malformed"}, status=400)

        # 3. Is this tenant actually receiving on any number? Which account
        #    each message belongs to is decided per message, by the number it
        #    reached (meta_whatsapp.process_payload).
        if not any(c.inbound_enabled for c in configs):
            logger.info(
                "[Meta CTWA] Inbound disabled — delivery discarded | schema=%s",
                connection.schema_name,
            )
            # 200: retrying will not turn the integration on, and Meta
            # disables an endpoint that keeps erroring.
            return JsonResponse({"status": "disabled"})

        # 4. Store the raw delivery, then hand off. Headers are filtered —
        #    the signature header is a credential-derived value and there is
        #    no reason to keep it once it has been checked.
        log = WebhookLog.objects.create(
            source=self.source,
            method="POST",
            headers=self._safe_headers(request),
            payload=payload,
        )

        process_meta_whatsapp_webhook.delay(connection.schema_name, str(log.pk))

        logger.info(
            "[Meta CTWA] Delivery accepted | schema=%s log=%s",
            connection.schema_name, log.pk,
        )
        return JsonResponse({"status": "ok"})

    @staticmethod
    def _safe_headers(request) -> dict:
        """Diagnostic headers only — nothing that authenticates a request."""
        keep = {"Content-Type", "User-Agent", "X-Forwarded-For", "Content-Length"}
        return {k: v for k, v in request.headers.items() if k in keep}
