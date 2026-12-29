"""
Super admin: invoices, quotations, the catalogue and billing settings.

On an invoice or quotation page:
  • pick a workspace (or type any customer) — its billing details fill in
  • add lines from the catalogue (plans, add-ons, extra users/leads) or by hand,
    each with its own discount %, plus a discount on the whole document
  • record payments (part payments too) — status and balance follow
  • Preview / PDF / Send e-mail / Duplicate / Convert to invoice at the top
"""
from django import forms
from django.contrib import admin, messages
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.html import format_html
from unfold.admin import ModelAdmin, TabularInline
from unfold.decorators import action, display

from apps.billing import services
from apps.billing.gst import inr
from apps.billing.models import (
    BillingDocument, BillingProfile, CatalogItem, DocumentEmail, DocumentLine, Invoice, Payment, Quotation,
)


# ---- Settings (one row) ---------------------------------------------------

class BillingProfileForm(forms.ModelForm):
    smtp_json = forms.CharField(
        required=False, label="Own mail server (optional)",
        widget=forms.Textarea(attrs={"rows": 4}),
        help_text='{"host": "smtp.gmail.com", "port": 587, "username": "billing@…", "password": "app password", '
                  '"use_tls": true}. Leave the password as ••••••  to keep the saved one. Blank = platform mail.')

    class Meta:
        model = BillingProfile
        exclude = ("smtp",)

    def __init__(self, *args, **kwargs):
        import json

        super().__init__(*args, **kwargs)
        saved = self.instance.smtp or {}
        if saved:
            shown = {k: ("••••••" if k == "password" and v else v) for k, v in saved.items()}
            self.fields["smtp_json"].initial = json.dumps(shown)

    def clean_smtp_json(self):
        import json

        raw = (self.cleaned_data.get("smtp_json") or "").strip()
        if not raw:
            return {}
        try:
            data = json.loads(raw)
        except ValueError as exc:
            raise forms.ValidationError(f"Not valid JSON: {exc}")
        if not isinstance(data, dict) or not data.get("host"):
            raise forms.ValidationError('Give at least "host".')
        if data.get("password") == "••••••":
            data["password"] = (self.instance.smtp or {}).get("password", "")
        return data

    def save(self, commit=True):
        self.instance.smtp = self.cleaned_data.get("smtp_json") or {}
        return super().save(commit)


@admin.register(BillingProfile)
class BillingProfileAdmin(ModelAdmin):
    form = BillingProfileForm
    fieldsets = (
        ("Company", {"fields": ("legal_name", "brand_name", "logo", "address_line1", "address_line2",
                                "city_state_pin", "state_code", "gstin", "pan", "phone", "website")}),
        ("Tax & numbering", {"fields": ("sac_code", "gst_rate", "invoice_prefix", "quotation_prefix",
                                        "invoice_due_days", "quotation_valid_days")}),
        ("Bank details (printed on invoices)", {"fields": ("bank_beneficiary", "bank_name", "bank_account_number",
                                                           "bank_ifsc", "bank_branch", "upi_id")}),
        ("Wording", {"fields": ("invoice_declaration", "quotation_terms", "footer_note")}),
        ("E-mail", {"fields": ("email_from", "email_from_name", "email_reply_to", "email_bcc", "smtp_json",
                               "invoice_email_subject", "quotation_email_subject", "email_message"),
                    "description": "Placeholders: {number} {company} {customer} {total} {balance} {due} {doc}"}),
        ("Layout (advanced)", {"fields": ("template_html",), "classes": ("collapse",),
                               "description": "Paste your own HTML (Django template) to change the design. "
                                              "Blank = the built-in layout. Use Preview on any invoice to check."}),
    )

    def has_add_permission(self, request):
        return not BillingProfile.objects.exists()

    def has_delete_permission(self, request, obj=None):
        return False

    def changelist_view(self, request, extra_context=None):
        BillingProfile.get()
        return redirect("admin:billing_billingprofile_change", 1)


@admin.register(CatalogItem)
class CatalogItemAdmin(ModelAdmin):
    list_display = ("name", "kind", "price", "unit", "plan", "is_active", "sort_order")
    list_editable = ("is_active", "sort_order")
    list_filter = ("kind", "is_active")
    search_fields = ("name", "description")

    @display(description="Price")
    def price(self, obj):
        return f"₹{inr(obj.unit_price)}"


# ---- Invoices & quotations ---------------------------------------------------

class LineInline(TabularInline):
    model = DocumentLine
    extra = 1
    fields = ("item", "description", "unit_price", "quantity", "unit", "discount_percent", "line_total")
    readonly_fields = ("line_total",)

    def get_formset(self, request, obj=None, **kwargs):
        formset = super().get_formset(request, obj, **kwargs)
        fields = formset.form.base_fields
        item = fields.get("item")
        if item is not None and hasattr(item.widget, "widget"):
            item.widget = item.widget.widget  # a plain picker, without the edit/add/view/delete buttons
            item.queryset = CatalogItem.objects.filter(is_active=True)
            item.label_from_instance = lambda i: f"{i.name} (₹{inr(i.unit_price)}/{i.unit})"
        widths = {"item": "230px", "description": "320px", "unit_price": "110px", "quantity": "70px",
                  "unit": "100px", "discount_percent": "70px"}
        for name, width in widths.items():
            if name in fields:
                fields[name].widget.attrs["style"] = f"min-width:{width}"
        return formset
    verbose_name = "Line"
    verbose_name_plural = "Lines — pick from the catalogue or type your own (price 0 + catalogue item = its usual price)"

    @display(description="Amount (₹)")
    def line_total(self, obj):
        return inr(obj.amount) if obj and obj.pk else "—"


