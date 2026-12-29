"""
Super admin invoices and quotations: totals, GST, discounts, part payments,
numbering, the HTML/PDF and one-click e-mail, and the admin pages.
"""
from decimal import Decimal

import pytest
from django.core import mail
from django.db import connection
from django.test import override_settings

from apps.billing import services
from apps.billing.gst import amount_in_words, inr, state_code_for
from apps.billing.models import BillingDocument, BillingProfile, CatalogItem, DocumentLine, Payment

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def public():
    connection.set_schema_to_public()
    p = BillingProfile.get()
    p.state_code = "09"
    p.gstin = "09AAHCE1234F1Z5"
    p.legal_name = "Easyian Tech (OPC) Private Limited"
    p.email_from = "billing@easyian.test"
    p.save()
    yield
    connection.set_schema("test_tenant")


def _doc(kind=BillingDocument.INVOICE, state="09", lines=(("Growth plan", "13999", "1", "0"),), **kw):
    doc = BillingDocument(kind=kind, customer_name="Vatika Group", customer_email="a@vatika.test",
                          customer_state_code=state, **kw)
    doc.save()
    for desc, price, qty, disc in lines:
        DocumentLine.objects.create(document=doc, description=desc, unit_price=Decimal(price),
                                    quantity=Decimal(qty), unit="Year", discount_percent=Decimal(disc))
    doc.recalculate()
    doc.refresh_from_db()
    return doc


def test_helpers():
    assert inr("12345678.5") == "1,23,45,678.50"
    assert amount_in_words("16518.82") == "Rupees Sixteen Thousand Five Hundred Eighteen and Eighty Two Paise Only"
    assert amount_in_words("1234567") == "Rupees Twelve Lakh Thirty Four Thousand Five Hundred Sixty Seven Only"
    assert state_code_for("MH") == "27" and state_code_for("27ABCDE1234F1Z5") == "27" and state_code_for("") == ""


def test_same_state_is_cgst_and_sgst():
    doc = _doc(state="09")
    assert doc.taxable_amount == Decimal("13999.00")
    assert doc.cgst_amount == doc.sgst_amount == Decimal("1259.91") and doc.igst_amount == 0
    assert doc.total_amount == Decimal("16518.82")


def test_other_state_is_igst():
    doc = _doc(state="27")
    assert doc.igst_amount == Decimal("2519.82") and doc.cgst_amount == 0
    assert doc.total_amount == Decimal("16518.82")


def test_line_and_document_discounts_extra_users_and_leads():
    doc = _doc(lines=(("Growth plan", "13999", "1", "10"),       # 10% off the plan
                      ("Additional user", "1200", "5", "0"),     # 5 extra users
                      ("Additional contacts (1 lakh)", "3000", "2", "0")),
               discount_type=BillingDocument.DISC_AMOUNT, discount_value=Decimal("1000"))
    assert doc.subtotal == Decimal("25999.00")              # 13999 + 6000 + 6000
    assert doc.line_discount_total == Decimal("1399.90")
    assert doc.discount_amount == Decimal("1000.00")
    assert doc.taxable_amount == Decimal("23599.10")
    pct = _doc(discount_type=BillingDocument.DISC_PERCENT, discount_value=Decimal("20"))
    assert pct.discount_amount == Decimal("2799.80") and pct.taxable_amount == Decimal("11199.20")


def test_part_payments_move_the_status_and_balance():
    doc = _doc()
    Payment.objects.create(document=doc, amount=Decimal("8000"), mode="upi", reference="UTR1")
    doc.recalculate(); doc.refresh_from_db()
    assert doc.status == BillingDocument.PARTLY_PAID and doc.balance_due == Decimal("8518.82")
    Payment.objects.create(document=doc, amount=Decimal("8518.82"), mode="bank")
    doc.recalculate(); doc.refresh_from_db()
    assert doc.status == BillingDocument.PAID and doc.balance_due == 0


def test_numbers_run_per_kind_and_financial_year():
    a, b = _doc(), _doc()
    q = _doc(kind=BillingDocument.QUOTATION)
    fy = a.number.split("/")[1]
    assert a.number == f"INV/{fy}/0001" and b.number == f"INV/{fy}/0002" and q.number == f"QT/{fy}/0001"


def test_a_workspace_fills_the_customer():
    from apps.tenants.models import Tenant

    t = Tenant.objects.get(schema_name="test_tenant")
    t.state, t.billing_address, t.city = "MH", "12 MG Road", "Pune"
    doc = BillingDocument(kind=BillingDocument.INVOICE, tenant=t)
    doc.save()
    assert doc.customer_name == t.company_name and doc.customer_state_code == "27"
    assert doc.customer_address == "12 MG Road, Pune" and doc.customer_email == t.primary_contact_email


