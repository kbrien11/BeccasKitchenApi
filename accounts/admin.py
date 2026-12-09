from django.contrib import admin, messages
from django.shortcuts import redirect
from django.urls import reverse
from django.contrib.auth.admin import GroupAdmin as BaseGroupAdmin
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin
from django.contrib.auth.models import Group
from unfold.admin import ModelAdmin, TabularInline
from unfold.decorators import action, display
from unfold.forms import AdminPasswordChangeForm, UserChangeForm, UserCreationForm

from .dashboard import PAYMENT_BADGES, STATUS_BADGES
from . import billing, boxes
from .menu import MENU
from .models import BoxItem, Child, Favorite, MealTasting, Order, OrderEvent, OrderItem, Payment, User, WeeklyBox
from .orders import DELIVERY_FIELDS, OrderError, change_status, mark_paid, record_field_changes


# --- Orders ---------------------------------------------------------------------

class OrderItemInline(TabularInline):
    model = OrderItem
    extra = 0
    can_delete = False
    readonly_fields = ["meal_id", "name", "unit_price", "quantity"]
    tab = True

    def has_add_permission(self, request, obj=None):
        return False


class OrderEventInline(TabularInline):
    """Read-only audit trail shown on each order."""

    model = OrderEvent
    extra = 0
    can_delete = False
    fields = ["created_at", "event_type", "from_status", "to_status", "actor", "changes", "note", "ip_address"]
    readonly_fields = fields
    verbose_name_plural = "History"
    tab = True

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(Order)
class OrderAdmin(ModelAdmin):
    list_display = ["order_number", "customer", "status_badge", "payment_badge", "fulfillment_badge", "meals", "total_display", "created_at"]
    list_display_links = ["order_number", "customer"]
    list_filter = ["status", "payment_status", "fulfillment", "created_at"]
    search_fields = ["id", "user__email", "first_name", "last_name", "address", "zip_code"]
    list_per_page = 50
    date_hierarchy = "created_at"
    readonly_fields = [
        "user",
        "subtotal",
        "delivery_fee",
        "total",
        "payment_status",
        "paid_at",
        "stripe_checkout_session_id",
        "stripe_payment_intent_id",
        "created_at",
        "updated_at",
    ]
    fieldsets = [
        ("Order", {"fields": ["user", "status", "created_at", "updated_at"]}),
        ("Pickup or delivery", {"fields": [
            "fulfillment",
            ("first_name", "last_name"),
            ("email", "phone"),
            "address",
            "apartment",
            ("city", "state", "zip_code"),
            "delivery_instructions",
        ]}),
        ("Payment", {"fields": [
            ("subtotal", "delivery_fee", "total"),
            ("payment_status", "paid_at"),
            "stripe_checkout_session_id",
            "stripe_payment_intent_id",
        ]}),
    ]
    inlines = [OrderItemInline, OrderEventInline]
    actions = ["confirm_orders", "send_out_orders", "mark_delivered", "mark_selected_paid"]

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("user").prefetch_related("items")

    @display(description="Order", ordering="id")
    def order_number(self, order):
        return f"#{order.pk}"

    @display(description="Customer", header=True)
    def customer(self, order):
        # Header display: [title, subtitle].
        return [f"{order.first_name} {order.last_name}".strip() or order.user.email, order.user.email]

    @display(description="Handoff", ordering="fulfillment", label={"Pickup": "info", "Delivery": "warning"})
    def fulfillment_badge(self, order):
        return order.get_fulfillment_display()

    @display(description="Status", ordering="status", label={key: badge[1] for key, badge in STATUS_BADGES.items()})
    def status_badge(self, order):
        return order.status, STATUS_BADGES[order.status][0]

    @display(description="Payment", ordering="payment_status", empty_value="—", label={key: badge[1] for key, badge in PAYMENT_BADGES.items()})
    def payment_badge(self, order):
        if order.status == Order.Status.CANCELLED:
            return None  # Shown as a plain dash.
        return order.payment_status, PAYMENT_BADGES[order.payment_status][0]

    @display(description="Total", ordering="total")
    def total_display(self, order):
        return f"${order.total}"

    @display(description="Meals")
    def meals(self, order):
        return sum(item.quantity for item in order.items.all())

    # One-click status changes. Each goes through change_status, so it's validated and audited.
    def _move(self, request, queryset, new_status, verb):
        moved, skipped = 0, []
        for order in queryset:
            try:
                change_status(order, new_status, actor=request.user, request=request, note="Changed in admin")
                moved += 1
            except OrderError:
                skipped.append(f"#{order.pk}")
        if moved:
            self.message_user(request, f"{verb} {moved} order(s).", messages.SUCCESS)
        if skipped:
            self.message_user(
                request,
                f"Skipped {', '.join(skipped)}: they can't move to \"{STATUS_BADGES[new_status][0]}\" from their current status.",
                messages.WARNING,
            )

    @admin.action(description="Confirm: accept selected orders")
    def confirm_orders(self, request, queryset):
        self._move(request, queryset, Order.Status.CONFIRMED, "Confirmed")

    @admin.action(description="Out for delivery")
    def send_out_orders(self, request, queryset):
        self._move(request, queryset, Order.Status.OUT_FOR_DELIVERY, "Sent out")

    @admin.action(description="Delivered")
    def mark_delivered(self, request, queryset):
        self._move(request, queryset, Order.Status.DELIVERED, "Delivered")

    @admin.action(description="Mark selected orders as paid (cash, etc.)")
    def mark_selected_paid(self, request, queryset):
        paid, skipped = 0, 0
        for order in queryset:
            try:
                mark_paid(order, actor=request.user, request=request, note="Marked paid in admin")
                paid += 1
            except OrderError:
                skipped += 1
        self.message_user(request, f"Marked {paid} order(s) as paid.")
        if skipped:
            self.message_user(request, f"Skipped {skipped} cancelled order(s).", messages.WARNING)

    def has_add_permission(self, request):
        return False  # Orders are placed through the API so they always get a "created" event.

    def has_delete_permission(self, request, obj=None):
        return False  # Keep the audit trail intact.

    def save_model(self, request, obj, form, change):
        """Route admin edits through the audited order functions instead of saving directly."""
        original = Order.objects.get(pk=obj.pk)
        before = {field: getattr(original, field) for field in DELIVERY_FIELDS}
        new_status = obj.status

        # Save field edits (but not status) first, then audit them.
        obj.status = original.status
        obj.save()
        record_field_changes(obj, before, actor=request.user, request=request, note="Edited in admin")

        if new_status != original.status:
            try:
                change_status(obj, new_status, actor=request.user, request=request, note="Changed in admin")
            except OrderError as error:
                messages.error(request, str(error))


