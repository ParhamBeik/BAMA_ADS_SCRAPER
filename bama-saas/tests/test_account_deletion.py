"""Deleting an account removes that person's rows, and nothing else."""

from __future__ import annotations

import pytest
from django.apps import apps
from django.contrib.sessions.models import Session
from rest_framework.test import APIClient
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken, OutstandingToken

from apps.accounts import deletion
from apps.accounts.models import AlertDelivery, AlertRule, Favorite, User, Watchlist
from apps.core.models import Ad, Brand, Model
from tests.test_api import _register
from tests.test_auth_phone import (  # noqa: F401 (fixtures)
    PASSWORD,
    allow_another_code,
    ask,
    enter,
    last_code,
    messages,
    phone_on,
    wrong,
)

pytestmark = pytest.mark.django_db

GOES = {
    "accounts.Favorite.user", "accounts.Watchlist.user", "accounts.AlertRule.user",
    "accounts.AlertDelivery.user", "accounts.User_groups.user",
    "accounts.User_user_permissions.user", "admin.LogEntry.user",
    "token_blacklist.OutstandingToken.user",
}
# The row stays and only the person's name on it is emptied.
STAYS = {"ml.ReviewDecision.reviewer"}


def test_every_table_that_points_at_an_account_has_a_decision():
    """A new one fails here: add it to GOES or STAYS, and tell the person on the
    account page and in the privacy text what happens to it."""
    found = {
        f"{model._meta.app_label}.{model.__name__}.{field.name}"
        for model in apps.get_models(include_auto_created=True)
        for field in model._meta.concrete_fields
        if field.is_relation and field.related_model is User
    }
    assert found == GOES | STAYS


def remove(client, **proof):
    return client.delete("/api/auth/account/", proof, format="json")


def person(email, ad):
    """An account with one row of every kind a member can have, on two devices."""
    client = APIClient()
    assert _register(client, email, PASSWORD).status_code == 201
    other_device = APIClient()
    credentials = {"email": email, "password": PASSWORD}
    assert other_device.post("/api/auth/login/", credentials, format="json").status_code == 200
    # One spent (blacklisted) token and one live one, as an API client leaves them.
    pair = APIClient().post("/api/auth/token/", credentials, format="json").json()
    assert APIClient().post("/api/auth/token/refresh/", {"refresh": pair["refresh"]},
                            format="json").status_code == 200
    user = User.objects.get(email=email)
    Favorite.objects.create(user=user, ad=ad)
    Watchlist.objects.create(user=user, model=ad.model)
    rule = AlertRule.objects.create(user=user, model=ad.model)
    AlertDelivery.objects.create(user=user, ad=ad, rule=rule)
    return client, other_device, user


def rows(user):
    uid = str(user.pk)
    owned = [m.objects.filter(user=user).count()
             for m in (Favorite, Watchlist, AlertRule, AlertDelivery)]
    sessions = sum(s.get_decoded().get("_auth_user_id") == uid for s in Session.objects.all())
    # By the id inside the token text: the owner column is emptied by the library.
    from rest_framework_simplejwt.state import token_backend
    tokens = [t for t in OutstandingToken.objects.all()
              if str(token_backend.decode(t.token, verify=False)["user_id"]) == uid]
    spent = BlacklistedToken.objects.filter(token__in=tokens).count()
    return [User.objects.filter(pk=user.pk).count(), *owned, sessions, len(tokens), spent]


@pytest.fixture
def ad(db):
    brand = Brand.objects.create(slug="b", name_fa="برند")
    return Ad.objects.create(code="keep1", brand=brand, title="مدل", current_price=10**9,
                             model=Model.objects.create(brand=brand, name_fa="مدل"))


def test_only_the_askers_rows_go(ad):
    client, other_device, asker = person("asker@example.com", ad)
    neighbour_client, _, neighbour = person("neighbour@example.com", ad)
    full = [1, 1, 1, 1, 1, 2, 2, 1]
    assert rows(asker) == rows(neighbour) == full

    assert remove(client, password=PASSWORD).status_code == 204

    assert rows(asker) == [0] * 8
    assert rows(neighbour) == full
    assert Ad.objects.filter(code="keep1").exists() and Model.objects.count() == 1
    for device in (client, other_device):
        assert device.get("/api/auth/me/").json()["user"] is None
    assert neighbour_client.get("/api/auth/me/").json()["user"]["email"] == neighbour.email
    # The address is free again and opens a new, empty account.
    fresh = APIClient()
    assert _register(fresh, "asker@example.com", PASSWORD).status_code == 201
    assert fresh.get("/api/favorites/").json()["count"] == 0


@pytest.mark.parametrize("proof", [{}, {"password": "wrong"}, {"password": None},
                                   {"sms_code": "123456"}])
def test_being_signed_in_is_not_enough(ad, proof):
    client, _, user = person("careful@example.com", ad)
    before = rows(user)
    answer = remove(client, **proof)
    assert answer.status_code == 400 and answer.json()["reason"] == "password_wrong"
    assert rows(user) == before


def test_a_visitor_deletes_nothing():
    assert remove(APIClient(), password=PASSWORD).status_code in (401, 403)
    assert APIClient().post("/api/auth/account/code/").status_code in (401, 403)


@pytest.mark.parametrize("flag", ["is_staff", "is_superuser"])
def test_an_operator_account_is_refused(ad, flag):
    client, _, user = person("ops@example.com", ad)
    User.objects.filter(pk=user.pk).update(**{flag: True})
    answer = remove(client, password=PASSWORD)
    assert answer.status_code == 403 and answer.json()["reason"] == "staff_account"
    assert client.post("/api/auth/account/code/").status_code == 403
    assert User.objects.filter(pk=user.pk).exists()


def test_a_failure_half_way_removes_nothing(ad, monkeypatch):
    client, _, user = person("whole@example.com", ad)
    before = rows(user)

    def broken(_):
        raise RuntimeError("half way")

    monkeypatch.setattr(deletion, "end_sessions", broken)
    client.raise_request_exception = False
    assert remove(client, password=PASSWORD).status_code == 500
    assert rows(user) == before


def test_an_email_account_can_go_while_phone_codes_are_off(settings, ad):
    settings.PHONE_SIGN_IN_ENABLED = False
    client, _, user = person("off@example.com", ad)
    assert client.post("/api/auth/account/code/").status_code == 404
    assert remove(client, password=PASSWORD).status_code == 204
    assert not User.objects.filter(pk=user.pk).exists()


def test_a_phone_only_account_needs_a_fresh_deletion_code(settings, last_code):  # noqa: F811
    client = APIClient()
    ask()
    assert enter(last_code(), client=client).status_code == 200
    user = User.objects.get()

    # A sign-in code is not a deletion code.
    allow_another_code()
    ask()
    assert remove(client, sms_code=last_code()).json()["reason"] == "code_expired"

    assert client.post("/api/auth/account/code/").status_code == 200
    assert messages(settings)[-1][0] == user.phone
    assert remove(client, sms_code=wrong(last_code())).json()["reason"] == "code_wrong"
    assert User.objects.filter(pk=user.pk).exists()
    # And a deletion code does not sign anyone in.
    assert enter(last_code()).status_code == 400
    assert remove(client, sms_code=last_code()).status_code == 204
    assert not User.objects.exists()


def test_a_phone_only_account_waits_while_codes_are_off(settings, last_code):  # noqa: F811
    client = APIClient()
    ask()
    enter(last_code(), client=client)
    settings.PHONE_SIGN_IN_ENABLED = False
    assert remove(client, sms_code="123456").status_code == 404
    assert User.objects.count() == 1
