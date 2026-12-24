"""
python manage.py setup_whatsapp_platform_webhook [--force] [--dry-run]

Point the platform Meta app's own webhooks at the CRM, now (the hourly beat
job `ensure_meta_platform_webhooks` does the same):

  whatsapp_business_account → https://<public API>/api/v1/public/meta/whatsapp/
      messages, template status, account updates and — for WhatsApp Business
      app numbers (coexistence) — phone echoes, history and contact sync
  page                      → https://<public API>/api/v1/public/meta/leadgen/
      Lead Ads (when the Facebook login app is the same app)

The public API address is PUBLIC_API_URL, else the host of
META_OAUTH_REDIRECT_URI, else BASE_DOMAIN. Uses the app id/secret and
META_VERIFY_TOKEN from the environment, so no secret is typed anywhere.
Meta calls the URL to verify it while subscribing, so deploy first. A webhook
that points somewhere else is left alone unless --force is given.
"""
from django.core.management.base import BaseCommand, CommandError

from apps.integrations.meta_platform_webhooks import ensure_all, targets


class Command(BaseCommand):
    help = "Subscribe the platform Meta app's WhatsApp and Lead Ads webhooks."

    def add_arguments(self, parser):
        parser.add_argument("--force", action="store_true", help="Replace a webhook pointing elsewhere.")
        parser.add_argument("--dry-run", action="store_true", help="Show what would be set, change nothing.")

    def handle(self, *args, force=False, dry_run=False, **options):
        if not targets():
            raise CommandError("Set META_APP_ID and META_APP_SECRET (or META_WA_APP_ID / META_WA_APP_SECRET).")
        result = ensure_all(force=force, dry_run=dry_run, use_cache=False)
        failed = False
        for key, r in result.items():
            status = r.get("status")
            line = f"{key:9} {status:10} {r.get('callback_url', '')}"
            if r.get("current") and r.get("current") != r.get("callback_url"):
                line += f"   (now: {r['current']})"
            if r.get("error"):
                line += f"   {r['error']}"
            style = self.style.SUCCESS if status in ("ok", "set") else self.style.WARNING
            self.stdout.write(style(line))
            failed = failed or status in ("error", "elsewhere")
        if dry_run:
            self.stdout.write(self.style.WARNING("Dry run: nothing changed."))
        elif failed:
            raise CommandError("Not every webhook is set (see above). Use --force to move one that points elsewhere.")
        else:
            self.stdout.write(self.style.SUCCESS("Webhooks set. Connect WhatsApp numbers now receive messages."))
