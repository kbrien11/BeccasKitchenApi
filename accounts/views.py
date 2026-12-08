from django.shortcuts import render

# Create your views here.

from rest_framework.throttling import ScopedRateThrottle
from rest_framework import status
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.permissions import AllowAny, IsAuthenticated
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import ensure_csrf_cookie

import logging

import stripe
from django.views.decorators.csrf import csrf_exempt

from . import billing, boxes
from .throttles import LoginEmailThrottle
from .auth_cookies import clear_auth_cookie, issue_token, set_auth_cookie

from .serializers import (
    RegisterSerializer,
    LoginSerializer,
    UserSerializer,
    SubscriptionPlanSerializer,
    FavoriteSerializer,
    OrderCreateSerializer,
    OrderSerializer,
    ChildSerializer,
    MealTastingSerializer,
)
from .models import MealTasting
from .allergens import ALLERGENS
from .models import Favorite, Order, User
from .orders import OrderError, balance_for, change_status, place_order


class RegisterView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "register"

    def post(self, request):
        serializer = RegisterSerializer(data=request.data)

        if serializer.is_valid():
            user = serializer.save()

            response = Response({
                "message": "Account created successfully.",
                "user": UserSerializer(user).data
            }, status=status.HTTP_201_CREATED)
            # The token goes in an httpOnly cookie, never in the response body.
            return set_auth_cookie(response, issue_token(user))

        return Response(
            serializer.errors,
            status=status.HTTP_400_BAD_REQUEST
        )


class LoginView(APIView):
    permission_classes = [AllowAny]
    # Per IP and per account, so one account can't be password-guessed from many IPs.
    throttle_classes = [ScopedRateThrottle, LoginEmailThrottle]
    throttle_scope = "login"

    def post(self, request):
        serializer = LoginSerializer(data=request.data)

        if serializer.is_valid():
            user = serializer.validated_data["user"]

            response = Response({
                "message": "Login successful.",
                "user": UserSerializer(user).data
            }, status=status.HTTP_200_OK)
            # The token goes in an httpOnly cookie, never in the response body.
            return set_auth_cookie(response, issue_token(user))

        return Response(
            serializer.errors,
            status=status.HTTP_400_BAD_REQUEST
        )


class LogoutView(APIView):
    """Revoke the token (if signed in) and always clear the auth cookie."""

    permission_classes = [AllowAny]

    def perform_authentication(self, request):
        # An expired/unknown token shouldn't stop us clearing the cookie.
        # (A CSRF failure still raises PermissionDenied, so logout can't be forged.)
        try:
            request.user
        except AuthenticationFailed:
            pass

    def post(self, request):
        if request.auth is not None:
            request.auth.delete()

        response = Response({"message": "Logged out successfully."}, status=status.HTTP_200_OK)
        return clear_auth_cookie(response)


@method_decorator(ensure_csrf_cookie, name="get")
class CsrfView(APIView):
    """GET: sets the csrftoken cookie the browser app sends back as X-CSRFToken."""

    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request):
        return Response({"detail": "CSRF cookie set."})


class CurrentUserView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        return Response({
            "user": UserSerializer(request.user).data
        })


