"""Stripe payments: one-time orders and weekly plan subscriptions.

Customers pay on Stripe's hosted Checkout page, so card details never reach this server.
A payment is recorded when Stripe tells us it succeeded, either through the webhook
(the reliable path) or when the customer lands back on the site (so local testing works
without a webhook). Both paths call `fulfill_checkout_session`, which is idempotent.
"""
import logging
from decimal import Decimal

import stripe
from django.conf import settings
from django.db import transaction

from .models import Order, User
from . import notifications
from .orders import OrderError, mark_paid

logger = logging.getLogger(__name__)

CURRENCY = "usd"

# Weekly plan prices. Keep in sync with the UI's src/data/plans.ts.
PLANS = {
    User.SubscriptionPlan.BASIC: {"name": "Basic weekly box (10 containers)", "weekly_price": Decimal("45.00")},
    User.SubscriptionPlan.PREMIUM: {"name": "Premium weekly box (15 containers)", "weekly_price": Decimal("65.00")},
}

# Subscription statuses that mean the customer is no longer being billed.
ENDED_STATUSES = {"canceled", "incomplete_expired", "unpaid"}


class BillingError(Exception):
    pass


class BillingNotConfigured(BillingError):
    pass


def enabled():
    return bool(settings.STRIPE_SECRET_KEY)


def _key():
    if not enabled():
        raise BillingNotConfigured("Payments aren't set up yet.")
    return settings.STRIPE_SECRET_KEY


def _plain(obj):
    """Stripe objects -> plain dicts (they aren't dicts in stripe-python 13+)."""
    return obj.to_dict() if hasattr(obj, "to_dict") else obj


def _cents(amount):
    return int((Decimal(amount) * 100).quantize(Decimal("1")))


def frontend_origin(request):
    """Where Stripe sends the customer back to: the site they came from, if we trust it."""
    origin = (request.headers.get("Origin") or "").rstrip("/")
    trusted = settings.CORS_ALLOWED_ORIGINS
    if origin in trusted:
        return origin
    return trusted[0]


def _customer_kwargs(user):
    if user.stripe_customer_id:
        return {"customer": user.stripe_customer_id}
    return {"customer_email": user.email}


# --- One-time orders ----------------------------------------------------------

def order_checkout_url(order, request):
    """Create a Checkout session for an unpaid order and return the URL to send the customer to."""
    if order.status == Order.Status.CANCELLED:
        raise BillingError("This order was cancelled.")
    if order.payment_status == Order.PaymentStatus.PAID:
        raise BillingError("This order is already paid.")

    line_items = [
        {
            "quantity": item.quantity,
            "price_data": {
                "currency": CURRENCY,
                "unit_amount": _cents(item.unit_price),
                "product_data": {"name": item.name},
            },
        }
        for item in order.items.all()
    ]
    if order.delivery_fee > 0:
        line_items.append({
            "quantity": 1,
            "price_data": {
                "currency": CURRENCY,
                "unit_amount": _cents(order.delivery_fee),
                "product_data": {"name": "Local delivery"},
            },
        })

    origin = frontend_origin(request)
    session = stripe.checkout.Session.create(
        api_key=_key(),
        mode="payment",
        line_items=line_items,
        client_reference_id=str(order.pk),
        metadata={"kind": "order", "order_id": str(order.pk), "user_id": str(order.user_id)},
        payment_intent_data={"metadata": {"order_id": str(order.pk)}},
        success_url=f"{origin}/orders/{order.pk}?checkout=success&session_id={{CHECKOUT_SESSION_ID}}",
        cancel_url=f"{origin}/orders/{order.pk}?checkout=cancelled",
        **_customer_kwargs(order.user),
    )
    session = _plain(session)

    Order.objects.filter(pk=order.pk).update(stripe_checkout_session_id=session["id"])
    return session["url"]


# --- Weekly plans -------------------------------------------------------------

def _plan_product(plan):
    """The Stripe product for a plan, created on first use (fixed ids, so it's found again later)."""
    product_id = f"bk_plan_{plan}"
    try:
        stripe.Product.retrieve(product_id, api_key=_key())
    except stripe.InvalidRequestError:
        stripe.Product.create(id=product_id, name=PLANS[plan]["name"], api_key=_key())
    return product_id


def _plan_price_data(plan):
    return {
        "currency": CURRENCY,
        "product": _plan_product(plan),
        "unit_amount": _cents(PLANS[plan]["weekly_price"]),
        "recurring": {"interval": "week"},
    }


def start_plan_change(user, plan, request):
    """Move a user onto a paid weekly plan.

    Returns {"url": ...} when they need to pay on Stripe first, or {"user": user}
    when an existing subscription was switched to the new plan directly.
    """
    if plan not in PLANS:
        raise BillingError("Choose the Basic or Premium plan.")

    if user.stripe_subscription_id:
        subscription = _plain(stripe.Subscription.retrieve(user.stripe_subscription_id, api_key=_key()))
        if subscription["status"] not in ENDED_STATUSES:
            if user.subscription_plan == plan:
                return {"user": user}
            # Swap the plan on the existing subscription; Stripe prorates the difference.
            item_id = subscription["items"]["data"][0]["id"]
            stripe.Subscription.modify(
                user.stripe_subscription_id,
                api_key=_key(),
                items=[{"id": item_id, "price_data": _plan_price_data(plan)}],
                metadata={"user_id": str(user.pk), "plan": plan},
                proration_behavior="create_prorations",
            )
            user.subscription_plan = plan
            user.save(update_fields=["subscription_plan"])
            notifications.subscription_started(user, f"{PLANS[plan]['name']} (switched plans)")
            return {"user": user}

    origin = frontend_origin(request)
    session = _plain(stripe.checkout.Session.create(
        api_key=_key(),
        mode="subscription",
        line_items=[{"quantity": 1, "price_data": _plan_price_data(plan)}],
        client_reference_id=str(user.pk),
        metadata={"kind": "subscription", "user_id": str(user.pk), "plan": plan},
        subscription_data={"metadata": {"user_id": str(user.pk), "plan": plan}},
        success_url=f"{origin}/plans?checkout=success&session_id={{CHECKOUT_SESSION_ID}}",
        cancel_url=f"{origin}/plans?checkout=cancelled",
        **_customer_kwargs(user),
    ))
    return {"url": session["url"]}


