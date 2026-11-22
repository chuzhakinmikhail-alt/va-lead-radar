"""Admin command handlers.

/start /addchat /addkeyword /list /remove /stats for manual control, plus
/pause /resume to withdraw a chat and /settings /export to read the config back.
"""

from __future__ import annotations

import hashlib
import html
import json
import logging
from datetime import datetime, timezone

from aiogram import F, Router
from aiogram.filters import Command, CommandObject
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from ..config import Config
from ..db import Database
from ..sources import SOURCE_KINDS, is_valid_channel, kind_help, normalise_channel

logger = logging.getLogger(__name__)
router = Router(name="admin")


def _is_admin(message: Message, config: Config) -> bool:
    return config.is_admin(message.from_user.id if message.from_user else None)


async def _guard(message: Message, config: Config) -> bool:
    """Let the caller run a command.

    Commands are open to everyone by default (``OPEN_COMMANDS``). When that is
    turned off, only ``ADMIN_ID`` / ``ADMIN_IDS`` get through.
    """
    if config.can_manage(message.from_user.id if message.from_user else None):
        return True
    await message.answer("⛔ Команда доступна только администратору.")
    logger.warning(
        "Unauthorized command from user_id=%s",
        message.from_user.id if message.from_user else "unknown",
    )
    return False


async def _admin_guard(message: Message, config: Config) -> bool:
    """Stricter gate for commands that cost LLM quota when abused."""
    if _is_admin(message, config):
        return True
    await message.answer(
        "⛔ Эта команда только для администратора: она запускает полный опрос "
        "источников и тратит квоту LLM. Остальные команды доступны всем."
    )
    logger.warning(
        "Unauthorized admin-only command from user_id=%s",
        message.from_user.id if message.from_user else "unknown",
    )
    return False


def _parse_chat_id(raw: str) -> int | None:
    try:
        return int(raw.strip())
    except (TypeError, ValueError):
        return None


HELP_TEXT = (
    "🤖 <b>VA Lead Radar</b>\n\n"
    "Ищу заказы сам — на биржах и в публичных чатах/каналах — и присылаю "
    "карточки лидов с контактами.\n\n"
    "<b>Внешние источники (основной режим)</b>\n"
    "/sources — список источников и их состояние\n"
    "/addsource &lt;тип&gt; &lt;адрес&gt; — добавить источник\n"
    "/removesource &lt;тип&gt; &lt;адрес&gt; — удалить источник\n"
    "/pause_source, /resume_source — пауза источника\n"
    "/poll — опросить источники прямо сейчас\n\n"
    "<b>Чаты, куда меня добавили</b>\n"
    "/addchat &lt;chat_id&gt; — добавить чат в мониторинг\n"
    "/pause, /resume — пауза/снятие для текущего чата\n"
    "/remove chat &lt;chat_id&gt; — удалить чат\n\n"
    "<b>Ключевые слова</b>\n"
    "/keywords — список слов с кнопками удаления\n"
    "/addkeyword &lt;слово&gt; — добавить слово и сразу поискать по нему\n"
    "/remove &lt;слово&gt; — удалить ключевое слово\n"
    "ℹ️ Дальше слово работает само: всё новое, что подходит, приходит карточкой.\n\n"
    "<b>Прочее</b>\n"
    "/list — показать чаты, источники и слова\n"
    "/settings — текущие настройки\n"
    "/export — выгрузить настройки файлом\n"
    "/stats — статистика\n\n"
    "ℹ️ На биржах и в публичных каналах бот ищет сам, добавлять его никуда не "
    "нужно. Обычные чаты (не каналы) Bot API читать не умеет — для них нужен "
    "userbot, см. README."
)


def _auto_mode_line(config: Config) -> str:
    if config.monitor_all_chats:
        return (
            "🟢 <b>Авторежим включён</b> — беру в мониторинг любой чат, "
            "куда меня добавили. Остановить конкретный чат: /pause в нём."
        )
    return (
        "⚪️ <b>Авторежим выключен</b> — мониторю только чаты, добавленные "
        "через /addchat. Включить: <code>MONITOR_ALL_CHATS=true</code>."
    )


