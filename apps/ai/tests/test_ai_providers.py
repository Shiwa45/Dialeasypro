"""
AI providers chosen in the super admin (System → AI Providers), per tenant.

* the platform default and the keys live on one encrypted settings row;
* a tenant can override either provider;
* a blank key falls back to the server's .env;
* speech-to-text goes to Gemini, Groq Whisper, Deepgram or Sarvam (batch);
* summaries go to Gemini or Groq, and come back in the same shape.
"""
import json
from unittest.mock import MagicMock, patch

import pytest
from django.db import connection
from django.test import override_settings

from apps.ai.services import insights, providers, transcription
from apps.superadmin.models import AIProviderSettings
from apps.tenants.models import Tenant

pytestmark = pytest.mark.django_db


def _settings(**kw):
    row = AIProviderSettings.get_solo()
    for k, v in kw.items():
        setattr(row, k, v)
    row.save()
    return row


def _tenant(**kw):
    t = Tenant.objects.get(schema_name=connection.schema_name)
    for k, v in kw.items():
        setattr(t, k, v)
    t.save(update_fields=list(kw))
    return t


def _resp(status=200, payload=None, text=""):
    r = MagicMock()
    r.status_code = status
    r.json.return_value = payload if payload is not None else {}
    r.text = text or json.dumps(payload or {})
    return r


# ============================================================
# Configuration
# ============================================================

@override_settings(GEMINI_API_KEY="env-gemini", GROQ_API_KEY="")
def test_defaults_and_env_fallback():
    cfg = providers.config_for(connection.schema_name)
    assert (cfg.transcription_provider, cfg.summary_provider) == ("gemini", "gemini")
    assert cfg.key("gemini") == "env-gemini" and cfg.ready
    assert cfg.key("groq") == ""


@override_settings(GEMINI_API_KEY="env-gemini")
def test_keys_saved_in_the_super_admin_win_and_are_encrypted():
    _settings(api_keys={"gemini": "db-gemini", "sarvam": "db-sarvam"}, transcription_provider="sarvam")
    cfg = providers.config_for(connection.schema_name)
    assert cfg.key("gemini") == "db-gemini" and cfg.key("sarvam") == "db-sarvam"
    assert cfg.transcription_provider == "sarvam"
    with connection.cursor() as cur:
        cur.execute("SELECT api_keys FROM public.superadmin_aiprovidersettings WHERE id = 1")
        raw = cur.fetchone()[0]
    assert "db-sarvam" not in raw and "db-gemini" not in raw


def test_a_tenant_can_override_the_default():
    _settings(api_keys={"gemini": "g", "groq": "q", "deepgram": "d"})
    _tenant(ai_transcription_provider="deepgram", ai_summary_provider="groq")
    cfg = providers.config_for(connection.schema_name)
    assert (cfg.transcription_provider, cfg.summary_provider) == ("deepgram", "groq")
    # The platform itself still uses the default.
    assert providers.config_for(None).transcription_provider == "gemini"


def test_a_provider_without_a_key_is_not_ready():
    _settings(api_keys={"gemini": "g"}, transcription_provider="sarvam")
    cfg = providers.config_for(connection.schema_name)
    assert not cfg.transcription_ready and cfg.summary_ready and not cfg.ready
    assert "Sarvam" in cfg.missing_key_message("sarvam")


# ============================================================
# Speech-to-text
# ============================================================

def _cfg(provider, **kw):
    return providers.AIConfig(transcription_provider=provider, summary_provider="gemini",
                              keys={provider: "KEY", "gemini": "G"}, **kw)


def test_groq_whisper():
    with patch("apps.ai.services.providers.requests.request",
               return_value=_resp(payload={"text": " Vanakkam sir "})) as req:
        text, label = providers.transcribe_audio(_cfg("groq"), b"mp3", "audio/mp3", "ta")
    assert text == "Vanakkam sir" and label == "groq:whisper-large-v3-turbo"
    method, url = req.call_args.args[:2]
    assert url.endswith("/openai/v1/audio/transcriptions")
    assert req.call_args.kwargs["data"]["language"] == "ta"
    assert req.call_args.kwargs["headers"]["Authorization"] == "Bearer KEY"


