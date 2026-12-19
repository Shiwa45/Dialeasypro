"""
TeleCRM Backend — apps/communications/serializers.py
"""
from django.utils import timezone
from rest_framework import serializers
from apps.communications.models import (
    BulkCampaign, CampaignRecipient, EmailLog,
    SMSLog, WhatsAppConfig, WhatsAppConversation, WhatsAppMessage, WhatsAppTemplate,
)


# Which credential keys each provider expects. Drives the settings form and
# lets us mask secrets on read without ever shipping their values to the client.
PROVIDER_CREDENTIAL_FIELDS = {
    # verify_token / app_secret are only used by the inbound Click-to-WhatsApp
    # webhook; ads_access_token is optional and only needed to resolve
    # campaign/ad names for ad-referred conversations.
    "meta_cloud": [
        "access_token", "phone_number_id", "business_account_id",
        "verify_token", "app_secret", "ads_access_token",
    ],
    "interakt": ["api_key"],
    "aisensy": ["api_key", "text_campaign"],
    "wati": ["access_token", "api_endpoint"],
    "gupshup": ["api_key", "app_name", "source_number"],
    "twilio": ["account_sid", "auth_token", "from_number"],
    "360dialog": ["api_key"],
}

# Keys whose values must never be echoed back to the client.
# The verify token is included on purpose: it is what lets anyone claim to be
# Meta at the verification handshake, so it is set-once and never read back.
_SECRET_KEYS = {
    "access_token", "api_key", "auth_token", "account_sid",
    "app_secret", "verify_token", "ads_access_token",
}


class _ActiveAgentField(serializers.PrimaryKeyRelatedField):
    """An active agent, looked up in the request's tenant schema at use time."""

    def get_queryset(self):
        from apps.authentication.models import Agent

        return Agent.objects.filter(is_active=True)