class SubscriptionPlanView(APIView):
    permission_classes = [IsAuthenticated]

    def patch(self, request):
        """Switch to the free plan (ends any Stripe subscription).

        Paid plans need payment, so they go through POST /me/billing/plan-checkout/.
        """
        serializer = SubscriptionPlanSerializer(request.user, data=request.data)
        serializer.is_valid(raise_exception=True)

        if serializer.validated_data["subscription_plan"] != User.SubscriptionPlan.FREE:
            return Response(
                {"detail": "Paid plans are started through checkout.", "checkout": "/api/auth/me/billing/plan-checkout/"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            user = billing.cancel_subscription(request.user)
        except stripe.StripeError:
            logger.exception("Couldn't cancel subscription for user %s", request.user.pk)
            return Response({"detail": "We couldn't stop your subscription. Please try again."}, status=status.HTTP_502_BAD_GATEWAY)

        return Response({
            "message": "Subscription plan updated.",
            "user": UserSerializer(user).data
        }, status=status.HTTP_200_OK)


class FavoriteListView(APIView):
    """GET: the user's favorites (newest first). POST {meal_id}: save a meal."""

    permission_classes = [IsAuthenticated]

    def get(self, request):
        favorites = request.user.favorites.all()
        return Response({"favorites": FavoriteSerializer(favorites, many=True).data})

    def post(self, request):
        serializer = FavoriteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        favorite, created = Favorite.objects.get_or_create(
            user=request.user,
            meal_id=serializer.validated_data["meal_id"],
        )

        return Response(
            FavoriteSerializer(favorite).data,
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


class FavoriteDetailView(APIView):
    """DELETE: remove a saved meal. Removing one that isn't saved is a no-op."""

    permission_classes = [IsAuthenticated]

    def delete(self, request, meal_id):
        request.user.favorites.filter(meal_id=meal_id).delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


def _orders_for(user):
    return user.orders.prefetch_related("items", "events__actor")


class OrderListView(APIView):
    """GET: the user's orders (newest first). POST: place a one-time order."""

    permission_classes = [IsAuthenticated]

    def get(self, request):
        orders = _orders_for(request.user)
        return Response({
            "orders": OrderSerializer(orders, many=True, context={"request": request}).data,
            **balance_for(request.user),
        })

    def post(self, request):
        serializer = OrderCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            order = place_order(
                request.user,
                serializer.validated_data["items"],
                serializer.validated_data["delivery"],
                request=request,
                fulfillment=serializer.validated_data["fulfillment"],
            )
        except OrderError as error:
            return Response({"detail": str(error)}, status=status.HTTP_400_BAD_REQUEST)

        order = _orders_for(request.user).get(pk=order.pk)
        return Response(
            OrderSerializer(order, context={"request": request}).data,
            status=status.HTTP_201_CREATED,
        )


class OrderDetailView(APIView):
    """GET: one of the user's orders, including its audit history."""

    permission_classes = [IsAuthenticated]

    def get(self, request, order_id):
        order = _orders_for(request.user).filter(pk=order_id).first()
        if order is None:
            return Response({"detail": "Order not found."}, status=status.HTTP_404_NOT_FOUND)
        return Response(OrderSerializer(order, context={"request": request}).data)


class OrderCancelView(APIView):
    """POST: cancel one of the user's orders while it is still pending."""

    permission_classes = [IsAuthenticated]

    def post(self, request, order_id):
        order = request.user.orders.filter(pk=order_id).first()
        if order is None:
            return Response({"detail": "Order not found."}, status=status.HTTP_404_NOT_FOUND)
        if order.status != Order.Status.PENDING:
            return Response(
                {"detail": "This order can no longer be cancelled."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if order.payment_status == Order.PaymentStatus.PAID:
            # Card refunds are done by hand in Stripe for now.
            return Response(
                {"detail": "This order is already paid. Please contact us and we'll cancel and refund it."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        change_status(
            order,
            Order.Status.CANCELLED,
            actor=request.user,
            request=request,
            note=request.data.get("reason", "")[:255],
        )
        order = _orders_for(request.user).get(pk=order.pk)
        return Response(OrderSerializer(order, context={"request": request}).data)


class BalanceView(APIView):
    """GET: how much the user owes across unpaid, non-cancelled orders."""

    permission_classes = [IsAuthenticated]

    def get(self, request):
        return Response(balance_for(request.user))


class AllergenListView(APIView):
    """GET: the allergens the kitchen tracks, as {code: label}."""

    permission_classes = [AllowAny]

    def get(self, request):
        return Response({"allergens": ALLERGENS})


class ChildListView(APIView):
    """GET: the user's little ones. POST: add one."""

    permission_classes = [IsAuthenticated]

    def get(self, request):
        return Response({"children": ChildSerializer(request.user.children.all(), many=True).data})

    def post(self, request):
        serializer = ChildSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        serializer.save(user=request.user)
        return Response(serializer.data, status=status.HTTP_201_CREATED)


class ChildDetailView(APIView):
    """PATCH: update a little one (e.g. their allergies). DELETE: remove them."""

    permission_classes = [IsAuthenticated]

    def _get(self, request, child_id):
        return request.user.children.filter(pk=child_id).first()

    def patch(self, request, child_id):
        child = self._get(request, child_id)
        if child is None:
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        serializer = ChildSerializer(child, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data)

    def delete(self, request, child_id):
        child = self._get(request, child_id)
        if child is None:
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        child.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class ChildTastingListView(APIView):
    """GET: a child's food history (newest first). POST: log that they tried a meal."""

    permission_classes = [IsAuthenticated]

    def _child(self, request, child_id):
        return request.user.children.filter(pk=child_id).first()

    def get(self, request, child_id):
        child = self._child(request, child_id)
        if child is None:
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        return Response({"tastings": MealTastingSerializer(child.tastings.all(), many=True).data})

    def post(self, request, child_id):
        child = self._child(request, child_id)
        if child is None:
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        serializer = MealTastingSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        serializer.save(child=child)
        return Response(serializer.data, status=status.HTTP_201_CREATED)


class ChildTastingDetailView(APIView):
    """DELETE: remove a logged tasting (e.g. logged by mistake)."""

    permission_classes = [IsAuthenticated]

    def delete(self, request, child_id, tasting_id):
        tasting = MealTasting.objects.filter(
            pk=tasting_id, child_id=child_id, child__user=request.user
        ).first()
        if tasting is None:
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        tasting.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class TastingListView(APIView):
    """GET: every tasting for all of the user's children, so the menu can show them in one request."""

    permission_classes = [IsAuthenticated]

    def get(self, request):
        tastings = MealTasting.objects.filter(child__user=request.user)
        return Response({"tastings": MealTastingSerializer(tastings, many=True).data})


logger = logging.getLogger(__name__)


def _billing_error_response(error):
    if isinstance(error, billing.BillingNotConfigured):
        return Response({"detail": "Card payments aren't set up yet."}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
    if isinstance(error, billing.BillingError):
        return Response({"detail": str(error)}, status=status.HTTP_400_BAD_REQUEST)
    logger.exception("Stripe request failed")
    return Response({"detail": "We couldn't reach our payment provider. Please try again."}, status=status.HTTP_502_BAD_GATEWAY)


class OrderPayView(APIView):
    """POST: start paying for one of the user's unpaid orders. Returns {url} for Stripe Checkout."""

    permission_classes = [IsAuthenticated]

    def post(self, request, order_id):
        order = _orders_for(request.user).filter(pk=order_id).first()
        if order is None:
            return Response({"detail": "Order not found."}, status=status.HTTP_404_NOT_FOUND)
        try:
            return Response({"url": billing.order_checkout_url(order, request)})
        except (billing.BillingError, stripe.StripeError) as error:
            return _billing_error_response(error)


class PlanCheckoutView(APIView):
    """POST {plan, delivery}: move to a paid weekly plan, picked up (default) or delivered.

    Returns {url} to pay on Stripe Checkout, or {user} when an existing subscription was switched.
    """

    permission_classes = [IsAuthenticated]

    def post(self, request):
        try:
            delivery = request.data.get("delivery") in (True, "true", "1", 1)
            result = billing.start_plan_change(request.user, request.data.get("plan"), request, delivery=delivery)
        except (billing.BillingError, stripe.StripeError) as error:
            return _billing_error_response(error)
        if "user" in result:
            return Response({"user": UserSerializer(result["user"]).data})
        return Response({"url": result["url"]})


class CheckoutConfirmView(APIView):
    """POST {session_id}: after returning from Stripe, record the payment if it went through.

    The webhook does the same thing; this makes it show up instantly (and work locally without one).
    """

    permission_classes = [IsAuthenticated]

    def post(self, request):
        session_id = request.data.get("session_id")
        if not isinstance(session_id, str) or not session_id.startswith("cs_"):
            return Response({"detail": "Missing checkout session."}, status=status.HTTP_400_BAD_REQUEST)
        try:
            session = billing.retrieve_session(session_id)
        except (billing.BillingError, stripe.StripeError) as error:
            return _billing_error_response(error)

        # Only the customer who paid can confirm their own session.
        if (session.get("metadata") or {}).get("user_id") != str(request.user.pk):
            return Response({"detail": "Checkout session not found."}, status=status.HTTP_404_NOT_FOUND)

        billing.fulfill_checkout_session(session)
        request.user.refresh_from_db()
        paid = session.get("payment_status") == "paid" or session.get("status") == "complete"
        return Response({"paid": paid, "user": UserSerializer(request.user).data})


@method_decorator(csrf_exempt, name="dispatch")
class StripeWebhookView(APIView):
    """Stripe calls this with payment events. Authenticated by Stripe's signature, not a login."""

    authentication_classes = []
    permission_classes = [AllowAny]

    def post(self, request):
        try:
            event_type = billing.handle_webhook(request.body, request.headers.get("Stripe-Signature", ""))
        except billing.BillingNotConfigured:
            return Response({"detail": "Webhook not configured."}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
        except (ValueError, stripe.SignatureVerificationError):
            return Response({"detail": "Invalid signature."}, status=status.HTTP_400_BAD_REQUEST)
        return Response({"received": event_type})



# --- Weekly boxes --------------------------------------------------------------------


def _week_param(value):
    """A week's Monday from ?week=YYYY-MM-DD (or the body), defaulting to the upcoming box."""
    from datetime import date

    if not value:
        return boxes.upcoming_week()
    try:
        return boxes.week_start_for(date.fromisoformat(str(value)))
    except ValueError:
        raise boxes.BoxError("Pick a valid week.")


def _box_response(user, week, box):
    return Response(boxes.serialize(user, week, box))


def _box_error(error):
    return Response({"detail": str(error)}, status=error.status)


class WeeklyBoxView(APIView):
    """GET ?week=YYYY-MM-DD: the subscriber's box for that week (default: the upcoming one)."""

    permission_classes = [IsAuthenticated]

    def get(self, request):
        try:
            week = _week_param(request.query_params.get("week"))
            return _box_response(request.user, week, boxes.box_for(request.user, week))
        except boxes.BoxError as error:
            return _box_error(error)


class WeeklyBoxMealView(APIView):
    """POST {week, meal_id, action: "add" | "remove"}: change one meal in the box."""

    permission_classes = [IsAuthenticated]

    def post(self, request):
        try:
            week = _week_param(request.data.get("week"))
            try:
                meal_id = int(request.data.get("meal_id"))
            except (TypeError, ValueError):
                raise boxes.BoxError("Choose a meal.")
            action = request.data.get("action")
            if action == "add":
                box = boxes.add_meal(request.user, week, meal_id)
            elif action == "remove":
                box = boxes.remove_meal(request.user, week, meal_id)
            else:
                raise boxes.BoxError("Unknown action.")
            return _box_response(request.user, week, box)
        except boxes.BoxError as error:
            return _box_error(error)


class WeeklyBoxSkipView(APIView):
    """POST {week, skip: true|false}: skip a week (credited to the next charge) or undo it."""

    permission_classes = [IsAuthenticated]

    def post(self, request):
        try:
            week = _week_param(request.data.get("week"))
            skip = request.data.get("skip") in (True, "true", "1", 1)
            try:
                box = boxes.set_skipped(request.user, week, skip)
            except (billing.BillingError, stripe.StripeError):
                logger.exception("Couldn't update the skip credit for %s", request.user.pk)
                raise boxes.BoxError("We couldn't update this week right now. Please try again.", status=502)
            return _box_response(request.user, week, box)
        except boxes.BoxError as error:
            return _box_error(error)
