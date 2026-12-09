from django.core.cache import cache
from django.urls import reverse
from rest_framework.authtoken.models import Token
from rest_framework.test import APITestCase

from .models import Order, User

FAVORITES_URL = "/api/auth/me/favorites/"


class FavoritesApiTests(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(email="parent@example.test", password="test-pass-123")
        token = Token.objects.create(user=self.user)
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {token.key}")

    def favorite_ids(self):
        return [f["meal_id"] for f in self.client.get(FAVORITES_URL).data["favorites"]]

    def test_requires_auth(self):
        self.client.credentials()
        self.assertEqual(self.client.get(FAVORITES_URL).status_code, 401)

    def test_add_list_and_remove(self):
        self.assertEqual(self.client.post(FAVORITES_URL, {"meal_id": 3}).status_code, 201)
        self.assertEqual(self.client.post(FAVORITES_URL, {"meal_id": 3}).status_code, 200)
        self.client.post(FAVORITES_URL, {"meal_id": 5})
        self.assertEqual(self.favorite_ids(), [5, 3])

        self.assertEqual(self.client.delete(f"{FAVORITES_URL}3/").status_code, 204)
        self.assertEqual(self.favorite_ids(), [5])

    def test_rejects_invalid_meal_id(self):
        self.assertEqual(self.client.post(FAVORITES_URL, {"meal_id": 0}).status_code, 400)
        self.assertEqual(self.client.post(FAVORITES_URL, {}).status_code, 400)

    def test_users_only_see_their_own(self):
        other = User.objects.create_user(email="other@example.test", password="test-pass-123")
        other.favorites.create(meal_id=1)
        self.assertEqual(self.favorite_ids(), [])


ORDERS_URL = "/api/auth/me/orders/"

DELIVERY = {
    "first_name": "Test",
    "last_name": "Parent",
    "email": "parent@example.test",
    "phone": "516-555-0100",
    "address": "1 Main St",
    "city": "Great Neck",
    "state": "NY",
    "zip_code": "11021",
}


class OrdersApiTests(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(email="parent@example.test", password="test-pass-123")
        token = Token.objects.create(user=self.user)
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {token.key}")

    def place(self, items=None):
        return self.client.post(
            ORDERS_URL,
            {"items": items or [{"meal_id": 1, "quantity": 2}], "delivery": DELIVERY},
            format="json",
        )

    def test_place_order_uses_server_prices_and_audits_creation(self):
        response = self.place([{"meal_id": 1, "quantity": 2}, {"meal_id": 3, "quantity": 1}, {"meal_id": 1, "quantity": 1}])
        self.assertEqual(response.status_code, 201)
        data = response.data

        # 3 x 8.00 + 1 x 8.50 = 32.50, under $60 so $7 delivery.
        self.assertEqual(data["subtotal"], "32.50")
        self.assertEqual(data["delivery_fee"], "7.00")
        self.assertEqual(data["total"], "39.50")
        self.assertEqual(data["fulfillment"], "delivery")
        self.assertEqual({i["meal_id"]: i["quantity"] for i in data["items"]}, {1: 3, 3: 1})

        self.assertEqual(len(data["events"]), 1)
        event = data["events"][0]
        self.assertEqual(event["event_type"], "created")
        self.assertEqual(event["to_status"], "pending")
        self.assertEqual(event["actor"], "you")
        self.assertEqual(event["changes"]["total"], "39.50")

    def test_free_delivery_over_minimum(self):
        data = self.place([{"meal_id": 4, "quantity": 8}]).data  # $76
        self.assertEqual(data["delivery_fee"], "0.00")

    def test_pickup_is_free_and_needs_no_address(self):
        contact = {k: DELIVERY[k] for k in ("first_name", "last_name", "email", "phone")}
        response = self.client.post(
            ORDERS_URL,
            {"items": [{"meal_id": 1, "quantity": 2}], "delivery": contact, "fulfillment": "pickup"},
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["fulfillment"], "pickup")
        self.assertEqual((response.data["delivery_fee"], response.data["total"]), ("0.00", "16.00"))

    def test_delivery_needs_an_address(self):
        contact = {k: DELIVERY[k] for k in ("first_name", "last_name", "email", "phone")}
        response = self.client.post(
            ORDERS_URL,
            {"items": [{"meal_id": 1, "quantity": 2}], "delivery": contact, "fulfillment": "delivery"},
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(set(response.data["delivery"]), {"address", "city", "state", "zip_code"})

    def test_rejects_unknown_meal_and_empty_order(self):
        self.assertEqual(self.place([{"meal_id": 999, "quantity": 1}]).status_code, 400)
        response = self.client.post(ORDERS_URL, {"items": [], "delivery": DELIVERY}, format="json")
        self.assertEqual(response.status_code, 400)

    def test_cancel_pending_order_is_audited(self):
        order_id = self.place().data["id"]
        response = self.client.post(f"{ORDERS_URL}{order_id}/cancel/", {"reason": "Ordered twice"}, format="json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["status"], "cancelled")

        event = response.data["events"][-1]
        self.assertEqual(event["event_type"], "cancelled")
        self.assertEqual((event["from_status"], event["to_status"]), ("pending", "cancelled"))
        self.assertEqual(event["note"], "Ordered twice")

    def test_cannot_cancel_after_confirmation(self):
        from .models import Order
        from .orders import change_status

        order = Order.objects.get(pk=self.place().data["id"])
        change_status(order, Order.Status.CONFIRMED)
        response = self.client.post(f"{ORDERS_URL}{order.pk}/cancel/")
        self.assertEqual(response.status_code, 400)

    def test_invalid_status_transition_is_rejected(self):
        from .models import Order
        from .orders import OrderError, change_status

        order = Order.objects.get(pk=self.place().data["id"])
        with self.assertRaises(OrderError):
            change_status(order, Order.Status.DELIVERED)
        self.assertEqual(order.events.count(), 1)

    def test_audit_events_are_append_only(self):
        from .models import Order

        event = Order.objects.get(pk=self.place().data["id"]).events.first()
        event.note = "tampered"
        with self.assertRaises(ValueError):
            event.save()
        with self.assertRaises(ValueError):
            event.delete()

    def test_users_only_see_their_own_orders(self):
        order_id = self.place().data["id"]
        other = User.objects.create_user(email="other@example.test", password="test-pass-123")
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=other).key}")
        self.assertEqual(self.client.get(ORDERS_URL).data["orders"], [])
        self.assertEqual(self.client.get(f"{ORDERS_URL}{order_id}/").status_code, 404)
        self.assertEqual(self.client.post(f"{ORDERS_URL}{order_id}/cancel/").status_code, 404)


class OrderAdminAuditTests(APITestCase):
    def test_admin_edits_are_audited_with_staff_actor(self):
        from django.test import Client

        from .models import Order
        from .orders import place_order

        customer = User.objects.create_user(email="parent@example.test", password="test-pass-123")
        order = place_order(customer, [{"meal_id": 2, "quantity": 1}], DELIVERY)
        staff = User.objects.create_superuser(email="becca@example.test", password="test-pass-123")

        browser = Client()
        browser.force_login(staff)
        form = {**DELIVERY, "fulfillment": "delivery", "status": "confirmed", "phone": "516-555-0199", "apartment": "", "delivery_instructions": ""}
        # Inline management forms for items and events (no changes to either).
        for prefix, count in [("items", 1), ("events", 1)]:
            form.update({
                f"{prefix}-TOTAL_FORMS": str(count),
                f"{prefix}-INITIAL_FORMS": str(count),
                f"{prefix}-MIN_NUM_FORMS": "0",
                f"{prefix}-MAX_NUM_FORMS": "1000",
            })
        form["items-0-id"] = str(order.items.first().pk)
        form["items-0-order"] = str(order.pk)
        form["events-0-id"] = str(order.events.first().pk)
        form["events-0-order"] = str(order.pk)

        response = browser.post(reverse("admin:accounts_order_change", args=[order.pk]), form)
        self.assertEqual(response.status_code, 302, getattr(response, "context", None) and response.context.get("errors"))

        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.CONFIRMED)
        updated, status_changed = order.events.order_by("id")[1:]
        self.assertEqual(updated.event_type, "updated")
        self.assertEqual(updated.changes, {"phone": ["516-555-0100", "516-555-0199"]})
        self.assertEqual(updated.actor, staff)
        self.assertEqual(status_changed.event_type, "status_changed")
        self.assertEqual((status_changed.from_status, status_changed.to_status), ("pending", "confirmed"))
        self.assertEqual(status_changed.actor, staff)


class BalanceTests(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(email="parent@example.test", password="test-pass-123")
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=self.user).key}")

    def place(self, meal_id, quantity):
        from .orders import place_order

        return place_order(self.user, [{"meal_id": meal_id, "quantity": quantity}], DELIVERY)

    def test_balance_counts_unpaid_uncancelled_orders(self):
        from .models import Order
        from .orders import change_status, mark_paid

        a = self.place(1, 2)  # 16.00 + 7.00 = 23.00
        b = self.place(3, 1)  # 8.50 + 7.00 = 15.50
        c = self.place(4, 8)  # 76.00, free delivery

        data = self.client.get("/api/auth/me/balance/").data
        self.assertEqual((str(data["balance"]), data["unpaid_orders"]), ("114.50", 3))

        change_status(b, Order.Status.CANCELLED)
        mark_paid(c)
        data = self.client.get("/api/auth/me/balance/").data
        self.assertEqual((str(data["balance"]), data["unpaid_orders"]), ("23.00", 1))

        listing = self.client.get(ORDERS_URL).data
        self.assertEqual(str(listing["balance"]), "23.00")
        owed = {o["id"]: o["amount_owed"] for o in listing["orders"]}
        self.assertEqual(owed, {a.pk: "23.00", b.pk: "0.00", c.pk: "0.00"})

    def test_mark_paid_is_audited_and_blocked_for_cancelled(self):
        from .models import Order
        from .orders import OrderError, change_status, mark_paid

        order = mark_paid(self.place(2, 1), note="Cash on delivery")
        event = order.events.last()
        self.assertEqual(event.event_type, "paid")
        self.assertEqual(event.changes, {"payment_status": ["unpaid", "paid"], "amount": "15.00"})
        self.assertIsNotNone(order.paid_at)

        cancelled = change_status(self.place(2, 1), Order.Status.CANCELLED)
        with self.assertRaises(OrderError):
            mark_paid(cancelled)


