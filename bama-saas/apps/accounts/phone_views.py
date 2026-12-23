"""Signing in with a phone code, the number on an account, and closing an account.

The rules are in ``phone.py`` and the sender in ``sms.py``; this file only joins
them to users and sessions.

One flow serves sign-in and sign-up, so no answer says which one a number would
get. A code is always sent. Whether the number is known, new, closed or already
on another account is said only after the code proves the person holds it.
"""

from __future__ import annotations

import logging

from django.contrib.auth import login, logout
from django.db import IntegrityError, transaction
from rest_framework import status
from rest_framework.exceptions import NotFound
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from apps.accounts import phone
from apps.accounts.deletion import delete_account
from apps.accounts.models import User
from apps.accounts.serializers import user_payload

log = logging.getLogger("bama.accounts")

CODE_SENT = "کد را به این شماره فرستادیم."
REFUSALS = {
    "account_closed": (status.HTTP_403_FORBIDDEN, "این حساب بسته شده است."),
    "password_wrong": (status.HTTP_400_BAD_REQUEST, "گذرواژه درست نیست."),
    "phone_only": (status.HTTP_400_BAD_REQUEST,
                   "این شماره تنها راه ورود به حساب است."),
    "phone_taken": (status.HTTP_409_CONFLICT,
                    "این شماره روی حساب دیگری ثبت شده است."),
    "staff_account": (status.HTTP_403_FORBIDDEN,
                      "حساب مدیر از این صفحه حذف نمی‌شود."),
    "use_password": (status.HTTP_400_BAD_REQUEST,
                     "برای این حساب گذرواژه را وارد کنید."),
}


def refuse(reason: str) -> Response:
    code, message = REFUSALS[reason]
    return Response({"detail": message, "reason": reason}, status=code)


def _field(request, name: str) -> str:
    value = request.data.get(name) if isinstance(request.data, dict) else None
    return value if isinstance(value, str) else ""


def link_purpose(user) -> str:
    return f"link:{user.pk}"


def delete_purpose(user) -> str:
    return f"delete:{user.pk}"


def _is_operator(user) -> bool:
    return user.is_staff or user.is_superuser


class PhoneView(APIView):
    """404 while the feature is off, and ``PhoneError`` turned into an answer."""

    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "phone_code"

    def available(self, request) -> bool:
        return phone.enabled()

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if not self.available(request):
            raise NotFound("Phone sign-in is not switched on.")

    def handle_exception(self, exc):
        if not isinstance(exc, phone.PhoneError):
            return super().handle_exception(exc)
        response = Response({"detail": exc.message, "reason": exc.reason}, status=exc.status)
        if exc.retry_after:
            response.data["retry_after"] = exc.retry_after
            response["Retry-After"] = str(exc.retry_after)
        return response


class PhoneCodeView(PhoneView):
    """Send a sign-in code to any mobile number, with an account or without."""

    permission_classes = [AllowAny]

    def post(self, request):
        number = phone.normalize(_field(request, "phone"))
        return Response({"detail": CODE_SENT, **phone.request_code(number)})


def _account_for(number: str) -> User:
    """The account this proven number opens, made now if there is none."""
    user = User.objects.filter(phone=number).first()
    if user is not None:
        return user
    try:
        with transaction.atomic():
            return User.objects.create_phone_user(number)
    except IntegrityError:
        # The number reached an account in the same instant.
        return User.objects.get(phone=number)


class PhoneSignInView(PhoneView):
    """Exchange a code for a session. Answers in the same shape as ``login/``."""

    permission_classes = [AllowAny]
    throttle_scope = "phone_check"

    def post(self, request):
        number = phone.normalize(_field(request, "phone"))
        phone.check_code(number, _field(request, "sms_code"))
        user = _account_for(number)
        if not user.is_active:
            return refuse("account_closed")
        login(request, user)
        return Response(user_payload(user))


class PhoneLinkCodeView(PhoneView):
    """Send a code to a number a signed-in member wants on their account.

    The number becomes a way in, so the password is asked for first: a borrowed
    unlocked laptop must not be enough to keep a permanent door open. A
    phone-only member has no password to ask for, so cannot swap numbers here.
    """

    permission_classes = [IsAuthenticated]

    def post(self, request):
        if not request.user.has_email:
            return refuse("phone_only")
        number = phone.normalize(_field(request, "phone"))
        if not request.user.check_password(_field(request, "password")):
            return refuse("password_wrong")
        sent = phone.request_code(number, link_purpose(request.user))
        return Response({"detail": CODE_SENT, **sent})


class PhoneLinkView(PhoneView):
    """POST: put the proven number on this account. DELETE: take it off."""

    permission_classes = [IsAuthenticated]
    throttle_scope = "phone_check"

    def post(self, request):
        number = phone.normalize(_field(request, "phone"))
        phone.check_code(number, _field(request, "sms_code"), link_purpose(request.user))
        try:
            with transaction.atomic():
                User.objects.filter(pk=request.user.pk).update(phone=number)
        except IntegrityError:
            return refuse("phone_taken")
        request.user.refresh_from_db()
        log.info("phone added for user %s", request.user.pk)
        return Response(user_payload(request.user))

    def delete(self, request):
        if not request.user.has_email:
            return refuse("phone_only")
        if not request.user.check_password(_field(request, "password")):
            return refuse("password_wrong")
        request.user.phone = None
        request.user.save(update_fields=["phone"])
        log.info("phone removed for user %s", request.user.pk)
        return Response(user_payload(request.user))


class AccountDeleteCodeView(PhoneView):
    """Send a deletion code to a phone-only member's own number, never another."""

    permission_classes = [IsAuthenticated]

    def post(self, request):
        user = request.user
        if _is_operator(user):
            return refuse("staff_account")
        if user.has_email:
            return refuse("use_password")
        return Response({"detail": CODE_SENT,
                         **phone.request_code(user.phone, delete_purpose(user))})


class AccountDeleteView(PhoneView):
    """Delete the caller's own account, at once and for good.

    Being signed in is not enough: an account with an email proves itself with
    its password, a phone-only one with a fresh code that does nothing else.
    """

    permission_classes = [IsAuthenticated]
    throttle_scope = "password"

    def available(self, request) -> bool:
        # A password needs no SMS, so an email account can always be deleted.
        return request.user.has_email or phone.enabled()

    def delete(self, request):
        user = request.user
        if _is_operator(user):
            return refuse("staff_account")
        if user.has_email:
            if not user.check_password(_field(request, "password")):
                return refuse("password_wrong")
        else:
            phone.check_code(user.phone, _field(request, "sms_code"), delete_purpose(user))
        uid = user.pk
        delete_account(user)
        logout(request)
        log.info("account %s deleted by its owner", uid)
        return Response(status=status.HTTP_204_NO_CONTENT)
