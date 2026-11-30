"""
TeleCRM Backend — apps/ai/constants.py
"""


class Sentiment:
    POSITIVE = "positive"
    NEUTRAL = "neutral"
    NEGATIVE = "negative"

    CHOICES = [(POSITIVE, "Positive"), (NEUTRAL, "Neutral"), (NEGATIVE, "Negative")]
    ALL = [POSITIVE, NEUTRAL, NEGATIVE]


class InsightStatus:
    PENDING = "pending"
    PROCESSING = "processing"
    DONE = "done"
    FAILED = "failed"
    SKIPPED = "skipped"  # nothing to analyse (empty transcript, too short)

    CHOICES = [
        (PENDING, "Pending"), (PROCESSING, "Processing"), (DONE, "Done"),
        (FAILED, "Failed"), (SKIPPED, "Skipped"),
    ]


class TranscriptStatus:
    """Mirrors the choices already declared on calls.CallRecording."""

    PENDING = "pending"
    PROCESSING = "processing"
    DONE = "done"
    FAILED = "failed"


# A sales call transcript that is shorter than this carries no signal — a
# ring-out, a wrong number, or a two-word "not interested". Don't pay for it.
MIN_TRANSCRIPT_CHARS = 120

# Gemini's context window is far larger, but a single call transcript should
# never come close. Anything past this is a runaway transcription, not a call.
MAX_TRANSCRIPT_CHARS = 200_000

# Recordings longer than this are almost certainly not a single sales call.
MAX_RECORDING_SECONDS = 60 * 60


# ------------------------------------------------------------
# Call language
# ------------------------------------------------------------
# The language agents and leads speak on this workspace's calls, chosen in
# Settings → AI Call Summary (Tenant.ai_call_language). It tells the AI what
# to listen for: a Tamil call transcribed by a model told to expect Hindi
# comes back empty or garbled, and then cannot be summarised. Summaries are
# always written in English.
#   code → (label shown in the CRM, how the prompt names it)
CALL_LANGUAGES = {
    "hi": ("Hindi", "Hindi"),
    "auto": ("Mixed / detect automatically", ""),
    "en": ("English", "English"),
    "ta": ("Tamil", "Tamil"),
    "te": ("Telugu", "Telugu"),
    "kn": ("Kannada", "Kannada"),
    "ml": ("Malayalam", "Malayalam"),
    "bn": ("Bengali", "Bengali"),
    "mr": ("Marathi", "Marathi"),
    "gu": ("Gujarati", "Gujarati"),
    "pa": ("Punjabi", "Punjabi"),
    "or": ("Odia", "Odia"),
    "as": ("Assamese", "Assamese"),
    "ur": ("Urdu", "Urdu"),
}
DEFAULT_CALL_LANGUAGE = "hi"
CALL_LANGUAGE_CHOICES = [(code, label) for code, (label, _) in CALL_LANGUAGES.items()]


def call_language_name(code: str) -> str:
    """The language's name for the prompt; '' for auto-detect. Unknown → default."""
    return CALL_LANGUAGES.get(code, CALL_LANGUAGES[DEFAULT_CALL_LANGUAGE])[1]
