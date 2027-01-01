from __future__ import annotations

from typing import Protocol, runtime_checkable

MAX_MESSAGE_LENGTH = 4096


class DeliveryError(Exception):
    pass


class TemporaryDeliveryError(DeliveryError):
    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class PermanentDeliveryError(DeliveryError):
    pass


@runtime_checkable
class Notifier(Protocol):
    async def send(
        self, text: str, level: str = "info", buttons: list[tuple[str, str]] | None = None
    ) -> int: ...

    async def send_confirmation(self, text: str, confirmation_id: str) -> int: ...

    async def edit(self, message_id: int, text: str) -> None: ...

    async def answer_callback(self, callback_id: str, text: str | None = None) -> None: ...


def telegram_length(text: str) -> int:
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def split_text(text: str, limit: int = MAX_MESSAGE_LENGTH) -> list[str]:
    parts: list[str] = []
    while telegram_length(text) > limit:
        cut = min(len(text), limit)
        while (excess := telegram_length(text[:cut]) - limit) > 0:
            cut -= (excess + 1) // 2
        separator = 0
        position = text.rfind("\n", cut // 2, cut + 1)
        if position < 0:
            position = text.rfind(" ", cut // 2, cut + 1)
        if position < 0:
            position = cut
        else:
            separator = 1
        parts.append(text[:position])
        text = text[position + separator :]
    if text.strip() or not parts:
        parts.append(text)
    return [part for part in parts if part.strip()] or parts
