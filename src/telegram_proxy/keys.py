from __future__ import annotations

CAPABILITIES_KEY_PREFIX = "capabilities:"
CAPABILITIES_CHANGED_CHANNEL = "capabilities:changed"
PENDING_KEY_PREFIX = "pending:"
LAST_UPDATE_ID_KEY = "telegram:last_update_id"
OWNER_CHAT_ID_KEY = "telegram:owner_chat_id"
COMMAND_CHANNEL_PREFIX = "cmd:"
OUTGOING_CHANNEL = "telegram:outgoing"
OUTBOX_STREAM = "telegram:outbox"
OUTBOX_GROUP = "router"
OUTBOX_MAX_LENGTH = 10_000
RECEIPT_KEY_PREFIX = "receipt:"
REQUEST_KEY_PREFIX = "request:"
BUTTONS_KEY_PREFIX = "buttons:"
SENT_KEY_PREFIX = "sent:"
EXPECTED_TEXT_KEY = "telegram:expected_text"
LLM_RATE_LIMIT_KEY = "ratelimit:llm"
NOTIFIER_RATE_LIMIT_PREFIX = "ratelimit:notify:"


def capabilities_key(service_id: str) -> str:
    return f"{CAPABILITIES_KEY_PREFIX}{service_id}"


def pending_key(confirmation_id: str) -> str:
    return f"{PENDING_KEY_PREFIX}{confirmation_id}"


def command_channel(service_id: str) -> str:
    return f"{COMMAND_CHANNEL_PREFIX}{service_id}"


def receipt_key(service_id: str, message_id: str) -> str:
    return f"{RECEIPT_KEY_PREFIX}{service_id}:{message_id}"


def request_key(request_id: str) -> str:
    return f"{REQUEST_KEY_PREFIX}{request_id}"


def buttons_key(token: str) -> str:
    return f"{BUTTONS_KEY_PREFIX}{token}"


def sent_key(telegram_message_id: int) -> str:
    return f"{SENT_KEY_PREFIX}{telegram_message_id}"


def notifier_rate_limit_key(service_id: str) -> str:
    return f"{NOTIFIER_RATE_LIMIT_PREFIX}{service_id}"


def keyspace_expired_channel(db_index: int) -> str:
    return f"__keyevent@{db_index}__:expired"
