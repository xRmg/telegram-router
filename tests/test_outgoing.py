import asyncio
import time

import pytest

from telegram_proxy.keys import OUTBOX_GROUP, OUTBOX_STREAM, OUTGOING_CHANNEL, receipt_key
from telegram_proxy.models import OutgoingMessage
from telegram_proxy.notifier import PermanentDeliveryError, TemporaryDeliveryError
from telegram_proxy.outgoing import OutgoingRelay
from telegram_proxy.ratelimit import FixedWindowLimiter
from telegram_proxy.registry import CapabilityRegistry
from tests.helpers import FakeNotifier, make_capability, make_config, put_capability


class FakeRouter:
    def __init__(self, resolves=True):
        self.resolves = resolves
        self.replies = []

    async def resolve_reply(self, message):
        self.replies.append(message)
        return self.resolves


async def make_relay(redis, notifier, config=None, resolves=True, window_seconds=60):
    config = config or make_config()
    registry = CapabilityRegistry(redis)
    await registry.refresh()
    relay = OutgoingRelay(
        redis,
        notifier,
        registry,
        config,
        FakeRouter(resolves=resolves),
        FixedWindowLimiter(redis, window_seconds=window_seconds),
    )
    return relay, registry


async def test_push_relayed_with_prefix(redis, notifier):
    await put_capability(redis, make_capability())
    relay, _ = await make_relay(redis, notifier)
    await relay.handle(
        OutgoingMessage(service_id="home-automation", text="Lights on").model_dump_json()
    )
    assert notifier.sent == [("HA: Lights on", "info")]


async def test_push_relayed_with_level_and_override(redis, notifier):
    await put_capability(redis, make_capability())
    config = make_config(service_display_names={"home-automation": "Home"})
    relay, _ = await make_relay(redis, notifier, config=config)
    await relay.handle(
        OutgoingMessage(
            service_id="home-automation", text="Alert", level="critical"
        ).model_dump_json()
    )
    assert notifier.sent == [("Home: Alert", "critical")]


async def test_push_unknown_service_uses_service_id(redis, notifier):
    relay, _ = await make_relay(redis, notifier)
    await relay.handle(OutgoingMessage(service_id="mystery", text="hi").model_dump_json())
    assert notifier.sent == [("mystery: hi", "info")]


async def test_reply_relayed(redis, notifier):
    await put_capability(redis, make_capability())
    relay, _ = await make_relay(redis, notifier)
    await relay.handle(
        OutgoingMessage(
            service_id="home-automation",
            request_id="r1",
            status="ok",
            text="done",
        ).model_dump_json()
    )
    assert notifier.sent == [("HA: done", "info")]


async def test_orphan_reply_dropped(redis, notifier):
    relay, _ = await make_relay(redis, notifier, resolves=False)
    await relay.handle(
        OutgoingMessage(
            service_id="home-automation",
            request_id="r1",
            status="ok",
            text="done",
        ).model_dump_json()
    )
    assert notifier.sent == []


async def test_invalid_message_rejected(redis, notifier):
    relay, _ = await make_relay(redis, notifier)
    await relay.handle('{"service_id": "x", "request_id": "r", "text": "missing status"}')
    await relay.handle("not json at all")
    assert notifier.sent == []


async def test_rate_limit_collapses_into_summary(redis, notifier):
    await put_capability(redis, make_capability())
    config = make_config(notifier_rate_limit_per_minute=1)
    relay, _ = await make_relay(redis, notifier, config=config, window_seconds=1)
    for _ in range(3):
        await relay.handle(
            OutgoingMessage(service_id="home-automation", text="ping").model_dump_json()
        )
    assert len(notifier.sent) == 1
    assert relay._overflow["home-automation"] == (2, "info")
    await asyncio_wait(1.5)
    assert len(notifier.sent) == 2
    assert "2 more notification(s) suppressed" in notifier.sent[1][0]
    assert relay._overflow == {}


async def test_summary_level_tracks_highest(redis, notifier):
    await put_capability(redis, make_capability())
    config = make_config(notifier_rate_limit_per_minute=1)
    relay, _ = await make_relay(redis, notifier, config=config, window_seconds=1)
    await relay.handle(OutgoingMessage(service_id="home-automation", text="a").model_dump_json())
    await relay.handle(
        OutgoingMessage(service_id="home-automation", text="b", level="warning").model_dump_json()
    )
    assert relay._overflow["home-automation"] == (1, "warning")
    await asyncio_wait(1.5)
    assert notifier.sent[1][1] == "warning"


async def test_rate_limit_is_per_service(redis, notifier):
    await put_capability(redis, make_capability())
    config = make_config(notifier_rate_limit_per_minute=1)
    relay, _ = await make_relay(redis, notifier, config=config)
    await relay.handle(OutgoingMessage(service_id="home-automation", text="a").model_dump_json())
    await relay.handle(OutgoingMessage(service_id="sniper-bot", text="b").model_dump_json())
    assert notifier.sent == [("HA: a", "info"), ("sniper-bot: b", "info")]


async def asyncio_wait(seconds):
    await asyncio.sleep(seconds)


