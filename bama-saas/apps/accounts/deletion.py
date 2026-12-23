"""Deleting one account: exactly which rows go, all of them or none.

There is no backup to bring one person back from and no waiting period, so the
views ask for proof of identity first. ``tests/test_account_deletion.py`` fails
when a new table points at an account and nobody decided what happens to it.
"""

from __future__ import annotations

from django.contrib.sessions.models import Session
from django.db import transaction
from rest_framework_simplejwt.token_blacklist.models import OutstandingToken

from apps.accounts.models import User


def delete_account(user: User) -> None:
    """Remove ``user`` and everything that is only theirs. No ad or price goes."""
    with transaction.atomic():
        # Nothing new may be written for this person until the end.
        User.objects.select_for_update().filter(pk=user.pk).first()
        # The library only empties the owner of these and keeps the token text,
        # which carries the person's id. Blacklist rows go with their token.
        OutstandingToken.objects.filter(user=user).delete()
        # Saved ads, followed cars, alert rules and alerts cascade from here.
        User.objects.filter(pk=user.pk).delete()
        end_sessions(user)


def end_sessions(user: User) -> int:
    """Delete every browser session of ``user``, expired ones included.

    Django keys sessions by an opaque id with no user column, so the only way to
    find them is to decode each one: affordable while the site is this small.
    """
    uid = str(user.pk)
    keys = [row.pk for row in Session.objects.iterator()
            if row.get_decoded().get("_auth_user_id") == uid]
    Session.objects.filter(pk__in=keys).delete()
    return len(keys)
