"""Shared runtime: bot, dispatcher, storage and analyzer.

Both entry points build the same runtime so handlers, the database and the LLM
client are identical in polling and webhook mode:

* ``bot.py``  — long polling (local, VPS, Docker).
* ``main.py`` — webhook + ``/health`` (free hosts with an ephemeral disk).
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from urllib.parse import urlsplit

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.types import BotCommand

from .analyzer import LeadAnalyzer
from .config import DEFAULT_SOURCE_KEYWORDS, Config
from .db import Database, create_database
from .handlers import admin, monitor
from .logger import setup_logging
from .poller import Poller
from .sources import DEFAULT_SOURCES, create_userbot_session

logger = logging.getLogger(__name__)

BOT_COMMANDS = [
    BotCommand(command="start", description="Справка"),
    BotCommand(command="addchat", description="Добавить чат в мониторинг"),
    BotCommand(command="addkeyword", description="Добавить ключевое слово"),
    BotCommand(command="keywords", description="Слова с кнопками удаления"),
    BotCommand(command="remove", description="Удалить чат или слово"),
    BotCommand(command="pause", description="Пауза для чата"),
    BotCommand(command="resume", description="Снять паузу"),
    BotCommand(command="list", description="Показать чаты и слова"),
    BotCommand(command="sources", description="Внешние источники"),
    BotCommand(command="addsource", description="Добавить источник"),
    BotCommand(command="removesource", description="Удалить источник"),
    BotCommand(command="poll", description="Опросить источники сейчас"),
    BotCommand(command="settings", description="Текущие настройки"),
    BotCommand(command="export", description="Выгрузить настройки файлом"),
    BotCommand(command="stats", description="Статистика"),
]


@dataclass
class Runtime:
    config: Config
    bot: Bot
    dispatcher: Dispatcher
    db: Database
    analyzer: LeadAnalyzer
    poller: Poller | None = None
    userbot: object | None = None

    async def shutdown(self) -> None:
        if self.poller is not None:
            await self.poller.stop()
        if self.userbot is not None:
            try:
                await self.userbot.disconnect()  # type: ignore[attr-defined]
            except Exception as exc:  # noqa: BLE001 - shutdown must not raise
                logger.warning("Userbot disconnect failed: %s", exc)
        await self.analyzer.aclose()
        await self.db.close()
        await self.bot.session.close()


def _database_host(url: str) -> str:
    """Hostname only: the DSN carries the password, so never log it whole."""
    if not url:
        return ""
    try:
        return urlsplit(url).hostname or ""
    except ValueError:
        return ""


async def _connect_with_retry(
    db: Database, attempts: int = 8, delay_seconds: float = 3.0, host: str = ""
) -> None:
    """Connect to storage, retrying while a managed database wakes up.

    Neon suspends its compute after ~5 idle minutes; the first connection after
    that can take a few seconds. Retrying means a sleeping database does not kill
    startup.
    """
    last_error: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            await db.connect()
            return
        except Exception as exc:  # noqa: BLE001 - retried below
            last_error = exc
            if attempt == attempts:
                break
            logger.warning(
                "Database connect attempt %s/%s failed: %s. Retrying in %.0fs",
                attempt,
                attempts,
                exc,
                delay_seconds,
            )
            await asyncio.sleep(delay_seconds)

    # A name that never resolves is not a slow wake-up: the instance is gone
    # (Render deletes free Postgres 30 days after creation, taking the DNS name
    # with it). Saying so beats "could not reach the database", which sent us
    # looking for a network problem.
    unresolvable = isinstance(last_error, OSError) and getattr(
        last_error, "errno", None
    ) in {-2, -3}
    hint = ""
    if unresolvable:
        hint = (
            f" The host {host or '<unknown>'} does not resolve, so the database"
            " instance no longer exists. On Render a free Postgres is deleted 30"
            " days after creation: create a new one and update DATABASE_URL."
        )
    raise RuntimeError(
        f"Could not reach the database after {attempts} attempts "
        f"({host or 'unknown host'}): {last_error}.{hint}"
    ) from last_error


async def build_runtime(config: Config) -> Runtime:
    """Create storage, the LLM client, the bot and the dispatcher."""
    db = create_database(config)
    await _connect_with_retry(db, host=_database_host(config.database_url))
    seeded = await db.seed_keywords(config.default_keywords)
    if seeded:
        logger.info("Applied %d default keyword(s)", seeded)
        # The chat phrasings alone rarely appear verbatim on freelance boards,
        # so the broader source set is added alongside them. Both live in the
        # same table; the LLM stage keeps the precision.
        extra = await db.add_keywords(DEFAULT_SOURCE_KEYWORDS)
        if extra:
            logger.info("Applied %d source keyword(s)", extra)

    if config.seed_default_sources:
        seeded_sources = await db.seed_sources(DEFAULT_SOURCES)
        if seeded_sources:
            logger.info("Applied %d default source(s)", seeded_sources)

    analyzer = LeadAnalyzer(config)

    # The userbot is optional: without credentials every userbot source is
    # skipped, and public channels plus RSS keep working.
    userbot = None
    if config.telegram_api_id and config.telegram_api_hash and config.telegram_session:
        userbot = await create_userbot_session(
            config.telegram_api_id, config.telegram_api_hash, config.telegram_session
        )

    bot = Bot(
        token=config.bot_token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    poller = Poller(config, db, analyzer, bot, userbot_session=userbot)
    dispatcher = Dispatcher(
        config=config, db=db, analyzer=analyzer, poller=poller
    )
    dispatcher.include_router(admin.router)
    dispatcher.include_router(monitor.router)

    if not config.recipients:
        logger.warning(
            "Neither ADMIN_ID nor ADMIN_IDS is set: leads are recorded but no "
            "cards are delivered, and no one can use the commands. Set ADMIN_ID "
            "and redeploy."
        )

    return Runtime(
        config=config,
        bot=bot,
        dispatcher=dispatcher,
        db=db,
        analyzer=analyzer,
        poller=poller,
        userbot=userbot,
    )


async def set_commands(bot: Bot) -> None:
    """Publish the command menu; failure is non-fatal."""
    try:
        await bot.set_my_commands(BOT_COMMANDS)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not set bot commands: %s", exc)


__all__ = [
    "Runtime",
    "build_runtime",
    "set_commands",
    "setup_logging",
]
