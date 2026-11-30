"""
TeleCRM Backend — apps/superadmin/admin.py

Django Admin (Unfold) for AuditLog, GlobalSettings, SupportNote.
"""
from django.contrib import admin
from django.utils.html import format_html
from unfold.admin import ModelAdmin
from unfold.decorators import display

from django import forms
from django.shortcuts import redirect
from django.urls import reverse

from apps.superadmin.models import AIProviderSettings, AuditLog, GlobalSettings, SupportNote


@admin.register(AuditLog)
class AuditLogAdmin(ModelAdmin):
    """Read-only audit log viewer. No add/change/delete permissions."""

    list_display = [
        "timestamp",
        "actor_email",
        "actor_type_badge",
        "action_badge",
        "entity_type",
        "entity_repr",
        "tenant_schema",
        "actor_ip",
    ]
    list_filter = ["action", "actor_type", "tenant_schema"]
    search_fields = [
        "actor_email", "entity_repr", "tenant_schema", "description", "actor_ip"
    ]
    readonly_fields = [
        "id", "timestamp", "actor_type", "actor_id", "actor_email",
        "actor_ip", "actor_user_agent", "tenant_schema", "action",
        "entity_type", "entity_id", "entity_repr", "changes", "description",
    ]
    ordering = ["-timestamp"]
    date_hierarchy = "timestamp"

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    @display(description="Actor", ordering="actor_type")
    def actor_type_badge(self, obj):
        colors = {
            "super_admin": "#7C3AED",
            "tenant_admin": "#2563EB",
            "agent": "#059669",
            "system": "#6B7280",
            "api": "#D97706",
        }
        color = colors.get(obj.actor_type, "#6B7280")
        return format_html(
            '<span style="background:{};color:#fff;padding:1px 6px;'
            'border-radius:3px;font-size:10px">{}</span>',
            color, obj.get_actor_type_display(),
        )

    @display(description="Action", ordering="action")
    def action_badge(self, obj):
        danger_actions = ["delete", "suspend", "impersonate"]
        color = "#EF4444" if obj.action in danger_actions else "#374151"
        return format_html(
            '<code style="color:{};font-size:11px">{}</code>',
            color, obj.action,
        )


@admin.register(GlobalSettings)
class GlobalSettingsAdmin(ModelAdmin):
    """Manage platform-wide settings."""

    list_display = ["key", "value_preview", "updated_by", "updated_at"]
    search_fields = ["key", "value", "description"]
    readonly_fields = ["updated_at", "created_at"]
    ordering = ["key"]

    fieldsets = (
        (None, {"fields": ("key", "value", "description", "updated_by")}),
        ("Timestamps", {"fields": ("created_at", "updated_at"), "classes": ("collapse",)}),
    )

    def save_model(self, request, obj, form, change):
        obj.updated_by = request.user.email
        super().save_model(request, obj, form, change)

    @display(description="Value")
    def value_preview(self, obj):
        return obj.value[:80] + "..." if len(obj.value) > 80 else obj.value


@admin.register(SupportNote)
class SupportNoteAdmin(ModelAdmin):
    """Manage internal support notes on tenants."""

    list_display = ["tenant_name", "note_preview", "created_by", "is_pinned", "created_at"]
    list_filter = ["is_pinned"]
    search_fields = ["tenant__company_name", "note", "created_by"]
    raw_id_fields = ["tenant"]
    ordering = ["-is_pinned", "-created_at"]

    def save_model(self, request, obj, form, change):
        if not obj.created_by:
            obj.created_by = request.user.email
        super().save_model(request, obj, form, change)

    @display(description="Tenant")
    def tenant_name(self, obj):
        return obj.tenant.company_name

    @display(description="Note")
    def note_preview(self, obj):
        return obj.note[:100] + "..." if len(obj.note) > 100 else obj.note


# ============================================================
# AI providers (System → AI Providers)
# ============================================================
_KEY_HELP = {
    "gemini": "Google AI Studio → API keys. Used for speech-to-text and/or summaries.",
    "sarvam": "dashboard.sarvam.ai → API keys. Speech-to-text only; best for Indian languages.",
    "groq": "console.groq.com → API keys. Whisper speech-to-text and Llama / GPT-OSS summaries.",
    "deepgram": "console.deepgram.com → API keys. Speech-to-text only.",
}