@router.message(Command("start", "help"))
async def cmd_start(message: Message, config: Config) -> None:
    if not await _guard(message, config):
        return
    await message.answer(HELP_TEXT + "\n\n" + _auto_mode_line(config))


@router.message(Command("addchat"))
async def cmd_addchat(
    message: Message, command: CommandObject, config: Config, db: Database
) -> None:
    if not await _guard(message, config):
        return

    raw = (command.args or "").strip()
    chat_id = _parse_chat_id(raw) if raw else None
    title = ""
    if chat_id is None:
        await message.answer(
            "Использование: <code>/addchat -1001234567890</code>\n"
            "Подсказка: чтобы узнать id, перешлите сообщение из чата боту "
            "@userinfobot или посмотрите лог."
        )
        return

    added = await db.add_chat(chat_id, title)
    if added:
        await message.answer(f"✅ Чат <code>{chat_id}</code> добавлен в мониторинг.")
        logger.info("Chat %s added to monitoring", chat_id)
    else:
        await message.answer(f"ℹ️ Чат <code>{chat_id}</code> уже отслеживается.")


@router.message(Command("addkeyword"))
async def cmd_addkeyword(
    message: Message, command: CommandObject, config: Config, db: Database, poller=None
) -> None:
    if not await _guard(message, config):
        return

    keyword = (command.args or "").strip()
    if not keyword:
        await message.answer(
            "Использование: <code>/addkeyword ищу разработчика</code>"
        )
        return

    if await db.add_keyword(keyword):
        logger.info("Keyword added: %r", keyword)
        lines = [f"✅ Ключевое слово добавлено: <b>{html.escape(keyword)}</b>"]
        # A keyword is only worth adding if it produces results now, so scan the
        # current window of every source immediately instead of waiting for the
        # next scheduled cycle. Leads arrive as separate cards.
        if poller is not None and config.poll_sources:
            poller.scan_backlog_soon(keyword)
            lines.append(
                "🔎 Ищу подходящие объявления в источниках — пришлю карточки "
                "по мере находок."
            )
        await message.answer("\n".join(lines))
    else:
        await message.answer(f"ℹ️ Ключевое слово уже есть: <b>{html.escape(keyword)}</b>")


@router.message(Command("list"))
async def cmd_list(message: Message, config: Config, db: Database) -> None:
    if not await _guard(message, config):
        return

    chats = await db.list_chats()
    keywords = await db.list_keywords()
    sources = await db.list_sources()

    lines = ["📋 <b>Мониторинг</b>", "", _auto_mode_line(config), ""]
    lines.append("<b>Внешние источники:</b>")
    if sources:
        for row in sources:
            mark = "⏸" if row.paused else "•"
            lines.append(f"{mark} <code>{html.escape(row.source_id)}</code>")
    else:
        lines.append("• <i>пусто</i>")

    lines.append("")
    lines.append("<b>Чаты:</b>")
    if chats:
        for chat in chats:
            label = chat.title or "без названия"
            mark = "⏸" if chat.paused else "•"
            lines.append(f"{mark} <code>{chat.chat_id}</code> — {label}")
    else:
        lines.append("• <i>пусто</i>")

    lines.append("")
    lines.append("<b>Ключевые слова:</b>")
    if keywords:
        lines.extend(f"• {kw}" for kw in keywords)
    else:
        lines.append("• <i>пусто</i>")

    await message.answer("\n".join(lines))


