"""The super-admin home page: stats panels build and the page renders."""
from datetime import timedelta
from decimal import Decimal

import pytest
from django.core.cache import cache
from django.db import connection
from django.utils import timezone

from apps.billing.models import BillingDocument, DocumentLine, Payment
from apps.superadmin import dashboard

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def public():
    from django.urls import set_urlconf

    connection.set_schema_to_public()
    set_urlconf("config.urls_public")  # the admin lives on the public host
    cache.clear()
    yield
    set_urlconf(None)
    connection.set_schema("test_tenant")


def _invoice(days_ago=0, paid=None):
    today = timezone.localdate()
    doc = BillingDocument(kind=BillingDocument.INVOICE, customer_name="Acme",
                          issue_date=today - timedelta(days=days_ago),
                          due_date=today - timedelta(days=days_ago - 7), status=BillingDocument.SENT)
    doc.save()
    DocumentLine.objects.create(document=doc, description="Growth plan", unit_price=Decimal("10000"), quantity=1)
    doc.recalculate()
    if paid:
        Payment.objects.create(document=doc, amount=Decimal(paid), paid_on=today)
        doc.recalculate()
    return doc


def test_billing_numbers():
    _invoice(paid="5000")
    _invoice(days_ago=40)
    stats = dashboard.billing_stats(timezone.localdate())
    assert stats["collected_month"] == "₹5,000"
    assert stats["overdue_count"] == 1 and stats["outstanding_count"] == 2
    assert stats["overdue_rows"][0]["days"] == 33


def test_build_never_raises_and_has_every_panel(rf):
    from django.contrib.auth.models import User

    req = rf.get("/")
    req.user = User(username="boss", is_superuser=True, is_staff=True)
    dash = dashboard.build(req)
    for key in ("tenants", "billing", "usage", "health", "links"):
        assert dash[key] is not None, key
    assert all({"name", "level", "detail"} <= set(row) for row in dash["health"])


def test_admin_home_renders(client, settings):
    from django.contrib.auth.models import User
    from django.urls import NoReverseMatch, reverse

    try:
        url = reverse("admin:index", urlconf="config.urls_public")
    except NoReverseMatch:
        pytest.skip("admin URLs are only in the public urlconf")
    user = User.objects.create_superuser("boss", "boss@x.test", "Pw@12345678")
    settings.ALLOWED_HOSTS = ["api.unknown-host.test"]  # else DisallowedHost → empty 404
    client.defaults["HTTP_HOST"] = "api.unknown-host.test"
    client.force_login(user)
    _invoice(days_ago=40)
    resp = client.get(url)
    body = resp.content.decode()
    assert resp.status_code == 200
    assert "System health" in body and "About to expire" in body and "Overdue invoices" in body
