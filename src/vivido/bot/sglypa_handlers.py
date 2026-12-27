import asyncio
import random
from io import BytesIO

from aiogram import Bot, F, Router
from aiogram.filters import Command, CommandObject
from aiogram.types import BufferedInputFile, CallbackQuery, Message

from vivido.core import get_settings
from vivido.keyboards import (
    get_add_to_group_keyboard,
    get_sglypa_clear_confirm_keyboard,
    get_sglypa_keyboard,
)
from vivido.logger import logger
from vivido.sglypa import (
    clear_chat_memory,
    create_demotivator,
    generate_phrase,
    get_random_media,
    get_random_photo,
    get_sglypa_settings,
    is_sglypa_globally_enabled,
    learn_message,
    save_chat_media,
    set_sglypa_chance,
    set_sglypa_enabled,
    set_sglypa_globally_enabled,
)

sglypa_router = Router(name="sglypa")
settings = get_settings()

_VALID_CHANCES = {"0", "5", "10", "20", "30"}
_BETA_UNAVAILABLE = "Сглыпа сейчас недоступна в этой группе."


async def _sglypa_available(chat_id: int) -> bool:
    if chat_id not in settings.sglypa_beta_chat_ids:
        return False
    try:
        return await is_sglypa_globally_enabled()
    except Exception as exc:
        logger.warning(f"[Sglypa] Не удалось проверить доступность беты: {exc}")
        return False


async def _require_sglypa_group(message: Message, bot: Bot) -> bool:
    if message.chat.type in ("group", "supergroup"):
        if await _sglypa_available(message.chat.id):
            return True
        await message.answer(_BETA_UNAVAILABLE)
        return False
    bot_info = await bot.get_me()
    await message.answer(
        "🔒 Эта команда работает только в группах. Добавьте бота в группу:",
        reply_markup=get_add_to_group_keyboard(bot_info.username),
    )
    return False


@sglypa_router.message(Command("sglypa_admin"), F.chat.type == "private")
async def handle_sglypa_admin(message: Message, command: CommandObject) -> None:
    if message.chat.type != "private":
        return
    if not message.from_user or message.from_user.id not in settings.bot_admin_ids:
        await message.answer("Эта команда доступна только администраторам бота.")
        return

    action = (command.args or "").strip().lower() or "status"
    if action not in ("status", "on", "off"):
        await message.answer("Используйте /sglypa_admin, /sglypa_admin on или /sglypa_admin off.")
        return

    try:
        if action == "status":
            enabled = await is_sglypa_globally_enabled()
        else:
            enabled = action == "on"
            if not await set_sglypa_globally_enabled(enabled):
                raise RuntimeError("Redis не подтвердил запись состояния")
    except Exception as exc:
        logger.warning(f"[Sglypa] Ошибка настройки беты: {exc}")
        await message.answer("Не удалось получить или сохранить состояние Сглыпы. Попробуйте позже.")
        return

    status = "включена для бета-групп" if enabled else "выключена для всех групп"
    await message.answer(
        f"Сглыпа {status}.\n"
        f"Групп в списке беты: {len(settings.sglypa_beta_chat_ids)}.\n\n"
        "/sglypa_admin on — включить\n"
        "/sglypa_admin off — выключить"
    )


async def _is_admin(bot: Bot, chat_id: int, user_id: int) -> bool:
    """Проверяет права администратора чата (fail-closed при любой ошибке)."""
    if not user_id:
        return False
    try:
        member = await bot.get_chat_member(chat_id=chat_id, user_id=user_id)
        return member.status in ("creator", "administrator")
    except Exception as err:
        logger.warning(
            f"[Sglypa] Не удалось проверить права администратора "
            f"(chat_id={chat_id}, user_id={user_id}): {err}"
        )
        return False


def _format_sglypa_settings_text(enabled: bool, chance: int) -> str:
    status_label = "включён" if enabled else "выключен"
    return (
        "🤡 <b>Настройки Сглыпы для этого чата:</b>\n\n"
        f"• Статус: <b>{status_label}</b>\n"
        f"• Шанс случайного ответа: <b>{chance}%</b>\n\n"
        "<i>Бот учится только на сообщениях и медиа этого чата. "
        "Память хранится до 30 дней без активности.</i>"
    )


