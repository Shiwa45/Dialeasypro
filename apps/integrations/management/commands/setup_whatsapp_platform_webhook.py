"""
python manage.py setup_whatsapp_platform_webhook [--force] [--dry-run]

One-time set-up for "Connect WhatsApp": point the platform Meta app's
WhatsApp webhook (object whatsapp_business_account) at
https://<BASE_DOMAIN>/api/v1/public/meta/whatsapp/ with the fields the CRM
handles, coexistence ones included. Uses META_WA_APP_ID / META_WA_APP_SECRET
(else META_APP_ID / META_APP_SECRET) and META_VERIFY_TOKEN from the
environment, so no secret is typed anywhere.

Meta calls the URL to verify it while subscribing, so deploy first.
If the app's WhatsApp webhook already points somewhere else, nothing changes
unless --force is given (that address would stop receiving).
"""
import requests
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from apps.communications import embedded_signup as es

FIELDS = [
    "messages",
    "message_template_status_update",
    "account_update",
    "smb_message_echoes",
    "history",
    "smb_app_state_sync",
]


class Command(BaseCommand):
    help = "Subscribe the platform Meta app's WhatsApp webhook for Connect WhatsApp."

    def add_arguments(self, parser):
        parser.add_argument("--force", action="store_true", help="Replace a WhatsApp webhook pointing elsewhere.")
        parser.add_argument("--dry-run", action="store_true", help="Show what would be set, change nothing.")

    def handle(self, *args, force=False, dry_run=False, **options):
        app_id, secret = es.app_id(), es.app_secret()
        verify = settings.META_VERIFY_TOKEN or ""
        if not app_id or not secret:
            raise CommandError("Set META_APP_ID and META_APP_SECRET (or META_WA_APP_ID / META_WA_APP_SECRET).")
        if not verify:
            raise CommandError("Set META_VERIFY_TOKEN.")
        base = f"https://graph.facebook.com/{es.graph_version()}/{app_id}/subscriptions"
        app_token = f"{app_id}|{secret}"
        url = es.webhook_url()

        current = requests.get(base, params={"access_token": app_token}, timeout=20).json()
        if current.get("error"):
            raise CommandError(f"Meta: {current['error'].get('message')}")
        existing = next((s for s in current.get("data") or [] if s.get("object") == "whatsapp_business_account"), None)
        self.stdout.write(f"App {app_id}")
        if existing:
            fields = [f.get("name") if isinstance(f, dict) else f for f in existing.get("fields") or []]
            self.stdout.write(f"  current WhatsApp webhook: {existing.get('callback_url')}  fields: {', '.join(fields)}")
            if existing.get("callback_url") != url and not force:
                raise CommandError(
                    f"The app's WhatsApp webhook points at {existing.get('callback_url')}. "
                    "Re-run with --force to move it to the CRM (that address stops receiving)."
                )
        else:
            self.stdout.write("  no WhatsApp webhook yet")
        self.stdout.write(f"  new: {url}  fields: {', '.join(FIELDS)}")
        if dry_run:
            self.stdout.write(self.style.WARNING("Dry run: nothing changed."))
            return

        resp = requests.post(base, params={
            "object": "whatsapp_business_account",
            "callback_url": url,
            "verify_token": verify,
            "fields": ",".join(FIELDS),
            "include_values": "true",
            "access_token": app_token,
        }, timeout=30).json()
        if resp.get("error") or not resp.get("success"):
            err = (resp.get("error") or {})
            raise CommandError(f"Meta refused: {err.get('error_user_msg') or err.get('message') or resp}")
        self.stdout.write(self.style.SUCCESS("WhatsApp webhook set. Connect WhatsApp numbers will now reach the CRM."))
