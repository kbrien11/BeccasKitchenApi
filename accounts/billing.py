"""Stripe payments: one-time orders and weekly plan subscriptions.

Customers pay on Stripe's hosted Checkout page, so card details never reach this server.
A payment is recorded when Stripe tells us it succeeded, either through the webhook
(the reliable path) or when the customer lands back on the site (so local testing works
without a webhook). Both paths call `fulfill_checkout_session`, which is idempotent.
"""
import logging
from datetime import datetime, timezone as dt_timezone
from decimal import Decimal

import stripe
from django.conf import settings
from django.db import transaction

from .menu import PLAN_DELIVERY_FEE
from .models import Order, Payment, User
from . import notifications
from .orders import OrderError, mark_paid

logger = logging.getLogger(__name__)

CURRENCY = "usd"

# Weekly plan prices. Keep in sync with the UI's src/data/plans.ts.
PLANS = {
    User.SubscriptionPlan.BASIC: {"name": "Basic weekly box (12 meals)", "weekly_price": Decimal("84.00")},
    User.SubscriptionPlan.PREMIUM: {"name": "Premium weekly box (20 meals)", "weekly_price": Decimal("129.00")},
}


def plan_name(plan, delivery=False):
    name = PLANS[plan]["name"]
    return f"{name} + weekly delivery" if delivery else f"{name}, pickup"


def plan_weekly_price(plan, delivery=False):
    return PLANS[plan]["weekly_price"] + (PLAN_DELIVERY_FEE if delivery else Decimal("0.00"))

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

def _plan_product(plan, delivery=False):
    """The Stripe product for a plan, created on first use (fixed ids, so it's found again later)."""
    product_id = f"bk_plan_{plan}_delivery" if delivery else f"bk_plan_{plan}"
    try:
        stripe.Product.retrieve(product_id, api_key=_key())
    except stripe.InvalidRequestError:
        stripe.Product.create(id=product_id, name=plan_name(plan, delivery), api_key=_key())
    return product_id


def _plan_price_data(plan, delivery=False):
    return {
        "currency": CURRENCY,
        "product": _plan_product(plan, delivery),
        "unit_amount": _cents(plan_weekly_price(plan, delivery)),
        "recurring": {"interval": "week"},
    }


def _plan_metadata(user, plan, delivery):
    return {"user_id": str(user.pk), "plan": plan, "delivery": "1" if delivery else "0"}