async def _send_demotivator_from_file_id(
    message: Message,
    bot: Bot,
    file_id: str,
    title: str,
    reply_to_message_id: int | None = None,
) -> bool:
    buf = BytesIO()
    await bot.download(file_id, destination=buf)
    image_bytes = buf.getvalue()
    if not image_bytes:
        return False

    dem_bytes = await asyncio.to_thread(create_demotivator, image_bytes, title)
    await message.answer_photo(
        photo=BufferedInputFile(dem_bytes, filename="demotivator.jpg"),
        reply_to_message_id=reply_to_message_id,
    )
    return True


async def _send_saved_media(
    message: Message,
    media: dict[str, str],
    caption: str | None = None,
    reply_to_message_id: int | None = None,
) -> None:
    media_type = media.get("type")
    file_id = media["file_id"]
    if media_type == "photo":
        await message.answer_photo(
            photo=file_id,
            caption=caption,
            reply_to_message_id=reply_to_message_id,
        )
    elif media_type == "animation":
        await message.answer_animation(
            animation=file_id,
            caption=caption,
            reply_to_message_id=reply_to_message_id,
        )
    elif media_type == "video":
        await message.answer_video(
            video=file_id,
            caption=caption,
            reply_to_message_id=reply_to_message_id,
        )
    elif media_type == "sticker":
        await message.answer_sticker(
            sticker=file_id,
            reply_to_message_id=reply_to_message_id,
        )


async def _send_random_meme(
    message: Message,
    bot: Bot,
    chat_id: int,
    reply_to_message_id: int | None = None,
) -> bool:
    photo_id = await get_random_photo(chat_id)
    phrase = await generate_phrase(chat_id)

    if photo_id and phrase and random.random() < 0.5:
        try:
            if await _send_demotivator_from_file_id(
                message=message,
                bot=bot,
                file_id=photo_id,
                title=phrase,
                reply_to_message_id=reply_to_message_id,
            ):
                return True
        except Exception as exc:
            logger.warning(f"[Sglypa] Не удалось собрать демотиватор: {exc}")

    media = await get_random_media(chat_id)
    if media:
        await _send_saved_media(
            message=message,
            media=media,
            caption=phrase if media.get("type") != "sticker" else None,
            reply_to_message_id=reply_to_message_id,
        )
        return True

    return False


@sglypa_router.message(Command("say"))
async def handle_say_command(message: Message, bot: Bot) -> None:
    if not await _require_sglypa_group(message, bot):
        return
    try:
        phrase = await generate_phrase(message.chat.id)
    except Exception as exc:
        logger.warning(f"[Sglypa] Ошибка чтения памяти в /say (чат {message.chat.id}): {exc}")
        await message.answer(
            "⚠️ Память чата временно недоступна (Redis не отвечает). Попробуйте позже."
        )
        return
    if not phrase:
        await message.answer(
            "🧠 Память чата пока пустая — пообщайтесь немного, и я начну запоминать!"
        )
        return
    await message.answer(phrase)


@sglypa_router.message(Command("meme"))
async def handle_meme_command(message: Message, bot: Bot) -> None:
    if not await _require_sglypa_group(message, bot):
        return
    try:
        sent = await _send_random_meme(message=message, bot=bot, chat_id=message.chat.id)
    except Exception as exc:
        logger.warning(f"[Sglypa] Ошибка получения мема в /meme (чат {message.chat.id}): {exc}")
        await message.answer(
            "⚠️ Не удалось получить мем из памяти чата (Redis временно недоступен). Попробуйте позже."
        )
        return
    if not sent:
        await message.answer(
            "🖼️ В этом чате пока нет сохранённых картинок, гифок или видео для мемов."
        )


