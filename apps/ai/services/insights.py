"""
TeleCRM Backend — apps/ai/services/insights.py

Turns a call transcript into structured coaching output using Gemini.

The model never picks a free-text disposition: it must choose from the
tenant's own active CallDisposition slugs, and we re-validate its choice
against that set before saving. A hallucinated disposition would otherwise
flow straight into the follow-up automation that `auto_followup_hours` drives.
"""
import logging

from pydantic import BaseModel, Field

from apps.ai.constants import (
    DEFAULT_CALL_LANGUAGE,
    MAX_TRANSCRIPT_CHARS,
    MIN_TRANSCRIPT_CHARS,
    Sentiment,
    call_language_name,
)
from apps.ai.services.gemini import (
    GeminiError,
    GeminiUnavailable,
    generation_config,
    get_client,
    model_name,
    raise_if_blocked,
    token_counts,
)

logger = logging.getLogger(__name__)

# At most this many key points / objections are kept.
MAX_LIST_ITEMS = 3

SYSTEM_PROMPT_TEMPLATE = """\
You are a sales-call analyst for an Indian telecalling CRM. You read a \
transcript of one call between an agent and a lead and return a structured \
assessment of it.

{language_note} The transcript is \
machine-generated and will contain speech-recognition errors, dropped words, \
and unreliable speaker attribution — read past them rather than quoting them.

Rules:
- Be brief. Managers read these between calls. `summary` is one or two short sentences (at most 40 words); a call under two minutes gets one sentence. `key_points` and `objections` have at most three items each, a few words per item. `next_action` is one sentence. `coaching_notes` is at most two short sentences. Never repeat the same fact in two fields.
- `sentiment` describes the *lead's* disposition towards the offer. An agent \
who is upbeat while the lead stonewalls is a negative call.
- `key_points` are facts that would change how the next call goes: budget, \
timeline, decision-maker, competitor, specific requirement. Not pleasantries.
- `objections` are the lead's stated reasons for not buying. Empty list if the \
lead raised none.
- `next_action` is one concrete instruction for the agent, in the imperative.
- `coaching_notes` is candid feedback for the agent, addressed to them. Say \
what to do differently, not what they did well.
- Write in plain English regardless of the language spoken on the call.
- If the transcript is too garbled or too short to support a conclusion, say \
so in `summary` and leave the other fields empty rather than inventing content.
"""


def system_prompt(language: str = DEFAULT_CALL_LANGUAGE) -> str:
    """The analyst's instructions, naming the language the calls are in."""
    name = call_language_name(language)
    if not name:
        note = "Calls may be in any Indian language, often mixed with English."
    elif name == "English":
        note = "Calls are usually in English, sometimes mixed with an Indian language."
    else:
        note = f"Calls are usually in {name}, often mixed with English."
    return SYSTEM_PROMPT_TEMPLATE.format(language_note=note)


# Kept for anything that imported it: the default (Hindi) prompt.
SYSTEM_PROMPT = system_prompt()


class InsightSchema(BaseModel):
    """The shape Gemini must return. Mirrors ai.CallInsight."""

    summary: str = Field(description="One or two short sentences (max 40 words) on what was discussed and agreed.")
    sentiment: str = Field(description="Exactly one of: positive, neutral, negative.")
    sentiment_score: float = Field(description="-1.0 for hostile, 0.0 for neutral, 1.0 for enthusiastic.")
    key_points: list[str] = Field(description="At most three short facts worth carrying into the next call.")
    objections: list[str] = Field(description="At most three of the lead's stated reasons for not buying.")
    next_action: str = Field(description="One concrete instruction for the agent, imperative mood.")
    suggested_disposition: str = Field(description="Exactly one slug from the allowed list, or empty string.")
    coaching_notes: str = Field(description="At most two short sentences of candid feedback addressed to the agent.")


class InsightError(GeminiError):
    """Analysis failed; the call should be marked failed and retried later."""


class InsightUnavailable(GeminiUnavailable):
    """No Gemini API key configured — not the tenant's fault."""


