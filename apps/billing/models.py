"""
DialSathi's own invoices and quotations, made in the super admin.

    BillingProfile   our company, bank, numbering, e-mail sender and the HTML
                     template (one row)
    CatalogItem      plans, add-ons, extra users/leads — picked onto lines
    BillingDocument  an invoice or a quotation, for a workspace or anyone else
    DocumentLine     a line: description, unit price, quantity, discount %
    Payment          money received against an invoice (part payments too)
    DocumentEmail    every e-mail sent for a document

Everything lives in the public schema (SHARED_APPS).
"""
from datetime import timedelta
from decimal import Decimal

from django.core.validators import MinValueValidator
from django.db import models, transaction
from django.utils import timezone

from apps.billing.gst import STATE_CHOICES, money
from apps.core.crypto import EncryptedJSONField

ZERO = Decimal("0.00")


def financial_year(day=None) -> str:
    day = day or timezone.localdate()
    start = day.year if day.month >= 4 else day.year - 1
    return f"{start}-{str(start + 1)[2:]}"


class BillingProfile(models.Model):
    """Our side of every invoice and quotation. One row (pk=1)."""

    legal_name = models.CharField(max_length=200, default="Easyian Tech (OPC) Private Limited")
    brand_name = models.CharField(max_length=100, default="Easyian")
    logo = models.ImageField(upload_to="billing/", blank=True, null=True,
                             help_text="Shown top-left. Without one, the Easyian text logo is used.")
    address_line1 = models.CharField(max_length=200, blank=True, default="")
    address_line2 = models.CharField(max_length=200, blank=True, default="")
    city_state_pin = models.CharField(max_length=200, blank=True, default="",
                                      help_text="e.g. Noida, Uttar Pradesh - 201301")
    state_code = models.CharField(max_length=2, choices=STATE_CHOICES, default="09",
                                  help_text="Our GST state. A customer in another state is billed IGST.")
    gstin = models.CharField(max_length=15, blank=True, default="")
    pan = models.CharField(max_length=10, blank=True, default="")
    phone = models.CharField(max_length=30, blank=True, default="")
    website = models.CharField(max_length=100, blank=True, default="dialsathi.com")

    sac_code = models.CharField(max_length=10, default="998315")
    gst_rate = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal("18.00"))

    bank_beneficiary = models.CharField(max_length=200, blank=True, default="",
                                        help_text="Blank = the legal name.")
    bank_name = models.CharField(max_length=100, blank=True, default="")
    bank_account_number = models.CharField(max_length=40, blank=True, default="")
    bank_ifsc = models.CharField(max_length=15, blank=True, default="")
    bank_branch = models.CharField(max_length=100, blank=True, default="")
    upi_id = models.CharField(max_length=100, blank=True, default="")

    invoice_prefix = models.CharField(max_length=20, default="INV",
                                      help_text="Invoice numbers: INV/2026-27/0001")
    quotation_prefix = models.CharField(max_length=20, default="QT")
    invoice_due_days = models.PositiveIntegerField(default=7)
    quotation_valid_days = models.PositiveIntegerField(default=15)

    invoice_declaration = models.TextField(
        default="We declare that this invoice shows the actual price of the services described "
                "and that all particulars are true and correct")
    quotation_terms = models.TextField(
        default="Prices are in Indian Rupees and exclusive of GST unless stated. This quotation is valid "
                "until the date shown. Plans are billed yearly in advance.")
    footer_note = models.CharField(
        max_length=300,
        default="Note: This is a computer generated invoice and does not require a physical signature")

    # ---- E-mail ----------------------------------------------------------
    email_from = models.EmailField(blank=True, default="",
                                   help_text="Invoices and quotations are sent from this address.")
    email_from_name = models.CharField(max_length=100, blank=True, default="Easyian | DialSathi")
    email_reply_to = models.EmailField(blank=True, default="")
    email_bcc = models.CharField(max_length=300, blank=True, default="",
                                 help_text="Comma-separated. A copy of every e-mail goes here.")
    smtp = EncryptedJSONField(
        default=dict, blank=True,
        help_text='Optional own mail server: {"host": "smtp.gmail.com", "port": 587, "username": "…", '
                  '"password": "…", "use_tls": true}. Blank = the platform mail server.')
    invoice_email_subject = models.CharField(
        max_length=200, default="Invoice {number} from {company} — ₹{total}")
    quotation_email_subject = models.CharField(
        max_length=200, default="Quotation {number} from {company}")
    email_message = models.TextField(
        default="Dear {customer},\n\nPlease find attached {doc} {number} for ₹{total}.\n\n"
                "Thank you for choosing DialSathi.\n\nRegards,\n{company}")

    template_html = models.TextField(
        blank=True, default="",
        help_text="The invoice/quotation layout (Django template). Blank = the built-in design.")

    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Billing settings"
        verbose_name_plural = "Billing settings"

    def __str__(self):
        return "Billing settings"

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)

    @classmethod
    def get(cls) -> "BillingProfile":
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    @property
    def address(self) -> str:
        return ", ".join(p for p in (self.address_line1, self.address_line2, self.city_state_pin) if p)