CHILDREN_URL = "/api/auth/me/children/"


class ChildrenApiTests(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(email="parent@example.test", password="test-pass-123")
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=self.user).key}")

    def test_add_update_and_remove_child_allergies(self):
        response = self.client.post(
            CHILDREN_URL, {"name": "Ava", "allergens": ["peanut", "milk", "milk"]}, format="json"
        )
        self.assertEqual(response.status_code, 201)
        child_id = response.data["id"]
        self.assertEqual(response.data["allergens"], ["milk", "peanut"])

        response = self.client.patch(
            f"{CHILDREN_URL}{child_id}/", {"allergens": ["egg"], "allergy_notes": "Mild"}, format="json"
        )
        self.assertEqual(response.data["allergens"], ["egg"])
        self.assertEqual(self.client.get(CHILDREN_URL).data["children"][0]["allergy_notes"], "Mild")

        self.assertEqual(self.client.delete(f"{CHILDREN_URL}{child_id}/").status_code, 204)
        self.assertEqual(self.client.get(CHILDREN_URL).data["children"], [])

    def test_rejects_unknown_allergen(self):
        response = self.client.post(CHILDREN_URL, {"name": "Ava", "allergens": ["chocolate"]}, format="json")
        self.assertEqual(response.status_code, 400)

    def test_users_only_manage_their_own_children(self):
        other = User.objects.create_user(email="other@example.test", password="test-pass-123")
        child = other.children.create(name="Theo", allergens=["egg"])
        self.assertEqual(self.client.get(CHILDREN_URL).data["children"], [])
        self.assertEqual(self.client.patch(f"{CHILDREN_URL}{child.pk}/", {"name": "x"}).status_code, 404)
        self.assertEqual(self.client.delete(f"{CHILDREN_URL}{child.pk}/").status_code, 404)

    def test_allergen_list_is_public(self):
        self.client.credentials()
        data = self.client.get("/api/auth/allergens/").data["allergens"]
        self.assertEqual(data["tree_nut"], "Tree nuts")