class FlakyNotifier(FakeNotifier):
    def __init__(self, *errors):
        super().__init__()
        self.errors = list(errors)

    async def send(self, text, level="info", buttons=None):
        if self.errors:
            error = self.errors.pop(0)
            if error is not None:
                raise error
        return await super().send(text, level, buttons)


@pytest.fixture
def waits(monkeypatch):
    found = []

    async def fake_sleep(seconds):
        found.append(seconds)

    monkeypatch.setattr("telegram_proxy.outgoing.asyncio.sleep", fake_sleep)
    return found


def push(text="hi", **values):
    return OutgoingMessage(service_id="pigeon", text=text, **values).model_dump_json()


async def status(redis, message_id="m1"):
    return await redis.get(receipt_key("pigeon", message_id))


async def test_outage_is_waited_out_and_confirmed(redis, waits):
    notifier = FlakyNotifier(
        TemporaryDeliveryError("down"),
        TemporaryDeliveryError("down"),
        TemporaryDeliveryError("slow down", retry_after=17),
    )
    relay, _ = await make_relay(redis, notifier)
    await relay.handle(push(message_id="m1"))
    assert notifier.sent == [("pigeon: hi", "info")]
    assert waits == [2, 4, 17]
    assert await status(redis) == "delivered"


async def test_refused_message_is_reported_and_not_repeated(redis, waits):
    notifier = FlakyNotifier(PermanentDeliveryError("bad"))
    relay, _ = await make_relay(redis, notifier)
    await relay.handle(push(message_id="m1"))
    assert notifier.sent == [] and waits == []
    assert await status(redis) == "failed"


async def test_same_id_is_delivered_once(redis, notifier):
    relay, _ = await make_relay(redis, notifier)
    await relay.handle(push(message_id="m1"))
    await relay.handle(push(message_id="m1"))
    assert len(notifier.sent) == 1


async def test_expired_message_is_not_sent(redis, notifier):
    relay, _ = await make_relay(redis, notifier)
    await relay.handle(push(message_id="m1", expires_at=time.time() - 1))
    assert notifier.sent == []
    assert await status(redis) == "expired"


async def test_suppressed_message_is_reported(redis, notifier):
    config = make_config(notifier_rate_limit_per_minute=1)
    relay, _ = await make_relay(redis, notifier, config=config)
    await relay.handle(push(message_id="m1"))
    await relay.handle(push(message_id="m2"))
    assert await status(redis, "m2") == "suppressed"


async def test_retry_continues_with_the_part_that_failed(redis, waits):
    notifier = FlakyNotifier(None, TemporaryDeliveryError("down"))
    relay, _ = await make_relay(redis, notifier)
    await relay.handle(push("a" * 4000 + "\n" + "b" * 4000))
    assert [text[-1] for text, _ in notifier.sent] == ["a", "b"]


async def test_reply_survives_an_outage(redis, waits):
    notifier = FlakyNotifier(TemporaryDeliveryError("down"))
    relay, _ = await make_relay(redis, notifier)
    await relay.handle(push("done", request_id="r1", status="ok"))
    assert notifier.sent == [("pigeon: done", "info")]


async def test_message_queued_before_the_router_started_is_sent(redis, notifier):
    await redis.xadd(OUTBOX_STREAM, {"data": push()})
    relay, _ = await make_relay(redis, notifier)
    await relay.ensure_group()
    await relay.ensure_group()
    assert await relay.process_batch(">") == 1
    assert notifier.sent == [("pigeon: hi", "info")]
    assert await redis.xlen(OUTBOX_STREAM) == 0


async def test_unfinished_message_is_picked_up_after_a_restart(redis, notifier):
    relay, _ = await make_relay(redis, notifier)
    await relay.ensure_group()
    await redis.xadd(OUTBOX_STREAM, {"data": push()})
    await redis.xreadgroup(OUTBOX_GROUP, "router", {OUTBOX_STREAM: ">"})
    assert await relay.process_batch("0") == 1
    assert notifier.sent == [("pigeon: hi", "info")]
    assert await relay.process_batch("0") == 0


async def test_broken_message_does_not_block_the_next(redis, notifier):
    relay, _ = await make_relay(redis, notifier)
    await relay.ensure_group()
    await redis.xadd(OUTBOX_STREAM, {"data": "not json"})
    await redis.xadd(OUTBOX_STREAM, {"other": "field"})
    await redis.xadd(OUTBOX_STREAM, {"data": push()})
    assert await relay.process_batch(">") == 3
    assert notifier.sent == [("pigeon: hi", "info")]


async def test_old_channel_still_works(redis, notifier):
    relay, _ = await make_relay(redis, notifier)
    await relay.ensure_group()
    task = asyncio.create_task(relay._forward_channel())
    try:
        for _ in range(100):
            await asyncio.sleep(0.02)
            if await redis.publish(OUTGOING_CHANNEL, push("old client")):
                break
        for _ in range(100):
            await asyncio.sleep(0.02)
            if await redis.xlen(OUTBOX_STREAM):
                break
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert await relay.process_batch(">") == 1
    assert notifier.sent == [("pigeon: old client", "info")]
