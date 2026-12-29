"""
Render, print and e-mail invoices and quotations.
"""
from __future__ import annotations

import io
import logging
import os
from decimal import Decimal

from django.conf import settings
from django.core.mail import EmailMultiAlternatives, get_connection
from django.template import Context, Engine, Template
from django.template.loader import get_template
from django.utils import timezone

from apps.billing.gst import amount_in_words, inr
from apps.billing.models import BillingDocument, BillingProfile, DocumentEmail

logger = logging.getLogger(__name__)


def _date(d) -> str:
    return d.strftime("%d %b %Y") if d else ""


def _qty(q) -> str:
    """Decimal('2.50') → '2.5', Decimal('10.00') → '10'."""
    return f"{Decimal(q).normalize():f}"


def _pct(rate: Decimal) -> str:
    return f"{_qty(Decimal(rate))}%"


def logo_url(profile: BillingProfile, request=None, for_pdf=False) -> str:
    if not profile.logo:
        return ""
    if for_pdf:
        try:
            return profile.logo.path  # xhtml2pdf reads the file directly
        except (NotImplementedError, ValueError):
            pass
    url = profile.logo.url
    if request is not None and url.startswith("/"):
        url = request.build_absolute_uri(url)
    return url


def context(doc: BillingDocument, *, request=None, for_pdf=False) -> dict:
    profile = BillingProfile.get()
    is_quote = doc.kind == BillingDocument.QUOTATION
    rate = doc.effective_gst_rate(profile)
    igst = doc.is_igst(profile)
    half = rate / 2

    items = []
    for line in doc.lines.all():
        label = ""
        if line.discount_percent:
            # The PDF font has no ₹ glyph.
            cur = "Rs. " if for_pdf else "₹"
            label = f"Includes {_qty(line.discount_percent)}% discount on {cur}{inr(line.unit_price * line.quantity)}"
        items.append({
            "description": line.description,
            "unit_price": inr(line.unit_price),
            "quantity_clean": _qty(line.quantity),
            "unit": line.unit,
            "taxable_amount": inr(line.amount),
            "discount_label": label,
        })

    disc_label = doc.discount_label
    if doc.discount_type == BillingDocument.DISC_PERCENT and doc.discount_amount:
        disc_label = f"{disc_label + ' — ' if disc_label else ''}{_qty(doc.discount_value)}% off"

    payments = [
        {"paid_on": _date(p.paid_on), "amount": inr(p.amount), "mode": p.get_mode_display(),
         "reference": p.reference}
        for p in (doc.payments.all() if not is_quote else [])
    ]
    word = "quotation" if is_quote else "invoice"
    period = ""
    if doc.period_start and doc.period_end:
        period = f"{_date(doc.period_start)} to {_date(doc.period_end)}"

    return {
        "for_pdf": for_pdf,
        "company": {
            "name": profile.brand_name,
            "legal_name": profile.legal_name,
            "logo_url": logo_url(profile, request, for_pdf),
            "address_line1": profile.address_line1,
            "address_line2": profile.address_line2,
            "city_state_pin": profile.city_state_pin,
            "address": profile.address,
            "gstin": profile.gstin,
            "state_code": profile.state_code,
            "phone": profile.phone,
            "footer_note": profile.footer_note.replace("invoice", word),
        },
        "customer": {
            "name": doc.customer_name,
            "address": doc.customer_address,
            "state_code": doc.customer_state_code,
            "gstin": doc.customer_gstin,
            "email": doc.customer_email,
        },
        "document": {
            "title": "QUOTATION" if is_quote else "INVOICE",
            "is_quotation": is_quote,
            "number": doc.number,
            "number_label": "Quotation No." if is_quote else "Invoice No.",
            "issue_date": _date(doc.issue_date),
            "due_date": _date(doc.due_date),
            "due_label": "Valid Until" if is_quote else "Due Date",
            "period": period,
            "sac_code": profile.sac_code,
            "is_igst": igst,
            "notes": doc.notes,
            "terms": doc.terms or (profile.quotation_terms if is_quote else profile.invoice_declaration),
            "status": doc.get_status_display(),
        },
        "items": items,
        "payments": payments,
        "totals": {
            "subtotal": inr(doc.subtotal),
            "after_line_discounts": inr(doc.subtotal - doc.line_discount_total),
            "has_discount": doc.discount_amount > 0,
            "discount_amount": inr(doc.discount_amount),
            "discount_label": disc_label,
            "taxable_amount": inr(doc.taxable_amount),
            "cgst_rate_pct": "" if igst else _pct(half),
            "sgst_rate_pct": "" if igst else _pct(half),
            "igst_rate_pct": _pct(rate) if igst else "",
            "cgst_amount": inr(doc.cgst_amount),
            "sgst_amount": inr(doc.sgst_amount),
            "igst_amount": inr(doc.igst_amount),
            "total_amount": inr(doc.total_amount),
            "total_in_words": amount_in_words(doc.total_amount),
            "has_payments": bool(payments),
            "paid_amount": inr(doc.paid_amount),
            "balance_due": inr(doc.balance_due),
            "balance_is_zero": doc.balance_due == 0,
        },
        "bank": {
            "beneficiary": profile.bank_beneficiary or profile.legal_name,
            "bank_name": profile.bank_name,
            "branch": profile.bank_branch,
            "account_number": profile.bank_account_number,
            "ifsc": profile.bank_ifsc,
            "upi_id": profile.upi_id,
        },
    }


