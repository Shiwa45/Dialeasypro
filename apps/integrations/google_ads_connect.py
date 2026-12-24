"""
TeleCRM Backend — apps/integrations/google_ads_connect.py

Google Ads lead forms through "Connect with Google".

The older way still works: the admin pastes our webhook URL and a key into
every lead form in Google Ads. Few do it for every form, and a form made later
silently sends nowhere. Now the platform owns one Google Cloud OAuth client
(settings.GOOGLE_ADS_CLIENT_ID / _SECRET) with the Google Ads API enabled:

1. The admin clicks "Connect with Google". A popup runs Google's consent
   screen (scope `adwords`, offline access) and comes back to the platform's
   one redirect URI; the signed `state` names the tenant and the admin.
2. The code is exchanged for a refresh token, kept encrypted. The Google Ads
   accounts the person can reach are listed (manager accounts are opened up
   one level to their client accounts).
3. The admin connects an account: its lead form assets are listed, and each
   form chooses whether it takes leads, the CRM campaign and who gets them.
4. Every 5 minutes (`poll_tenant`) the CRM asks Google for lead form
   submissions since the last check (`lead_form_submission_data`, kept by
   Google for 60 days) and files them like any other Google Ads lead. A lead
   already in the CRM — from an earlier poll, or the webhook — is skipped or
   merged by phone.

Access level (Explorer / Basic) belongs to the Cloud project that owns the
OAuth client; the developer token is no longer needed. When one is configured
it is still sent (Google ignores it).
"""
import logging
import secrets as pysecrets
from datetime import timedelta
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import requests
from django.conf import settings
from django.core import signing
from django.core.cache import cache
from django.db import connection as db_connection
from django.db.models import F
from django.utils import timezone

logger = logging.getLogger(__name__)

STATE_SALT = "google-ads-oauth"
STATE_MAX_AGE = 15 * 60
ADWORDS_SCOPE = "https://www.googleapis.com/auth/adwords"
SCOPES = f"openid email profile {ADWORDS_SCOPE}"
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
MAX_LOOKBACK = timedelta(days=60)   # Google keeps submissions this long
POLL_OVERLAP = timedelta(minutes=30)
MAX_ACCOUNTS = 200

FORMS_QUERY = (
    "SELECT asset.id, asset.name, asset.lead_form_asset.headline, "
    "asset.lead_form_asset.business_name, asset.lead_form_asset.fields, "
    "asset.lead_form_asset.custom_question_fields "
    "FROM asset WHERE asset.type = 'LEAD_FORM'"
)


class GoogleAdsError(Exception):
    """A Google API failure, with a message fit to show an admin."""

    def __init__(self, message: str, code=None):
        super().__init__(message)
        self.message = message
        self.code = code


# ============================================================
# Settings and URLs
# ============================================================

def is_configured() -> bool:
    return bool(settings.GOOGLE_ADS_CLIENT_ID and settings.GOOGLE_ADS_CLIENT_SECRET)


def redirect_uri() -> str:
    from apps.core.utils import public_api_base_url

    return (settings.GOOGLE_ADS_OAUTH_REDIRECT_URI
            or f"{public_api_base_url()}/api/v1/public/google/oauth/callback/")


def api_url(path: str) -> str:
    version = getattr(settings, "GOOGLE_ADS_API_VERSION", "v25")
    return f"https://googleads.googleapis.com/{version}/{path.lstrip('/')}"


def digits(customer_id) -> str:
    return "".join(ch for ch in str(customer_id or "") if ch.isdigit())


# ============================================================
# 1. Sign-in
# ============================================================

def make_state(schema_name: str, agent_id: int) -> str:
    return signing.dumps(
        {"s": schema_name, "a": agent_id, "n": pysecrets.token_urlsafe(6)}, salt=STATE_SALT,
    )


def read_state(state: str) -> dict:
    try:
        return signing.loads(state or "", salt=STATE_SALT, max_age=STATE_MAX_AGE)
    except signing.SignatureExpired as exc:
        raise GoogleAdsError("The Google sign-in took too long. Please try again.") from exc
    except signing.BadSignature as exc:
        raise GoogleAdsError("This sign-in link is not valid. Please start again from the CRM.") from exc