class TastingsApiTests(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(email="parent@example.test", password="test-pass-123")
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=self.user).key}")
        self.child = self.user.children.create(name="Ava", allergens=["milk"])
        self.url = f"/api/auth/me/children/{self.child.pk}/tastings/"

    def test_log_list_and_delete_tastings(self):
        first = self.client.post(self.url, {"meal_id": 1, "reaction": "disliked", "tried_on": "2026-09-01"}, format="json")
        self.assertEqual(first.status_code, 201)
        self.assertEqual(first.data["meal_name"], "Sunny Sweet Potato")
        # Same meal again later: kept as history, not overwritten.
        self.client.post(self.url, {"meal_id": 1, "reaction": "loved", "tried_on": "2026-10-01", "note": "Asked for more"}, format="json")

        tastings = self.client.get(self.url).data["tastings"]
        self.assertEqual([t["reaction"] for t in tastings], ["loved", "disliked"])
        self.assertEqual(tastings[0]["note"], "Asked for more")

        all_tastings = self.client.get("/api/auth/me/tastings/").data["tastings"]
        self.assertEqual(len(all_tastings), 2)
        self.assertEqual(all_tastings[0]["child_id"], self.child.pk)

        self.assertEqual(self.client.delete(f"{self.url}{first.data['id']}/").status_code, 204)
        self.assertEqual(len(self.client.get(self.url).data["tastings"]), 1)

    def test_validation(self):
        bad_meal = self.client.post(self.url, {"meal_id": 999, "reaction": "loved", "tried_on": "2026-09-01"}, format="json")
        bad_reaction = self.client.post(self.url, {"meal_id": 1, "reaction": "meh", "tried_on": "2026-09-01"}, format="json")
        future = self.client.post(self.url, {"meal_id": 1, "reaction": "loved", "tried_on": "2999-01-01"}, format="json")
        self.assertEqual([bad_meal.status_code, bad_reaction.status_code, future.status_code], [400, 400, 400])

    def test_cannot_touch_another_familys_child(self):
        other = User.objects.create_user(email="other@example.test", password="test-pass-123")
        theirs = other.children.create(name="Theo")
        tasting = theirs.tastings.create(meal_id=1, reaction="loved", tried_on="2026-09-01")
        url = f"/api/auth/me/children/{theirs.pk}/tastings/"

        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.post(url, {"meal_id": 1, "reaction": "loved", "tried_on": "2026-09-01"}, format="json").status_code, 404)
        self.assertEqual(self.client.delete(f"{url}{tasting.pk}/").status_code, 404)
        self.assertEqual(self.client.get("/api/auth/me/tastings/").data["tastings"], [])


class CookieAuthTests(APITestCase):
    """The browser app's flow: httpOnly auth cookie + CSRF token, no token in JS."""

    def setUp(self):
        from rest_framework.test import APIClient

        cache.clear()  # Reset login rate limits between tests.
        self.browser = APIClient(enforce_csrf_checks=True)
        self.user = User.objects.create_user(email="parent@example.test", password="test-pass-123")

    def login(self):
        return self.browser.post("/api/auth/login/", {"email": "parent@example.test", "password": "test-pass-123"}, format="json")

    def csrf(self):
        self.browser.get("/api/auth/csrf/")
        return self.browser.cookies["csrftoken"].value

    def test_login_sets_httponly_cookie_and_hides_token(self):
        response = self.login()
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("token", response.data)

        cookie = response.cookies["bk_auth"]
        self.assertTrue(cookie["httponly"])
        self.assertEqual(cookie["samesite"], "Lax")
        self.assertEqual(cookie.value, Token.objects.get(user=self.user).key)

        me = self.browser.get("/api/auth/me/")
        self.assertEqual(me.status_code, 200)
        self.assertEqual(me.data["user"]["email"], "parent@example.test")

    def test_register_sets_cookie(self):
        response = self.browser.post(
            "/api/auth/register/",
            {"email": "new@example.test", "first_name": "N", "last_name": "P", "password": "long-enough-1"},
            format="json",
        )
        self.assertEqual(response.status_code, 201)
        self.assertNotIn("token", response.data)
        self.assertTrue(response.cookies["bk_auth"]["httponly"])

    def test_unsafe_requests_need_csrf_token(self):
        self.login()
        url = "/api/auth/me/favorites/"

        blocked = self.browser.post(url, {"meal_id": 1}, format="json")
        self.assertEqual(blocked.status_code, 403)
        self.assertIn("CSRF", str(blocked.data["detail"]))

        allowed = self.browser.post(url, {"meal_id": 1}, format="json", HTTP_X_CSRFTOKEN=self.csrf())
        self.assertEqual(allowed.status_code, 201)

    def test_logout_revokes_token_and_clears_cookie(self):
        self.login()
        response = self.browser.post("/api/auth/logout/", HTTP_X_CSRFTOKEN=self.csrf())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.cookies["bk_auth"].value, "")
        self.assertFalse(Token.objects.filter(user=self.user).exists())
        self.assertEqual(self.browser.get("/api/auth/me/").status_code, 401)

    def test_logout_without_csrf_is_rejected(self):
        self.login()
        self.assertEqual(self.browser.post("/api/auth/logout/").status_code, 403)
        self.assertTrue(Token.objects.filter(user=self.user).exists())

    def test_expired_token_is_rejected_and_replaced_on_login(self):
        from datetime import timedelta

        from django.utils import timezone

        self.login()
        old = Token.objects.get(user=self.user)
        Token.objects.filter(pk=old.pk).update(created=timezone.now() - timedelta(days=15))

        self.assertEqual(self.browser.get("/api/auth/me/").status_code, 401)
        self.assertFalse(Token.objects.filter(pk=old.pk).exists())

        # Logging out with the dead cookie still clears it.
        self.assertEqual(self.browser.post("/api/auth/logout/", HTTP_X_CSRFTOKEN=self.csrf()).status_code, 200)

        self.login()
        self.assertNotEqual(Token.objects.get(user=self.user).key, old.key)

    def test_expired_header_token_is_rejected(self):
        from datetime import timedelta

        from django.utils import timezone

        token = Token.objects.create(user=self.user)
        Token.objects.filter(pk=token.pk).update(created=timezone.now() - timedelta(days=15))
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {token.key}")
        self.assertEqual(self.client.get("/api/auth/me/").status_code, 401)