@sglypa_router.message(Command("dem"))
async def handle_dem_command(message: Message, command: CommandObject, bot: Bot) -> None:
    if not await _require_sglypa_group(message, bot):
        return

    chat_id = message.chat.id
    try:
        photo_id: str | None = None
        if message.reply_to_message and message.reply_to_message.photo:
            photo_id = message.reply_to_message.photo[-1].file_id
        else:
            photo_id = await get_random_photo(chat_id)

        if not photo_id:
            await message.answer(
                "🖼️ Ответьте командой /dem на картинку или скиньте хотя бы одно фото в чат."
            )
            return

        custom_text = (command.args or "").strip()
        title = custom_text or await generate_phrase(chat_id) or "Без комментариев"
    except Exception as exc:
        logger.warning(f"[Sglypa] Ошибка чтения памяти в /dem (чат {chat_id}): {exc}")
        await message.answer(
            "⚠️ Память чата временно недоступна (Redis не отвечает). Попробуйте позже."
        )
        return
    try:
        await _send_demotivator_from_file_id(
            message=message,
            bot=bot,
            file_id=photo_id,
            title=title,
            reply_to_message_id=message.message_id,
        )
    except Exception as exc:
        logger.warning(f"[Sglypa] Ошибка генерации демотиватора: {exc}")
        await message.answer("⚠️ Не удалось сделать демотиватор из этой картинки.")


@sglypa_router.message(Command("sglypa"))
async def handle_sglypa_command(message: Message, bot: Bot) -> None:
    if not await _require_sglypa_group(message, bot):
        return

    user_id = message.from_user.id if message.from_user else 0
    if not await _is_admin(bot, message.chat.id, user_id):
        await message.answer("⚠️ Настройки Сглыпы доступны только администраторам чата.")
        return

    try:
        enabled, chance = await get_sglypa_settings(message.chat.id)
    except Exception as exc:
        logger.warning(f"[Sglypa] Ошибка чтения настроек чата {message.chat.id}: {exc}")
        await message.answer("⚠️ Не удалось загрузить настройки Сглыпы. Попробуйте позже.")
        return

    await message.answer(
        _format_sglypa_settings_text(enabled, chance),
        reply_markup=get_sglypa_keyboard(enabled=enabled, chance=chance),
        parse_mode="HTML",
    )


@sglypa_router.callback_query(F.data.startswith("sglypa:"))
async def handle_sglypa_callback(callback: CallbackQuery, bot: Bot) -> None:
    if not isinstance(callback.message, Message) or not callback.data:
        return

    if callback.message.chat.type not in ("group", "supergroup"):
        await callback.answer("Настройки доступны только в группах", show_alert=True)
        return

    chat_id = callback.message.chat.id
    if not await _sglypa_available(chat_id):
        await callback.answer(_BETA_UNAVAILABLE, show_alert=True)
        return
    if not await _is_admin(bot, chat_id, callback.from_user.id):
        await callback.answer(
            "⚠️ Только администраторы чата могут менять настройки Сглыпы!",
            show_alert=True,
        )
        return

    parts = callback.data.split(":")
    action = parts[1] if len(parts) >= 2 else ""

    if action == "clear" and len(parts) == 2:
        await callback.answer("Подтвердите очистку памяти чата")
        try:
            await callback.message.edit_reply_markup(
                reply_markup=get_sglypa_clear_confirm_keyboard()
            )
        except Exception:
            pass
        return

    if action == "clear_confirm" and len(parts) == 2:
        try:
            deleted = await clear_chat_memory(chat_id)
        except Exception as exc:
            logger.warning(f"[Sglypa] Ошибка очистки памяти чата {chat_id}: {exc}")
            await callback.answer(
                "⚠️ Не удалось очистить память чата. Попробуйте позже.", show_alert=True
            )
            return

        await callback.answer(
            f"Память чата очищена (удалено ключей: {deleted})", show_alert=True
        )
        try:
            enabled, chance = await get_sglypa_settings(chat_id)
        except Exception as exc:
            logger.warning(f"[Sglypa] Ошибка чтения настроек чата {chat_id}: {exc}")
            return
        try:
            await callback.message.edit_text(
                _format_sglypa_settings_text(enabled, chance),
                reply_markup=get_sglypa_keyboard(enabled=enabled, chance=chance),
                parse_mode="HTML",
            )
        except Exception:
            pass
        return

    if action == "clear_cancel" and len(parts) == 2:
        try:
            enabled, chance = await get_sglypa_settings(chat_id)
        except Exception as exc:
            logger.warning(f"[Sglypa] Ошибка чтения настроек чата {chat_id}: {exc}")
            await callback.answer(
                "⚠️ Не удалось загрузить настройки. Попробуйте позже.", show_alert=True
            )
            return
        await callback.answer("Отменено")
        try:
            await callback.message.edit_reply_markup(
                reply_markup=get_sglypa_keyboard(enabled=enabled, chance=chance)
            )
        except Exception:
            pass
        return

    try:
        enabled, chance = await get_sglypa_settings(chat_id)
        if action == "toggle" and len(parts) == 2:
            enabled = not enabled
            await set_sglypa_enabled(chat_id, enabled)
            await callback.answer("Сглыпа включён ✅" if enabled else "Сглыпа выключен 🔴")
        elif action == "chance" and len(parts) == 3 and parts[2] in _VALID_CHANCES:
            chance = int(parts[2])
            await set_sglypa_chance(chat_id, chance)
            await callback.answer(f"Шанс ответа: {chance}%")
        else:
            await callback.answer()
            return
    except Exception as exc:
        logger.warning(f"[Sglypa] Ошибка обновления настроек чата {chat_id}: {exc}")
        await callback.answer(
            "⚠️ Не удалось сохранить настройки. Попробуйте позже.", show_alert=True
        )
        return

    try:
        await callback.message.edit_text(
            _format_sglypa_settings_text(enabled, chance),
            reply_markup=get_sglypa_keyboard(enabled=enabled, chance=chance),
            parse_mode="HTML",
        )
    except Exception:
        pass


