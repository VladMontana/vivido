from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.types import CallbackQuery, Message

from vivido.bot import handlers


def _make_message(
    *,
    chat_type: str = "supergroup",
    chat_id: int = -100123456,
    text: str | None = None,
    message_id: int = 123,
) -> MagicMock:
    message = MagicMock(spec=Message)
    message.chat = MagicMock()
    message.chat.type = chat_type
    message.chat.id = chat_id
    message.text = text
    message.message_id = message_id
    message.answer = AsyncMock()
    message.edit_reply_markup = AsyncMock()
    return message


def _make_callback(
    *,
    data: str = "set_quality:720",
    chat_type: str = "supergroup",
    chat_id: int = -100123456,
    user_id: int = 555,
) -> MagicMock:
    callback = MagicMock(spec=CallbackQuery)
    callback.data = data
    callback.from_user = SimpleNamespace(id=user_id)
    callback.message = _make_message(chat_type=chat_type, chat_id=chat_id)
    callback.answer = AsyncMock()
    return callback


def _make_bot(member_status: str | Exception = "administrator") -> AsyncMock:
    bot = AsyncMock()
    bot.get_me.return_value = SimpleNamespace(username="vivido_test_bot")
    if isinstance(member_status, Exception):
        bot.get_chat_member.side_effect = member_status
    else:
        bot.get_chat_member.return_value = SimpleNamespace(status=member_status)
    return bot


@pytest.mark.asyncio
async def test_quality_callback_fail_closed_when_get_chat_member_raises(monkeypatch):
    mock_set = AsyncMock()
    monkeypatch.setattr(handlers.redis_manager, "set", mock_set)

    bot = _make_bot(RuntimeError("Telegram API unavailable"))
    callback = _make_callback()

    await handlers.handle_quality_callback(callback, bot)

    mock_set.assert_not_called()
    callback.answer.assert_called()
    assert callback.answer.call_args.kwargs.get("show_alert") is True
    assert "права администратора" in callback.answer.call_args.args[0]


@pytest.mark.asyncio
async def test_quality_callback_rejects_non_admin(monkeypatch):
    mock_set = AsyncMock()
    monkeypatch.setattr(handlers.redis_manager, "set", mock_set)

    bot = _make_bot("member")
    callback = _make_callback()

    await handlers.handle_quality_callback(callback, bot)

    mock_set.assert_not_called()
    callback.answer.assert_called_once()
    assert callback.answer.call_args.kwargs.get("show_alert") is True


@pytest.mark.asyncio
async def test_quality_callback_admin_saves_quality(monkeypatch):
    mock_set = AsyncMock(return_value=True)
    monkeypatch.setattr(handlers.redis_manager, "set", mock_set)

    bot = _make_bot("administrator")
    callback = _make_callback(data="set_quality:720", chat_id=-100999)

    await handlers.handle_quality_callback(callback, bot)

    mock_set.assert_awaited_once_with("chat_quality:-100999", "720")
    callback.message.edit_reply_markup.assert_awaited_once()
    callback.answer.assert_awaited_once()
    assert "720" in callback.answer.call_args.args[0]


@pytest.mark.asyncio
async def test_quality_callback_allows_creator(monkeypatch):
    mock_set = AsyncMock(return_value=True)
    monkeypatch.setattr(handlers.redis_manager, "set", mock_set)

    bot = _make_bot("creator")
    callback = _make_callback(data="set_quality:1080")

    await handlers.handle_quality_callback(callback, bot)

    mock_set.assert_awaited_once_with(f"chat_quality:{callback.message.chat.id}", "1080")


@pytest.mark.asyncio
async def test_quality_callback_rejects_private_chat(monkeypatch):
    mock_set = AsyncMock()
    monkeypatch.setattr(handlers.redis_manager, "set", mock_set)

    bot = _make_bot("administrator")
    callback = _make_callback(chat_type="private", chat_id=42)

    await handlers.handle_quality_callback(callback, bot)

    mock_set.assert_not_called()
    bot.get_chat_member.assert_not_called()
    callback.answer.assert_awaited_once()
    assert callback.answer.call_args.kwargs.get("show_alert") is True
    assert "только в группах" in callback.answer.call_args.args[0]


@pytest.mark.asyncio
async def test_quality_callback_handles_redis_error(monkeypatch):
    mock_set = AsyncMock(side_effect=ConnectionError("Redis down"))
    monkeypatch.setattr(handlers.redis_manager, "set", mock_set)

    bot = _make_bot("administrator")
    callback = _make_callback()

    await handlers.handle_quality_callback(callback, bot)

    mock_set.assert_awaited_once()
    callback.message.edit_reply_markup.assert_not_called()
    callback.answer.assert_awaited_once()
    assert callback.answer.call_args.kwargs.get("show_alert") is True
    assert "Не удалось сохранить настройку" in callback.answer.call_args.args[0]


@pytest.mark.asyncio
async def test_quality_callback_ignores_invalid_data(monkeypatch):
    mock_set = AsyncMock()
    monkeypatch.setattr(handlers.redis_manager, "set", mock_set)

    bot = _make_bot("administrator")
    callback = _make_callback(data="set_quality:999")

    await handlers.handle_quality_callback(callback, bot)

    mock_set.assert_not_called()
    callback.answer.assert_not_called()


