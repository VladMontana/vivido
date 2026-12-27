import asyncio
import json

from aiogram import Bot, Dispatcher, F
from aiogram.enums import ChatAction
from aiogram.filters import Command, CommandStart
from aiogram.types import CallbackQuery, Message

from vivido.bot.sglypa_handlers import sglypa_router
from vivido.celery_worker import process_media_url
from vivido.connector import redis_manager
from vivido.core import URL_PATTERN
from vivido.core.constants import is_current_cached_media, media_cache_keys
from vivido.keyboards import get_add_to_group_keyboard, get_quality_keyboard, get_source_keyboard
from vivido.logger import logger
from vivido.middlewares import ThrottlingMiddleware

dp = Dispatcher()
dp.message.middleware(ThrottlingMiddleware(rate_limit_seconds=3))


@dp.startup()
async def on_startup():
    try:
        await redis_manager.connect()
        logger.info("Соединение с Redis успешно установлено.")
    except Exception as exc:
        logger.warning(
            f"Предупреждение: не удалось подключиться к Redis на старте ({exc}). "
            "Бот продолжит работу и будет автоматически переподключаться при восстановлении Redis."
        )


@dp.shutdown()
async def on_shutdown():
    try:
        await redis_manager.close()
        logger.info("Соединение с Redis закрыто.")
    except Exception as exc:
        logger.warning(f"Ошибка при закрытии Redis: {exc}")


@dp.message(CommandStart())
async def handle_start(message: Message, bot: Bot):
    if message.chat.type == "private":
        bot_info = await bot.get_me()
        welcome_text = (
            "👋 <b>Привет!</b>\n\n"
            "🔒 Скачивание по ссылкам работает <b>только в группах</b>.\n"
            "Добавьте меня в вашу группу, чтобы автоматически скачивать видео и музыку из <b>YouTube</b>, <b>YouTube Music</b>, <b>SoundCloud</b>, <b>TikTok</b> и <b>X (Twitter)</b>!\n\n"
            "🔐 <b>Важно для работы в группе:</b> чтобы бот видел ссылки и сообщения в группе, сделайте его <b>администратором группы</b> или отключите Privacy Mode в @BotFather (<code>/setprivacy</code> → <code>Disable</code>) и затем удалите и заново добавьте бота в группу. Иначе Telegram не присылает боту обычные сообщения.\n\n"
            "🤡 Сглыпа (мемы и фразы) доступна только в бета-группах. Настройки группы — /sglypa."
        )
        await message.answer(
            welcome_text,
            reply_markup=get_add_to_group_keyboard(bot_info.username),
            parse_mode="HTML",
        )
        return

    await message.answer(
        "👋 <b>Привет!</b> Я готов к работе в этой группе.\n"
        "Отправляйте ссылки на YouTube, YouTube Music, SoundCloud, TikTok и X (Twitter)!\n\n"
        "🔐 <b>Важно для работы:</b> если я уже <b>администратор группы</b>, всё будет работать. Если нет — из-за Privacy Mode я могу не видеть обычные ссылки: сделайте меня <b>администратором группы</b> или отключите Privacy Mode в @BotFather (<code>/setprivacy</code> → <code>Disable</code>) и затем удалите и заново добавьте бота в группу.\n\n"
        "⚙️ Настройка качества: /quality (для администраторов)\n"
        "🤡 /sglypa — настройки Сглыпы для администраторов бета-групп (режим по умолчанию выключен).",
        parse_mode="HTML",
    )