class ProxiedOriginCsrfTests(APITestCase):
    """Netlify proxies /api to Render, so the browser's Origin is the Netlify site, not the API host."""

    def setUp(self):
        from rest_framework.test import APIClient

        cache.clear()
        self.browser = APIClient(enforce_csrf_checks=True)
        User.objects.create_user(email="parent@example.test", password="test-pass-123")
        self.browser.post("/api/auth/login/", {"email": "parent@example.test", "password": "test-pass-123"}, format="json")
        self.browser.get("/api/auth/csrf/")
        self.csrf = self.browser.cookies["csrftoken"].value

    def post_child(self, origin):
        return self.browser.post(
            "/api/auth/me/children/", {"name": "Ava"}, format="json",
            HTTP_X_CSRFTOKEN=self.csrf, HTTP_ORIGIN=origin,
        )

    def test_netlify_site_is_trusted(self):
        self.assertEqual(self.post_child("https://beccaskitchen.netlify.app").status_code, 201)

    def test_other_sites_are_rejected(self):
        response = self.post_child("https://evil.example")
        self.assertEqual(response.status_code, 403)
        self.assertIn("Origin checking failed", str(response.data["detail"]))


class SignInHardeningTests(APITestCase):
    """Rate limits, password rules and email normalisation on login/register."""

    def setUp(self):
        cache.clear()
        User.objects.create_user(email="parent@example.test", password="test-pass-123")

    def register(self, email="new@example.test", password="long-enough-1"):
        return self.client.post(
            "/api/auth/register/",
            {"email": email, "first_name": "Nora", "last_name": "Park", "password": password},
            format="json",
        )

    def test_login_is_rate_limited_per_account(self):
        for _ in range(10):
            self.client.post("/api/auth/login/", {"email": "parent@example.test", "password": "wrong"}, format="json")
        # Different-looking IPs don't help: the account itself is capped.
        response = self.client.post(
            "/api/auth/login/", {"email": "PARENT@example.test", "password": "test-pass-123"},
            format="json", REMOTE_ADDR="10.9.9.9",
        )
        self.assertEqual(response.status_code, 429)

    def test_login_is_rate_limited_per_ip(self):
        for i in range(10):
            self.client.post("/api/auth/login/", {"email": f"guess{i}@example.test", "password": "x"}, format="json")
        response = self.client.post("/api/auth/login/", {"email": "parent@example.test", "password": "test-pass-123"}, format="json")
        self.assertEqual(response.status_code, 429)

    def test_register_rejects_weak_passwords(self):
        for weak in ["password1", "12345678901", "qwertyuiop"]:
            response = self.register(password=weak)
            self.assertEqual(response.status_code, 400, weak)
            self.assertIn("password", response.data)

    def test_register_with_existing_email_in_other_case_is_a_clean_400(self):
        response = self.register(email="Parent@Example.test")
        self.assertEqual(response.status_code, 400)
        self.assertIn("email", response.data)
        self.assertEqual(User.objects.filter(email__iexact="parent@example.test").count(), 1)

    def test_admin_is_not_at_the_default_path(self):
        self.assertEqual(self.client.get("/admin/").status_code, 404)
        self.assertEqual(self.client.get(reverse("admin:index")).status_code, 302)  # -> admin login


