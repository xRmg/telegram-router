import json
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from telegram_proxy.bot import ProxyBot
from telegram_proxy.keys import OUTBOX_STREAM, command_channel
from telegram_proxy.llm import ToolRouter
from telegram_proxy.models import CommandSpec, OutgoingMessage, ParameterSpec
from telegram_proxy.outgoing import OutgoingRelay
from telegram_proxy.ratelimit import FixedWindowLimiter
from telegram_proxy.registry import CapabilityRegistry
from telegram_proxy.router import Router
from telegram_proxy_client import Answer, Button, Parameter, Reply, ServiceClient
from tests.helpers import FakeLLM, make_capability, make_config, put_capability

SENTENCE = "Maak een afspraak voor komende dinsdag van 1 tot 2 voor de tandarts, a=b"
ASK = {
    "name": "ask",
    "parameters": {"text": {"type": "string", "required": True, "extract": "text"}},
}


def pigeon(**overrides):
    return make_capability(
        **{"service_id": "pigeon", "prefix": "pigeon", "display_name": "Pigeon",
           "commands": [ASK], "answers": True, **overrides}
    )


class Setup:
    def __init__(self, redis, notifier, registry, receivers=1):
        self.redis, self.notifier = redis, notifier
        self.receivers = receivers
        self.published = []
        config = make_config(reply_timeout_seconds=30)
        limiter = FixedWindowLimiter(redis)
        self.router = Router(redis, registry, config, notifier, FakeLLM(), limiter)
        self.relay = OutgoingRelay(redis, notifier, registry, config, self.router, limiter)
        self.bot = ProxyBot(None, config, self.router, registry, notifier, redis)

        async def publish(channel, message):
            self.published.append((channel, json.loads(message)))
            return self.receivers

        redis.publish = publish

    async def question(self, **values):
        message = {
            "service_id": "pigeon",
            "text": "08:00 or 20:00?",
            "message_id": "q1",
            "buttons": [{"label": "08:00", "value": "8"}, {"label": "20:00", "value": "20"}],
            **values,
        }
        await self.relay.handle(json.dumps(message))
        return self.notifier.buttons

    async def press(self, data, chat_id=42):
        await self.bot._handle_callback(
            SimpleNamespace(
                id="c1",
                data=data,
                message=SimpleNamespace(
                    chat=SimpleNamespace(id=chat_id), message_id=1, text="Pigeon: 08:00 or 20:00?"
                ),
            )
        )

    async def type(self, text, replied_to=None):
        await self.bot._handle_message(
            SimpleNamespace(
                chat=SimpleNamespace(id=42),
                text=text,
                forward_origin=None,
                reply_to_message=SimpleNamespace(message_id=replied_to) if replied_to else None,
            )
        )


@pytest.fixture
async def setup(redis, notifier):
    await put_capability(redis, pigeon())
    registry = CapabilityRegistry(redis)
    await registry.refresh()
    return Setup(redis, notifier, registry)


async def test_explicit_command_gets_the_sentence_unchanged(setup):
    await setup.type(f"/pigeon ask {SENTENCE}")
    channel, message = setup.published[0]
    assert channel == command_channel("pigeon")
    assert message["parameters"] == {"text": SENTENCE}
    assert "answer" not in message


async def test_text_command_without_text_is_refused(setup):
    await setup.type("/pigeon ask")
    assert setup.published == []
    assert "missing required parameter(s): text" in setup.notifier.sent[0][0]


async def test_model_never_sees_or_fills_the_text_parameter(redis):
    await put_capability(redis, pigeon())
    registry = CapabilityRegistry(redis)
    await registry.refresh()
    config = make_config(
        routing_strategy="decision-only", structured_decision_model="typesafe/jev-1.13"
    )

    class Decisions:
        async def post(self, path, json):
            self.asked = json
            return SimpleNamespace(
                raise_for_status=lambda: None,
                json=lambda: {"answers": {"capability": {
                    "choice": "pigeon.ask", "confidence": 0.9}}},
            )

    tool_router = ToolRouter(config, registry, decisions_client=Decisions())
    properties = tool_router.build_tools()[0][0]["function"]["parameters"]["properties"]
    assert list(properties) == ["confidence"]
    outcome = await tool_router.route(SENTENCE)
    assert outcome.decision.parameters == {"text": SENTENCE}
    assert len(outcome.steps) == 1


def test_text_parameter_rules():
    with pytest.raises(ValidationError):
        ParameterSpec(type="number", extract="text")
    text = {"extract": "text"}
    with pytest.raises(ValidationError):
        CommandSpec(name="x", parameters={"a": text, "b": text})
    with pytest.raises(ValidationError):
        OutgoingMessage(service_id="x", text="x", buttons=[{"label": "a", "value": "b"}])


async def test_button_reaches_the_service_once(setup):
    buttons = await setup.question()
    assert [label for label, _ in buttons] == ["08:00", "20:00"]
    assert all(len(data.encode()) <= 64 for _, data in buttons)
    await setup.press(buttons[1][1])
    await setup.press(buttons[0][1])
    assert [m["answer"] for _, m in setup.published] == [{"message_id": "q1", "value": "20"}]
    assert setup.notifier.edits[0] == (1, "Pigeon: 08:00 or 20:00?\n→ 20:00")


