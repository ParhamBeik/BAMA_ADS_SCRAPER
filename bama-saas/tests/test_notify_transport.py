import logging

import pytest
import requests

from apps.core import notify


def test_telegram_failure_does_not_log_token(settings, monkeypatch, caplog):
    token = "test-secret-token"
    settings.BAMA_TELEGRAM_TOKEN = token

    def fail(url, **_kwargs):
        raise requests.ConnectionError(f"failed to connect to {url}")

    monkeypatch.setattr(notify.requests, "post", fail)

    with caplog.at_level(logging.WARNING, logger="bama.notify"):
        assert notify.send_telegram("message", "chat") is False

    assert token not in caplog.text
    assert "ConnectionError" in caplog.text


class _Clock:
    """A cache whose timeouts expire when the test says so."""

    def __init__(self):
        self.now, self.data = 0, {}

    def get(self, key):
        value, until = self.data.get(key, (None, 0))
        return value if self.now < until else None

    def set(self, key, value, timeout):
        self.data[key] = (value, self.now + timeout)

    def delete(self, key):
        self.data.pop(key, None)


@pytest.fixture
def telegram(settings, monkeypatch):
    """Telegram as a switch: set ``status`` to None for unreachable."""
    settings.BAMA_TELEGRAM_TOKEN = "t"

    class Fake:
        status, calls, clock = None, 0, _Clock()

    def post(_url, **_kwargs):
        Fake.calls += 1
        if Fake.status is None:
            raise requests.ConnectionError("refused")
        response = requests.Response()
        response.status_code = Fake.status
        return response

    monkeypatch.setattr(notify.requests, "post", post)
    monkeypatch.setattr(notify, "cache", Fake.clock)
    return Fake


def test_an_outage_is_tried_about_once_an_hour_not_every_tick(telegram):
    # A day of ticks eight minutes apart, ten messages waiting at each.
    for _ in range(24 * 60 // 8):
        for _ in range(10):
            notify.send_telegram("m", "chat")
        telegram.clock.now += 8 * 60
    assert telegram.calls <= 26


def test_a_confirmed_send_ends_the_back_off(telegram):
    notify.send_telegram("m", "chat")
    telegram.clock.now += notify.PAUSE_FIRST
    telegram.status = 200
    assert notify.send_telegram("m", "chat") is True
    assert notify.send_telegram("m", "chat") is True

    # The next outage starts from the short pause again.
    telegram.status = None
    notify.send_telegram("m", "chat")
    telegram.clock.now += notify.PAUSE_FIRST
    assert notify.telegram_paused() is False


@pytest.mark.parametrize("status,paused", [(400, False), (403, False), (429, True), (502, True)])
def test_one_refused_message_does_not_silence_the_rest(telegram, status, paused):
    telegram.status = status
    assert notify.send_telegram("m", "chat") is False
    assert notify.telegram_paused() is paused
