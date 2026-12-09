"""Numbers for the admin home page and sidebar (django-unfold callbacks, see settings.UNFOLD)."""
from datetime import datetime, time, timedelta
from decimal import Decimal

from django.conf import settings
from django.db.models import Count, F, Sum
from django.db.models.functions import TruncMonth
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
    payments = _payments()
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


def _payments():
    """Payments for the Stripe mode in use: test numbers until the live key is set, then only real money."""
    return Payment.objects.filter(livemode=settings.STRIPE_SECRET_KEY.startswith("sk_live_"))


def total_made(at=None, months=6):
    """All-time money kept (after refunds and Stripe fees), its split, and the last few months for a bar chart."""
    payments = _payments()
    net = F("amount") - F("refunded") - F("fee")
    totals = payments.aggregate(net=Sum(net), count=Count("id"))
    by_kind = dict(payments.values_list("kind").annotate(t=Sum(net)).values_list("kind", "t"))
    first = payments.order_by("paid_at").values_list("paid_at", flat=True).first()

    local = timezone.localtime(at or timezone.now(), boxes.KITCHEN_TZ)
    month_starts = []
    year, month = local.year, local.month
    for _ in range(months):
        month_starts.append(datetime(year, month, 1, tzinfo=boxes.KITCHEN_TZ))
        year, month = (year, month - 1) if month > 1 else (year - 1, 12)
    month_starts.reverse()
    per_month = {
        row["month"].date(): row["t"]
        for row in payments.filter(paid_at__gte=month_starts[0])
        .annotate(month=TruncMonth("paid_at", tzinfo=boxes.KITCHEN_TZ))
        .values("month")
        .annotate(t=Sum(net))
    }
    values = [per_month.get(start.date()) or Decimal("0") for start in month_starts]
    peak = max(values + [Decimal("0")]) or Decimal("1")
    return {
        "net": _money(totals["net"]),
        "count": totals["count"],
        "plans": _money(by_kind.get(Payment.Kind.SUBSCRIPTION)),
        "orders": _money(by_kind.get(Payment.Kind.ORDER)),
        "since": first,
        "months": [
            {
                "label": start.strftime("%b"),
                "value": _money(value),
                "percent": int(max(value, Decimal("0")) / peak * 100),
                "current": i == len(values) - 1,
            }
            for i, (start, value) in enumerate(zip(month_starts, values))
        ],
    }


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
        "total_made": total_made(),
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