@router.message(Command("remove"))
async def cmd_remove(
    message: Message, command: CommandObject, config: Config, db: Database
) -> None:
    if not await _guard(message, config):
        return

    args = (command.args or "").strip()
    if not args:
        await message.answer(
            "Что удалить?\n"
            "<code>/remove верстка</code> — ключевое слово\n"
            "<code>/remove chat -1001234567890</code> — чат\n\n"
            "Список слов с кнопками удаления: /keywords"
        )
        return

    parts = args.split(maxsplit=1)
    target = parts[0].lower()
    value = parts[1].strip() if len(parts) > 1 else ""

    if target in {"chat", "чат"}:
        chat_id = _parse_chat_id(value)
        if chat_id is None:
            await message.answer("Укажите числовой chat_id: <code>/remove chat -100...</code>")
            return
        if await db.remove_chat(chat_id):
            await message.answer(f"🗑 Чат <code>{chat_id}</code> удалён из мониторинга.")
            logger.info("Chat %s removed", chat_id)
        else:
            await message.answer(f"⚠️ Чат <code>{chat_id}</code> не найден.")
        return

    if target in {"keyword", "слово"}:
        if not value:
            await message.answer("Укажите слово: <code>/remove ищу разработчика</code>")
            return
        await _delete_keyword(message, db, value)
        return

    # Bare argument: a number is a chat id, anything else is a keyword. This is
    # what people actually type, so /remove <слово> has to work without the
    # "keyword" prefix.
    if _parse_chat_id(args) is not None:
        chat_id = _parse_chat_id(args)
        if await db.remove_chat(chat_id):
            await message.answer(f"🗑 Чат <code>{chat_id}</code> удалён из мониторинга.")
            logger.info("Chat %s removed", chat_id)
        else:
            await message.answer(f"⚠️ Чат <code>{chat_id}</code> не найден.")
        return

    await _delete_keyword(message, db, args)


async def _delete_keyword(message: Message, db: Database, keyword: str) -> None:
    """Remove one keyword and say what happened, including near misses."""
    keyword = keyword.strip()
    if await db.remove_keyword(keyword):
        await message.answer(f"🗑 Ключевое слово удалено: <b>{html.escape(keyword)}</b>")
        logger.info("Keyword removed: %r", keyword)
        return

    # Deleting by hand is easy to get wrong (case, spacing, typos), so point at
    # the stored spelling instead of only saying "not found".
    stored = await db.list_keywords()
    similar = _similar_keywords(keyword, stored)
    if similar:
        hints = ", ".join(f"<code>{html.escape(s)}</code>" for s in similar)
        await message.answer(
            f"⚠️ Слова <b>{html.escape(keyword)}</b> нет. Похожие: {hints}\n"
            "Удалить можно кнопкой: /keywords"
        )
        return
    await message.answer(
        f"⚠️ Ключевое слово не найдено: <b>{html.escape(keyword)}</b>\n"
        "Все слова с кнопками удаления: /keywords"
    )


def _similar_keywords(needle: str, stored: list[str], limit: int = 5) -> list[str]:
    """Stored keywords that look like what the user typed."""
    needle_low = needle.strip().lower()
    return [kw for kw in stored if needle_low and needle_low in kw][:limit]


@router.message(Command("keywords"))
async def cmd_keywords(message: Message, config: Config, db: Database) -> None:
    if not await _guard(message, config):
        return
    keywords = await db.list_keywords()
    await message.answer(
        _keywords_text(keywords), reply_markup=_keywords_keyboard(keywords)
    )


def _keywords_text(keywords: list[str]) -> str:
    if not keywords:
        return (
            "🔑 <b>Ключевые слова</b>\n\n<i>Список пуст.</i>\n"
            "Добавьте слово: <code>/addkeyword нужен бот</code>"
        )
    return (
        f"🔑 <b>Ключевые слова</b> ({len(keywords)})\n\n"
        "Нажмите на слово, чтобы удалить его.\n"
        "Добавить новое: <code>/addkeyword нужен сайт</code>"
    )


def _keyword_digest(keyword: str) -> str:
    """Short stable id for a keyword, used in callback_data.

    Telegram caps callback_data at 64 bytes and Cyrillic takes two bytes per
    character, so the keyword itself cannot be the payload. A digest also beats
    a list index: an index silently points at a different word once the list
    changes, which would delete the wrong one.
    """
    return hashlib.sha1(keyword.encode("utf-8")).hexdigest()[:12]


def _keywords_keyboard(keywords: list[str]):
    """One button per keyword, two per row."""
    if not keywords:
        return None
    rows = []
    for index in range(0, len(keywords), 2):
        row = [
            InlineKeyboardButton(
                text=f"🗑 {keyword}"[:60],
                callback_data=f"kw:del:{_keyword_digest(keyword)}",
            )
            for keyword in keywords[index : index + 2]
        ]
        rows.append(row)
    return InlineKeyboardMarkup(inline_keyboard=rows)


