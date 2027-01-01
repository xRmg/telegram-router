from __future__ import annotations

import asyncio
import json
import logging
import secrets
import time
from typing import Any

from pydantic import ValidationError
from redis.exceptions import RedisError, ResponseError

from .config import (
    ANSWER_TTL_SECONDS,
    EXPECTED_TEXT_TTL_SECONDS,
    RECEIPT_TTL_SECONDS,
    Config,
)
from .keys import (
    EXPECTED_TEXT_KEY,
    OUTBOX_GROUP,
    OUTBOX_MAX_LENGTH,
    OUTBOX_STREAM,
    OUTGOING_CHANNEL,
    buttons_key,
    notifier_rate_limit_key,
    receipt_key,
    sent_key,
)
from .models import OutgoingMessage
from .notifier import Notifier, PermanentDeliveryError, TemporaryDeliveryError, split_text
from .ratelimit import FixedWindowLimiter
from .registry import CapabilityRegistry, resolve_display_name
from .router import Router

_LEVEL_ORDER = {"info": 0, "warning": 1, "critical": 2}
_CONSUMER = "router"
_BLOCK_MILLISECONDS = 2000
_FIRST_RETRY_SECONDS = 2.0
_MAX_RETRY_SECONDS = 60.0


class OutgoingRelay:
    def __init__(
        self,
        redis: Any,
        notifier: Notifier,
        registry: CapabilityRegistry,
        config: Config,
        router: Router,
        limiter: FixedWindowLimiter,
        logger: logging.Logger | None = None,
    ) -> None:
        self._redis = redis
        self._notifier = notifier
        self._registry = registry
        self._config = config
        self._router = router
        self._limiter = limiter
        self._logger = logger or logging.getLogger(__name__)
        self._overflow: dict[str, tuple[int, str]] = {}
        self._summary_tasks: dict[str, asyncio.Task[None]] = {}

    async def run(self) -> None:
        await self.ensure_group()
        async with asyncio.TaskGroup() as group:
            group.create_task(self._forward_channel())
            group.create_task(self._consume_outbox())

    async def ensure_group(self) -> None:
        try:
            await self._redis.xgroup_create(OUTBOX_STREAM, OUTBOX_GROUP, id="0", mkstream=True)
        except ResponseError as exc:
            if "BUSYGROUP" not in str(exc):
                raise

    async def _forward_channel(self) -> None:
        pubsub = self._redis.pubsub(ignore_subscribe_messages=True)
        await pubsub.subscribe(OUTGOING_CHANNEL)
        try:
            async for message in pubsub.listen():
                if message.get("type") == "message":
                    await self._redis.xadd(
                        OUTBOX_STREAM, {"data": str(message["data"])}, maxlen=OUTBOX_MAX_LENGTH
                    )
        finally:
            await pubsub.aclose()

    async def _consume_outbox(self) -> None:
        while await self.process_batch("0"):
            pass
        while True:
            await self.process_batch(">", block=_BLOCK_MILLISECONDS)

    async def process_batch(self, cursor: str, block: int | None = None) -> int:
        batches = await self._redis.xreadgroup(
            OUTBOX_GROUP, _CONSUMER, {OUTBOX_STREAM: cursor}, count=10, block=block
        )
        entries = [entry for _, found in batches or [] for entry in found]
        for entry_id, fields in entries:
            try:
                await self.handle(str((fields or {}).get("data", "")))
            except RedisError:
                raise
            except Exception:
                self._logger.exception("outgoing_handle_failed")
            await self._redis.xack(OUTBOX_STREAM, OUTBOX_GROUP, entry_id)
            await self._redis.xdel(OUTBOX_STREAM, entry_id)
        return len(entries)

    async def handle(self, raw: str) -> None:
        try:
            message = OutgoingMessage.model_validate_json(raw)
        except ValidationError as exc:
            self._logger.warning("outgoing_rejected", extra={"error": str(exc)})
            return
        if await self._already_delivered(message):
            self._logger.info("outgoing_duplicate", extra={"service_id": message.service_id})
            return
        if message.request_id is not None:
            resolved = await self._router.resolve_reply(message)
            if not resolved:
                self._logger.warning(
                    "outgoing_orphan_reply",
                    extra={"service_id": message.service_id, "request_id": message.request_id},
                )
                return
        elif not await self._limiter.hit(
            notifier_rate_limit_key(message.service_id),
            self._config.notifier_rate_limit_per_minute,
        ):
            self._record_overflow(message.service_id, message.level)
            await self._finish(message, "suppressed")
            return
        await self._finish(message, await self._deliver(message))

    async def _already_delivered(self, message: OutgoingMessage) -> bool:
        if message.message_id is None:
            return False
        key = receipt_key(message.service_id, message.message_id)
        return await self._redis.get(key) == "delivered"

    async def _finish(self, message: OutgoingMessage, outcome: str) -> None:
        if message.message_id is not None:
            await self._redis.set(
                receipt_key(message.service_id, message.message_id),
                outcome,
                ex=RECEIPT_TTL_SECONDS,
            )
        self._logger.info(
            "outgoing_finished",
            extra={"service_id": message.service_id, "level": message.level, "outcome": outcome},
        )

    async def _deliver(self, message: OutgoingMessage) -> str:
        name = resolve_display_name(message.service_id, self._config, self._registry)
        parts = split_text(f"{name}: {message.text}")
        buttons = await self._store_buttons(message)
        sent = 0
        delay = _FIRST_RETRY_SECONDS
        while sent < len(parts):
            if sent == 0 and message.expires_at is not None and time.time() > message.expires_at:
                return "expired"
            try:
                if sent == len(parts) - 1 and buttons:
                    number = await self._notifier.send(
                        parts[sent], level=message.level, buttons=buttons
                    )
                else:
                    number = await self._notifier.send(parts[sent], level=message.level)
            except TemporaryDeliveryError as exc:
                wait = delay if exc.retry_after is None else exc.retry_after
                self._logger.warning(
                    "outgoing_retry",
                    extra={
                        "service_id": message.service_id,
                        "error": str(exc),
                        "wait_seconds": wait,
                    },
                )
                await asyncio.sleep(wait)
                delay = min(delay * 2, _MAX_RETRY_SECONDS)
            except PermanentDeliveryError as exc:
                self._logger.error(
                    "outgoing_refused",
                    extra={"service_id": message.service_id, "error": str(exc)},
                )
                return "failed"
            else:
                await self._remember(message, number)
                sent += 1
                delay = _FIRST_RETRY_SECONDS
        return "delivered"

    async def _store_buttons(self, message: OutgoingMessage) -> list[tuple[str, str]]:
        if not message.buttons:
            return []
        token = secrets.token_hex(8)
        data = {
            "service_id": message.service_id,
            "message_id": message.message_id,
            "buttons": [button.model_dump() for button in message.buttons],
        }
        await self._redis.set(buttons_key(token), json.dumps(data), ex=ANSWER_TTL_SECONDS)
        return [
            (button.label, f"answer:{token}:{index}")
            for index, button in enumerate(message.buttons)
        ]

    async def _remember(self, message: OutgoingMessage, telegram_message_id: int) -> None:
        if message.message_id is None:
            return
        data = {"service_id": message.service_id, "message_id": message.message_id}
        await self._redis.set(
            sent_key(telegram_message_id), json.dumps(data), ex=ANSWER_TTL_SECONDS
        )
        if message.expects_text:
            await self._redis.set(
                EXPECTED_TEXT_KEY, json.dumps(data), ex=EXPECTED_TEXT_TTL_SECONDS
            )

    def _record_overflow(self, service_id: str, level: str) -> None:
        count, current = self._overflow.get(service_id, (0, "info"))
        self._overflow[service_id] = (count + 1, _higher_level(current, level))
        if service_id not in self._summary_tasks:
            self._summary_tasks[service_id] = asyncio.create_task(
                self._summary_after_window(service_id)
            )

    async def _summary_after_window(self, service_id: str) -> None:
        try:
            ttl = await self._redis.ttl(notifier_rate_limit_key(service_id))
            delay = ttl if ttl and ttl > 0 else self._limiter.window_seconds
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            self._summary_tasks.pop(service_id, None)
            raise
        count, level = self._overflow.pop(service_id, (0, "info"))
        self._summary_tasks.pop(service_id, None)
        if count <= 0:
            return
        name = resolve_display_name(service_id, self._config, self._registry)
        await self._notifier.send(
            f"{name}: {count} more notification(s) suppressed by the rate limit", level=level
        )
        self._logger.info(
            "push_summary_sent", extra={"service_id": service_id, "suppressed": count}
        )


def _higher_level(left: str, right: str) -> str:
    return left if _LEVEL_ORDER[left] >= _LEVEL_ORDER[right] else right