def login_url(schema_name: str, agent_id: int) -> str:
    params = {
        "client_id": settings.GOOGLE_ADS_CLIENT_ID,
        "redirect_uri": redirect_uri(),
        "response_type": "code",
        "scope": SCOPES,
        # A refresh token is given only with offline access, and only on a
        # consent screen — so always show it.
        "access_type": "offline",
        "prompt": "consent",
        "include_granted_scopes": "true",
        "state": make_state(schema_name, agent_id),
    }
    return f"{AUTH_URL}?{urlencode(params)}"


def _token_request(data: dict) -> dict:
    try:
        resp = requests.post(TOKEN_URL, data=data, timeout=20)
    except requests.RequestException as exc:
        raise GoogleAdsError(f"Could not reach Google: {exc.__class__.__name__}") from exc
    try:
        body = resp.json()
    except ValueError:
        body = {}
    if resp.status_code >= 400 or body.get("error"):
        code = body.get("error") or str(resp.status_code)
        if code == "invalid_grant":
            raise GoogleAdsError(
                "Google access was removed or has expired. Click “Connect with Google” and sign in again.",
                code="invalid_grant",
            )
        raise GoogleAdsError(body.get("error_description") or f"Google returned {code}", code=code)
    return body


def exchange_code(code: str) -> dict:
    return _token_request({
        "code": code,
        "client_id": settings.GOOGLE_ADS_CLIENT_ID,
        "client_secret": settings.GOOGLE_ADS_CLIENT_SECRET,
        "redirect_uri": redirect_uri(),
        "grant_type": "authorization_code",
    })


def _token_cache_key(conn) -> str:
    return f"gads-at:{db_connection.schema_name}:{conn.pk}"


def access_token(conn) -> str:
    """A fresh access token for this sign-in (cached until shortly before it expires)."""
    key = _token_cache_key(conn)
    token = cache.get(key)
    if token:
        return token
    if not conn.refresh_token:
        raise GoogleAdsError("Google access is missing. Click “Connect with Google” and sign in again.",
                             code="invalid_grant")
    body = _token_request({
        "client_id": settings.GOOGLE_ADS_CLIENT_ID,
        "client_secret": settings.GOOGLE_ADS_CLIENT_SECRET,
        "refresh_token": conn.refresh_token,
        "grant_type": "refresh_token",
    })
    token = body.get("access_token", "")
    if not token:
        raise GoogleAdsError("Google did not return an access token.")
    cache.set(key, token, max(60, int(body.get("expires_in") or 3600) - 120))
    return token


def _userinfo(token: str) -> dict:
    try:
        resp = requests.get(USERINFO_URL, headers={"Authorization": f"Bearer {token}"}, timeout=15)
        return resp.json() if resp.status_code == 200 else {}
    except (requests.RequestException, ValueError):
        return {}


# ============================================================
# Google Ads API
# ============================================================

def _headers(token: str, login_customer_id: str = "") -> dict:
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    dev = getattr(settings, "GOOGLE_ADS_DEVELOPER_TOKEN", "")
    if dev:
        headers["developer-token"] = dev
    if login_customer_id:
        headers["login-customer-id"] = digits(login_customer_id)
    return headers


def _error_message(body: dict, status_code: int) -> tuple[str, str]:
    err = (body or {}).get("error") or {}
    message = err.get("message") or f"Google Ads returned {status_code}"
    code = err.get("status") or str(status_code)
    for detail in err.get("details") or []:
        for e in (detail or {}).get("errors") or []:
            message = e.get("message") or message
            ec = e.get("errorCode") or {}
            if ec:
                code = next(iter(ec.values()), code)
            break
    return message, str(code)


