"""Tests for managing keywords: /addkeyword, /remove and the /keywords buttons."""

import pytest

from app.config import Config
from app.db import SQLiteDatabase
from app.handlers.admin import (
    _keyword_digest,
    _keywords_keyboard,
    cmd_addkeyword,
    cmd_keywords,
    cmd_remove,
    on_keyword_delete,
)


class FakeMessage:
    def __init__(self, user_id: int = 42):
        self.chat = type("Chat", (), {"id": 1, "type": "private"})()
        self.from_user = type("User", (), {"id": user_id})()
        self.answers: list[str] = []
        self.keyboard = None

    async def answer(self, text, reply_markup=None, **kwargs):
        self.answers.append(text)
        self.keyboard = reply_markup

    @property
    def last(self) -> str:
        return self.answers[-1]


class FakeCommand:
    def __init__(self, command: str, args: str = "") -> None:
        self.command = command
        self.args = args


class FakeCallback:
    def __init__(self, data: str, user_id: int = 42) -> None:
        self.data = data
        self.from_user = type("User", (), {"id": user_id})()
        self.alerts: list[str] = []
        self.toasts: list[str] = []
        self.message = self

    async def answer(self, text="", show_alert=False):
        (self.alerts if show_alert else self.toasts).append(text)

    async def edit_text(self, text, reply_markup=None):
        self.edited = text
        self.keyboard = reply_markup


class NoPoller:
    def scan_backlog_soon(self, keyword: str) -> None:
        pass


def make_config(**overrides) -> Config:
    base = dict(
        bot_token="1:abc", admin_id=42, llm_api_key="k", poll_sources=False
    )
    base.update(overrides)
    return Config(**base)


@pytest.mark.asyncio
async def test_addkeyword_stores_the_word(tmp_path):
    async with SQLiteDatabase(tmp_path / "t.db") as db:
        message = FakeMessage()

        await cmd_addkeyword(
            message, FakeCommand("addkeyword", "верстка лендинга"), make_config(), db, NoPoller()
        )

        assert "добавлено" in message.last
        assert "верстка лендинга" in await db.list_keywords()


@pytest.mark.asyncio
async def test_addkeyword_reports_a_duplicate(tmp_path):
    async with SQLiteDatabase(tmp_path / "t.db") as db:
        await db.add_keyword("нужен бот")
        message = FakeMessage()

        await cmd_addkeyword(
            message, FakeCommand("addkeyword", "Нужен Бот"), make_config(), db, NoPoller()
        )

        assert "уже есть" in message.last
        assert await db.list_keywords() == ["нужен бот"]


@pytest.mark.asyncio
async def test_remove_deletes_a_keyword_without_the_keyword_prefix(tmp_path):
    """`/remove <слово>` is what people type; the old form needed a prefix."""
    async with SQLiteDatabase(tmp_path / "t.db") as db:
        await db.add_keyword("нужен бот")
        message = FakeMessage()

        await cmd_remove(message, FakeCommand("remove", "нужен бот"), make_config(), db)

        assert "удалено" in message.last
        assert await db.list_keywords() == []


@pytest.mark.asyncio
async def test_remove_still_accepts_the_explicit_keyword_form(tmp_path):
    async with SQLiteDatabase(tmp_path / "t.db") as db:
        await db.add_keyword("нужен бот")
        message = FakeMessage()

        await cmd_remove(
            message, FakeCommand("remove", "keyword нужен бот"), make_config(), db
        )

        assert "удалено" in message.last
        assert await db.list_keywords() == []


@pytest.mark.asyncio
async def test_remove_suggests_similar_words_on_a_typo(tmp_path):
    async with SQLiteDatabase(tmp_path / "t.db") as db:
        await db.add_keyword("нужен бот для магазина")
        message = FakeMessage()

        await cmd_remove(message, FakeCommand("remove", "бот"), make_config(), db)

        assert "Похожие" in message.last
        assert "нужен бот для магазина" in message.last
        assert await db.list_keywords() == ["нужен бот для магазина"]


@pytest.mark.asyncio
async def test_remove_treats_a_number_as_a_chat_id(tmp_path):
    async with SQLiteDatabase(tmp_path / "t.db") as db:
        await db.add_chat(-1001, "Dev Chat")
        message = FakeMessage()

        await cmd_remove(message, FakeCommand("remove", "-1001"), make_config(), db)

        assert "удалён из мониторинга" in message.last
        assert await db.list_chats() == []


@pytest.mark.asyncio
async def test_keywords_shows_a_button_per_word(tmp_path):
    async with SQLiteDatabase(tmp_path / "t.db") as db:
        await db.add_keyword("нужен бот")
        await db.add_keyword("нужен сайт")
        message = FakeMessage()

        await cmd_keywords(message, make_config(), db)

        buttons = [b for row in message.keyboard.inline_keyboard for b in row]
        assert len(buttons) == 2
        assert {b.callback_data for b in buttons} == {
            f"kw:del:{_keyword_digest('нужен бот')}",
            f"kw:del:{_keyword_digest('нужен сайт')}",
        }


@pytest.mark.asyncio
async def test_keyword_button_deletes_exactly_that_word(tmp_path):
    async with SQLiteDatabase(tmp_path / "t.db") as db:
        await db.add_keyword("нужен бот")
        await db.add_keyword("нужен сайт")
        callback = FakeCallback(f"kw:del:{_keyword_digest('нужен бот')}")

        await on_keyword_delete(callback, make_config(), db)

        assert await db.list_keywords() == ["нужен сайт"]
        assert "Удалено" in callback.toasts[0]


@pytest.mark.asyncio
async def test_keyword_button_survives_a_changed_list(tmp_path):
    """A digest keeps pointing at the right word when the list shifts."""
    async with SQLiteDatabase(tmp_path / "t.db") as db:
        await db.add_keyword("нужен бот")
        await db.add_keyword("нужен сайт")
        callback = FakeCallback(f"kw:del:{_keyword_digest('нужен сайт')}")
        # The list changes between rendering and the tap.
        await db.remove_keyword("нужен бот")
        await db.add_keyword("верстка")

        await on_keyword_delete(callback, make_config(), db)

        assert await db.list_keywords() == ["верстка"]


@pytest.mark.asyncio
async def test_keyword_button_for_a_deleted_word_warns(tmp_path):
    async with SQLiteDatabase(tmp_path / "t.db") as db:
        await db.add_keyword("нужен бот")
        callback = FakeCallback(f"kw:del:{_keyword_digest('нужен бот')}")
        await db.remove_keyword("нужен бот")

        await on_keyword_delete(callback, make_config(), db)

        assert callback.alerts and "уже нет" in callback.alerts[0]


@pytest.mark.asyncio
async def test_keyword_button_respects_closed_commands(tmp_path):
    async with SQLiteDatabase(tmp_path / "t.db") as db:
        await db.add_keyword("нужен бот")
        callback = FakeCallback(f"kw:del:{_keyword_digest('нужен бот')}", user_id=999)

        await on_keyword_delete(callback, make_config(open_commands=False), db)

        assert "только администратору" in callback.alerts[0]
        assert await db.list_keywords() == ["нужен бот"]


def test_keyboard_is_none_when_there_are_no_keywords():
    assert _keywords_keyboard([]) is None
