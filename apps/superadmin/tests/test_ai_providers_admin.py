"""
The super admin's AI Providers page: one row, keys never shown back, a blank
box keeps the saved key, and a default provider must have a key.
"""
import pytest
from django.test import override_settings

from apps.superadmin.admin import AIProviderSettingsForm
from apps.superadmin.models import AIProviderSettings

pytestmark = pytest.mark.django_db

BASE = {
    "transcription_provider": "gemini", "summary_provider": "gemini",
    "gemini_model": "", "gemini_transcribe_model": "",
    "groq_transcribe_model": "whisper-large-v3-turbo", "groq_summary_model": "llama-3.3-70b-versatile",
    "sarvam_model": "saaras:v4", "deepgram_model": "nova-3",
}


def _save(data):
    form = AIProviderSettingsForm(data={**BASE, **data}, instance=AIProviderSettings.get_solo())
    ok = form.is_valid()
    if ok:
        form.save()
    return ok, form


@override_settings(GEMINI_API_KEY="")
def test_keys_are_saved_kept_and_removed():
    ok, _ = _save({"gemini_api_key": "g-1", "sarvam_api_key": "s-1", "transcription_provider": "sarvam"})
    assert ok
    row = AIProviderSettings.get_solo()
    assert row.api_keys == {"gemini": "g-1", "sarvam": "s-1"} and row.transcription_provider == "sarvam"

    ok, _ = _save({"transcription_provider": "sarvam"})       # blank boxes keep the keys
    assert ok and AIProviderSettings.get_solo().api_keys == {"gemini": "g-1", "sarvam": "s-1"}

    ok, _ = _save({"remove_keys": ["sarvam"]})
    assert ok and AIProviderSettings.get_solo().api_keys == {"gemini": "g-1"}


@override_settings(GEMINI_API_KEY="", GROQ_API_KEY="")
def test_a_default_provider_needs_a_key():
    ok, form = _save({"gemini_api_key": "g", "summary_provider": "groq"})
    assert not ok and "summary_provider" in form.errors


@override_settings(DEEPGRAM_API_KEY="from-env")
def test_an_env_key_counts():
    ok, _ = _save({"transcription_provider": "deepgram", "gemini_api_key": "g"})
    assert ok


def test_the_settings_row_is_a_singleton_and_cannot_be_deleted():
    a = AIProviderSettings.get_solo()
    b = AIProviderSettings.get_solo()
    assert a.pk == b.pk == 1 and AIProviderSettings.objects.count() == 1
    a.delete()
    assert AIProviderSettings.objects.count() == 1


def test_the_admin_page_renders_without_showing_keys(client, settings):
    from django.contrib.auth import get_user_model
    from django.urls import reverse, set_urlconf

    set_urlconf(settings.PUBLIC_SCHEMA_URLCONF)
    try:
        row = AIProviderSettings.get_solo()
        row.api_keys = {"groq": "gsk_supersecret1234"}
        row.save()
        User = get_user_model()
        admin_user = User.objects.filter(is_superuser=True).first()
        if admin_user is None:
            admin_user = User.objects.create_superuser(username="root", email="root@x.l",
                                                       password="Pw@12345678")
        client.force_login(admin_user)
        url = reverse("admin:superadmin_aiprovidersettings_change", args=[1])
        r = client.get(url, HTTP_HOST="localhost", follow=True)
        body = r.content.decode()
        assert r.status_code == 200, body[:500]
        assert "gsk_supersecret1234" not in body
        assert "…1234" in body and "Speech-to-text provider" in body
    finally:
        set_urlconf(None)
