"""
python manage.py ensure_tenant_domains [--schema crm] [--apply]

Every workspace must own <schema>.<root> for each root in BASE_DOMAINS (e.g.
crm.easyian.shop). Without that Domain row its address falls through to the
public site (SHOW_PUBLIC_IF_NO_TENANT_FOUND) and every API call or webhook to
it answers 404 — the X-Workspace-ID header still works, which hides it.

Dry run by default: lists each workspace's domains, what is missing and any
address held by another tenant. --apply only ADDS missing rows (primary when
the workspace has none). It never deletes, moves or re-points a row.
"""
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction


class Command(BaseCommand):
    help = "Check (and with --apply, add) each workspace's <schema>.<BASE_DOMAIN> addresses."

    def add_arguments(self, parser):
        parser.add_argument("--schema", help="Only this workspace.")
        parser.add_argument("--apply", action="store_true", help="Add the missing Domain rows.")

    def handle(self, *args, schema=None, apply=False, **options):
        from apps.tenants.models import Domain, Tenant

        roots = list(getattr(settings, "BASE_DOMAINS", None) or [settings.BASE_DOMAIN])
        self.stdout.write(f"BASE_DOMAIN={settings.BASE_DOMAIN}  BASE_DOMAINS={','.join(roots)}  "
                          f"SUPER_ADMIN_DOMAIN={getattr(settings, 'SUPER_ADMIN_DOMAIN', '')}")
        public = list(Domain.objects.filter(tenant__schema_name="public").values_list("domain", flat=True))
        self.stdout.write(f"public site domains: {', '.join(public) or '(none)'}")

        tenants = Tenant.objects.exclude(schema_name="public").order_by("schema_name")
        if schema:
            tenants = tenants.filter(schema_name=schema)
            if not tenants.exists():
                raise CommandError(f"No workspace with schema '{schema}'.")

        to_add, conflicts = [], []
        for tenant in tenants:
            own = list(Domain.objects.filter(tenant=tenant).order_by("-is_primary", "domain"))
            shown = ", ".join(f"{d.domain}{' (primary)' if d.is_primary else ''}" for d in own) or "(none)"
            self.stdout.write(f"\n{tenant.schema_name:20} {shown}")
            have = {d.domain for d in own}
            for root in roots:
                wanted = f"{tenant.schema_name}.{root}"
                if wanted in have:
                    continue
                holder = Domain.objects.filter(domain=wanted).select_related("tenant").first()
                if holder is not None:
                    conflicts.append((wanted, tenant.schema_name, holder.tenant.schema_name))
                    self.stdout.write(self.style.ERROR(
                        f"   ✗ {wanted} is held by '{holder.tenant.schema_name}' — not changed"))
                    continue
                primary = not any(d.is_primary for d in own) and not any(
                    t == tenant.pk and p for _, t, p in to_add)
                to_add.append((wanted, tenant.pk, primary))
                self.stdout.write(self.style.WARNING(
                    f"   + missing {wanted}{' (would be primary)' if primary else ''}"))

        self.stdout.write("")
        if not to_add:
            self.stdout.write(self.style.SUCCESS("Nothing to add."))
        elif not apply:
            self.stdout.write(self.style.WARNING(
                f"Dry run: {len(to_add)} address(es) would be added. Re-run with --apply."))
        else:
            with transaction.atomic():
                for domain, tenant_id, primary in to_add:
                    Domain.objects.create(domain=domain, tenant_id=tenant_id, is_primary=primary)
            self.stdout.write(self.style.SUCCESS(f"Added {len(to_add)} address(es)."))
        if conflicts:
            self.stdout.write(self.style.ERROR(
                f"{len(conflicts)} address(es) belong to another tenant; review them by hand."))
