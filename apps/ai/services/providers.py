"""
TeleCRM Backend — apps/ai/services/providers.py

Which AI service does each half of the call-summary pipeline, and with what key.

  speech-to-text  recording → transcript   gemini | sarvam | groq | deepgram
  summary         transcript → insight     gemini | groq

The platform default and every API key live in the super admin
(System → AI Providers, superadmin.AIProviderSettings). A tenant may override
either choice on its own page (Tenant.ai_transcription_provider /
ai_summary_provider). A key left blank there falls back to the server's .env
(GEMINI_API_KEY, GROQ_API_KEY, SARVAM_API_KEY, DEEPGRAM_API_KEY), so a server
configured before this page existed keeps working.

The non-Gemini clients use plain HTTP (requests) rather than vendor SDKs:
three more SDKs in the image for a handful of endpoints wasn't worth it.
"""
import dataclasses
import json
import logging
import time
from dataclasses import dataclass, field

import requests
from django.conf import settings

from apps.ai.services.gemini import GeminiError, GeminiUnavailable

logger = logging.getLogger(__name__)

TRANSCRIPTION_PROVIDERS = ("gemini", "sarvam", "groq", "deepgram")
SUMMARY_PROVIDERS = ("gemini", "groq")
PROVIDER_LABELS = {
    "gemini": "Google Gemini",
    "sarvam": "Sarvam AI",
    "groq": "Groq",
    "deepgram": "Deepgram",
}
ENV_KEYS = {
    "gemini": "GEMINI_API_KEY",
    "groq": "GROQ_API_KEY",
    "sarvam": "SARVAM_API_KEY",
    "deepgram": "DEEPGRAM_API_KEY",
}

HTTP_TIMEOUT = 120          # seconds for one request (audio uploads included)
SARVAM_JOB_TIMEOUT = 15 * 60  # give a batch job this long to finish
SARVAM_POLL_SECONDS = 5


class ProviderUnavailable(GeminiUnavailable):
    """The chosen provider has no API key (or rejected it): a setup problem."""


class ProviderError(GeminiError):
    """The provider failed in a way worth retrying (network, 5xx, rate limit)."""


class PermanentProviderError(GeminiError):
    """The provider refused this input; retrying won't help."""


class ProviderBusy(ProviderError):
    """
    The service is overloaded or rate-limiting us ("503 UNAVAILABLE — high
    demand", "429 RESOURCE_EXHAUSTED"). Nothing is wrong with the call or the
    key: try another provider now, or this one again in a minute or two.
    """


_BUSY_MARKERS = (
    "503", "502", "504", "429", "unavailable", "overloaded", "high demand",
    "resource_exhausted", "rate limit", "too many requests", "try again later",
)


def is_busy(exc: BaseException) -> bool:
    """Whether a failure is the service being busy (worth a quick retry elsewhere)."""
    if isinstance(exc, ProviderBusy):
        return True
    if isinstance(exc, (GeminiUnavailable, PermanentProviderError)):
        return False
    text = str(exc).lower()
    return any(marker in text for marker in _BUSY_MARKERS)


def busy_message(provider: str) -> str:
    return (f"{PROVIDER_LABELS.get(provider, provider)} is very busy right now "
            "(too much demand worldwide).")


# Cheapest first: when the chosen provider is busy, the call is tried on any
# other provider that has a key.
_FALLBACK_ORDER = {
    "transcription": ("groq", "gemini", "deepgram", "sarvam"),
    "summary": ("groq", "gemini"),
}


def fallback_chain(cfg: "AIConfig", job: str) -> list[str]:
    """The chosen provider, then every other one with a key, for `job`."""
    primary = cfg.transcription_provider if job == "transcription" else cfg.summary_provider
    return [primary] + [p for p in _FALLBACK_ORDER[job] if p != primary and cfg.key(p)]


def with_provider(cfg: "AIConfig", job: str, provider: str) -> "AIConfig":
    field_name = "transcription_provider" if job == "transcription" else "summary_provider"
    return dataclasses.replace(cfg, **{field_name: provider})


