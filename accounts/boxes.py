"""Weekly boxes: what's in each subscriber's box, and until when it can change.

The rhythm (kitchen time, America/New_York):
- Boxes are picked up or delivered on Thursday.
- Changes close the Sunday before at 8pm. After that the box is "locked in": any empty
  slots are filled with Becca's picks and that's what gets cooked.

Plans:
- Basic: Becca builds the box (age- and allergy-appropriate picks); the parent can swap
  up to BASIC_SWAPS meals for ones they choose.
- Premium: the parent chooses every meal; whatever is left empty at the cutoff becomes Becca's picks.
"""
from collections import Counter
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.db import transaction
from django.utils import timezone

from . import billing
from .menu import MENU
from .models import BoxItem, Order, User, WeeklyBox

KITCHEN_TZ = ZoneInfo("America/New_York")
PICKUP_WEEKDAY = 3  # Thursday (Monday is 0)
CUTOFF_TIME = time(20, 0)  # Sunday 8pm before the box's week
BASIC_SWAPS = 3

# Meals per box for each weekly plan (mirrors src/data/plans.ts).
PLAN_MEALS = {User.SubscriptionPlan.BASIC: 12, User.SubscriptionPlan.PREMIUM: 20}

PARENT = BoxItem.PickedBy.PARENT
BECCA = BoxItem.PickedBy.BECCA


class BoxError(Exception):
    """Something the parent can fix; the message is shown to them."""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def now():
    """Current time (a function so tests can move the clock)."""
    return timezone.now()


# --- The weekly calendar -----------------------------------------------------------


def week_start_for(day):
    return day - timedelta(days=day.weekday())


def pickup_date(week_start):
    return week_start + timedelta(days=PICKUP_WEEKDAY)


def cutoff_for(week_start):
    return datetime.combine(week_start - timedelta(days=1), CUTOFF_TIME, tzinfo=KITCHEN_TZ)


def upcoming_week(at=None):
    """The next box to be handed out: this week's until its Thursday is over, then next week's."""
    today = (at or now()).astimezone(KITCHEN_TZ).date()
    start = week_start_for(today)
    return start if today <= pickup_date(start) else start + timedelta(days=7)


def bookable_weeks(at=None):
    """The weeks a parent can look at: the upcoming box and the one after it."""
    first = upcoming_week(at)
    return [first, first + timedelta(days=7)]


def is_locked(week_start, at=None):
    return (at or now()) >= cutoff_for(week_start)


# --- Becca's picks -------------------------------------------------------------------


def _months_old(born, on):
    months = (on.year - born.year) * 12 + on.month - born.month
    return months - 1 if on.day < born.day else months


def eligible_meals(user, week_start):
    """Meals Becca can pick for this family: none with their kids' allergens, and suited to the youngest."""
    kids = list(user.children.all())
    blocked = {code for kid in kids for code in kid.allergens}
    safe = [meal_id for meal_id, meal in MENU.items() if not blocked.intersection(meal["allergens"])]
    ages = [_months_old(kid.birth_date, pickup_date(week_start)) for kid in kids if kid.birth_date]
    if not ages or not safe:
        return safe
    youngest = min(ages)
    for_age = [meal_id for meal_id in safe if MENU[meal_id]["min_age_months"] <= youngest]
    if for_age:
        return for_age
    # Younger than every meal: start with the earliest first foods.
    earliest = min(MENU[meal_id]["min_age_months"] for meal_id in safe)
    return [meal_id for meal_id in safe if MENU[meal_id]["min_age_months"] == earliest]


def _items(box):
    """The box's rows keyed by (meal_id, picked_by), loaded once per request and kept current by _change."""
    if not hasattr(box, "_item_cache"):
        box._item_cache = {(item.meal_id, item.picked_by): item for item in box.items.all()}
    return box._item_cache


def _units(box, picked_by=None):
    """Counter of meal_id -> quantity, optionally for one picker only."""
    counts = Counter()
    for item in _items(box).values():
        if picked_by is None or item.picked_by == picked_by:
            counts[item.meal_id] += item.quantity
    return counts


def _change(box, meal_id, picked_by, delta):
    items = _items(box)
    key = (meal_id, picked_by)
    item = items.get(key)
    if item is None:
        if delta > 0:
            items[key] = BoxItem.objects.create(box=box, meal_id=meal_id, picked_by=picked_by, quantity=delta)
        return
    item.quantity += delta
    if item.quantity <= 0:
        item.delete()
        del items[key]
    else:
        item.save(update_fields=["quantity"])


