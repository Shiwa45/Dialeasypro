"""
TeleCRM Backend — apps/ai/services/transcription.py

Speech-to-text for call recordings, via Gemini's native audio input.

Indian sales calls are code-switched Hindi/English, so we ask for the spoken
words transliterated as heard rather than translated into English — translating
at this stage would destroy the phrasing the insights step needs to read tone
and objections.
"""
import logging

from apps.ai.constants import DEFAULT_CALL_LANGUAGE, MAX_RECORDING_SECONDS, call_language_name
from apps.ai.services import audio
from apps.ai.services.providers import PermanentProviderError
from apps.ai.services.gemini import (
    INLINE_AUDIO_LIMIT,
    GeminiError,
    GeminiUnavailable,
    generation_config,
    get_client,
    raise_if_blocked,
    transcribe_model_name,
)

logger = logging.getLogger(__name__)

_PROMPT_TEMPLATE = """\
Transcribe this recording of a sales phone call between an agent and a lead.

- {language_rule}
- Write exactly what is said. Do not translate.
- Label each turn `Agent:` or `Lead:` when you can tell them apart. Use \
`Speaker 1:` / `Speaker 2:` when you cannot.
- Do not summarise, comment, or add anything that was not said.
- If the audio contains no intelligible speech, reply with exactly: NO_SPEECH
"""


def prompt(language: str = DEFAULT_CALL_LANGUAGE) -> str:
    """
    The transcription instructions for a workspace's call language.

    The old prompt only spoke of Hindi and English, so a Tamil or Telugu call
    was heard as garbled Hindi or as no speech at all and could never be
    summarised. Hindi keeps its old rule (Hindi transliterated into Latin
    script, which reads well next to the English the agents mix in); every
    other language is written in its own script.
    """
    name = call_language_name(language)
    if not name:
        rule = ("The call may be in any Indian language (Hindi, Tamil, Telugu, Kannada, "
                "Malayalam, Bengali, Marathi, Gujarati, Punjabi, Odia, …), often mixed "
                "with English. Work out which is spoken and write each language in its "
                "own script; keep English words in English.")
    elif name == "Hindi":
        rule = ("The call is usually in Hindi mixed with English. Transliterate the Hindi "
                "into Latin script as spoken.")
    elif name == "English":
        rule = ("The call is usually in English, sometimes mixed with an Indian language. "
                "Write any Indian-language words in Latin script as spoken.")
    else:
        rule = (f"The call is usually in {name}, often mixed with English (and sometimes "
                f"Hindi). Write the {name} in {name} script exactly as spoken; keep English "
                "words in English.")
    return _PROMPT_TEMPLATE.format(language_rule=rule)


# Kept for anything that imported it: the default (Hindi) prompt.
PROMPT = prompt()

# Re-exported so callers can keep catching the same names.
TranscriptionError = GeminiError
TranscriptionUnavailable = GeminiUnavailable


class NoSpeech(GeminiError):
    """The recording holds no intelligible speech. Retrying won't change that."""


# Failures that are about the recording itself, not about Gemini being busy:
# retrying only burns audio tokens.
PERMANENT_ERRORS = (NoSpeech, audio.AudioError, PermanentProviderError)

__all__ = [
    "NoSpeech",
    "PERMANENT_ERRORS",
    "TranscriptionError",
    "TranscriptionUnavailable",
    "is_enabled",
    "transcribe",
]


def _audio_part(client, data: bytes, mime: str):
    """
    Inline the audio when it's small, upload it when it isn't.

    Gemini caps a whole request at 20 MB, so anything near that has to go
    through the file API and be referenced by handle.
    """
    from google.genai import types

    if len(data) <= INLINE_AUDIO_LIMIT:
        return types.Part.from_bytes(data=data, mime_type=mime), None

    import io

    uploaded = client.files.upload(
        file=io.BytesIO(data),
        config=types.UploadFileConfig(mime_type=mime),
    )
    return uploaded, uploaded


def is_enabled() -> bool:
    """Whether this tenant's speech-to-text provider has a key."""
    from apps.ai.services.providers import current_config

    return current_config().transcription_ready


def transcribe(recording, language: str = DEFAULT_CALL_LANGUAGE, config=None) -> dict:
    """
    Transcribe one `calls.CallRecording`.

    Returns {"text": str, "language": str, "provider": str}.
    Raises TranscriptionUnavailable when unconfigured, NoSpeech / AudioError
    for a recording that can't be transcribed, ProviderBusy when every
    provider with a key is overloaded, TranscriptionError otherwise.

    When the chosen provider is busy ("503 — high demand"), the recording is
    tried on every other provider that has a key before giving up.
    """
    from apps.ai.services import providers

    cfg = config or providers.current_config()
    if not cfg.transcription_ready:
        raise GeminiUnavailable(cfg.missing_key_message(cfg.transcription_provider))

    chain = providers.fallback_chain(cfg, "transcription")
    last_busy = None
    for index, provider in enumerate(chain):
        try:
            return _transcribe_once(recording, language,
                                    providers.with_provider(cfg, "transcription", provider))
        except GeminiUnavailable:
            if index == 0:
                raise
            continue  # a fallback whose key was rejected: skip it
        except Exception as exc:  # noqa: BLE001 — sorted below
            if not providers.is_busy(exc):
                raise
            logger.warning("[ai] %s busy for transcription: %s", provider, exc)
            last_busy = provider
    raise providers.ProviderBusy(providers.busy_message(last_busy or cfg.transcription_provider))


def _transcribe_once(recording, language: str, cfg) -> dict:
    """One attempt with cfg.transcription_provider."""
    from apps.ai.services import providers

    if recording.duration_seconds and recording.duration_seconds > MAX_RECORDING_SECONDS:
        raise audio.AudioError(
            f"Recording is {recording.duration_seconds}s; refusing to transcribe "
            f"anything over {MAX_RECORDING_SECONDS}s."
        )

    # Converted to MP3 first when the phone wrote a format Gemini can't read
    # (.amr, .3gp, .m4a) — see services/audio.py.
    data, mime = audio.prepare(recording)

    if cfg.transcription_provider != "gemini":
        text, provider_label = providers.transcribe_audio(cfg, data, mime, language)
        text = (text or "").strip()
        if not text or text.strip(" .`'\"").upper() == "NO_SPEECH":
            raise NoSpeech("The recording contains no intelligible speech.")
        return {"text": text, "language": language, "provider": provider_label[:60]}

    client = get_client(cfg.key("gemini"))
    part, uploaded = _audio_part(client, data, mime)

    model = transcribe_model_name(cfg.gemini_transcribe_model, cfg.gemini_model)
    try:
        try:
            response = client.models.generate_content(
                model=model, contents=[part, prompt(language)], config=generation_config(model),
            )
        except GeminiError:
            raise
        except Exception as exc:  # SDK / transport errors — retryable
            raise GeminiError(f"Gemini request failed: {exc}") from exc
        raise_if_blocked(response)
        text = (response.text or "").strip()
    finally:
        # The file API bills storage; don't leave call audio sitting in it.
        if uploaded is not None:
            try:
                client.files.delete(name=uploaded.name)
            except Exception as exc:  # noqa: BLE001 — cleanup must not mask the real error
                logger.warning("Could not delete uploaded audio %s: %s", uploaded.name, exc)

    if not text or text.strip(" .`'\"").upper() == "NO_SPEECH":
        raise NoSpeech("The recording contains no intelligible speech.")

    return {"text": text, "language": language, "provider": model[:60]}
