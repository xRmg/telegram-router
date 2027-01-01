from types import SimpleNamespace

import pytest
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)

from telegram_proxy.bot import FORWARDED_MESSAGE, ProxyBot, TelegramNotifier
from telegram_proxy.notifier import (
    PermanentDeliveryError,
    TemporaryDeliveryError,
    split_text,
    telegram_length,
)
from tests.helpers import FakeNotifier, make_config


class FakeBot:
    def __init__(self, error=None):
        self.error = error
        self.sent = []

    async def send_message(self, **arguments):
        if self.error:
            raise self.error
        self.sent.append(arguments)
        return SimpleNamespace(message_id=len(self.sent))


@pytest.mark.parametrize("text", ["short", "", "word " * 3000, "x" * 9000, "😀" * 5000])
def test_split_keeps_everything_within_the_limit(text):
    parts = split_text(text)
    assert all(telegram_length(part) <= 4096 for part in parts)
    assert "".join(parts).replace(" ", "") == text.replace(" ", "")


def test_split_prefers_line_ends():
    assert split_text("one two\nthree four", limit=12) == ["one two", "three four"]


async def test_long_message_is_sent_in_parts():
    bot = FakeBot()
    assert await TelegramNotifier(bot, 42).send("line\n" * 2000) == len(bot.sent)
    assert len(bot.sent) == 3


@pytest.mark.parametrize(
    "error,expected,retry_after",
    [
        (TelegramRetryAfter(method=None, message="wait", retry_after=9), TemporaryDeliveryError, 9),
        (TelegramNetworkError(method=None, message="x"), TemporaryDeliveryError, None),
        (TelegramServerError(method=None, message="x"), TemporaryDeliveryError, None),
        (TelegramBadRequest(method=None, message="x"), PermanentDeliveryError, None),
    ],
)
async def test_telegram_errors_are_classified(error, expected, retry_after):
    with pytest.raises(expected) as caught:
        await TelegramNotifier(FakeBot(error), 42).send("hi")
    assert getattr(caught.value, "retry_after", None) == retry_after


async def test_without_owner_sending_waits():
    with pytest.raises(TemporaryDeliveryError):
        await TelegramNotifier(FakeBot(), None).send("hi")


@pytest.mark.parametrize("forwarded", [True, False])
async def test_forwarded_message_is_never_a_command(redis, forwarded):
    handled = []

    async def handle_text(text):
        handled.append(text)

    notifier = FakeNotifier()
    bot = ProxyBot(
        None, make_config(), SimpleNamespace(handle_text=handle_text), None, notifier, redis
    )
    await bot._handle_message(
        SimpleNamespace(
            chat=SimpleNamespace(id=42),
            text="/ha lock_door",
            reply_to_message=None,
            forward_origin=SimpleNamespace(type="user") if forwarded else None,
        )
    )
    assert handled == ([] if forwarded else ["/ha lock_door"])
    assert notifier.sent == ([(FORWARDED_MESSAGE, "info")] if forwarded else [])
