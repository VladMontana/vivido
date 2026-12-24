from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram import Bot
from aiogram.types import CallbackQuery, Message

from vivido.bot import sglypa_handlers
from vivido.keyboards import get_sglypa_clear_confirm_keyboard, get_sglypa_keyboard


def make_message(
    chat_type: str = "group",
    chat_id: int = -100123,
    user_id: int = 555,
    text: str | None = "привет всем",
) -> MagicMock:
    message = MagicMock(spec=Message)
    message.chat = MagicMock()
    message.chat.id = chat_id
    message.chat.type = chat_type
    message.from_user = MagicMock()
    message.from_user.id = user_id
    message.from_user.is_bot = False
    message.text = text
    message.caption = None
    message.photo = None
    message.animation = None
    message.video = None
    message.sticker = None
    message.reply_to_message = None
    message.message_id = 77
    message.answer = AsyncMock()
    message.answer_photo = AsyncMock()
    message.answer_animation = AsyncMock()
    message.answer_video = AsyncMock()
    message.answer_sticker = AsyncMock()
    message.edit_text = AsyncMock()
    message.edit_reply_markup = AsyncMock()
    return message


def make_bot(
    status: str = "administrator",
    get_member_error: Exception | None = None,
) -> MagicMock:
    bot = MagicMock(spec=Bot)
    bot.id = 999
    bot.get_me = AsyncMock(return_value=SimpleNamespace(username="test_vivido_bot"))
    if get_member_error is not None:
        bot.get_chat_member = AsyncMock(side_effect=get_member_error)
    else:
        bot.get_chat_member = AsyncMock(return_value=SimpleNamespace(status=status))
    return bot


def make_callback(
    data: str,
    chat_type: str = "group",
    user_id: int = 555,
    chat_id: int = -100123,
) -> MagicMock:
    callback = MagicMock(spec=CallbackQuery)
    callback.data = data
    callback.from_user = MagicMock()
    callback.from_user.id = user_id
    callback.message = make_message(
        chat_type=chat_type, chat_id=chat_id, user_id=user_id
    )
    callback.answer = AsyncMock()
    return callback


