"""Sign-in with a phone code. One test per rule in ``phone.py`` and its views."""

from __future__ import annotations

import logging
from unittest import mock

import pytest
from django.core import mail
from django.core.cache import cache
from rest_framework.test import APIClient
from rest_framework.throttling import ScopedRateThrottle

from apps.accounts import password_reset, phone, sms
from apps.accounts.models import User, Watchlist
from tests.test_api import _register

pytestmark = pytest.mark.django_db

LOCAL, STORED, OTHER = "09121234567", "+989121234567", "09350000000"
PASSWORD = "StrongPass1!"


@pytest.fixture(autouse=True)
def phone_on(settings, tmp_path):
    settings.PHONE_SIGN_IN_ENABLED = True
    settings.SMS_SENDER = "pretend"
    settings.SMS_PRETEND_FILE = tmp_path / "sms.txt"


def messages(settings):
    path = settings.SMS_PRETEND_FILE
    return [line.split() for line in path.read_text().splitlines()] if path.exists() else []


@pytest.fixture
def last_code(settings):
    return lambda: messages(settings)[-1][1]


def wrong(code):
    return f"{(int(code) + 1) % 1_000_000:06d}"


def post(path, body, client=None):
    return (client or APIClient()).post(f"/api/auth/{path}", body, format="json")


def ask(number=LOCAL):
    return post("phone/code/", {"phone": number})


def enter(code, number=LOCAL, client=None):
    return post("phone/sign-in/", {"phone": number, "sms_code": code}, client)


def allow_another_code():
    """Skip the one-minute wait without touching the codes or the counters."""
    for key in [k for k in cache._cache if "phone:wait:" in k]:
        cache.delete(key.split(":", 2)[2])


# --- the switch -------------------------------------------------------------


@pytest.mark.parametrize("change", [{"PHONE_SIGN_IN_ENABLED": False}, {"SMS_SENDER": ""}])
def test_refused_unless_switched_on_and_able_to_send(settings, change):
    for name, value in change.items():
        setattr(settings, name, value)
    member = APIClient()
    assert _register(member, "off@example.com").status_code == 201
    assert APIClient().get("/api/auth/me/").json()["features"]["phone_sign_in"] is False
    assert ask().status_code == enter("123456").status_code == 404
    assert post("phone/link/code/", {"phone": LOCAL, "password": PASSWORD}, member).status_code == 404
    assert post("phone/link/", {"phone": LOCAL, "sms_code": "1"}, member).status_code == 404
    assert member.delete("/api/auth/phone/link/", {"password": PASSWORD}, format="json").status_code == 404
    assert messages(settings) == []


def test_offered_when_ready():
    assert APIClient().get("/api/auth/me/").json()["features"]["phone_sign_in"] is True


def test_email_sign_in_works_the_same_with_phone_on_and_off(settings):
    _register(APIClient(), "mail@example.com", PASSWORD)
    answers = []
    for on in (True, False):
        settings.PHONE_SIGN_IN_ENABLED = on
        good = post("login/", {"email": "mail@example.com", "password": PASSWORD})
        bad = post("login/", {"email": "mail@example.com", "password": "no"})
        answers.append((good.status_code, good.json(), bad.status_code, bad.json()))
    assert answers[0] == answers[1]
    assert (answers[0][0], answers[0][2]) == (200, 401)


# --- one number, one form, one account --------------------------------------


@pytest.mark.parametrize("written", [
    "09121234567", "9121234567", "+989121234567", "00989121234567", "989121234567",
    "+98 (0) 912 123 4567", "0912-123-4567", "۰۹۱۲۱۲۳۴۵۶۷", "٠٩١٢١٢٣٤٥٦٧",
    "\u202a+98 912 123 4567\u202c",
])
def test_every_way_of_writing_a_number_is_one_number(written):
    assert phone.normalize(written) == STORED


@pytest.mark.parametrize("bad", ["", None, 9121234567, ["0912"], "0912123456", "091212345678",
                                 "02112345678", "+14155550100", "abc"])
def test_anything_else_is_refused(settings, bad):
    response = ask(bad)
    assert (response.status_code, response.json()["reason"]) == (400, "phone_invalid")
    assert messages(settings) == []


def test_sign_up_then_sign_in_is_the_same_account(last_code):
    for number in ("0912 123 4567", "+98۹۱۲۱۲۳۴۵۶۷"):
        ask(number)
        assert enter(last_code(), number).status_code == 200
        allow_another_code()
    user = User.objects.get()
    assert (user.phone, user.is_staff, user.is_superuser) == (STORED, False, False)


