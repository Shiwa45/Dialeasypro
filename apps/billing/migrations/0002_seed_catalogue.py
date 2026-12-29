"""
Starting catalogue, from dialsathi.com/pricing (Dec 2026): the two yearly
plans, plus the add-ons and extras the site sells "priced separately"
(price 0 here — set them in Catalogue). Prices exclude GST.
"""
from decimal import Decimal

from django.db import connection, migrations

ITEMS = [
    # name, kind, description, unit, price, plan slug
    ("DialSathi Growth — yearly", "plan",
     "DialSathi Growth plan — up to 10 users, 3 call queues, 1 lakh contacts", "Year", "13999", "growth"),
    ("DialSathi Enterprise — yearly", "plan",
     "DialSathi Enterprise plan — up to 20 users, 5 call queues, 2 lakh contacts", "Year", "19999", "enterprise"),
    ("Additional user", "users", "Additional user licence", "User / Year", "0", None),
    ("Additional contacts (1 lakh)", "leads", "Additional lead capacity — 1 lakh contacts", "Lakh / Year", "0", None),
    ("HRMS add-on", "addon", "HRMS add-on (attendance, leave, payroll, expenses)", "Year", "0", None),
    ("Sales & Billing add-on", "addon", "Sales & Billing add-on (quotations, orders, GST invoices)", "Year", "0", None),
    ("AI Call Summary add-on", "addon", "AI Call Summary add-on", "Year", "0", None),
    ("Bulk mailing", "addon", "Bulk e-mail campaigns", "Year", "0", None),
    ("WhatsApp automation", "addon", "WhatsApp automation (Inbox, Workflows)", "Year", "0", None),
    ("Bulk WhatsApp", "addon", "Bulk WhatsApp campaigns", "Year", "0", None),
    ("Business WhatsApp API", "addon", "WhatsApp Business API setup", "One-time", "0", None),
    ("API integrations", "addon", "Lead integrations (Meta, Google Ads, IndiaMART, JustDial…)", "Year", "0", None),
    ("Setup & onboarding", "service", "Setup, data import and team onboarding", "One-time", "0", None),
]


def seed(apps, schema_editor):
    if connection.schema_name != "public":
        return
    Item = apps.get_model("billing", "CatalogItem")
    Plan = apps.get_model("plans", "Plan")
    Profile = apps.get_model("billing", "BillingProfile")
    Profile.objects.get_or_create(pk=1)
    for order, (name, kind, desc, unit, price, slug) in enumerate(ITEMS):
        Item.objects.get_or_create(name=name, defaults={
            "kind": kind, "description": desc, "unit": unit, "unit_price": Decimal(price),
            "plan": Plan.objects.filter(slug=slug).first() if slug else None, "sort_order": order,
        })


class Migration(migrations.Migration):
    dependencies = [
        ("billing", "0001_initial"),
        ("plans", "0007_plan_ai_minutes_per_month"),
    ]
    operations = [migrations.RunPython(seed, migrations.RunPython.noop)]