def cancel_subscription(user):
    """Stop billing right away and move the user to the free plan."""
    if user.stripe_subscription_id and enabled():
        try:
            stripe.Subscription.cancel(user.stripe_subscription_id, api_key=_key())
        except stripe.InvalidRequestError:
            logger.warning("Subscription %s was already gone in Stripe", user.stripe_subscription_id)
    ended_plan = PLANS.get(user.subscription_plan)
    user.stripe_subscription_id = ""
    user.subscription_plan = User.SubscriptionPlan.FREE
    user.save(update_fields=["stripe_subscription_id", "subscription_plan"])
    if ended_plan:
        notifications.subscription_ended(user, ended_plan["name"])
    return user


# --- Recording payments ---------------------------------------------------------

def retrieve_session(session_id):
    return _plain(stripe.checkout.Session.retrieve(session_id, api_key=_key()))


@transaction.atomic
def fulfill_checkout_session(session):
    """Record a completed Checkout session. Safe to call more than once for the same session."""
    metadata = session.get("metadata") or {}
    kind = metadata.get("kind")

    if kind == "order":
        if session.get("payment_status") != "paid":
            return None
        order = Order.objects.filter(pk=metadata.get("order_id"), user_id=metadata.get("user_id")).first()
        if order is None:
            logger.error("Stripe session %s points at an unknown order", session.get("id"))
            return None
        payment_intent = session.get("payment_intent") or ""
        Order.objects.filter(pk=order.pk).update(
            stripe_checkout_session_id=session["id"],
            stripe_payment_intent_id=payment_intent if isinstance(payment_intent, str) else payment_intent.get("id", ""),
        )
        if session.get("customer") and not order.user.stripe_customer_id:
            User.objects.filter(pk=order.user_id).update(stripe_customer_id=session["customer"])
        try:
            order = mark_paid(order, note=f"Paid by card via Stripe ({session['id']})")
            if getattr(order, "just_paid", False):  # Not when the webhook and the return page both report it.
                notifications.new_order_paid(order)
            return order
        except OrderError:
            # Paid for an order that was cancelled meanwhile: needs a refund by hand.
            logger.error("Order %s was paid in Stripe after being cancelled; refund it", order.pk)
            return None

    if kind == "subscription":
        if session.get("status") != "complete":
            return None
        user = User.objects.select_for_update().filter(pk=metadata.get("user_id")).first()
        plan = metadata.get("plan")
        if user is None or plan not in PLANS:
            logger.error("Stripe session %s has bad subscription metadata", session.get("id"))
            return None
        subscription = session.get("subscription") or ""
        subscription_id = subscription if isinstance(subscription, str) else subscription.get("id", "")

        old_subscription = user.stripe_subscription_id
        if old_subscription and old_subscription != subscription_id:
            try:  # Never bill twice: end any earlier subscription.
                stripe.Subscription.cancel(old_subscription, api_key=_key())
            except stripe.InvalidRequestError:
                pass

        is_new = subscription_id != old_subscription
        user.stripe_customer_id = session.get("customer") or user.stripe_customer_id
        user.stripe_subscription_id = subscription_id
        user.subscription_plan = plan
        user.save(update_fields=["stripe_customer_id", "stripe_subscription_id", "subscription_plan"])
        if is_new:
            notifications.subscription_started(user, PLANS[plan]["name"])
        return user

    return None


def handle_subscription_change(subscription):
    """Webhook: a subscription was cancelled or stopped being paid in Stripe -> free plan."""
    user = User.objects.filter(stripe_subscription_id=subscription.get("id")).first()
    if user is None:
        return None
    if subscription.get("status") in ENDED_STATUSES:
        ended_plan = PLANS.get(user.subscription_plan)
        if ended_plan:
            notifications.subscription_ended(user, ended_plan["name"])
        user.stripe_subscription_id = ""
        user.subscription_plan = User.SubscriptionPlan.FREE
        user.save(update_fields=["stripe_subscription_id", "subscription_plan"])
    return user


def handle_webhook(payload, signature):
    """Verify and process a Stripe webhook. Raises ValueError/SignatureVerificationError if it's not genuine."""
    if not settings.STRIPE_WEBHOOK_SECRET:
        raise BillingNotConfigured("STRIPE_WEBHOOK_SECRET isn't set.")
    event = _plain(stripe.Webhook.construct_event(payload, signature, settings.STRIPE_WEBHOOK_SECRET))
    obj = event["data"]["object"]

    if event["type"] in ("checkout.session.completed", "checkout.session.async_payment_succeeded"):
        fulfill_checkout_session(obj)
    elif event["type"] in ("customer.subscription.deleted", "customer.subscription.updated"):
        handle_subscription_change(obj)
    return event["type"]
