"""
TeleCRM Backend — apps/tenants/admin.py

Django Admin (Unfold-themed) for Tenant and Domain management.
Accessible only to Django superusers at /superadmin/
"""
from django.conf import settings
from django.contrib import admin
from django.db.models import Count, Q
from django.utils import timezone
from django.utils.html import format_html, format_html_join
from unfold.admin import ModelAdmin, TabularInline
from unfold.decorators import action, display

from apps.core.constants import SubscriptionStatus
from apps.tenants.models import AIMinutesTopUp, Domain, Tenant


class DomainInline(TabularInline):
    """Show domains inline within Tenant detail view."""

    model = Domain
    extra = 1
    fields = ("domain", "is_primary")
    show_change_link = True
    tab = True  # its own tab on the workspace page


class AccessEndsFilter(admin.SimpleListFilter):
    """When a workspace's access runs out: the trial end, or the paid period's end."""

    title = "access ends"
    parameter_name = "ends"

    def lookups(self, request, model_admin):
        return [("blocked", "Ended or switched off"), ("expired", "Already ended"), ("7", "In 7 days"), ("14", "In 14 days"),
                ("30", "In 30 days"), ("none", "No end date")]

    def queryset(self, request, queryset):
        v = self.value()
        now = timezone.now()
        if v == "blocked":
            usable = Q(is_active=True, subscription_status__in=SubscriptionStatus.ACTIVE_STATUSES)
            return queryset.filter(~usable | Q(access_end__lt=now))
        if v == "expired":
            return queryset.filter(access_end__lt=now)
        if v in ("7", "14", "30"):
            return queryset.filter(access_end__gte=now, access_end__lte=now + timezone.timedelta(days=int(v)))
        if v == "none":
            return queryset.filter(access_end__isnull=True)
        return queryset


MODULE_SHORT = {"hrms": "HRMS", "erp_sales": "Sales & Billing", "recruitment": "Recruitment",
                "ai_suite": "AI", "outreach": "Outreach"}


def _initials(name: str) -> str:
    parts = [p for p in (name or "?").split() if p[:1].isalnum()]
    return "".join(p[0] for p in parts[:2]).upper() or "?"


def _meter(used, cap) -> str:
    """'12 / 20' with a thin bar; amber at 80 %, red when full."""
    if used is None:
        return format_html('<span class="text-base-400">—</span>')
    if not cap:
        return format_html('<span class="font-medium">{}</span> <span class="text-base-400">/ ∞</span>',
                           f"{used:,}")
    pct = min(100, round(used * 100 / cap))
    colour = "#dc2626" if pct >= 100 else "#d97706" if pct >= 80 else "var(--color-primary-600)"
    colour = colour if colour.startswith("#") else f"rgb({colour})"
    return format_html(
        '<div style="min-width:92px"><span class="font-medium">{}</span>'
        '<span class="text-base-400"> / {}</span>'
        '<div style="height:4px;border-radius:9px;background:rgba(127,127,127,.18);margin-top:4px">'
        '<div style="height:4px;border-radius:9px;width:{}%;background:{}"></div></div></div>',
        f"{used:,}", f"{cap:,}", pct, colour,
    )


class AIMinutesTopUpInline(TabularInline):
    """History of AI minutes added to this workspace (a tab on its page)."""

    model = AIMinutesTopUp
    extra = 0
    tab = True
    verbose_name_plural = "AI minute top-ups"
    fields = ("month", "minutes", "note", "added_by", "created_at")
    readonly_fields = ("added_by", "created_at")