@dp.message(Command("help"))
async def handle_help(message: Message, bot: Bot):
    if message.chat.type == "private":
        bot_info = await bot.get_me()
        await message.answer(
            "🔒 Бот работает только в группах. Добавьте его в группу для работы:",
            reply_markup=get_add_to_group_keyboard(bot_info.username),
        )
        return

    help_text = (
        "ℹ️ <b>Как пользоваться в группе:</b>\n\n"
        "Отправьте сообщение, содержащее ссылку на:\n"
        "• YouTube Music (<code>music.youtube.com/watch?v=...</code>)\n"
        "• SoundCloud (<code>soundcloud.com/...</code>)\n"
        "• TikTok (<code>tiktok.com/@...</code>, <code>vt.tiktok.com/...</code>, <code>vm.tiktok.com/...</code>)\n"
        "• YouTube Shorts (<code>youtube.com/shorts/...</code>) и посты (<code>youtube.com/post/...</code>)\n"
        "• X / Twitter (<code>x.com/.../status/...</code> или <code>twitter.com/.../status/...</code>)\n\n"
        "🔐 <b>Требование Privacy Mode:</b> чтобы бот видел ссылки и сообщения, сделайте его <b>администратором группы</b> ИЛИ отключите Privacy Mode в @BotFather (<code>/setprivacy</code> → <code>Disable</code>) и удалите с повторным добавлением (перепригласите) бота в группу.\n\n"
        "Команды для администраторов:\n"
        "/quality или /settings — выбрать качество видео (1080p или 720p) для этой группы.\n"
        "/sglypa — настроить режим Сглыпы (только для администраторов бета-групп; по умолчанию выключен; вкл/выкл, шанс ответа, очистка памяти — с подтверждением).\n\n"
        "Мемы и фразы (Сглыпа, только в бета-группах):\n"
        "/say — сгенерировать фразу из памяти чата\n"
        "/meme — прислать случайный мем или демотиватор\n"
        "/dem [текст] — сделать демотиватор (в ответ на фото или из архива чата)"
    )
    await message.answer(help_text, parse_mode="HTML")


@dp.message(Command("quality"))
@dp.message(Command("settings"))
async def handle_quality_command(message: Message, bot: Bot):
    if message.chat.type == "private":
        bot_info = await bot.get_me()
        await message.answer(
            "⚠️ Настройка качества доступна только внутри групп. Добавьте бота в группу для использования:",
            reply_markup=get_add_to_group_keyboard(bot_info.username),
        )
        return

    try:
        quality_str = await redis_manager.get(f"chat_quality:{message.chat.id}")
    except Exception as exc:
        logger.warning(f"Ошибка чтения качества чата {message.chat.id} из Redis: {exc}")
        await message.answer(
            "⚠️ Хранилище настроек временно недоступно (Redis не отвечает). Попробуйте через минуту."
        )
        return
    quality = int(quality_str) if quality_str and quality_str.isdigit() else 1080

    text = (
        "⚙️ <b>Настройка качества видео для этой группы:</b>\n\n"
        f"Текущий выбор: <b>{quality}p</b>\n\n"
        "• <b>1080p (Full HD)</b> — до 1080 px по короткой стороне (по умолчанию).\n"
        "• <b>720p (Быстрее)</b> — меньший размер и быстрая загрузка.\n\n"
        "<i>Выберите нужное качество кнопкой ниже:</i>"
    )
    await message.answer(
        text, reply_markup=get_quality_keyboard(quality), parse_mode="HTML"
    )


@dp.callback_query(F.data.startswith("set_quality:"))
async def handle_quality_callback(callback: CallbackQuery, bot: Bot):
    if not isinstance(callback.message, Message) or not callback.data:
        return

    parts = callback.data.split(":")
    if len(parts) != 2 or parts[0] != "set_quality" or parts[1] not in ("720", "1080"):
        return

    chat_type = callback.message.chat.type
    if chat_type not in ("group", "supergroup"):
        await callback.answer(
            "⚠️ Настройка качества доступна только в группах.",
            show_alert=True,
        )
        return

    chat_id = callback.message.chat.id
    user_id = callback.from_user.id

    # Проверка прав администратора (fail-closed)
    try:
        member = await bot.get_chat_member(chat_id=chat_id, user_id=user_id)
    except Exception as err:
        logger.warning(f"Не удалось проверить права администратора: {err}")
        await callback.answer(
            "⚠️ Не удалось проверить права администратора. Попробуйте позже.",
            show_alert=True,
        )
        return

    if member.status not in ("creator", "administrator"):
        await callback.answer(
            "⚠️ Только администраторы чата могут изменять качество видео!",
            show_alert=True,
        )
        return

    quality = int(parts[1])
    try:
        await redis_manager.set(f"chat_quality:{chat_id}", str(quality))
    except Exception as exc:
        logger.error(f"Ошибка при сохранении качества для чата {chat_id} в Redis: {exc}")
        await callback.answer(
            "⚠️ Не удалось сохранить настройку. Попробуйте позже.",
            show_alert=True,
        )
        return

    logger.info(f"Для чата {chat_id} установлено качество {quality}p")

    await callback.answer(f"✅ Качество для этой группы: {quality}p!")
    try:
        await callback.message.edit_reply_markup(
            reply_markup=get_quality_keyboard(current_quality=quality)
        )
    except Exception:
        pass