class InsightRequestFailed(InsightError):
    """Gemini could not be reached or answered with nothing usable. Worth retrying."""


class TranscriptTooShort(InsightError):
    """Nothing to analyse. Mark skipped, never retry."""


def _user_prompt(transcript: str, *, disposition_slugs: list[str], meta: dict) -> str:
    allowed = ", ".join(disposition_slugs) if disposition_slugs else "(none configured)"
    return "\n".join([
        "<call_metadata>",
        f"direction: {meta.get('direction', 'unknown')}",
        f"duration_seconds: {meta.get('duration_seconds', 0)}",
        f"lead_name: {meta.get('lead_name') or 'unknown'}",
        "</call_metadata>",
        "",
        "<allowed_dispositions>",
        allowed,
        "</allowed_dispositions>",
        "",
        "<transcript>",
        transcript,
        "</transcript>",
        "",
        "Analyse this call. `suggested_disposition` must be exactly one slug "
        "from <allowed_dispositions>, or an empty string if none fits.",
    ])


def analyse(transcript: str, *, disposition_slugs: list[str], meta: dict,
            language: str = DEFAULT_CALL_LANGUAGE, config=None) -> dict:
    """
    Summarise one transcript with the tenant's summary provider.

    When that provider is busy ("503 — high demand"), the transcript is tried
    on the other provider if it has a key. Raises providers.ProviderBusy when
    every one is busy.
    """
    from apps.ai.services import providers

    cfg = config or providers.current_config()
    chain = providers.fallback_chain(cfg, "summary")
    last_busy = None
    for index, provider in enumerate(chain):
        try:
            return _analyse_once(transcript, disposition_slugs=disposition_slugs, meta=meta,
                                 language=language,
                                 config=providers.with_provider(cfg, "summary", provider))
        except InsightUnavailable:
            if index == 0:
                raise
            continue
        except Exception as exc:  # noqa: BLE001 — sorted below
            if isinstance(exc, TranscriptTooShort) or not providers.is_busy(exc):
                raise
            logger.warning("[ai] %s busy for summary: %s", provider, exc)
            last_busy = provider
    raise providers.ProviderBusy(providers.busy_message(last_busy or cfg.summary_provider))


def _analyse_once(transcript: str, *, disposition_slugs: list[str], meta: dict,
                  language: str = DEFAULT_CALL_LANGUAGE, config=None) -> dict:
    """
    Run one transcript through Gemini.

    Returns a dict of InsightSchema fields plus `model`, `input_tokens` and
    `output_tokens`. `suggested_disposition` is guaranteed to be either the
    empty string or a member of `disposition_slugs`.
    """
    transcript = (transcript or "").strip()
    if len(transcript) < MIN_TRANSCRIPT_CHARS:
        raise TranscriptTooShort(
            f"Transcript is {len(transcript)} chars; need at least {MIN_TRANSCRIPT_CHARS}."
        )
    if len(transcript) > MAX_TRANSCRIPT_CHARS:
        # Truncating a transcript loses the close of the call, which is where
        # the commitment lives. Refuse rather than analyse the wrong half.
        raise InsightError(
            f"Transcript is {len(transcript)} chars, over the "
            f"{MAX_TRANSCRIPT_CHARS} limit. Likely a stuck transcription run."
        )

    from apps.ai.services import providers

    cfg = config or providers.current_config()
    if not cfg.summary_ready:
        raise InsightUnavailable(cfg.missing_key_message(cfg.summary_provider))

    if cfg.summary_provider == "groq":
        return _analyse_with_groq(cfg, transcript, disposition_slugs=disposition_slugs,
                                  meta=meta, language=language)

    client = get_client(cfg.key("gemini"))
    model = model_name(cfg.gemini_model)
    try:
        response = client.models.generate_content(
            model=model,
            contents=_user_prompt(transcript, disposition_slugs=disposition_slugs, meta=meta),
            config=generation_config(
                model,
                system_instruction=system_prompt(language),
                response_mime_type="application/json",
                response_schema=InsightSchema,
                # Older models only: Gemini 3 wants its default temperature.
                temperature=0.2,
            ),
        )
        raise_if_blocked(response)
        parsed = response.parsed
    except (InsightError, GeminiUnavailable):
        raise
    except GeminiError:
        raise
    except Exception as exc:  # SDK/transport errors
        raise InsightRequestFailed(f"Gemini request failed: {exc}") from exc

    if parsed is None:
        raise InsightRequestFailed("Gemini returned no structured output.")

    input_tokens, output_tokens = token_counts(response)
    return _clean(parsed, disposition_slugs, model, input_tokens, output_tokens)