@dataclass
class AIConfig:
    transcription_provider: str = "gemini"
    summary_provider: str = "gemini"
    keys: dict = field(default_factory=dict)
    gemini_model: str = ""
    gemini_transcribe_model: str = ""
    groq_transcribe_model: str = "whisper-large-v3-turbo"
    groq_summary_model: str = "llama-3.3-70b-versatile"
    sarvam_model: str = "saaras:v4"
    deepgram_model: str = "nova-3"

    def key(self, provider: str) -> str:
        return self.keys.get(provider, "") or ""

    @property
    def transcription_ready(self) -> bool:
        return bool(self.key(self.transcription_provider))

    @property
    def summary_ready(self) -> bool:
        return bool(self.key(self.summary_provider))

    @property
    def ready(self) -> bool:
        return self.transcription_ready and self.summary_ready

    def missing_key_message(self, provider: str) -> str:
        return (f"No API key is set for {PROVIDER_LABELS.get(provider, provider)}. "
                "Add it in the super admin under System → AI Providers "
                f"(or {ENV_KEYS.get(provider, 'its key')} in the server .env).")


def _platform_settings():
    try:
        from apps.superadmin.models import AIProviderSettings

        return AIProviderSettings.get_solo()
    except Exception as exc:  # noqa: BLE001 — table missing before migrate, etc.
        logger.warning("[ai] could not read AI provider settings: %s", exc)
        return None


def config_for(schema_name: str | None = None) -> AIConfig:
    """The providers, keys and models in force for this tenant (or the platform)."""
    row = _platform_settings()
    keys = {}
    for provider, env_name in ENV_KEYS.items():
        stored = row.stored_key(provider) if row else ""
        keys[provider] = stored or getattr(settings, env_name, "") or ""

    cfg = AIConfig(keys=keys)
    if row is not None:
        cfg.transcription_provider = row.transcription_provider or "gemini"
        cfg.summary_provider = row.summary_provider or "gemini"
        cfg.gemini_model = row.gemini_model
        cfg.gemini_transcribe_model = row.gemini_transcribe_model
        cfg.groq_transcribe_model = row.groq_transcribe_model or cfg.groq_transcribe_model
        cfg.groq_summary_model = row.groq_summary_model or cfg.groq_summary_model
        cfg.sarvam_model = row.sarvam_model or cfg.sarvam_model
        cfg.deepgram_model = row.deepgram_model or cfg.deepgram_model

    if schema_name and schema_name != "public":
        from apps.tenants.models import Tenant

        override = (
            Tenant.objects.filter(schema_name=schema_name)
            .values("ai_transcription_provider", "ai_summary_provider")
            .first()
        ) or {}
        if override.get("ai_transcription_provider") in TRANSCRIPTION_PROVIDERS:
            cfg.transcription_provider = override["ai_transcription_provider"]
        if override.get("ai_summary_provider") in SUMMARY_PROVIDERS:
            cfg.summary_provider = override["ai_summary_provider"]

    if cfg.transcription_provider not in TRANSCRIPTION_PROVIDERS:
        cfg.transcription_provider = "gemini"
    if cfg.summary_provider not in SUMMARY_PROVIDERS:
        cfg.summary_provider = "gemini"
    return cfg


def current_config() -> AIConfig:
    """config_for() the schema this request or task is running in."""
    from django.db import connection

    return config_for(getattr(connection, "schema_name", None))


# ============================================================
# HTTP helpers
# ============================================================
def _check(response, provider: str):
    """Raise the right error for a failed response; return parsed JSON otherwise."""
    if response.status_code in (401, 403):
        raise ProviderUnavailable(
            f"{PROVIDER_LABELS[provider]} rejected the API key (HTTP {response.status_code}). "
            "Check it in the super admin under System → AI Providers."
        )
    if response.status_code in (429, 502, 503, 504):
        raise ProviderBusy(f"{busy_message(provider)} (HTTP {response.status_code})")
    if response.status_code >= 400:
        body = (response.text or "")[:300]
        if response.status_code in (400, 413, 415, 422):
            # The same request fails the same way: not worth paying to retry.
            raise PermanentProviderError(
                f"{PROVIDER_LABELS[provider]} refused the request (HTTP {response.status_code}): {body}"
            )
        raise ProviderError(f"{PROVIDER_LABELS[provider]} error (HTTP {response.status_code}): {body}")
    try:
        return response.json()
    except ValueError as exc:
        raise ProviderError(f"{PROVIDER_LABELS[provider]} sent a reply that isn't JSON.") from exc


def _request(method, url, provider, **kwargs):
    kwargs.setdefault("timeout", HTTP_TIMEOUT)
    try:
        return requests.request(method, url, **kwargs)
    except requests.RequestException as exc:
        raise ProviderError(f"Could not reach {PROVIDER_LABELS[provider]}: {exc}") from exc