class TextLengthLimitTests(APITestCase):
    def test_allergy_notes_are_capped(self):
        user = User.objects.create_user(email="parent@example.test", password="test-pass-123")
        self.client.force_authenticate(user)
        response = self.client.post("/api/auth/me/children/", {"name": "Ava", "allergy_notes": "x" * 1001}, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertIn("allergy_notes", response.data)


from unittest import mock

import stripe as stripe_lib
from django.test import override_settings


def stripe_obj(data):
    return stripe_lib.StripeObject.construct_from(data, "sk_test_fake")


@override_settings(STRIPE_SECRET_KEY="sk_test_fake", STRIPE_WEBHOOK_SECRET="whsec_fake")
class StripeBillingTests(APITestCase):
    """Stripe is mocked: these check what we ask Stripe for and how we record the results."""

    def setUp(self):
        self.user = User.objects.create_user(email="parent@example.test", password="test-pass-123")
        self.client.force_authenticate(self.user)

    def place_order(self):
        response = self.client.post(ORDERS_URL, {"items": [{"meal_id": 1, "quantity": 2}], "delivery": DELIVERY}, format="json")
        return response.data["id"]

    def paid_session(self, order_id, user_id=None):
        return stripe_obj({
            "id": "cs_test_123", "payment_status": "paid", "status": "complete", "payment_intent": "pi_123",
            "customer": "cus_123",
            "metadata": {"kind": "order", "order_id": str(order_id), "user_id": str(user_id or self.user.pk)},
        })

    @mock.patch("accounts.billing.stripe.checkout.Session.create")
    def test_pay_order_creates_checkout_with_server_prices(self, create):
        create.return_value = stripe_obj({"id": "cs_test_123", "url": "https://checkout.stripe.com/c/pay/cs_test_123"})
        order_id = self.place_order()

        response = self.client.post(f"{ORDERS_URL}{order_id}/pay/", HTTP_ORIGIN="https://beccaskitchen.netlify.app")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["url"], "https://checkout.stripe.com/c/pay/cs_test_123")
        kwargs = create.call_args.kwargs
        self.assertEqual(kwargs["mode"], "payment")
        amounts = [(li["price_data"]["unit_amount"], li["quantity"]) for li in kwargs["line_items"]]
        self.assertEqual(amounts, [(800, 2), (700, 1)])  # 2 x $8.00 + $7 delivery
        self.assertTrue(kwargs["success_url"].startswith(f"https://beccaskitchen.netlify.app/orders/{order_id}?checkout=success"))
        self.assertEqual(Order.objects.get(pk=order_id).stripe_checkout_session_id, "cs_test_123")

    @mock.patch("accounts.billing.stripe.checkout.Session.retrieve")
    def test_confirm_marks_order_paid_once_and_audits_it(self, retrieve):
        order_id = self.place_order()
        retrieve.return_value = self.paid_session(order_id)

        for _ in range(2):  # Returning twice (or webhook + return) must not double-record.
            response = self.client.post("/api/auth/me/billing/confirm/", {"session_id": "cs_test_123"}, format="json")
            self.assertEqual(response.status_code, 200)

        order = Order.objects.get(pk=order_id)
        self.assertEqual(order.payment_status, "paid")
        self.assertEqual(order.stripe_payment_intent_id, "pi_123")
        self.assertEqual(order.events.filter(event_type="paid").count(), 1)
        self.assertEqual(self.client.get("/api/auth/me/balance/").data["balance"], "0.00")
        # Paid orders can't be cancelled by the customer (refunds are manual).
        self.assertEqual(self.client.post(f"{ORDERS_URL}{order_id}/cancel/").status_code, 400)

    @mock.patch("accounts.billing.stripe.checkout.Session.retrieve")
    def test_cannot_confirm_someone_elses_session(self, retrieve):
        order_id = self.place_order()
        other = User.objects.create_user(email="other@example.test", password="test-pass-123")
        retrieve.return_value = self.paid_session(order_id)
        self.client.force_authenticate(other)
        response = self.client.post("/api/auth/me/billing/confirm/", {"session_id": "cs_test_123"}, format="json")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(Order.objects.get(pk=order_id).payment_status, "unpaid")

    def test_paid_plans_cannot_be_set_without_checkout(self):
        response = self.client.patch("/api/auth/me/subscription/", {"subscription_plan": "premium"}, format="json")
        self.assertEqual(response.status_code, 400)
        self.user.refresh_from_db()
        self.assertEqual(self.user.subscription_plan, "free")

    @mock.patch("accounts.billing.stripe.Product.retrieve")
    @mock.patch("accounts.billing.stripe.checkout.Session.create")
    def test_plan_checkout_then_webhook_activates_plan(self, create, _product):
        create.return_value = stripe_obj({"id": "cs_sub", "url": "https://checkout.stripe.com/c/pay/cs_sub"})
        response = self.client.post("/api/auth/me/billing/plan-checkout/", {"plan": "basic"}, format="json")
        self.assertEqual(response.status_code, 200)
        kwargs = create.call_args.kwargs
        self.assertEqual(kwargs["mode"], "subscription")
        self.assertEqual(kwargs["line_items"][0]["price_data"]["unit_amount"], 8400)
        self.assertEqual(kwargs["line_items"][0]["price_data"]["recurring"], {"interval": "week"})

        event = stripe_obj({"type": "checkout.session.completed", "data": {"object": {
            "id": "cs_sub", "status": "complete", "customer": "cus_9", "subscription": "sub_9",
            "metadata": {"kind": "subscription", "user_id": str(self.user.pk), "plan": "basic"},
        }}})
        with mock.patch("accounts.billing.stripe.Webhook.construct_event", return_value=event) as construct:
            webhook = self.client.generic("POST", "/api/auth/billing/webhook/", b"{}", HTTP_STRIPE_SIGNATURE="t=1,v1=x")
        self.assertEqual(webhook.status_code, 200)
        construct.assert_called_once_with(b"{}", "t=1,v1=x", "whsec_fake")
        self.user.refresh_from_db()
        self.assertEqual((self.user.subscription_plan, self.user.stripe_subscription_id), ("basic", "sub_9"))

        # Stripe cancels it (e.g. card failed for good) -> back to free.
        ended = stripe_obj({"type": "customer.subscription.deleted", "data": {"object": {"id": "sub_9", "status": "canceled"}}})
        with mock.patch("accounts.billing.stripe.Webhook.construct_event", return_value=ended):
            self.client.generic("POST", "/api/auth/billing/webhook/", b"{}", HTTP_STRIPE_SIGNATURE="t=1,v1=x")
        self.user.refresh_from_db()
        self.assertEqual((self.user.subscription_plan, self.user.stripe_subscription_id), ("free", ""))

    @mock.patch("accounts.billing.stripe.Product.retrieve")
    @mock.patch("accounts.billing.stripe.checkout.Session.create")
    def test_plan_with_delivery_adds_weekly_fee(self, create, product):
        create.return_value = stripe_obj({"id": "cs_sub", "url": "https://checkout.stripe.com/c/pay/cs_sub"})
        response = self.client.post("/api/auth/me/billing/plan-checkout/", {"plan": "premium", "delivery": True}, format="json")
        self.assertEqual(response.status_code, 200)
        kwargs = create.call_args.kwargs
        self.assertEqual(kwargs["line_items"][0]["price_data"]["unit_amount"], 13700)  # $129 + $8
        self.assertEqual(kwargs["line_items"][0]["price_data"]["product"], "bk_plan_premium_delivery")
        self.assertEqual(kwargs["metadata"]["delivery"], "1")

        event = stripe_obj({"type": "checkout.session.completed", "data": {"object": {
            "id": "cs_sub", "status": "complete", "customer": "cus_9", "subscription": "sub_9",
            "metadata": {"kind": "subscription", "user_id": str(self.user.pk), "plan": "premium", "delivery": "1"},
        }}})
        with mock.patch("accounts.billing.stripe.Webhook.construct_event", return_value=event):
            self.client.generic("POST", "/api/auth/billing/webhook/", b"{}", HTTP_STRIPE_SIGNATURE="t=1,v1=x")
        self.user.refresh_from_db()
        self.assertEqual((self.user.subscription_plan, self.user.weekly_delivery), ("premium", True))
        self.assertTrue(self.client.get("/api/auth/me/").data["user"]["weekly_delivery"])

    def test_webhook_rejects_bad_signature(self):
        response = self.client.generic("POST", "/api/auth/billing/webhook/", b"{}", HTTP_STRIPE_SIGNATURE="bogus")
        self.assertEqual(response.status_code, 400)

    @mock.patch("accounts.billing.stripe.Subscription.cancel")
    def test_switching_to_free_cancels_the_stripe_subscription(self, cancel):
        self.user.subscription_plan, self.user.stripe_subscription_id = "premium", "sub_1"
        self.user.save()
        response = self.client.patch("/api/auth/me/subscription/", {"subscription_plan": "free"}, format="json")
        self.assertEqual(response.status_code, 200)
        cancel.assert_called_once_with("sub_1", api_key="sk_test_fake")
        self.user.refresh_from_db()
        self.assertEqual((self.user.subscription_plan, self.user.stripe_subscription_id), ("free", ""))

    @override_settings(STRIPE_SECRET_KEY="")
    def test_pay_without_stripe_key_is_a_clear_503(self):
        order_id = self.place_order()
        self.assertEqual(self.client.post(f"{ORDERS_URL}{order_id}/pay/").status_code, 503)