def fill_with_picks(box):
    """Top the box up to its size with Becca's picks, spreading them across the eligible meals."""
    missing = box.meals - sum(_units(box).values())
    choices = eligible_meals(box.user, box.week_start)
    if missing <= 0 or not choices:
        return
    # Start from a different meal each week so boxes rotate.
    offset = box.week_start.isocalendar().week % len(choices)
    order = choices[offset:] + choices[:offset]
    counts = _units(box)
    added = Counter()
    for _ in range(missing):
        meal_id = min(order, key=lambda m: (counts[m], order.index(m)))
        counts[meal_id] += 1
        added[meal_id] += 1
    for meal_id, quantity in added.items():
        _change(box, meal_id, BECCA, quantity)


def _trim(box):
    """Shrink an over-full box (e.g. after moving to a smaller plan): Becca's picks go first."""
    extra = sum(_units(box).values()) - box.meals
    for picker in (BECCA, PARENT):
        while extra > 0:
            counts = _units(box, picker)
            if not counts:
                break
            meal_id = counts.most_common(1)[0][0]
            _change(box, meal_id, picker, -1)
            extra -= 1


# --- Loading and changing a box ------------------------------------------------------


def _sync(box, user):
    """Keep an open box in step with the subscriber's current plan and pickup/delivery choice."""
    fulfillment = Order.Fulfillment.DELIVERY if user.weekly_delivery else Order.Fulfillment.PICKUP
    size = PLAN_MEALS[user.subscription_plan]
    if (box.plan, box.meals, box.fulfillment) != (user.subscription_plan, size, fulfillment):
        box.plan, box.meals, box.fulfillment = user.subscription_plan, size, fulfillment
        box.save(update_fields=["plan", "meals", "fulfillment", "updated_at"])
    _trim(box)
    if box.plan == User.SubscriptionPlan.BASIC and not box.skipped:
        fill_with_picks(box)


def finalize(box, at=None):
    """Lock a box in: fill any empty slots with Becca's picks. Safe to call repeatedly."""
    if box.finalized_at or box.skipped:
        return
    fill_with_picks(box)
    box.finalized_at = at or now()
    box.save(update_fields=["finalized_at", "updated_at"])


def box_for(user, week_start, at=None):
    """Load (or start) a subscriber's box for a week. None if they joined after that week closed."""
    if user.subscription_plan not in PLAN_MEALS:
        raise BoxError("You're not on a weekly plan.", status=404)
    if week_start not in bookable_weeks(at):
        raise BoxError("That week isn't available.")

    with transaction.atomic():
        box = WeeklyBox.objects.select_for_update().filter(user=user, week_start=week_start).first()
        locked = is_locked(week_start, at)
        if box is None:
            if locked:
                return None
            box = WeeklyBox.objects.create(
                user=user,
                week_start=week_start,
                plan=user.subscription_plan,
                meals=PLAN_MEALS[user.subscription_plan],
                fulfillment=Order.Fulfillment.DELIVERY if user.weekly_delivery else Order.Fulfillment.PICKUP,
            )
        if locked:
            finalize(box, at)
        else:
            _sync(box, user)
    return box


def _open_box(user, week_start, at):
    box = box_for(user, week_start, at)
    if box is None or is_locked(week_start, at):
        closed = cutoff_for(week_start).strftime("%A %-I%p").replace("PM", "pm").replace("AM", "am")
        raise BoxError(f"This box is locked in. Changes closed {closed}.")
    return box  # Already locked for update by box_for, inside the caller's transaction.


@transaction.atomic
def add_meal(user, week_start, meal_id, at=None):
    if meal_id not in MENU:
        raise BoxError("That meal isn't on the menu.")
    box = _open_box(user, week_start, at)
    if box.skipped:
        raise BoxError("You're skipping this week. Unskip it to choose meals.")
    total = sum(_units(box).values())

    if box.plan == User.SubscriptionPlan.BASIC:
        if sum(_units(box, PARENT).values()) >= BASIC_SWAPS:
            raise BoxError(f"You've used all {BASIC_SWAPS} swaps this week. Undo one to choose a different meal.")
        if total >= box.meals:
            # A swap: make room by taking out one of Becca's picks (preferably a different meal).
            picks = _units(box, BECCA)
            others = Counter({m: n for m, n in picks.items() if m != meal_id}) or picks
            if not others:
                raise BoxError("Your box is full.")
            _change(box, others.most_common(1)[0][0], BECCA, -1)
    elif total >= box.meals:
        raise BoxError("Your box is full. Remove a meal to make room.")

    _change(box, meal_id, PARENT, 1)
    return box


