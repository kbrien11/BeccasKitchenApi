"""Send the latest order as a sample alert, to check the Gmail settings:

    python manage.py send_test_alert
"""
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from accounts.models import Order
from accounts.notifications import send_new_order_alert


class Command(BaseCommand):
    help = "Email the most recent order as a sample new-order alert."

    def handle(self, *args, **options):
        if not settings.ORDER_ALERT_EMAILS:
            raise CommandError("Set GMAIL_ADDRESS and GMAIL_APP_PASSWORD (and optionally ORDER_ALERT_EMAILS) first.")
        order = Order.objects.order_by("-created_at").first()
        if order is None:
            raise CommandError("There are no orders yet to use as a sample.")
        if not send_new_order_alert(order):
            raise CommandError("Sending failed. Check the app password, and that 2-Step Verification is on.")
        self.stdout.write(self.style.SUCCESS(f"Sent order #{order.pk} to {', '.join(settings.ORDER_ALERT_EMAILS)}."))
