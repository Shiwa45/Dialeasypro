"""
TeleCRM Backend — apps/communications/whatsapp_ready.py

Two questions every WhatsApp send has to answer before it goes out:

1. Is WhatsApp actually connected?
   With no active WhatsApp account the provider factory hands back the Mock
   provider, which logs and returns a fake id. Bulk campaigns used to treat
   that as success — a whole audience marked "sent", Delivered 0, and not one
   message on a phone. Sends now refuse up front, and the send tasks mark
   recipients FAILED rather than SENT if they ever reach the mock.

2. What goes in {{1}}, {{2}}…?
   Templates carry a `variable_mapping` ({"1": "name", "2": "city"}), but no
   screen ever set it, so every message went out with the literal "{{1}}".
   The mapping is now edited in the web app, validated here, and a template
   whose placeholders aren't all mapped cannot be used for a campaign.
"""
import re

from django.conf import settings

PLACEHOLDER_RE = re.compile(r"\{\{\s*(\d+)\s*\}\}")

NOT_CONNECTED = {
    "error": "whatsapp_not_connected",
    "message": (
        "WhatsApp isn't connected. Connect it in Settings → WhatsApp and send "
        "a test message, then try again."
    ),
}
NOT_CONNECTED_REASON = "WhatsApp is not connected — nothing was sent."

# Lead fields a template variable can be filled from. "custom:<key>" is also
# accepted for any custom field, and "text:<words>" for fixed text that is the
# same for every lead (a company name, an offer, a link).
LEAD_VARIABLE_FIELDS = {
    "name": "Lead name",
    "first_name": "First name",
    "phone": "Phone",
    "email": "Email",
    "city": "City",
    "state": "State",
    "requirement": "Requirement",
    "budget": "Budget",
    "deal_value": "Deal value",
    "campaign_name": "Campaign name",
    "agent_name": "Assigned agent's name",
    "agent_phone": "Assigned agent's phone",
}


def whatsapp_connected(account=None) -> bool:
    """This account is live — or, with none named, any account is."""
    from apps.communications.models import WhatsAppConfig

    if account is not None:
        return bool(account.is_active)
    return WhatsAppConfig.objects.filter(is_active=True).exists()


def mock_allowed() -> bool:
    """Only tests and local development may 'send' through the mock."""
    return bool(getattr(settings, "WHATSAPP_ALLOW_MOCK", False))


def placeholder_numbers(text: str) -> list[int]:
    return sorted({int(n) for n in PLACEHOLDER_RE.findall(text or "")})


TEXT_PREFIX = "text:"
#: Longest fixed text a variable may hold (Meta caps a body parameter well above this).
TEXT_MAX = 500


def is_valid_field(field: str) -> bool:
    if field in LEAD_VARIABLE_FIELDS:
        return True
    if field.startswith(TEXT_PREFIX):
        return bool(field[len(TEXT_PREFIX):].strip())
    return field.startswith("custom:") and len(field) > len("custom:")


def unmapped_placeholders(template) -> list[int]:
    mapping = template.variable_mapping or {}
    return [
        n for n in placeholder_numbers(template.body_text)
        if not is_valid_field(str(mapping.get(str(n), "") or ""))
    ]


def lead_value(lead, field: str) -> str:
    """The text a variable mapped to `field` becomes for this lead."""
    if not field:
        return ""
    if field.startswith(TEXT_PREFIX):
        return field[len(TEXT_PREFIX):].strip()
    if field == "first_name":
        return (lead.name or "").strip().split(" ")[0] if lead.name else ""
    if field in ("agent_name", "agent_phone"):
        agent = getattr(lead, "assigned_to", None)
        if agent is None:
            return ""
        return (agent.name if field == "agent_name" else agent.phone) or ""
    if field.startswith("custom:"):
        key = field.split(":", 1)[1]
        value = (
            lead.custom_field_values.filter(field__field_key=key)
            .values_list("value", flat=True).first()
        )
        return value or ""
    value = getattr(lead, field, "")
    if value is None:
        return ""
    # 150000.00 → 150000, 1500.50 stays.
    if hasattr(value, "quantize"):
        value = value.normalize() if value == value.to_integral() else value
        return f"{value:f}"
    return str(value)


