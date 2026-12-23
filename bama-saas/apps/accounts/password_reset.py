"""Password reset by email.

Off until every mail setting is filled in (``PASSWORD_RESET_ENABLED`` in
config/settings.py). Nothing here may tell a caller whether an address has an
account, and that includes how long the answer takes: the lookup and the SMTP
conversation both run after the response, on ``_mailer``.

The link is Django's own signed token. It carries no row to clean up, and it
dies once the password changes, the user signs in, or an hour passes.
"""

from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor

from django.conf import settings
from django.contrib.auth.tokens import default_token_generator
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.mail import send_mail
from django.db import connection
from django.utils.encoding import force_bytes, force_str
from django.utils.http import urlsafe_base64_decode, urlsafe_base64_encode

from apps.accounts.models import User

log = logging.getLogger("bama.accounts")

# One mail per account in this window, so the form cannot be used to flood
# somebody's inbox from many addresses. The caller is not told.
MAIL_EVERY_SECONDS = 300

# Two threads bound how many slow mail servers a worker process can wait on.
_mailer = ThreadPoolExecutor(max_workers=2, thread_name_prefix="password-reset")

SUBJECT = "بازیابی گذرواژه"
BODY = """برای حساب شما در {site} بازیابی گذرواژه درخواست شده است.

برای انتخاب گذرواژه جدید این پیوند را باز کنید:
{link}

این پیوند تا یک ساعت و فقط یک بار کار می‌کند.
اگر شما این درخواست را نداده‌اید، این پیام را نادیده بگیرید. گذرواژه شما تغییر نکرده است.
"""


def request_reset(email: str) -> None:
    """Queue the mail. Does the same work here for every address."""
    _mailer.submit(_run, email)


def _run(email: str) -> None:
    try:
        send_reset(email)
    except Exception as exc:  # noqa: BLE001 — a thread has nobody to raise to
        # The type only: SMTP errors quote the recipient's address.
        log.error("password reset mail failed: %s", type(exc).__name__)
    finally:
        connection.close()


def send_reset(email: str) -> None:
    for user in User.objects.filter(email__iexact=email, is_active=True):
        if not user.has_email:
            continue  # a phone-only account's address is a placeholder
        key = f"password-reset-mail:{user.pk}"
        if not cache.add(key, 1, MAIL_EVERY_SECONDS):
            continue
        # In the fragment, which browsers never send: the token stays out of
        # the proxy logs and the Referer header.
        uid = urlsafe_base64_encode(force_bytes(user.pk))
        link = (f"{settings.SITE_URL}/reset-password"
                f"#uid={uid}&token={default_token_generator.make_token(user)}")
        try:
            # To the stored address, never the typed one.
            send_mail(SUBJECT, BODY.format(site=settings.SITE_URL, link=link),
                      settings.DEFAULT_FROM_EMAIL, [user.email])
        except Exception:
            cache.delete(key)  # nothing arrived, so asking again must work
            raise


def user_for(uid: str, token: str) -> User | None:
    """The account a link belongs to, or ``None`` for any link that is not good."""
    try:
        user = User.objects.get(pk=force_str(urlsafe_base64_decode(uid)), is_active=True)
    except (User.DoesNotExist, ValueError, ValidationError):  # not base64, or not a UUID
        return None
    return user if default_token_generator.check_token(user, token) else None
