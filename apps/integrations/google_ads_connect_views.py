"""
TeleCRM Backend — apps/integrations/google_ads_connect_views.py

HTTP side of "Connect with Google" for Google Ads lead forms (logic in
google_ads_connect.py).

Tenant API (admins), under /api/v1/integrations/google/connect/:
  GET    connect/                                  status: accounts, forms, who signed in
  POST   connect/start/                            → {url} for the Google sign-in popup
  POST   connect/fetch/       {days?: 1..60}       import recent leads now
  POST   connect/sign-out/                         revoke Google access, stop every account
  POST   connect/accounts/<customer_id>/connect/
  POST   connect/accounts/<customer_id>/disconnect/
  POST   connect/accounts/<customer_id>/refresh-forms/
  PATCH  connect/accounts/<customer_id>/           {auto_add_new_forms}
  PATCH  connect/forms/<asset_id>/                 {enabled, assign_mode, assign_agent, assign_team, campaign}

Public domain:
  GET    /api/v1/public/google/oauth/callback/     Google sends the admin back here
"""
import json
import logging
from datetime import timedelta
from html import escape

from django.db import connection
from django.http import HttpResponse
from django.views import View
from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.authentication.permissions import IsTenantAdmin
from apps.core.constants import LeadSource
from apps.integrations import google_ads_connect as gads
from apps.integrations.google_ads_connect import GoogleAdsError

logger = logging.getLogger(__name__)


def _form_json(form) -> dict:
    return {
        "asset_id": form.asset_id,
        "name": form.name,
        "headline": form.headline,
        "enabled": form.enabled,
        "assign_mode": form.assign_mode,
        "assign_agent": form.assign_agent_id,
        "assign_agent_name": form.assign_agent.name if form.assign_agent_id else None,
        "assign_team": form.assign_team_id,
        "assign_team_name": form.assign_team.name if form.assign_team_id else None,
        "campaign": form.campaign_id,
        "campaign_name": form.campaign.name if form.campaign_id else None,
        "question_count": len(form.questions or []),
        "leads_received": form.leads_received,
        "last_lead_at": form.last_lead_at,
    }


def _account_json(account) -> dict:
    return {
        "customer_id": account.customer_id,
        "display_id": account.display_id,
        "name": account.name,
        "via_manager": bool(account.login_customer_id),
        "currency_code": account.currency_code,
        "connected": account.connected,
        "auto_add_new_forms": account.auto_add_new_forms,
        "leads_received": account.leads_received,
        "last_lead_at": account.last_lead_at,
        "last_polled_at": account.last_polled_at,
        "last_error": account.last_error,
        "forms": [
            _form_json(f) for f in account.forms.select_related("assign_agent", "assign_team", "campaign")
            .order_by("-enabled", "name")
        ] if account.connected else [],
    }


def _account_or_none(customer_id):
    from apps.integrations.models import GoogleAdsAccount

    return GoogleAdsAccount.objects.filter(customer_id=gads.digits(customer_id)).first()


def _error(exc: GoogleAdsError):
    return Response({"error": "google_error", "message": exc.message}, status=status.HTTP_502_BAD_GATEWAY)


class GoogleConnectStatusView(APIView):
    """GET /api/v1/integrations/google/connect/"""

    permission_classes = [IsTenantAdmin]

    def get(self, request):
        from apps.integrations.models import GoogleAdsAccount, GoogleAdsConnection, LeadSourceConfig

        login = GoogleAdsConnection.latest()
        config = LeadSourceConfig.objects.filter(source=LeadSource.GOOGLE_ADS).first()
        accounts = GoogleAdsAccount.objects.order_by("-connected", "name")
        return Response({
            "available": gads.is_configured(),
            "signed_in": login is not None,
            "signed_in_as": (login.google_email or login.google_name) if login else "",
            "signed_in_at": login.created_at if login else None,
            "integration_active": bool(config and config.is_active),
            "accounts": [_account_json(a) for a in accounts],
        })