@router.callback_query(F.data.startswith("kw:del:"))
async def on_keyword_delete(
    callback: CallbackQuery, config: Config, db: Database
) -> None:
    if not config.can_manage(callback.from_user.id if callback.from_user else None):
        await callback.answer("⛔ Команда доступна только администратору.", show_alert=True)
        return

    digest = (callback.data or "").split(":")[-1]
    keyword = next(
        (kw for kw in await db.list_keywords() if _keyword_digest(kw) == digest),
        None,
    )
    if keyword is None:
        # Deleted from another device or the list changed since rendering.
        await callback.answer(
            "Этого слова уже нет, обновите список: /keywords", show_alert=True
        )
        return

    if await db.remove_keyword(keyword):
        logger.info("Keyword removed via button: %r", keyword)
        remaining = await db.list_keywords()
        try:
            await callback.message.edit_text(
                _keywords_text(remaining) + f"\n\n🗑 Удалено: <b>{html.escape(keyword)}</b>",
                reply_markup=_keywords_keyboard(remaining),
            )
        except Exception as exc:  # noqa: BLE001 - the deletion already happened
            logger.warning("Could not update the keyword list message: %s", exc)
        await callback.answer(f"Удалено: {keyword}")
        return

    await callback.answer("Слово уже удалено", show_alert=True)


@router.message(Command("pause", "resume"))
async def cmd_pause(
    message: Message, command: CommandObject, config: Config, db: Database
) -> None:
    if not await _guard(message, config):
        return

    paused = command.command.lower() == "pause"
    action = "поставлен на паузу" if paused else "снят с паузы"
    verb = "⏸" if paused else "▶️"

    raw = (command.args or "").strip()
    if raw:
        chat_id = _parse_chat_id(raw)
        if chat_id is None:
            await message.answer(
                f"Укажите числовой chat_id: <code>/{command.command} -100...</code>"
            )
            return
    else:
        # No argument: the chat the command was typed in must be a group.
        if message.chat.type not in {"group", "supergroup", "channel"}:
            await message.answer(
                f"В личке нечего ставить на паузу.\n"
                f"Напишите <code>/{command.command} -1001234567890</code> "
                "или отправьте команду прямо в нужном чате."
            )
            return
        chat_id = message.chat.id

    if not await db.set_paused(chat_id, paused):
        await message.answer(
            f"⚠️ Чат <code>{chat_id}</code> не найден в мониторинге.\n"
            + (
                "В авторежиме он появится сам после первого сообщения."
                if config.monitor_all_chats
                else "Сначала добавьте его: <code>/addchat " f"{chat_id}</code>"
            )
        )
        return

    await message.answer(f"{verb} Чат <code>{chat_id}</code> {action}.")
    logger.info("Chat %s paused=%s", chat_id, paused)


@router.message(Command("settings"))
async def cmd_settings(message: Message, config: Config, db: Database) -> None:
    if not await _guard(message, config):
        return
    await message.answer(_settings_text(config, db))


@router.message(Command("export"))
async def cmd_export(message: Message, config: Config, db: Database) -> None:
    if not await _guard(message, config):
        return

    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M")
    await message.answer_document(
        BufferedInputFile(
            (await _settings_json(config, db)).encode("utf-8"),
            filename=f"va-lead-radar-settings-{stamp}.json",
        ),
        caption="📦 Настройки VA Lead Radar (секреты не включены).",
    )