def start_plan_change(user, plan, request, delivery=False):
    """Move a user onto a paid weekly plan, picked up (default) or delivered for PLAN_DELIVERY_FEE more.

    Returns {"url": ...} when they need to pay on Stripe first, or {"user": user}
    when an existing subscription was switched to the new plan directly.
    """
    if plan not in PLANS:
        raise BillingError("Choose the Basic or Premium plan.")

    if user.stripe_subscription_id:
        subscription = _plain(stripe.Subscription.retrieve(user.stripe_subscription_id, api_key=_key()))
        if subscription["status"] not in ENDED_STATUSES:
            if user.subscription_plan == plan and user.weekly_delivery == delivery:
                return {"user": user}
            # Swap the plan (or pickup/delivery) on the existing subscription; Stripe prorates the difference.
            item_id = subscription["items"]["data"][0]["id"]
            stripe.Subscription.modify(
                user.stripe_subscription_id,
                api_key=_key(),
                items=[{"id": item_id, "price_data": _plan_price_data(plan, delivery)}],
                metadata=_plan_metadata(user, plan, delivery),
                proration_behavior="create_prorations",
            )
            user.subscription_plan = plan
            user.weekly_delivery = delivery
            user.save(update_fields=["subscription_plan", "weekly_delivery"])
            notifications.subscription_started(user, f"{plan_name(plan, delivery)} (switched plans)")
            return {"user": user}

    origin = frontend_origin(request)
    session = _plain(stripe.checkout.Session.create(
        api_key=_key(),
        mode="subscription",
        line_items=[{"quantity": 1, "price_data": _plan_price_data(plan, delivery)}],
        client_reference_id=str(user.pk),
        metadata={"kind": "subscription", **_plan_metadata(user, plan, delivery)},
        subscription_data={"metadata": _plan_metadata(user, plan, delivery)},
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
    user.weekly_delivery = False
    user.save(update_fields=["stripe_subscription_id", "subscription_plan", "weekly_delivery"])
    _drop_open_boxes(user)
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
        delivery = metadata.get("delivery") == "1"
        user.subscription_plan = plan
        user.weekly_delivery = delivery
        user.save(update_fields=["stripe_customer_id", "stripe_subscription_id", "subscription_plan", "weekly_delivery"])
        if is_new:
            notifications.subscription_started(user, plan_name(plan, delivery))
        return user

    return None


def handle_subscription_change(subscription):
    """Webhook: a subscription was cancelled or stopped being paid in Stripe -> free plan."""
    user = User.objects.filter(stripe_subscription_id=subscription.get("id")).first()
    if user is None:
        return None
    if subscription.get("status") in ENDED_STATUSES:
        if user.subscription_plan in PLANS:
            notifications.subscription_ended(user, plan_name(user.subscription_plan, user.weekly_delivery))
        user.stripe_subscription_id = ""
        user.subscription_plan = User.SubscriptionPlan.FREE
        user.weekly_delivery = False
        user.save(update_fields=["stripe_subscription_id", "subscription_plan", "weekly_delivery"])
        _drop_open_boxes(user)
    return user


def _drop_open_boxes(user):
    from . import boxes  # boxes imports this module

    boxes.drop_open_boxes(user)


def _skip_credit_amount(box):
    return _cents(plan_weekly_price(box.plan, box.fulfillment == "delivery"))


def credit_skipped_week(box):
    """Credit a skipped week's price to the customer's Stripe balance (taken off their next charge).

    Returns the balance transaction id, or "" when there's no Stripe customer to credit.
    """
    if not enabled() or not box.user.stripe_customer_id:
        return ""
    transaction_ = _plain(stripe.Customer.create_balance_transaction(
        box.user.stripe_customer_id,
        api_key=_key(),
        amount=-_skip_credit_amount(box),
        currency=CURRENCY,
        description=f"Skipped the week of {box.week_start:%b %-d}",
        metadata={"box_id": str(box.pk), "kind": "skip"},
    ))
    return transaction_["id"]


def reverse_skip_credit(box):
    """Un-skipping: take back the credit given for the week."""
    if not enabled() or not box.user.stripe_customer_id:
        return
    stripe.Customer.create_balance_transaction(
        box.user.stripe_customer_id,
        api_key=_key(),
        amount=_skip_credit_amount(box),
        currency=CURRENCY,
        description=f"Un-skipped the week of {box.week_start:%b %-d}",
        metadata={"box_id": str(box.pk), "kind": "unskip"},
    )


# --- Money in (the Payment ledger) ---------------------------------------------

CHARGE_EXPAND = ["balance_transaction", "payment_intent"]


def _dollars(cents):
    return (Decimal(cents or 0) / 100).quantize(Decimal("0.01"))


def _id(value):
    return value if isinstance(value, str) or value is None else value.get("id")


@transaction.atomic
def record_charge(charge):
    """Save (or update) one Stripe charge in the Payment ledger. Safe to call any number of times.

    `charge` should have balance_transaction and payment_intent expanded (see CHARGE_EXPAND), so we
    get Stripe's fee and the order it paid for; without them the row is saved and filled in later.
    """
    if charge.get("status") != "succeeded":
        return None

    intent = charge.get("payment_intent")
    metadata = (intent.get("metadata") if isinstance(intent, dict) else None) or charge.get("metadata") or {}
    order = Order.objects.filter(pk=metadata.get("order_id")).first() if metadata.get("order_id") else None
    if order is None and _id(intent):
        order = Order.objects.filter(stripe_payment_intent_id=_id(intent)).first()

    if order is not None:
        kind, user, description = Payment.Kind.ORDER, order.user, f"Order #{order.pk}"
    else:
        # Every other charge on this account comes from a weekly plan.
        kind = Payment.Kind.SUBSCRIPTION
        user = User.objects.filter(stripe_customer_id=_id(charge.get("customer"))).first() if charge.get("customer") else None
        description = charge.get("description") or "Weekly plan"

    values = {
        "kind": kind,
        "user": user,
        "order": order,
        "description": description[:255],
        "amount": _dollars(charge.get("amount")),
        "refunded": _dollars(charge.get("amount_refunded")),
        "livemode": bool(charge.get("livemode")),
        "paid_at": datetime.fromtimestamp(charge["created"], tz=dt_timezone.utc),
    }
    balance = charge.get("balance_transaction")
    if isinstance(balance, dict):  # Not expanded (or not ready yet): keep the fee we already have.
        values["fee"] = _dollars(balance.get("fee"))
    payment, _ = Payment.objects.update_or_create(stripe_charge_id=charge["id"], defaults=values)
    return payment


def refresh_charge(charge_id):
    """Fetch a charge with its fee and order details, then record it."""
    return record_charge(_plain(stripe.Charge.retrieve(charge_id, api_key=_key(), expand=CHARGE_EXPAND)))


def sync_payments(since=None):
    """Pull charges from Stripe into the ledger (catches anything a webhook missed). Returns how many were saved."""
    params = {"limit": 100, "expand": [f"data.{field}" for field in CHARGE_EXPAND], "api_key": _key()}
    if since is not None:
        params["created"] = {"gte": int(since.timestamp())}
    saved = 0
    for charge in stripe.Charge.list(**params).auto_paging_iter():
        if record_charge(_plain(charge)):
            saved += 1
    return saved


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
    elif event["type"] in ("charge.succeeded", "charge.refunded", "charge.updated"):
        # Re-fetch so Stripe's fee and the order details come along (the event doesn't include them).
        refresh_charge(obj["id"])
    return event["type"]