class CatalogItem(models.Model):
    """Something we sell, ready to drop onto a line with its usual price."""

    KIND_PLAN, KIND_ADDON, KIND_USERS, KIND_LEADS, KIND_SERVICE, KIND_OTHER = (
        "plan", "addon", "users", "leads", "service", "other")
    KINDS = [(KIND_PLAN, "Plan"), (KIND_ADDON, "Add-on"), (KIND_USERS, "Extra users"),
             (KIND_LEADS, "Extra leads / contacts"), (KIND_SERVICE, "Service"), (KIND_OTHER, "Other")]

    name = models.CharField(max_length=150)
    kind = models.CharField(max_length=10, choices=KINDS, default=KIND_OTHER)
    description = models.CharField(max_length=300, blank=True, default="",
                                   help_text="Printed on the line. Blank = the name.")
    unit = models.CharField(max_length=30, default="Year", help_text="Year, Month, User, Lead…")
    unit_price = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO,
                                     validators=[MinValueValidator(ZERO)])
    plan = models.ForeignKey("plans.Plan", on_delete=models.SET_NULL, null=True, blank=True,
                             help_text="The CRM plan this line sells, if any.")
    is_active = models.BooleanField(default=True)
    sort_order = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["sort_order", "name"]
        verbose_name = "Catalogue item"
        verbose_name_plural = "Catalogue (plans & add-ons)"

    def __str__(self):
        return f"{self.name} — ₹{self.unit_price}/{self.unit}"