class WhatsAppConfigSerializer(serializers.ModelSerializer):
    """
    A tenant's WhatsApp connection.

    Credentials are write-only: the client sends `{provider, credentials}` and
    reads back only `configured_fields` (which keys are set) — the secret values
    never leave the server once stored.
    """

    credentials = serializers.DictField(write_only=True, required=False)
    configured_fields = serializers.SerializerMethodField()
    required_fields = serializers.SerializerMethodField()
    webhook = serializers.SerializerMethodField()
    # Agents who send from this number (ids in, ids out), plus their names for
    # the settings list so it needs no second request.
    agents = _ActiveAgentField(many=True, required=False)
    agent_names = serializers.SerializerMethodField()
    # How the number was connected: by hand, or with "Connect WhatsApp"
    # (and then whether it is shared with the WhatsApp Business app).
    connection = serializers.SerializerMethodField()

    class Meta:
        model = WhatsAppConfig
        fields = [
            "id", "label", "display_phone", "phone_number_id", "business_account_id", "is_default",
            "provider", "is_active", "default_language",
            "credentials", "configured_fields", "required_fields",
            "last_verified_at", "last_error", "updated_at",
            # ---- Inbound / Click-to-WhatsApp ----
            "inbound_enabled", "create_leads_from_inbound", "ctwa_leads_only",
            "inbound_assign_to", "reopen_lead_on_inbound", "graph_api_version",
            "last_webhook_at", "last_webhook_error", "total_inbound_messages",
            "webhook",
            "agents", "agent_names", "connection",
        ]
        read_only_fields = [
            "id", "phone_number_id", "business_account_id", "is_default",
            "is_active", "last_verified_at", "last_error", "updated_at",
            "last_webhook_at", "last_webhook_error", "total_inbound_messages",
        ]

    def get_connection(self, obj) -> dict:
        from apps.communications import embedded_signup

        if not embedded_signup.is_platform_account(obj):
            return {"via": "manual", "coexistence": False}
        creds = obj.credentials or {}
        out = {"via": "embedded_signup", "coexistence": bool(creds.get("coexistence")),
               "connected_at": creds.get("connected_at", "")}
        if out["coexistence"]:
            out["sync"] = embedded_signup.sync_state(obj)
        return out

    def get_agent_names(self, obj) -> list:
        if not obj.pk:
            return []
        return [{"id": a.pk, "name": a.name} for a in obj.agents.order_by("name")]

    def validate_label(self, value):
        value = (value or "").strip()
        if not value:
            raise serializers.ValidationError("Give this number a name, e.g. Sales or Support.")
        clash = WhatsAppConfig.objects.filter(label__iexact=value)
        if self.instance is not None and self.instance.pk:
            clash = clash.exclude(pk=self.instance.pk)
        if clash.exists():
            raise serializers.ValidationError(f'Another WhatsApp number is already called "{value}".')
        return value

    def validate_credentials(self, value):
        """The same Meta number can't be connected twice: its messages would have two homes."""
        pnid = str((value or {}).get("phone_number_id") or "").strip()
        if pnid:
            clash = WhatsAppConfig.objects.filter(phone_number_id=pnid)
            if self.instance is not None and self.instance.pk:
                clash = clash.exclude(pk=self.instance.pk)
            if clash.exists():
                raise serializers.ValidationError({
                    "phone_number_id": f'This number is already connected as "{clash.first().label}".'
                })
        return value

    def get_webhook(self, obj) -> dict:
        """
        Everything the admin needs to finish the Meta side, and no secret.

        `callback_url` is built from the request host so it is always this
        tenant's own domain — the value that goes into the Meta app's WhatsApp
        webhook configuration.
        """
        from django.conf import settings

        request = self.context.get("request")
        path = "/api/v1/integrations/meta/whatsapp/"
        callback_url = request.build_absolute_uri(path) if request is not None else path
        creds = obj.credentials or {}
        # Where a BSP (Interakt, WATI, Gupshup, …) posts delivery statuses and
        # replies. It carries the tenant's secret token; nothing else proves
        # a post came from the provider.
        status_path = f"/api/v1/comms/webhook/whatsapp/{obj.provider}/?token={obj.webhook_token}"
        status_url = request.build_absolute_uri(status_path) if request is not None else status_path
        return {
            "callback_url": callback_url,
            "status_url": status_url,
            "https": callback_url.startswith("https://"),
            "verify_token_set": bool(creds.get("verify_token")),
            "app_secret_set": bool(creds.get("app_secret")),
            "access_token_set": bool(creds.get("access_token")),
            "ads_token_set": bool(creds.get("ads_access_token")),
            "graph_api_version": (
                obj.graph_api_version or settings.META_GRAPH_API_VERSION
            ),
            "subscribe_fields": ["messages"],
            "signature_enforced": bool(
                getattr(settings, "META_WHATSAPP_VERIFY_SIGNATURE", True)
            ),
        }

    def get_configured_fields(self, obj) -> dict:
        """{key: masked_or_value} — secrets shown only as a set/unset flag."""
        creds = obj.credentials or {}
        out = {}
        for key, value in creds.items():
            if key in _SECRET_KEYS:
                out[key] = "••••••••" if value else ""
            else:
                out[key] = value  # non-secret (endpoint URL, app name, phone id)
        return out

    def get_required_fields(self, obj) -> list:
        return PROVIDER_CREDENTIAL_FIELDS.get(obj.provider, [])

    #: Plain (non-secret) settings a client may PUT.
    _WRITABLE = (
        "label", "display_phone",
        "provider", "default_language", "inbound_enabled",
        "create_leads_from_inbound", "ctwa_leads_only", "inbound_assign_to",
        "reopen_lead_on_inbound", "graph_api_version",
    )

    def validate_graph_api_version(self, value):
        """Guard the one field that is interpolated straight into a Graph URL."""
        import re

        if value and not re.fullmatch(r"v\d{1,3}\.\d{1,2}", value):
            raise serializers.ValidationError(
                "Use a Graph API version like v26.0, or leave blank for the default."
            )
        return value

    def update(self, instance, validated_data):
        new_creds = validated_data.pop("credentials", None)
        agents = validated_data.pop("agents", None)
        for attr in self._WRITABLE:
            if attr in validated_data:
                setattr(instance, attr, validated_data[attr])
        if new_creds is not None:
            # Merge, so a client can update one secret without resending all of
            # them — but drop blanks and the mask placeholder so an untouched
            # masked field doesn't overwrite the real secret with dots.
            merged = dict(instance.credentials or {})
            for key, value in new_creds.items():
                if value in ("", None) or value == "••••••••":
                    continue
                merged[key] = value
            instance.credentials = merged
        # A credential or provider change forces re-verification before sends
        # resume. Renaming a number, or switching inbound settings, does not —
        # it used to switch sending off until the next test message.
        if new_creds is not None or "provider" in validated_data or instance.pk is None:
            instance.is_active = False
            instance.last_error = ""
        instance.save()
        if agents is not None:
            # Who sends from this number. Not a connection change, so it never
            # switches sending off.
            instance.agents.set(agents)
        return instance