def test_the_session_is_the_ordinary_one_and_shows_no_full_number(last_code):
    ask()
    client = APIClient()
    response = enter(last_code(), client=client)
    account = {"email": "", "phone": "0912•••4567", "is_staff": False}
    assert response.json() == account, "neither the number nor the placeholder address"
    assert client.cookies["sessionid"]["httponly"]
    me = client.get("/api/auth/me/")
    assert me.json()["user"] == account
    assert client.get("/api/favorites/").status_code == 200
    assert post("logout/", {}, client).status_code == 204
    assert client.get("/api/auth/me/").json()["authenticated"] is False


# --- the code ---------------------------------------------------------------


def test_the_code_is_kept_only_as_a_hash(last_code):
    ask()
    kept = [f"{k} {cache.get(k.split(':', 2)[2])}" for k in list(cache._cache) if "phone:" in k]
    assert kept
    assert not any(last_code() in item.split() or "9121234567" in item for item in kept)


def test_the_code_accepts_persian_and_arabic_digits(last_code):
    for digits in ("۰۱۲۳۴۵۶۷۸۹", "٠١٢٣٤٥٦٧٨٩"):
        ask()
        assert enter(last_code().translate(str.maketrans("0123456789", digits))).status_code == 200
        allow_another_code()


def test_a_used_code_is_refused(last_code):
    ask()
    assert enter(last_code()).status_code == 200
    assert enter(last_code()).json()["reason"] == "code_expired"


def test_an_expired_code_is_refused(monkeypatch, last_code):
    monkeypatch.setattr(phone, "CODE_SECONDS", 0)
    ask()
    response = enter(last_code())
    assert (response.status_code, response.json()["reason"]) == (400, "code_expired")
    assert not User.objects.exists()


def test_a_wrong_code_then_the_right_one(last_code):
    ask()
    assert enter(wrong(last_code())).json()["reason"] == "code_wrong"
    assert enter(last_code()).status_code == 200


def test_tries_are_limited_and_the_right_code_then_fails(last_code):
    ask()
    reasons = [enter(wrong(last_code())).json()["reason"] for _ in range(phone.MAX_TRIES)]
    assert reasons == ["code_wrong"] * (phone.MAX_TRIES - 1) + ["code_too_many_tries"]
    assert enter(last_code()).json()["reason"] == "code_expired"
    assert not User.objects.exists()


def test_a_new_code_replaces_the_old_one(last_code):
    ask()
    old = last_code()
    allow_another_code()
    with mock.patch("apps.accounts.phone.secrets.randbelow", return_value=int(wrong(old))):
        ask()
    assert enter(old).json()["reason"] == "code_wrong"
    assert enter(last_code()).status_code == 200


def test_a_code_for_one_number_does_not_open_another(last_code):
    ask()
    assert enter(last_code(), OTHER).json()["reason"] == "code_expired"


# --- limits -----------------------------------------------------------------


def test_one_code_a_minute_per_number(settings):
    assert ask().json()["resend_in"] == phone.RESEND_SECONDS
    response = ask("+989121234567")
    assert (response.status_code, response.json()["reason"]) == (429, "phone_wait")
    assert 0 < response.json()["retry_after"] <= phone.RESEND_SECONDS
    assert len(messages(settings)) == 1
    assert ask(OTHER).status_code == 200, "another number is not affected"


@pytest.mark.parametrize("name", ["PHONE_CODES_PER_HOUR", "PHONE_CODES_PER_DAY"])
def test_codes_per_number_are_capped(settings, name):
    setattr(settings, name, 2)
    for _ in range(2):
        assert ask().status_code == 200
        allow_another_code()
    response = ask()
    assert (response.status_code, response.json()["reason"]) == (429, "phone_too_many_codes")
    assert len(messages(settings)) == 2


def test_the_whole_site_has_a_daily_ceiling(settings):
    settings.PHONE_CODES_SITE_PER_DAY = 1
    assert ask().status_code == 200
    response = ask(OTHER)
    assert (response.status_code, response.json()["reason"]) == (503, "sms_busy")


@pytest.mark.parametrize("scope,call", [
    ("phone_code", lambda n: ask(f"0912000000{n}")), ("phone_check", lambda n: enter("000000")),
])
def test_too_many_requests_from_one_address(scope, call):
    with mock.patch.object(ScopedRateThrottle, "THROTTLE_RATES", {scope: "2/hour"}):
        answers = [call(n) for n in range(3)]
    assert [a.status_code == 429 for a in answers] == [False, False, True]
    assert "reason" not in answers[2].json(), "the address limit, not a per-number one"


