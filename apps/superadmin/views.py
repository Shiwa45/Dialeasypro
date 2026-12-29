"""TeleCRM Backend — apps/superadmin/views.py"""
import logging
from django.utils import timezone
from django.views.generic import TemplateView
from django.contrib.admin.views.decorators import staff_member_required
from django.utils.decorators import method_decorator

logger = logging.getLogger(__name__)


def superadmin_dashboard_callback(request, context):
    """
    Unfold's dashboard hook (UNFOLD['DASHBOARD_CALLBACK']): everything the
    home page shows — see apps/superadmin/dashboard.py and
    templates/admin/index.html.
    """
    from apps.superadmin.dashboard import build

    try:
        context["dash"] = build(request)
    except Exception as exc:  # noqa: BLE001 — never a blank admin home page
        logger.warning(f"[SuperAdmin Dashboard] {exc}", exc_info=True)
        context["dash"] = None
    return context


@method_decorator(staff_member_required, name="dispatch")
class SuperAdminDashboardView(TemplateView):
    """Custom super admin dashboard view (beyond Django admin)."""
    template_name = "super_admin/dashboard.html"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        # Context populated by superadmin_dashboard_callback
        return ctx