def template_values(template, lead) -> list[str]:
    """Ordered values for {{1}}..{{N}} — N is the highest placeholder used."""
    numbers = placeholder_numbers(template.body_text)
    if not numbers:
        return []
    mapping = template.variable_mapping or {}
    return [lead_value(lead, str(mapping.get(str(i), "") or "")) for i in range(1, max(numbers) + 1)]


# ============================================================
# Values as Meta will accept them (bulk campaigns)
# ============================================================
#
# Meta refuses a template message, per recipient, when a body parameter is
# empty ("Parameter text cannot be empty") or holds a new line, a tab or more
# than four spaces in a row (#132018). A lead with no city, or a requirement
# typed over two lines, made that lead's message fail with Meta's code and
# nothing in the CRM said which field was the problem.

PARAM_MAX = 1000


class MissingValue(Exception):
    """A {{N}} has nothing to send for this lead. The message says what to do."""


def field_label(field: str) -> str:
    if field.startswith("custom:"):
        return f'custom field "{field[7:]}"'
    if field.startswith(TEXT_PREFIX):
        return "fixed text"
    return LEAD_VARIABLE_FIELDS.get(field, field).lower()


def clean_param(value) -> str:
    """One line, no tabs, at most three spaces in a row, trimmed."""
    text = re.sub(r"[\r\n\t]+", " ", str(value or ""))
    text = re.sub(r" {4,}", "   ", text).strip()
    return text[:PARAM_MAX]


def clean_fallbacks(raw) -> dict:
    """{"2": "your city"} with blanks dropped; keys are placeholder numbers."""
    out = {}
    for key, value in (raw or {}).items() if isinstance(raw, dict) else []:
        key = str(key).strip()
        value = clean_param(value)
        if key.isdigit() and value:
            out[key] = value[:200]
    return out


def send_values(template, lead, fallbacks=None) -> list[str]:
    """
    The values for {{1}}..{{N}} exactly as they will be sent: the lead's
    mapped field, cleaned, else the campaign's "if empty" text. Raises
    MissingValue when a used placeholder would still be empty.
    """
    numbers = placeholder_numbers(template.body_text)
    if not numbers:
        return []
    mapping = template.variable_mapping or {}
    fallbacks = fallbacks or {}
    used = set(numbers)
    values = []
    for i in range(1, max(numbers) + 1):
        field = str(mapping.get(str(i), "") or "")
        value = clean_param(lead_value(lead, field)) or clean_param(fallbacks.get(str(i), ""))
        if not value and i in used:
            raise MissingValue(
                f"No {field_label(field) if field else 'value'} on this lead for {{{{{i}}}}}. "
                "Fill it on the lead, or give the campaign an \"if empty\" value for it."
            )
        values.append(value)
    return values


def template_send_problem(template) -> str:
    """
    What a bulk campaign can't fill in this template, as a sentence — or "".
    Bulk sends fill body variables only; Meta rejects every message of a
    template that also needs a header file, a header value or a button value.
    """
    if template.header_type in ("image", "video", "document") and not template.header_media_url:
        return (f'"{template.name}" has a {template.header_type} header but no file is saved for it. '
                "Add the file under Communications → Templates → Edit, then launch.")
    if template.header_type == "text" and "{{" in (template.header_text or ""):
        return (f'"{template.name}" has a variable in its header, which bulk campaigns can\'t fill yet. '
                "Use a template with a plain header.")
    for button in template.buttons or []:
        kind = str((button or {}).get("type") or "").upper()
        if (kind == "URL" and "{{" in str(button.get("url") or "")) or kind in ("COPY_CODE", "OTP"):
            return (f'"{template.name}" has a button that needs a value per message '
                    "(a link ending in a variable, or a code), which bulk campaigns can't fill yet. "
                    "Use a template with a fixed link.")
    return ""