def test_a_failed_send_says_so_and_does_not_start_the_wait(caplog):
    with mock.patch.object(sms.PretendSender, "send_code", side_effect=sms.SmsError("refused")):
        for _ in range(2):
            response = ask()
            assert (response.status_code, response.json()["reason"]) == (503, "sms_failed")
    assert "9121234567" not in caplog.text


# --- says nothing about who has an account ----------------------------------


def test_the_same_answer_for_known_unknown_and_closed_numbers(settings):
    User.objects.create_phone_user(STORED)
    closed = User.objects.create_phone_user("+989350000001")
    User.objects.filter(pk=closed.pk).update(is_active=False)
    answers = [ask(n) for n in (LOCAL, "09350000001", "09350000002")]
    assert {(a.status_code, a.content) for a in answers} == {(200, answers[0].content)}
    assert len(messages(settings)) == 3, "a silent refusal would itself be an answer"
    wrongs = {enter(wrong(code), number).content for number, code in messages(settings)}
    assert len(wrongs) == 1


def test_a_closed_account_is_refused_after_the_code(last_code):
    User.objects.create_phone_user(STORED)
    User.objects.update(is_active=False)
    ask()
    client = APIClient()
    response = enter(last_code(), client=client)
    assert (response.status_code, response.json()["reason"]) == (403, "account_closed")
    assert "sessionid" not in client.cookies


def test_no_code_or_number_reaches_a_log_or_an_answer(caplog, capsys, last_code):
    caplog.set_level(logging.DEBUG)
    answers = [ask()]
    code = last_code()
    answers += [ask(), enter(wrong(code)), enter(code)]
    everything = caplog.text + "".join(capsys.readouterr()) + "".join(
        a.content.decode() for a in answers)
    assert code not in everything
    assert "9121234567" not in everything


# --- an email member and their number ---------------------------------------


@pytest.fixture
def member():
    client = APIClient()
    assert _register(client, "member@example.com", PASSWORD).status_code == 201
    return client


def ask_link(client, number=LOCAL, password=PASSWORD):
    return post("phone/link/code/", {"phone": number, "password": password}, client)


def link(client, code, number=LOCAL):
    return post("phone/link/", {"phone": number, "sms_code": code}, client)


def test_a_linked_number_opens_the_same_account(member, last_code):
    owner = User.objects.get()
    Watchlist.objects.create(user=owner, brand_slug="b")
    assert ask_link(member).status_code == 200
    assert link(member, last_code()).json()["phone"] == "0912•••4567"
    ask()
    client = APIClient()
    assert enter(last_code(), client=client).json()["email"] == "member@example.com"
    assert client.get("/api/watchlists/").json()["count"] == 1
    assert User.objects.count() == 1


def test_linking_needs_the_password(member, settings):
    response = ask_link(member, password="nope")
    assert (response.status_code, response.json()["reason"]) == (400, "password_wrong")
    assert messages(settings) == []


def test_a_sign_in_code_cannot_link_and_a_link_code_cannot_sign_in(member, last_code):
    ask()
    assert link(member, last_code()).json()["reason"] == "code_expired"
    cache.clear()
    ask_link(member)
    assert enter(last_code()).json()["reason"] == "code_expired"


def test_a_number_on_another_account_is_refused_after_the_code(member, last_code):
    User.objects.create_phone_user(STORED)
    assert ask_link(member).status_code == 200
    response = link(member, last_code())
    assert (response.status_code, response.json()["reason"]) == (409, "phone_taken")
    assert User.objects.get(email="member@example.com").phone is None


def test_removing_a_number_needs_the_password(member):
    User.objects.update(phone=STORED)

    def remove(password):
        return member.delete("/api/auth/phone/link/", {"password": password}, format="json")

    assert remove("nope").json()["reason"] == "password_wrong"
    assert User.objects.get().phone == STORED
    assert remove(PASSWORD).json()["phone"] == ""
    assert User.objects.get().phone is None


def test_a_phone_only_account_cannot_lose_its_only_way_in(last_code):
    ask()
    client = APIClient()
    enter(last_code(), client=client)
    assert ask_link(client, OTHER).json()["reason"] == "phone_only"
    response = client.delete("/api/auth/phone/link/", {"password": ""}, format="json")
    assert response.json()["reason"] == "phone_only"
    assert User.objects.get().phone == STORED


def test_the_placeholder_address_gets_no_mail_and_cannot_be_registered(settings):
    settings.DEFAULT_FROM_EMAIL = "no-reply@cars.example"
    user = User.objects.create_phone_user(STORED)
    password_reset.send_reset(user.email)
    assert mail.outbox == []
    assert _register(APIClient(), "someone@phone.invalid").status_code == 400