class KitchenAdminTests(APITestCase):
    """The themed admin pages load, and bulk status actions are validated and audited."""

    def setUp(self):
        from django.test import Client

        self.staff = User.objects.create_superuser(email="becca@example.test", password="test-pass-123")
        self.customer = User.objects.create_user(email="parent@example.test", password="test-pass-123")
        self.client.force_authenticate(self.customer)
        self.order_id = self.client.post(
            ORDERS_URL, {"items": [{"meal_id": 1, "quantity": 2}], "delivery": DELIVERY}, format="json"
        ).data["id"]
        self.browser = Client()
        self.browser.force_login(self.staff)

    def test_dashboard_orders_and_customers_pages_load(self):
        home = self.browser.get(reverse("admin:index"))
        self.assertEqual(home.status_code, 200)
        self.assertContains(home, "Awaiting confirmation")
        self.assertContains(home, f"Order #{self.order_id}")
        self.assertEqual(self.browser.get(reverse("admin:accounts_order_changelist")).status_code, 200)
        self.assertEqual(self.browser.get(reverse("admin:accounts_order_change", args=[self.order_id])).status_code, 200)
        self.assertEqual(self.browser.get(reverse("admin:accounts_user_changelist")).status_code, 200)

    def test_bulk_confirm_is_audited_and_invalid_moves_are_skipped(self):
        url = reverse("admin:accounts_order_changelist")
        self.browser.post(url, {"action": "confirm_orders", "_selected_action": [self.order_id]})
        order = Order.objects.get(pk=self.order_id)
        self.assertEqual(order.status, "confirmed")
        event = order.events.get(event_type="status_changed")
        self.assertEqual((event.from_status, event.to_status, event.actor), ("pending", "confirmed", self.staff))

        # Confirmed -> delivered skips "out for delivery", so it's refused.
        self.browser.post(url, {"action": "mark_delivered", "_selected_action": [self.order_id]})
        self.assertEqual(Order.objects.get(pk=self.order_id).status, "confirmed")


