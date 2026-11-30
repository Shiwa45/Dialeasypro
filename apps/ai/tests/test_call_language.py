"""
The language spoken on a workspace's calls.

Tamil (and other non-Hindi) calls could not be summarised: transcription told
the AI to expect Hindi and English only, so a Tamil call came back as garbled
Hindi or "no speech". Each workspace now sets its call language (Hindi by
default) in Settings → AI Call Summary; transcription listens for it, and a
transcript made for another language is made again on Summarise. Summaries
stay in English.
"""
from unittest.mock import patch

import pytest
from django.db import connection
from django.test import override_settings
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.ai import tasks
from apps.ai.constants import CALL_LANGUAGES
from apps.ai.services import insights, transcription
from apps.ai.views import AISettingsView, CallSummariseView
from apps.authentication.models import Agent
from apps.calls.models import CallLog, CallRecording
from apps.core.constants import AgentRole
from apps.tenants.models import Tenant

pytestmark = pytest.mark.django_db


@pytest.fixture
def admin():
    return Agent.objects.create_agent(email="ad@l.l", name="Admin", password="Pw@12345678",
                                      role=AgentRole.ADMIN)


@pytest.fixture
def agent():
    return Agent.objects.create_agent(email="ag@l.l", name="Asha", password="Pw@12345678")


def _tenant():
    return Tenant.objects.get(schema_name=connection.schema_name)


def _call(agent, transcript="", language=""):
    call = CallLog.objects.create(agent=agent, phone_number="+919812300001", is_connected=True,
                                  duration_seconds=60)
    CallRecording.objects.create(call=call, cloud_url="https://res.cloudinary.com/d/video/upload/v1/x.mp3",
                                 format="mp3", duration_seconds=60, transcript=transcript,
                                 transcript_status="done" if transcript else "pending",
                                 transcript_language=language)
    return call


def _req(method, user, data=None):
    request = getattr(APIRequestFactory(), method)("/x/", data or {}, format="json")
    force_authenticate(request, user=user)
    request.has_feature = lambda key: True
    return request


# ============================================================
# Prompts
# ============================================================

def test_hindi_is_the_default_and_keeps_its_old_rule():
    assert _tenant().ai_call_language == "hi"
    assert "Transliterate the Hindi into Latin script" in transcription.prompt("hi")
    assert transcription.PROMPT == transcription.prompt("hi")


def test_tamil_is_transcribed_in_tamil_not_listened_for_as_hindi():
    p = transcription.prompt("ta")
    assert "usually in Tamil" in p and "Tamil script" in p and "Do not translate" in p
    assert "Transliterate the Hindi" not in p


def test_auto_detect_names_the_indian_languages():
    p = transcription.prompt("auto")
    assert "any Indian language" in p and "Telugu" in p


def test_summaries_stay_in_english_whatever_the_call_language():
    for code in CALL_LANGUAGES:
        sp = insights.system_prompt(code)
        assert "Write in plain English" in sp
        assert "{" not in sp  # every placeholder filled
    assert "usually in Tamil" in insights.system_prompt("ta")


def test_the_task_passes_the_workspace_language_to_transcription(agent):
    t = _tenant()
    t.ai_call_language = "te"
    t.save(update_fields=["ai_call_language"])
    call = _call(agent)
    with override_settings(GEMINI_API_KEY="k"), \
            patch("apps.ai.tasks._tenant_has", return_value=True), \
            patch("apps.ai.services.transcription.transcribe",
                  return_value={"text": "x" * 200, "language": "te", "provider": "m"}) as tr, \
            patch("apps.ai.tasks.analyse_call.delay"):
        tasks.transcribe_call.run(connection.schema_name, str(call.pk))
    assert tr.call_args.kwargs["language"] == "te"
    assert CallRecording.objects.get(call=call).transcript_language == "te"


# ============================================================
# Settings
# ============================================================

def test_admin_sets_the_call_language(admin):
    r = AISettingsView.as_view()(_req("get", admin))
    assert r.data["call_language"] == "hi" and r.data["call_language_label"] == "Hindi"
    assert {"code": "ta", "label": "Tamil"} in r.data["options"]

    r = AISettingsView.as_view()(_req("patch", admin, {"call_language": "ta"}))
    assert r.status_code == 200 and r.data["call_language"] == "ta"
    assert _tenant().ai_call_language == "ta"

    r = AISettingsView.as_view()(_req("patch", admin, {"call_language": "klingon"}))
    assert r.status_code == 400


def test_agents_can_read_but_not_change_it(agent):
    assert AISettingsView.as_view()(_req("get", agent)).status_code == 200
    assert AISettingsView.as_view()(_req("patch", agent, {"call_language": "ta"})).status_code == 403
    assert _tenant().ai_call_language == "hi"


# ============================================================
# A transcript made for another language is made again
# ============================================================

def _summarise(user, call):
    with override_settings(GEMINI_API_KEY="k"), \
            patch("apps.ai.views.transcribe_call.delay") as tr, \
            patch("apps.ai.views.analyse_call.delay") as an:
        r = CallSummariseView.as_view()(_req("post", user), pk=call.pk)
    return r, tr, an


def test_a_transcript_heard_as_hindi_is_redone_after_switching_to_tamil(agent):
    call = _call(agent, transcript="garbled hindi " * 20, language="")  # made before the setting
    t = _tenant()
    t.ai_call_language = "ta"
    t.save(update_fields=["ai_call_language"])
    r, tr, an = _summarise(agent, call)
    assert r.status_code == 202 and r.data["transcribing"] is True
    tr.assert_called_once()
    assert tr.call_args.kwargs.get("force") is True
    an.assert_not_called()


def test_a_transcript_in_the_right_language_is_reused(agent):
    call = _call(agent, transcript="tamil words " * 20, language="ta")
    t = _tenant()
    t.ai_call_language = "ta"
    t.save(update_fields=["ai_call_language"])
    r, tr, an = _summarise(agent, call)
    assert r.data["transcribing"] is False
    an.assert_called_once()
    tr.assert_not_called()


def test_old_transcripts_count_as_hindi(agent):
    call = _call(agent, transcript="hindi words " * 20, language="")
    r, tr, an = _summarise(agent, call)
    an.assert_called_once()
    tr.assert_not_called()