def test_deepgram_uses_speaker_turns_and_the_right_language():
    payload = {"results": {"utterances": [
        {"speaker": 0, "transcript": "Hello, I'm calling from Skyline."},
        {"speaker": 1, "transcript": "Haan boliye."},
    ]}}
    with patch("apps.ai.services.providers.requests.request", return_value=_resp(payload=payload)) as req:
        text, _ = providers.transcribe_audio(_cfg("deepgram"), b"mp3", "audio/mp3", "hi")
    assert text == "Speaker 1: Hello, I'm calling from Skyline.\nSpeaker 2: Haan boliye."
    params = req.call_args.kwargs["params"]
    assert params["language"] == "multi" and params["model"] == "nova-3"
    assert req.call_args.kwargs["headers"]["Authorization"] == "Token KEY"
    with patch("apps.ai.services.providers.requests.request", return_value=_resp(payload=payload)) as req:
        providers.transcribe_audio(_cfg("deepgram"), b"mp3", "audio/mp3", "ml")
    assert req.call_args.kwargs["params"]["language"] == "ml"


def test_sarvam_runs_a_batch_job():
    calls = []

    def fake(method, url, **kw):
        calls.append((method, url))
        if url.endswith("/job/v1"):
            assert kw["json"]["job_parameters"]["language_code"] == "ta-IN"
            assert kw["json"]["job_parameters"]["model"] == "saaras:v4"
            return _resp(202, {"job_id": "J1", "job_state": "Accepted"})
        if url.endswith("/upload-files"):
            return _resp(200, {"upload_urls": {"call.mp3": {"file_url": "https://blob/up?sas"}}})
        if url == "https://blob/up?sas":
            assert method == "PUT" and kw["headers"]["x-ms-blob-type"] == "BlockBlob"
            return _resp(201)
        if url.endswith("/J1/start"):
            return _resp(200, {"job_state": "Running"})
        if url.endswith("/J1/status"):
            return _resp(200, {"job_state": "Completed",
                               "job_details": [{"outputs": [{"file_name": "0.json"}]}]})
        if url.endswith("/download-files"):
            return _resp(200, {"download_urls": {"0.json": {"file_url": "https://blob/out"}}})
        if url == "https://blob/out":
            return _resp(200, {"transcript": "வணக்கம் சார்"})
        raise AssertionError(url)

    with patch("apps.ai.services.providers.requests.request", side_effect=fake), \
            patch("apps.ai.services.providers.time.sleep"):
        text, label = providers.transcribe_audio(_cfg("sarvam"), b"mp3", "audio/mp3", "ta")
    assert text == "வணக்கம் சார்" and label == "sarvam:saaras:v4"
    assert [m for m, _ in calls] == ["POST", "POST", "PUT", "POST", "GET", "POST", "GET"]


def test_a_rejected_key_is_a_setup_problem_not_a_retry():
    with patch("apps.ai.services.providers.requests.request", return_value=_resp(401, text="bad key")):
        with pytest.raises(providers.ProviderUnavailable):
            providers.transcribe_audio(_cfg("groq"), b"mp3", "audio/mp3", "hi")
    with patch("apps.ai.services.providers.requests.request", return_value=_resp(400, text="bad audio")):
        with pytest.raises(providers.PermanentProviderError):
            providers.transcribe_audio(_cfg("groq"), b"mp3", "audio/mp3", "hi")


