"""Workspace addresses: missing Domain rows are found and added, never taken from another tenant."""
from io import StringIO

import pytest
from django.core.management import CommandError, call_command
from django.db import connection
from django.test import override_settings

from apps.core.utils import make_unique_schema_name, reserved_subdomains
from apps.tenants.models import Domain, Tenant

pytestmark = pytest.mark.django_db


def _run(*args):
    out = StringIO()
    call_command("ensure_tenant_domains", *args, stdout=out)
    return out.getvalue()


@pytest.fixture
def public_schema():
    previous = connection.schema_name
    connection.set_schema_to_public()
    yield
    connection.set_schema(previous)


@override_settings(BASE_DOMAIN="easyian.shop", BASE_DOMAINS=["easyian.shop"])
def test_a_missing_address_is_listed_then_added(public_schema):
    tenant = Tenant.objects.get(schema_name="test_tenant")
    Domain.objects.filter(domain="test_tenant.easyian.shop").delete()

    out = _run("--schema", "test_tenant")
    assert "missing test_tenant.easyian.shop" in out and "Dry run" in out
    assert not Domain.objects.filter(domain="test_tenant.easyian.shop").exists()

    _run("--schema", "test_tenant", "--apply")
    d = Domain.objects.get(domain="test_tenant.easyian.shop")
    assert d.tenant == tenant
    assert "Nothing to add" in _run("--schema", "test_tenant")


@override_settings(BASE_DOMAIN="easyian.shop", BASE_DOMAINS=["easyian.shop"])
def test_an_address_held_by_another_tenant_is_never_moved(public_schema):
    holder = Tenant(schema_name="holder_x", company_name="Holder", primary_contact_name="H",
                    primary_contact_email="h@x.com", primary_contact_phone="+919800000000")
    holder.auto_create_schema = False
    holder.save()
    Domain.objects.filter(domain="test_tenant.easyian.shop").delete()
    Domain.objects.create(domain="test_tenant.easyian.shop", tenant=holder, is_primary=False)

    out = _run("--schema", "test_tenant", "--apply")
    assert f"held by '{holder.schema_name}'" in out
    assert Domain.objects.get(domain="test_tenant.easyian.shop").tenant == holder


def test_unknown_schema_is_an_error(public_schema):
    with pytest.raises(CommandError):
        _run("--schema", "nope_not_here")


@override_settings(BASE_DOMAIN="easyian.shop", BASE_DOMAINS=["easyian.shop"],
                   SUPER_ADMIN_DOMAIN="control.easyian.shop",
                   META_OAUTH_REDIRECT_URI="https://api.easyian.shop/x/", PUBLIC_API_URL="")
def test_platform_names_are_reserved_for_new_workspaces(public_schema):
    names = reserved_subdomains()
    assert {"admin", "api", "www", "control"} <= names
    assert "crm" not in names
    assert make_unique_schema_name("Admin") != "admin"
    assert make_unique_schema_name("Control") != "control"
