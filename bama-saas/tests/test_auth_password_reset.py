"""Password reset by email: off by default, silent about who has an account."""

from __future__ import annotations

import smtplib

import pytest
from django.core import mail
from django.core.cache import cache
from rest_framework.test import APIClient

from apps.accounts import password_reset
from apps.accounts.models import User
from tests.test_api import _register

ASK = "/api/auth/password-reset/"
CONFIRM = "/api/auth/password-reset/confirm/"
OLD, NEW = "StrongPass1!", "NewStrongPass2!"


@pytest.fixture
def reset_on(settings, monkeypatch):
    settings.PASSWORD_RESET_ENABLED = True
    settings.SITE_URL = "https://cars.example"
    settings.DEFAULT_FROM_EMAIL = "no-reply@cars.example"
    # A thread has its own connection and cannot see this test's transaction.
    monkeypatch.setattr(password_reset, "request_reset", password_reset.send_reset)


def ask(client, email):
    return client.post(ASK, {"email": email}, format="json")


def confirm(client, uid, token, password=NEW):
    return client.post(CONFIRM, {"uid": uid, "token": token, "new_password": password},
                       format="json")


def mailed_link():
    fragment = mail.outbox[-1].body.split("/reset-password#uid=")[1].split()[0]
    return fragment.split("&token=")


@pytest.mark.django_db
def test_reset_is_off_until_mail_is_configured(anonymous_client):
    User.objects.create_user(email="off@example.com", password=OLD)
    me = anonymous_client.get("/api/auth/me/").json()
    assert me["features"]["password_reset"] is False
    known, unknown = ask(anonymous_client, "off@example.com"), ask(anonymous_client, "no@example.com")
    assert known.status_code == unknown.status_code == 503
    assert known.json() == unknown.json()
    assert confirm(anonymous_client, "x", "y").status_code == 503
    assert mail.outbox == []


@pytest.mark.django_db
def test_the_answer_never_says_whether_an_account_exists(reset_on, anonymous_client):
    User.objects.create_user(email="known@example.com", password=OLD)
    User.objects.create_user(email="closed@example.com", password=OLD, is_active=False)
    answers = [ask(anonymous_client, e) for e in
               ("known@example.com", "stranger@example.com", "closed@example.com")]
    assert {(a.status_code, a.content) for a in answers} == {(202, b'{"ok":true}')}
    assert [m.to for m in mail.outbox] == [["known@example.com"]]


def test_the_lookup_and_the_mail_wait_until_after_the_answer(settings, monkeypatch):
    """No database fixture: a lookup inside the request would fail this test,
    and would also make a known address measurably slower."""
    settings.PASSWORD_RESET_ENABLED = True
    queued = []
    monkeypatch.setattr(password_reset._mailer, "submit", lambda *a: queued.append(a))
    assert ask(APIClient(), "known@example.com").status_code == 202
    assert queued == [(password_reset._run, "known@example.com")]


@pytest.mark.django_db
def test_a_link_changes_the_password_once_and_ends_sessions(reset_on, anonymous_client):
    _register(anonymous_client, "owner@example.com", OLD)
    ask(APIClient(), "OWNER@example.com")
    uid, token = mailed_link()
    stranger = APIClient()

    weak = confirm(stranger, uid, token, "12345678")
    assert weak.status_code == 400 and "new_password" in weak.json()
    assert confirm(stranger, uid, token).status_code == 200
    again = confirm(stranger, uid, token, "ThirdStrongPass3!")
    assert again.status_code == 400 and "token" in again.json()

    assert anonymous_client.get("/api/auth/me/").json()["authenticated"] is False
    login = {"email": "owner@example.com"}
    assert stranger.post("/api/auth/login/", {**login, "password": OLD},
                         format="json").status_code == 401
    assert stranger.post("/api/auth/login/", {**login, "password": NEW},
                         format="json").status_code == 200


@pytest.mark.django_db
def test_a_link_is_refused_when_it_is_old_forged_or_for_someone_else(
        reset_on, settings, anonymous_client):
    User.objects.create_user(email="a@example.com", password=OLD)
    User.objects.create_user(email="b@example.com", password=OLD)
    ask(anonymous_client, "a@example.com")
    uid_a, token_a = mailed_link()
    ask(anonymous_client, "b@example.com")
    uid_b, _ = mailed_link()
    for uid, token in ((uid_b, token_a), (uid_a, "forged"), ("%%%", token_a), ("AA", token_a)):
        cache.clear()  # more tries than the 5/min limit allows
        assert confirm(anonymous_client, uid, token).json() == {
            "token": ["This link is no longer valid."]}
    settings.PASSWORD_RESET_TIMEOUT = -1
    cache.clear()
    assert confirm(anonymous_client, uid_a, token_a).json() == {
        "token": ["This link is no longer valid."]}


@pytest.mark.django_db
def test_guessing_links_is_rate_limited(reset_on, anonymous_client):
    codes = [confirm(anonymous_client, "AA", "guess").status_code for _ in range(6)]
    assert codes == [400] * 5 + [429]


@pytest.mark.django_db
def test_one_mail_per_window_but_a_failed_send_can_be_retried(
        reset_on, anonymous_client, monkeypatch):
    User.objects.create_user(email="again@example.com", password=OLD)

    def refuse(*args, **kwargs):
        raise smtplib.SMTPServerDisconnected

    with monkeypatch.context() as broken:
        broken.setattr(password_reset, "send_mail", refuse)
        with pytest.raises(smtplib.SMTPServerDisconnected):
            password_reset.send_reset("again@example.com")
    for _ in range(3):
        assert ask(anonymous_client, "again@example.com").status_code == 202
    assert len(mail.outbox) == 1
