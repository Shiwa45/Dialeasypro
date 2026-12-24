"""
The platform Meta app's own webhooks (WhatsApp + Lead Ads) are created,
completed or left alone as they should be — the missing WhatsApp webhook was
why "Connect WhatsApp" numbers (coexistence above all) received nothing.
"""
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.core.management import CommandError, call_command
from django.test import override_settings

from apps.core.utils import public_api_base_url
from apps.integrations import meta_platform_webhooks as mpw

APP = dict(META_APP_ID="111", META_APP_SECRET="sec", META_WA_APP_ID="", META_WA_APP_SECRET="",
           META_WA_ES_CONFIG_ID="cfg", META_VERIFY_TOKEN="vt-1", BASE_DOMAIN="easyian.shop",
           META_OAUTH_REDIRECT_URI="https://api.easyian.shop/api/v1/public/meta/oauth/callback/",
           PUBLIC_API_URL="")
WA_URL = "https://api.easyian.shop/api/v1/public/meta/whatsapp/"
LG_URL = "https://api.easyian.shop/api/v1/public/meta/leadgen/"


class Resp:
    def __init__(self, data, status=200):
        self._data, self.status_code, self.content = data, status, b"x"

    def json(self):
        return self._data


class FakeMeta:
    def __init__(self, subs=None, refuse=False):
        self.subs = {s["object"]: s for s in (subs or [])}
        self.refuse = refuse
        self.posts = []

    def get(self, url, params):
        assert url.endswith("/111/subscriptions") and params["access_token"] == "111|sec"
        return Resp({"data": list(self.subs.values())})

    def post(self, url, params):
        self.posts.append(params)
        if self.refuse:
            return Resp({"error": {"message": "Callback verification failed"}}, 400)
        self.subs[params["object"]] = {"object": params["object"], "callback_url": params["callback_url"],
                                       "active": True, "fields": [{"name": f} for f in params["fields"].split(",")]}
        return Resp({"success": True})


def _run(meta, **kw):
    cache.delete(mpw.CACHE_KEY)
    with patch.object(mpw, "_get", meta.get), patch.object(mpw, "_post", meta.post):
        return mpw.ensure_all(**kw)


@override_settings(**APP)
def test_the_public_api_host_comes_from_the_redirect_uri_not_the_web_domain():
    assert public_api_base_url() == "https://api.easyian.shop"
    with override_settings(PUBLIC_API_URL="https://hooks.example.com/"):
        assert public_api_base_url() == "https://hooks.example.com"
    with override_settings(META_OAUTH_REDIRECT_URI=""):
        assert public_api_base_url() == "https://easyian.shop"


@override_settings(**APP)
def test_missing_webhooks_are_created_with_every_coexistence_field():
    meta = FakeMeta()
    result = _run(meta)
    assert result["whatsapp"]["status"] == "set" and result["leadgen"]["status"] == "set"
    wa = next(p for p in meta.posts if p["object"] == "whatsapp_business_account")
    assert wa["callback_url"] == WA_URL and wa["verify_token"] == "vt-1"
    assert {"messages", "smb_message_echoes", "history", "smb_app_state_sync"} <= set(wa["fields"].split(","))
    lg = next(p for p in meta.posts if p["object"] == "page")
    assert lg["callback_url"] == LG_URL and lg["fields"] == "leadgen"


@override_settings(**APP)
def test_a_correct_webhook_is_left_alone_and_then_cached():
    meta = FakeMeta(subs=[
        {"object": "whatsapp_business_account", "callback_url": WA_URL, "active": True,
         "fields": [{"name": f} for f in mpw.WHATSAPP_FIELDS]},
        {"object": "page", "callback_url": LG_URL, "active": True, "fields": [{"name": "leadgen"}]},
    ])
    result = _run(meta)
    assert {v["status"] for v in result.values()} == {"ok"} and meta.posts == []
    with patch.object(mpw, "_get", side_effect=AssertionError("no call while cached")):
        assert mpw.ensure_all()["whatsapp"]["cached"] is True


