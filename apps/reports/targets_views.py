"""
TeleCRM Backend — apps/reports/targets_views.py

Target vs Achievement API (logic in reports/targets.py).

  GET   /api/v1/reports/targets/                 admins/managers: every agent's card, team summary, top 3;
                                                 anyone else: their own card only
  GET   /api/v1/reports/targets/me/              the signed-in agent's card (dashboard, app)
  GET   /api/v1/reports/targets/agents/<id>/     one agent's saved target
  PUT   /api/v1/reports/targets/agents/<id>/     set it (admins/managers)
  POST  /api/v1/reports/targets/bulk/            {agent_ids: [...], <fields>} same target for several
  GET   /api/v1/reports/dashboard-settings/      the workspace's dashboard choices
  PATCH /api/v1/reports/dashboard-settings/      {conversion_display, year_start_month} (admins)
"""
from decimal import Decimal, InvalidOperation

from django.db import connection
from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.authentication.models import Agent
from apps.calls.scoping import sees_everything
from apps.core.permissions import IsAuthenticatedAgent, IsManagerOrAdmin, IsNotReadOnly, IsTenantAdmin
from apps.reports import targets as T
from apps.reports.models import AgentTarget

CALL_FIELDS = ("daily_calls", "weekly_calls", "monthly_calls")
SALES_FIELDS = ("daily_sales", "weekly_sales", "monthly_sales")


def _tenant():
    from apps.tenants.models import Tenant

    return Tenant.objects.filter(schema_name=connection.schema_name).first()


def _periods():
    tenant = _tenant()
    return T.Periods.now(tenant.dashboard()["year_start_month"] if tenant else 4)


def _listed_agents():
    """Agents on the targets screen: active floor roles, and anyone given a target."""
    with_target = AgentTarget.objects.values_list("agent_id", flat=True)
    return (Agent.objects.filter(is_active=True)
            .filter(role__in=T.TARGET_ROLES) | Agent.objects.filter(is_active=True, pk__in=with_target)
            ).distinct().order_by("name")


def _target_json(agent, target) -> dict:
    data = {"agent_id": agent.pk, "agent_name": agent.name}
    for f in CALL_FIELDS:
        data[f] = getattr(target, f) if target else None
    for f in SALES_FIELDS:
        v = getattr(target, f) if target else None
        data[f] = float(v) if v is not None else None
    data["updated_at"] = target.updated_at if target else None
    return data


def _clean(data) -> tuple[dict, str]:
    """Validated target fields from a request body; blank clears a figure."""
    out = {}
    for f in CALL_FIELDS + SALES_FIELDS:
        if f not in data:
            continue
        raw = data[f]
        if raw in (None, ""):
            out[f] = None
            continue
        try:
            value = Decimal(str(raw))
        except (InvalidOperation, ValueError):
            return {}, f"{f.replace('_', ' ').capitalize()} must be a number."
        if value < 0:
            return {}, f"{f.replace('_', ' ').capitalize()} can't be negative."
        if f in CALL_FIELDS:
            if value != value.to_integral_value():
                return {}, "Call targets are whole numbers."
            out[f] = int(value)
        else:
            if value > Decimal("999999999999"):
                return {}, "That sales target is too large."
            out[f] = value.quantize(Decimal("0.01"))
    return out, ""


class TargetsOverviewView(APIView):
    permission_classes = [IsAuthenticatedAgent]

    def get(self, request):
        me = request.user
        agents = _listed_agents() if sees_everything(me) else Agent.objects.filter(pk=me.pk)
        report = T.build(agents, _periods())
        report["scope"] = "all" if sees_everything(me) else "own"
        if sees_everything(me):
            # The saved figures (blank = worked out), for the Settings → Targets editor.
            saved = {t.agent_id: t for t in AgentTarget.objects.filter(agent__in=agents)}
            report["saved_targets"] = {str(a.pk): _target_json(a, saved.get(a.pk)) for a in agents}
        return Response(report)