class PaymentInline(TabularInline):
    model = Payment
    extra = 0
    fields = ("paid_on", "amount", "mode", "reference", "note")
    verbose_name_plural = "Payments received (part payments too)"


class EmailInline(TabularInline):
    model = DocumentEmail
    extra = 0
    can_delete = False
    fields = ("sent_at", "to", "cc", "subject", "ok", "error", "sent_by")
    readonly_fields = fields
    verbose_name_plural = "E-mails sent"

    def has_add_permission(self, request, obj=None):
        return False


class DocumentAdminBase(ModelAdmin):
    KIND = BillingDocument.INVOICE
    list_display = ("number", "customer_name", "issue_date", "due_date", "total", "balance", "status_badge",
                    "sent_at")
    list_filter = ("status", "issue_date")
    search_fields = ("number", "customer_name", "customer_email", "tenant__schema_name", "tenant__company_name")
    autocomplete_fields = ("tenant",)
    readonly_fields = ("number", "totals_box", "converted_from", "sent_at", "created_by")
    date_hierarchy = "issue_date"
    actions_detail = ["detail_preview", "detail_pdf", "detail_send", "detail_duplicate"]

    def get_fieldsets(self, request, obj=None):
        doc = [("number", "status"), ("issue_date", "due_date"), ("period_start", "period_end")]
        return (
            ("Customer", {"fields": ("tenant", "customer_name", ("customer_email", "customer_phone"),
                                     "customer_address", ("customer_state_code", "customer_gstin"), "cc_emails"),
                          "description": "Pick a workspace to fill these in automatically when you save. "
                                         "For anyone else, type the details."}),
            (self.model._meta.verbose_name, {"fields": doc}),
            ("Discount & tax", {"fields": (("discount_type", "discount_value"), "discount_label",
                                           ("tax_mode", "gst_rate"))}),
            ("Totals", {"fields": ("totals_box",)}),
            ("Text", {"fields": ("notes", "terms"), "classes": ("collapse",)}),
            ("History", {"fields": ("converted_from", "sent_at", "created_by"), "classes": ("collapse",)}),
        )

    STATUSES = (BillingDocument.DRAFT, BillingDocument.SENT, BillingDocument.PARTLY_PAID, BillingDocument.PAID,
                BillingDocument.CANCELLED)

    def get_queryset(self, request):
        return super().get_queryset(request).filter(kind=self.KIND).select_related("tenant")

    def get_form(self, request, obj=None, change=False, **kwargs):
        form = super().get_form(request, obj, change=change, **kwargs)
        for name in ("customer_address", "notes", "terms"):
            if name in form.base_fields:
                form.base_fields[name].widget.attrs["rows"] = 3
        if "status" in form.base_fields:
            form.base_fields["status"].choices = [
                c for c in BillingDocument.STATUSES if c[0] in self.STATUSES]
        return form

    def get_changeform_initial_data(self, request):
        data = super().get_changeform_initial_data(request)
        if tenant_id := request.GET.get("tenant"):
            data["tenant"] = tenant_id
        return data

    def save_model(self, request, obj, form, change):
        obj.kind = self.KIND
        if not change:
            obj.created_by = request.user.get_username()
        super().save_model(request, obj, form, change)

    def save_related(self, request, form, formsets, change):
        super().save_related(request, form, formsets, change)
        form.instance.recalculate()

    # ---- Display ---------------------------------------------------------

    @display(description="Total", ordering="total_amount")
    def total(self, obj):
        return f"₹{inr(obj.total_amount)}"

    @display(description="Balance", ordering="balance_due")
    def balance(self, obj):
        return f"₹{inr(obj.balance_due)}" if obj.balance_due else "—"

    @display(description="Status", ordering="status")
    def status_badge(self, obj):
        colors = {"draft": "#6B7280", "sent": "#2563EB", "partly_paid": "#D97706", "paid": "#059669",
                  "accepted": "#059669", "declined": "#DC2626", "converted": "#7C3AED", "cancelled": "#9CA3AF"}
        return format_html('<span style="background:{};color:#fff;padding:2px 8px;border-radius:4px;'
                           'font-size:11px">{}</span>', colors.get(obj.status, "#6B7280"), obj.get_status_display())

    @display(description="Totals")
    def totals_box(self, obj):
        if not obj or not obj.pk:
            return "Totals appear after the first save."
        igst = obj.is_igst()
        rate = obj.effective_gst_rate()
        rows = [("Lines", obj.subtotal)]
        if obj.line_discount_total:
            rows.append(("Line discounts", -obj.line_discount_total))
        if obj.discount_amount:
            rows.append(("Discount", -obj.discount_amount))
        rows.append(("Taxable value", obj.taxable_amount))
        if igst:
            rows.append((f"IGST {rate}%", obj.igst_amount))
        else:
            rows += [(f"CGST {rate / 2}%", obj.cgst_amount), (f"SGST {rate / 2}%", obj.sgst_amount)]
        rows.append(("Total", obj.total_amount))
        if obj.kind == BillingDocument.INVOICE:
            rows += [("Received", obj.paid_amount), ("Balance due", obj.balance_due)]
        cells = "".join(
            format_html('<tr><td style="padding:2px 16px 2px 0">{}</td>'
                        '<td style="text-align:right;font-variant-numeric:tabular-nums;{}">₹{}</td></tr>',
                        label, "font-weight:700" if label in ("Total", "Balance due") else "", inr(value))
            for label, value in rows)
        return format_html("<table>{}</table>", format_html(cells))

    # ---- Buttons on the page --------------------------------------------

    def _doc(self, object_id):
        return get_object_or_404(BillingDocument, pk=object_id, kind=self.KIND)

    @action(description="👁 Preview", url_path="preview", attrs={"target": "_blank"})
    def detail_preview(self, request, object_id):
        return HttpResponse(services.render_html(self._doc(object_id), request=request))

    @action(description="⬇ PDF", url_path="pdf", attrs={"target": "_blank"})
    def detail_pdf(self, request, object_id):
        doc = self._doc(object_id)
        try:
            pdf = services.render_pdf(doc)
        except Exception as exc:  # noqa: BLE001
            self.message_user(request, f"Could not make the PDF: {exc}", level=messages.ERROR)
            return redirect(reverse(f"admin:billing_{self.model._meta.model_name}_change", args=[doc.pk]))
        resp = HttpResponse(pdf, content_type="application/pdf")
        resp["Content-Disposition"] = f'inline; filename="{services.filename(doc)}"'
        return resp

    @action(description="✉ Send e-mail", url_path="send")
    def detail_send(self, request, object_id):
        doc = self._doc(object_id)
        change_url = reverse(f"admin:billing_{self.model._meta.model_name}_change", args=[doc.pk])
        if not doc.lines.exists():
            self.message_user(request, "Add at least one line before sending.", level=messages.WARNING)
            return redirect(change_url)
        profile = BillingProfile.get()
        initial = {
            "to": doc.customer_email,
            "cc": doc.cc_emails,
            "subject": services.default_subject(doc),
            "message": services.default_message(doc),
        }
        if request.method == "POST":
            data = {k: request.POST.get(k, "").strip() for k in initial}
            log = services.send(doc, sent_by=request.user.get_username(), **data)
            if log.ok:
                self.message_user(request, f"✅ {doc.get_kind_display()} {doc.number} sent to {log.to}.")
                return redirect(change_url)
            self.message_user(request, f"❌ Not sent: {log.error}", level=messages.ERROR)
            initial = data
        return render(request, "billing/send.html", {
            **self.admin_site.each_context(request),
            "title": f"Send {doc.get_kind_display().lower()} {doc.number}",
            "doc": doc, "form": initial, "change_url": change_url,
            "total": inr(doc.total_amount),
            "balance": inr(doc.balance_due) if doc.paid_amount and doc.balance_due else "",
            "preview_url": reverse(f"admin:{self.model._meta.app_label}_{self.model._meta.model_name}_detail_preview",
                                   args=[doc.pk]),
            "sender": profile.email_from or "(platform default sender)",
            "opts": self.model._meta,
        })

    @action(description="⧉ Duplicate", url_path="duplicate")
    def detail_duplicate(self, request, object_id):
        copy = services.duplicate(self._doc(object_id), created_by=request.user.get_username())
        self.message_user(request, f"Copied as {copy.number}.")
        return redirect(reverse(f"admin:billing_{self.model._meta.model_name}_change", args=[copy.pk]))


@admin.register(Invoice)
class InvoiceAdmin(DocumentAdminBase):
    KIND = BillingDocument.INVOICE
    inlines = [LineInline, PaymentInline, EmailInline]


@admin.register(Quotation)
class QuotationAdmin(DocumentAdminBase):
    KIND = BillingDocument.QUOTATION
    inlines = [LineInline, EmailInline]
    actions_detail = DocumentAdminBase.actions_detail + ["detail_convert"]
    list_display = ("number", "customer_name", "issue_date", "due_date", "total", "status_badge", "sent_at")
    STATUSES = (BillingDocument.DRAFT, BillingDocument.SENT, BillingDocument.ACCEPTED, BillingDocument.DECLINED,
                BillingDocument.CONVERTED, BillingDocument.CANCELLED)

    @action(description="→ Convert to invoice", url_path="convert")
    def detail_convert(self, request, object_id):
        quote = self._doc(object_id)
        inv = services.convert_to_invoice(quote, created_by=request.user.get_username())
        self.message_user(request, f"Invoice {inv.number} made from {quote.number}.")
        return redirect(reverse("admin:billing_invoice_change", args=[inv.pk]))