async def _settings_payload(config: Config, db: Database) -> dict:
    """Collect effective settings. Secrets are reported as set/not set only."""
    chats = await db.list_chats()
    sources = await db.list_sources()
    stats = await db.stats()
    return {
        "auto_mode": config.monitor_all_chats,
        "chats_total": len(chats),
        "chats_active": sum(1 for c in chats if not c.paused),
        "chats_paused": sum(1 for c in chats if c.paused),
        "keywords": await db.list_keywords(),
        "chats": [
            {"chat_id": c.chat_id, "title": c.title, "paused": c.paused} for c in chats
        ],
        "sources_total": len(sources),
        "sources_active": sum(1 for s in sources if not s.paused),
        "sources": [
            {
                "source_id": s.source_id,
                "kind": s.kind,
                "target": s.target,
                "title": s.title,
                "paused": s.paused,
            }
            for s in sources
        ],
        "polling": {
            "enabled": config.poll_sources,
            "interval_seconds": config.poll_interval,
            "max_item_age_days": config.max_item_age_days,
            "tg_history_pages": config.tg_history_pages,
            "seed_defaults": config.seed_default_sources,
        },
        "userbot_configured": bool(
            config.telegram_api_id and config.telegram_api_hash and config.telegram_session
        ),
        "llm": {
            "provider": config.llm_provider,
            "model": config.model,
            "fallback_models": list(config.llm_fallback_models),
            "base_url": config.openai_base_url,
        },
        "storage": "postgres" if config.use_postgres else "sqlite",
        "mode": "webhook" if config.use_webhook else "polling",
        "admin_configured": bool(config.recipients),
        "admins": list(config.recipients),
        "open_commands": config.open_commands,
        "max_analyze_chars": config.max_analyze_chars,
        "log_level": config.log_level,
        "stats": stats,
    }


async def _settings_json(config: Config, db: Database) -> str:
    payload = await _settings_payload(config, db)
    payload["exported_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    payload["env"] = {
        "MONITOR_ALL_CHATS": str(config.monitor_all_chats).lower(),
        "POLL_SOURCES": str(config.poll_sources).lower(),
        "POLL_INTERVAL": str(config.poll_interval),
        "MAX_ITEM_AGE_DAYS": str(config.max_item_age_days),
        "SEED_DEFAULT_SOURCES": str(config.seed_default_sources).lower(),
        "LLM_PROVIDER": config.llm_provider,
        "LLM_MODEL": config.model,
        "LLM_FALLBACK_MODELS": ",".join(config.llm_fallback_models),
        "OPENAI_BASE_URL": config.openai_base_url,
        "MAX_ANALYZE_CHARS": str(config.max_analyze_chars),
        "LOG_LEVEL": config.log_level,
        "ADMIN_ID": str(config.admin_id),
        "ADMIN_IDS": ",".join(str(a) for a in config.admin_ids),
        "OPEN_COMMANDS": str(config.open_commands).lower(),
    }
    return json.dumps(payload, ensure_ascii=False, indent=2)


async def _settings_text(config: Config, db: Database) -> str:
    data = await _settings_payload(config, db)
    llm = data["llm"]

    lines = [
        "⚙️ <b>Настройки</b>",
        "",
        _auto_mode_line(config),
        "",
        f"<b>LLM:</b> {html.escape(llm['provider'])} / "
        f"<code>{html.escape(llm['model'])}</code>",
    ]
    if llm["fallback_models"]:
        fallbacks = ", ".join(html.escape(m) for m in llm["fallback_models"])
        lines.append(f"<b>Резервные модели:</b> <code>{fallbacks}</code>")
    if llm["provider"] == "openai":
        lines.append(f"<b>Шлюз:</b> <code>{html.escape(llm['base_url'])}</code>")

    lines += [
        f"<b>Хранилище:</b> {data['storage']}",
        f"<b>Режим:</b> {data['mode']}",
        f"<b>Админы:</b> "
        f"{', '.join(str(a) for a in data['admins']) if data['admins'] else 'не заданы'}",
        f"<b>Команды:</b> "
        f"{'доступны всем' if data['open_commands'] else 'только админам'}",
        f"<b>Лимит текста:</b> {data['max_analyze_chars']} символов",
        "",
        f"<b>Опрос источников:</b> "
        f"{'включён' if data['polling']['enabled'] else 'выключен'}, "
        f"каждые {data['polling']['interval_seconds']} с",
        f"<b>Максимальный возраст объявления:</b> "
        f"{data['polling']['max_item_age_days']} дн. "
        f"(0 — без ограничения)",
        f"<b>Страниц истории канала за цикл:</b> "
        f"{data['polling']['tg_history_pages']} "
        f"(страховка от пропусков, пока сервис спит)",
        f"<b>Userbot:</b> "
        f"{'настроен' if data['userbot_configured'] else 'не настроен'}",
        "",
        f"<b>Источники ({data['sources_active']} активных, "
        f"{data['sources_total'] - data['sources_active']} на паузе):</b>",
    ]

    if data["sources"]:
        for src in data["sources"]:
            mark = "⏸" if src["paused"] else "•"
            lines.append(f"{mark} <code>{html.escape(src['source_id'])}</code>")
    else:
        lines.append("• <i>пусто</i>")

    lines += [
        "",
        f"<b>Чаты ({data['chats_active']} активных, "
        f"{data['chats_paused']} на паузе):</b>",
    ]

    if data["chats"]:
        for chat in data["chats"]:
            mark = "⏸" if chat["paused"] else "•"
            title = html.escape(chat["title"] or "без названия")
            lines.append(f"{mark} <code>{chat['chat_id']}</code> — {title}")
    else:
        lines.append("• <i>пусто</i>")

    lines += ["", f"<b>Ключевые слова ({len(data['keywords'])}):</b>"]
    if data["keywords"]:
        lines.extend(f"• {html.escape(kw)}" for kw in data["keywords"])
    else:
        lines.append("• <i>пусто</i>")

    lines += [
        "",
        f"<b>Проанализировано:</b> {data['stats']['analysed']}, "
        f"<b>лидов:</b> {data['stats']['leads']}",
        "",
        "📦 Полная выгрузка: /export",
    ]
    return "\n".join(lines)


