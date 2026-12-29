"""
Bring the Growth and Enterprise plans in line with dialsathi.com/pricing.

    python manage.py match_site_plans            # dry run: prints every change
    python manage.py match_site_plans --apply    # writes it

Only the site's plans change; no plan is deleted. Workspaces already on them
keep what they have (features as add-ons, old limits as their own overrides).
See apps/plans/site_plans.py.
"""
from django.core.management.base import BaseCommand
from django_tenants.utils import schema_context


class Command(BaseCommand):
    help = "Match the Growth and Enterprise plans to dialsathi.com (dry run unless --apply)."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Write the changes (default: dry run).")

    def handle(self, *args, **opts):
        from apps.plans.site_plans import match

        with schema_context("public"):
            counts = match(apply=opts["apply"], log=self.stdout.write)
        self.stdout.write(self.style.SUCCESS(
            f"{counts['fields']} plan field(s), {counts['features_on']} feature(s) on, "
            f"{counts['features_off']} off; kept for existing workspaces: {counts['kept']} feature(s), "
            f"{counts['overrides']} limit(s)."
        ))