@sglypa_router.message(F.chat.type.in_({"group", "supergroup"}))
async def handle_group_chat_learning(message: Message, bot: Bot) -> None:
    if not message.from_user or message.from_user.is_bot:
        return

    chat_id = message.chat.id
    if not await _sglypa_available(chat_id):
        return
    try:
        enabled, chance = await get_sglypa_settings(chat_id)
    except Exception as exc:
        logger.warning(f"[Sglypa] Ошибка чтения настроек чата {chat_id}: {exc}")
        return

    if not enabled:
        return

    text = (message.text or message.caption or "").strip()
    if text.startswith("/"):
        return

    # 1. Сохраняем медиа чата для будущих мемов и демотиваторов
    try:
        if message.photo:
            await save_chat_media(chat_id, "photo", message.photo[-1].file_id)
        elif message.animation:
            await save_chat_media(chat_id, "animation", message.animation.file_id)
        elif message.video:
            await save_chat_media(chat_id, "video", message.video.file_id)
        elif message.sticker:
            await save_chat_media(chat_id, "sticker", message.sticker.file_id)
    except Exception as exc:
        logger.warning(f"[Sglypa] Не удалось сохранить медиа чата {chat_id}: {exc}")

    # 2. Обучаем цепь Маркова на тексте или подписи к медиа
    if text:
        try:
            await learn_message(chat_id, text)
        except Exception as exc:
            logger.warning(f"[Sglypa] Ошибка обучения Маркова в чате {chat_id}: {exc}")

    # 3. Определяем, нужно ли ответить
    is_reply_to_bot = bool(
        message.reply_to_message
        and message.reply_to_message.from_user
        and message.reply_to_message.from_user.id == bot.id
    )
    is_mention = False
    if text and "@" in text:
        try:
            bot_info = await bot.get_me()
            if bot_info.username and f"@{bot_info.username.lower()}" in text.lower():
                is_mention = True
        except Exception:
            pass

    should_reply = is_reply_to_bot or is_mention or (chance > 0 and random.randint(1, 100) <= chance)
    if not should_reply:
        return

    reply_to_id = message.message_id if (is_reply_to_bot or is_mention) else None

    try:
        if random.random() < 0.2:
            if await _send_random_meme(
                message=message,
                bot=bot,
                chat_id=chat_id,
                reply_to_message_id=reply_to_id,
            ):
                return

        phrase = await generate_phrase(chat_id, seed_text=text or None)
        if phrase:
            await message.answer(phrase, reply_to_message_id=reply_to_id)
    except Exception as exc:
        logger.warning(f"[Sglypa] Ошибка отправки ответа в чат {chat_id}: {exc}")
