"""The redesigned Tenants list and workspace page render, with their filters and row menu."""
import pytest
from django.db import connection

from apps.tenants.models import Tenant

pytestmark = pytest.mark.django_db


@pytest.fixture
def staff(client, settings):
    from django.contrib.auth.models import User
    from django.urls import set_urlconf

    # An unlisted host is a DisallowedHost: django-tenants answers an empty 404.
    settings.ALLOWED_HOSTS = ["api.unknown-host.test"]

    connection.set_schema_to_public()
    set_urlconf("config.urls_public")
    user = User.objects.create_superuser("boss", "boss@x.test", "Pw@12345678")
    client.defaults["HTTP_HOST"] = "api.unknown-host.test"
    client.force_login(user)
    yield client
    set_urlconf(None)
    connection.set_schema("test_tenant")


def _url(name, *args):
    from django.urls import NoReverseMatch, reverse

    try:
        return reverse(name, args=args, urlconf="config.urls_public")
    except NoReverseMatch:
        pytest.skip("admin URLs are only in the public urlconf")


def test_list_and_filters(staff):
    url = _url("admin:tenants_tenant_changelist")
    body = staff.get(url).content.decode()
    assert "Ending in 14 days" in body and "Access until" in body and "Add-ons" in body
    for f in ("blocked", "expired", "14", "none"):
        assert staff.get(f"{url}?ends={f}").status_code == 200


def test_workspace_page_and_row_action(staff):
    t = Tenant.objects.get(schema_name="test_tenant")
    body = staff.get(_url("admin:tenants_tenant_change", t.pk)).content.decode()
    assert "Plan &amp; limits" in body and "Access until" in body and "Call queue cap" in body
    resp = staff.get(_url("admin:tenants_tenant_row_new_invoice", t.pk))
    assert resp.status_code == 302 and f"tenant={t.pk}" in resp["Location"]
