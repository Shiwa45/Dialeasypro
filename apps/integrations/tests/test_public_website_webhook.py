"""
Every workspace's website form works on one public address
(https://api.<domain>/api/v1/integrations/webhook/<token>/), and a plain HTML
form post (no JavaScript, no JSON) creates the lead too.
"""
import json

import pytest
from django.core.cache import cache
from django.db import connection

from apps.core.constants import LeadSource
from apps.integrations.models import LeadSourceConfig
from apps.leads.models import Lead
from apps.tenants.models import Tenant, WebhookTokenRoute

pytestmark = pytest.mark.django_db

PUBLIC_HOST = "api.unknown-host.test"  # no workspace → the public urlconf


@pytest.fixture
def website():
    cache.clear()
    return LeadSourceConfig.objects.create(source=LeadSource.WEBSITE, is_active=True)


def _public_post(client, token, **kw):
    connection.set_schema_to_public()
    client.defaults["HTTP_HOST"] = PUBLIC_HOST
    try:
        return client.post(f"/api/v1/integrations/webhook/{token}/", **kw)
    finally:
        connection.set_schema("test_tenant")


def _leads(phone):
    connection.set_schema("test_tenant")
    return Lead.objects.filter(phone__endswith=phone)


def test_saving_an_integration_routes_its_token(website):
    route = WebhookTokenRoute.objects.get(token=website.webhook_token)
    assert route.tenant.schema_name == "test_tenant" and route.config_id == str(website.pk)


def test_json_on_the_public_address_lands_in_the_workspace(client, website):
    r = _public_post(client, website.webhook_token, data=json.dumps({"name": "Asha", "phone": "9812300071"}),
                     content_type="application/json")
    assert r.status_code == 200 and r.json()["status"] == "ok"
    assert _leads("9812300071").exists()


def test_an_unrouted_token_is_found_once_and_remembered(client, website):
    WebhookTokenRoute.objects.all().delete()
    r = _public_post(client, website.webhook_token, data=json.dumps({"name": "B", "phone": "9812300072"}),
                     content_type="application/json")
    assert r.status_code == 200 and _leads("9812300072").exists()
    assert WebhookTokenRoute.objects.filter(token=website.webhook_token).exists()


def test_a_wrong_token_is_refused(client, website):
    r = _public_post(client, "nope-" + "x" * 20, data="{}", content_type="application/json")
    assert r.status_code == 401


def test_a_plain_html_form_redirects_to_the_thank_you_page(client, website):
    r = _public_post(client, website.webhook_token, HTTP_ACCEPT="text/html",
                     data={"name": "Chetan", "mobile": "9812300073", "city": "Pune",
                           "_redirect": "https://client.example/thanks"})
    assert r.status_code == 303 and r["Location"] == "https://client.example/thanks"
    lead = _leads("9812300073").get()
    assert lead.name == "Chetan"


def test_without_a_redirect_the_visitor_sees_a_thank_you_page(client, website):
    r = _public_post(client, website.webhook_token, HTTP_ACCEPT="text/html",
                     data={"name": "Dev", "phone": "9812300074"})
    assert r.status_code == 200 and "Thank you" in r.content.decode()
    assert _leads("9812300074").exists()


def test_the_bot_trap_files_nothing(client, website):
    r = _public_post(client, website.webhook_token, data={"name": "Bot", "phone": "9812300075", "_honey": "x"})
    assert r.status_code == 200 and not _leads("9812300075").exists()


def test_the_workspace_address_still_takes_form_posts(client, website):
    r = client.post(f"/api/v1/integrations/webhook/{website.webhook_token}/",
                    data={"name": "Esha", "phone": "9812300076"})
    assert r.status_code == 200 and _leads("9812300076").exists()


def test_deleting_the_integration_removes_the_route(website):
    token = website.webhook_token
    website.delete()
    assert not WebhookTokenRoute.objects.filter(token=token).exists()


def test_the_crm_shows_the_public_address(settings, website):
    from apps.integrations.serializers import LeadSourceConfigSerializer

    settings.PUBLIC_API_URL = "https://api.easyian.shop"
    url = LeadSourceConfigSerializer(website).data["webhook_url"]
    assert url == f"https://api.easyian.shop/api/v1/integrations/webhook/{website.webhook_token}/"