async def test_button_from_another_chat_does_nothing(setup):
    buttons = await setup.question()
    await setup.press(buttons[0][1], chat_id=666)
    assert setup.published == []


@pytest.mark.parametrize("data", ["answer:unknown:0", "answer::", "answer:x:y", "nonsense"])
async def test_unknown_button_is_harmless(setup, data):
    await setup.press(data)
    assert setup.published == []


async def test_button_stays_usable_while_the_service_is_away(setup):
    buttons = await setup.question()
    setup.receivers = 0
    await setup.press(buttons[0][1])
    assert setup.notifier.edits == []
    assert "not available" in setup.notifier.answers[-1][1]
    setup.receivers = 1
    await setup.press(buttons[0][1])
    assert setup.published[-1][1]["answer"]["value"] == "8"


async def test_typed_reply_goes_to_the_service_that_asked(setup):
    await setup.question()
    await setup.type("liever 21:00", replied_to=1)
    assert setup.published[0][1]["answer"] == {"message_id": "q1", "text": "liever 21:00"}


async def test_plain_message_answers_a_question_that_expects_text(setup):
    await setup.question(expects_text=True)
    await setup.type("liever 21:00")
    assert setup.published[0][1]["answer"] == {"message_id": "q1", "text": "liever 21:00"}
    await setup.type("en nu iets anders")
    assert len(setup.published) == 1


async def test_plain_message_is_not_an_answer_without_that_wish(setup):
    await setup.question()
    await setup.type("liever 21:00")
    assert setup.published == []


async def test_command_or_button_ends_the_wait_for_text(setup):
    buttons = await setup.question(expects_text=True)
    await setup.press(buttons[0][1])
    await setup.type("hello")
    await setup.question(message_id="q2", expects_text=True)
    await setup.type("/pigeon_ask iets")
    await setup.type("hello")
    assert [m["command"] for _, m in setup.published] == ["answer", "ask"]


async def test_expected_text_can_be_sent_again_when_the_service_was_away(setup):
    await setup.question(expects_text=True)
    setup.receivers = 0
    await setup.type("liever 21:00")
    assert "not available" in setup.notifier.sent[-1][0]
    setup.receivers = 1
    await setup.type("liever 21:00")
    assert setup.published[-1][1]["answer"]["text"] == "liever 21:00"


async def test_typed_reply_to_something_else_is_routed_as_usual(setup):
    await setup.type("hello", replied_to=99)
    assert setup.published == []
    assert len(setup.notifier.sent) == 1


async def test_command_typed_as_reply_is_still_a_command(setup):
    await setup.question()
    await setup.type("/pigeon ask iets", replied_to=1)
    assert setup.published[0][1]["command"] == "ask"


async def test_reply_after_a_restart_only_from_the_right_service(setup, redis, notifier):
    await setup.type("/pigeon ask iets")
    request_id = setup.published[0][1]["request_id"]
    registry = CapabilityRegistry(redis)
    await registry.refresh()
    restarted = Setup(redis, notifier, registry)
    reply = {"service_id": "pigeon", "request_id": request_id, "status": "ok", "text": "done"}
    await restarted.relay.handle(json.dumps({**reply, "service_id": "other"}))
    assert notifier.sent == []
    await restarted.relay.handle(json.dumps(reply))
    assert notifier.sent == [("Pigeon: done", "info")]


async def test_late_reply_is_shown_once(setup, redis, notifier):
    await setup.type("/pigeon ask iets")
    request_id = setup.published[0][1]["request_id"]
    setup.router._pending.pop(request_id).timeout_task.cancel()
    reply = {"service_id": "pigeon", "request_id": request_id, "status": "ok", "text": "done"}
    await setup.relay.handle(json.dumps(reply))
    await setup.relay.handle(json.dumps(reply))
    assert notifier.sent == [("Pigeon: done", "info")]


async def test_nobody_listening_is_reported_at_once(setup):
    setup.receivers = 0
    await setup.type("/pigeon ask iets")
    assert setup.notifier.sent == [("Pigeon is not available right now.", "info")]
    assert setup.router._pending == {}


async def test_client_offers_buttons_and_handles_answers(redis):
    client = ServiceClient("pigeon", "pigeon", redis=redis)
    assert client.capability_payload()["answers"] is False
    seen = []

    @client.command("ask", parameters={"text": Parameter(required=True, extract="text")})
    async def ask(parameters):
        return Reply("when?", buttons=[Button("08:00", "8")], message_id="q1")

    @client.on_answer
    async def answered(answer):
        seen.append(answer)
        return f"noted {answer.value}"

    assert client.capability_payload()["answers"] is True
    await client._handle_command(json.dumps({"request_id": "r1", "command": "ask"}))
    await client._handle_command(json.dumps(
        {"request_id": "r2", "command": "answer", "answer": {"message_id": "q1", "value": "8"}}
    ))
    await client.push("hi", buttons=[Button("a", "b")])
    queued = [json.loads(f["data"]) for _, f in await redis.xrange(OUTBOX_STREAM)]
    assert queued[0]["buttons"] == [{"label": "08:00", "value": "8"}]
    assert queued[0]["message_id"] == "q1"
    assert queued[1]["text"] == "noted 8"
    assert seen == [Answer("q1", value="8")]
    assert all(OutgoingMessage.model_validate(message) for message in queued)