class WhatsAppTemplateSerializer(serializers.ModelSerializer):
    # {{N}} numbers used in the body, and those with no lead field mapped —
    # the web app shows a mapping row per placeholder and flags the gaps.
    placeholders = serializers.SerializerMethodField()
    unmapped = serializers.SerializerMethodField()

    account_label = serializers.CharField(source="account.label", read_only=True, default=None)
    # Send it to Meta (create, or edit the one there) as part of this save.
    # Only for numbers on the Meta Cloud API; see meta_templates.
    submit_to_meta = serializers.BooleanField(write_only=True, required=False, default=False)

    class Meta:
        model = WhatsAppTemplate
        fields = [
            "id", "account", "account_label", "name", "category", "language",
            "header_type", "header_text", "header_media_url",
            "body_text", "footer_text",
            "variable_mapping", "provider", "provider_template_id", "status",
            "is_active", "usage_count", "placeholders", "unmapped",
            "meta_template_id", "meta_status", "rejected_reason", "buttons", "last_synced_at",
            "submit_to_meta",
        ]
        read_only_fields = [
            "id", "usage_count", "meta_template_id", "meta_status", "rejected_reason", "buttons",
            "last_synced_at",
        ]
        # The per-account name rule is checked in validate() with a message
        # that says where the clash is; DRF's generated one names columns.
        validators = []

    def validate(self, data):
        """Unique per account — the database would otherwise answer with a 500."""
        inst = self.instance
        name = data.get("name", getattr(inst, "name", None))
        language = data.get("language", getattr(inst, "language", None) or "en")
        account = data["account"] if "account" in data else getattr(inst, "account", None)
        if name:
            # Numbers in one WhatsApp Business Account share its templates,
            # so the name is checked across all of them.
            owners = account.same_business_account() if account is not None else None
            clash = (WhatsAppTemplate.objects.filter(name=name, account__in=owners) if owners is not None
                     else WhatsAppTemplate.objects.filter(name=name, account__isnull=True))
            # Meta keys a template by name and language: "welcome" in Hindi is
            # a different template from "welcome" in English.
            clash = clash.filter(language=language)
            if inst is not None:
                clash = clash.exclude(pk=inst.pk)
            found = clash.select_related("account").first()
            if found is not None:
                if found.account is None:
                    where = "shared by every number"
                elif found.account_id == getattr(account, "pk", None):
                    where = f"on {found.account.label}"
                else:
                    where = (f"on {found.account.label}, in the same WhatsApp Business Account — "
                             "it can already be sent from this number")
                raise serializers.ValidationError(
                    {"name": f'A template "{name}" in this language already exists {where}.'})
        return data

    def create(self, validated_data):
        self.submit_requested = validated_data.pop("submit_to_meta", False)
        return super().create(validated_data)

    def update(self, instance, validated_data):
        self.submit_requested = validated_data.pop("submit_to_meta", False)
        return super().update(instance, validated_data)

    def get_placeholders(self, obj) -> list:
        from apps.communications.whatsapp_ready import placeholder_numbers
        return placeholder_numbers(obj.body_text)

    def get_unmapped(self, obj) -> list:
        from apps.communications.whatsapp_ready import unmapped_placeholders
        return unmapped_placeholders(obj)

    def validate_variable_mapping(self, value):
        from apps.communications.whatsapp_ready import (
            LEAD_VARIABLE_FIELDS, TEXT_MAX, TEXT_PREFIX, is_valid_field,
        )

        if value in (None, ""):
            return {}
        if not isinstance(value, dict):
            raise serializers.ValidationError('Use {"1": "name", "2": "city"}.')
        cleaned = {}
        for key, field in value.items():
            if not str(key).isdigit() or int(key) < 1:
                raise serializers.ValidationError(f'"{key}" is not a variable number.')
            field = str(field or "").strip()
            if not field:
                continue  # an unmapped row in the form
            if field.startswith(TEXT_PREFIX) and len(field) - len(TEXT_PREFIX) > TEXT_MAX:
                raise serializers.ValidationError(
                    f"The text for {{{{{key}}}}} is longer than {TEXT_MAX} characters."
                )
            if not is_valid_field(field):
                allowed = ", ".join(LEAD_VARIABLE_FIELDS)
                raise serializers.ValidationError(
                    f'"{field}" is not a lead field. Use one of: {allowed}, custom:<field key>, '
                    f"or text:<your text>."
                )
            cleaned[str(int(key))] = field
        return cleaned