@admin.register(OrderEvent)
class OrderEventAdmin(ModelAdmin):
    """Searchable, read-only view of the whole audit log."""

    list_display = ["created_at", "order", "event_type", "from_status", "to_status", "actor"]
    list_filter = ["event_type", "created_at"]
    search_fields = ["order__id", "actor__email"]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


# --- Families -------------------------------------------------------------------

class CustomerCreationForm(UserCreationForm):
    class Meta(UserCreationForm.Meta):
        model = User
        fields = ("email",)


class CustomerChangeForm(UserChangeForm):
    class Meta(UserChangeForm.Meta):
        model = User
        fields = "__all__"


PLAN_BADGES = {
    User.SubscriptionPlan.FREE: ("Pick & choose", "default"),
    User.SubscriptionPlan.BASIC: ("Basic weekly", "info"),
    User.SubscriptionPlan.PREMIUM: ("Premium weekly", "success"),
}


@admin.register(User)
class UserAdmin(BaseUserAdmin, ModelAdmin):
    """Parents' accounts (and staff). New customers sign up on the website."""

    form = CustomerChangeForm
    add_form = CustomerCreationForm
    change_password_form = AdminPasswordChangeForm

    list_display = ["person", "plan_badge", "weekly_delivery", "is_staff", "date_joined"]
    list_filter = ["subscription_plan", "weekly_delivery", "is_staff", "is_active", "date_joined"]
    search_fields = ["email", "first_name", "last_name"]
    ordering = ["-date_joined"]
    readonly_fields = ["stripe_customer_id", "stripe_subscription_id", "last_login", "date_joined"]
    fieldsets = [
        (None, {"fields": ["email", "password"]}),
        ("Family", {"fields": [("first_name", "last_name")]}),
        ("Plan & billing", {"fields": ["subscription_plan", "weekly_delivery", "stripe_customer_id", "stripe_subscription_id"]}),
        ("Staff access", {"classes": ["collapse"], "fields": ["is_active", "is_staff", "is_superuser", "groups"]}),
        ("Dates", {"classes": ["collapse"], "fields": ["last_login", "date_joined"]}),
    ]
    add_fieldsets = [(None, {"classes": ["wide"], "fields": ["email", "password1", "password2"]})]

    @display(description="Customer", header=True, ordering="email")
    def person(self, user):
        return [f"{user.first_name} {user.last_name}".strip() or user.email, user.email]

    @display(description="Plan", ordering="subscription_plan", label={key: badge[1] for key, badge in PLAN_BADGES.items()})
    def plan_badge(self, user):
        return user.subscription_plan, PLAN_BADGES[user.subscription_plan][0]


admin.site.unregister(Group)


@admin.register(Group)
class GroupAdmin(BaseGroupAdmin, ModelAdmin):
    pass