@override_settings(**APP)
def test_a_webhook_missing_fields_is_completed_keeping_the_others():
    meta = FakeMeta(subs=[{"object": "whatsapp_business_account", "callback_url": WA_URL, "active": True,
                           "fields": [{"name": "messages"}, {"name": "flows"}]}])
    _run(meta)
    wa = next(p for p in meta.posts if p["object"] == "whatsapp_business_account")
    assert {"flows", "history", "smb_message_echoes"} <= set(wa["fields"].split(","))


@override_settings(**APP)
def test_a_webhook_pointing_elsewhere_is_reported_not_moved_unless_forced():
    meta = FakeMeta(subs=[{"object": "whatsapp_business_account", "callback_url": "https://old.example/hook",
                           "active": True, "fields": [{"name": "messages"}]}])
    result = _run(meta)
    assert result["whatsapp"]["status"] == "elsewhere"
    assert not any(p["object"] == "whatsapp_business_account" for p in meta.posts)
    assert _run(meta, force=True)["whatsapp"]["status"] == "set"


@override_settings(**APP)
def test_a_refusal_is_reported_and_not_cached():
    meta = FakeMeta(refuse=True)
    result = _run(meta)
    assert result["whatsapp"]["status"] == "error" and "verification" in result["whatsapp"]["error"]
    assert not cache.get(mpw.CACHE_KEY)


@override_settings(**{**APP, "META_APP_ID": "", "META_APP_SECRET": ""})
def test_nothing_to_do_without_the_platform_app():
    assert mpw.ensure_all() == {}


@override_settings(**APP)
def test_the_command_sets_both_and_fails_loudly_when_it_cannot():
    meta = FakeMeta()
    with patch.object(mpw, "_get", meta.get), patch.object(mpw, "_post", meta.post):
        call_command("setup_whatsapp_platform_webhook")
    assert {p["object"] for p in meta.posts} == {"whatsapp_business_account", "page"}

    meta = FakeMeta(refuse=True)
    with patch.object(mpw, "_get", meta.get), patch.object(mpw, "_post", meta.post):
        with pytest.raises(CommandError):
            call_command("setup_whatsapp_platform_webhook")


@override_settings(**APP)
def test_the_hourly_task_reports_each_webhook():
    from apps.integrations.tasks import ensure_meta_platform_webhooks

    meta = FakeMeta()
    with patch.object(mpw, "_get", meta.get), patch.object(mpw, "_post", meta.post):
        assert ensure_meta_platform_webhooks.run() == {"whatsapp": "set", "leadgen": "set"}


@pytest.mark.django_db
@override_settings(**APP)
def test_receive_messages_on_a_connect_whatsapp_number_repairs_the_webhook():
    from apps.communications.meta_webhook_setup import connect_receiving
    from apps.communications.models import WhatsAppConfig

    acct = WhatsAppConfig.objects.create(
        label="Client", provider="meta_cloud", is_active=True, inbound_enabled=False,
        credentials={"access_token": "t", "phone_number_id": "9", "business_account_id": "8",
                     "connected_via": "embedded_signup", "coexistence": True})
    meta = FakeMeta()
    with patch.object(mpw, "_get", meta.get), patch.object(mpw, "_post", meta.post), \
            patch("apps.communications.meta_webhook_setup.requests.request") as req:
        req.return_value.status_code = 200
        req.return_value.json.return_value = {"success": True}
        result = connect_receiving(acct, "https://ignored/")
    assert result["webhook"] == "set"
    assert any(p["object"] == "whatsapp_business_account" for p in meta.posts)
    acct.refresh_from_db()
    assert acct.inbound_enabled


@pytest.mark.django_db
@override_settings(**APP)
def test_receive_messages_says_so_when_the_webhook_cannot_be_set():
    from apps.communications.meta_webhook_setup import WebhookSetupError, connect_receiving
    from apps.communications.models import WhatsAppConfig

    acct = WhatsAppConfig.objects.create(
        label="Client", provider="meta_cloud", is_active=True,
        credentials={"access_token": "t", "phone_number_id": "9", "business_account_id": "8",
                     "connected_via": "embedded_signup"})
    with patch.object(mpw, "_get", FakeMeta(refuse=True).get), patch.object(mpw, "_post", FakeMeta(refuse=True).post):
        with pytest.raises(WebhookSetupError):
            connect_receiving(acct, "https://ignored/")