def _ads(method: str, path: str, *, token: str, login_customer_id: str = "", payload=None) -> dict:
    try:
        resp = requests.request(method, api_url(path), headers=_headers(token, login_customer_id),
                                json=payload, timeout=30)
    except requests.RequestException as exc:
        raise GoogleAdsError(f"Could not reach Google Ads: {exc.__class__.__name__}") from exc
    try:
        body = resp.json()
    except ValueError:
        body = {}
    if resp.status_code >= 400:
        message, code = _error_message(body if isinstance(body, dict) else {}, resp.status_code)
        if code in ("DEVELOPER_TOKEN_NOT_APPROVED", "DEVELOPER_TOKEN_PROHIBITED") or "access level" in message.lower():
            message = ("Our Google Ads API access is still being approved by Google, so this account "
                       "can't be read yet. Please try again later.")
        raise GoogleAdsError(message, code=code)
    return body if isinstance(body, dict) else {}


def search(customer_id: str, query: str, *, token: str, login_customer_id: str = "",
           max_pages: int = 20) -> list[dict]:
    """Run a GAQL query; every row, following nextPageToken."""
    rows, page_token = [], None
    for _ in range(max_pages):
        payload = {"query": query}
        if page_token:
            payload["pageToken"] = page_token
        body = _ads("POST", f"customers/{digits(customer_id)}/googleAds:search",
                    token=token, login_customer_id=login_customer_id or customer_id, payload=payload)
        rows.extend(body.get("results") or [])
        page_token = body.get("nextPageToken")
        if not page_token:
            break
    return rows


def list_accounts(token: str) -> list[dict]:
    """
    Every Google Ads account the person can reach, as
    [{customer_id, name, login_customer_id, currency_code, time_zone}].
    A manager account is opened one level down; the manager itself only
    passes access on (it has no ads of its own).
    """
    body = _ads("GET", "customers:listAccessibleCustomers", token=token)
    ids = [digits(r.split("/")[-1]) for r in body.get("resourceNames") or []]
    found: dict[str, dict] = {}
    for cid in ids[:MAX_ACCOUNTS]:
        try:
            rows = search(cid, (
                "SELECT customer.id, customer.descriptive_name, customer.manager, "
                "customer.currency_code, customer.time_zone FROM customer LIMIT 1"
            ), token=token, login_customer_id=cid)
        except GoogleAdsError as exc:
            # Cancelled / not yet enabled accounts can't be queried.
            logger.info("[GoogleAds] skip account %s: %s", cid, exc.message)
            continue
        if not rows:
            continue
        cust = rows[0].get("customer") or {}
        if not cust.get("manager"):
            found.setdefault(cid, {
                "customer_id": cid, "name": cust.get("descriptiveName") or "",
                "login_customer_id": "", "currency_code": cust.get("currencyCode") or "",
                "time_zone": cust.get("timeZone") or "",
            })
            continue
        try:
            children = search(cid, (
                "SELECT customer_client.id, customer_client.descriptive_name, customer_client.manager, "
                "customer_client.currency_code, customer_client.time_zone, customer_client.status "
                "FROM customer_client WHERE customer_client.level = 1"
            ), token=token, login_customer_id=cid)
        except GoogleAdsError as exc:
            logger.info("[GoogleAds] manager %s children: %s", cid, exc.message)
            continue
        for row in children:
            cc = row.get("customerClient") or {}
            child = digits(cc.get("id"))
            if not child or cc.get("manager") or cc.get("status") not in (None, "ENABLED"):
                continue
            # Direct access wins over access through a manager.
            found.setdefault(child, {
                "customer_id": child, "name": cc.get("descriptiveName") or "",
                "login_customer_id": cid, "currency_code": cc.get("currencyCode") or "",
                "time_zone": cc.get("timeZone") or "",
            })
            if len(found) >= MAX_ACCOUNTS:
                break
    return sorted(found.values(), key=lambda a: (a["name"] or "").lower())