# ============================================================
# Speech-to-text
# ============================================================
# Language codes each service expects, from our CALL_LANGUAGES codes.
_SARVAM_LANG = {
    "hi": "hi-IN", "en": "en-IN", "ta": "ta-IN", "te": "te-IN", "kn": "kn-IN",
    "ml": "ml-IN", "bn": "bn-IN", "mr": "mr-IN", "gu": "gu-IN", "pa": "pa-IN",
    "or": "od-IN", "as": "as-IN", "ur": "ur-IN", "auto": "unknown",
}
# Whisper takes ISO-639-1; it has no Odia, so Odia (and auto) let it detect.
_WHISPER_LANG = {
    "hi": "hi", "en": "en", "ta": "ta", "te": "te", "kn": "kn", "ml": "ml",
    "bn": "bn", "mr": "mr", "gu": "gu", "pa": "pa", "as": "as", "ur": "ur",
}
# Deepgram nova-3: "multi" handles code-switching for Hindi/English and the
# main southern and western languages; Malayalam, Punjabi, Odia, Assamese and
# Urdu need their own code.
_DEEPGRAM_LANG = {
    "hi": "multi", "en": "multi", "auto": "multi",
    "ta": "ta", "te": "te", "kn": "kn", "ml": "ml", "bn": "bn", "mr": "mr",
    "gu": "gu", "pa": "pa", "or": "or", "as": "as", "ur": "ur",
}


def transcribe_audio(cfg: AIConfig, data: bytes, mime: str, language: str) -> tuple[str, str]:
    """
    Speech-to-text with a non-Gemini provider. Returns (text, provider_label).
    Gemini transcription stays in services/transcription.py.
    """
    provider = cfg.transcription_provider
    key = cfg.key(provider)
    if not key:
        raise ProviderUnavailable(cfg.missing_key_message(provider))
    if provider == "groq":
        return _groq_transcribe(key, cfg.groq_transcribe_model, data, mime, language), \
            f"groq:{cfg.groq_transcribe_model}"
    if provider == "deepgram":
        return _deepgram_transcribe(key, cfg.deepgram_model, data, mime, language), \
            f"deepgram:{cfg.deepgram_model}"
    if provider == "sarvam":
        return _sarvam_transcribe(key, cfg.sarvam_model, data, mime, language), \
            f"sarvam:{cfg.sarvam_model}"
    raise ProviderError(f"Unknown speech-to-text provider {provider!r}.")


def _filename(mime: str) -> str:
    ext = {"audio/mp3": "mp3", "audio/mpeg": "mp3", "audio/wav": "wav", "audio/ogg": "ogg",
           "audio/flac": "flac", "audio/aac": "m4a"}.get(mime, "mp3")
    return f"call.{ext}"


def _groq_transcribe(key, model, data, mime, language) -> str:
    form = {"model": model, "response_format": "json", "temperature": "0"}
    if language in _WHISPER_LANG:
        form["language"] = _WHISPER_LANG[language]
    r = _request(
        "POST", "https://api.groq.com/openai/v1/audio/transcriptions", "groq",
        headers={"Authorization": f"Bearer {key}"},
        data=form,
        files={"file": (_filename(mime), data, mime)},
    )
    return (_check(r, "groq").get("text") or "").strip()


def _deepgram_transcribe(key, model, data, mime, language) -> str:
    params = {
        "model": model,
        "language": _DEEPGRAM_LANG.get(language, "multi"),
        "smart_format": "true",
        "punctuate": "true",
        "diarize_model": "latest",
        "utterances": "true",
    }
    r = _request(
        "POST", "https://api.deepgram.com/v1/listen", "deepgram",
        params=params,
        headers={"Authorization": f"Token {key}", "Content-Type": "audio/mpeg" if mime == "audio/mp3" else mime},
        data=data,
    )
    body = _check(r, "deepgram")
    results = body.get("results") or {}
    utterances = results.get("utterances") or []
    if utterances:
        # "Speaker 1: …" turns read far better to the summary step than one
        # run-on paragraph.
        lines = []
        for u in utterances:
            text = (u.get("transcript") or "").strip()
            if text:
                lines.append(f"Speaker {int(u.get('speaker', 0)) + 1}: {text}")
        if lines:
            return "\n".join(lines)
    try:
        return (results["channels"][0]["alternatives"][0].get("transcript") or "").strip()
    except (KeyError, IndexError, TypeError):
        return ""