@admin.register(Favorite)
class FavoriteAdmin(ModelAdmin):
    list_display = ["user", "meal_id", "created_at"]
    search_fields = ["user__email"]


class MealTastingInline(TabularInline):
    model = MealTasting
    extra = 0
    fields = ["tried_on", "meal_id", "reaction", "note"]


@admin.register(Child)
class ChildAdmin(ModelAdmin):
    list_display = ["name", "user", "allergens", "created_at"]
    search_fields = ["name", "user__email"]
    inlines = [MealTastingInline]


# --- Weekly boxes -----------------------------------------------------------------

class BoxItemInline(TabularInline):
    model = BoxItem
    extra = 0
    fields = ["meal", "quantity", "picked_by"]
    readonly_fields = ["meal"]

    @display(description="Meal")
    def meal(self, item):
        return MENU.get(item.meal_id, {}).get("name", f"Meal {item.meal_id}")


@admin.register(WeeklyBox)
class WeeklyBoxAdmin(ModelAdmin):
    list_display = ["customer", "week_start", "plan", "handoff", "filled", "state_badge"]
    list_filter = ["week_start", "plan", "fulfillment", "skipped"]
    search_fields = ["user__email", "user__first_name", "user__last_name"]
    date_hierarchy = "week_start"
    readonly_fields = ["user", "week_start", "skip_credit_id", "finalized_at", "created_at", "updated_at"]
    fields = ["user", "week_start", "plan", "meals", "fulfillment", "skipped", "skip_credit_id", "finalized_at"]
    inlines = [BoxItemInline]
    actions = ["fill_with_picks"]

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("user").prefetch_related("items")

    @display(description="Customer", header=True)
    def customer(self, box):
        return [f"{box.user.first_name} {box.user.last_name}".strip() or box.user.email, box.user.email]

    @display(description="Handoff", label={"Pickup": "info", "Delivery": "warning"})
    def handoff(self, box):
        return box.get_fulfillment_display()

    @display(description="Meals")
    def filled(self, box):
        return f"{sum(item.quantity for item in box.items.all())} / {box.meals}"

    @display(description="State", label={"Skipped": "danger", "Locked in": "success", "Open": "info"})
    def state_badge(self, box):
        if box.skipped:
            return "Skipped"
        return "Locked in" if boxes.is_locked(box.week_start) else "Open"

    @admin.action(description="Fill empty slots with Becca's picks")
    def fill_with_picks(self, request, queryset):
        filled = 0
        for box in queryset.filter(skipped=False):
            boxes.fill_with_picks(box)
            filled += 1
        self.message_user(request, f"Filled {filled} box(es).")

    def has_add_permission(self, request):
        return False  # Boxes are started by subscribers from the app.


# --- Money ----------------------------------------------------------------------

@admin.register(Payment)
class PaymentAdmin(ModelAdmin):
    """Read-only ledger of what's come in through Stripe. Rows arrive by webhook or "Sync from Stripe"."""

    list_display = ["paid_at", "customer", "kind_badge", "description", "amount", "refunded", "fee", "net_display", "mode"]
    list_filter = ["kind", "livemode", "paid_at"]
    search_fields = ["description", "user__email", "user__first_name", "user__last_name", "stripe_charge_id"]
    date_hierarchy = "paid_at"
    readonly_fields = [
        "paid_at", "kind", "user", "order", "description", "amount", "refunded", "fee", "net_display",
        "livemode", "stripe_charge_id", "created_at", "updated_at",
    ]
    fields = readonly_fields
    actions_list = ["sync_from_stripe"]

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("user")

    @display(description="Customer", header=True)
    def customer(self, payment):
        if payment.user is None:
            return ["Unknown", ""]
        return [f"{payment.user.first_name} {payment.user.last_name}".strip() or payment.user.email, payment.user.email]

    @display(description="Type", label={"Weekly plan": "success", "One-time order": "info"})
    def kind_badge(self, payment):
        return payment.get_kind_display()

    @display(description="You keep")
    def net_display(self, payment):
        return payment.net

    @display(description="Mode", label={"Live": "success", "Test": "warning"})
    def mode(self, payment):
        return "Live" if payment.livemode else "Test"

    @action(description="Sync from Stripe", icon="sync", url_path="sync-from-stripe")
    def sync_from_stripe(self, request):
        try:
            saved = billing.sync_payments()
            self.message_user(request, f"Synced {saved} payment(s) from Stripe.")
        except Exception as error:  # Shown to Becca instead of a server error page.
            self.message_user(request, f"Couldn't reach Stripe: {error}", messages.ERROR)
        return redirect(reverse("admin:accounts_payment_changelist"))

    def has_add_permission(self, request):
        return False  # Payments come from Stripe.

    def has_change_permission(self, request, obj=None):
        return False


# Header text on the admin home page (default: "Site administration").
admin.site.index_title = "Kitchen dashboard"
