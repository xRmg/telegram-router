import json
import time

from telegram_proxy.keys import CAPABILITIES_CHANGED_CHANNEL, OUTBOX_STREAM, capabilities_key
from telegram_proxy_client import Parameter, ServiceClient


def make_client(redis, **overrides):
    values = {
        "service_id": "home-automation",
        "prefix": "ha",
        "display_name": "HA",
        "redis": redis,
    }
    values.update(overrides)
    return ServiceClient(**values)


def capture_publish(redis):
    published = []

    async def fake_publish(channel, message):
        published.append((channel, message))
        return 0

    redis.publish = fake_publish
    return published


async def queued(redis):
    return [json.loads(fields["data"]) for _, fields in await redis.xrange(OUTBOX_STREAM)]


async def test_capability_payload_shape(redis):
    client = make_client(redis)

    @client.command(
        "lights_on",
        description="Turn on the lights",
        examples=["turn on the lights"],
        usage="lights_on room=living room",
        parameters={"room": Parameter(type="string", description="Room", required=True)},
    )
    async def lights_on(parameters):
        return f"on {parameters['room']}"

    payload = client.capability_payload()
    assert payload["schema_version"] == 1
    assert payload["service_id"] == "home-automation"
    assert payload["prefix"] == "ha"
    assert payload["display_name"] == "HA"
    assert payload["help"] is None
    command = payload["commands"][0]
    assert command["name"] == "lights_on"
    assert command["examples"] == ["turn on the lights"]
    assert command["usage"] == "lights_on room=living room"
    assert command["parameters"]["room"] == {
        "type": "string",
        "description": "Room",
        "required": True,
    }


async def test_capability_payload_emits_enum_and_extract(redis):
    client = make_client(redis)

    @client.command(
        "lights_on",
        parameters={
            "room": Parameter(type="string", required=True, enum=["kitchen", "attic"]),
            "note": Parameter(type="string", extract="span"),
        },
    )
    async def lights_on(parameters):
        return "ok"

    parameters = client.capability_payload()["commands"][0]["parameters"]
    assert parameters["room"]["enum"] == ["kitchen", "attic"]
    assert "extract" not in parameters["room"]
    assert parameters["note"]["extract"] == "span"
    assert "enum" not in parameters["note"]


async def test_capability_payload_includes_help(redis):
    client = make_client(redis, help="Some help")
    assert client.capability_payload()["help"] == "Some help"


async def test_register_sets_key_with_ttl_and_publishes(redis):
    client = make_client(redis)
    published = capture_publish(redis)
    await client._register()
    assert await redis.exists(capabilities_key("home-automation")) == 1
    ttl = await redis.ttl(capabilities_key("home-automation"))
    assert 88 <= ttl <= 90
    assert published == [
        (CAPABILITIES_CHANGED_CHANNEL, "home-automation"),
    ]


async def test_handle_command_ok_reply(redis):
    client = make_client(redis)

    @client.command("lights_on")
    async def lights_on(parameters):
        return f"on {parameters['room']}"

    await client._handle_command(
        json.dumps({"request_id": "a1b2c3", "command": "lights_on", "parameters": {"room": "x"}})
    )
    [reply] = await queued(redis)
    assert reply.pop("message_id")
    assert reply == {
        "service_id": "home-automation",
        "request_id": "a1b2c3",
        "status": "ok",
        "text": "on x",
    }


async def test_handle_command_error_reply(redis):
    client = make_client(redis)

    @client.command("boom")
    async def boom(parameters):
        raise RuntimeError("kaboom")

    await client._handle_command(
        json.dumps({"request_id": "r", "command": "boom", "parameters": {}})
    )
    [reply] = await queued(redis)
    assert reply["status"] == "error"
    assert "kaboom" in reply["text"]


async def test_handle_unknown_command(redis):
    client = make_client(redis)
    await client._handle_command(
        json.dumps({"request_id": "r", "command": "nope", "parameters": {}})
    )
    [reply] = await queued(redis)
    assert reply["status"] == "error"
    assert "unknown command" in reply["text"]


async def test_handle_bad_payload_ignored(redis):
    client = make_client(redis)
    await client._handle_command("not json")
    assert await queued(redis) == []


async def test_push_is_queued_and_has_an_id(redis):
    client = make_client(redis)
    message_id = await client.push("Order filled", level="warning")
    assert await queued(redis) == [
        {
            "service_id": "home-automation",
            "text": "Order filled",
            "level": "warning",
            "message_id": message_id,
        }
    ]
    assert await client.receipt(message_id) is None


async def test_push_can_expire_and_keep_its_id(redis):
    client = make_client(redis)
    before = time.time()
    assert await client.push("Overview", message_id="agenda-1", expires_in=60) == "agenda-1"
    [message] = await queued(redis)
    assert before + 59 < message["expires_at"] < time.time() + 61


async def test_sdk_injects_redis_password(redis, monkeypatch):
    monkeypatch.setenv("REDIS_PASSWORD", "pw123")
    client = ServiceClient(service_id="x", prefix="x", redis_url="redis://redis:6379/0")
    try:
        kwargs = client._redis.connection_pool.connection_kwargs
        assert kwargs["password"] == "pw123"
        assert kwargs.get("username") is None
    finally:
        await client._redis.aclose()


async def test_sdk_keeps_explicit_credentials(monkeypatch):
    monkeypatch.setenv("REDIS_PASSWORD", "pw123")
    client = ServiceClient(service_id="x", prefix="x", redis_url="redis://other:pass@redis:6379/0")
    try:
        kwargs = client._redis.connection_pool.connection_kwargs
        assert kwargs["username"] == "other"
        assert kwargs["password"] == "pass"
    finally:
        await client._redis.aclose()
