from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramRetryAfter
from aiogram.types import BotCommand, BotCommandScopeChat

from .config import Config
from .registry import CapabilityRegistry, resolve_display_name

MENU_CHECK_SECONDS = 5
MENU_RETRY_SECONDS = 60
MAX_MENU_COMMANDS = 100
MAX_DESCRIPTION_LENGTH = 256

_MENU_COMMAND = re.compile(r"[a-z0-9_]{1,32}")
_BUILT_IN = [
    ("help", "General usage and services"),
    ("capabilities", "Registered capabilities"),
    ("configured", "Models and routing"),
]


def build_menu(config: Config, registry: CapabilityRegistry) -> list[BotCommand]:
    entries = dict(_BUILT_IN)
    for capability in sorted(registry.all(), key=lambda item: item.prefix):
        name = resolve_display_name(capability.service_id, config, registry)
        for command in capability.commands:
            token = capability.slash_command(command)[1:]
            if not _MENU_COMMAND.fullmatch(token):
                continue
            entries.setdefault(token, f"{name}: {command.description or command.name}")
    return [
        BotCommand(command=token, description=description[:MAX_DESCRIPTION_LENGTH])
        for token, description in list(entries.items())[:MAX_MENU_COMMANDS]
    ]


class MenuUpdater:
    def __init__(
        self,
        bot: Bot,
        config: Config,
        registry: CapabilityRegistry,
        notifier: Any,
        logger: logging.Logger | None = None,
    ) -> None:
        self._bot = bot
        self._config = config
        self._registry = registry
        self._notifier = notifier
        self._logger = logger or logging.getLogger(__name__)
        self._shown: tuple[int, list[BotCommand]] | None = None

    async def run(self) -> None:
        while True:
            await asyncio.sleep(MENU_CHECK_SECONDS)
            try:
                await self.update()
            except TelegramRetryAfter as exc:
                await asyncio.sleep(exc.retry_after)
            except TelegramAPIError as exc:
                self._logger.warning("menu_update_failed", extra={"error": str(exc)})
                await asyncio.sleep(MENU_RETRY_SECONDS)

    async def update(self) -> None:
        chat_id = self._notifier.chat_id
        if chat_id is None:
            return
        wanted = (chat_id, build_menu(self._config, self._registry))
        if wanted == self._shown:
            return
        await self._bot.set_my_commands(wanted[1], scope=BotCommandScopeChat(chat_id=chat_id))
        self._shown = wanted
        self._logger.info("menu_updated", extra={"commands": len(wanted[1])})