def test_transcription_dispatches_to_the_chosen_provider():
    rec = MagicMock(duration_seconds=60)
    with patch("apps.ai.services.audio.prepare", return_value=(b"mp3", "audio/mp3")), \
            patch("apps.ai.services.providers.transcribe_audio",
                  return_value=("Agent: hello there", "groq:whisper-large-v3-turbo")):
        out = transcription.transcribe(rec, language="ta", config=_cfg("groq"))
    assert out == {"text": "Agent: hello there", "language": "ta", "provider": "groq:whisper-large-v3-turbo"}

    with patch("apps.ai.services.audio.prepare", return_value=(b"mp3", "audio/mp3")), \
            patch("apps.ai.services.providers.transcribe_audio", return_value=("", "groq:x")):
        with pytest.raises(transcription.NoSpeech):
            transcription.transcribe(rec, language="ta", config=_cfg("groq"))


# ============================================================
# Summary with Groq
# ============================================================

TRANSCRIPT = "Agent: Sir, the 2BHK in Skyline is 62 lakh. Lead: Too costly, my budget is 55. " * 3


def test_groq_summary_comes_back_in_the_same_shape():
    cfg = providers.AIConfig(summary_provider="groq", keys={"groq": "KEY"})
    content = json.dumps({
        "summary": "Lead finds the price high.", "sentiment": "Negative", "sentiment_score": -0.4,
        "key_points": "Budget 55 lakh", "objections": ["Price"], "next_action": "Offer the 1BHK",
        "suggested_disposition": "made-up", "coaching_notes": "Ask about budget earlier.",
    })
    reply = {"choices": [{"message": {"content": content}}], "usage": {"prompt_tokens": 900, "completion_tokens": 80}}
    with patch("apps.ai.services.providers.requests.request", return_value=_resp(payload=reply)) as req:
        out = insights.analyse(TRANSCRIPT, disposition_slugs=["interested"], meta={}, language="hi", config=cfg)
    assert out["summary"] == "Lead finds the price high." and out["sentiment"] == "negative"
    assert out["key_points"] == ["Budget 55 lakh"]          # a string became a list
    assert out["suggested_disposition"] == ""                # invented slug dropped
    assert (out["model"], out["input_tokens"], out["output_tokens"]) == ("groq:llama-3.3-70b-versatile", 900, 80)
    body = req.call_args.kwargs["json"]
    assert body["response_format"] == {"type": "json_object"} and body["model"] == "llama-3.3-70b-versatile"


def test_summary_without_a_key_is_unavailable():
    cfg = providers.AIConfig(summary_provider="groq", keys={})
    with pytest.raises(insights.InsightUnavailable):
        insights.analyse(TRANSCRIPT, disposition_slugs=[], meta={}, config=cfg)


# ============================================================
# Busy providers ("503 UNAVAILABLE — high demand")
# ============================================================

GEMINI_503 = ("Gemini request failed: 503 UNAVAILABLE. {'error': {'code': 503, 'message': "
              "'This model is currently experiencing high demand.', 'status': 'UNAVAILABLE'}}")


def test_busy_errors_are_recognised():
    from apps.ai.services.gemini import GeminiError

    assert providers.is_busy(GeminiError(GEMINI_503))
    assert providers.is_busy(providers.ProviderBusy("x"))
    assert not providers.is_busy(GeminiError("Gemini blocked the prompt: SAFETY"))
    assert not providers.is_busy(providers.ProviderUnavailable("Service unavailable: no key"))
    with patch("apps.ai.services.providers.requests.request", return_value=_resp(503, text="overloaded")):
        with pytest.raises(providers.ProviderBusy):
            providers.transcribe_audio(_cfg("groq"), b"mp3", "audio/mp3", "hi")