def _template() -> Template:
    custom = (BillingProfile.get().template_html or "").strip()
    if custom:
        return Engine.get_default().from_string(custom)
    return get_template("billing/document.html").template


def render_html(doc: BillingDocument, *, request=None, for_pdf=False) -> str:
    return _template().render(Context(context(doc, request=request, for_pdf=for_pdf)))


def render_pdf(doc: BillingDocument) -> bytes:
    """The same template, printed to A4 with xhtml2pdf."""
    from xhtml2pdf import pisa

    html = render_html(doc, for_pdf=True)
    out = io.BytesIO()

    def link_callback(uri, rel):
        # Images from MEDIA are read from disk; anything else is left as it is.
        media_url = getattr(settings, "MEDIA_URL", "/media/")
        if uri.startswith(media_url):
            path = os.path.join(settings.MEDIA_ROOT, uri[len(media_url):])
            if os.path.exists(path):
                return path
        return uri

    result = pisa.CreatePDF(html, dest=out, encoding="utf-8", link_callback=link_callback)
    if result.err:
        raise RuntimeError("The PDF could not be made from the template.")
    return out.getvalue()


def filename(doc: BillingDocument) -> str:
    return f"{doc.number.replace('/', '-')}.pdf"


# ---- E-mail --------------------------------------------------------------

def _fill(text: str, doc: BillingDocument, profile: BillingProfile) -> str:
    values = {
        "number": doc.number,
        "company": profile.brand_name or profile.legal_name,
        "customer": doc.customer_name,
        "total": inr(doc.total_amount),
        "balance": inr(doc.balance_due),
        "due": _date(doc.due_date),
        "doc": doc.get_kind_display().lower(),
    }
    for key, value in values.items():
        text = text.replace("{" + key + "}", str(value))
    return text


def default_subject(doc: BillingDocument) -> str:
    profile = BillingProfile.get()
    tpl = profile.quotation_email_subject if doc.kind == BillingDocument.QUOTATION else profile.invoice_email_subject
    return _fill(tpl, doc, profile)


def default_message(doc: BillingDocument) -> str:
    profile = BillingProfile.get()
    text = _fill(profile.email_message, doc, profile)
    if doc.kind == BillingDocument.INVOICE and doc.paid_amount and doc.balance_due:
        text += f"\n\n(Received so far: ₹{inr(doc.paid_amount)}. Balance due: ₹{inr(doc.balance_due)}.)"
    return text


def _split(value: str) -> list[str]:
    return [e.strip() for e in (value or "").replace(";", ",").split(",") if e.strip()]


def _connection(profile: BillingProfile):
    smtp = profile.smtp or {}
    if not smtp.get("host"):
        return get_connection()
    return get_connection(
        backend="django.core.mail.backends.smtp.EmailBackend",
        host=smtp["host"], port=int(smtp.get("port") or 587),
        username=smtp.get("username") or None, password=smtp.get("password") or None,
        use_tls=bool(smtp.get("use_tls", True)), use_ssl=bool(smtp.get("use_ssl", False)), timeout=20,
    )


