"""
"Set up receiving": the CRM points the number's Meta app webhook at this
workspace and subscribes its WhatsApp Business Account, so customer messages
reach the CRM and its inbox without anyone copying URLs into Meta.
"""
from unittest.mock import MagicMock, patch

import pytest
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.authentication.models import Agent
from apps.communications.models import WhatsAppConfig
from apps.communications.views import WhatsAppAccountReceiveSetupView
from apps.core.constants import AgentRole

# The view builds the webhook URL from the request's host, which Django checks
# against ALLOWED_HOSTS; production allows the tenant domains, tests don't.
pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _tenant_host_allowed(settings):
    settings.ALLOWED_HOSTS = ["acme.easyian.shop"]


def _account(label="Sales", waba="W1", provider="meta_cloud", **creds):
    acct = WhatsAppConfig(label=label, provider=provider, is_active=True, inbound_enabled=False,
                          credentials={"access_token": "tok", "phone_number_id": f"pn-{label}",
                                       "business_account_id": waba, **creds})
    acct.save()
    return acct


@pytest.fixture
def admin():
    return Agent.objects.create_agent(email="ad@x.com", name="Admin", password="Pw@12345678", role=AgentRole.ADMIN)


def _resp(body, code=200):
    r = MagicMock(status_code=code)
    r.json.return_value = body
    return r


def _meta(app_error=None):
    calls = []

    def fake(method, url, params=None, headers=None, timeout=None):
        calls.append((method, url, params or {}, headers or {}))
        if url.endswith("/app"):
            return _resp({"id": "APP1", "name": "Client app"})
        if url.endswith("/APP1/subscriptions"):
            if app_error:
                return _resp({"error": {"message": app_error}}, 400)
            return _resp({"success": True})
        if url.endswith("/subscribed_apps"):
            return _resp({"success": True})
        return _resp({"error": {"message": "unexpected"}}, 400)

    return fake, calls


def _post(admin, acct, data=None, secure=True):
    req = APIRequestFactory().post(f"/x/{acct.pk}/", data or {}, format="json", secure=secure,
                                   HTTP_HOST="acme.easyian.shop")
    force_authenticate(req, user=admin)
    req.has_feature = lambda k: True
    return WhatsAppAccountReceiveSetupView.as_view()(req, pk=acct.pk)


def test_it_sets_up_the_webhook_and_switches_receiving_on(admin):
    acct = _account()
    sibling = _account("Support", waba="W1")
    other_waba = _account("Other", waba="W2")
    fake, calls = _meta()
    with patch("apps.communications.meta_webhook_setup.requests.request", side_effect=fake):
        r = _post(admin, acct, {"app_secret": "s3cret"})
    assert r.status_code == 200, r.data
    assert r.data["callback_url"] == "https://acme.easyian.shop/api/v1/integrations/meta/whatsapp/"

    sub = next(c for c in calls if c[1].endswith("/APP1/subscriptions"))
    assert sub[2]["object"] == "whatsapp_business_account"
    assert sub[2]["callback_url"] == r.data["callback_url"]
    assert sub[2]["access_token"] == "APP1|s3cret"
    assert "messages" in sub[2]["fields"]
    assert any(c[1].endswith("/W1/subscribed_apps") for c in calls)

    acct.refresh_from_db(); sibling.refresh_from_db(); other_waba.refresh_from_db()
    assert acct.inbound_enabled and acct.credentials["app_secret"] == "s3cret"
    assert sub[2]["verify_token"] == acct.credentials["verify_token"]
    # Numbers of the same WhatsApp Business Account share the webhook.
    assert sibling.inbound_enabled and sibling.credentials["verify_token"] == acct.credentials["verify_token"]
    assert not other_waba.inbound_enabled


def test_it_asks_for_the_app_secret_when_none_is_saved(admin):
    acct = _account()
    with patch("apps.communications.meta_webhook_setup.requests.request") as req:
        r = _post(admin, acct)
    assert r.status_code == 400 and "App secret" in r.data["message"]
    assert not req.called


def test_a_wrong_app_secret_is_explained(admin):
    acct = _account(app_secret="old")
    fake, _ = _meta(app_error="Invalid OAuth access token - Cannot parse access token")
    with patch("apps.communications.meta_webhook_setup.requests.request", side_effect=fake):
        r = _post(admin, acct)
    assert r.status_code == 400 and "same Meta app" in r.data["message"]


def test_it_needs_https_and_a_meta_number(admin):
    acct = _account(app_secret="s")
    with patch("apps.communications.meta_webhook_setup.requests.request") as req:
        assert _post(admin, acct, secure=False).status_code == 400
        bsp = _account("BSP", provider="interakt")
        assert _post(admin, bsp).status_code == 400
    assert not req.called


def test_new_numbers_receive_by_default():
    acct = WhatsAppConfig(label="New", provider="meta_cloud", credentials={"phone_number_id": "p9"})
    acct.save()
    assert acct.inbound_enabled