def test_a_busy_provider_falls_back_to_another_with_a_key():
    cfg = providers.AIConfig(transcription_provider="gemini", keys={"gemini": "G", "groq": "Q"})
    assert providers.fallback_chain(cfg, "transcription") == ["gemini", "groq"]
    rec = MagicMock(duration_seconds=60)
    from apps.ai.services.gemini import GeminiError

    def once(recording, language, c):
        if c.transcription_provider == "gemini":
            raise GeminiError(GEMINI_503)
        return {"text": "Agent: hello", "language": language, "provider": "groq:whisper"}

    with patch("apps.ai.services.transcription._transcribe_once", side_effect=once):
        out = transcription.transcribe(rec, language="hi", config=cfg)
    assert out["provider"] == "groq:whisper"


def test_when_every_provider_is_busy_it_says_so():
    cfg = providers.AIConfig(transcription_provider="gemini", keys={"gemini": "G"})
    from apps.ai.services.gemini import GeminiError

    with patch("apps.ai.services.transcription._transcribe_once", side_effect=GeminiError(GEMINI_503)):
        with pytest.raises(providers.ProviderBusy, match="busy"):
            transcription.transcribe(MagicMock(duration_seconds=60), language="hi", config=cfg)


def test_summary_falls_back_too():
    cfg = providers.AIConfig(summary_provider="gemini", keys={"gemini": "G", "groq": "Q"})

    def once(transcript, **kw):
        if kw["config"].summary_provider == "gemini":
            raise insights.InsightRequestFailed(GEMINI_503)
        return {"summary": "ok"}

    with patch("apps.ai.services.insights._analyse_once", side_effect=once):
        assert insights.analyse(TRANSCRIPT, disposition_slugs=[], meta={}, config=cfg) == {"summary": "ok"}


def test_a_busy_task_retries_soon_and_stays_summarising():
    from apps.ai import tasks
    from apps.ai.constants import InsightStatus
    from apps.ai.models import CallInsight
    from apps.authentication.models import Agent
    from apps.calls.models import CallLog, CallRecording

    agent = Agent.objects.create_agent(email="b@b.l", name="B", password="Pw@12345678")
    call = CallLog.objects.create(agent=agent, phone_number="+919812300001", is_connected=True,
                                  duration_seconds=40)
    CallRecording.objects.create(call=call, cloud_url="https://res.cloudinary.com/d/video/upload/v1/x.mp3",
                                 format="mp3", duration_seconds=40)
    task = MagicMock()
    task.request.retries = 0
    task.retry.side_effect = lambda **kw: RuntimeError(f"retry in {kw['countdown']}")

    err = tasks._busy_retry(task, call.pk, providers.ProviderBusy(providers.busy_message("gemini")))
    assert str(err) == "retry in 60"
    insight = CallInsight.objects.get(call=call)
    assert insight.status == InsightStatus.PROCESSING
    assert "busy" in insight.error and "Trying again automatically in about 1 min" in insight.error

    task.request.retries = len(tasks.BUSY_RETRY_DELAYS)
    assert tasks._busy_retry(task, call.pk, providers.ProviderBusy("Google Gemini is very busy.")) is None
    insight.refresh_from_db()
    assert insight.status == InsightStatus.FAILED and "Try again" in insight.error


# ============================================================
# Gemini 3 request settings (ai.google.dev/gemini-api/docs/gemini-3)
# ============================================================

def test_gemini3_gets_low_thinking_and_its_default_temperature():
    from apps.ai.services.gemini import generation_config, is_gemini3

    assert is_gemini3("gemini-3.8-flash") and is_gemini3("gemini-3.5-flash-lite")
    assert is_gemini3("gemini-4-argon") and not is_gemini3("gemini-2.5-flash")

    cfg = generation_config("gemini-3.8-flash", temperature=0.2, response_mime_type="application/json")
    assert cfg.temperature is None
    assert cfg.thinking_config is not None and str(cfg.thinking_config.thinking_level).lower().endswith("low")

    old = generation_config("gemini-2.5-flash", temperature=0.2)
    assert old.temperature == 0.2 and old.thinking_config is None

    # The dedicated speech-to-text model gets no thinking setting.
    assert generation_config("gemini-3.5-transcribe").thinking_config is None