class BillingDocument(models.Model):
    INVOICE, QUOTATION = "invoice", "quotation"
    KINDS = [(INVOICE, "Invoice"), (QUOTATION, "Quotation")]

    DRAFT, SENT, PARTLY_PAID, PAID, CANCELLED = "draft", "sent", "partly_paid", "paid", "cancelled"
    ACCEPTED, DECLINED, CONVERTED = "accepted", "declined", "converted"
    STATUSES = [
        (DRAFT, "Draft"), (SENT, "Sent"), (PARTLY_PAID, "Partly paid"), (PAID, "Paid"),
        (ACCEPTED, "Accepted"), (DECLINED, "Declined"), (CONVERTED, "Converted to invoice"),
        (CANCELLED, "Cancelled"),
    ]

    TAX_AUTO, TAX_INTRA, TAX_INTER = "auto", "intra", "inter"
    TAX_MODES = [(TAX_AUTO, "Automatic (by state)"), (TAX_INTRA, "CGST + SGST (same state)"),
                 (TAX_INTER, "IGST (other state)")]

    DISC_NONE, DISC_PERCENT, DISC_AMOUNT = "none", "percent", "amount"
    DISCOUNT_TYPES = [(DISC_NONE, "No discount"), (DISC_PERCENT, "Percent (%)"), (DISC_AMOUNT, "Amount (₹)")]

    kind = models.CharField(max_length=10, choices=KINDS, default=INVOICE, db_index=True)
    number = models.CharField(max_length=40, unique=True, blank=True)
    status = models.CharField(max_length=12, choices=STATUSES, default=DRAFT, db_index=True)

    tenant = models.ForeignKey("tenants.Tenant", on_delete=models.SET_NULL, null=True, blank=True,
                               related_name="billing_documents",
                               help_text="Pick a workspace to fill in the customer below (or leave blank).")
    customer_name = models.CharField(max_length=200, blank=True, default="")
    customer_email = models.EmailField(blank=True, default="")
    customer_phone = models.CharField(max_length=20, blank=True, default="")
    customer_address = models.TextField(blank=True, default="")
    customer_state_code = models.CharField(max_length=2, choices=STATE_CHOICES, blank=True, default="")
    customer_gstin = models.CharField(max_length=15, blank=True, default="")
    cc_emails = models.CharField(max_length=300, blank=True, default="",
                                 help_text="Comma-separated, copied on the e-mail.")

    issue_date = models.DateField(default=timezone.localdate)
    due_date = models.DateField(null=True, blank=True, help_text="Invoice: pay by. Quotation: valid until.")
    period_start = models.DateField(null=True, blank=True)
    period_end = models.DateField(null=True, blank=True)

    tax_mode = models.CharField(max_length=6, choices=TAX_MODES, default=TAX_AUTO)
    gst_rate = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True,
                                   help_text="Blank = the rate in Billing settings (18%).")
    discount_type = models.CharField(max_length=8, choices=DISCOUNT_TYPES, default=DISC_NONE)
    discount_value = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO,
                                         validators=[MinValueValidator(ZERO)])
    discount_label = models.CharField(max_length=100, blank=True, default="",
                                      help_text="e.g. 'New year offer'. Printed beside the discount.")

    notes = models.TextField(blank=True, default="", help_text="Printed above the declaration.")
    terms = models.TextField(blank=True, default="",
                             help_text="Blank = the declaration / quotation terms in Billing settings.")

    # Totals, recalculated on every save (see recalculate()).
    subtotal = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    line_discount_total = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    discount_amount = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    taxable_amount = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    cgst_amount = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    sgst_amount = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    igst_amount = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    total_amount = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    paid_amount = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    balance_due = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)

    converted_from = models.ForeignKey("self", on_delete=models.SET_NULL, null=True, blank=True,
                                       related_name="converted_to",
                                       help_text="The quotation this invoice was made from.")
    sent_at = models.DateTimeField(null=True, blank=True)
    created_by = models.CharField(max_length=150, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-issue_date", "-id"]
        indexes = [models.Index(fields=["kind", "status"])]

    def __str__(self):
        return f"{self.number or 'Draft'} — {self.customer_name or '—'}"

    # ---- Numbering ------------------------------------------------------

    def _next_number(self) -> str:
        profile = BillingProfile.get()
        prefix = profile.invoice_prefix if self.kind == self.INVOICE else profile.quotation_prefix
        head = f"{prefix}/{financial_year(self.issue_date)}/"
        taken = (BillingDocument.objects.select_for_update()
                 .filter(number__startswith=head).values_list("number", flat=True))
        last = max((int(n.rsplit("/", 1)[-1]) for n in taken if n.rsplit("/", 1)[-1].isdigit()), default=0)
        return f"{head}{last + 1:04d}"

    # ---- Customer -------------------------------------------------------

    def fill_from_tenant(self, force: bool = False):
        """Copy the workspace's billing details into blank customer fields."""
        from apps.billing.gst import state_code_for

        t = self.tenant
        if t is None:
            return
        address = ", ".join(p for p in (t.billing_address, t.city, t.pincode) if p)
        values = {
            "customer_name": t.company_name,
            "customer_email": t.primary_contact_email,
            "customer_phone": t.primary_contact_phone,
            "customer_address": address,
            "customer_gstin": t.gstin,
            "customer_state_code": state_code_for(t.gstin) or state_code_for(t.state),
        }
        for field, value in values.items():
            if value and (force or not getattr(self, field)):
                setattr(self, field, value)

    # ---- Money ----------------------------------------------------------

    @property
    def is_invoice(self) -> bool:
        return self.kind == self.INVOICE

    def effective_gst_rate(self, profile=None) -> Decimal:
        if self.gst_rate is not None:
            return self.gst_rate
        return (profile or BillingProfile.get()).gst_rate

    def is_igst(self, profile=None) -> bool:
        if self.tax_mode == self.TAX_INTER:
            return True
        if self.tax_mode == self.TAX_INTRA:
            return False
        ours = (profile or BillingProfile.get()).state_code
        return bool(self.customer_state_code) and self.customer_state_code != ours

    def recalculate(self, save: bool = True):
        """Totals from the lines, the discount, GST and the payments."""
        profile = BillingProfile.get()
        lines = list(self.lines.all()) if self.pk else []
        gross = sum((money(line.unit_price * line.quantity) for line in lines), ZERO)
        after_lines = sum((line.amount for line in lines), ZERO)
        self.subtotal = money(gross)
        self.line_discount_total = money(gross - after_lines)

        if self.discount_type == self.DISC_PERCENT:
            disc = money(after_lines * min(self.discount_value, Decimal(100)) / 100)
        elif self.discount_type == self.DISC_AMOUNT:
            disc = money(min(self.discount_value, after_lines))
        else:
            disc = ZERO
        self.discount_amount = disc
        self.taxable_amount = money(after_lines - disc)

        rate = self.effective_gst_rate(profile)
        if self.is_igst(profile):
            self.igst_amount = money(self.taxable_amount * rate / 100)
            self.cgst_amount = self.sgst_amount = ZERO
        else:
            half = money(self.taxable_amount * rate / 200)
            self.cgst_amount = self.sgst_amount = half
            self.igst_amount = ZERO
        self.total_amount = money(self.taxable_amount + self.cgst_amount + self.sgst_amount + self.igst_amount)

        if self.is_invoice and self.pk:
            self.paid_amount = money(sum((p.amount for p in self.payments.all()), ZERO))
        self.balance_due = money(max(self.total_amount - self.paid_amount, ZERO))

        if self.is_invoice and self.status not in (self.CANCELLED,):
            if self.paid_amount > 0 and self.balance_due == 0 and self.total_amount > 0:
                self.status = self.PAID
            elif self.paid_amount > 0:
                self.status = self.PARTLY_PAID
            elif self.status in (self.PAID, self.PARTLY_PAID):
                self.status = self.SENT if self.sent_at else self.DRAFT

        if save and self.pk:
            BillingDocument.objects.filter(pk=self.pk).update(**{
                f: getattr(self, f) for f in (
                    "subtotal", "line_discount_total", "discount_amount", "taxable_amount", "cgst_amount",
                    "sgst_amount", "igst_amount", "total_amount", "paid_amount", "balance_due", "status")
            })

    def save(self, *args, **kwargs):
        with transaction.atomic():
            if not self.number:
                self.number = self._next_number()
            if self.tenant_id:
                self.fill_from_tenant()
            if self.due_date is None:
                profile = BillingProfile.get()
                days = profile.invoice_due_days if self.is_invoice else profile.quotation_valid_days
                self.due_date = self.issue_date + timedelta(days=days)
            self.recalculate(save=False)
            super().save(*args, **kwargs)


class Invoice(BillingDocument):
    class Meta:
        proxy = True
        verbose_name = "Invoice"
        verbose_name_plural = "Invoices"


class Quotation(BillingDocument):
    class Meta:
        proxy = True
        verbose_name = "Quotation"
        verbose_name_plural = "Quotations"


class DocumentLine(models.Model):
    document = models.ForeignKey(BillingDocument, on_delete=models.CASCADE, related_name="lines")
    item = models.ForeignKey(CatalogItem, on_delete=models.SET_NULL, null=True, blank=True,
                             help_text="Pick from the catalogue to fill the line (or type your own).")
    description = models.CharField(max_length=300, blank=True, default="")
    unit_price = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO,
                                     validators=[MinValueValidator(ZERO)])
    quantity = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("1"),
                                   validators=[MinValueValidator(Decimal("0.01"))])
    unit = models.CharField(max_length=30, blank=True, default="")
    discount_percent = models.DecimalField(max_digits=5, decimal_places=2, default=ZERO,
                                           validators=[MinValueValidator(ZERO)])
    sort_order = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["sort_order", "id"]

    def __str__(self):
        return self.description

    @property
    def amount(self) -> Decimal:
        gross = self.unit_price * self.quantity
        return money(gross * (100 - min(self.discount_percent, Decimal(100))) / 100)

    def save(self, *args, **kwargs):
        if self.item_id:
            item = self.item
            if not self.description:
                self.description = item.description or item.name
            if not self.unit:
                self.unit = item.unit
            if not self.unit_price:
                self.unit_price = item.unit_price
        self.description = self.description or "Item"
        super().save(*args, **kwargs)


