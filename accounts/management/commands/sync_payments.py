"""Copy Stripe charges into the Payment ledger: `manage.py sync_payments [--days N]`."""
from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from accounts import billing


class Command(BaseCommand):
    help = "Pull payments from Stripe into the Payment ledger (safe to run any time)."

    def add_arguments(self, parser):
        parser.add_argument("--days", type=int, help="Only charges from the last N days (default: all).")

    def handle(self, *args, days=None, **options):
        since = timezone.now() - timedelta(days=days) if days else None
        saved = billing.sync_payments(since)
        self.stdout.write(self.style.SUCCESS(f"Synced {saved} payment(s) from Stripe."))