class GoogleConnectStartView(APIView):
    """POST /api/v1/integrations/google/connect/start/ → {url}"""

    permission_classes = [IsTenantAdmin]

    def post(self, request):
        from apps.integrations.models import LeadSourceConfig
        from apps.integrations.views import check_may_activate

        if not gads.is_configured():
            return Response(
                {"error": "not_available",
                 "message": "Google sign-in is not set up on this server yet. Use the webhook set-up instead."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        config = LeadSourceConfig.objects.filter(source=LeadSource.GOOGLE_ADS).first()
        check_may_activate(
            request, LeadSource.GOOGLE_ADS,
            exclude_pk=config.pk if config else None,
            enforce_cap=config is None or not config.is_active,
        )
        return Response({"url": gads.login_url(connection.schema_name, request.user.pk)})


class GoogleConnectSignOutView(APIView):
    """POST /api/v1/integrations/google/connect/sign-out/"""

    permission_classes = [IsTenantAdmin]

    def post(self, request):
        gads.sign_out()
        return Response({"ok": True})


class GoogleConnectAccountActionView(APIView):
    """POST /api/v1/integrations/google/connect/accounts/<customer_id>/<action>/"""

    permission_classes = [IsTenantAdmin]

    def post(self, request, customer_id, action):
        account = _account_or_none(customer_id)
        if account is None:
            return Response({"error": "not_found",
                             "message": "Sign in with Google again to list this account."},
                            status=status.HTTP_404_NOT_FOUND)
        try:
            if action == "connect":
                gads.connect_account(account, agent=request.user)
            elif action == "disconnect":
                gads.disconnect_account(account)
            elif action == "refresh-forms":
                if not account.connected:
                    return Response({"error": "not_connected", "message": "Connect the account first."},
                                    status=status.HTTP_400_BAD_REQUEST)
                gads.refresh_forms(account)
            else:
                return Response(status=status.HTTP_404_NOT_FOUND)
        except GoogleAdsError as exc:
            account.last_error = exc.message[:500]
            account.save(update_fields=["last_error", "updated_at"])
            return _error(exc)
        account.refresh_from_db()
        return Response(_account_json(account))


class GoogleConnectAccountView(APIView):
    """PATCH /api/v1/integrations/google/connect/accounts/<customer_id>/  {auto_add_new_forms}"""

    permission_classes = [IsTenantAdmin]

    def patch(self, request, customer_id):
        account = _account_or_none(customer_id)
        if account is None:
            return Response(status=status.HTTP_404_NOT_FOUND)
        if "auto_add_new_forms" in request.data:
            account.auto_add_new_forms = bool(request.data["auto_add_new_forms"])
            account.save(update_fields=["auto_add_new_forms", "updated_at"])
        return Response(_account_json(account))


class GoogleConnectFormView(APIView):
    """PATCH /api/v1/integrations/google/connect/forms/<asset_id>/"""

    permission_classes = [IsTenantAdmin]

    def patch(self, request, asset_id):
        from apps.authentication.models import Agent, Team
        from apps.integrations.models import GoogleAdsLeadForm

        form = GoogleAdsLeadForm.objects.filter(asset_id=str(asset_id)).first()
        if form is None:
            return Response(status=status.HTTP_404_NOT_FOUND)
        data = request.data
        if "enabled" in data:
            form.enabled = bool(data["enabled"])
        if "assign_mode" in data:
            mode = data["assign_mode"]
            if mode not in dict(GoogleAdsLeadForm.ASSIGN_CHOICES):
                return Response({"error": "validation_error", "message": "Unknown assignment choice."},
                                status=status.HTTP_400_BAD_REQUEST)
            form.assign_mode = mode
        if "assign_agent" in data:
            agent_id = data["assign_agent"]
            form.assign_agent = Agent.objects.filter(pk=agent_id, is_active=True).first() if agent_id else None
        if "assign_team" in data:
            team_id = data["assign_team"]
            form.assign_team = Team.objects.filter(pk=team_id, is_active=True).first() if team_id else None
            form.rr_cursor = -1
        if "campaign" in data:
            from apps.leads.models import Campaign

            campaign_id = data["campaign"]
            if campaign_id:
                form.campaign = Campaign.objects.filter(pk=campaign_id, is_active=True).first()
                if form.campaign is None:
                    return Response({"error": "validation_error",
                                     "message": "That campaign was not found or is archived."},
                                    status=status.HTTP_400_BAD_REQUEST)
            else:
                form.campaign = None
        if form.assign_mode == GoogleAdsLeadForm.ASSIGN_AGENT and form.assign_agent is None:
            return Response({"error": "validation_error", "message": "Pick the agent who gets this form's leads."},
                            status=status.HTTP_400_BAD_REQUEST)
        if form.assign_mode == GoogleAdsLeadForm.ASSIGN_TEAM and form.assign_team is None:
            return Response({"error": "validation_error", "message": "Pick the team that shares this form's leads."},
                            status=status.HTTP_400_BAD_REQUEST)
        form.save()
        form.refresh_from_db()
        return Response(_form_json(form))


class GoogleConnectFetchView(APIView):
    """POST /api/v1/integrations/google/connect/fetch/  {days?: 1..60}"""

    permission_classes = [IsTenantAdmin]

    def post(self, request):
        try:
            days = max(1, min(int(request.data.get("days") or 2), 60))
        except (TypeError, ValueError):
            days = 2
        totals = gads.poll_tenant(lookback=timedelta(days=days))
        msg = f"{totals['created']} new lead(s) imported"
        if totals["duplicate"]:
            msg += f", {totals['duplicate']} already in the CRM"
        if totals["failed"]:
            msg += f". {totals['failed']} problem(s) — see the account for details"
        return Response({**totals, "message": msg + "."})


# ============================================================
# Public domain: the sign-in callback
# ============================================================

_CALLBACK_PAGE = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{title}</title>
<style>body{{font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;background:#f6f7f5;color:#1d2420;
display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0}}
.card{{background:#fff;border:1px solid #dfe3dd;border-radius:14px;padding:28px 32px;max-width:420px;text-align:center}}
h1{{font-size:18px;margin:0 0 8px}}p{{margin:0;color:#5b655f;font-size:14px;line-height:1.5}}</style></head>
<body><div class="card"><h1>{title}</h1><p>{body}</p></div>
<script>try{{if(window.opener){{window.opener.postMessage({payload},"*");setTimeout(function(){{window.close()}},{delay});}}}}catch(e){{}}</script>
</body></html>"""


def _callback_page(ok: bool, title: str, body: str, extra: dict | None = None) -> HttpResponse:
    payload = json.dumps({"source": "dialsathi-google", "ok": ok, **(extra or {})})
    html = _CALLBACK_PAGE.format(
        title=escape(title), body=escape(body), payload=payload, delay=800 if ok else 4000,
    )
    return HttpResponse(html, content_type="text/html; charset=utf-8")


class GoogleOAuthCallbackView(View):
    """GET /api/v1/public/google/oauth/callback/?code=…&state=…"""

    def get(self, request):
        from django_tenants.utils import schema_context

        if request.GET.get("error"):
            reason = request.GET.get("error") or "cancelled"
            return _callback_page(False, "Google sign-in was cancelled",
                                  "Nothing was connected. You can close this window and try again.",
                                  {"error": reason[:200]})
        try:
            state = gads.read_state(request.GET.get("state", ""))
        except GoogleAdsError as exc:
            return _callback_page(False, "Could not finish the sign-in", exc.message, {"error": exc.message})
        schema = state.get("s")
        if not schema or schema == "public":
            return _callback_page(False, "Could not finish the sign-in", "Unknown workspace.")
        try:
            with schema_context(schema):
                result = gads.store_login(request.GET.get("code", ""), state.get("a"))
        except GoogleAdsError as exc:
            logger.warning("[GoogleAds] login for %s failed: %s", schema, exc.message)
            return _callback_page(False, "Could not finish the sign-in", exc.message, {"error": exc.message})
        except Exception:  # noqa: BLE001
            logger.exception("[GoogleAds] login for %s crashed", schema)
            return _callback_page(False, "Could not finish the sign-in",
                                  "Something went wrong on our side. Please try again.")
        n = result["accounts"]
        body = (f"Found {n} Google Ads account{'s' if n != 1 else ''}. You can close this window."
                if n else "No Google Ads accounts were found for this Google account.")
        return _callback_page(True, "Google connected", body, {"accounts": n})