class Payment(models.Model):
    MODES = [("upi", "UPI"), ("bank", "Bank transfer / NEFT / IMPS"), ("cash", "Cash"), ("cheque", "Cheque"),
             ("card", "Card"), ("razorpay", "Razorpay"), ("other", "Other")]

    document = models.ForeignKey(BillingDocument, on_delete=models.CASCADE, related_name="payments")
    paid_on = models.DateField(default=timezone.localdate)
    amount = models.DecimalField(max_digits=12, decimal_places=2, validators=[MinValueValidator(Decimal("0.01"))])
    mode = models.CharField(max_length=10, choices=MODES, default="upi")
    reference = models.CharField(max_length=100, blank=True, default="", help_text="UTR / cheque no. / txn id")
    note = models.CharField(max_length=200, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["paid_on", "id"]

    def __str__(self):
        return f"₹{self.amount} on {self.paid_on}"


class DocumentEmail(models.Model):
    document = models.ForeignKey(BillingDocument, on_delete=models.CASCADE, related_name="emails")
    to = models.CharField(max_length=300)
    cc = models.CharField(max_length=300, blank=True, default="")
    subject = models.CharField(max_length=300)
    ok = models.BooleanField(default=False)
    error = models.TextField(blank=True, default="")
    sent_by = models.CharField(max_length=150, blank=True, default="")
    sent_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-sent_at"]