class MyTargetView(APIView):
    permission_classes = [IsAuthenticatedAgent]

    def get(self, request):
        report = T.build([request.user], _periods())
        card = report["agents"][0]
        return Response({
            "as_of": report["as_of"], "year_label": report["year_label"],
            "period_labels": report["period_labels"], "days_left_in_month": report["days_left_in_month"],
            **card,
        })


class AgentTargetView(APIView):
    permission_classes = [IsAuthenticatedAgent, IsManagerOrAdmin]

    def _agent(self, pk):
        return Agent.objects.filter(pk=pk).first()

    def get(self, request, pk):
        agent = self._agent(pk)
        if agent is None:
            return Response(status=status.HTTP_404_NOT_FOUND)
        return Response(_target_json(agent, AgentTarget.objects.filter(agent=agent).first()))

    def put(self, request, pk):
        if not IsNotReadOnly().has_permission(request, self):
            return Response(status=status.HTTP_403_FORBIDDEN)
        agent = self._agent(pk)
        if agent is None:
            return Response(status=status.HTTP_404_NOT_FOUND)
        if agent.role not in T.TARGETABLE_ROLES:
            return Response({"error": "validation_error", "message": f"{agent.name} doesn't work leads, so has no targets."},
                            status=status.HTTP_400_BAD_REQUEST)
        values, problem = _clean(request.data)
        if problem:
            return Response({"error": "validation_error", "message": problem}, status=status.HTTP_400_BAD_REQUEST)
        target, _ = AgentTarget.objects.get_or_create(agent=agent)
        for f, v in values.items():
            setattr(target, f, v)
        target.updated_by = request.user
        target.save()
        return Response(_target_json(agent, target))


class AgentTargetBulkView(APIView):
    permission_classes = [IsAuthenticatedAgent, IsManagerOrAdmin]

    def post(self, request):
        if not IsNotReadOnly().has_permission(request, self):
            return Response(status=status.HTTP_403_FORBIDDEN)
        ids = request.data.get("agent_ids") or []
        if not isinstance(ids, list) or not ids:
            return Response({"error": "validation_error", "message": "Pick at least one agent."},
                            status=status.HTTP_400_BAD_REQUEST)
        values, problem = _clean(request.data)
        if problem:
            return Response({"error": "validation_error", "message": problem}, status=status.HTTP_400_BAD_REQUEST)
        agents = Agent.objects.filter(pk__in=ids, role__in=T.TARGETABLE_ROLES)
        updated = 0
        for agent in agents:
            target, _ = AgentTarget.objects.get_or_create(agent=agent)
            for f, v in values.items():
                setattr(target, f, v)
            target.updated_by = request.user
            target.save()
            updated += 1
        return Response({"updated": updated})


class DashboardSettingsView(APIView):
    permission_classes = [IsAuthenticatedAgent]

    def get(self, request):
        tenant = _tenant()
        from apps.tenants.models import Tenant

        return Response(tenant.dashboard() if tenant else dict(Tenant.DASHBOARD_DEFAULTS))

    def patch(self, request):
        if not IsTenantAdmin().has_permission(request, self):
            return Response(status=status.HTTP_403_FORBIDDEN)
        tenant = _tenant()
        if tenant is None:
            return Response(status=status.HTTP_404_NOT_FOUND)
        saved = dict(tenant.dashboard_settings or {})
        if "conversion_display" in request.data:
            v = request.data["conversion_display"]
            if v not in tenant.CONVERSION_DISPLAYS:
                return Response({"error": "validation_error", "message": "Choose both, value or percent."},
                                status=status.HTTP_400_BAD_REQUEST)
            saved["conversion_display"] = v
        if "year_start_month" in request.data:
            try:
                v = int(request.data["year_start_month"])
            except (TypeError, ValueError):
                v = 0
            if v not in (1, 4):
                return Response({"error": "validation_error", "message": "The year starts in January (1) or April (4)."},
                                status=status.HTTP_400_BAD_REQUEST)
            saved["year_start_month"] = v
        tenant.dashboard_settings = saved
        tenant.save(update_fields=["dashboard_settings"])
        return Response(tenant.dashboard())