class WhatsAppMessageSerializer(serializers.ModelSerializer):
    lead_name = serializers.CharField(source="lead.name", read_only=True, default=None)
    sent_by_name = serializers.CharField(source="sent_by.name", read_only=True)
    account_label = serializers.CharField(source="account.sender_label", read_only=True, default=None)
    template_name = serializers.CharField(source="template.name", read_only=True, default=None)
    # A received photo / video / voice note / document: whether its file is
    # saved (the "WhatsApp media" add-on), its type and size. Null for text.
    media = serializers.SerializerMethodField()

    class Meta:
        model = WhatsAppMessage
        fields = [
            "id", "lead", "lead_name", "sent_by", "sent_by_name",
            "direction", "message_type", "content", "template", "template_name",
            "status", "sent_at", "delivered_at", "read_at", "seen_at",
            "error_message", "created_at", "account", "account_label", "media_url",
            "media",
        ]
        read_only_fields = ["id", "direction", "status", "sent_at", "created_at"]

    def get_media(self, obj):
        from apps.communications import wa_media

        return wa_media.describe(obj)


class SendWhatsAppSerializer(serializers.Serializer):
    """Send a single WhatsApp message from lead detail."""
    lead_id = serializers.IntegerField()
    message = serializers.CharField(max_length=4096, required=False, allow_blank=True)
    template_id = serializers.IntegerField(required=False)
    # The WhatsApp number to send from. Optional: without it the template's
    # account, the number the lead last wrote to, or the default is used.
    account_id = serializers.IntegerField(required=False, allow_null=True)
    # Values for {{1}}, {{2}}, ... in order, as the agent filled them in. When
    # absent, the template's own field mapping fills them from the lead.
    variables = serializers.ListField(
        child=serializers.CharField(max_length=1000, allow_blank=True),
        required=False, max_length=20,
    )

    def validate(self, data):
        if not data.get("message") and not data.get("template_id"):
            raise serializers.ValidationError("Provide either a message or a template_id.")
        return data


class SendSMSSerializer(serializers.Serializer):
    lead_id = serializers.IntegerField()
    message = serializers.CharField(max_length=1600)
    sender_id = serializers.CharField(max_length=11, required=False, default="")


class BulkCampaignSerializer(serializers.ModelSerializer):
    created_by_name = serializers.CharField(source="created_by.name", read_only=True)
    delivery_rate = serializers.FloatField(read_only=True)
    progress_percent = serializers.IntegerField(read_only=True)
    pending_count = serializers.SerializerMethodField()
    whatsapp_account_label = serializers.CharField(
        source="whatsapp_account.sender_label", read_only=True, default=None,
    )

    def get_pending_count(self, obj) -> int:
        """
        Recipients not yet attempted. Only meaningful now that Pause actually
        stops a run: it is the number of people who will be messaged if the
        campaign is resumed, which is the question an admin has at that point.
        """
        return obj.recipients.filter(status="pending").count()

    class Meta:
        model = BulkCampaign
        fields = [
            "id", "name", "channel", "created_by", "created_by_name",
            "audience_filters", "estimated_recipients",
            "template", "whatsapp_account", "whatsapp_account_label",
            "email_subject", "email_body", "sms_text", "sms_sender_id",
            "status", "failure_reason", "scheduled_at", "started_at", "completed_at",
            "total_recipients", "sent_count", "delivered_count",
            "failed_count", "replied_count", "delivery_rate", "progress_percent",
            "pending_count", "created_at",
            "message_gap_min", "message_gap_max", "variable_fallbacks",
        ]
        read_only_fields = [
            "id", "status", "failure_reason", "started_at", "completed_at",
            "total_recipients", "sent_count", "delivered_count",
            "failed_count", "replied_count", "created_at",
        ]