@transaction.atomic
def remove_meal(user, week_start, meal_id, at=None):
    box = _open_box(user, week_start, at)
    if _units(box, PARENT)[meal_id]:
        _change(box, meal_id, PARENT, -1)
    elif box.plan == User.SubscriptionPlan.PREMIUM and _units(box, BECCA)[meal_id]:
        _change(box, meal_id, BECCA, -1)
    elif box.plan == User.SubscriptionPlan.BASIC and _units(box, BECCA)[meal_id]:
        raise BoxError("To change one of Becca's picks, choose the meal you'd like instead.")
    else:
        raise BoxError("That meal isn't in your box.")
    if box.plan == User.SubscriptionPlan.BASIC:
        fill_with_picks(box)  # An undone swap goes back to Becca's pick.
    return box


@transaction.atomic
def set_skipped(user, week_start, skipped, at=None):
    """Skip (or un-skip) a week. Skipping credits that week's price to the next charge."""
    box = _open_box(user, week_start, at)
    if skipped == box.skipped:
        return box
    if skipped:
        box.skip_credit_id = billing.credit_skipped_week(box)
        box.skipped = True
        box.items.all().delete()
        box._item_cache = {}
    else:
        if box.skip_credit_id:
            billing.reverse_skip_credit(box)
        box.skip_credit_id = ""
        box.skipped = False
    box.save(update_fields=["skipped", "skip_credit_id", "updated_at"])
    if not skipped:
        _sync(box, user)
    return box


def drop_open_boxes(user, at=None):
    """The subscription ended: forget boxes that weren't locked in yet."""
    for box in user.weekly_boxes.all():
        if not is_locked(box.week_start, at):
            box.delete()


# --- Output --------------------------------------------------------------------------


def _week_summary(week_start, at):
    return {
        "week_start": week_start.isoformat(),
        "pickup_date": pickup_date(week_start).isoformat(),
        "cutoff": cutoff_for(week_start).isoformat(),
        "locked": is_locked(week_start, at),
    }


def serialize(user, week_start, box, at=None):
    data = {
        **_week_summary(week_start, at),
        "weeks": [_week_summary(week, at) for week in bookable_weeks(at)],
        "exists": box is not None,
    }
    if box is None:
        return data
    parent = _units(box, PARENT)
    items = [
        {
            "meal_id": item.meal_id,
            "name": MENU.get(item.meal_id, {}).get("name", f"Meal {item.meal_id}"),
            "quantity": item.quantity,
            "picked_by": item.picked_by,
        }
        for item in sorted(_items(box).values(), key=lambda item: (item.picked_by, item.meal_id))
    ]
    data.update({
        "plan": box.plan,
        "meals": box.meals,
        "fulfillment": box.fulfillment,
        "skipped": box.skipped,
        "chosen": sum(item["quantity"] for item in items),
        "swaps_allowed": BASIC_SWAPS if box.plan == User.SubscriptionPlan.BASIC else None,
        "swaps_used": sum(parent.values()),
        "items": items,
    })
    return data


def kitchen_week(at=None):
    """What to cook for the upcoming pickup day, for the admin dashboard."""
    week = upcoming_week(at)
    locked = is_locked(week, at)
    boxes = list(
        WeeklyBox.objects.filter(week_start=week).select_related("user").prefetch_related("items")
    )
    if locked:
        for box in boxes:
            if not box.finalized_at and not box.skipped:
                finalize(box, at)
        boxes = list(WeeklyBox.objects.filter(week_start=week).prefetch_related("items"))
    active = [box for box in boxes if not box.skipped]
    totals = Counter()
    for box in active:
        totals.update(_units(box))
    return {
        "week_start": week,
        "pickup_date": pickup_date(week),
        "locked": locked,
        "boxes": len(active),
        "skipped": len(boxes) - len(active),
        "deliveries": sum(1 for box in active if box.fulfillment == Order.Fulfillment.DELIVERY),
        "meals": [(MENU[meal_id]["name"], n) for meal_id, n in sorted(totals.items(), key=lambda kv: -kv[1])],
        "total_meals": sum(totals.values()),
    }
