"""Sending one sign-in code by SMS. The only file that knows a sender exists.

A sender has one method, ``send_code(number, sms_code)``, and raises
``SmsError`` when the message was not accepted. There is no real provider yet:
adding one means a class here and its name in ``SENDERS``.

A code, a phone number or a provider's key must never reach a log, so errors
carry only a short reason, never the provider's text or the request.
"""

from __future__ import annotations

import os

from django.conf import settings


class SmsError(Exception):
    """The message was not accepted. ``str()`` is safe to log."""


class PretendSender:
    """Development and tests: writes the message to a private file, sends nothing."""

    def send_code(self, number: str, sms_code: str) -> None:
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW
        with open(os.open(settings.SMS_PRETEND_FILE, flags, 0o600), "a") as out:
            out.write(f"{number} {sms_code}\n")


SENDERS = {"pretend": PretendSender}


def sender():
    """The configured sender, or ``None``. A deployed site has none yet, because
    settings.py names the pretend one only under DEBUG."""
    chosen = SENDERS.get(settings.SMS_SENDER)
    return chosen() if chosen else None