@admin.register(Tenant)
class TenantAdmin(ModelAdmin):
    """
    Full Tenant management in the super admin panel.
    Supports bulk suspend/activate and plan assignment.
    """

    # The list: one line per workspace that answers "who, which plan, can
    # they use it, until when, how full are they, what extras do they have".
    list_display = [
        "workspace",
        "plan_col",
        "status_col",
        "access_until",
        "users_col",
        "leads_col",
        "addons_col",
        "created_col",
    ]
    list_filter = [
        AccessEndsFilter,
        "subscription_status",
        "plan",
        "is_active",
        "industry",
        "onboarding_completed",
    ]
    list_per_page = 25
    list_before_template = "admin/tenants/tenant_list_before.html"
    change_form_before_template = "admin/tenants/tenant_form_before.html"
    warn_unsaved_form = True
    actions_row = ["row_add_ai_minutes", "row_new_invoice", "row_new_quotation", "row_load_dispositions"]
    search_fields = [
        "company_name",
        "schema_name",
        "primary_contact_email",
        "primary_contact_phone",
        "gstin",
    ]
    readonly_fields = [
        "import_fields_link",
        "created_at",
        "updated_at",
        "total_agents",
        "total_leads",
        "total_calls_today",
        "whatsapp_media_used",
        "ai_minutes_used",
    ]

    def get_readonly_fields(self, request, obj=None):
        base = list(super().get_readonly_fields(request, obj))
        if obj is not None:
            # schema_name must not change after creation (would break PG schema)
            base.append("schema_name")
        return base

    def get_form(self, request, obj=None, change=False, **kwargs):
        form = super().get_form(request, obj, change=change, **kwargs)
        field = form.base_fields.get("plan")
        if field is not None:
            # Retired plans ("Inactive plans cannot be selected") were still
            # offered here. A tenant already on one keeps it in the list, so
            # its page still saves.
            from apps.plans.models import Plan

            keep = Q(is_active=True)
            if obj is not None and obj.plan_id:
                keep |= Q(pk=obj.plan_id)
            field.queryset = Plan.objects.filter(keep).order_by("sort_order")
        for name, rows in (("billing_address", 3), ("internal_notes", 5)):
            if name in form.base_fields:
                form.base_fields[name].widget.attrs["rows"] = rows
        return form
    ordering = ["-created_at"]
    inlines = [DomainInline, AIMinutesTopUpInline]
    # Buttons on one tenant's page.
    actions_detail = [
        "detail_add_ai_minutes", "detail_load_dispositions", "detail_send_welcome",
        "detail_new_invoice", "detail_new_quotation",
    ]
    actions = [
        "suspend_tenants", "activate_tenants", "reset_trial", "sync_subscriptions", "send_welcome_emails",
        "load_dispositions",
        "grant_hrms", "grant_erp_sales", "grant_recruitment", "grant_ai_suite", "grant_outreach",
        "revoke_hrms", "revoke_erp_sales", "revoke_recruitment", "revoke_ai_suite", "revoke_outreach",
    ]

    def get_urls(self):
        from django.urls import path

        return [
            path(
                "<int:tenant_id>/import-fields/",
                self.admin_site.admin_view(self.import_fields_view),
                name="tenants_tenant_import_fields",
            ),
            *super().get_urls(),
        ]

    @display(description="Import fields")
    def import_fields_link(self, obj):
        from django.urls import reverse

        # The add form has no tenant yet, and reversing with pk=None crashed
        # it with a 500. The fields can be edited once the tenant is saved.
        if obj is None or obj.pk is None:
            return "Save the tenant first"
        url = reverse("admin:tenants_tenant_import_fields", args=[obj.pk])
        return format_html('<a class="button" href="{}">Edit fields</a>', url)

    def import_fields_view(self, request, tenant_id):
        """
        The spreadsheet columns one client may map onto, edited from the
        platform panel rather than by the client.

        CustomField lives in the TENANT schema, which Django admin never
        enters on its own — hence schema_context around every read and write.
        """
        from django.contrib import messages
        from django.shortcuts import get_object_or_404, redirect, render
        from django.utils.text import slugify
        from django_tenants.utils import schema_context

        from apps.leads.models import CustomField
        from apps.tenants.models import Tenant

        tenant = get_object_or_404(Tenant, pk=tenant_id)

        if request.method == "POST":
            action = request.POST.get("action")
            if action == "lead_form":
                # Tenant is in the public schema — no schema_context needed.
                tenant.lead_form_settings = {
                    key: {
                        "show": bool(request.POST.get(f"{key}_show")),
                        "label": (request.POST.get(f"{key}_label") or "").strip()[:40],
                    }
                    for key in Tenant.LEAD_FORM_FIELDS
                }
                tenant.save(update_fields=["lead_form_settings"])
                messages.success(request, f"Lead form updated for {tenant.company_name}.")
                return redirect("admin:tenants_tenant_import_fields", tenant_id=tenant.pk)

            with schema_context(tenant.schema_name):
                if action == "add":
                    name = (request.POST.get("name") or "").strip()[:100]
                    if not name:
                        messages.error(request, "Give the field a label.")
                    else:
                        key = slugify(name).replace("-", "_")[:50] or "field"
                        base, n = key, 2
                        while CustomField.objects.filter(field_key=key).exists():
                            key = f"{base[:47]}_{n}"
                            n += 1
                        field_type = request.POST.get("field_type", "text")
                        # A dropdown with no options renders as an empty
                        # picker in the app — there was no way to give it any.
                        options = [
                            o.strip()[:100]
                            for o in (request.POST.get("options") or "").split(",")
                            if o.strip()
                        ] if field_type == "dropdown" else []
                        CustomField.objects.create(
                            name=name,
                            field_key=key,
                            field_type=field_type,
                            options=options,
                            is_required=bool(request.POST.get("is_required")),
                            sort_order=int(request.POST.get("sort_order") or 0),
                        )
                        messages.success(request, f'Added "{name}" for {tenant.company_name}.')

                elif action in ("toggle", "delete"):
                    field = CustomField.objects.filter(pk=request.POST.get("field_id")).first()
                    if field is None:
                        messages.error(request, "That field no longer exists.")
                    elif action == "toggle":
                        field.is_active = not field.is_active
                        field.save(update_fields=["is_active"])
                        messages.success(
                            request,
                            f'"{field.name}" is now {"active" if field.is_active else "switched off"}.',
                        )
                    else:
                        # Values captured on leads go with it — the confirm in
                        # the template says so before anyone gets here.
                        name = field.name
                        field.delete()
                        messages.success(request, f'Deleted "{name}".')

            return redirect("admin:tenants_tenant_import_fields", tenant_id=tenant.pk)

        with schema_context(tenant.schema_name):
            fields = list(CustomField.objects.order_by("sort_order", "name"))

        return render(request, "admin/tenant_import_fields.html", {
            **self.admin_site.each_context(request),
            "tenant": tenant,
            "fields": fields,
            "field_types": CustomField.FIELD_TYPES,
            "lead_form": [
                {"key": key, **value} for key, value in tenant.lead_form().items()
            ],
            "title": f"Import fields — {tenant.company_name}",
        })

    def save_model(self, request, obj, form, change):
        """
        Save the tenant, then make access, subscription and plan agree.

        Turning a tenant off from this form (unticking "Is active", or setting
        the status to Suspended / Cancelled / Past due / Paused) used to change
        that one field only. The middleware then found the subscription still
        "active" and let everyone in, and saving the plan re-saved that active
        subscription, whose signal flipped the tenant back to "active".
        """
        before = (
            Tenant.objects.filter(pk=obj.pk).values("is_active", "subscription_status").first()
            if change else None
        )
        super().save_model(request, obj, form, change)
        if obj.schema_name == "public":
            return

        from apps.plans.models import Subscription

        active = SubscriptionStatus.ACTIVE_STATUSES
        blocked = (not obj.is_active) or obj.subscription_status not in active
        was_blocked = bool(before) and (
            not before["is_active"] or before["subscription_status"] not in active
        )

        if blocked:
            fields = []
            if obj.is_active:
                obj.is_active = False
                fields.append("is_active")
            if obj.subscription_status in active:
                obj.subscription_status = SubscriptionStatus.SUSPENDED
                fields.append("subscription_status")
            if not obj.suspension_kind:
                obj.suspension_kind = Tenant.SUSPENDED_ADMIN
                fields.append("suspension_kind")
            if not was_blocked:
                obj.internal_notes += (
                    f"\n[SUSPENDED {timezone.now().date()}] From the tenant form by {request.user.email}"
                )
                fields.append("internal_notes")
            if fields:
                Tenant.objects.filter(pk=obj.pk).update(**{f: getattr(obj, f) for f in fields})
            obj._sync_subscriptions()
        elif was_blocked:
            # Switched back on from the form: same as the Activate action,
            # keeping the status chosen here (Trial or Active).
            Tenant.objects.filter(pk=obj.pk).update(suspension_kind="")
            obj.suspension_kind = ""
            obj._sync_subscriptions(obj.subscription_status)

        if obj.plan:
            # Plan changes go onto the latest subscription with update(), so
            # the subscription→tenant signal can't overwrite the status.
            latest = Subscription.objects.filter(tenant=obj).order_by("-pk").first()
            if latest is None:
                Subscription.objects.create(
                    tenant=obj, plan=obj.plan, status=obj.subscription_status,
                    trial_end=obj.trial_ends_at,
                )
            elif latest.plan_id != obj.plan_id:
                Subscription.objects.filter(pk=latest.pk).update(plan=obj.plan)

        obj.invalidate_access_cache()

    def delete_model(self, request, obj):
        """Delete one tenant — and drop its schema (Tenant.delete)."""
        obj.delete()

    def delete_queryset(self, request, queryset):
        """
        "Delete selected tenants" called QuerySet.delete(), which skips
        Tenant.delete() — so the schema was never dropped. One at a time.
        """
        for tenant in queryset.exclude(schema_name="public"):
            tenant.delete()

    @action(description="Sync Plan to Subscription table")
    def sync_subscriptions(self, request, queryset):
        """Forces the Subscription table to match the Tenant's assigned Plan."""
        from apps.plans.models import Subscription
        from apps.core.middleware import TenantFeatureFlagMiddleware
        
        count = 0
        for tenant in queryset.exclude(schema_name="public"):
            if not tenant.plan:
                continue
                
            sub = Subscription.objects.filter(
                tenant=tenant, 
                status__in=SubscriptionStatus.ACTIVE_STATUSES
            ).first()
            
            if sub:
                # update(): saving it re-ran the signal that copies the
                # subscription's status onto the tenant.
                Subscription.objects.filter(pk=sub.pk).update(plan=tenant.plan)
            elif tenant.can_use_platform:
                # A suspended tenant gets no new usable subscription here.
                Subscription.objects.create(
                    tenant=tenant,
                    plan=tenant.plan,
                    status=tenant.subscription_status,
                    trial_end=tenant.trial_ends_at
                )
            
            TenantFeatureFlagMiddleware.invalidate_cache(tenant.schema_name)
            count += 1
            
        self.message_user(request, f"✅ Synced subscriptions for {count} tenant(s).")

    # ---- Default call outcomes ------------------------------------------

    def _load_dispositions(self, tenant) -> dict:
        from django_tenants.utils import schema_context

        from apps.calls.disposition_defaults import upgrade_dispositions
        from apps.calls.models import CallDisposition

        with schema_context(tenant.schema_name):
            before = CallDisposition.objects.count()
            upgrade_dispositions(CallDisposition)
            after = CallDisposition.objects.count()
        return {"before": before, "after": after}

    @action(description="Load default call dispositions")
    def load_dispositions(self, request, queryset):
        """Add any missing default call outcomes. Existing and custom ones are kept."""
        from django.contrib import messages

        done = []
        for tenant in queryset.exclude(schema_name="public"):
            try:
                r = self._load_dispositions(tenant)
                done.append(f"{tenant.schema_name} ({r['after'] - r['before']} added, {r['after']} total)")
            except Exception as exc:  # noqa: BLE001
                self.message_user(request, f"❌ {tenant.schema_name}: {exc}", level=messages.ERROR)
        if done:
            self.message_user(request, "✅ Default call dispositions loaded: " + ", ".join(done))

    @action(description="Load default dispositions", url_path="load-dispositions")
    def detail_load_dispositions(self, request, object_id):
        from django.shortcuts import redirect

        self.load_dispositions(request, Tenant.objects.filter(pk=object_id))
        return redirect("admin:tenants_tenant_change", object_id)

    @action(description="Send welcome email", url_path="send-welcome")
    def detail_send_welcome(self, request, object_id):
        from django.shortcuts import redirect

        self.send_welcome_emails(request, Tenant.objects.filter(pk=object_id))
        return redirect("admin:tenants_tenant_change", object_id)

    @action(description="New invoice", url_path="new-invoice")
    def detail_new_invoice(self, request, object_id):
        from django.shortcuts import redirect
        from django.urls import reverse

        return redirect(f"{reverse('admin:billing_invoice_add')}?tenant={object_id}")

    @action(description="New quotation", url_path="new-quotation")
    def detail_new_quotation(self, request, object_id):
        from django.shortcuts import redirect
        from django.urls import reverse

        return redirect(f"{reverse('admin:billing_quotation_add')}?tenant={object_id}")

    @action(description="Send / Resend Welcome Email")
    def send_welcome_emails(self, request, queryset):
        """
        Manually trigger the welcome email for selected tenants.
        If an admin agent already exists, resets their password to a new temporary one
        (only if they haven't set their own password yet, i.e. must_change_password=True).
        """
        from apps.tenants.signals import _create_default_tenant_admin, _generate_temp_password
        from apps.tenants.tasks import send_tenant_welcome_email
        from django.db import connection
        from django.contrib import messages
        
        count = 0
        for tenant in queryset.exclude(schema_name="public"):
            if not tenant.primary_contact_email:
                continue
                
            previous_schema = connection.schema_name
            temp_password = None
            
            try:
                connection.set_schema(tenant.schema_name)
                from apps.authentication.models import Agent
                
                admin_agent = Agent.objects.filter(is_tenant_admin=True).first()
                temp_password = getattr(settings, "DEFAULT_TENANT_PASSWORD", "Admin@123456")
                if not admin_agent:
                    # Admin doesn't exist, create it
                    _create_default_tenant_admin(tenant)
                elif admin_agent.must_change_password:
                    # Still on the first-login password: re-issue it.
                    admin_agent.set_password(temp_password)
                    admin_agent.save(update_fields=["password"])
                else:
                    # They have set their own password. Resending used to
                    # reset it to the default — locking a working admin out
                    # and putting a well-known password on the account.
                    temp_password = ""

                # Queue the email
                send_tenant_welcome_email.apply_async(
                    kwargs={
                        "tenant_id": tenant.pk,
                        "temp_password": temp_password,
                    },
                    queue="notifications",
                )
                count += 1
                        
            except Exception as e:
                self.message_user(request, f"❌ Failed to process {tenant.schema_name}: {e}", level=messages.ERROR)
                continue
            finally:
                connection.set_schema(previous_schema)
            
        self.message_user(request, f"✅ Queued welcome emails for {count} tenant(s).", level=messages.SUCCESS)

    # Tabs on a workspace's page (Unfold: a fieldset with the "tab" class).
    fieldsets = (
        (
            "Company",
            {
                "classes": ["tab"],
                "fields": (
                    ("company_name", "schema_name"),
                    ("industry", "gstin"),
                    ("primary_contact_name", "primary_contact_email", "primary_contact_phone"),
                    "billing_address",
                    ("city", "state", "pincode"),
                    "logo",
                ),
            },
        ),
        (
            "Plan & limits",
            {
                "classes": ["tab"],
                "fields": (
                    ("plan", "subscription_status"),
                    ("trial_ends_at", "is_active"),
                    ("max_agents_override", "max_leads_override", "max_queues_override"),
                    ("ai_minutes_override", "ai_minutes_used"),
                    ("whatsapp_media_storage_gb", "whatsapp_media_used"),
                ),
                "description": "Overrides beat the plan for this workspace only. Leave them blank to use the plan's numbers.",
            },
        ),
        (
            "AI",
            {
                "classes": ["tab"],
                "fields": ("ai_transcription_provider", "ai_summary_provider", "ai_call_language"),
                "description": (
                    "Leave the providers on “Platform default” to use System → AI Providers. "
                    "Pick one here to put just this tenant on another service — e.g. Sarvam for "
                    "a client whose calls are in Tamil. The call language is also editable by the "
                    "tenant's admin in their own Settings."
                ),
            },
        ),
        (
            "Setup",
            {
                "classes": ["tab"],
                "fields": (
                    "import_fields_link",
                    ("onboarding_completed", "onboarding_step"),
                    ("primary_color", "custom_domain"),
                    ("timezone", "language_preference"),
                ),
                "description": (
                    "Import fields: the spreadsheet columns this client can map onto, on top of the "
                    "standard ones. Only this panel can change them."
                ),
            },
        ),
        (
            "Notes & history",
            {
                "classes": ["tab"],
                "fields": ("internal_notes", ("created_at", "updated_at")),
            },
        ),
    )

    # ---- List columns ----------------------------------------

    def changelist_view(self, request, extra_context=None):
        from apps.superadmin.dashboard import tenant_usage

        self._usage = tenant_usage()  # one cached read for the whole page
        extra_context = {**(extra_context or {}), "tenant_summary": self._summary()}
        return super().changelist_view(request, extra_context=extra_context)

    def _summary(self) -> list[dict]:
        """The chips above the list; each one opens the list filtered to it."""
        from django.urls import reverse

        base = reverse("admin:tenants_tenant_changelist")
        qs = self.get_queryset(None)
        now = timezone.now()
        usable = Q(is_active=True, subscription_status__in=SubscriptionStatus.ACTIVE_STATUSES)
        return [
            {"label": "All workspaces", "n": qs.count(), "url": base, "tone": "base"},
            {"label": "Paying", "n": qs.filter(usable, subscription_status=SubscriptionStatus.ACTIVE).count(),
             "url": f"{base}?subscription_status__exact=active&is_active__exact=1", "tone": "green"},
            {"label": "On trial", "n": qs.filter(usable, subscription_status=SubscriptionStatus.TRIAL).count(),
             "url": f"{base}?subscription_status__exact=trial&is_active__exact=1", "tone": "blue"},
            {"label": "Ending in 14 days",
             "n": qs.filter(usable, access_end__gte=now, access_end__lte=now + timezone.timedelta(days=14)).count(),
             "url": f"{base}?ends=14", "tone": "amber"},
            {"label": "Ended / switched off", "n": qs.exclude(usable).count() + qs.filter(usable, access_end__lt=now).count(),
             "url": f"{base}?ends=blocked", "tone": "red"},
        ]

    def change_view(self, request, object_id, form_url="", extra_context=None):
        extra_context = extra_context or {}
        try:
            tenant = self.get_queryset(request).filter(pk=object_id).first()
            if tenant is not None:
                extra_context["tenant_card"] = self._card(tenant)
        except Exception:  # noqa: BLE001 — the summary card must never block editing
            pass
        return super().change_view(request, object_id, form_url, extra_context)

    def _card(self, t) -> dict:
        from apps.superadmin.dashboard import tenant_usage

        use = tenant_usage().get(t.schema_name)
        cap = t.agent_limit()
        lead_cap = t.max_leads_override if t.max_leads_override is not None else getattr(t.plan, "max_leads", None)
        status = self.status_col(t)
        end, end_note, end_tone = None, "", ""
        if getattr(t, "access_end", None):
            end = timezone.localtime(t.access_end).strftime("%d %b %Y")
            days = (timezone.localtime(t.access_end).date() - timezone.localdate()).days
            end_note = f"ended {-days} days ago" if days < 0 else "ends today" if days == 0 else f"{days} days left"
            end_tone = "bad" if days <= 7 else "warn" if days <= 14 else "ok"
        now = timezone.now()
        mods = sorted({MODULE_SHORT.get(e.module_key, e.module_key) for e in t.entitlements.all()
                       if e.module_key and e.is_enabled and not (e.expires_at and e.expires_at <= now)})
        return {
            "plan": t.plan.name if t.plan else "No plan",
            "price": (f"₹{t.plan.price_yearly:,.0f} a year" if t.plan and t.plan.price_yearly else "custom price"),
            "status": status,
            "status_tone": "ok" if status == "Active" else "bad" if status in ("Switched off", "Ended", "Cancelled", "Suspended") else "warn",
            "since": f"created {timezone.localtime(t.created_at):%d %b %Y}" if t.created_at else "",
            "end": end, "end_note": end_note, "end_tone": end_tone,
            "users": f"{use[0]:,} / {cap:,}" if use and cap else (f"{use[0]:,}" if use else "—"),
            "users_note": "own limit (override)" if t.max_agents_override is not None else "plan limit",
            "leads": f"{use[1]:,} / {lead_cap:,}" if use and lead_cap else (f"{use[1]:,}" if use else "—"),
            "calls": f"{use[2]:,} calls today" if use else "",
            "addons": ", ".join(mods),
            "ai": self._ai_card(t),
        }

    def _ai_card(self, t) -> dict:
        from django_tenants.utils import schema_context

        from apps.ai import minutes

        try:
            with schema_context(t.schema_name):
                st = minutes.state(t)
        except Exception:  # noqa: BLE001
            return {"value": "—", "note": ""}
        if st["allowance"] is None:
            return {"value": f"{st['used']:,} used", "note": "unlimited (no number set)", "tone": "warn"}
        return {"value": f"{st['used']:,} / {st['allowance']:,}",
                "note": f"+{st['added']:,} added this month" if st["added"] else "this month",
                "tone": "bad" if st["used"] >= st["allowance"] else ""}

    def _use(self, obj):
        return getattr(self, "_usage", {}).get(obj.schema_name)

    @display(description="Workspace", header=True, ordering="company_name")
    def workspace(self, obj):
        sub = " · ".join(x for x in (obj.schema_name, obj.primary_contact_email or obj.primary_contact_phone) if x)
        return [obj.company_name or obj.schema_name, sub, _initials(obj.company_name or obj.schema_name)]

    @display(description="Plan", ordering="plan__sort_order")
    def plan_col(self, obj):
        if not obj.plan:
            return format_html('<span class="text-base-400">No plan</span>')
        price = f"₹{obj.plan.price_yearly:,.0f}/yr" if obj.plan.price_yearly else "custom price"
        return format_html('<div class="font-medium">{}</div><div class="text-xs text-base-500">{}</div>',
                           obj.plan.name, price)

    @display(description="Status", ordering="subscription_status", label={
        "Active": "success", "Trial": "info", "Past due": "warning", "Paused": "default",
        "Cancelled": "danger", "Suspended": "danger", "Switched off": "danger", "Ended": "danger",
    })
    def status_col(self, obj):
        if not obj.is_active:
            return "Switched off"
        end = getattr(obj, "access_end", None)
        if end and end < timezone.now() and obj.subscription_status in SubscriptionStatus.ACTIVE_STATUSES:
            return "Ended"
        return obj.get_subscription_status_display()

    @display(description="Access until", ordering="access_end")
    def access_until(self, obj):
        end = getattr(obj, "access_end", None)
        if not end:
            return format_html('<span class="text-base-400">—</span>')
        days = (timezone.localtime(end).date() - timezone.localdate()).days
        if days < 0:
            chip, bg, fg = f"{-days}d ago", "rgba(220,38,38,.12)", "#dc2626"
        elif days <= 7:
            chip, bg, fg = f"{days}d left", "rgba(220,38,38,.12)", "#dc2626"
        elif days <= 14:
            chip, bg, fg = f"{days}d left", "rgba(217,119,6,.14)", "#d97706"
        else:
            chip, bg, fg = f"{days}d left", "rgba(5,150,105,.12)", "#059669"
        return format_html(
            '<div class="whitespace-nowrap">{}</div>'
            '<span style="display:inline-block;margin-top:2px;padding:1px 7px;border-radius:99px;'
            'font-size:11px;font-weight:600;background:{};color:{}">{}</span>',
            timezone.localtime(end).strftime("%d %b %Y"), bg, fg, chip,
        )

    @display(description="Users")
    def users_col(self, obj):
        u = self._use(obj)
        return _meter(u[0] if u else None, obj.agent_limit())

    @display(description="Leads")
    def leads_col(self, obj):
        u = self._use(obj)
        cap = obj.max_leads_override if obj.max_leads_override is not None else getattr(obj.plan, "max_leads", None)
        return _meter(u[1] if u else None, cap or None)

    @display(description="Add-ons")
    def addons_col(self, obj):
        now = timezone.now()
        mods = sorted({e.module_key for e in obj.entitlements.all()
                       if e.module_key and e.is_enabled and not (e.expires_at and e.expires_at <= now)})
        if not mods:
            return format_html('<span class="text-base-400">—</span>')
        return format_html_join(
            " ", '<span style="display:inline-block;margin:1px 0;padding:1px 7px;border-radius:99px;font-size:11px;'
            'font-weight:600;background:rgba(var(--color-primary-500),.12);color:rgb(var(--color-primary-600))">{}</span>',
            ((MODULE_SHORT.get(m, m),) for m in mods),
        )

    @display(description="Created", ordering="created_at")
    def created_col(self, obj):
        return timezone.localtime(obj.created_at).strftime("%d %b %Y") if obj.created_at else "—"

    # ---- AI minutes top-up ------------------------------------

    @action(description="Add AI minutes", url_path="add-ai-minutes")
    def detail_add_ai_minutes(self, request, object_id):
        return self._add_ai_minutes(request, object_id)

    @action(description="Add AI minutes", url_path="row-add-ai-minutes")
    def row_add_ai_minutes(self, request, object_id):
        return self._add_ai_minutes(request, object_id)

    def _add_ai_minutes(self, request, object_id):
        from datetime import date

        from django.contrib import messages
        from django.shortcuts import get_object_or_404, redirect, render
        from django.urls import reverse
        from django_tenants.utils import schema_context

        from apps.ai import minutes

        tenant = get_object_or_404(Tenant, pk=object_id)
        today = timezone.localdate()
        nxt = date(today.year + (today.month == 12), today.month % 12 + 1, 1)
        months = [(today.strftime("%Y-%m"), today.strftime("%B %Y") + " (this month)"),
                  (nxt.strftime("%Y-%m"), nxt.strftime("%B %Y"))]
        form = {"minutes": "", "month": months[0][0], "note": ""}
        error = ""
        if request.method == "POST":
            form = {k: (request.POST.get(k) or "").strip() for k in form}
            try:
                n = int(form["minutes"])
                if not 1 <= n <= 1_000_000:
                    raise ValueError
            except ValueError:
                error = "Enter a whole number of minutes (1 or more)."
            else:
                month = form["month"] if form["month"] in dict(months) else months[0][0]
                AIMinutesTopUp.objects.create(tenant=tenant, minutes=n, month=month, note=form["note"][:200],
                                              added_by=str(request.user)[:150])
                messages.success(request, f"✅ Added {n:,} AI minutes to {tenant.company_name} for {dict(months)[month]}.")
                return redirect("admin:tenants_tenant_change", tenant.pk)

        with schema_context(tenant.schema_name):
            try:
                st = minutes.state(tenant)
            except Exception:  # noqa: BLE001 — a schema without the AI tables still gets the form
                st = {"allowance": None, "plan_allowance": minutes.base_allowance(tenant),
                      "added": minutes.added(tenant), "used": 0}
        return render(request, "admin/tenants/add_ai_minutes.html", {
            **self.admin_site.each_context(request),
            "title": f"Add AI minutes — {tenant.company_name}",
            "tenant": tenant, "form": form, "error": error, "months": months,
            "base": st["plan_allowance"], "added": st["added"], "used": st["used"], "allowance": st["allowance"],
            "base_source": "own override" if tenant.ai_minutes_override is not None else "plan",
            "history": AIMinutesTopUp.objects.filter(tenant=tenant)[:12],
            "change_url": reverse("admin:tenants_tenant_change", args=[tenant.pk]),
        })

    def save_formset(self, request, form, formset, change):
        instances = formset.save(commit=False)
        for obj in formset.deleted_objects:
            obj.delete()
        for obj in instances:
            if isinstance(obj, AIMinutesTopUp) and not obj.added_by:
                obj.added_by = str(request.user)[:150]
            obj.save()
        formset.save_m2m()

    # Row menu (⋮) on the list.
    @action(description="New invoice", url_path="row-new-invoice")
    def row_new_invoice(self, request, object_id):
        return self.detail_new_invoice(request, object_id)

    @action(description="New quotation", url_path="row-new-quotation")
    def row_new_quotation(self, request, object_id):
        return self.detail_new_quotation(request, object_id)

    @action(description="Load default dispositions", url_path="row-load-dispositions")
    def row_load_dispositions(self, request, object_id):
        from django.shortcuts import redirect

        self.load_dispositions(request, Tenant.objects.filter(pk=object_id))
        return redirect("admin:tenants_tenant_changelist")

    # ---- Custom Display Columns ----------------------------

    @display(description="Company", ordering="company_name")
    def company_name_display(self, obj):
        return format_html(
            '<strong>{}</strong><br><small style="color:#888">{}</small>',
            obj.company_name,
            obj.schema_name,
        )

    @display(description="Status", ordering="subscription_status")
    def subscription_status_badge(self, obj):
        colors = {
            SubscriptionStatus.TRIAL: "#F59E0B",
            SubscriptionStatus.ACTIVE: "#10B981",
            SubscriptionStatus.PAST_DUE: "#EF4444",
            SubscriptionStatus.PAUSED: "#6B7280",
            SubscriptionStatus.CANCELLED: "#EF4444",
            SubscriptionStatus.SUSPENDED: "#DC2626",
        }
        color = colors.get(obj.subscription_status, "#6B7280")
        return format_html(
            '<span style="background:{};color:#fff;padding:2px 8px;'
            'border-radius:4px;font-size:11px;font-weight:600">{}</span>',
            color,
            obj.get_subscription_status_display(),
        )

    @display(description="Plan")
    def plan_name(self, obj):
        if obj.plan:
            return obj.plan.name
        return format_html('<span style="color:#9CA3AF">—</span>')

    @display(description="Agent Cap")
    def agent_cap(self, obj):
        """
        The seat limit this tenant is actually held to, and where it comes
        from. A super admin raising a cap needs to see at a glance whether
        this customer is on the plan's number or their own.
        """
        limit = obj.agent_limit()
        if limit is None:
            return format_html('<span style="color:#9CA3AF">unlimited</span>')

        if obj.max_agents_override is not None:
            return format_html(
                '<span style="font-weight:600">{}</span>'
                '<span style="color:#F59E0B"> override</span>',
                limit,
            )
        return format_html('<span>{}</span>', limit)

    @display(description="WhatsApp media used")
    def ai_minutes_used(self, obj):
        """This month's AI minutes against the allowance, read from the tenant's schema."""
        if obj is None or not obj.pk or obj.schema_name == "public":
            return "—"
        try:
            from django_tenants.utils import schema_context

            from apps.ai import minutes

            with schema_context(obj.schema_name):
                st = minutes.state(obj)
        except Exception:  # noqa: BLE001 — a display helper must not break the page
            return "—"
        if st["allowance"] is None:
            return f"{st['used']} min this month (unlimited — no monthly number on the plan or override)"
        extra = f" ({st['plan_allowance']} monthly + {st['added']} added)" if st["added"] else ""
        return f"{st['used']} of {st['allowance']} min this month{extra}"

    ai_minutes_used.short_description = "AI minutes used"

    def whatsapp_media_used(self, obj):
        """Saved WhatsApp media against the add-on's GB, read from the tenant's schema."""
        if obj is None or not obj.pk or obj.schema_name == "public":
            return "—"
        try:
            from django_tenants.utils import schema_context

            from apps.communications import wa_media

            with schema_context(obj.schema_name):
                st = wa_media.state()
        except Exception:  # noqa: BLE001 — a display helper must not break the page
            return "—"
        if not st["enabled"]:
            return "Add-on not bought"
        used_gb = st["used_bytes"] / wa_media.GIB
        return f"{used_gb:.2f} GB of {st['limit_bytes'] // wa_media.GIB} GB"

    @display(description="Trial Days")
    def trial_days_left(self, obj):
        if not obj.is_trial:
            return "—"
        days = obj.trial_days_remaining
        color = "#EF4444" if days <= 3 else "#F59E0B" if days <= 7 else "#10B981"
        return format_html(
            '<span style="color:{};font-weight:600">{} days</span>', color, days
        )

    @display(description="Active", boolean=True)
    def is_active_badge(self, obj):
        return obj.is_active

    # ---- Bulk Actions --------------------------------------

    @action(description="Suspend selected tenants")
    def suspend_tenants(self, request, queryset):
        count = 0
        for tenant in queryset.exclude(schema_name="public"):
            tenant.suspend(reason=f"Suspended by super admin: {request.user.email}")
            count += 1
        self.message_user(request, f"✅ {count} tenant(s) suspended.")

    @action(description="Activate selected tenants")
    def activate_tenants(self, request, queryset):
        count = 0
        for tenant in queryset.exclude(schema_name="public"):
            tenant.activate()
            count += 1
        self.message_user(request, f"✅ {count} tenant(s) activated.")

    @action(description="Reset trial (14 days)")
    def reset_trial(self, request, queryset):
        count = 0
        for tenant in queryset.exclude(schema_name="public"):
            tenant.set_trial(days=14)
            count += 1
        self.message_user(request, f"✅ Trial reset for {count} tenant(s).")

    # ---- Add-on modules -------------------------------------------
    # One click per company instead of one Tenant Entitlement row per feature
    # (5 for HRMS, 5 for Sales & Billing, 4 for Recruitment): a row left out
    # left one screen of the module locked.

    def _grant(self, request, queryset, module):
        from apps.core.constants import ModuleKey
        from apps.plans.models import TenantEntitlement

        label = dict(ModuleKey.CHOICES).get(module, module)
        names = []
        for tenant in queryset.exclude(schema_name="public"):
            TenantEntitlement.grant_module(tenant, module, note=f"Granted by {request.user}")
            names.append(tenant.company_name or tenant.schema_name)
        self.message_user(request, f"✅ {label} add-on switched on for: {', '.join(names) or 'nobody'}.")

    def _revoke(self, request, queryset, module):
        from apps.core.constants import ModuleKey
        from apps.plans.models import TenantEntitlement

        label = dict(ModuleKey.CHOICES).get(module, module)
        names = []
        for tenant in queryset.exclude(schema_name="public"):
            if TenantEntitlement.revoke_module(tenant, module):
                names.append(tenant.company_name or tenant.schema_name)
        self.message_user(
            request,
            f"{label} add-on removed from: {', '.join(names)}. Their plan's own features are unchanged."
            if names else f"None of the selected tenants had the {label} add-on.",
        )

    @action(description="Add-on: switch on HRMS")
    def grant_hrms(self, request, queryset):
        self._grant(request, queryset, "hrms")

    @action(description="Add-on: switch on Sales & Billing (ERP)")
    def grant_erp_sales(self, request, queryset):
        self._grant(request, queryset, "erp_sales")

    @action(description="Add-on: switch on Recruitment")
    def grant_recruitment(self, request, queryset):
        self._grant(request, queryset, "recruitment")

    @action(description="Add-on: switch on AI Suite")
    def grant_ai_suite(self, request, queryset):
        self._grant(request, queryset, "ai_suite")

    @action(description="Add-on: switch on Outreach (Inbox, Communications, Bulk Campaigns, Workflows)")
    def grant_outreach(self, request, queryset):
        self._grant(request, queryset, "outreach")

    @action(description="Add-on: remove Outreach")
    def revoke_outreach(self, request, queryset):
        self._revoke(request, queryset, "outreach")

    @action(description="Add-on: remove HRMS")
    def revoke_hrms(self, request, queryset):
        self._revoke(request, queryset, "hrms")

    @action(description="Add-on: remove Sales & Billing (ERP)")
    def revoke_erp_sales(self, request, queryset):
        self._revoke(request, queryset, "erp_sales")

    @action(description="Add-on: remove Recruitment")
    def revoke_recruitment(self, request, queryset):
        self._revoke(request, queryset, "recruitment")

    @action(description="Add-on: remove AI Suite")
    def revoke_ai_suite(self, request, queryset):
        self._revoke(request, queryset, "ai_suite")

    def get_queryset(self, request):
        from django.db.models import Case, DateTimeField, OuterRef, Prefetch, Subquery, When

        from apps.plans.models import Subscription, TenantEntitlement

        paid_until = Subquery(
            Subscription.objects.filter(tenant=OuterRef("pk"), status__in=SubscriptionStatus.ACTIVE_STATUSES)
            .exclude(current_period_end__isnull=True)
            .order_by("-current_period_end").values("current_period_end")[:1]
        )
        qs = Tenant.objects.all() if request is None else super().get_queryset(request)
        return (
            qs.exclude(schema_name="public")
            .select_related("plan")
            .annotate(access_end=Case(
                When(subscription_status=SubscriptionStatus.TRIAL, then="trial_ends_at"),
                default=paid_until, output_field=DateTimeField(),
            ))
            .prefetch_related(Prefetch("entitlements", queryset=TenantEntitlement.objects.exclude(module_key="")))
        )


@admin.register(Domain)
class DomainAdmin(ModelAdmin):
    """Manage domain-to-tenant mappings."""

    list_display = ["domain", "tenant_name", "is_primary"]
    list_filter = ["is_primary"]
    search_fields = ["domain", "tenant__company_name", "tenant__schema_name"]
    raw_id_fields = ["tenant"]

    @display(description="Tenant")
    def tenant_name(self, obj):
        return obj.tenant.company_name