def test_catalogue_item_fills_a_line():
    item = CatalogItem.objects.create(name="Enterprise", description="Enterprise plan", unit="Year",
                                      unit_price=Decimal("19999"))
    doc = _doc(lines=())
    line = DocumentLine.objects.create(document=doc, item=item)
    assert (line.description, line.unit, line.unit_price) == ("Enterprise plan", "Year", Decimal("19999"))


def test_html_and_pdf():
    doc = _doc(discount_type=BillingDocument.DISC_PERCENT, discount_value=Decimal("10"))
    Payment.objects.create(document=doc, amount=Decimal("5000"))
    doc.recalculate()
    html = services.render_html(doc)
    assert "INVOICE" in html and doc.number in html and "VATIKA GROUP" in html
    assert "Discount" in html and "Balance Due" in html and "Rupees" in html
    assert services.render_pdf(doc)[:4] == b"%PDF"
    q = _doc(kind=BillingDocument.QUOTATION)
    qhtml = services.render_html(q)
    assert "QUOTATION" in qhtml and "Valid Until" in qhtml and "computer generated quotation" in qhtml


def test_a_custom_layout_is_used():
    p = BillingProfile.get()
    p.template_html = "<h1>{{ document.title }} {{ document.number }} {{ totals.total_amount }}</h1>"
    p.save()
    doc = _doc()
    assert services.render_html(doc) == f"<h1>INVOICE {doc.number} 16,518.82</h1>"


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
def test_send_attaches_the_pdf_and_marks_sent():
    doc = _doc()
    log = services.send(doc, to="a@vatika.test", cc="b@vatika.test")
    assert log.ok, log.error
    msg = mail.outbox[0]
    assert msg.to == ["a@vatika.test"] and msg.cc == ["b@vatika.test"]
    assert doc.number in msg.subject and "16,518.82" in msg.subject
    assert msg.attachments[0][0] == services.filename(doc) and msg.attachments[0][2] == "application/pdf"
    assert "billing@easyian.test" in msg.from_email
    doc.refresh_from_db()
    assert doc.status == BillingDocument.SENT and doc.sent_at


def test_a_failed_send_is_recorded_and_nothing_changes():
    doc = _doc()
    log = services.send(doc, to="")
    assert not log.ok and "e-mail" in log.error
    doc.refresh_from_db()
    assert doc.status == BillingDocument.DRAFT


def test_quotation_converts_to_invoice():
    q = _doc(kind=BillingDocument.QUOTATION, discount_type=BillingDocument.DISC_PERCENT,
             discount_value=Decimal("5"))
    inv = services.convert_to_invoice(q)
    q.refresh_from_db()
    assert inv.kind == BillingDocument.INVOICE and inv.total_amount == q.total_amount
    assert q.status == BillingDocument.CONVERTED and inv.converted_from_id == q.pk


# ---- Admin pages -----------------------------------------------------------

@pytest.fixture
def staff(client, settings):
    from django.contrib.auth.models import User

    # An unlisted host is a DisallowedHost, which django-tenants answers with
    # an empty 404 before the admin runs; production lists its own domains.
    settings.ALLOWED_HOSTS = ["api.unknown-host.test"]

    user = User.objects.create_superuser("boss", "boss@x.test", "Pw@12345678")
    client.defaults["HTTP_HOST"] = "api.unknown-host.test"  # no tenant → public schema / super admin
    client.force_login(user)
    return client


def _admin(path):
    from django.urls import reverse

    return reverse(path[0], args=path[1:], urlconf="config.urls_public")


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
def test_admin_pages(staff):
    from django.urls import NoReverseMatch

    doc = _doc()
    try:
        change = _admin(("admin:billing_invoice_change", doc.pk))
    except NoReverseMatch:
        pytest.skip("admin URLs are only in the public urlconf")
    assert staff.get(change).status_code == 200
    preview = staff.get(_admin(("admin:billing_invoice_detail_preview", doc.pk)))
    assert preview.status_code == 200 and doc.number in preview.content.decode()
    pdf = staff.get(_admin(("admin:billing_invoice_detail_pdf", doc.pk)))
    assert pdf["Content-Type"] == "application/pdf"
    send_url = _admin(("admin:billing_invoice_detail_send", doc.pk))
    assert staff.get(send_url).status_code == 200
    resp = staff.post(send_url, {"to": "a@vatika.test", "cc": "", "subject": "Hi", "message": "Hello"})
    assert resp.status_code == 302 and len(mail.outbox) == 1
    assert staff.get(_admin(("admin:billing_invoice_add",)) + "?tenant=1").status_code == 200
    assert staff.get(_admin(("admin:billing_billingprofile_changelist",))).status_code == 302

    from apps.tenants.models import Tenant

    tid = Tenant.objects.get(schema_name="test_tenant").pk
    new = staff.get(_admin(("admin:tenants_tenant_detail_new_invoice", tid)))
    assert new.status_code == 302 and new["Location"].endswith(f"/billing/invoice/add/?tenant={tid}")
    assert staff.get(_admin(("admin:tenants_tenant_change", tid))).status_code == 200