@pytest.mark.asyncio
async def test_start_private_mentions_privacy_mode_and_admin():
    message = _make_message(chat_type="private", chat_id=1)
    bot = _make_bot()

    await handlers.handle_start(message, bot)

    message.answer.assert_awaited_once()
    text = message.answer.call_args.args[0]
    assert "/setprivacy" in text
    assert "администратор" in text.lower()
    assert "Disable" in text
    assert "/sglypa" in text
    assert message.answer.call_args.kwargs.get("parse_mode") == "HTML"


@pytest.mark.asyncio
async def test_start_group_mentions_privacy_mode_and_sglypa():
    message = _make_message(chat_type="supergroup")
    bot = _make_bot()

    await handlers.handle_start(message, bot)

    message.answer.assert_awaited_once()
    text = message.answer.call_args.args[0]
    assert "/setprivacy" in text
    assert "администратор" in text.lower()
    assert "/sglypa" in text
    assert message.answer.call_args.kwargs.get("parse_mode") == "HTML"


@pytest.mark.asyncio
async def test_help_group_mentions_privacy_mode_and_sglypa_rules():
    message = _make_message(chat_type="supergroup")
    bot = _make_bot()

    await handlers.handle_help(message, bot)

    message.answer.assert_awaited_once()
    text = message.answer.call_args.args[0]
    assert "/setprivacy" in text
    assert "администратор" in text.lower()
    assert "/sglypa" in text
    assert "выключен" in text
    assert "подтвержден" in text
    assert message.answer.call_args.kwargs.get("parse_mode") == "HTML"


@pytest.mark.asyncio
async def test_media_links_private_mentions_privacy_mode():
    message = _make_message(
        chat_type="private",
        text="https://youtu.be/dQw4w9WgXcQ",
    )
    bot = _make_bot()

    await handlers.handle_media_links(message, bot)

    message.answer.assert_awaited_once()
    text = message.answer.call_args.args[0]
    assert "/setprivacy" in text
    assert "администратор" in text.lower()


@pytest.mark.asyncio
async def test_media_links_handles_celery_delay_error(monkeypatch):
    monkeypatch.setattr(handlers.redis_manager, "get", AsyncMock(return_value=None))

    mock_task = MagicMock()
    mock_task.delay.side_effect = RuntimeError("Celery broker unavailable")
    monkeypatch.setattr(handlers, "process_media_url", mock_task)

    message = MagicMock(spec=Message)
    message.text = "https://youtu.be/dQw4w9WgXcQ"
    message.chat = MagicMock()
    message.chat.id = -100777
    message.chat.type = "supergroup"
    message.message_id = 123
    message.answer = AsyncMock()

    bot = AsyncMock()

    await handlers.handle_media_links(message, bot)

    mock_task.delay.assert_called_once_with(
        chat_id=-100777,
        reply_to_message_id=123,
        url="https://youtu.be/dQw4w9WgXcQ",
        quality=1080,
    )
    message.answer.assert_awaited_once()
    assert "Не удалось поставить ссылку в очередь" in message.answer.call_args.args[0]
    assert message.answer.call_args.kwargs.get("reply_to_message_id") == 123


@pytest.mark.asyncio
async def test_media_links_enqueue_success_uses_to_thread(monkeypatch):
    monkeypatch.setattr(handlers.redis_manager, "get", AsyncMock(return_value=None))

    fake_task = SimpleNamespace(id="task-123")
    mock_delay = MagicMock(return_value=fake_task)
    mock_task = MagicMock()
    mock_task.delay = mock_delay
    monkeypatch.setattr(handlers, "process_media_url", mock_task)

    to_thread_calls = []

    async def fake_to_thread(func, /, *args, **kwargs):
        to_thread_calls.append((func, args, kwargs))
        return func(*args, **kwargs)

    monkeypatch.setattr(handlers.asyncio, "to_thread", fake_to_thread)

    message = _make_message(text="https://youtu.be/dQw4w9WgXcQ", message_id=321)
    bot = AsyncMock()

    await handlers.handle_media_links(message, bot)

    assert len(to_thread_calls) == 1
    assert to_thread_calls[0][0] is mock_delay
    assert to_thread_calls[0][2] == {
        "chat_id": message.chat.id,
        "reply_to_message_id": 321,
        "url": "https://youtu.be/dQw4w9WgXcQ",
        "quality": 1080,
    }
    message.answer.assert_not_awaited()


@pytest.mark.asyncio
async def test_media_links_handles_answer_failure_on_celery_error(monkeypatch):
    monkeypatch.setattr(handlers.redis_manager, "get", AsyncMock(return_value=None))

    mock_task = MagicMock()
    mock_task.delay.side_effect = RuntimeError("broker down")
    monkeypatch.setattr(handlers, "process_media_url", mock_task)

    message = _make_message(text="https://youtu.be/dQw4w9WgXcQ")
    message.answer = AsyncMock(side_effect=RuntimeError("cannot send message"))
    bot = AsyncMock()

    # Не должно падать даже если отправка уведомления об ошибке тоже не удалась
    await handlers.handle_media_links(message, bot)

    message.answer.assert_awaited_once()
