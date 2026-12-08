"""Emails to the kitchen: new paid orders and subscription changes.

Sending never blocks or breaks a payment: emails go out after the database
transaction commits, and failures are logged rather than raised.
"""
import logging

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.db import transaction
from django.template.loader import render_to_string
from django.urls import reverse

from .allergens import ALLERGENS
from .menu import MENU

logger = logging.getLogger(__name__)


def _admin_link(viewname, *args):
    return f"{settings.API_PUBLIC_URL}{reverse(viewname, args=args)}"


def _send(subject, template, context):
    recipients = settings.ORDER_ALERT_EMAILS
    if not recipients:
        logger.info("No ORDER_ALERT_EMAILS set; skipping email: %s", subject)
        return False
    message = EmailMultiAlternatives(
        subject=subject,
        body=render_to_string(f"emails/{template}.txt", context),
        to=recipients,
    )
    message.attach_alternative(render_to_string(f"emails/{template}.html", context), "text/html")
    try:
        message.send()
        return True
    except Exception:  # SMTP down, bad app password, ... the order itself is fine.
        logger.exception("Couldn't send email: %s", subject)
        return False


def _after_commit(func, *args):
    transaction.on_commit(lambda: func(*args))


def allergy_warnings(order):
    """["Ava can't have Milk: Apple Cinnamon Oats"] for this family's children."""
    meal_allergens = {item.name: set(MENU.get(item.meal_id, {}).get("allergens", [])) for item in order.items.all()}
    warnings = []
    for child in order.user.children.all():
        for meal, allergens in meal_allergens.items():
            clash = allergens & set(child.allergens or [])
            if clash:
                names = ", ".join(ALLERGENS.get(code, code) for code in sorted(clash))
                warnings.append(f"{child.name} can't have {names}: {meal}")
    return warnings


def _children(user):
    return [
        {
            "name": child.name,
            "allergens": ", ".join(ALLERGENS.get(code, code) for code in child.allergens or []),
            "notes": child.allergy_notes,
        }
        for child in user.children.all()
    ]


# --- Public API -------------------------------------------------------------------

def send_new_order_alert(order):
    items = list(order.items.all())
    meals = sum(item.quantity for item in items)
    is_pickup = order.fulfillment == order.Fulfillment.PICKUP
    place = "pickup" if is_pickup else f"delivery to {order.city or order.zip_code}"
    context = {
        "order": order,
        "items": items,
        "meals": meals,
        "warnings": allergy_warnings(order),
        "children": _children(order.user),
        "admin_url": _admin_link("admin:accounts_order_change", order.pk),
        "orders_url": _admin_link("admin:accounts_order_changelist") + "?status__exact=pending",
    }
    subject = f"New order #{order.pk}: ${order.total} paid · {meals} meal{'s' if meals != 1 else ''} · {place}"
    if context["warnings"]:
        subject = f"⚠ {subject} (allergy check)"
    return _send(subject, "new_order", context)


def send_subscription_alert(user, plan_name, started):
    context = {
        "user": user,
        "plan_name": plan_name,
        "started": started,
        "children": _children(user),
        "admin_url": _admin_link("admin:accounts_user_change", user.pk),
    }
    who = f"{user.first_name} {user.last_name}".strip() or user.email
    subject = f"{'New subscriber' if started else 'Subscription ended'}: {who} · {plan_name}"
    return _send(subject, "subscription", context)


def new_order_paid(order):
    """Call when an order has just become paid by card."""
    _after_commit(send_new_order_alert, order)


def subscription_started(user, plan_name):
    _after_commit(send_subscription_alert, user, plan_name, True)


def subscription_ended(user, plan_name):
    _after_commit(send_subscription_alert, user, plan_name, False)