def _source_target(kind: str, raw: str) -> str:
    """Normalise a source target so ``@name`` and ``t.me/name`` match.

    Without this, the same channel added twice in different spellings would be
    polled twice and each post would arrive as two separate leads.
    """
    value = raw.strip()
    if kind == "tg_public":
        return normalise_channel(value)
    return value


def _source_id(kind: str, raw: str) -> str:
    return f"{kind}:{_source_target(kind, raw)}"


@router.message(Command("sources"))
async def cmd_sources(message: Message, config: Config, db: Database) -> None:
    if not await _guard(message, config):
        return

    sources = await db.list_sources()
    lines = ["🌐 <b>Внешние источники</b>", ""]

    if sources:
        for row in sources:
            mark = "⏸" if row.paused else "•"
            lines.append(
                f"{mark} <code>{row.source_id}</code>\n"
                f"    {html.escape(row.display)}"
            )
    else:
        lines.append("• <i>пусто</i>")

    lines += [
        "",
        f"<b>Опрос:</b> {'включён' if config.poll_sources else 'выключен'}, "
        f"каждые {config.poll_interval} с",
        "",
        "<b>Как добавить</b>",
        kind_help(),
        "",
        "Пример: <code>/addsource tg_public freelance_orders</code>",
    ]
    await message.answer("\n".join(lines))


@router.message(Command("addsource"))
async def cmd_addsource(
    message: Message, command: CommandObject, config: Config, db: Database
) -> None:
    if not await _guard(message, config):
        return

    args = (command.args or "").strip()
    parts = args.split(maxsplit=1)
    if len(parts) < 2:
        await message.answer(
            "Использование: <code>/addsource &lt;тип&gt; &lt;адрес&gt;</code>\n\n"
            + kind_help()
            + "\n\nПример: <code>/addsource rss https://www.freelancer.com/rss.xml</code>"
        )
        return

    kind, raw_target = parts[0].strip().lower(), parts[1].strip()
    if kind not in SOURCE_KINDS:
        await message.answer(
            f"⚠️ Неизвестный тип <code>{html.escape(kind)}</code>.\n\n" + kind_help()
        )
        return

    if kind == "userbot" and not config.telegram_session:
        await message.answer(
            "⚠️ Тип <code>userbot</code> требует ключей Telegram-аккаунта "
            "(<code>TELEGRAM_API_ID</code>, <code>TELEGRAM_API_HASH</code>, "
            "<code>TELEGRAM_SESSION</code>). Пока их нет, источник сохранится, "
            "но опрашиваться не будет. Инструкция — в README."
        )

    target = _source_target(kind, raw_target)
    if kind == "tg_public" and not is_valid_channel(target):
        await message.answer(
            f"⚠️ <code>{html.escape(raw_target)}</code> не похоже на публичный канал. "
            "Нужен @username канала (не приватная ссылка-приглашение)."
        )
        return

    if await db.add_source(kind, target):
        await message.answer(
            f"✅ Источник добавлен: <code>{html.escape(kind + ':' + target)}</code>\n"
            "Опрошу его в ближайшем цикле или сразу по /poll."
        )
        logger.info("Source added: %s:%s", kind, target)
    else:
        await message.answer(
            f"ℹ️ Источник уже есть: <code>{html.escape(kind + ':' + target)}</code>"
        )


