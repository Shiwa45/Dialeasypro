"""
AI call summary minutes: a monthly allowance per plan (or tenant override).
Failed transcriptions use nothing; a call is charged once.
"""
from unittest.mock import patch

import pytest
from django.db import connection
from django.test import override_settings

from apps.ai import minutes, tasks
from apps.ai.constants import InsightStatus
from apps.ai.models import AIMinutesUsage, CallInsight
from apps.ai.services import transcription
from apps.authentication.models import Agent
from apps.calls.models import CallLog, CallRecording

pytestmark = pytest.mark.django_db

CLOUD = "https://res.cloudinary.com/demo/video/upload/v1/call_recordings/crm/call_x.mp3"
OK = {"text": "Agent: hello", "language": "", "provider": "gemini"}


@pytest.fixture
def admin():
    return Agent.objects.create_tenant_admin(email="adm@m.l", name="Adm", password="Pw@12345678")


def _rec(admin, seconds=125):
    call = CallLog.objects.create(agent=admin, phone_number="+919812300001", is_connected=True,
                                  duration_seconds=seconds)
    return CallRecording.objects.create(call=call, cloud_url=CLOUD, format="mp3", duration_seconds=seconds)


@pytest.fixture
def ai_on():
    with patch("apps.ai.tasks._tenant_has", return_value=True), \
            patch("apps.ai.tasks.analyse_call.delay") as analyse:
        yield analyse


def _allow(n):
    return patch("apps.ai.minutes.allowance", return_value=n)


def _run(rec, **kw):
    return tasks.transcribe_call.run(connection.schema_name, str(rec.call_id), **kw)


def test_minutes_round_up_and_are_at_least_one():
    assert minutes.minutes_for(0) == 1
    assert minutes.minutes_for(60) == 1
    assert minutes.minutes_for(61) == 2


@override_settings(GEMINI_API_KEY="k")
def test_a_transcribed_call_is_charged_once(admin, ai_on):
    rec = _rec(admin, 125)
    with _allow(100), patch("apps.ai.services.transcription.transcribe", return_value=OK):
        _run(rec)
        _run(rec, force=True)  # a re-run is not charged again
    usage = AIMinutesUsage.objects.get(call_id=rec.call_id)
    assert usage.minutes == 3 and usage.seconds == 125
    with _allow(100):
        st = minutes.state()
    assert st["used"] == 3 and st["remaining"] == 97 and not st["exhausted"]


@override_settings(GEMINI_API_KEY="k")
def test_a_failed_transcription_uses_nothing(admin, ai_on):
    rec = _rec(admin)
    with _allow(100), patch("apps.ai.services.transcription.transcribe",
                            side_effect=transcription.NoSpeech("no speech")):
        _run(rec)
    assert not AIMinutesUsage.objects.exists()


@override_settings(GEMINI_API_KEY="k")
def test_when_minutes_run_out_recordings_wait(admin, ai_on):
    first, second = _rec(admin, 60), _rec(admin, 60)
    with _allow(1), patch("apps.ai.services.transcription.transcribe", return_value=OK) as t:
        _run(first)
        assert _run(second) == {"skipped": "ai_minutes_used_up"}
        assert t.call_count == 1
    insight = CallInsight.objects.get(call_id=second.call_id)
    assert insight.status == InsightStatus.PENDING and "used up" in insight.error
    second.refresh_from_db()
    assert second.transcript_status == "pending"


@override_settings(GEMINI_API_KEY="k")
def test_unlimited_when_the_plan_sets_no_allowance(admin, ai_on):
    with _allow(None), patch("apps.ai.services.transcription.transcribe", return_value=OK):
        for _ in range(3):
            assert _run(_rec(admin, 600))["transcribed"] is True
    with _allow(None):
        assert minutes.state()["remaining"] is None


def test_the_tenant_override_beats_the_plan():
    from apps.tenants.models import Tenant

    connection.set_schema_to_public()
    tenant = Tenant.objects.get(schema_name="test_tenant")
    connection.set_schema("test_tenant")
    tenant.ai_minutes_override = 250
    assert minutes.allowance(tenant) == 250
    tenant.ai_minutes_override = None
    with patch("apps.core.quotas.current_plan") as plan:
        plan.return_value.ai_minutes_per_month = 500
        assert minutes.allowance(tenant) == 500


def test_summarise_refuses_when_minutes_are_used_up(admin):
    from rest_framework.test import APIRequestFactory, force_authenticate

    from apps.ai.views import CallSummariseView

    rec = _rec(admin)
    req = APIRequestFactory().post("/x/", {}, format="json")
    req.has_feature = lambda key: True
    force_authenticate(req, user=admin)
    cfg = type("Cfg", (), {"ready": True})()
    with _allow(0), patch("apps.ai.services.providers.current_config", return_value=cfg):
        resp = CallSummariseView.as_view()(req, pk=rec.call_id)
    assert resp.status_code == 403 and resp.data["error"] == "ai_minutes_used_up"
