"""Numbers for the admin home page and sidebar (django-unfold callbacks, see settings.UNFOLD)."""
from datetime import datetime, time, timedelta
from decimal import Decimal

from django.conf import settings
from django.db.models import Count, Sum
from django.urls import reverse
from django.utils import timezone

from . import boxes
from .models import Child, Order, Payment, User


# Badge colours (Unfold label types), shared with the order admin.
STATUS_BADGES = {
    Order.Status.PENDING: ("Awaiting confirmation", "warning"),
    Order.Status.CONFIRMED: ("Confirmed", "info"),
    Order.Status.OUT_FOR_DELIVERY: ("Out for delivery", "primary"),
    Order.Status.DELIVERED: ("Delivered", "success"),
    Order.Status.CANCELLED: ("Cancelled", "danger"),
}
PAYMENT_BADGES = {
    Order.PaymentStatus.PAID: ("Paid", "success"),
    Order.PaymentStatus.UNPAID: ("Payment due", "warning"),
}


def _money(amount):
    return f"${(amount or Decimal('0')).quantize(Decimal('0.01')):,}"


def earnings(at=None):
    """Money in by period, from the Payment ledger. Only live payments once the live Stripe key is in use."""
    local = timezone.localtime(at or timezone.now(), boxes.KITCHEN_TZ)
    today = local.date()
    start_of = lambda day: datetime.combine(day, time.min, tzinfo=boxes.KITCHEN_TZ)  # noqa: E731
    periods = [
        ("This week", start_of(today - timedelta(days=today.weekday()))),
        ("This month", start_of(today.replace(day=1))),
        ("This year", start_of(today.replace(month=1, day=1))),
        ("All time", None),
    ]
    payments = Payment.objects.filter(livemode=settings.STRIPE_SECRET_KEY.startswith("sk_live_"))
    rows = []
    for label, since in periods:
        scope = payments.filter(paid_at__gte=since) if since else payments
        totals = scope.aggregate(amount=Sum("amount"), refunded=Sum("refunded"), fee=Sum("fee"), count=Count("id"))
        by_kind = dict(scope.values_list("kind").annotate(t=Sum("amount")).values_list("kind", "t"))
        amount, refunded, fee = (totals[k] or Decimal("0") for k in ("amount", "refunded", "fee"))
        rows.append({
            "label": label,
            "count": totals["count"],
            "plans": _money(by_kind.get(Payment.Kind.SUBSCRIPTION)),
            "orders": _money(by_kind.get(Payment.Kind.ORDER)),
            "refunded": _money(refunded),
            "fee": _money(fee),
            "net": _money(amount - refunded - fee),
            "net_value": amount - refunded - fee,
        })
    return rows


def awaiting_badge(request):
    """Sidebar badge: how many new orders need Becca to accept them."""
    count = Order.objects.filter(status=Order.Status.PENDING).count()
    return count or None


def environment_callback(request):
    """Small label in the header so it's obvious which site you're changing."""
    if settings.DEBUG:
        return ["Local", "info"]
    if settings.STRIPE_SECRET_KEY.startswith("sk_test_"):
        return ["Test payments", "warning"]
    return None


def dashboard_callback(request, context):
    orders_url = reverse("admin:accounts_order_changelist")
    open_orders = Order.objects.exclude(status=Order.Status.CANCELLED)

    by_status = dict(Order.objects.values_list("status").annotate(n=Count("id")).values_list("status", "n"))
    unpaid = open_orders.filter(payment_status=Order.PaymentStatus.UNPAID)
    plans = dict(User.objects.values_list("subscription_plan").annotate(n=Count("id")).values_list("subscription_plan", "n"))

    money = earnings()
    payments_url = reverse("admin:accounts_payment_changelist")

    context.update({
        "earnings": money,
        "payments_url": payments_url,
        "earnings_test_mode": not settings.STRIPE_SECRET_KEY.startswith("sk_live_"),
        "kitchen_stats": [
            {
                "title": "Awaiting confirmation",
                "value": by_status.get(Order.Status.PENDING, 0),
                "note": "New orders to accept",
                "href": f"{orders_url}?status__exact={Order.Status.PENDING}",
                "icon": "notifications_active",
            },
            {
                "title": "To cook & pack",
                "value": by_status.get(Order.Status.CONFIRMED, 0),
                "note": "Confirmed, not yet sent out",
                "href": f"{orders_url}?status__exact={Order.Status.CONFIRMED}",
                "icon": "skillet",
            },
            {
                "title": "Out for delivery",
                "value": by_status.get(Order.Status.OUT_FOR_DELIVERY, 0),
                "note": "Mark delivered when dropped off",
                "href": f"{orders_url}?status__exact={Order.Status.OUT_FOR_DELIVERY}",
                "icon": "local_shipping",
            },
        ],
        "money_stats": [
            {
                "title": "Made this week",
                "value": money[0]["net"],
                "note": "Since Monday, after refunds and Stripe fees",
                "href": payments_url,
                "icon": "payments",
            },
            {
                "title": "Payment due",
                "value": _money(unpaid.aggregate(t=Sum("total"))["t"]),
                "note": f"Across {unpaid.count()} unpaid order(s)",
                "href": f"{orders_url}?payment_status__exact={Order.PaymentStatus.UNPAID}",
                "icon": "pending_actions",
            },
            {
                "title": "Weekly subscribers",
                "value": plans.get(User.SubscriptionPlan.BASIC, 0) + plans.get(User.SubscriptionPlan.PREMIUM, 0),
                "note": (
                    f"{plans.get(User.SubscriptionPlan.BASIC, 0)} Basic · "
                    f"{plans.get(User.SubscriptionPlan.PREMIUM, 0)} Premium · "
                    f"{Child.objects.count()} little ones"
                ),
                "href": reverse("admin:accounts_user_changelist") + "?subscription_plan__in=basic,premium",
                "icon": "autorenew",
            },
        ],
        "kitchen_week": boxes.kitchen_week(),
        "boxes_url": reverse("admin:accounts_weeklybox_changelist"),
        "recent_orders": [
            {
                "order": order,
                "href": reverse("admin:accounts_order_change", args=[order.pk]),
                "meals": sum(item.quantity for item in order.items.all()),
                "status": STATUS_BADGES[order.status],
                "payment": PAYMENT_BADGES[order.payment_status],
            }
            for order in Order.objects.select_related("user").prefetch_related("items")[:8]
        ],
    })
    return context