@router.message(Command("removesource"))
async def cmd_removesource(
    message: Message, command: CommandObject, config: Config, db: Database
) -> None:
    if not await _guard(message, config):
        return

    args = (command.args or "").strip()
    parts = args.split(maxsplit=1)
    if len(parts) < 2:
        await message.answer(
            "Использование: <code>/removesource &lt;тип&gt; &lt;адрес&gt;</code>\n"
            "Например: <code>/removesource tg_public freelance_orders</code>"
        )
        return

    kind, raw_target = parts[0].strip().lower(), parts[1].strip()
    source_id = _source_id(kind, raw_target)
    if await db.remove_source(source_id):
        await message.answer(f"🗑 Источник удалён: <code>{html.escape(source_id)}</code>")
        logger.info("Source removed: %s", source_id)
    else:
        await message.answer(f"⚠️ Источник не найден: <code>{html.escape(source_id)}</code>")


@router.message(Command("pause_source", "resume_source"))
async def cmd_pause_source(
    message: Message, command: CommandObject, config: Config, db: Database
) -> None:
    if not await _guard(message, config):
        return

    paused = command.command.lower() == "pause_source"
    verb = "⏸" if paused else "▶️"
    action = "на паузе" if paused else "снова опрашивается"

    args = (command.args or "").strip()
    parts = args.split(maxsplit=1)
    if len(parts) < 2:
        await message.answer(
            f"Использование: <code>/{command.command} &lt;тип&gt; &lt;адрес&gt;</code>\n"
            f"Например: <code>/{command.command} rss https://www.freelancer.com/rss.xml</code>"
        )
        return

    source_id = _source_id(parts[0].strip().lower(), parts[1].strip())
    if await db.set_source_paused(source_id, paused):
        await message.answer(f"{verb} Источник <code>{html.escape(source_id)}</code> {action}.")
        logger.info("Source %s paused=%s", source_id, paused)
    else:
        await message.answer(f"⚠️ Источник не найден: <code>{html.escape(source_id)}</code>")


@router.message(Command("poll"))
async def cmd_poll(message: Message, config: Config, poller) -> None:
    if not await _admin_guard(message, config):
        return

    if poller is None:
        await message.answer("⚠️ Опрос источников недоступен в этом режиме.")
        return

    await message.answer("🔄 Опрошу источники, это может занять до минуты…")
    try:
        stats = await poller.run_once()
    except Exception as exc:  # noqa: BLE001 - report instead of crashing the handler
        logger.exception("Manual poll failed: %s", exc)
        await message.answer(f"⚠️ Опрос не удался: {html.escape(str(exc))}")
        return

    await message.answer(
        "✅ <b>Опрос завершён</b>\n"
        f"Источников: {stats['sources']}\n"
        f"Объявлений: {stats['items']}\n"
        f"Совпало по словам: {stats['matched']}\n"
        f"Лидов: {stats['leads']}\n"
        f"Отправлено карточек: {stats['sent']}"
    )


@router.message(Command("stats"))
async def cmd_stats(message: Message, config: Config, db: Database) -> None:
    if not await _guard(message, config):
        return
    stats = await db.stats()
    await message.answer(
        "📊 <b>Статистика</b>\n"
        f"Чатов: {stats['chats']}\n"
        f"Источников: {stats['sources']}\n"
        f"Ключевых слов: {stats['keywords']}\n"
        f"Проанализировано сообщений: {stats['analysed']}\n"
        f"Найдено лидов: {stats['leads']}"
    )