def _sarvam_transcribe(key, model, data, mime, language) -> str:
    """
    Sarvam's synchronous endpoint takes only 30 seconds of audio, so calls go
    through its batch API: create a job, upload the file to the storage URL it
    hands back, start it, wait for it, then download the result.
    """
    base = "https://api.sarvam.ai/speech-to-text/job/v1"
    headers = {"api-subscription-key": key}
    filename = _filename(mime)

    job = _check(_request("POST", base, "sarvam", headers=headers, json={
        "job_parameters": {
            "model": model,
            "mode": "transcribe",
            "language_code": _SARVAM_LANG.get(language, "unknown"),
        },
    }), "sarvam")
    job_id = job.get("job_id")
    if not job_id:
        raise ProviderError("Sarvam did not return a job id.")

    upload = _check(_request("POST", f"{base}/upload-files", "sarvam", headers=headers,
                             json={"job_id": job_id, "files": [filename]}), "sarvam")
    try:
        upload_url = upload["upload_urls"][filename]["file_url"]
    except (KeyError, TypeError) as exc:
        raise ProviderError("Sarvam did not return an upload URL.") from exc
    put = _request("PUT", upload_url, "sarvam", data=data,
                   headers={"x-ms-blob-type": "BlockBlob",
                            "Content-Type": "audio/mpeg" if mime == "audio/mp3" else mime})
    if put.status_code >= 300:
        raise ProviderError(f"Uploading the recording to Sarvam failed (HTTP {put.status_code}).")

    _check(_request("POST", f"{base}/{job_id}/start", "sarvam", headers=headers), "sarvam")

    deadline = time.monotonic() + SARVAM_JOB_TIMEOUT
    status = {}
    while time.monotonic() < deadline:
        time.sleep(SARVAM_POLL_SECONDS)
        status = _check(_request("GET", f"{base}/{job_id}/status", "sarvam", headers=headers), "sarvam")
        state = (status.get("job_state") or "").lower()
        if state == "completed":
            break
        if state == "failed":
            detail = status.get("error_message") or json.dumps(status.get("job_details") or "")[:300]
            raise PermanentProviderError(f"Sarvam could not transcribe this recording: {detail}")
    else:
        raise ProviderError("Sarvam took too long to transcribe the recording.")

    outputs = []
    for detail in status.get("job_details") or []:
        for out in detail.get("outputs") or []:
            if out.get("file_name"):
                outputs.append(out["file_name"])
    outputs = outputs or ["0.json"]

    dl = _check(_request("POST", f"{base}/download-files", "sarvam", headers=headers,
                         json={"job_id": job_id, "files": outputs}), "sarvam")
    texts = []
    for name in outputs:
        url = ((dl.get("download_urls") or {}).get(name) or {}).get("file_url")
        if not url:
            continue
        got = _request("GET", url, "sarvam")
        if got.status_code >= 300:
            raise ProviderError(f"Downloading Sarvam's transcript failed (HTTP {got.status_code}).")
        try:
            payload = got.json()
        except ValueError:
            continue
        entries = ((payload.get("diarized_transcript") or {}).get("entries")) or []
        if entries:
            texts.append("\n".join(
                f"Speaker {e.get('speaker_id', '?')}: {(e.get('transcript') or '').strip()}"
                for e in entries if (e.get("transcript") or "").strip()
            ))
        else:
            texts.append((payload.get("transcript") or "").strip())
    return "\n".join(t for t in texts if t).strip()


# ============================================================
# Summary (Groq; Gemini stays in services/insights.py)
# ============================================================
def groq_summarise(cfg: AIConfig, system_prompt: str, user_prompt: str, schema_fields: str) -> tuple[dict, int, int]:
    """Ask a Groq chat model for the insight as JSON. Returns (dict, in_tokens, out_tokens)."""
    key = cfg.key("groq")
    if not key:
        raise ProviderUnavailable(cfg.missing_key_message("groq"))
    r = _request(
        "POST", "https://api.groq.com/openai/v1/chat/completions", "groq",
        headers={"Authorization": f"Bearer {key}"},
        json={
            "model": cfg.groq_summary_model,
            "temperature": 0.2,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt + "\n\nReply with one JSON object with exactly "
                                                          "these keys: " + schema_fields + "."},
            ],
        },
    )
    body = _check(r, "groq")
    try:
        content = body["choices"][0]["message"]["content"]
        data = json.loads(content)
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        raise ProviderError("Groq did not return a JSON summary.") from exc
    usage = body.get("usage") or {}
    return data, int(usage.get("prompt_tokens") or 0), int(usage.get("completion_tokens") or 0)