def store_login(code: str, agent_id: int | None) -> dict:
    """Finish the sign-in in the CURRENT (tenant) schema: keep the token and list the accounts."""
    from apps.authentication.models import Agent
    from apps.integrations.models import GoogleAdsAccount, GoogleAdsConnection

    tokens = exchange_code(code)
    scopes = (tokens.get("scope") or "").split()
    if ADWORDS_SCOPE not in scopes:
        raise GoogleAdsError("Google Ads access was not allowed. Sign in again and tick “Manage your Google Ads”.")
    refresh = tokens.get("refresh_token") or ""
    if not refresh:
        raise GoogleAdsError("Google did not give offline access. Please sign in again.")
    info = _userinfo(tokens.get("access_token", ""))
    conn = GoogleAdsConnection.objects.create(
        google_email=(info.get("email") or "")[:254],
        google_name=(info.get("name") or "")[:200],
        secrets={"refresh_token": refresh},
        granted_scopes=scopes,
        connected_by=Agent.objects.filter(pk=agent_id).first() if agent_id else None,
    )
    cache.set(_token_cache_key(conn), tokens.get("access_token"),
              max(60, int(tokens.get("expires_in") or 3600) - 120))

    accounts = list_accounts(access_token(conn))
    for a in accounts:
        GoogleAdsAccount.objects.update_or_create(
            customer_id=a["customer_id"],
            defaults={
                "name": a["name"][:200], "login_customer_id": a["login_customer_id"],
                "currency_code": a["currency_code"][:8], "time_zone": a["time_zone"][:60],
                "connection": conn, "last_error": "",
            },
        )
    return {"accounts": len(accounts), "email": conn.google_email}


# ============================================================
# 2. Accounts and forms
# ============================================================

def _account_token(account) -> str:
    from apps.integrations.models import GoogleAdsConnection

    conn = account.connection or GoogleAdsConnection.latest()
    if conn is None:
        raise GoogleAdsError("Sign in with Google first.")
    return access_token(conn)


def _form_questions(lead_form_asset: dict) -> list[dict]:
    questions = []
    for f in lead_form_asset.get("fields") or []:
        kind = f.get("inputType") or ""
        if kind:
            questions.append({"key": kind.lower(), "label": kind.replace("_", " ").title()})
    for f in lead_form_asset.get("customQuestionFields") or []:
        text = f.get("customQuestionText") or ""
        if text:
            questions.append({"key": text, "label": text})
    return questions


def refresh_forms(account, *, enable_new: bool | None = None) -> int:
    """List the account's lead forms; returns how many it has."""
    from apps.integrations.models import GoogleAdsLeadForm

    rows = search(account.customer_id, FORMS_QUERY, token=_account_token(account),
                  login_customer_id=account.login_customer_id or account.customer_id)
    enable = account.auto_add_new_forms if enable_new is None else enable_new
    for row in rows:
        asset = row.get("asset") or {}
        asset_id = str(asset.get("id") or "")
        if not asset_id:
            continue
        lf = asset.get("leadFormAsset") or {}
        form, created = GoogleAdsLeadForm.objects.get_or_create(
            asset_id=asset_id,
            defaults={"account": account, "enabled": enable},
        )
        form.account = account
        form.name = (asset.get("name") or lf.get("headline") or "")[:300]
        form.headline = (lf.get("headline") or "")[:300]
        form.questions = _form_questions(lf)
        form.save()
    return len(rows)


def _ensure_config():
    """The Google Ads LeadSourceConfig, created (or marked) for the sign-in mode."""
    from apps.core.constants import LeadSource
    from apps.integrations.models import LeadSourceConfig

    config = LeadSourceConfig.objects.filter(source=LeadSource.GOOGLE_ADS).first()
    if config is None:
        return LeadSourceConfig.objects.create(
            source=LeadSource.GOOGLE_ADS, is_active=True,
            credentials={"mode": "google_login"}, options={"duplicate_action": "skip"},
        )
    creds = dict(config.credentials or {})
    if creds.get("mode") != "google_login":
        creds["mode"] = "google_login"   # the webhook key, if any, is kept
        config.credentials = creds
        config.save(update_fields=["credentials"])
    return config


def connect_account(account, agent=None):
    refresh_forms(account, enable_new=True)
    account.connected = True
    account.connected_at = timezone.now()
    account.connected_by = agent
    account.last_error = ""
    # Start from now: earlier leads come in only when the admin asks
    # ("Fetch recent leads" looks back further).
    account.last_polled_at = timezone.now()
    account.save()
    _ensure_config()