def _clean(parsed: "InsightSchema", disposition_slugs: list[str], model: str,
           input_tokens: int, output_tokens: int) -> dict:
    """Validate the model's answer into what CallInsight stores."""
    sentiment = (parsed.sentiment or "").strip().lower()
    if sentiment not in Sentiment.ALL:
        sentiment = Sentiment.NEUTRAL

    disposition = (parsed.suggested_disposition or "").strip()
    if disposition not in disposition_slugs:
        # The model invented a slug. Drop it — a wrong disposition would fire
        # the wrong follow-up automation.
        if disposition:
            logger.warning("Model suggested unknown disposition %r; discarding.", disposition)
        disposition = ""

    try:
        score = float(parsed.sentiment_score)
    except (TypeError, ValueError):
        score = 0.0

    return {
        "summary": (parsed.summary or "").strip(),
        "sentiment": sentiment,
        "sentiment_score": max(-1.0, min(1.0, score)),
        # Kept short whatever the model sent (see the prompt's "Be brief").
        "key_points": [str(p).strip() for p in parsed.key_points if str(p).strip()][:MAX_LIST_ITEMS],
        "objections": [str(o).strip() for o in parsed.objections if str(o).strip()][:MAX_LIST_ITEMS],
        "next_action": (parsed.next_action or "").strip(),
        "suggested_disposition": disposition,
        "coaching_notes": (parsed.coaching_notes or "").strip(),
        "model": model,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
    }


def _analyse_with_groq(cfg, transcript: str, *, disposition_slugs: list[str], meta: dict,
                       language: str) -> dict:
    """The same analysis on a Groq chat model, asked for JSON."""
    from apps.ai.services import providers

    fields = ", ".join(
        f"{name} ({f.description})" for name, f in InsightSchema.model_fields.items()
    )
    try:
        data, in_tok, out_tok = providers.groq_summarise(
            cfg,
            system_prompt(language),
            _user_prompt(transcript, disposition_slugs=disposition_slugs, meta=meta),
            fields,
        )
    except providers.ProviderUnavailable as exc:
        raise InsightUnavailable(str(exc)) from exc
    except providers.PermanentProviderError as exc:
        raise InsightError(str(exc)) from exc
    except GeminiError as exc:
        raise InsightRequestFailed(str(exc)) from exc

    # Models sometimes leave a key out or send a list as a string; fill the
    # gaps rather than failing a paid request over formatting.
    defaults = {"summary": "", "sentiment": "neutral", "sentiment_score": 0.0, "key_points": [],
                "objections": [], "next_action": "", "suggested_disposition": "",
                "coaching_notes": ""}
    merged = {**defaults, **{k: v for k, v in (data or {}).items() if k in defaults and v is not None}}
    for list_key in ("key_points", "objections"):
        if isinstance(merged[list_key], str):
            merged[list_key] = [merged[list_key]] if merged[list_key].strip() else []
    try:
        parsed = InsightSchema.model_validate(merged)
    except Exception as exc:  # noqa: BLE001 — pydantic ValidationError
        raise InsightRequestFailed(f"Groq's summary was not in the expected shape: {exc}") from exc
    if not parsed.summary.strip():
        raise InsightRequestFailed("Groq returned an empty summary.")
    return _clean(parsed, disposition_slugs, f"groq:{cfg.groq_summary_model}", in_tok, out_tok)