@dp.message(F.text, lambda msg: bool(msg.text and URL_PATTERN.search(msg.text)))
async def handle_media_links(message: Message, bot: Bot):
    if not message.text:
        return

    match = URL_PATTERN.search(message.text)
    if not match:
        return

    # Ограничение: бот обрабатывает ссылки ТОЛЬКО в группах
    if message.chat.type == "private":
        bot_info = await bot.get_me()
        await message.answer(
            "🔒 <b>Бот работает только в группах!</b>\n\n"
            "Добавьте меня в вашу группу или чат, и я буду автоматически встраивать видео и музыку из <b>YouTube</b>, <b>YouTube Music</b>, <b>SoundCloud</b>, <b>TikTok</b> и <b>X (Twitter)</b>.\n\n"
            "🔐 Для работы в группе сделайте бота администратором группы или отключите Privacy Mode в @BotFather (<code>/setprivacy</code> → <code>Disable</code>) и перепригласите бота в группу.",
            reply_markup=get_add_to_group_keyboard(bot_info.username),
            parse_mode="HTML",
        )
        return

    raw_url = match.group(0)
    logger.info(f"Получена ссылка {raw_url} из чата {message.chat.id}")

    # Определяем выбранное качество для чата (по умолчанию 1080p)
    quality = 1080
    try:
        quality_str = await redis_manager.get(f"chat_quality:{message.chat.id}")
        if quality_str and quality_str.isdigit():
            quality = int(quality_str)
    except Exception as exc:
        logger.warning(f"Ошибка при получении качества чата: {exc}")

    # 1. Проверяем кэш Redis для мгновенной отдачи с учетом качества
    try:
        for cache_key in media_cache_keys(raw_url, quality):
            cached_data = await redis_manager.get(cache_key)
            data = json.loads(cached_data) if cached_data else None
            if not data or not is_current_cached_media(data):
                continue
            media_type = data.get("media_type", "video")
            logger.info(
                f"Найден кэш ({media_type}) для {raw_url}, мгновенная отправка по file_id..."
            )
            if media_type == "audio":
                await message.answer_audio(
                    audio=data["file_id"],
                    title=data.get("title", ""),
                    performer=data.get("performer", ""),
                    duration=data.get("duration", 0),
                    reply_to_message_id=message.message_id,
                    reply_markup=get_source_keyboard(raw_url),
                )
            elif media_type == "photo":
                await message.answer_photo(
                    photo=data["file_id"],
                    caption=data.get("caption", ""),
                    parse_mode="HTML",
                    reply_to_message_id=message.message_id,
                    reply_markup=get_source_keyboard(raw_url),
                )
            else:
                await message.answer_video(
                    video=data["file_id"],
                    caption=data.get("caption", ""),
                    parse_mode="HTML",
                    reply_to_message_id=message.message_id,
                    reply_markup=get_source_keyboard(raw_url),
                )
            return

    except Exception as exc:
        logger.warning(f"Ошибка при чтении кэша: {exc}")

    # 2. Показываем начальный статус обработки
    try:
        url_lower = raw_url.lower()
        if "music.youtube.com" in url_lower or "soundcloud.com" in url_lower:
            action = ChatAction.UPLOAD_DOCUMENT
        elif ("youtube.com/shorts" in url_lower or "youtu.be" in url_lower or "tiktok.com" in url_lower) and "youtube.com/post" not in url_lower:
            action = ChatAction.UPLOAD_VIDEO
        else:
            action = ChatAction.TYPING

        await bot.send_chat_action(
            chat_id=message.chat.id,
            action=action,
        )
    except Exception:
        pass

    # 3. Неблокирующая постановка задачи в очередь Celery с учетом качества
    try:
        task = await asyncio.to_thread(
            process_media_url.delay,
            chat_id=message.chat.id,
            reply_to_message_id=message.message_id,
            url=raw_url,
            quality=quality,
        )
        logger.info(f"Задача Celery создана: ID={task.id} (качество {quality}p)")
    except Exception as exc:
        logger.error(f"Ошибка при постановке задачи в Celery: {exc}")
        try:
            await message.answer(
                "⚠️ Не удалось поставить ссылку в очередь обработки. Попробуйте позже.",
                reply_to_message_id=message.message_id,
            )
        except Exception as answer_exc:
            logger.warning(f"Не удалось отправить уведомление об ошибке очереди: {answer_exc}")


dp.include_router(sglypa_router)