def disconnect_account(account):
    account.connected = False
    account.save(update_fields=["connected", "updated_at"])


def sign_out():
    """Revoke Google access and stop every account. Forms and their settings are kept."""
    from apps.integrations.models import GoogleAdsAccount, GoogleAdsConnection

    for conn in GoogleAdsConnection.objects.all():
        if conn.refresh_token:
            try:
                requests.post(REVOKE_URL, data={"token": conn.refresh_token}, timeout=10)
            except requests.RequestException:
                pass
        cache.delete(_token_cache_key(conn))
    GoogleAdsAccount.objects.update(connected=False, connection=None)
    GoogleAdsConnection.objects.all().delete()


# ============================================================
# 3. Leads
# ============================================================

def submission_fields(sub: dict) -> dict:
    """lead_form_submission_data (REST JSON) → flat {field: answer}."""
    from apps.integrations.field_mapping import GOOGLE_COLUMNS

    out = {}
    for f in sub.get("leadFormSubmissionFields") or []:
        kind = str(f.get("fieldType") or "").upper()
        value = f.get("fieldValue")
        if kind and value not in (None, ""):
            out.setdefault(GOOGLE_COLUMNS.get(kind) or kind.lower(), str(value))
    for f in sub.get("customLeadFormSubmissionFields") or []:
        question = str(f.get("questionText") or "").strip()
        value = f.get("fieldValue")
        if question and value not in (None, ""):
            out.setdefault(question, str(value))
    return out


def handle_submission(account, row: dict, config) -> str:
    """
    File one submission. Returns created / duplicate / updated / form_off /
    no_phone / quota.
    """
    from apps.core.constants import LeadSource
    from apps.core.exceptions import PlanLimitExceededException
    from apps.integrations.field_mapping import apply_field_mapping
    from apps.integrations.meta_connect import pick_assignee
    from apps.integrations.models import GoogleAdsAccount, GoogleAdsLeadForm
    from apps.integrations.views import GoogleAdsWebhookView
    from apps.leads.models import Lead

    sub = row.get("leadFormSubmissionData") or {}
    sub_id = str(sub.get("id") or "")
    if not sub_id:
        return "no_phone"
    source_lead_id = f"gads:{sub_id}"
    from apps.leads.models import LeadActivity

    if (Lead.objects.filter(source_lead_id=source_lead_id).exists()
            or LeadActivity.objects.filter(meta__form_submission_id=source_lead_id).exists()):
        return "duplicate"

    asset_id = str(sub.get("asset") or "").split("/")[-1]
    form = GoogleAdsLeadForm.objects.filter(asset_id=asset_id).first() if asset_id else None
    if form is None and asset_id:
        form = GoogleAdsLeadForm.objects.create(
            account=account, asset_id=asset_id, name=f"Lead form {asset_id}",
            enabled=account.auto_add_new_forms,
        )
    if form is not None and not form.enabled:
        return "form_off"

    fields = submission_fields(sub)
    if sub.get("gclid"):
        fields["gclid"] = sub["gclid"]
    mapping = dict(((config.options if config else None) or {}).get("field_mapping", {}) or {})
    if form is not None and form.field_mapping:
        mapping.update(form.field_mapping)
    lead_data, custom_values = apply_field_mapping(fields, mapping)
    lead_data["custom_values"] = custom_values
    lead_data["source_lead_id"] = source_lead_id
    lead_data.setdefault("campaign_name", (row.get("campaign") or {}).get("name", "") or "")
    lead_data.setdefault("ad_name", (row.get("adGroup") or {}).get("name", "") or "")
    if not lead_data.get("phone"):
        return "no_phone"

    view = GoogleAdsWebhookView()
    view.source = LeadSource.GOOGLE_ADS
    dup_action = ((config.options if config else None) or {}).get("duplicate_action", "skip")
    try:
        created, _lead = view._create_or_update_lead(
            lead_data, config, duplicate_action=dup_action, assign_to=pick_assignee(form),
            campaign=form.campaign if form is not None and form.campaign_id else None,
        )
    except PlanLimitExceededException:
        account.last_error = "Lead limit of your plan reached — new Google Ads leads are waiting."
        account.save(update_fields=["last_error", "updated_at"])
        return "quota"
    except ValueError:
        return "no_phone"
    if not created:
        return "updated"

    now = timezone.now()
    GoogleAdsAccount.objects.filter(pk=account.pk).update(
        leads_received=F("leads_received") + 1, last_lead_at=now,
    )
    if form is not None:
        GoogleAdsLeadForm.objects.filter(pk=form.pk).update(
            leads_received=F("leads_received") + 1, last_lead_at=now,
        )
    if config is not None:
        config.total_leads_received = (config.total_leads_received or 0) + 1
        config.last_received_at = now
        config.error_message = ""
        config.save(update_fields=["total_leads_received", "last_received_at", "error_message"])
    return "created"