class BulkCampaignCreateSerializer(serializers.ModelSerializer):
    class Meta:
        model = BulkCampaign
        fields = [
            "name", "channel", "audience_filters",
            "template", "whatsapp_account", "email_subject", "email_body",
            "sms_text", "sms_sender_id", "scheduled_at",
            "message_gap_min", "message_gap_max", "variable_fallbacks",
        ]

    def validate_variable_fallbacks(self, value):
        from apps.communications.whatsapp_ready import clean_fallbacks

        if value in (None, ""):
            return {}
        if not isinstance(value, dict):
            raise serializers.ValidationError('Give "if empty" values as {"1": "text"}.')
        return clean_fallbacks(value)

    def validate_template(self, template):
        """
        A template the provider will actually accept.

        Any template id used to pass. A bulk send with one Meta has not
        approved is rejected per recipient at send time, so the campaign ran
        to completion with every message failed — the failure arriving long
        after the admin had left the screen.
        """
        if template is None:
            return template
        if not template.is_active:
            raise serializers.ValidationError(
                f'"{template.name}" is switched off. Switch it back on to send with it.'
            )
        if template.status != "approved":
            raise serializers.ValidationError(
                f'"{template.name}" is marked {template.get_status_display().lower()}. '
                "WhatsApp only delivers bulk sends on an approved template — mark it "
                "approved once Meta has approved it."
            )
        return template

    def validate(self, data):
        channel = data.get("channel")
        if channel == "whatsapp" and not data.get("template"):
            raise serializers.ValidationError({"template": "Template required for WhatsApp campaigns."})
        if channel == "whatsapp":
            from apps.communications.whatsapp_ready import unmapped_placeholders

            missing = unmapped_placeholders(data["template"])
            if missing:
                raise serializers.ValidationError({"template": (
                    "Map this template's variables to lead fields first ("
                    + ", ".join("{{%d}}" % n for n in missing)
                    + ") — otherwise customers receive the placeholder text."
                )})
            from apps.communications.whatsapp_ready import template_send_problem

            problem = template_send_problem(data["template"])
            if problem:
                raise serializers.ValidationError({"template": problem})
            account = data.get("whatsapp_account")
            if account is not None and not data["template"].usable_from(account):
                raise serializers.ValidationError({"whatsapp_account": (
                    f'"{data["template"].name}" was approved for {data["template"].account.label}\'s '
                    f"WhatsApp Business Account, so it can't be sent from {account.label}. "
                    "Pick a number in that account or another template."
                )})
        elif data.get("whatsapp_account") is not None:
            data["whatsapp_account"] = None  # a sender only means something for WhatsApp
        # Gap between messages: a fixed number of seconds, or a range.
        from apps.communications.tasks import MAX_MESSAGE_GAP

        low = data.get("message_gap_min") or 0
        high = data.get("message_gap_max") or 0
        if channel != "whatsapp":
            low = high = 0
        if low > MAX_MESSAGE_GAP or high > MAX_MESSAGE_GAP:
            raise serializers.ValidationError(
                {"message_gap_max": f"The gap between messages can be at most {MAX_MESSAGE_GAP // 60} minutes."})
        data["message_gap_min"], data["message_gap_max"] = low, max(low, high)
        if channel != "whatsapp":
            data["variable_fallbacks"] = {}
        elif data.get("template") is not None:
            from apps.communications.whatsapp_ready import placeholder_numbers

            used = {str(n) for n in placeholder_numbers(data["template"].body_text)}
            data["variable_fallbacks"] = {k: v for k, v in (data.get("variable_fallbacks") or {}).items() if k in used}

        if channel == "email":
            if not data.get("email_subject"):
                raise serializers.ValidationError({"email_subject": "Subject required for email campaigns."})
            # A subject with no body sends blank emails to the whole audience.
            if not (data.get("email_body") or "").strip():
                raise serializers.ValidationError({"email_body": "Body required for email campaigns."})
        if channel == "sms" and not data.get("sms_text"):
            raise serializers.ValidationError({"sms_text": "Message text required for SMS campaigns."})

        scheduled_at = data.get("scheduled_at")
        if scheduled_at and scheduled_at <= timezone.now():
            raise serializers.ValidationError(
                {"scheduled_at": "Pick a time in the future, or launch the campaign now."}
            )
        return data

    def create(self, validated_data):
        # Without this a campaign with scheduled_at stayed "draft", and
        # launch_scheduled_campaigns only ever looks for status="scheduled" —
        # so every scheduled campaign sat there and never sent. The status is
        # read-only on the serializer, hence setting it here.
        if validated_data.get("scheduled_at"):
            validated_data["status"] = "scheduled"
        return super().create(validated_data)


class WhatsAppConversationSerializer(serializers.ModelSerializer):
    """
    A WhatsApp thread with its Meta ad attribution.

    `attribution` carries only the values Meta actually supplied, so a UI can
    render "Campaign: ..." strictly when a campaign is genuinely known instead
    of showing an empty row that looks like missing data.
    """

    attribution = serializers.DictField(read_only=True)
    channel = serializers.CharField(read_only=True)
    status_display = serializers.CharField(source="get_status_display", read_only=True)
    first_message = serializers.SerializerMethodField()

    class Meta:
        model = WhatsAppConversation
        fields = [
            "id", "lead", "channel", "status", "status_display",
            "contact_wa_id", "contact_phone", "whatsapp_profile_name",
            "business_display_phone", "business_phone_number_id",
            "is_ad_referred", "attribution", "first_message",
            "first_message_at", "last_message_at", "message_count",
            "created_at",
        ]
        read_only_fields = fields

    def get_first_message(self, obj) -> str:
        message = (
            obj.messages.filter(direction="inbound")
            .order_by("wa_timestamp", "created_at")
            .first()
        )
        return message.content if message else ""