@pytest.fixture
def deps(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    mocks = SimpleNamespace(
        get_sglypa_settings=AsyncMock(return_value=(False, 10)),
        set_sglypa_enabled=AsyncMock(return_value=None),
        set_sglypa_chance=AsyncMock(return_value=None),
        clear_chat_memory=AsyncMock(return_value=7),
        learn_message=AsyncMock(return_value=True),
        save_chat_media=AsyncMock(return_value=None),
        generate_phrase=AsyncMock(return_value="Тестовая фраза"),
        get_random_photo=AsyncMock(return_value=None),
        get_random_media=AsyncMock(return_value=None),
    )
    for name, mock in vars(mocks).items():
        monkeypatch.setattr(sglypa_handlers, name, mock)
    return mocks


async def test_sglypa_command_non_admin_not_shown(deps: SimpleNamespace) -> None:
    bot = make_bot(status="member")
    message = make_message()

    await sglypa_handlers.handle_sglypa_command(message, bot)

    message.answer.assert_awaited_once()
    args, kwargs = message.answer.call_args
    assert "только администраторам" in args[0]
    assert "reply_markup" not in kwargs or kwargs["reply_markup"] is None
    deps.get_sglypa_settings.assert_not_called()


async def test_sglypa_command_get_chat_member_exception_fail_closed(
    deps: SimpleNamespace,
) -> None:
    bot = make_bot(get_member_error=RuntimeError("Telegram API unavailable"))
    message = make_message()

    await sglypa_handlers.handle_sglypa_command(message, bot)

    message.answer.assert_awaited_once()
    text = message.answer.call_args.args[0]
    assert "только администраторам" in text
    deps.get_sglypa_settings.assert_not_called()


@pytest.mark.parametrize("status", ["creator", "administrator"])
async def test_sglypa_command_admin_shows_settings(
    deps: SimpleNamespace, status: str
) -> None:
    bot = make_bot(status=status)
    message = make_message()

    await sglypa_handlers.handle_sglypa_command(message, bot)

    message.answer.assert_awaited_once()
    args, kwargs = message.answer.call_args
    assert "Настройки Сглыпы" in args[0]
    assert "30 дней" in args[0]
    assert kwargs["reply_markup"] == get_sglypa_keyboard(enabled=False, chance=10)


async def test_sglypa_command_redis_error_handled(deps: SimpleNamespace) -> None:
    bot = make_bot(status="administrator")
    message = make_message()
    deps.get_sglypa_settings.side_effect = ConnectionError("Redis down")

    await sglypa_handlers.handle_sglypa_command(message, bot)

    message.answer.assert_awaited_once()
    assert "Не удалось" in message.answer.call_args.args[0]


async def test_callback_toggle_get_chat_member_exception_fail_closed(
    deps: SimpleNamespace,
) -> None:
    bot = make_bot(get_member_error=TimeoutError("get_chat_member timeout"))
    callback = make_callback("sglypa:toggle")

    await sglypa_handlers.handle_sglypa_callback(callback, bot)

    deps.set_sglypa_enabled.assert_not_called()
    deps.set_sglypa_chance.assert_not_called()
    deps.clear_chat_memory.assert_not_called()
    callback.message.edit_text.assert_not_called()
    callback.answer.assert_awaited_once()
    assert callback.answer.call_args.kwargs.get("show_alert") is True


@pytest.mark.parametrize(
    "data",
    [
        "sglypa:toggle",
        "sglypa:chance:20",
        "sglypa:clear",
        "sglypa:clear_confirm",
        "sglypa:clear_cancel",
    ],
)
async def test_callback_non_admin_all_actions_forbidden(
    deps: SimpleNamespace, data: str
) -> None:
    bot = make_bot(status="member")
    callback = make_callback(data)

    await sglypa_handlers.handle_sglypa_callback(callback, bot)

    deps.set_sglypa_enabled.assert_not_called()
    deps.set_sglypa_chance.assert_not_called()
    deps.clear_chat_memory.assert_not_called()
    callback.message.edit_text.assert_not_called()
    callback.message.edit_reply_markup.assert_not_called()
    callback.answer.assert_awaited_once()
    assert callback.answer.call_args.kwargs.get("show_alert") is True


@pytest.mark.parametrize(
    "data",
    [
        "sglypa:toggle",
        "sglypa:chance:20",
        "sglypa:clear",
        "sglypa:clear_confirm",
        "sglypa:clear_cancel",
    ],
)
async def test_callback_in_private_chat_forbidden(
    deps: SimpleNamespace, data: str
) -> None:
    bot = make_bot(status="creator")
    callback = make_callback(data, chat_type="private")

    await sglypa_handlers.handle_sglypa_callback(callback, bot)

    callback.answer.assert_awaited_once_with(
        "Настройки доступны только в группах", show_alert=True
    )
    bot.get_chat_member.assert_not_called()
    deps.set_sglypa_enabled.assert_not_called()
    deps.set_sglypa_chance.assert_not_called()
    deps.clear_chat_memory.assert_not_called()
    callback.message.edit_text.assert_not_called()
    callback.message.edit_reply_markup.assert_not_called()


async def test_callback_clear_asks_confirmation_without_deleting(
    deps: SimpleNamespace,
) -> None:
    bot = make_bot(status="administrator")
    callback = make_callback("sglypa:clear")

    await sglypa_handlers.handle_sglypa_callback(callback, bot)

    deps.clear_chat_memory.assert_not_called()
    callback.answer.assert_awaited_once()
    callback.message.edit_text.assert_not_called()
    callback.message.edit_reply_markup.assert_awaited_once()

    markup = callback.message.edit_reply_markup.call_args.kwargs["reply_markup"]
    assert markup == get_sglypa_clear_confirm_keyboard()
    assert len(markup.inline_keyboard) == 1
    row = markup.inline_keyboard[0]
    assert [btn.text for btn in row] == ["⚠️ Да, очистить память", "Отмена"]
    assert [btn.callback_data for btn in row] == [
        "sglypa:clear_confirm",
        "sglypa:clear_cancel",
    ]


async def test_callback_clear_confirm_deletes_and_restores_settings(
    deps: SimpleNamespace,
) -> None:
    bot = make_bot(status="administrator")
    callback = make_callback("sglypa:clear_confirm")

    await sglypa_handlers.handle_sglypa_callback(callback, bot)

    deps.clear_chat_memory.assert_awaited_once_with(-100123)
    deps.get_sglypa_settings.assert_awaited_with(-100123)
    callback.answer.assert_awaited_once_with(
        "Память чата очищена (удалено ключей: 7)", show_alert=True
    )
    callback.message.edit_text.assert_awaited_once()
    args, kwargs = callback.message.edit_text.call_args
    assert "Настройки Сглыпы" in args[0]
    assert "30 дней" in args[0]
    assert kwargs["reply_markup"] == get_sglypa_keyboard(enabled=False, chance=10)


async def test_callback_clear_confirm_redis_error_shows_alert(
    deps: SimpleNamespace,
) -> None:
    bot = make_bot(status="administrator")
    callback = make_callback("sglypa:clear_confirm")
    deps.clear_chat_memory.side_effect = ConnectionError("Redis connection lost")

    await sglypa_handlers.handle_sglypa_callback(callback, bot)

    callback.answer.assert_awaited_once()
    assert callback.answer.call_args.kwargs.get("show_alert") is True
    assert "Не удалось" in callback.answer.call_args.args[0]
    callback.message.edit_text.assert_not_called()


async def test_callback_clear_cancel_does_not_delete(deps: SimpleNamespace) -> None:
    bot = make_bot(status="administrator")
    callback = make_callback("sglypa:clear_cancel")

    await sglypa_handlers.handle_sglypa_callback(callback, bot)

    deps.clear_chat_memory.assert_not_called()
    callback.answer.assert_awaited_once_with("Отменено")
    callback.message.edit_reply_markup.assert_awaited_once()
    markup = callback.message.edit_reply_markup.call_args.kwargs["reply_markup"]
    assert markup == get_sglypa_keyboard(enabled=False, chance=10)


@pytest.mark.parametrize(
    "data",
    [
        "sglypa:clear:extra",
        "sglypa:clear_confirm:xxx",
        "sglypa:clear_cancel:1",
        "sglypa:toggle:extra",
        "sglypa:chance:10:extra",
    ],
)
async def test_callback_strict_parts_length(deps: SimpleNamespace, data: str) -> None:
    bot = make_bot(status="administrator")
    callback = make_callback(data)

    await sglypa_handlers.handle_sglypa_callback(callback, bot)

    deps.clear_chat_memory.assert_not_called()
    deps.set_sglypa_enabled.assert_not_called()
    deps.set_sglypa_chance.assert_not_called()
    callback.message.edit_text.assert_not_called()
    callback.message.edit_reply_markup.assert_not_called()


async def test_callback_redis_error_on_toggle_shows_alert(deps: SimpleNamespace) -> None:
    bot = make_bot(status="administrator")
    callback = make_callback("sglypa:toggle")
    deps.set_sglypa_enabled.side_effect = ConnectionError("Redis down")

    await sglypa_handlers.handle_sglypa_callback(callback, bot)

    callback.answer.assert_awaited()
    last_call = callback.answer.call_args
    assert last_call.kwargs.get("show_alert") is True
    callback.message.edit_text.assert_not_called()


async def test_handle_group_chat_learning_disabled_no_learning_no_media_no_reply(
    deps: SimpleNamespace,
) -> None:
    deps.get_sglypa_settings.return_value = (False, 100)
    bot = make_bot()
    message = make_message(text="привет бот")
    message.photo = [SimpleNamespace(file_id="photo_1")]

    await sglypa_handlers.handle_group_chat_learning(message, bot)

    deps.learn_message.assert_not_called()
    deps.save_chat_media.assert_not_called()
    deps.generate_phrase.assert_not_called()
    message.answer.assert_not_called()
    message.answer_photo.assert_not_called()


async def test_handle_group_chat_learning_enabled_learns_and_saves_media(
    deps: SimpleNamespace,
) -> None:
    deps.get_sglypa_settings.return_value = (True, 0)
    bot = make_bot()
    message = make_message(text="привет бот")
    message.photo = [SimpleNamespace(file_id="photo_1")]

    await sglypa_handlers.handle_group_chat_learning(message, bot)

    deps.save_chat_media.assert_awaited_once_with(-100123, "photo", "photo_1")
    deps.learn_message.assert_awaited_once_with(-100123, "привет бот")


async def test_handle_group_chat_learning_ignores_commands(
    deps: SimpleNamespace,
) -> None:
    deps.get_sglypa_settings.return_value = (True, 100)
    bot = make_bot()
    message = make_message(text="/say привет")

    await sglypa_handlers.handle_group_chat_learning(message, bot)

    deps.learn_message.assert_not_called()
    message.answer.assert_not_called()
    message.answer_photo.assert_not_called()
