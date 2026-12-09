"""
TeleCRM Backend — apps/communications/meta_errors.py

Meta's refusals, in words an agent can act on.

A failed send used to keep only the raw response ("MetaCloudProvider HTTP 400:
{...(#132001) Template name does not exist in the translation...}"), and for a
single message from the CRM not even that reached the screen. The code in
Meta's answer says what is wrong; this turns it into the next step.
"""
import re

_CODE_RE = re.compile(r'"code"\s*:\s*(\d+)')
_MSG_RE = re.compile(r'"(?:error_user_msg|message)"\s*:\s*"((?:[^"\\]|\\.)*)"')

#: Meta error code → what it means for the person sending.
HINTS = {
    131042: "WhatsApp has no valid payment method for this number. Add one in Meta Business "
            "Settings → WhatsApp accounts → Payment settings (templates are paid messages).",
    132001: "Meta doesn't have this template in this language. Re-sync templates in "
            "Communications → Templates, or check the template's language and that Meta approved it.",
    132000: "The number of values doesn't match the template's variables. Fill in every {{N}} "
            "(and the header/button values if the template has them).",
    132012: "A value has the wrong format — usually a template with an image/video/document header "
            "but no file saved for it. Add the file under Communications → Templates.",
    132015: "Meta paused this template because of low quality. Use another template or edit it.",
    132016: "Meta disabled this template. Use another template.",
    132007: "The template breaks Meta's policy for its content. Use another template.",
    131047: "More than 24 hours have passed since the customer last wrote, so only a template "
            "message can be sent.",
    131026: "WhatsApp couldn't deliver to this number — it may not be on WhatsApp, or uses an old "
            "app version.",
    131030: "This number isn't in the test number's allowed list. Add it in Meta (API setup → To), "
            "or send from a real business number.",
    131049: "Meta didn't deliver this marketing message, to keep the customer's experience "
            "healthy (per-user marketing limit). Try again later or send a utility template.",
    130472: "Meta held back this marketing message for this customer (an experiment Meta runs). "
            "Nothing to fix on your side.",
    131056: "Too many messages to this customer in a short time. Wait a minute and try again.",
    131048: "Meta is limiting this number because many messages were blocked or reported as spam.",
    131031: "Meta has locked or restricted this WhatsApp account. Check WhatsApp Manager for the reason.",
    133010: "This phone number isn't registered on the WhatsApp Cloud API yet.",
    190: "The access token has expired or was revoked. Save a new token in Settings → WhatsApp.",
    10: "The access token isn't allowed to use this number. Give the system user access to the "
        "WhatsApp account and generate a new token.",
    100: "Meta rejected a value in the request.",
}


def meta_error_code(text: str) -> int | None:
    m = _CODE_RE.search(text or "")
    return int(m.group(1)) if m else None


def explain(error_text: str) -> str:
    """A sentence for the agent: the hint for Meta's code, with Meta's own words."""
    text = str(error_text or "")
    code = meta_error_code(text)
    meta_msg = ""
    if m := _MSG_RE.search(text):
        meta_msg = m.group(1).encode().decode("unicode_escape", errors="ignore").strip()
    hint = HINTS.get(code) if code is not None else None
    if hint and meta_msg:
        return f"{hint} (Meta: {meta_msg}, code {code})"
    if hint:
        return hint
    if meta_msg:
        return f"WhatsApp refused the message: {meta_msg}" + (f" (code {code})" if code else "")
    return text or "WhatsApp refused the message."