class AIProviderSettingsForm(forms.ModelForm):
    """
    Keys are never shown back. A blank box keeps the key already saved;
    tick "remove" to delete it (the server's .env key, if any, then applies).
    """

    gemini_api_key = forms.CharField(required=False, widget=forms.PasswordInput(render_value=False),
                                     label="Gemini API key", help_text=_KEY_HELP["gemini"])
    sarvam_api_key = forms.CharField(required=False, widget=forms.PasswordInput(render_value=False),
                                     label="Sarvam API key", help_text=_KEY_HELP["sarvam"])
    groq_api_key = forms.CharField(required=False, widget=forms.PasswordInput(render_value=False),
                                   label="Groq API key", help_text=_KEY_HELP["groq"])
    deepgram_api_key = forms.CharField(required=False, widget=forms.PasswordInput(render_value=False),
                                       label="Deepgram API key", help_text=_KEY_HELP["deepgram"])
    remove_keys = forms.MultipleChoiceField(
        required=False, widget=forms.CheckboxSelectMultiple,
        choices=[("gemini", "Gemini"), ("sarvam", "Sarvam"), ("groq", "Groq"), ("deepgram", "Deepgram")],
        label="Remove saved keys",
        help_text="Ticked keys are deleted from this page.",
    )

    class Meta:
        model = AIProviderSettings
        fields = [
            "transcription_provider", "summary_provider",
            "gemini_model", "gemini_transcribe_model",
            "groq_transcribe_model", "groq_summary_model",
            "sarvam_model", "deepgram_model",
        ]

    def clean(self):
        data = super().clean()
        keys = dict(self.instance.api_keys or {})
        for provider in AIProviderSettings.PROVIDERS:
            typed = (data.get(f"{provider}_api_key") or "").strip()
            if typed:
                keys[provider] = typed
        for provider in data.get("remove_keys") or []:
            keys.pop(provider, None)
        self.instance.api_keys = keys

        # Refuse a default that can't run: a provider with no key here or in .env.
        from apps.ai.services.providers import ENV_KEYS, PROVIDER_LABELS
        from django.conf import settings as dj_settings

        def has_key(p):
            return bool(keys.get(p) or getattr(dj_settings, ENV_KEYS[p], ""))

        for field in ("transcription_provider", "summary_provider"):
            chosen = data.get(field)
            if chosen and not has_key(chosen):
                self.add_error(field, f"Add a {PROVIDER_LABELS[chosen]} API key first.")
        return data


@admin.register(AIProviderSettings)
class AIProviderSettingsAdmin(ModelAdmin):
    """One page: which AI service transcribes and summarises calls, and the keys."""

    form = AIProviderSettingsForm
    readonly_fields = ["key_status", "updated_by", "updated_at"]
    fieldsets = (
        ("Default providers (every tenant, unless its own page says otherwise)", {
            "fields": ("transcription_provider", "summary_provider"),
            "description": (
                "Speech-to-text turns the call recording into text; the summary step reads that "
                "text and writes the summary, sentiment and next step. Rough cost per hour of "
                "calls: Groq Whisper ≈ ₹3.5, Gemini Flash-Lite ≈ ₹7, Sarvam ≈ ₹30 (best for Tamil "
                "and other Indian languages), Deepgram multilingual ≈ ₹47. A tenant can be given "
                "a different provider on its Tenant page → AI."
            ),
        }),
        ("API keys", {
            "fields": ("key_status", "gemini_api_key", "sarvam_api_key", "groq_api_key",
                       "deepgram_api_key", "remove_keys"),
            "description": "Saved encrypted. Leave a box blank to keep the key already saved.",
        }),
        ("Google Gemini models", {
            "fields": ("gemini_model", "gemini_transcribe_model"),
            "classes": ("collapse",),
        }),
        ("Other models", {
            "fields": ("groq_transcribe_model", "groq_summary_model", "sarvam_model", "deepgram_model"),
            "classes": ("collapse",),
            "description": (
                "Groq: whisper-large-v3-turbo (cheapest) or whisper-large-v3; summaries "
                "llama-3.3-70b-versatile or openai/gpt-oss-120b. Sarvam: saaras:v4. "
                "Deepgram: nova-3."
            ),
        }),
        ("Last change", {"fields": ("updated_by", "updated_at"), "classes": ("collapse",)}),
    )

    @display(description="Keys in use")
    def key_status(self, obj):
        from django.conf import settings as dj_settings
        from apps.ai.services.providers import ENV_KEYS, PROVIDER_LABELS

        from django.utils.html import format_html_join

        rows = []
        for provider in AIProviderSettings.PROVIDERS:
            stored = obj.stored_key(provider) if obj else ""
            if stored:
                state, color = f"saved here (…{stored[-4:]})", "#16a34a"
            elif getattr(dj_settings, ENV_KEYS[provider], ""):
                state, color = f"from the server .env ({ENV_KEYS[provider]})", "#2563eb"
            else:
                state, color = "not set", "#9ca3af"
            rows.append((PROVIDER_LABELS[provider], color, state))
        return format_html_join("", '<div><b>{}</b>: <span style="color:{}">{}</span></div>', rows)

    def has_add_permission(self, request):
        return not AIProviderSettings.objects.exists()

    def has_delete_permission(self, request, obj=None):
        return False

    def changelist_view(self, request, extra_context=None):
        # A one-row table: go straight to its page.
        obj = AIProviderSettings.get_solo()
        return redirect(reverse("admin:superadmin_aiprovidersettings_change", args=[obj.pk]))

    def save_model(self, request, obj, form, change):
        obj.updated_by = getattr(request.user, "email", "") or ""
        super().save_model(request, obj, form, change)
        AuditLog.log(
            action="settings_change",
            actor_type="super_admin",
            actor_id=str(request.user.pk),
            actor_email=obj.updated_by,
            entity_type="AIProviderSettings",
            description=(
                f"AI providers: speech-to-text={obj.transcription_provider}, "
                f"summary={obj.summary_provider}; keys saved for "
                f"{', '.join(sorted(k for k, v in (obj.api_keys or {}).items() if v)) or 'none'}"
            )[:500],
            request=request,
        )