def _since_literal(since, time_zone: str) -> str:
    try:
        tz = ZoneInfo(time_zone) if time_zone else ZoneInfo("Asia/Kolkata")
    except Exception:  # noqa: BLE001 — unknown zone name
        tz = ZoneInfo("Asia/Kolkata")
    return since.astimezone(tz).strftime("%Y-%m-%d %H:%M:%S")


def leads_query(since_literal: str) -> str:
    return (
        "SELECT lead_form_submission_data.id, lead_form_submission_data.asset, "
        "lead_form_submission_data.campaign, lead_form_submission_data.ad_group, "
        "lead_form_submission_data.gclid, lead_form_submission_data.submission_date_time, "
        "lead_form_submission_data.lead_form_submission_fields, "
        "lead_form_submission_data.custom_lead_form_submission_fields, "
        "campaign.name, ad_group.name "
        "FROM lead_form_submission_data "
        f"WHERE lead_form_submission_data.submission_date_time >= '{since_literal}' "
        "ORDER BY lead_form_submission_data.submission_date_time ASC"
    )


def poll_account(account, *, lookback=None, config=None) -> dict:
    """Import this account's submissions since the last check (or `lookback`)."""
    totals = {"created": 0, "duplicate": 0, "skipped": 0, "failed": 0}
    started = timezone.now()
    if lookback is not None:
        since = started - min(lookback, MAX_LOOKBACK)
    else:
        since = (account.last_polled_at or started) - POLL_OVERLAP
        since = max(since, started - MAX_LOOKBACK)
    try:
        rows = search(account.customer_id, leads_query(_since_literal(since, account.time_zone)),
                      token=_account_token(account),
                      login_customer_id=account.login_customer_id or account.customer_id)
    except GoogleAdsError as exc:
        account.last_error = exc.message[:500]
        account.save(update_fields=["last_error", "updated_at"])
        totals["failed"] += 1
        return totals

    quota = False
    for row in rows:
        try:
            result = handle_submission(account, row, config)
        except Exception:  # noqa: BLE001 — one bad lead must not stop the rest
            logger.exception("[GoogleAds] submission in %s failed", account.customer_id)
            totals["failed"] += 1
            continue
        if result == "created":
            totals["created"] += 1
        elif result in ("duplicate", "updated"):
            totals["duplicate"] += 1
        elif result == "quota":
            quota = True
            totals["failed"] += 1
            break
        else:
            totals["skipped"] += 1

    account.last_polled_at = account.last_polled_at if quota else started
    if not quota:
        account.last_error = ""
    account.save(update_fields=["last_polled_at", "last_error", "updated_at"])
    return totals


def poll_tenant(*, lookback=None) -> dict:
    """Every connected Google Ads account in this tenant."""
    from apps.core.constants import LeadSource
    from apps.integrations.models import GoogleAdsAccount, LeadSourceConfig

    totals = {"created": 0, "duplicate": 0, "skipped": 0, "failed": 0, "accounts": 0}
    config = LeadSourceConfig.objects.filter(source=LeadSource.GOOGLE_ADS).first()
    if config is not None and not config.is_active:
        return totals
    for account in GoogleAdsAccount.objects.filter(connected=True):
        totals["accounts"] += 1
        for k, v in poll_account(account, lookback=lookback, config=config).items():
            totals[k] = totals.get(k, 0) + v
    return totals