def send(doc: BillingDocument, *, to: str, cc: str = "", subject: str = "", message: str = "",
         sent_by: str = "") -> DocumentEmail:
    """E-mail the document as a PDF attachment. Records the attempt either way."""
    profile = BillingProfile.get()
    subject = subject or default_subject(doc)
    message = message or default_message(doc)
    log = DocumentEmail(document=doc, to=to, cc=cc, subject=subject, sent_by=sent_by)
    try:
        if not _split(to):
            raise ValueError("Add the customer's e-mail address.")
        sender = profile.email_from or getattr(settings, "DEFAULT_FROM_EMAIL", "")
        if profile.email_from and profile.email_from_name:
            sender = f"{profile.email_from_name} <{profile.email_from}>"
        email = EmailMultiAlternatives(
            subject=subject, body=message, from_email=sender, to=_split(to), cc=_split(cc),
            bcc=_split(profile.email_bcc),
            reply_to=[profile.email_reply_to] if profile.email_reply_to else None,
            connection=_connection(profile),
        )
        body_html = "<div style='font-family:Arial,sans-serif;font-size:14px;line-height:1.6'>" + \
            message.replace("&", "&amp;").replace("<", "&lt;").replace("\n", "<br>") + "</div>"
        email.attach_alternative(body_html, "text/html")
        email.attach(filename(doc), render_pdf(doc), "application/pdf")
        email.send(fail_silently=False)
        log.ok = True
    except Exception as exc:  # noqa: BLE001 — the reason is shown to the admin
        log.ok = False
        log.error = str(exc)[:1000]
        logger.warning("[billing] e-mail for %s failed: %s", doc.number, exc)
    log.save()
    if log.ok:
        doc.sent_at = timezone.now()
        fields = {"sent_at": doc.sent_at}
        if doc.status == BillingDocument.DRAFT:
            doc.status = BillingDocument.SENT
            fields["status"] = doc.status
        BillingDocument.objects.filter(pk=doc.pk).update(**fields)
    return log


# ---- Quotation → invoice ---------------------------------------------------

def convert_to_invoice(quote: BillingDocument, *, created_by: str = "") -> BillingDocument:
    from apps.billing.models import DocumentLine

    inv = BillingDocument(
        kind=BillingDocument.INVOICE, tenant=quote.tenant, converted_from=quote, created_by=created_by,
        **{f: getattr(quote, f) for f in (
            "customer_name", "customer_email", "customer_phone", "customer_address", "customer_state_code",
            "customer_gstin", "cc_emails", "period_start", "period_end", "tax_mode", "gst_rate",
            "discount_type", "discount_value", "discount_label", "notes")},
    )
    inv.save()
    for line in quote.lines.all():
        DocumentLine.objects.create(
            document=inv, item=line.item, description=line.description, unit_price=line.unit_price,
            quantity=line.quantity, unit=line.unit, discount_percent=line.discount_percent,
            sort_order=line.sort_order)
    inv.recalculate()
    BillingDocument.objects.filter(pk=quote.pk).update(status=BillingDocument.CONVERTED)
    return inv


def duplicate(doc: BillingDocument, *, created_by: str = "") -> BillingDocument:
    from apps.billing.models import DocumentLine

    copy = BillingDocument(
        kind=doc.kind, tenant=doc.tenant, created_by=created_by,
        **{f: getattr(doc, f) for f in (
            "customer_name", "customer_email", "customer_phone", "customer_address", "customer_state_code",
            "customer_gstin", "cc_emails", "tax_mode", "gst_rate", "discount_type", "discount_value",
            "discount_label", "notes", "terms")},
    )
    copy.save()
    for line in doc.lines.all():
        DocumentLine.objects.create(
            document=copy, item=line.item, description=line.description, unit_price=line.unit_price,
            quantity=line.quantity, unit=line.unit, discount_percent=line.discount_percent,
            sort_order=line.sort_order)
    copy.recalculate()
    return copy