@override_settings(
    STRIPE_SECRET_KEY="sk_test_fake", STRIPE_WEBHOOK_SECRET="whsec_fake",
    ORDER_ALERT_EMAILS=["becca@example.test"], API_PUBLIC_URL="https://api.example.test",
)
class KitchenEmailAlertTests(APITestCase):
    def setUp(self):
        from .models import Child

        self.user = User.objects.create_user(email="parent@example.test", password="test-pass-123", first_name="Nora")
        Child.objects.create(user=self.user, name="Ava", allergens=["milk"])
        self.client.force_authenticate(self.user)

    def paid_session(self, order_id):
        return stripe_obj({
            "id": "cs_test_1", "payment_status": "paid", "status": "complete", "payment_intent": "pi_1",
            "metadata": {"kind": "order", "order_id": str(order_id), "user_id": str(self.user.pk)},
        })

    @mock.patch("accounts.billing.stripe.checkout.Session.retrieve")
    def test_one_email_per_paid_order_with_allergy_check(self, retrieve):
        from django.core import mail

        # Apple Cinnamon Oats contains milk; Ava is allergic to milk.
        order_id = self.client.post(ORDERS_URL, {"items": [{"meal_id": 3, "quantity": 2}], "delivery": DELIVERY}, format="json").data["id"]
        retrieve.return_value = self.paid_session(order_id)

        with self.captureOnCommitCallbacks(execute=True):
            self.client.post("/api/auth/me/billing/confirm/", {"session_id": "cs_test_1"}, format="json")
        with self.captureOnCommitCallbacks(execute=True):  # Webhook/return reporting it again: no second email.
            self.client.post("/api/auth/me/billing/confirm/", {"session_id": "cs_test_1"}, format="json")

        self.assertEqual(len(mail.outbox), 1)
        email = mail.outbox[0]
        self.assertEqual(email.to, ["becca@example.test"])
        self.assertIn(f"New order #{order_id}", email.subject)
        self.assertIn("allergy check", email.subject)
        self.assertIn("Ava can't have Milk: Apple Cinnamon Oats", email.body)
        self.assertIn(f"https://api.example.test/bk-staff/accounts/order/{order_id}/change/", email.body)
        self.assertIn("Open &amp; confirm order", email.alternatives[0][0])

    def test_subscription_start_and_end_emails(self):
        from django.core import mail

        event = stripe_obj({"type": "checkout.session.completed", "data": {"object": {
            "id": "cs_sub", "status": "complete", "customer": "cus_1", "subscription": "sub_1",
            "metadata": {"kind": "subscription", "user_id": str(self.user.pk), "plan": "premium"},
        }}})
        ended = stripe_obj({"type": "customer.subscription.deleted", "data": {"object": {"id": "sub_1", "status": "canceled"}}})
        for stripe_event in (event, event, ended):  # Stripe may deliver the same event twice.
            with mock.patch("accounts.billing.stripe.Webhook.construct_event", return_value=stripe_event):
                with self.captureOnCommitCallbacks(execute=True):
                    self.client.generic("POST", "/api/auth/billing/webhook/", b"{}", HTTP_STRIPE_SIGNATURE="t=1,v1=x")

        self.assertEqual([m.subject.split(":")[0] for m in mail.outbox], ["New subscriber", "Subscription ended"])
        self.assertIn("Premium weekly box", mail.outbox[0].subject)
        self.assertIn("Ava: allergic to Milk", mail.outbox[0].body)

    @override_settings(ORDER_ALERT_EMAILS=[])
    @mock.patch("accounts.billing.stripe.checkout.Session.retrieve")
    def test_nothing_sent_until_an_address_is_configured(self, retrieve):
        from django.core import mail

        order_id = self.client.post(ORDERS_URL, {"items": [{"meal_id": 1, "quantity": 1}], "delivery": DELIVERY}, format="json").data["id"]
        retrieve.return_value = self.paid_session(order_id)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post("/api/auth/me/billing/confirm/", {"session_id": "cs_test_1"}, format="json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(Order.objects.get(pk=order_id).payment_status, "paid")


# --- Weekly boxes -----------------------------------------------------------------------

from datetime import date, datetime  # noqa: E402
from zoneinfo import ZoneInfo  # noqa: E402

from . import boxes as boxes_module  # noqa: E402
from .models import Child, WeeklyBox  # noqa: E402

BOX_URL = "/api/auth/me/box/"
ET = ZoneInfo("America/New_York")
WEDNESDAY = datetime(2026, 12, 9, 12, 0, tzinfo=ET)   # this week (Dec 7) is locked; Dec 14 is open
FRIDAY = datetime(2026, 12, 11, 12, 0, tzinfo=ET)     # upcoming box is Dec 14
NEXT_MONDAY = datetime(2026, 12, 14, 9, 0, tzinfo=ET)  # Dec 14 box has just locked
THIS_WEEK, NEXT_WEEK = "2026-12-07", "2026-12-14"


class WeeklyBoxTests(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(email="box@example.test", password="test-pass-123")
        self.client.force_authenticate(self.user)
        self.clock = mock.patch("accounts.boxes.now", return_value=WEDNESDAY)
        self.clock.start()
        self.addCleanup(self.clock.stop)

    def on_plan(self, plan, delivery=False):
        self.user.subscription_plan = plan
        self.user.weekly_delivery = delivery
        self.user.save()

    def at(self, moment):
        boxes_module.now.return_value = moment

    def box(self, week=NEXT_WEEK):
        return self.client.get(BOX_URL, {"week": week})

    def meal(self, meal_id, action="add", week=NEXT_WEEK):
        return self.client.post(f"{BOX_URL}meals/", {"week": week, "meal_id": meal_id, "action": action}, format="json")

    def test_calendar(self):
        self.assertEqual(boxes_module.upcoming_week(WEDNESDAY), date(2026, 12, 7))
        self.assertEqual(boxes_module.upcoming_week(FRIDAY), date(2026, 12, 14))
        self.assertTrue(boxes_module.is_locked(date(2026, 12, 7), WEDNESDAY))
        self.assertFalse(boxes_module.is_locked(date(2026, 12, 14), WEDNESDAY))
        self.assertTrue(boxes_module.is_locked(date(2026, 12, 14), NEXT_MONDAY))

    def test_free_plan_has_no_box(self):
        self.assertEqual(self.client.get(BOX_URL).status_code, 404)

    def test_basic_box_is_prefilled_for_age_and_allergies(self):
        self.on_plan("basic")
        # 8 months at the Dec 17 pickup, allergic to milk: only the 6-month first foods are left.
        Child.objects.create(user=self.user, name="Ava", birth_date=date(2026, 4, 10), allergens=["milk"])
        data = self.box().data
        self.assertEqual((data["chosen"], data["meals"], data["swaps_allowed"], data["swaps_used"]), (12, 12, 3, 0))
        self.assertEqual({item["meal_id"] for item in data["items"]}, {1, 2})
        self.assertTrue(all(item["picked_by"] == "becca" for item in data["items"]))
        self.assertFalse(data["locked"])

    def test_basic_swaps_replace_beccas_picks_up_to_the_limit(self):
        self.on_plan("basic")
        for _ in range(3):
            data = self.meal(4).data
        self.assertEqual((data["chosen"], data["swaps_used"]), (12, 3))
        self.assertEqual(self.meal(5).status_code, 400)  # out of swaps

        data = self.meal(4, "remove").data  # undo a swap: Becca's pick comes back
        self.assertEqual((data["chosen"], data["swaps_used"]), (12, 2))
        becca_meal = next(item["meal_id"] for item in data["items"] if item["picked_by"] == "becca")
        self.assertEqual(self.meal(becca_meal, "remove").status_code, 400)  # swap it instead

    def test_premium_parent_fills_the_box_and_the_rest_is_filled_at_cutoff(self):
        self.on_plan("premium")
        self.assertEqual(self.box().data["chosen"], 0)
        for _ in range(5):
            data = self.meal(6)
        self.assertEqual(data.data["chosen"], 5)
        self.assertEqual(self.meal(6, "remove").data["chosen"], 4)

        self.at(NEXT_MONDAY)  # Dec 14 is now the upcoming, locked box
        data = self.box(NEXT_WEEK).data
        self.assertTrue(data["locked"])
        self.assertEqual(data["chosen"], 20)
        self.assertEqual(sum(i["quantity"] for i in data["items"] if i["picked_by"] == "parent"), 4)
        self.assertEqual(self.meal(1).status_code, 400)  # locked in

    def test_premium_box_has_a_size_limit(self):
        self.on_plan("premium")
        for _ in range(20):
            self.assertEqual(self.meal(1).status_code, 200)
        response = self.meal(2)
        self.assertEqual(response.status_code, 400)
        self.assertIn("full", response.data["detail"])

    def test_no_box_for_a_week_that_closed_before_joining(self):
        self.on_plan("basic")
        data = self.box(THIS_WEEK).data
        self.assertEqual((data["exists"], data["locked"]), (False, True))
        self.assertEqual([w["week_start"] for w in data["weeks"]], [THIS_WEEK, NEXT_WEEK])
        self.assertEqual(self.box("2027-01-04").status_code, 400)  # too far ahead

    @override_settings(STRIPE_SECRET_KEY="sk_test_fake")
    @mock.patch("accounts.billing.stripe.Customer.create_balance_transaction")
    def test_skipping_credits_the_week_and_unskipping_takes_it_back(self, balance):
        balance.return_value = stripe_obj({"id": "cbtxn_1"})
        self.on_plan("basic", delivery=True)
        self.user.stripe_customer_id = "cus_1"
        self.user.save()

        data = self.client.post(f"{BOX_URL}skip/", {"week": NEXT_WEEK, "skip": True}, format="json").data
        self.assertEqual((data["skipped"], data["chosen"]), (True, 0))
        self.assertEqual(balance.call_args.kwargs["amount"], -9200)  # $84 + $8 delivery
        self.assertEqual(self.meal(1).status_code, 400)

        data = self.client.post(f"{BOX_URL}skip/", {"week": NEXT_WEEK, "skip": False}, format="json").data
        self.assertEqual((data["skipped"], data["chosen"]), (False, 12))
        self.assertEqual(balance.call_args.kwargs["amount"], 9200)

    def test_extras_ride_along_with_a_delivered_box(self):
        self.on_plan("basic", delivery=True)
        response = self.client.post(
            ORDERS_URL, {"items": [{"meal_id": 1, "quantity": 1}], "delivery": DELIVERY, "fulfillment": "delivery"}, format="json"
        )
        self.assertEqual(response.data["delivery_fee"], "0.00")

    def test_ending_the_plan_drops_open_boxes_only(self):
        from .billing import cancel_subscription

        self.on_plan("premium")
        WeeklyBox.objects.create(user=self.user, week_start=date(2026, 12, 7), plan="premium", meals=20)  # locked
        self.box()  # opens Dec 14
        cancel_subscription(self.user)
        self.assertEqual(list(WeeklyBox.objects.values_list("week_start", flat=True)), [date(2026, 12, 7)])

    def test_kitchen_totals_for_the_upcoming_week(self):
        self.on_plan("basic")
        self.box()
        self.at(NEXT_MONDAY)
        week = boxes_module.kitchen_week()
        self.assertEqual((week["boxes"], week["total_meals"], week["locked"]), (1, 12, True))


from decimal import Decimal  # noqa: E402

from . import billing  # noqa: E402
from .dashboard import earnings, total_made  # noqa: E402
from .models import Payment  # noqa: E402

ET = ZoneInfo("America/New_York")


def charge(**fields):
    """A Stripe charge as it comes back with balance_transaction and payment_intent expanded."""
    data = {
        "id": "ch_1", "status": "succeeded", "amount": 9200, "amount_refunded": 0, "livemode": False,
        "created": int(datetime(2026, 12, 9, 12, tzinfo=ET).timestamp()), "customer": "cus_9",
        "description": "Subscription update", "metadata": {},
        "payment_intent": {"id": "pi_1", "metadata": {}}, "balance_transaction": {"fee": 297},
    }
    data.update(fields)
    return data


@override_settings(STRIPE_SECRET_KEY="sk_test_fake", STRIPE_WEBHOOK_SECRET="whsec_fake")
class PaymentLedgerTests(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(email="parent@example.test", password="test-pass-123")
        User.objects.filter(pk=self.user.pk).update(stripe_customer_id="cus_9")
        self.client.force_authenticate(self.user)
        self.order_id = self.client.post(
            ORDERS_URL, {"items": [{"meal_id": 1, "quantity": 2}], "delivery": DELIVERY}, format="json"
        ).data["id"]

    def test_weekly_plan_charge_is_recorded_with_fee(self):
        payment = billing.record_charge(charge())
        self.assertEqual((payment.kind, payment.user, payment.order), ("subscription", self.user, None))
        self.assertEqual((payment.amount, payment.fee, payment.net), (Decimal("92.00"), Decimal("2.97"), Decimal("89.03")))
        self.assertFalse(payment.livemode)

    def test_order_charge_is_matched_to_its_order(self):
        payment = billing.record_charge(charge(id="ch_2", payment_intent={"id": "pi_2", "metadata": {"order_id": str(self.order_id)}}))
        self.assertEqual((payment.kind, payment.order_id, payment.description), ("order", self.order_id, f"Order #{self.order_id}"))

    def test_refund_updates_the_same_row_and_keeps_the_fee(self):
        billing.record_charge(charge())
        billing.record_charge(charge(amount_refunded=4600, balance_transaction="txn_1"))  # Fee not expanded this time.
        payment = Payment.objects.get()
        self.assertEqual((payment.refunded, payment.fee, payment.net), (Decimal("46.00"), Decimal("2.97"), Decimal("43.03")))

    def test_failed_charges_are_ignored(self):
        self.assertIsNone(billing.record_charge(charge(status="failed")))
        self.assertFalse(Payment.objects.exists())

    def test_webhook_refetches_the_charge_with_fee_and_order(self):
        event = stripe_obj({"type": "charge.refunded", "data": {"object": {"id": "ch_1"}}})
        with mock.patch("accounts.billing.stripe.Webhook.construct_event", return_value=event), \
                mock.patch("accounts.billing.stripe.Charge.retrieve", return_value=stripe_obj(charge(amount_refunded=9200))) as retrieve:
            response = self.client.generic("POST", "/api/auth/billing/webhook/", b"{}", HTTP_STRIPE_SIGNATURE="t=1,v1=x")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(retrieve.call_args.kwargs["expand"], ["balance_transaction", "payment_intent"])
        self.assertEqual(Payment.objects.get().net, Decimal("-2.97"))  # Fully refunded: Stripe keeps its fee.

    def test_sync_pulls_every_charge(self):
        listing = mock.Mock()
        listing.auto_paging_iter.return_value = [stripe_obj(charge()), stripe_obj(charge(id="ch_3", status="failed"))]
        with mock.patch("accounts.billing.stripe.Charge.list", return_value=listing) as list_charges:
            self.assertEqual(billing.sync_payments(), 1)
        self.assertEqual(list_charges.call_args.kwargs["expand"], ["data.balance_transaction", "data.payment_intent"])

    def test_earnings_by_period_count_only_this_stripe_mode(self):
        billing.record_charge(charge())  # Wednesday Dec 9: this week.
        billing.record_charge(charge(id="ch_4", amount=900, balance_transaction={"fee": 56},
                                     created=int(datetime(2026, 12, 2, 12, tzinfo=ET).timestamp())))  # Last week.
        billing.record_charge(charge(id="ch_5", livemode=True))  # Live money isn't mixed into test numbers.
        rows = {row["label"]: row for row in earnings(at=datetime(2026, 12, 10, 9, tzinfo=ET))}
        self.assertEqual(rows["This week"]["net"], "$89.03")
        self.assertEqual((rows["This month"]["plans"], rows["This month"]["net"]), ("$101.00", "$97.47"))
        self.assertEqual(rows["All time"]["count"], 2)

    def test_total_made_adds_everything_up_by_month(self):
        billing.record_charge(charge())  # Dec: weekly plan, keeps 89.03.
        billing.record_charge(charge(id="ch_6", amount=3450, balance_transaction={"fee": 130},
                                     payment_intent={"id": "pi_6", "metadata": {"order_id": str(self.order_id)}},
                                     created=int(datetime(2026, 10, 20, 12, tzinfo=ET).timestamp())))  # Oct order, keeps 33.20.
        billing.record_charge(charge(id="ch_7", livemode=True))  # Live: not in test numbers.
        total = total_made(at=datetime(2026, 12, 10, 9, tzinfo=ET))
        self.assertEqual((total["net"], total["plans"], total["orders"], total["count"]), ("$122.23", "$89.03", "$33.20", 2))
        months = {month["label"]: month for month in total["months"]}
        self.assertEqual(list(months), ["Jul", "Aug", "Sep", "Oct", "Nov", "Dec"])
        self.assertEqual((months["Oct"]["value"], months["Nov"]["value"], months["Dec"]["percent"]), ("$33.20", "$0.00", 100))
        self.assertTrue(months["Dec"]["current"])

    def test_admin_pages_show_the_money(self):
        from django.test import Client

        billing.record_charge(charge())
        browser = Client()
        browser.force_login(User.objects.create_superuser(email="becca@example.test", password="test-pass-123"))
        home = browser.get(reverse("admin:index"))
        self.assertContains(home, "Money in")
        self.assertContains(home, "Total made")
        self.assertContains(home, "$89.03")
        self.assertContains(home, "Stripe test payments")
        self.assertEqual(browser.get(reverse("admin:accounts_payment_changelist")).status_code, 200)
